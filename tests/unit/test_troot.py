"""Standalone eLxr SPI updates. All hardware operations are simulated."""
import hashlib
import json
import shlex
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sima_cli.cli import main
from sima_cli.update import swu, troot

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
    key = Ed25519PrivateKey.generate()
    pem = key.public_key().public_bytes(serialization.Encoding.PEM,
                                       serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    path = tmp_path / 'test blob.be'
    path.write_bytes(b'test firmware')
    metadata = {k: v for k, v in VALUES.items() if k not in ('state', 'boot_id')}
    metadata.update(schema='sima-troot-v1', sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                    platform='3.0.1_master_B1234', fallback='3.0.0_master_B1111', target=DEST)

    def sign(**changes):
        data = json.dumps(dict(metadata, **changes)).encode()
        Path(str(path) + '.json').write_bytes(data)
        Path(str(path) + '.json.sig').write_bytes(key.sign(data))
    sign()
    return path, pem, sign


def board(pem, values=VALUES):
    device = MagicMock()
    outputs = {cmd: values[name] for name, cmd in troot.PROBES.items()}
    outputs[f'cat {troot.KEY}'] = pem
    device.run.side_effect = lambda cmd: outputs.get(cmd, '')
    return device


@pytest.mark.parametrize('change', [
    {'serial': 'other'}, {'model': 'other'}, {'hwrevision': 'other'}, {'tool_sha256': 'x'},
    {'current': 'other'}, {'platform': 'other'}, {'fallback': 'other'}, {'target': 'unknown'},
    {'target': 'release: 3.2.1\nbuild: 20261210-090000'}, {'target': VALUES['current']},
    {'target': 'release: 3.3.1\nbuild: 20261101-000000'}, {'sha256': '0' * 64},
])
def test_signed_but_unqualified(release, change):
    path, pem, sign = release
    sign(**change)
    with pytest.raises(click.ClickException):
        troot.verify_release(path, pem, *troot.snapshot(board(pem)))


@pytest.mark.parametrize('suffix', ['', '.json', '.json.sig'])
def test_modified_release_rejected(release, suffix):
    path, pem, _ = release
    Path(str(path) + suffix).write_bytes(b'invalid')
    with pytest.raises(click.ClickException):
        troot.verify_release(path, pem, *troot.snapshot(board(pem)))


@pytest.mark.parametrize('old,new', [
    ('normal boot', 'rollback boot'), ('rolled back: no', 'rolled back: yes'),
    ('upgrade_available: no', 'upgrade_available: yes'), ('A, B', 'A'),
    ('running slot: A', 'running slot: B'), ('next-boot slot (CB): A', 'next-boot slot (CB): B'),
])
def test_unhealthy_state(old, new):
    with pytest.raises(click.ClickException):
        troot.snapshot(board('', dict(VALUES, state=STATE.replace(old, new))))


@pytest.mark.parametrize('remote', [True, False])
@pytest.mark.parametrize('options,answer,success,write', [
    (['--dryrun', '--reboot'], '', True, False), ([], '\n', False, False),
    (['-y'], '', False, False), (['-y', '--accept-troot-risk'], '', True, True),
    (['--reboot'], 'y\n', True, True),
])
def test_cli(release, remote, options, answer, success, write):
    path, pem, _ = release
    device = board(pem)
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


@pytest.mark.parametrize('info', [('modalix', '1.8.0', '', False, 'yocto'),
                                  ('modalix', '2.1.3', '', False, 'elxr'),
                                  ('other', '3.0.1', '', False, 'elxr'), ('', '', '', False, '')])
def test_blob_never_falls_through(info):
    with patch('sima_cli.update.remote.get_remote_board_info', return_value=info), \
            pytest.raises(click.ClickException):
        swu.handle_update(None, ip='192.0.2.1', troot_only=True, troot_file='a.be')


@pytest.mark.parametrize('outcome', ['failed', 'timeout', 'disconnect', 'verified'])
def test_detached_worker_never_replays(release, outcome):
    path, _, _ = release
    device = MagicMock()
    device.run.side_effect = ['/tmp/sima-troot.12345678', '/run/sima-troot.12345678', '', '',
                              EOFError() if outcome == 'disconnect' else outcome]
    with patch.object(troot.time, 'sleep'), patch.object(troot.time, 'monotonic',
                                                       side_effect=[0, 301 if outcome == 'timeout' else 1]):
        if outcome == 'verified':
            troot.program(device, path, VALUES, 'a' * 64)
        else:
            with pytest.raises(click.ClickException, match='Do not reboot or retry'):
                troot.program(device, path, VALUES, 'a' * 64)
    assert sum('systemd-run' in c.args[0] for c in device.run.call_args_list) == 1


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
    assert (tmp_path / 'result').read_text().strip() == ('failed' if failure else 'verified')
    assert (tmp_path / 'calls').exists() == (failure in ('exit', 'readback', None))


@pytest.mark.parametrize('changes', [{'serial': 'other'}, {'current': VALUES['current']},
                                     {'state': STATE.replace('3.0.1', '3.0.2')}, {}])
def test_verify_activation(changes):
    after = dict(VALUES, boot_id='second', current=DEST)
    after.update(changes)
    with patch.object(troot, 'Target', side_effect=[board(''), board('', after)]), \
            patch.object(troot.time, 'sleep'):
        args = ('192.0.2.1', '', VALUES, troot.parse_state(STATE), DEST)
        if changes:
            with pytest.raises(click.ClickException, match='Unexpected'):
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
