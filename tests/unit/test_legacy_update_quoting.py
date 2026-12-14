"""Legacy swupdate commands pass archive paths as single, inert shell words."""
import shlex
import subprocess
from unittest.mock import MagicMock, patch

from sima_cli.update import local, remote

TROOT = 'dl/$(touch${IFS}PWNED_troot)/troot-upgrade-simaai-ev.swu'
PALETTE = "dl/x'; touch PWNED_palette; '`touch PWNED_bt`.img.gz"


def _swupdate_paths(commands):
    return [shlex.split(c)[-1] for c in commands if 'swupdate' in c]


def _run_without_sudo(commands, cwd):
    """Run each command with sudo stripped and swupdate as echo; no file may appear."""
    for c in commands:
        subprocess.run(['sh', '-c', c.replace('sudo swupdate', 'echo swupdate', 1)], cwd=cwd, check=True,
                       capture_output=True)
    assert not list(cwd.glob('PWNED*'))


def test_local_update_quotes_archive_paths(tmp_path):
    commands = []
    with patch.object(local, 'get_boot_mmc', return_value=None), \
            patch.object(local, '_run_local_cmd', side_effect=lambda c, p: commands.append(c) or True):
        local.push_and_update_local_board(TROOT, PALETTE, 'pw', 'headless', troot_only=False)
    assert _swupdate_paths(commands) == [TROOT, PALETTE]
    _run_without_sudo(commands, tmp_path)


def test_remote_update_quotes_archive_paths(tmp_path):
    commands = []
    with patch.object(remote.paramiko, 'SSHClient', return_value=MagicMock()), \
            patch.object(remote, 'get_remote_boot_mmc', return_value=None), \
            patch.object(remote, '_scp_file'), \
            patch.object(remote, 'run_remote_command', side_effect=lambda ssh, c, **kw: commands.append(c)):
        remote.push_and_update_remote_board('192.0.2.1', TROOT, PALETTE, 'pw', reboot_and_wait=False)
    assert _swupdate_paths(commands) == ['/tmp/troot-upgrade-simaai-ev.swu',
                                         "/tmp/x'; touch PWNED_palette; '`touch PWNED_bt`.img.gz"]
    _run_without_sudo(commands, tmp_path)
