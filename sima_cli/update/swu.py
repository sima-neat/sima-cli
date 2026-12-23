"""Full signed A/B system updates on eLxr 3.0+, locally or through SSH."""
import os
import hashlib
import json
import re
import shlex
import tempfile
import time
from urllib.parse import unquote, urlparse

import click
import requests
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn

from sima_cli.download import download_file_from_url
from sima_cli.update.ab_state import inspect_target, rollback_blocker
from sima_cli.update.overlay import inspect_overlay, package_identity_label
from sima_cli.update.swu_artifacts import (
    release_tuple, resolve_bundle, bundle_size, is_mirror_source, fallback_for_bundle,
)
from sima_cli.update.swu_target import Target
from sima_cli.update.staging import SPACE_MARGIN, expand_tmpfs, check_tmpfs_memory
from sima_cli.update.rootfs import ROOT_DEVICE_SCRIPT
from sima_cli.update.swu_certificate import load_certificate, certificate_source

ELXR_3_CONVERSION_DOC_URL = "https://developer.sima.ai/hardware/reference/tech-notes/convert-2-1-3-to-3-0-0"


BOARD_CA = '/etc/swupdate/swupdate.crt'

# Reads the first two cpio members of fd 3 and checks sw-description itself: swupdate
# (wolfSSL) checks an attached .sig against its own content, so a public .sig is a keyless forgery.
VERIFY_SCRIPT = r'''fail() { echo "$bundle: $*" >&2; exit 1; }
exec 3<"$bundle"
t=$(mktemp -d)
# member <name> <n>: copy the next cpio newc member of fd 3 to $t/<name>.m, its data to $t/<name>.
member() {
    dd bs=110 count=1 iflag=fullblock status=none <&3 >"$t/$1.m" || fail "cannot read member $2"
    grep -Eq '^07070[12][0-9A-Fa-f]{104}$' "$t/$1.m" || fail "member $2 is not cpio newc"
    ns=$((0x$(cut -c95-102 "$t/$1.m"))) sz=$((0x$(cut -c55-62 "$t/$1.m")))
    o=$(((ns + 113) / 4 * 4))
    [ "$ns" -eq $((${#1} + 1)) ] && [ "$sz" -le 1048576 ] || fail "member $2 must be $1"
    dd bs=$((o - 110 + (sz + 3) / 4 * 4)) count=1 iflag=fullblock status=none <&3 >>"$t/$1.m" ||
        fail "cannot read $1"
    printf '%s\0' "$1" | cmp -s -i 110:0 -n "$ns" "$t/$1.m" - || fail "member $2 must be $1"
    tail -c +$((o + 1)) "$t/$1.m" | head -c "$sz" >"$t/$1"
}
member sw-description 1
member sw-description.sig 2
openssl cms -cmsout -print -inform DER -in "$t/sw-description.sig" |
    awk '/^ *eContent:/ { n++; if (!/ <ABSENT>$/) bad = 1 }
         /^ *digestAlgorithm: *$/ { d++; getline; if (!/^ *algorithm: sha256 /) bad = 1 }
         END { exit bad || n != 1 || !d }' ||
    fail "sw-description.sig must be a detached sha256 signature"
verify() {
    openssl cms -verify -binary -inform DER -in "$t/sw-description.sig" -content "$t/sw-description" \
        -CAfile "$ca" -no-CApath -no-CAstore -partial_chain -purpose "$1" -out /dev/null
}
# The two signer purposes upstream swupdate accepts; a TLS certificate under the same CA is refused.
verify smimesign 2>"$t/err" || verify codesign 2>/dev/null || {
    cat "$t/err" >&2
    fail "sw-description does not verify against $ca; if it is signed under another CA, pass that CA with --signing-cert"
}
'''


def install_script(bundle, key, clean_overlay=False, staging=None, override=False, recovery_state=None):
    """override: key is an explicit --signing-cert and replaces the board's own CA."""
    if staging is not None:
        if not re.fullmatch(STAGING_PATTERN, staging) or bundle != staging + '/bundle.swu':
            raise ValueError('Cleanup requires the current update staging directory')
    recheck = ''
    if recovery_state is not None:
        # The bundle download can take minutes. Recheck the rollback snapshot under the install lock.
        recheck = ('current=$(simaai-ab-info)\n'
                   'test "$current" = ' + shlex.quote(recovery_state.rstrip('\n')) +
                   " || { echo 'A/B state changed. Run update --inspect before retrying.'; exit 1; }\n")
    cleanup = ''
    if staging is not None:
        cleanup = (
            '\n# Remove the operation download before returning to the client.\n'
            + 'rm -rf -- ' + shlex.quote(staging)
            + " || printf '%s\\n' " + shlex.quote('Staging cleanup deferred: ' + staging) + ' >&2\n'
        )
    if override:
        ca = 'ca=' + shlex.quote(key) + '\n'
    else:
        ca = 'ca=' + BOARD_CA + '\n[ -s "$ca" ] || ca=' + shlex.quote(key or '') + '\n'
    ca += '''[ -n "$ca" ] || { echo 'No certificate to verify the bundle against'; exit 1; }\n'''
    # swupdate reads the two members verified here, then the rest, which they pin by sha256.
    command = ('cat "$t/sw-description.m" "$t/sw-description.sig.m" - <&3 | '
               + ('SWUPDATE_CLEAN_OVERLAY=1 ' if clean_overlay else '')
               + 'swupdate -v -i /dev/stdin -k "$ca" -e update,full')
    return r'''set -eu
exec 9>/run/lock/sima-cli-swupdate.lock
flock -n 9 || { echo 'Another sima-cli update is running'; exit 1; }
if pgrep -x swupdate >/dev/null; then
    echo 'SWUpdate is already running; inspect it before starting another install'; exit 1
fi
''' + recheck + r'''state=$(simaai-trootctl get-active-slot)
if ! printf '%s\n' "$state" | grep -Eq 'upgrade_available[[:space:]]*:[[:space:]]*no([,[:space:]]|$)'; then
    # A factory control block is the supported initial state before the first A/B update.
    if printf '%s\n' "$state" | grep -Eq 'upgrade_available[[:space:]]*:' ||
       ! printf '%s\n' "$state" | grep -Eq '^control block[[:space:]]*:[[:space:]]*blank/invalid -> factory \(boots slot A\)$' ||
       ! printf '%s\n' "$state" | grep -Eq '^running slot[[:space:]]*:[[:space:]]*A[[:space:]]*$' ||
       ! simaai-trootctl rollback-status | grep -q 'normal boot'; then
        echo 'An update is pending or commit state is unknown; inspect before retrying'; exit 1
    fi
fi
monitor=
t=
cleanup() {
    if [ -n "$monitor" ]; then kill "$monitor" 2>/dev/null || true; wait "$monitor" 2>/dev/null || true; fi
    if [ -n "$t" ]; then rm -rf -- "$t"; fi
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
bundle=''' + shlex.quote(bundle) + '\n' + ca + VERIFY_SCRIPT + r'''if command -v swupdate-progress >/dev/null; then
    swupdate-progress -w &
    monitor=$!
else
    echo 'SWUpdate progress monitor unavailable; streaming installer diagnostics'
fi
''' + command + cleanup


def reboot_script(expected_slot):
    """Verify pending activation again, then hand reboot off to the target."""
    if expected_slot not in ('A', 'B'):
        raise ValueError('Expected reboot slot must be A or B')
    return r'''set -eu
pending=$(simaai-trootctl get-active-slot)
if ! printf '%s\n' "$pending" | grep -Eq 'upgrade_available[[:space:]]*:[[:space:]]*yes([,[:space:]]|$)' ||
   ! printf '%s\n' "$pending" | grep -Eq ''' + shlex.quote(
        r'next-boot( slot)?( \(CB\))?[[:space:]]*:[[:space:]]*' +
        expected_slot + r'([,[:space:]]|$)') + r'''; then
    echo 'Pending activation could not be verified. Run update --inspect before rebooting.'
    exit 1
fi
nohup sh -c 'sleep 3; /sbin/reboot' >/dev/null 2>&1 </dev/null &
'''


def _source_build_id(source):
    """Return the official release or numeric platform build of an artifact source."""
    version = getattr(source, 'version', '')
    if re.fullmatch(r'\d+\.\d+\.\d+', version or ''):
        return version
    match = re.search(r'(?:^|[_-])B(\d+)(?:$|[_-])', version or '')
    return match.group(1) if match else None


def _overlay_has_package_state(report):
    """Whether an upper layer can shadow the target image's dpkg database."""
    packages = report.get('packages', {})
    if any(packages.get(key) for key in ('additional', 'changed', 'removed')):
        return True
    return any(entry.get('path') == '/var/lib/dpkg/status'
               for entry in report.get('entries', []))


def _overlay_reset_reason(report, source):
    """Explain why the selected image requires a clean package database."""
    if not _overlay_has_package_state(report):
        return None
    # Published eLxr artifacts encode the flavor in their basename.
    target = re.match(r'elxr-(securepalette|palette|minimal)-',
                      unquote(urlparse(source).path).rsplit('/', 1)[-1])
    metadata_flavor = report.get('package_flavors', {}).get('metadata')
    if target and metadata_flavor and target[1] != metadata_flavor:
        return (f'The selected image flavor is {target[1]}, but the overlay package '
                f'database is from {metadata_flavor}.')
    metadata_build = report.get('package_builds', {}).get('metadata')
    if not metadata_build:
        return None
    target_build = _source_build_id(source)
    if target_build == metadata_build:
        return None
    if target_build:
        return ('The selected image is %s, but the overlay package metadata is %s.' %
                (package_identity_label(target_build), package_identity_label(metadata_build)))
    return ('The selected image build could not be identified, while the overlay contains '
            'package metadata for %s.' % package_identity_label(metadata_build))


def _print_overlay_reset_panel(reason):
    """Explain the clean-overlay choice before presenting its short confirmation."""
    from rich.console import Console
    from rich.panel import Panel

    Console().print(Panel(
        reason + '\n\n'
        'The overlay contains APT/dpkg state tied to its original platform image. '
        'Keeping it can make package management incorrect after reboot.\n\n'
        'sima-cli will save an inventory under /data/.overlay-backup before resetting '
        'OverlayFS. After the upgrade, reinstall the packages and software that were '
        'previously stored in the overlay.',
        title='Overlay reset required', style='yellow', border_style='yellow', width=72))


def bundle_supports_overlay_cleanup(path):
    """Check the signed SWU payload for the platform cleanup contract."""
    with open(path, 'rb') as bundle:
        while True:
            header = bundle.read(110)
            if len(header) != 110 or header[:6] not in (b'070701', b'070702'):
                raise click.ClickException('Cannot inspect the SWU bundle for overlay-reset support.')
            try:
                size = int(header[54:62], 16)
                name_size = int(header[94:102], 16)
            except ValueError as exc:
                raise click.ClickException('The SWU archive header is invalid.') from exc
            name = bundle.read(name_size)
            if len(name) != name_size:
                raise click.ClickException('The SWU archive is truncated.')
            bundle.seek((-((110 + name_size) % 4)) % 4, os.SEEK_CUR)
            member = name[:-1].decode('utf-8', errors='replace')
            if member.endswith('update_modalix.sh'):
                data = bundle.read(size)
                if len(data) != size:
                    raise click.ClickException('The SWU archive is truncated.')
            else:
                data = b''
                bundle.seek(size, os.SEEK_CUR)
            bundle.seek((-(size % 4)) % 4, os.SEEK_CUR)
            if member == 'TRAILER!!!':
                return False
            if member.endswith('update_modalix.sh') and b'SWUPDATE_CLEAN_OVERLAY' in data:
                return True


def preserve_overlay_info(target, report, state, source):
    """Store a verified, content-free recovery inventory outside the overlay."""
    image_id = str(report.get('package_builds', {}).get('image', 'unknown'))
    metadata_id = str(report.get('package_builds', {}).get('metadata', 'unknown'))
    timestamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    backup_id = (f'{timestamp}-image-{package_identity_label(image_id)}-metadata-{package_identity_label(metadata_id)}-'
                 f'{time.time_ns()}')
    if not re.fullmatch(r'[A-Za-z0-9._-]+', backup_id):
        raise click.ClickException('Cannot construct a safe overlay backup identifier.')
    root = '/data/.overlay-backup'
    destination = root + '/' + backup_id
    source_text = str(source)
    source_url = urlparse(source_text)
    if source_url.scheme and source_url.netloc:
        source_text = source_url._replace(
            netloc=source_url.netloc.rsplit('@', 1)[-1], query='', fragment='').geturl()
    target.run(
        'set -eu; install -d -m 0700 -o "${SUDO_UID:-0}" -g "${SUDO_GID:-0}" '
        + shlex.quote(root) + ' ' + shlex.quote(destination)
    )
    manifest = {
        'schema': 1,
        'created_utc': timestamp,
        'purpose': ('sima-cli clean-overlay update inventory' if source_text
                    else 'sima-cli standalone overlay reset inventory'),
        'selected_bundle': source_text or None,
        'boot_state': {key: value for key, value in state.items() if key != 'raw'},
        'overlay': report,
        'contains_file_contents': False,
    }
    requested = [value.split()[0].split(':')[0]
                 for value in report.get('packages', {}).get('requested', [])]
    software_roots = sorted({
        ('/'.join(entry['path'].split('/')[:3])
         if entry['path'].startswith('/opt/') else
         '/'.join(entry['path'].split('/')[:4]))
        for entry in report.get('entries', [])
        if entry.get('category') == 'local software candidates'
    })
    guide = (
        'Overlay recovery inventory\n\n'
        'After reboot:\n'
        '1. Run sima-cli update --inspect and confirm image and package metadata agree.\n'
        '2. Reinstall explicitly installed packages: %s\n'
        '3. Reinstall software previously stored at: %s\n'
        '4. Review manifest.json for configuration, services, and hidden paths.\n\n'
        'This backup contains inventory metadata only; it does not contain file contents.\n'
        % (', '.join(requested) or 'none recorded', ', '.join(software_roots) or 'none recorded')
    )
    with tempfile.TemporaryDirectory(prefix='sima-cli-overlay-backup-') as temporary:
        manifest_path = os.path.join(temporary, 'manifest.json')
        guide_path = os.path.join(temporary, 'AFTER-REBOOT.txt')
        with open(manifest_path, 'w', encoding='utf-8') as output:
            json.dump(manifest, output, indent=2, sort_keys=True)
            output.write('\n')
        with open(guide_path, 'w', encoding='utf-8') as output:
            output.write(guide)
        target.transfer(manifest_path, destination + '/manifest.json')
        target.transfer(guide_path, destination + '/AFTER-REBOOT.txt')
    target.run(
        'set -eu; chmod 0600 ' + shlex.quote(destination + '/manifest.json') + ' '
        + shlex.quote(destination + '/AFTER-REBOOT.txt') + '; cd ' + shlex.quote(destination)
        + '; sha256sum manifest.json AFTER-REBOOT.txt > SHA256SUMS; sha256sum -c SHA256SUMS; '
        + 'ln -sfn ' + shlex.quote(backup_id) + ' ' + shlex.quote(root + '/latest')
    )
    return destination, requested, software_roots


def print_overlay_recovery_guidance(backup, requested, software_roots):
    click.echo('\nOverlay reset inventory saved at: ' + backup)
    click.echo('After reboot:')
    click.echo('  1. Run `sima-cli update --inspect` and confirm image and package metadata agree.')
    click.echo('  2. Reinstall explicitly installed packages: ' +
               (', '.join(requested) or 'none recorded'))
    click.echo('  3. Reinstall software previously stored at: ' +
               (', '.join(software_roots) or 'none recorded'))
    click.echo('  4. Review `AFTER-REBOOT.txt` and `manifest.json` in the backup directory.')
    click.echo('The backup contains inventory metadata only; it does not contain file contents.')


class InstallProgress:
    def __init__(self):
        self.progress = Progress(SpinnerColumn(), TextColumn('{task.description}'), BarColumn(), TaskProgressColumn())
        self.task = None

    def __enter__(self):
        self.progress.start()
        self.task = self.progress.add_task('Installing full system', total=None)
        return self

    def __call__(self, line):
        match = re.search(r'(\d+) of (\d+) (\d+)% \(([^)]*)\)', line)
        if match:
            step, total, percent = map(int, match.groups()[:3])
            if total > 0 and 1 <= step <= total and 0 <= percent <= 100:
                self.progress.update(self.task, description=f'Installing step {step}/{total}: {match.group(4)}',
                                     total=100, completed=percent)
                return
        if line.strip():
            self.progress.console.print(line, markup=False, highlight=False)

    def __exit__(self, *args):
        self.progress.stop()


def prepare_key(target, dryrun=False, signing_cert=None, internal=False):
    """Stage a freshly retrieved certificate on the target."""
    source = certificate_source(signing_cert, internal)
    if source is None:
        return None, None
    if signing_cert is None and target.run('test -s ' + BOARD_CA + ' && echo yes || true').strip() == 'yes':
        click.echo('Verifying against the DevKit certificate: ' + BOARD_CA)
        return None, None
    click.echo('Loading SWUpdate verification certificate: ' + source)
    certificate, not_before, not_after = load_certificate(source)
    try:
        target_time = int(target.run('date -u +%s').strip())
    except ValueError as exc:
        raise click.ClickException('Cannot read the DevKit clock; synchronize time before signed updates.') from exc
    if not not_before <= target_time <= not_after:
        raise click.ClickException(
            'The signing certificate is not valid at the DevKit system time. '
            'Synchronize the DevKit clock and check the certificate validity dates before updating.'
        )
    if dryrun:
        return None, None
    directory = target.run('mktemp -d /tmp/sima-cli-key.XXXXXXXX').strip()
    if not re.fullmatch(r'/tmp/sima-cli-key\.[A-Za-z0-9]+', directory):
        raise click.ClickException('Invalid temporary key directory returned by target.')
    path = directory + '/public.pem'
    try:
        target.run('set -eu; umask 077; printf %s ' + shlex.quote(certificate) + ' > ' + shlex.quote(path))
    except BaseException:
        target.run('rm -rf -- ' + shlex.quote(directory), check=False)
        raise
    return path, directory


def preflight(target, key):
    target.run('''set -eu
for tool in swupdate openssl cmp simaai-ab-info simaai-trootctl findmnt readlink sha256sum flock pgrep; do
    command -v "$tool" >/dev/null || { echo "Missing required tool: $tool"; exit 1; }
done
findmnt -n -M /data >/dev/null || { echo '/data must be mounted'; exit 1; }
''' + ROOT_DEVICE_SCRIPT + '''test -s /etc/hwrevision || { echo 'Hardware identity is missing'; exit 1; }
test "$(date +%Y)" -ge 2024 || { echo 'Set the system clock before signed updates'; exit 1; }
''' + ("test -s " + shlex.quote(key) + " || { echo 'SWUpdate verification key is missing'; exit 1; }" if key else ':'))
    state = inspect_target(target)
    if state.get('running slot') not in ('A', 'B') or state.get('active slot') != state.get('running slot'):
        raise click.ClickException('Cannot establish a consistent running A/B slot. Inspect the system before updating.')
    if state.get('rollback') == 'rollback':
        # This path always selects update,full. Partial updates cannot revive a retired slot.
        blocker = rollback_blocker(state)
        if blocker:
            raise click.ClickException(blocker)
    factory_boot = (state.get('factory') and state.get('running slot') == 'A'
                    and state.get('rollback') == 'normal'
                    and state.get('upgrade_available') == 'unknown')
    if state.get('upgrade_available', 'unknown').lower() != 'no' and not factory_boot:
        raise click.ClickException('An update is pending or its commit state is unknown. Resolve it before starting another update.')
    return state


STAGING_ROOTS = ('/tmp', '/data', '/media/nvme/swupdate')
STAGING_PATTERN = r'/(?:tmp|media/nvme/swupdate|data)/sima-cli-update\.[A-Za-z0-9]+'


def _available_space(target, root):
    output = target.run("set -eu; test -d " + shlex.quote(root) +
                        "; df -Pk " + shlex.quote(root) + " | tail -1 | awk '{print $4}'")
    try:
        return int(output.strip()) * 1024
    except ValueError as exc:
        raise click.ClickException(f'Cannot determine free staging space on {root}.') from exc


def _check_space(target, size, root='/data', allow_expand=False, dryrun=False):
    if _available_space(target, root) < size + SPACE_MARGIN:
        if root == '/tmp' and allow_expand and expand_tmpfs(target.run, size + SPACE_MARGIN, dryrun=dryrun):
            return
        raise click.ClickException(f'Insufficient {root} space: need {(size + SPACE_MARGIN) / 1024**3:.2f} GiB for the SWU bundle and staging margin.')


def _check_extraction_space(target, bundle_size, dryrun=False):
    # SWU is an uncompressed CPIO archive: its size bounds the extracted
    # members, including rootfs.ext4.gz. The raw handler decompresses that
    # member into the inactive block device, not a second ext4 file in /tmp.
    try:
        _check_space(target, bundle_size, '/tmp', allow_expand=True, dryrun=dryrun)
        check_tmpfs_memory(target.run, bundle_size + SPACE_MARGIN)
    except click.ClickException as exc:
        raise click.ClickException(
            f'Insufficient /tmp space for SWUpdate extraction: need '
            f'{(bundle_size + SPACE_MARGIN) / 1024**3:.2f} GiB free in addition to any '
            'staged bundle. Remove unneeded temporary files or old update bundles from /tmp, '
            'then retry. Freeing files in /data does not increase a RAM-backed /tmp. '
            + exc.format_message()
        ) from exc


def _select_staging_root(target, size, dryrun=False):
    failures = []
    for root in STAGING_ROOTS:
        try:
            if root == '/tmp':
                if size <= 0 or target.run('findmnt -n -M /tmp -o FSTYPE').strip() != 'tmpfs':
                    raise click.ClickException('RAM staging requires a dedicated tmpfs and a known bundle size.')
                # Keep both the staged SWU and its extracted members in RAM,
                # plus the normal system reserve. Check even if tmpfs is large.
                check_tmpfs_memory(target.run, size * 2 + SPACE_MARGIN)
            if root == '/media/nvme/swupdate':
                if dryrun:
                    target.run('findmnt -n -M /media/nvme >/dev/null')
                else:
                    click.echo('Preparing NVMe staging storage...')
                    target.run('''set -eu
if findmnt -n -M /media/nvme >/dev/null; then
    mount -o remount,rw /media/nvme
else
    test -b /dev/nvme0n1p1
    mkdir -p /media/nvme
    mount /dev/nvme0n1p1 /media/nvme
fi
findmnt -n -M /media/nvme >/dev/null
mkdir -p /media/nvme/swupdate''')
            # A dry run can assess the mounted parent without creating the staging root.
            check_root = '/media/nvme' if dryrun and root == '/media/nvme/swupdate' else root
            target.run('test -w ' + shlex.quote(check_root))
            _check_space(target, size * 2 if root == '/tmp' else size, check_root,
                         allow_expand=True, dryrun=dryrun)
            click.echo(f'Staging storage: {root}')
            return root
        except click.ClickException as exc:
            failures.append(f'{root}: {exc.format_message()}')
    raise click.ClickException(
        'No staging storage has enough usable space for this update.\n'
        f'Free up space in /data so at least {(size + SPACE_MARGIN) / 1024**3:.2f} GiB is available, '
        'then retry the update. Remove files you no longer need, such as old downloads '
        'or retained bundles from failed updates. No files were deleted automatically.\n'
        'Storage checks:\n' + '\n'.join('- ' + failure for failure in failures)
    )


def _reboot_and_verify(target, before, ip, passwd, expected=None):
    # Reboot is scheduled only after post-install inspection and cleanup finish.
    if not ip:
        click.echo('Reboot scheduled. Run sima-cli update --inspect after boot to check health confirmation.')
        return
    target.close()
    click.echo('Reboot scheduled; waiting for the updated slot and health confirmation...')
    deadline = time.monotonic() + 180
    observed = None
    with Progress(SpinnerColumn(), TextColumn('{task.description}')) as progress:
        progress.add_task('Waiting for board', total=None)
        while time.monotonic() < deadline:
            time.sleep(5)
            peer = None
            try:
                peer = Target(ip, passwd)
                state = inspect_target(peer, display=False)
                observed = state
                if state.get('rollback') == 'rollback':
                    raise click.ClickException('The board rolled back the update. Inspect the fallback and installer logs.')
                if state.get('running slot') != before.get('running slot') and state.get('running slot') in ('A', 'B'):
                    if state.get('upgrade_available', '').lower() == 'no' and state.get('rollback') == 'normal':
                        actual = state.get('active version', '').strip().strip('\"\'')
                        normalized_expected = re.sub(r'^(\d+\.\d+\.\d+)_(?:daily|custom|pre-release|release)_', r'\1_', expected or '')
                        if expected and actual != normalized_expected:
                            # A bare release version from -v (e.g. "3.0.1") has no build
                            # suffix, while the board reports a full build name
                            # (e.g. "3.0.1_master_B2798"). Accept any build of that version.
                            bare_release = re.fullmatch(r'\d+\.\d+\.\d+', expected or '')
                            if not (bare_release and actual.startswith(expected + '_')):
                                raise click.ClickException(f'Updated slot reports {actual or "unknown"}, expected {expected}. Inspect before retrying.')
                        inspect_target(peer)
                        click.echo('Updated slot is running and the board health service has committed the boot.')
                        return
            except click.ClickException:
                # A rollback observation is definitive; connection/command failures can be transient.
                if observed and (observed.get('rollback') == 'rollback' or
                                 (expected and observed.get('running slot') != before.get('running slot')
                                  and observed.get('upgrade_available') == 'no')):
                    raise
            except (OSError, EOFError):
                pass
            finally:
                if peer:
                    peer.close()
    if observed and observed.get('running slot') != before.get('running slot'):
        raise click.ClickException('New slot is running but health confirmation is still pending. Run update --inspect.')
    raise click.ClickException('Could not verify the new boot. Update state is unknown; inspect before retrying.')


def _artifact_request_error(error, internal):
    """Recognize HTTP errors even when the downloader wraps them."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, requests.RequestException):
            service = 'Artifactory' if internal else 'the bundle server'
            status = error.response.status_code if error.response is not None else None
            if status == 401:
                action = ('Run `sima-cli -i login` on this machine, then retry the update.'
                          if internal else 'Check your bundle-server credentials or log in with `sima-cli login`, then retry.')
                return f'{service} rejected authentication (HTTP 401). Your login may be missing or expired. {action}'
            if status == 403:
                action = ('Run `sima-cli -i login` to refresh your credentials. If access is still denied, ask your Artifactory administrator for permission.'
                          if internal else 'Check that your account has permission to download this bundle.')
                return f'Access to {service} was denied (HTTP 403). {action}'
            if status == 404:
                return f'The requested update artifact was not found on {service} (HTTP 404). Check the selected version or bundle URL.'
            if status is not None:
                return f'{service} returned HTTP {status} while accessing the update artifact. Retry later or contact the server administrator.'
            if isinstance(error, requests.Timeout):
                return f'The request to {service} timed out. Check your network or VPN connection, then retry.'
            return f'Unable to access {service}. Check your network or VPN connection and bundle URL, then retry.'
        error = error.__cause__ or error.__context__
    return None


def update_system(requested, board, ip=None, passwd='edgeai', internal=False,
                  auto_confirm=False, dryrun=False, reboot=False, signing_cert=None,
                  allow_external_fallback=False, verbose=False):
    target = Target(ip, passwd)
    source = ''
    staging = None
    key_directory = None
    installing = False
    complete = False
    reset_overlay = False
    overlay_backup = None
    phase = "checking the target"
    try:
        click.echo('Checking target and A/B state...')
        target.sync_clock(dryrun=dryrun)
        key, key_directory = prepare_key(target, dryrun=dryrun, signing_cert=signing_cert, internal=internal)
        before = preflight(target, key)
        recovering = before.get('rollback') == 'rollback'
        overlay_report = inspect_overlay(target, state=before, details=verbose)
        phase = "resolving the update bundle"
        source = resolve_bundle(requested, board, internal, allow_external_fallback=allow_external_fallback,
                                auto_confirm=auto_confirm)
        if not source:
            raise click.Abort()
        click.echo(f'Full-system bundle: {source}')
        reset_reason = _overlay_reset_reason(overlay_report, source)
        if reset_reason and not dryrun:
            if auto_confirm:
                reset_overlay = True
                click.echo(
                    reset_reason + ' --yes selected the '
                    'clean-overlay update automatically.'
                )
            else:
                _print_overlay_reset_panel(reset_reason)
                reset_overlay = click.confirm('Reset OverlayFS and continue?', default=True)
            if not reset_overlay:
                click.echo('Continuing without an overlay reset. The selected image will use the existing package metadata.')
        elif reset_reason:
            selection = '--yes would select a clean-overlay update automatically' if auto_confirm else 'an overlay reset would require confirmation'
            click.echo(f'Dry run: {reset_reason} {selection}; no backup or reset was performed.')
        local_source = urlparse(source).scheme not in ('http', 'https')
        phase = "checking the update bundle"
        try:
            size_hint = (source.size if is_mirror_source(source) and getattr(source, 'size', None)
                         else bundle_size(source, internal))
        except Exception as exc:
            fallback = fallback_for_bundle(source, board, exc) if internal and allow_external_fallback else None
            if fallback is None:
                raise
            source = fallback
            size_hint = source.size
        phase = "preparing staging storage"
        staging_root = _select_staging_root(target, size_hint, dryrun=dryrun)
        if dryrun:
            _check_extraction_space(target, size_hint, dryrun=True)
            ca = ('/tmp/<temporary-key>/public.pem' if signing_cert is not None
                  else BOARD_CA + ' if present, else the downloaded SiMa certificate')
            click.echo('Dry run: verify sw-description.sig of ' + staging_root + '/<staged-bundle>.swu against ' + ca
                       + ', then pipe it to: sudo swupdate -v -i /dev/stdin -k <that certificate> -e update,full')
            click.echo('No bundle installed or reboot scheduled.')
            return
        if not auto_confirm and not reset_overlay:
            click.confirm('Install the full system into the inactive slot?', default=False, abort=True)
        staging = target.run('set -eu; d=$(mktemp -d ' + shlex.quote(staging_root + '/sima-cli-update.XXXXXXXX') + '); chown "${SUDO_UID:-0}:${SUDO_GID:-0}" "$d"; printf "%s" "$d"').strip()
        if not re.fullmatch(STAGING_PATTERN, staging):
            raise click.ClickException('Invalid staging directory returned by target.')
        with tempfile.TemporaryDirectory(prefix='sima-cli-swu-', dir=None if ip else staging) as cache:
            if local_source:
                local = source
            else:
                phase = 'downloading the update bundle'
                click.echo('Downloading signed SWU bundle...')
                try:
                    local = download_file_from_url(source, cache, internal=internal and not is_mirror_source(source))
                except Exception as exc:
                    fallback = fallback_for_bundle(source, board, exc) if internal and allow_external_fallback else None
                    if fallback is None:
                        raise
                    source = fallback
                    if staging_root == '/tmp':
                        check_tmpfs_memory(target.run, source.size * 2 + SPACE_MARGIN)
                    _check_space(target, source.size * 2 if staging_root == '/tmp' else source.size,
                                 staging_root, allow_expand=True)
                    local = download_file_from_url(source, cache, internal=False)
                if is_mirror_source(source) and getattr(source, 'sha256', None):
                    click.echo('Verifying the daily mirror bundle size and SHA-256...')
                    digest = hashlib.sha256()
                    with open(local, 'rb') as bundle:
                        for chunk in iter(lambda: bundle.read(1024 * 1024), b''):
                            digest.update(chunk)
                    if os.path.getsize(local) != source.size or digest.hexdigest() != source.sha256:
                        raise click.ClickException(
                            'The daily mirror bundle failed size or SHA-256 verification. '
                            'No firmware was installed. Retry the download.'
                        )
            phase = "staging the update bundle"
            size = os.path.getsize(local)
            if not size:
                raise click.ClickException('The SWU bundle is empty.')
            if reset_overlay:
                if not bundle_supports_overlay_cleanup(local):
                    raise click.ClickException(
                        'The selected SWU bundle does not support the platform clean-overlay contract. '
                        'No backup was created and no firmware was installed.'
                    )
                phase = 'preserving the overlay inventory'
                click.echo('Preserving overlay recovery information...')
                overlay_backup = preserve_overlay_info(
                    target, overlay_report, before, source)
                click.echo('Verified overlay inventory: ' + overlay_backup[0])
            _check_space(target, size if ip or local_source else 0, staging_root, allow_expand=True)
            remote = staging + '/bundle.swu'
            click.echo('Staging and verifying bundle integrity...')
            target.transfer(local, remote, move=not ip and not local_source)
            phase = 'checking SWUpdate extraction space'
            _check_extraction_space(target, size)
            click.echo('Validating signature and installing the full inactive slot...')
            installing = True
            with InstallProgress() as progress:
                target.run(install_script(remote, key, clean_overlay=reset_overlay,
                                          staging=staging, override=signing_cert is not None,
                                          recovery_state=before['raw'] if recovering else None),
                           stream=progress)
            complete = True
        after = inspect_target(target)
        expected_slot = 'B' if before['running slot'] == 'A' else 'A'
        if after.get('next-boot', '').upper() != expected_slot or after.get('upgrade_available', '').lower() != 'yes':
            raise click.ClickException('SWUpdate exited successfully, but pending activation could not be verified. Run update --inspect before rebooting.')
        if recovering and (after.get('rollback') != 'normal' or after.get('validity A') != 'valid'
                           or after.get('validity B') != 'valid'):
            raise click.ClickException('Cannot verify that both slots were restored. Run update --inspect before rebooting.')
        click.echo('Full system installed. Reboot required; the new slot is not yet health-confirmed.')
        if reboot:
            expected = getattr(source, 'version', None)
            parts = urlparse(source).path.split('/')
            if 'bsp' in parts:
                index = parts.index('bsp') + 2
                if index < len(parts) and release_tuple(parts[index]):
                    expected = parts[index]
            target.run('rm -rf -- ' + shlex.quote(staging))
            staging = None
            if key_directory:
                target.run('rm -rf -- ' + shlex.quote(key_directory))
                key_directory = None
            target.run(reboot_script(expected_slot))
            _reboot_and_verify(target, before, ip, passwd, expected=expected)
        if overlay_backup:
            print_overlay_recovery_guidance(*overlay_backup)
    except (KeyboardInterrupt, Exception) as exc:
        if isinstance(exc, click.ClickException):
            raise
        if not installing:
            artifact_error = _artifact_request_error(exc, internal and not is_mirror_source(source))
            if artifact_error:
                raise click.ClickException(artifact_error + ' No firmware was installed.') from exc
            if isinstance(exc, (KeyboardInterrupt, EOFError, OSError)):
                raise click.ClickException(
                    f'Update stopped while {phase}, before firmware installation started. '
                    'No firmware was installed. Check the host and target connection, then retry.'
                ) from exc
        elif isinstance(exc, (KeyboardInterrupt, EOFError, OSError)):
            raise click.ClickException('Update interrupted or connection lost. State is unknown; inspect the board before retrying.') from exc
        raise
    finally:
        if staging and re.fullmatch(STAGING_PATTERN, staging):
            if not installing or complete:
                try:
                    target.run('rm -rf -- ' + shlex.quote(staging))
                except Exception:
                    click.echo(f'Staging cleanup deferred: {staging}')
            else:
                click.echo(f'Installation did not finish cleanly. Retained bundle at {staging}; inspect before retrying.')
        if key_directory:
            try:
                target.run('rm -rf -- ' + shlex.quote(key_directory))
            except Exception:
                click.echo(f'Temporary key cleanup deferred: {key_directory}')
        target.close()


def handle_update(requested, ip=None, passwd='edgeai', internal=False, auto_confirm=False,
                  dryrun=False, reboot=False, inspect=False,
                  force=False, troot_only=False, flavor='auto', local_elxr=False,
                  signing_cert=None, verbose=False, swap=False, reset_overlay=False,
                  troot_file=None, accept_troot_risk=False):
    """Return False for legacy platforms; handle all eLxr 3.0+ operations here."""
    if troot_file is not None or accept_troot_risk:
        if not troot_only or not (ip or local_elxr) or inspect or swap or reset_overlay:
            raise click.UsageError('Standalone tRoot programming requires a local eLxr 3.0+ DevKit or --ip.')
    if not (ip or local_elxr or inspect or swap or reset_overlay):
        if signing_cert is not None:
            raise click.ClickException('--signing-cert requires a local eLxr 3.0+ DevKit or --ip.')
        return False
    if ip:
        from sima_cli.update.remote import get_remote_board_info
        info = (get_remote_board_info(ip, passwd, strict=True) if troot_file is not None
                else get_remote_board_info(ip, passwd))
    else:
        from sima_cli.update.local import get_local_board_info
        info = get_local_board_info()
    board, version, _, _, fwtype = info
    board, fwtype = board.strip().strip('\"\''), fwtype.strip().strip('\"\'').lower()
    running = release_tuple(version, image_revision=True)
    requested_release = release_tuple(requested)
    if reset_overlay:
        if fwtype != 'elxr' or not running or running < (3, 0, 0) or board != 'modalix':
            raise click.ClickException('Overlay reset requires a reachable Modalix eLxr 3.0+ board.')
        from sima_cli.update.reset_overlay import reset_system_overlay
        reset_system_overlay(ip=ip, passwd=passwd, auto_confirm=auto_confirm,
                             dryrun=dryrun, reboot=reboot, verbose=verbose)
        return True
    if swap:
        if fwtype != 'elxr' or not running or running < (3, 0, 0) or board != 'modalix':
            raise click.ClickException('Slot swapping requires a reachable Modalix eLxr 3.0+ board.')
        from sima_cli.update.swap import swap_slots
        swap_slots(ip=ip, passwd=passwd, auto_confirm=auto_confirm,
                   dryrun=dryrun, reboot=reboot, verbose=verbose)
        return True
    if inspect:
        if fwtype != 'elxr' or not running or running < (3, 0, 0):
            raise click.ClickException('A/B inspection requires a reachable eLxr 3.0+ board.')
        target = Target(ip, passwd)
        try:
            state = inspect_target(target)
            inspect_overlay(target, state=state, details=verbose)
        finally:
            target.close()
        return True
    if troot_only and (not board or not fwtype):
        raise click.ClickException('Cannot identify the tRoot target. Check connectivity and SSH host keys.')
    if fwtype == 'elxr' and not running:
        raise click.ClickException('Cannot determine the target eLxr firmware version.')
    if fwtype != 'elxr' or running < (3, 0, 0):
        if troot_file is not None or accept_troot_risk or (fwtype == 'elxr' and troot_only):
            raise click.UsageError('Standalone tRoot programming requires eLxr 3.0+.')
        explicit_swu = bool(requested and unquote(urlparse(requested).path).lower().endswith('.swu'))
        if fwtype == 'elxr' and (explicit_swu or reboot or signing_cert is not None or
                                 (requested_release and requested_release >= (3, 0, 0))):
            raise click.ClickException(
                f'This DevKit is running eLxr {version.strip()}; this firmware version does not support '
                'the SWUpdate command. SWUpdate requires eLxr 3.0+ with the A/B layout. '
                f'To convert it to eLxr 3.0, follow {ELXR_3_CONVERSION_DOC_URL}'
            )
        if reboot or signing_cert is not None:
            raise click.ClickException('--reboot and --signing-cert require the eLxr 3.0+ SWUpdate flow.')
        return False
    if troot_only:
        from sima_cli.update.troot import update_troot
        if board != 'modalix' or not troot_file or requested or force or signing_cert is not None or flavor != 'auto':
            raise click.UsageError('On Modalix eLxr 3.0+, use --troot_only --troot_file PATH without OTA options.')
        update_troot(troot_file, ip, passwd, auto_confirm, accept_troot_risk, dryrun, reboot)
        return True
    if flavor == 'full':
        raise click.ClickException('eLxr 3.0+ does not support legacy --flavor full.')
    if requested_release and requested_release < (3, 0, 0):
        raise click.ClickException('A/B SWUpdate requires an eLxr 3.0+ bundle; use recovery for older layouts.')
    if board != 'modalix':
        raise click.ClickException(f'eLxr SWUpdate is not supported for board {board or "unknown"}.')
    update_system(requested, board, ip=ip, passwd=passwd, internal=internal,
                  auto_confirm=auto_confirm, dryrun=dryrun, reboot=reboot, signing_cert=signing_cert,
                  allow_external_fallback=force, verbose=verbose)
    return True
