"""DevKit pairing must stop SDK setup when the DevKit/SDK version check fails."""
import os
import subprocess
from unittest.mock import Mock, patch

import pytest

from sima_cli.sdk.utils import bootstrap_devkit_container

DEVKIT_ENV = {
    "devkit_ip": "192.0.2.10",
    "devkit_password": "test",
    "host_nfs_available": True,
    "noninteractive": True,
}

# Mirrors how devkit.sh stops after its version check.
MISMATCH_DEVKIT_SH = """
echo "Checking DevKit/SDK version compatibility..."
echo "ERROR: DevKit/SDK version mismatch." >&2
echo "Please update your DevKit to 2.1.3, then reconnect." >&2
_DEVKIT_COMPAT_STATUS=1
if (( _DEVKIT_COMPAT_STATUS != 0 )); then
  return "${_DEVKIT_COMPAT_STATUS}"
fi
"""

OTHER_FAILURE_DEVKIT_SH = """
_DEVKIT_COMPAT_STATUS=0
echo "Failed to mount the workspace." >&2
return 1
"""


def run_bootstrap_script(tmp_path, devkit_sh):
    result = Mock(returncode=0, stdout="", stderr="")
    with patch("sima_cli.sdk.utils._configure_container_registry_environment"), \
         patch("sima_cli.sdk.utils.subprocess.run", return_value=result) as run:
        bootstrap_devkit_container("sdk", DEVKIT_ENV)
    stub = tmp_path / "devkit.sh"
    stub.write_text(devkit_sh)
    script = run.call_args.args[0][-1].replace("/usr/local/bin/devkit.sh", str(stub))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sshpass = bin_dir / "sshpass"
    sshpass.write_text("#!/bin/sh\nexit 0\n")
    sshpass.chmod(0o755)
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("")
    env = dict(
        os.environ,
        HOME=str(home),
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        DEVKIT_SYNC_PASSWORD="test",
    )
    return subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True, check=False)


def test_script_reports_devkit_version_check_failure(tmp_path):
    proc = run_bootstrap_script(tmp_path, MISMATCH_DEVKIT_SH)
    assert "__SIMA_DEVKIT_BOOTSTRAP_STATUS=version_check_failed" in proc.stdout
    assert proc.returncode == 42
    assert "DevKit/SDK version mismatch" in proc.stderr


def test_script_keeps_other_devkit_failures_as_source_failed(tmp_path):
    proc = run_bootstrap_script(tmp_path, OTHER_FAILURE_DEVKIT_SH)
    assert "__SIMA_DEVKIT_BOOTSTRAP_STATUS=source_failed" in proc.stdout
    assert proc.returncode == 1


def test_noninteractive_setup_fails_on_version_check_failure(capsys):
    result = Mock(
        returncode=42,
        stdout="Checking DevKit/SDK version compatibility...\n"
               "__SIMA_DEVKIT_BOOTSTRAP_STATUS=version_check_failed\n",
        stderr="ERROR: DevKit/SDK version mismatch.\n",
    )
    with patch("sima_cli.sdk.utils._configure_container_registry_environment"), \
         patch("sima_cli.sdk.utils.subprocess.run", return_value=result):
        with pytest.raises(RuntimeError, match="version check failed") as error:
            bootstrap_devkit_container("sdk", DEVKIT_ENV)
    assert "password" not in str(error.value)
    output = capsys.readouterr()
    assert "Checking DevKit/SDK version compatibility..." in output.out
    assert "__SIMA_DEVKIT_BOOTSTRAP_STATUS" not in output.out
    assert "DevKit/SDK version mismatch" in output.err


def test_interactive_setup_reports_version_check_failure_not_credentials():
    result = Mock(returncode=42, stdout=None, stderr=None)
    with patch("sima_cli.sdk.utils._configure_container_registry_environment"), \
         patch("sima_cli.sdk.utils.subprocess.run", return_value=result), \
         patch("sima_cli.sdk.utils.sys.stdin.isatty", return_value=True), \
         patch("sima_cli.sdk.utils.sys.stdout.isatty", return_value=True):
        with pytest.raises(RuntimeError, match="version check failed") as error:
            bootstrap_devkit_container(
                "sdk", dict(DEVKIT_ENV, noninteractive=False, bootstrap_interactive=True)
            )
    assert "password" not in str(error.value)


def test_interactive_retry_fails_on_version_check_failure():
    first = Mock(
        returncode=1,
        stdout="Permission denied, please try again.\n__SIMA_DEVKIT_BOOTSTRAP_STATUS=source_failed\n",
        stderr="",
    )
    retry = Mock(returncode=42, stdout=None, stderr=None)
    with patch("sima_cli.sdk.utils._configure_container_registry_environment"), \
         patch("sima_cli.sdk.utils.subprocess.run", side_effect=[first, retry]) as run, \
         patch("sima_cli.sdk.utils.sys.stdin.isatty", return_value=True), \
         patch("sima_cli.sdk.utils.sys.stdout.isatty", return_value=True):
        with pytest.raises(RuntimeError, match="version check failed"):
            bootstrap_devkit_container("sdk", dict(DEVKIT_ENV, noninteractive=False))
    assert run.call_count == 2
