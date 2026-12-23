"""Qualified standalone SPI updates on running Modalix eLxr systems."""
import hashlib
import json
import re
import shlex
import time
from pathlib import Path

import click
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from paramiko import SSHException

from sima_cli.update.ab_state import parse_state
from sima_cli.update.swap import swap_destination
from sima_cli.update.swu_target import Target

WARNING = """WARNING: Updating only tRoot writes boot-critical SPI firmware.
The installed OS stays unchanged. Incompatible firmware can prevent both slots
from booting. OS rollback may not help. External SPI recovery may be required.
Stop applications and keep power connected. Do not reboot or disconnect during
programming or verification. If the outcome is uncertain, keep power on,
save the logs and contact support before rebooting or retrying."""
KEY = '/etc/sima/troot-release.pem'
TOOL = '/usr/bin/simaai-trootctl'
PROBES = {
    'serial': r"tr -d '\000' </proc/device-tree/serial-number",
    'model': r"tr -d '\000' </proc/device-tree/model",
    'hwrevision': 'cat /etc/hwrevision',
    'tool_sha256': f"sha256sum {TOOL} | cut -d' ' -f1",
    'current': f'{TOOL} version',
    'boot_id': 'cat /proc/sys/kernel/random/boot_id',
    'state': 'simaai-ab-info',
}
LOCK = """set -eu
exec 9>/run/lock/sima-cli-swupdate.lock
flock -n 9 || { echo 'Another update is running'; exit 1; }
for name in swupdate simaai-trootctl; do
    rc=0
    pgrep -x "$name" >/dev/null || rc=$?
    [ "$rc" = 1 ] || { echo "Cannot exclude running $name"; exit 1; }
done
"""
PREFLIGHT = """set -eu
for tool in systemd-run flock pgrep sha256sum simaai-ab-info; do
    command -v "$tool" >/dev/null || exit 1
done
test ! -e /run/sima-cli-troot-attempt || { echo 'Prior SPI attempt this boot. Inspect before proceeding.'; exit 1; }
/usr/bin/simaai-trootctl help 2>&1 | grep -w full-flash >/dev/null
"""


def snapshot(target):
    values = {name: target.run(cmd).rstrip('\n') for name, cmd in PROBES.items()}
    if any(v.strip().lower() in ('', 'unknown', 'n/a') for v in values.values()):
        raise click.ClickException('Incomplete device or boot identity.')
    state = parse_state(values['state'])
    swap_destination(state)  # Read-only check of both slots, pending flag and rollback latch.
    if not re.fullmatch(r'[a-f0-9]{64}', values['tool_sha256']):
        raise click.ClickException('Cannot identify installed simaai-trootctl.')
    if (state.get('boot mode') != 'normal boot' or state['validity ' + state['running slot']] != 'valid'
            or state.get('active version', '').lower() in ('', 'unknown', 'unavailable', 'n/a')):
        raise click.ClickException('Expected a normal boot and two healthy, identified slots.')
    return values, state


def version(value):
    # Require one unambiguous release and build timestamp in the tool output.
    # The git tag may itself contain an unrelated release number.
    releases = re.findall(r'(?m)^release:[ \t]*(\d+)\.(\d+)\.(\d+)[ \t]*$', value)
    builds = re.findall(r'(?m)^build:[ \t]*(\d{8}-\d{6})[ \t]*$', value)
    if len(releases) != 1 or len(builds) != 1:
        raise click.ClickException('Cannot determine exact tRoot release and build.')
    return tuple(map(int, releases[0])), builds[0]


def verify_release(path, key, values, state):
    manifest = Path(str(path) + '.json')
    try:
        data = manifest.read_bytes()
        public = load_pem_public_key(key.encode())
        if not isinstance(public, Ed25519PublicKey):
            raise ValueError('Expected an Ed25519 release key')
        public.verify(Path(str(manifest) + '.sig').read_bytes(), data)
        release = json.loads(data)
    except (OSError, ValueError, InvalidSignature) as exc:
        raise click.ClickException('Cannot verify signed tRoot metadata. Obtain the approved blob and sidecars.') from exc
    if not path.is_file() or not path.stat().st_size or path.suffix != '.be':
        raise click.ClickException('Expected a nonempty local tRoot .be file.')
    digest = hashlib.sha256()
    with path.open('rb') as blob:
        for block in iter(lambda: blob.read(1024 * 1024), b''):
            digest.update(block)
    digest = digest.hexdigest()
    expected = {k: values[k] for k in ('serial', 'model', 'hwrevision', 'tool_sha256', 'current')}
    expected.update(schema='sima-troot-v1', sha256=digest, platform=state['active version'],
                    fallback=state['fallback version'])
    if not isinstance(release, dict) or not isinstance(release.get('target'), str):
        raise click.ClickException('Invalid tRoot release metadata.')
    destination = release.pop('target')
    if release != expected:
        raise click.ClickException('Blob, device, tool or firmware transition differs from the signed approval.')
    current_release, current_build = version(values['current'])
    new_release, new_build = version(destination)
    if new_release < current_release or new_build <= current_build:
        raise click.ClickException('tRoot downgrade or reinstall refused.')
    return digest, destination


def recheck(values):
    return LOCK + ''.join(
        f'actual=$({cmd})\n[ "$actual" = {shlex.quote(values[name])} ] || '
        f'{{ echo "{name} changed since inspection"; exit 1; }}\n'
        for name, cmd in PROBES.items()
    )


def flash_script(directory, values, digest, size):
    # This worker belongs to systemd, not the SSH session. Never kill or restart it on timeout.
    return f"""set -eu
cd {shlex.quote(directory)}
exec >flash.log 2>&1
trap 'echo failed >result' EXIT
""" + recheck(values) + f"""
printf '%s  troot_blob.be\\n' {shlex.quote(digest)} | sha256sum -c -
mkdir /run/sima-cli-troot-attempt
{TOOL} full-flash "$PWD/troot_blob.be" >tool.log 2>&1
tr '\\r' '\\n' <tool.log | grep -Fx 'SPI upgrade verified ({size} bytes). reboot to apply'
trap - EXIT
echo verified >result
"""


def program(target, path, values, digest):
    staging = target.run('set -eu; d=$(mktemp -d /tmp/sima-troot.XXXXXXXX); '
                         'chown "${SUDO_UID:-0}:${SUDO_GID:-0}" "$d"; echo "$d"')
    if not re.fullmatch(r'/tmp/sima-troot\.[a-zA-Z0-9]+', staging):
        raise click.ClickException('Unexpected upload directory.')
    try:
        target.transfer(str(path), staging + '/blob')
        directory = target.run('set -eu; d=$(mktemp -d /run/sima-troot.XXXXXXXX); '
                               f'install -m 600 {staging}/blob "$d/troot_blob.be"; echo "$d"')
    finally:
        target.run(f'rm -rf -- {staging}')
    if not re.fullmatch(r'/run/sima-troot\.[a-zA-Z0-9]+', directory):
        raise click.ClickException('Unexpected SPI work directory.')
    worker = flash_script(directory, values, digest, path.stat().st_size)
    click.echo(f'Programming once. Diagnostics on the board: {directory}/flash.log and tool.log')
    try:
        # Pass a script file so systemd cannot expand shell variables in the command.
        target.run(f"set -eu; umask 077; printf %s {shlex.quote(worker)} >{directory}/worker; "
                   f"systemd-run --no-block --collect --property=PrivateTmp=yes /bin/sh {directory}/worker")
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            time.sleep(2)
            result = target.run(f'if test -s {directory}/result; then cat {directory}/result; fi')
            if result == 'verified':
                return
            if result:
                raise click.ClickException('Programming or SPI readback failed.')
        raise click.ClickException('Timed out waiting for SPI verification. The worker may still be running.')
    except (Exception, KeyboardInterrupt) as exc:
        raise click.ClickException(f'{exc} SPI result failed or unknown. Keep power on. Do not reboot or retry. '
                                   f'Save logs in {directory} and contact support.') from exc


def verify_boot(ip, passwd, before, state, destination):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        time.sleep(5)
        peer = None
        try:
            peer = Target(ip, passwd, strict=True)
            if peer.run(PROBES['boot_id']) == before['boot_id']:
                continue
            after, boot = snapshot(peer)
        except (OSError, EOFError, SSHException):
            continue
        finally:
            if peer:
                peer.close()
        if (any(after[k] != before[k] for k in ('serial', 'model', 'hwrevision'))
                or after['current'] != destination
                or any(boot[k] != state[k] for k in ('running slot', 'active version', 'fallback version'))):
            raise click.ClickException('Unexpected device, tRoot build or OS slots after reboot. Contact support.')
        click.echo('Verified new tRoot build, normal boot and unchanged OS slot and versions.')
        return
    raise click.ClickException('Could not verify activation after reboot. Inspect the board before proceeding.')


def update_troot(filename, ip, passwd, auto_confirm, accept_risk, dryrun, reboot):
    click.echo(WARNING)
    path = Path(filename)
    target = Target(ip, passwd, strict=True)
    try:
        target.run(PREFLIGHT + LOCK)
        values, state = snapshot(target)
        key = target.run(f'cat {KEY}')
        digest, destination = verify_release(path, key, values, state)
        label = f"{ip or 'local'} ({values['model']}, serial {values['serial']})"
        click.echo(f"Target: {label}\neLxr: {state['active version']} slot {state['running slot']}\n"
                   f"Current tRoot: {values['current']}\nProposed tRoot: {destination}\n"
                   f"Source: {path} SHA-256 {digest}\nAutomatic reboot: {reboot}")
        if dryrun:
            click.echo('Dry run complete. No flash or reboot.')
            return
        if auto_confirm:
            if not accept_risk:
                raise click.UsageError('--yes also requires --accept-troot-risk for standalone SPI programming.')
        else:
            click.confirm(f'Accept boot failure risk and program tRoot on {label}?', default=False, abort=True)
        program(target, path, values, digest)
        click.echo('SPI readback verified. Activation requires reboot.')
        if reboot:
            try:
                target.run(recheck(values) + "systemd-run --on-active=3s /sbin/reboot")
            except (Exception, KeyboardInterrupt) as exc:
                raise click.ClickException(
                    'SPI verified but reboot scheduling is uncertain. Check the board before continuing. '
                    + str(exc)) from exc
        if not reboot or not ip:
            click.echo('After reboot check sudo simaai-trootctl version and sima-cli update --inspect.')
    finally:
        target.close()
    if reboot and ip:
        verify_boot(ip, passwd, values, state, destination)
