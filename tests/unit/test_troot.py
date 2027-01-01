"""Standalone eLxr SPI updates. All hardware operations are simulated."""
import hashlib
import os
import shlex
import subprocess
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner
from sima_cli.cli import main
from sima_cli.update import swu, troot
from sima_cli.update.rootfs import FALLBACK_IDENTITY_SCRIPT, ROOT_IDENTITY_SCRIPT
from sima_cli.update.swu_target import Target

STATE = """active slot: A
running slot: A
fallback slot: B
active version: 3.0.1_master_B1234
fallback version: 3.0.0_master_B1111
slots valid: A, B
next-boot slot (CB): A
upgrade_available: no
rolled back: no
boot mode: normal boot"""
VALUES = dict(serial='401234', model='Modalix', hwrevision='rev1', tool_sha256='b' * 64,
              current='release: 3.3.0\ngit:     Release-2.1.3-3-g1831c9b354-dir\nbuild:   20261201-110000', boot_id='first', state=STATE)
DEST = 'release: 3.3.0\ngit:     Release-2.1.3-3-g1831c9b354-dir\nbuild:   20261202-181622'
BOARD = ('modalix', '3.0.1', '', False, 'elxr')


@pytest.fixture
def release(tmp_path):
    path = tmp_path / 'troot_blob.be'
    path.write_bytes(b'test firmware')
    return path


def board(values=VALUES):
    device = MagicMock()
    outputs = {cmd: values[name] for name, cmd in troot.PROBES.items()}
    device.run.return_value = ''
    device.capture.side_effect = outputs.__getitem__
    return device


@pytest.mark.parametrize('name,data', [('missing.be', None), ('empty.be', b''), ('system.swu', b'bad')])
def test_bad_file_stops_before_programming(tmp_path, name, data):
    path = tmp_path / name
    if data is not None:
        path.write_bytes(data)
    with patch.object(troot, 'Target') as connect, pytest.raises(click.ClickException):
        troot.update_troot(str(path), None, '', True, True, False, False)
    connect.assert_not_called()


@pytest.mark.parametrize('field', ['serial', 'model', 'hwrevision', 'tool_sha256', 'current', 'boot_id'])
def test_missing_identity_stops_before_programming(release, field):
    with patch.object(troot, 'Target', return_value=board(dict(VALUES, **{field: ''}))), \
            patch.object(troot, 'program') as program, pytest.raises(click.ClickException):
        troot.update_troot(str(release), None, '', True, True, False, False)
    program.assert_not_called()


@pytest.mark.parametrize('report', [
    'fallback state: incomplete install',
    'fallback state: in use (mounted)',
    'fallback update: last update not confirmed',
])
def test_unusable_fallback_stops_before_programming(release, report):
    # Both slots still have valid bits and version strings.
    device = board(dict(VALUES, state=STATE + '\n' + report))
    with patch.object(troot, 'Target', return_value=device), patch.object(troot, 'program') as program:
        with pytest.raises(click.ClickException, match='Inactive slot B is not usable') as error:
            troot.update_troot(str(release), None, '', auto_confirm=True, accept_risk=True,
                               dryrun=False, reboot=True)
    assert report.split(': ', 1)[1] in str(error.value)
    program.assert_not_called()
    device.transfer.assert_not_called()
    device.run.assert_called_once_with(troot.PREFLIGHT + troot.LOCK)
    device.close.assert_called_once()


@pytest.mark.parametrize('old,new', [
    ('normal boot', 'rollback boot'), ('rolled back: no', 'rolled back: yes'),
    ('upgrade_available: no', 'upgrade_available: yes'), ('A, B', 'A'),
    ('running slot: A', 'running slot: B'), ('next-boot slot (CB): A', 'next-boot slot (CB): B'),
])
def test_unhealthy_state(old, new):
    with pytest.raises(click.ClickException):
        troot.snapshot(board(dict(VALUES, state=STATE.replace(old, new))))


RAW_STATE = 'running slot: A\nnext-boot slot (CB): A\nslots valid: A,B\nupgrade_available: no\nnormal boot'
ACTIVE = 'active slot: A\nfallback slot: B\nactive version: 3.0.1_master_B1234'
FALLBACK = 'fallback slot: B\nfallback version: 3.0.0_master_B1111'


def raw_board(state=RAW_STATE, active=ACTIVE, fallback=FALLBACK):
    """A board whose simaai-ab-info reports boot control only."""
    device = board(dict(VALUES, state=state))
    device.run.side_effect = lambda script, **_: {
        ROOT_IDENTITY_SCRIPT: active, FALLBACK_IDENTITY_SCRIPT: fallback}.get(script, '')
    return device


def test_missing_slot_identity_is_supplemented(release, capsys):
    device = raw_board()
    values, state = troot.snapshot(device)
    assert values['state'] == RAW_STATE  # The locked recheck compares this with the board's raw output.
    assert (state['running slot'], state['active version'], state['fallback version']) == (
        'A', '3.0.1_master_B1234', '3.0.0_master_B1111')
    with patch.object(troot, 'Target', return_value=device):
        troot.update_troot(str(release), None, '', False, False, True, False)
    assert 'Dry run complete' in capsys.readouterr().out


@pytest.mark.parametrize('changes', [
    {'active': ''}, {'fallback': ''}, {'active': ACTIVE.replace('slot: A', 'slot: B')},
    {'fallback': FALLBACK.replace('slot: B', 'slot: A')},
    {'state': RAW_STATE.replace('normal boot', 'rollback boot')},
    {'state': RAW_STATE.replace('\nnormal boot', '')},
    {'state': RAW_STATE.replace('normal boot', 'not a normal boot')},
    {'state': RAW_STATE + '\nboot mode: rollback boot'},
    {'state': RAW_STATE + '\nrolled back: yes'},
    {'state': RAW_STATE.replace('A,B', 'A')},
])
def test_supplemented_state_must_still_be_healthy(changes):
    with pytest.raises(click.ClickException):
        troot.snapshot(raw_board(**changes))


@pytest.mark.parametrize('remote', [True, False])
@pytest.mark.parametrize('options,answer,success,write', [
    (['--dryrun', '--reboot'], '', True, False), ([], '\n', False, False),
    (['-y'], '', False, False), (['-y', '--accept-troot-risk'], '', True, True),
    (['--reboot'], 'y\n', True, True),
])
def test_cli(release, remote, options, answer, success, write):
    path = release
    device = board()
    args = ['update', '-t', '--troot_file', str(path)] + options
    if remote:
        args += ['--ip', '192.0.2.1']
    with patch('sima_cli.cli.check_for_update', return_value=False), \
            patch('sima_cli.cli.is_devkit_running_elxr', return_value=not remote), \
            patch('sima_cli.update.remote.get_remote_board_info', return_value=BOARD), \
            patch('sima_cli.update.local.get_local_board_info', return_value=BOARD), \
            patch.object(troot, 'Target', return_value=device) as connect, \
            patch.object(troot, 'program') as program, patch.object(troot, 'verify_boot') as verify, \
            patch.object(swu, 'update_system') as ota, patch('sima_cli.cli.perform_update') as legacy:
        result = CliRunner().invoke(main, args, input=answer, obj={})
    assert (result.exit_code == 0) == success, result.output
    assert 'External SPI recovery' in result.output and '401234' in result.output
    assert 'cannot verify its signature' in result.output and 'downgrade' in result.output
    assert hashlib.sha256(path.read_bytes()).hexdigest() in result.output
    assert not any('.pem' in c.args[0] for c in device.run.call_args_list)
    assert connect.call_args.kwargs['strict']
    assert program.call_count == int(write)
    reboot = write and '--reboot' in options
    assert verify.called == (remote and reboot)
    assert any('/sbin/reboot' in call.args[0] for call in device.run.call_args_list) == reboot
    ota.assert_not_called()
    legacy.assert_not_called()
    device.close.assert_called_once()


def test_yocto_conversion_keeps_legacy_path():
    with patch('sima_cli.cli.check_for_update', return_value=False), \
            patch('sima_cli.cli.is_devkit_running_elxr', return_value=False), \
            patch('sima_cli.cli.resolve_version', return_value='2.1.3'), \
            patch('sima_cli.update.remote.get_remote_board_info',
                  return_value=('modalix', '1.8.0', '', False, 'yocto')), \
            patch('sima_cli.cli.perform_update') as legacy, patch.object(troot, 'program') as flash:
        result = CliRunner().invoke(main, ['update', '-t', '--ip', '192.0.2.1', '-v', '2.1.3'], obj={})
    assert result.exit_code == 0, result.output
    assert legacy.call_args.kwargs['troot_only']
    flash.assert_not_called()


@pytest.mark.parametrize('local', [True, False])
def test_elxr_2_without_file_keeps_legacy_path(local):
    info = 'sima_cli.update.local.get_local_board_info' if local else 'sima_cli.update.remote.get_remote_board_info'
    with patch('sima_cli.cli.check_for_update', return_value=False), \
            patch('sima_cli.cli.is_devkit_running_elxr', return_value=local), \
            patch('sima_cli.cli.resolve_version', return_value='2.1.3'), \
            patch(info, return_value=('modalix', '2.1.3', '', False, 'elxr')), \
            patch('sima_cli.cli.perform_update') as legacy, patch.object(troot, 'program') as flash:
        result = CliRunner().invoke(main, ['update', '-t'] + ([] if local else ['--ip', '192.0.2.1']), obj={})
    assert result.exit_code == 0, result.output
    assert ('this setting is ignored' in result.output) == local
    legacy.assert_called_once()
    flash.assert_not_called()


@pytest.mark.parametrize('info', [('modalix', '1.8.0', '', False, 'yocto'),
                                  ('modalix', '2.1.3', '', False, 'elxr'),
                                  ('other', '3.0.1', '', False, 'elxr'), ('', '', '', False, '')])
def test_blob_never_falls_through(info):
    with patch('sima_cli.update.remote.get_remote_board_info', return_value=info), \
            pytest.raises(click.ClickException):
        swu.handle_update(None, ip='192.0.2.1', troot_only=True, troot_file='a.be')


@pytest.mark.parametrize('outcome', ['failed', 'timeout', 'disconnect', 'verified'])
def test_detached_worker_never_replays(release, outcome):
    image = troot.load_user_file(str(release))
    device = MagicMock()
    device.run.return_value = ''
    device.capture.side_effect = ['/tmp/sima-troot.12345678', '/run/sima-troot.12345678',
                                  EOFError() if outcome == 'disconnect' else outcome]
    with patch.object(troot.time, 'sleep'), patch.object(troot.time, 'monotonic',
                                                       side_effect=[0, 301 if outcome == 'timeout' else 1]):
        if outcome == 'verified':
            troot.program(device, image, VALUES)
        else:
            with pytest.raises(click.ClickException, match='Do not reboot or retry'):
                troot.program(device, image, VALUES)
    device.transfer.assert_called_once_with(image.path, '/tmp/sima-troot.12345678/blob')
    launches = [c.args[0] for c in device.run.call_args_list if 'systemd-run' in c.args[0]]
    assert len(launches) == 1 and image.sha256 in launches[0]


@pytest.mark.parametrize('failure', ['busy', 'changed', 'checksum', 'exit', 'readback', None])
def test_worker_executes_only_verified_blob(tmp_path, monkeypatch, failure):
    # Run the actual shell logic with a stub utility and private fake paths.
    path = tmp_path / 'troot_blob.be'
    path.write_bytes(b'test')
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if failure == 'checksum':
        path.write_bytes(b'changed')
    fake = tmp_path / 'fake-tool'
    fake.write_text('#!/bin/sh\necho called >>calls\n' +
                    ('exit 1' if failure == 'exit' else
                     'echo incomplete' if failure == 'readback' else
                     'echo "SPI upgrade verified (4 bytes). reboot to apply"'))
    fake.chmod(0o700)
    monkeypatch.setattr(troot, 'TOOL', shlex.quote(str(fake)))
    monkeypatch.setattr(troot, 'PROBES', {'state': 'echo changed' if failure == 'changed' else 'echo ok'})
    worker = troot.flash_script(str(tmp_path), {'state': 'ok'}, digest, 4)
    worker = worker.replace('/run/lock/sima-cli-swupdate.lock', './lock').replace(
        '/run/sima-cli-troot-attempt', './attempt')
    stubs = 'flock() { return 0; }\npgrep() { return %d; }\n' % (0 if failure == 'busy' else 1)
    result = subprocess.run(['/bin/sh', '-c', stubs + worker], cwd=tmp_path)
    assert (result.returncode == 0) == (failure is None), (tmp_path / 'flash.log').read_text()
    assert (tmp_path / 'result').read_text().strip() == (
        'verified' if failure is None else 'failed' if failure in ('exit', 'readback') else 'not-written')
    assert (tmp_path / 'attempt').exists() == (failure in ('exit', 'readback', None))
    assert (tmp_path / 'calls').exists() == (failure in ('exit', 'readback', None))


@pytest.mark.parametrize('changes', [{'serial': 'other'}, {'current': VALUES['current']},
                                     {'current': DEST.replace('3.3.0', '3.2.1')},
                                     {'state': STATE.replace('3.0.1', '3.0.2')}, {}])
def test_verify_activation(changes):
    after = dict(VALUES, boot_id='second', current=DEST)
    after.update(changes)
    with patch.object(troot, 'Target', side_effect=[board(), board(after)]), \
            patch.object(troot.time, 'sleep'):
        args = ('192.0.2.1', '', VALUES, troot.parse_state(STATE))
        if changes:
            with pytest.raises(click.ClickException, match='Unexpected|No newer'):
                troot.verify_boot(*args)
        else:
            troot.verify_boot(*args)


def test_unreachable_board_never_enters_legacy_update():
    with patch('sima_cli.update.remote.get_remote_board_info', return_value=('', '', '', False, '')), \
            pytest.raises(click.ClickException, match='Cannot identify'):
        swu.handle_update(None, ip='192.0.2.1', troot_only=True)


def test_strict_ssh_loads_known_hosts_without_auto_accepting():
    from sima_cli.update.remote import init_ssh_session
    with patch('sima_cli.update.remote.paramiko.SSHClient') as client:
        init_ssh_session('192.0.2.1', strict=True)
    client.return_value.load_system_host_keys.assert_called_once()
    client.return_value.set_missing_host_key_policy.assert_not_called()


@pytest.mark.parametrize('log', ['Another update is running', OSError('connection lost')])
def test_stop_before_programming_says_nothing_was_written(release, log):
    device = MagicMock()
    device.capture.side_effect = ['/tmp/sima-troot.12345678', '/run/sima-troot.12345678', 'not-written', log]
    with patch.object(troot.time, 'sleep'), pytest.raises(click.ClickException) as error:
        troot.program(device, troot.load_user_file(str(release)), VALUES)
    assert 'This run wrote nothing to SPI' in error.value.message
    assert 'Do not reboot' not in error.value.message
    assert '/run/sima-troot.12345678/flash.log' in error.value.message
    if isinstance(log, str):
        assert log in error.value.message


def test_verify_boot_waits_for_commands_that_are_not_ready():
    starting = board(dict(VALUES, boot_id='second', current=DEST))
    ready = starting.capture.side_effect

    def not_ready(cmd):
        if cmd == troot.PROBES['state']:
            raise click.ClickException('Target command failed (exit 1).')
        return ready(cmd)

    starting.capture.side_effect = not_ready
    with patch.object(troot, 'Target', side_effect=[
            starting, board(dict(VALUES, boot_id='second', current=DEST))]) as connect, \
            patch.object(troot.time, 'sleep'):
        troot.verify_boot('192.0.2.1', '', VALUES, troot.parse_state(STATE))
    assert connect.call_count == 2
    starting.close.assert_called_once()


def test_verify_boot_reports_the_last_failed_check():
    unhealthy = board(dict(VALUES, boot_id='second', state=STATE.replace('rolled back: no', 'rolled back: yes')))
    with patch.object(troot, 'Target', return_value=unhealthy), patch.object(troot.time, 'sleep'), \
            patch.object(troot.time, 'monotonic', side_effect=[0, 1, 181]), \
            pytest.raises(click.ClickException, match='Could not verify activation.*Rollback state is unhealthy'):
        troot.verify_boot('192.0.2.1', '', VALUES, troot.parse_state(STATE))


@pytest.fixture
def noisy_target(tmp_path, monkeypatch):
    """A local Target whose sudo and probes warn on stderr, as boards without a hosts entry do."""
    tools = tmp_path / 'noisy'
    tools.mkdir()
    (tools / 'sudo').write_text('#!/bin/sh\necho "sudo: unable to resolve host modalix" >&2\n'
                                'shift 3\ncat >/dev/null\nexec "$@"\n')
    (tools / 'sha256sum').write_text(
        "#!/bin/sh\n[ \"$1\" != -- ] || shift\nexec python3 -c 'import hashlib,sys; "
        'print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest(), sys.argv[1])\' "$1"\n')
    for name in ('flock', 'pgrep'):
        (tools / name).write_text(f'#!/bin/sh\nexit {int(name == "pgrep")}\n')
    for tool in tools.iterdir():
        tool.chmod(0o755)
    monkeypatch.setenv('PATH', f'{tools}:{os.environ["PATH"]}')
    return Target()


def test_stderr_warnings_do_not_change_the_inspected_values(noisy_target, tmp_path, monkeypatch):
    probes = {}
    for name, value in VALUES.items():
        (tmp_path / name).write_text(value + '\n')
        probes[name] = f'echo "{name} warning" >&2; cat {shlex.quote(str(tmp_path / name))}'
    monkeypatch.setattr(troot, 'PROBES', probes)
    values, _ = troot.snapshot(noisy_target)
    assert values == VALUES
    script = troot.recheck(values).replace('/run/lock/sima-cli-swupdate.lock', str(tmp_path / 'lock'))
    noisy_target.run(script)
    (tmp_path / 'boot_id').write_text('second\n')
    with pytest.raises(click.ClickException, match='boot_id changed since inspection'):
        noisy_target.run(script)


def test_transfer_checksum_ignores_stderr_warnings(noisy_target, release, tmp_path):
    noisy_target.transfer(str(release), str(tmp_path / 'copy'))
    assert (tmp_path / 'copy').read_bytes() == release.read_bytes()


def test_capture_keeps_failures_and_empty_output(noisy_target):
    assert noisy_target.capture('true') == ''
    with pytest.raises(click.ClickException, match='(?s)exit 1.*details'):
        noisy_target.capture('set -eu; echo details >&2; false; echo unreachable')
