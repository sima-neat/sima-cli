"""The conditional rotation and every portal credential writer share one lock."""

import json
import os
import subprocess
import sys
import threading

import pytest

from sima_cli.auth import token_lock
from sima_cli.auth.token_lock import NestedCredentialWrite, token_file_lock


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


# Nesting ------------------------------------------------------------------

# Run in a subprocess with a timeout: without the guard a nested acquisition
# blocks for ever, and a regression must fail this suite rather than hang it.
NESTING_SCRIPT = '''
import sys
from sima_cli.auth.token_lock import NestedCredentialWrite, token_file_lock

with token_file_lock(sys.argv[1]):
    try:
        with token_file_lock(sys.argv[1]):
            print("NESTED", flush=True)
    except NestedCredentialWrite as exc:
        print("RAISED " + str(exc), flush=True)
        sys.exit(0)
sys.exit(1)
'''


def test_nesting_raises_by_name_instead_of_blocking(tmp_path):
    """Re-entering cannot be allowed to pass through: the enclosing block's
    read-compare-write would discard whatever the inner writer stored, so a
    quiet lost update would replace a loud hang. It is refused instead."""
    token_path = tmp_path / ".sima-cli" / ".tokens.json"
    try:
        finished = subprocess.run(
            [sys.executable, "-u", "-c", NESTING_SCRIPT, str(token_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise AssertionError("a nested acquisition blocked instead of raising")

    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert "NESTED" not in finished.stdout
    assert finished.stdout.startswith("RAISED ")
    # The message must name the mistake, not just report a failure.
    assert "credential" in finished.stdout
    assert "inside the credential lock" in finished.stdout


def test_the_holder_marker_is_cleared_when_the_block_raises(tmp_path):
    """Otherwise one failed write would leave the thread unable to lock again."""
    token_path = str(tmp_path / ".tokens.json")

    with pytest.raises(ZeroDivisionError):
        with token_file_lock(token_path):
            1 / 0

    with token_file_lock(token_path):  # would raise NestedCredentialWrite if leaked
        pass


def test_the_lock_can_be_taken_again_after_an_ordinary_release(tmp_path):
    token_path = str(tmp_path / ".tokens.json")

    for _attempt in range(3):
        with token_file_lock(token_path):
            pass

    assert os.path.exists(token_path + ".lock")


def test_the_marker_does_not_leak_into_another_thread(tmp_path):
    """A module-wide flag would make a second thread raise for a lock it does
    not hold. Threads still block each other on the file lock itself, which is
    what two processes do and is not what this guard is for."""
    token_path = str(tmp_path / ".tokens.json")
    seen = []

    def inspect():
        seen.append(getattr(token_lock._holder, "holding", False))

    with token_file_lock(token_path):
        other = threading.Thread(target=inspect)
        other.start()
        other.join(timeout=10)

    assert other.is_alive() is False
    assert seen == [False]
