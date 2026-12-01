"""The conditional rotation and every portal credential writer share one lock."""

import json
import os
import subprocess
import sys

import pytest

from sima_cli.auth.token_lock import token_file_lock


@pytest.mark.parametrize("operation", ["save", "clear", "portal-logout", "cli-logout"])
def test_credential_mutations_wait_for_another_process(tmp_path, operation):
    home = tmp_path / "home"
    token_path = home / ".sima-cli" / ".tokens.json"
    token_path.parent.mkdir(parents=True)
    original = {"refresh_token": "original"}
    token_path.write_text(json.dumps(original))
    script = '''
import os, sys
os.environ["HOME"] = sys.argv[1]
os.environ["USERPROFILE"] = sys.argv[1]
os.environ["SIMA_CLI_CHECK_FOR_UPDATE"] = "0"
from sima_cli.auth import auth0, devportal
from sima_cli import cli
from click.testing import CliRunner
print("ready", flush=True)
operation = sys.argv[2]
if operation == "save":
    auth0.save_tokens({"refresh_token": "new"})
elif operation == "clear":
    auth0.clear_external_login_state()
elif operation == "portal-logout":
    devportal._logout_external_credentials()
else:
    result = CliRunner().invoke(cli.main, ["logout"], env={"SIMA_CLI_INTERNAL": "0"})
    assert result.exit_code == 0, result.output
'''
    process = None
    try:
        with token_file_lock(str(token_path)):
            process = subprocess.Popen(
                [sys.executable, "-u", "-c", script, str(home), operation],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env={**os.environ, "SIMA_CLI_INTERNAL": "0"})
            assert process.stdout.readline().strip() == "ready"
            with pytest.raises(subprocess.TimeoutExpired):
                process.wait(timeout=0.2)
            assert json.loads(token_path.read_text()) == original
        stdout, stderr = process.communicate(timeout=15)
        assert process.returncode == 0, stdout + stderr
        if operation == "save":
            assert json.loads(token_path.read_text()) == {"refresh_token": "new"}
        else:
            assert not token_path.exists()
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.communicate()
