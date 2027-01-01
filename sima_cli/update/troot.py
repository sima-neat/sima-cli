"""Standalone SPI updates on running Modalix eLxr systems."""
import re
import shlex
import time
from pathlib import Path

import click
from paramiko import SSHException

from sima_cli.update.ab_state import add_slot_identity, parse_state
from sima_cli.update.spi_flash.image import load_user_file
from sima_cli.update.swap import swap_destination
from sima_cli.update.swu_target import Target

WARNING = """WARNING: Updating only tRoot writes boot-critical SPI firmware.
Use only a trusted blob intended for this board and its installed OS.
sima-cli cannot verify its signature, compatibility or downgrade status.
Incorrectly signed or incompatible firmware can prevent both OS slots
from booting. OS rollback may not help. External SPI recovery may be required.
Stop applications and keep power connected. Do not reboot or disconnect during
programming or verification. If the outcome is uncertain, keep power on,
save the logs and contact support before rebooting or retrying."""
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
    values = {name: target.capture(cmd) for name, cmd in PROBES.items()}
    if any(v.strip().lower() in ('', 'unknown', 'n/a') for v in values.values()):
        raise click.ClickException('Incomplete device or boot identity.')
    state = parse_state(values['state'])
    add_slot_identity(target, state)  # values['state'] stays raw for the locked recheck.
    swap_destination(state)  # Read-only check of both slots, pending flag and rollback latch.
    if not re.fullmatch(r'[a-f0-9]{64}', values['tool_sha256']):
        raise click.ClickException('Cannot identify installed simaai-trootctl.')
    # Some simaai-ab-info versions print the boot mode on a line of its own.
    mode = state.get('boot mode') or ('normal boot' if 'normal boot' in values['state'].splitlines() else '')
    if (mode != 'normal boot' or state['validity ' + state['running slot']] != 'valid'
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
trap 'echo not-written >result' EXIT
""" + recheck(values) + f"""
printf '%s  troot_blob.be\\n' {shlex.quote(digest)} | sha256sum -c -
mkdir /run/sima-cli-troot-attempt
trap 'echo failed >result' EXIT
{TOOL} full-flash "$PWD/troot_blob.be" >tool.log 2>&1
tr '\\r' '\\n' <tool.log | grep -Fx 'SPI upgrade verified ({size} bytes). reboot to apply'
trap - EXIT
echo verified >result
"""


def program(target, image, values):
    staging = target.capture('set -eu; d=$(mktemp -d /tmp/sima-troot.XXXXXXXX); '
                             'chown "${SUDO_UID:-0}:${SUDO_GID:-0}" "$d"; echo "$d"')
    if not re.fullmatch(r'/tmp/sima-troot\.[a-zA-Z0-9]+', staging):
        raise click.ClickException('Unexpected upload directory.')
    try:
        target.transfer(image.path, staging + '/blob')
        directory = target.capture('set -eu; d=$(mktemp -d /run/sima-troot.XXXXXXXX); '
                                   f'install -m 600 {staging}/blob "$d/troot_blob.be"; echo "$d"')
    finally:
        target.run(f'rm -rf -- {staging}')
    if not re.fullmatch(r'/run/sima-troot\.[a-zA-Z0-9]+', directory):
        raise click.ClickException('Unexpected SPI work directory.')
    worker = flash_script(directory, values, image.sha256, image.size)
    click.echo(f'Programming once. Diagnostics on the board: {directory}/flash.log and tool.log')
    try:
        # Pass a script file so systemd cannot expand shell variables in the command.
        target.run(f"set -eu; umask 077; printf %s {shlex.quote(worker)} >{directory}/worker; "
                   f"systemd-run --no-block --collect --property=PrivateTmp=yes /bin/sh {directory}/worker")
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            time.sleep(2)
            result = target.capture(f'if test -s {directory}/result; then cat {directory}/result; fi')
            if result == 'verified':
                return
            if result == 'not-written':
                break
            if result:
                raise click.ClickException('Programming or SPI readback failed.')
        else:
            raise click.ClickException('Timed out waiting for SPI verification. The worker may still be running.')
    except (Exception, KeyboardInterrupt) as exc:
        raise click.ClickException(f'{exc} SPI result failed or unknown. Keep power on. Do not reboot or retry. '
                                   f'Save logs in {directory} and contact support.') from exc
    # The worker stopped in its own checks, before starting the SPI utility.
    try:
        reason = target.capture(f'tail -n 3 {directory}/flash.log')
    except (click.ClickException, OSError, EOFError, SSHException):
        reason = ''
    raise click.ClickException(f'Checks on the board stopped the update before programming. This run wrote nothing to SPI. '
                               f'{reason or "See the log."}\nResolve this, then run the command again. '
                               f'Log: {directory}/flash.log')


def verify_boot(ip, passwd, before, state):
    deadline = time.monotonic() + 180
    problem = ''
    while time.monotonic() < deadline:
        time.sleep(5)
        peer = None
        try:
            peer = Target(ip, passwd, strict=True)
            if peer.capture(PROBES['boot_id']) == before['boot_id']:
                continue
            after, boot = snapshot(peer)
        except click.ClickException as exc:
            # Commands and boot state may not be ready while the board is still starting.
            problem = ' Last check: ' + exc.message
            continue
        except (OSError, EOFError, SSHException):
            continue
        finally:
            if peer:
                peer.close()
        if (any(after[k] != before[k] for k in ('serial', 'model', 'hwrevision'))
                or any(boot[k] != state[k] for k in ('running slot', 'active version', 'fallback version'))):
            raise click.ClickException('Unexpected device or OS slots after reboot. Contact support.')
        click.echo(f"Running tRoot after reboot: {after['current']}")
        old_release, old_build = version(before['current'])
        new_release, new_build = version(after['current'])
        if new_release < old_release or new_build <= old_build:
            raise click.ClickException('No newer tRoot build observed. Check the running firmware before proceeding.')
        click.echo('Verified normal boot and unchanged OS slot and versions. '
                   'Compare the reported tRoot build with the intended release.')
        return
    raise click.ClickException('Could not verify activation after reboot. Inspect the board before proceeding.' + problem)


def update_troot(filename, ip, passwd, auto_confirm, accept_risk, dryrun, reboot):
    click.echo(WARNING)
    if Path(filename).suffix != '.be':
        raise click.UsageError('Expected a local tRoot .be file.')
    image = load_user_file(filename)
    target = Target(ip, passwd, strict=True)
    try:
        target.run(PREFLIGHT + LOCK)
        values, state = snapshot(target)
        version(values['current'])  # Require an identifiable running release before programming.
        label = f"{ip or 'local'} ({values['model']}, serial {values['serial']}, hardware {values['hwrevision']})"
        click.echo(f"Target: {label}\neLxr: {state['active version']} slot {state['running slot']}\n"
                   f"Current tRoot: {values['current']}\nTarget build unknown from raw blob\n"
                   f"Source: {image.path} ({image.size} bytes) SHA-256 {image.sha256}\nAutomatic reboot: {reboot}")
        if dryrun:
            click.echo('Dry run complete. No flash or reboot.')
            return
        if auto_confirm:
            if not accept_risk:
                raise click.UsageError('--yes also requires --accept-troot-risk for standalone SPI programming.')
        else:
            click.confirm(f'Accept boot failure risk and program tRoot on {label}?', default=False, abort=True)
        program(target, image, values)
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
        verify_boot(ip, passwd, values, state)
