import base64
import contextlib
import json
import os
import stat
from unittest.mock import Mock, patch

import pytest
import requests
from sima_cli.utils import tls
from click.testing import CliRunner

from sima_cli.cli import main
from sima_cli.cloudex import client as cloudex_client, commands, power
from sima_cli.cloudex.client import (APIError, CleanupPendingError, CloudExAPI, CloudExError,
                                     DeviceNotJoinedError, DeviceStartFailedError, DirectHandshakeError,
                                     SessionStore)

ALLOCATION = "a" * 32
OTHER_ALLOCATION = "c" * 32
SECRET = "S3cr3t-allocation-secret-value-0123456789"
COMMAND = "p2p-power-" + "0123abcd" * 4


def _record(session_id="b" * 32, allocation_id=ALLOCATION, device="modalix-123"):
    return {
        "version": 1,
        "session_id": session_id,
        "environment": "vulcan-staging",
        "api_url": "https://p2p.example.test",
        "requester": "user-1",
        "allocation_id": allocation_id,
        "api_secret": SECRET,
        "device": device,
        "target": "10.252.4.2",
        "status": "connected",
        "expires_at": 2_000_000_000,
    }


def _key(allocation_id=ALLOCATION):
    profile = {
        "environment": "vulcan-staging",
        "api_url": "https://p2p.example.test",
        "requester": "user-1",
        "allocation_id": allocation_id,
        "allocation_secret": SECRET,
    }
    return base64.b64encode(json.dumps(profile).encode()).decode()


def server_command(status, **fields):
    """A power command exactly as Vulcan's public() serializes it."""
    command = {"command_id": COMMAND, "allocation_id": ALLOCATION, "action": "cycle", "status": status,
               "terminal": status in {"completed", "failed", "rejected"}, "disconnect_forced": False,
               "error": None, "created_at": 1_000, "updated_at": 1_000}
    command.update(fields)
    return command


class FakeAPI:
    """In-memory allocation-scoped CloudEx P2P API."""

    def __init__(self):
        self.calls = []
        self.states = ["running", "completed"]
        self.post_error = None
        self.on_post = None
        self.get_error = None
        self.ice_sessions = [APIError(404, '{"error":"not found"}')]
        self.profiles = []
        self.last_uncertain = False

    def from_profile(self, profile):
        self.profiles.append(profile)
        return self

    def call(self, method, path, data=None, deadline=None):
        self.calls.append((method, path, data))
        if (method, path) == ("POST", power.POWER_COMMANDS_PATH):
            if self.on_post:
                self.on_post(data)
            if self.post_error:
                raise self.post_error
            return server_command("awaiting_disconnect")
        if (method, path) == ("GET", power.POWER_COMMANDS_PATH + "/" + COMMAND):
            if self.get_error:
                raise self.get_error
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            if isinstance(state, BaseException):
                raise state
            return state if isinstance(state, dict) else server_command(state)
        if (method, path) == ("GET", "/v1/p2p/ice-sessions"):
            result = self.ice_sessions.pop(0) if len(self.ice_sessions) > 1 else self.ice_sessions[0]
            if isinstance(result, BaseException):
                raise result
            return result
        raise AssertionError("unexpected call {} {}".format(method, path))

    def posts(self):
        return [c for c in self.calls if c[:2] == ("POST", power.POWER_COMMANDS_PATH)]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "_with_inventory_metadata", lambda sessions: sessions)
    store = SessionStore(tmp_path)
    api = FakeAPI()
    monkeypatch.setattr(commands, "_store", lambda: store)
    monkeypatch.setattr(commands, "CloudExAPI", api)
    monkeypatch.setattr(commands, "authorize_admin", Mock())
    monkeypatch.setattr(commands, "disconnect_requires_admin", Mock(return_value=False))
    monkeypatch.setattr(commands, "stop_local_forwarder", Mock())
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: False)
    monkeypatch.setattr(power, "sleep", Mock())
    # The service knows no later end unless a test says so; nothing reaches the network.
    remote_session = Mock(return_value=("closed", None))
    monkeypatch.setattr(cloudex_client, "_remote_session", remote_session)

    def fake_connect(profile, session_store, progress, **_kwargs):
        # Mirrors connect(): stale records for the allocation are reconciled away.
        for old in session_store.list():
            if old["allocation_id"] == profile["allocation_id"]:
                session_store.delete(old["session_id"])
        new = dict(_record(session_id="d" * 32, allocation_id=profile["allocation_id"]), target="10.252.4.9")
        session_store.write(new)
        return new

    connect = Mock(side_effect=fake_connect)
    monkeypatch.setattr(commands, "connect", connect)

    class Env:
        pass

    result = Env()
    result.store, result.api, result.connect = store, api, connect
    result.remote_session = remote_session
    result.operations = power.OperationStore(tmp_path)
    result.op_path = tmp_path / "operations" / (ALLOCATION + ".json")
    return result


def invoke(arguments, **kwargs):
    with patch("sima_cli.cli._initialize_main_context"):
        return CliRunner().invoke(main, ["-i", "cloudex", "power-cycle"] + arguments, **kwargs)


def _assert_no_secret(env, result):
    assert SECRET not in result.output
    assert _key() not in result.output
    if env.op_path.exists():
        assert SECRET not in env.op_path.read_text()


def _saved_operation(env, phase, session_id="b" * 32):
    operation = power.new_operation(ALLOCATION, session_id, "modalix-123")
    operation["phase"] = phase
    if phase != power.PREPARED:
        operation["command_id"] = COMMAND
    env.operations.write(operation)
    return operation


# Command surface ---------------------------------------------------------


def test_power_cycle_is_a_public_cloudex_command():
    with patch("sima_cli.cli._initialize_main_context"):
        group = CliRunner().invoke(main, ["cloudex", "--help"], env={"SIMA_CLI_INTERNAL": "0"})
        root = CliRunner().invoke(main, ["--help"], env={"SIMA_CLI_INTERNAL": "0"})
        control = CliRunner().invoke(main, ["-i", "cloudex", "control", "--help"])
    # The key-based flow, power-cycle included, no longer needs -i (#443).
    assert "power-cycle" in group.output
    assert "cloudex" in root.output
    assert control.exit_code == 2


@pytest.mark.parametrize("option", ["--key", "--user", "--target", "--cluster", "--action", "--topic"])
def test_power_cycle_rejects_raw_key_and_routing_overrides(option):
    result = invoke([option, "value"])
    assert result.exit_code == 2
    assert "No such option" in result.output


def test_power_cycle_runs_without_internal_cloudex(monkeypatch):
    run = Mock()
    monkeypatch.setattr(commands, "_run_power_cycle", run)
    with patch("sima_cli.cli._initialize_main_context"):
        result = CliRunner().invoke(main, ["cloudex", "power-cycle"], env={"SIMA_CLI_INTERNAL": "0"})
    assert result.exit_code == 0, result.output
    assert "requires -i" not in result.output
    run.assert_called_once()


# Selection and confirmation ---------------------------------------------


def test_only_recorded_session_is_confirmed_cycled_and_reconnected(env, monkeypatch):
    env.store.write(_record())
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)

    result = invoke([], input="y\n")

    assert result.exit_code == 0, result.output
    assert "Power-cycle modalix-123? Power will be interrupted for 5 seconds." in result.output
    assert result.output.count("Power-cycle modalix-123?") == 1
    (_method, _path, body), = env.api.posts()
    assert set(body) == {"request_id", "action"} and body["action"] == "cycle"
    assert len(body["request_id"]) == 32 and body["request_id"] == body["request_id"].lower()
    int(body["request_id"], 16)
    assert "Relay cycle completed" in result.output
    assert "modalix-123 power-cycled and CloudEx reconnected" in result.output
    assert "ssh sima@10.252.4.9" in result.output
    assert env.api.profiles[0]["allocation_secret"] == SECRET
    commands.stop_local_forwarder.assert_called_once()
    assert not env.op_path.exists()
    _assert_no_secret(env, result)


def test_declined_confirmation_sends_nothing_and_saves_nothing(env, monkeypatch):
    env.store.write(_record())
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)

    result = invoke([], input="n\n")

    assert result.exit_code == 0
    assert "Power cycle cancelled" in result.output
    assert env.api.posts() == []
    assert not env.op_path.exists()


def test_noninteractive_requires_yes_before_any_request(env):
    env.store.write(_record())

    result = invoke([])

    assert result.exit_code == 2
    assert "--yes is required" in result.output
    assert env.api.calls == []
    assert not env.op_path.exists()


def test_yes_skips_confirmation_noninteractively(env):
    env.store.write(_record())

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert "Power-cycle modalix-123?" not in result.output
    assert len(env.api.posts()) == 1


def test_multiple_sessions_noninteractive_require_session(env):
    env.store.write(_record("b" * 32, ALLOCATION, "modalix-123"))
    env.store.write(_record("e" * 32, OTHER_ALLOCATION, "modalix-456"))

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert "use --session ID" in result.output
    assert env.api.calls == []


def test_session_prefix_selects_the_matching_allocation(env):
    env.store.write(_record("b" * 32, ALLOCATION, "modalix-123"))
    env.store.write(_record("e" * 32, OTHER_ALLOCATION, "modalix-456"))

    result = invoke(["--session", "eee", "--yes", "--no-reconnect"])

    assert result.exit_code == 0, result.output
    assert env.api.profiles[0]["allocation_id"] == OTHER_ALLOCATION
    assert "modalix-456" in result.output


def test_unknown_session_prefix_fails_without_prompting_for_a_key(env):
    result = invoke(["--session", "zzz", "--yes"])

    assert result.exit_code == 1
    assert "No CloudEx session matches 'zzz'" in result.output
    assert env.api.calls == []


def test_multiple_sessions_interactive_use_the_single_device_picker(env, monkeypatch):
    env.store.write(_record("b" * 32, ALLOCATION, "modalix-123"))
    env.store.write(_record("e" * 32, OTHER_ALLOCATION, "modalix-456"))
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)
    chooser = Mock(side_effect=lambda sessions: [s for s in sessions if s["device"] == "modalix-456"])
    monkeypatch.setattr(commands, "_choose_session", chooser)

    result = invoke(["--no-reconnect"], input="y\n")

    assert result.exit_code == 0, result.output
    chooser.assert_called_once()
    assert "Power-cycle modalix-456?" in result.output
    assert env.api.profiles[0]["allocation_id"] == OTHER_ALLOCATION


# Secure key handling ------------------------------------------------------


def test_no_session_prompts_for_hidden_key(env, monkeypatch):
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)

    result = invoke(["--no-reconnect"], input=_key() + "\ny\n")

    assert result.exit_code == 0, result.output
    assert "No CloudEx connection is recorded." in result.output
    assert "CloudEx allocation key" in result.output
    assert env.api.profiles[0]["allocation_id"] == ALLOCATION
    _assert_no_secret(env, result)


def test_no_session_noninteractive_requires_key_option(env):
    result = invoke(["--yes"])

    assert result.exit_code == 2
    assert "--key-file or --key-stdin" in result.output
    assert env.api.calls == []


def test_key_stdin_requires_yes(env):
    result = invoke(["--key-stdin"], input=_key() + "\n")

    assert result.exit_code == 2
    assert "--key-stdin requires --yes" in result.output
    assert env.api.calls == []


def test_key_stdin_with_yes_cycles_without_echoing_the_key(env):
    result = invoke(["--key-stdin", "--yes"], input=_key() + "\n")

    assert result.exit_code == 0, result.output
    assert len(env.api.posts()) == 1
    _assert_no_secret(env, result)


def test_key_file_must_be_mode_0600(env, tmp_path):
    key_file = tmp_path / "key"
    key_file.write_text(_key())
    key_file.chmod(0o644)

    result = invoke(["--key-file", str(key_file), "--yes"])

    assert result.exit_code == 1
    assert "mode 0600" in result.output
    assert env.api.calls == []


def test_protected_key_file_is_accepted(env, tmp_path):
    key_file = tmp_path / "key"
    key_file.write_text(_key())
    key_file.chmod(0o600)

    result = invoke(["--key-file", str(key_file), "--yes", "--no-reconnect"])

    assert result.exit_code == 0, result.output
    assert len(env.api.posts()) == 1
    _assert_no_secret(env, result)


def test_session_and_key_options_are_exclusive(env, tmp_path):
    key_file = tmp_path / "key"
    key_file.write_text(_key())
    key_file.chmod(0o600)

    result = invoke(["--session", "bbb", "--key-file", str(key_file), "--yes"])

    assert result.exit_code == 2


# Durable state ------------------------------------------------------------


def test_operation_is_persisted_with_mode_0600_before_post(env):
    env.store.write(_record())
    seen = {}

    def inspect_record(body):
        seen["mode"] = stat.S_IMODE(os.stat(env.op_path).st_mode)
        seen["text"] = env.op_path.read_text()
        seen["record"] = json.loads(seen["text"])
        seen["body"] = body

    env.api.on_post = inspect_record

    result = invoke(["--yes", "--no-reconnect"])

    assert result.exit_code == 0, result.output
    assert seen["mode"] == 0o600
    assert seen["record"]["phase"] == power.PREPARED
    assert seen["record"]["request_id"] == seen["body"]["request_id"]
    assert seen["record"]["allocation_id"] == ALLOCATION
    assert seen["record"]["session_id"] == "b" * 32
    assert SECRET not in seen["text"]
    assert "api_secret" not in seen["text"] and "allocation_secret" not in seen["text"]


def test_ambiguous_post_keeps_prepared_record_and_rerun_reuses_request_id(env):
    env.store.write(_record())
    env.api.post_error = CloudExError("CloudEx API is unavailable")

    first = invoke(["--yes"])

    assert first.exit_code == 1
    assert "outcome is unknown" in first.output and "rerun" in first.output.lower()
    saved = json.loads(env.op_path.read_text())
    assert saved["phase"] == power.PREPARED

    env.api.post_error = None
    second = invoke(["--yes"])

    assert second.exit_code == 0, second.output
    first_body, second_body = [c[2] for c in env.api.posts()]
    assert first_body == second_body == {"request_id": saved["request_id"], "action": "cycle"}


def test_prepared_resume_requires_confirmation(env):
    _saved_operation(env, power.PREPARED)
    env.store.write(_record())

    result = invoke([])

    assert result.exit_code == 2
    assert "--yes is required" in result.output
    assert env.api.calls == []


@pytest.mark.parametrize("status,detail", [
    (404, '{"error":"route not found"}'),
    (409, '{"error":"allocation is not ready"}'),
    (429, '{"error":"wait 60 seconds between power cycles"}'),
])
def test_authoritative_rejection_clears_record(env, status, detail):
    env.store.write(_record())
    env.api.post_error = APIError(status, detail)

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert not env.op_path.exists()
    if status == 404:
        assert "not enabled" in result.output
    else:
        assert json.loads(detail)["error"] in result.output
    env.connect.assert_not_called()


REPLAYED = APIError(401, json.dumps({"error": "invalid, expired, or replayed authentication"}))


def test_lost_response_then_transient_401_keeps_the_request_id_for_resume(env):
    # Regression (PR #438 review): the first POST may have been accepted.
    env.store.write(_record())
    env.api.post_error = CloudExError("CloudEx API is unavailable")
    first = invoke(["--yes"])
    assert first.exit_code == 1
    request_id = json.loads(env.op_path.read_text())["request_id"]

    env.api.post_error = REPLAYED
    second = invoke(["--yes"])

    assert second.exit_code == 1
    saved = json.loads(env.op_path.read_text())
    assert (saved["phase"], saved["request_id"]) == (power.PREPARED, request_id)
    assert "--abandon" in second.output.replace("\n", " ")

    env.api.post_error = None
    third = invoke(["--yes"])

    assert third.exit_code == 0, third.output
    assert {c[2]["request_id"] for c in env.api.posts()} == {request_id}


@pytest.mark.parametrize("error", [
    REPLAYED,
    APIError(403, json.dumps({"error": "An allocation credential is required"})),
])
def test_authentication_refusal_after_an_abandoned_attempt_keeps_the_request(env, error):
    # The HTTP client retried within the call: its first attempt may have been accepted.
    env.store.write(_record())
    env.api.post_error = error
    env.api.last_uncertain = True

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert json.loads(env.op_path.read_text())["phase"] == power.PREPARED


def test_authentication_refusal_of_a_single_first_attempt_is_final(env):
    env.store.write(_record())
    env.api.post_error = REPLAYED

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert not env.op_path.exists()


def test_ended_allocation_on_submit_drops_the_request(env):
    env.store.write(_record())
    env.api.post_error = APIError(401, json.dumps({"error": "Invalid allocation credential"}))

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert "allocation has ended" in result.output
    assert not env.op_path.exists()


def test_missing_route_on_a_retry_keeps_the_request(env):
    operation = _saved_operation(env, power.PREPARED)
    operation["submitted_at"] = 1_000.0
    env.operations.write(operation)
    env.store.write(_record())
    env.api.post_error = APIError(404, json.dumps({"error": "route not found"}))

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert json.loads(env.op_path.read_text())["request_id"] == operation["request_id"]


IN_PROGRESS = APIError(409, json.dumps({"error": "A power cycle is already in progress"}))


def test_in_progress_conflict_after_an_abandoned_attempt_keeps_the_request_id(env):
    # An attempt the HTTP client abandoned may have committed and be "in progress".
    env.store.write(_record())
    env.api.post_error = IN_PROGRESS
    env.api.last_uncertain = True

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert json.loads(env.op_path.read_text())["phase"] == power.PREPARED
    output = result.output.replace("\n", " ")
    assert "cycles the DevKit once more if the current cycle was someone else's" in output
    assert "--abandon" in output


@pytest.mark.parametrize("rerun", [False, True])
def test_in_progress_conflict_without_a_retry_is_another_requests_cycle(env, rerun):
    if rerun:  # an earlier run's committed request would have been replayed, not refused
        operation = _saved_operation(env, power.PREPARED)
        operation["submitted_at"] = 1_000.0
        env.operations.write(operation)
    env.store.write(_record())
    env.api.post_error = IN_PROGRESS

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert "A power cycle is already in progress" in result.output
    assert not env.op_path.exists()


def test_conflict_on_a_retry_proves_nothing_was_accepted(env):
    # 429 (and 409s other than "in progress") come after the service's lookup.
    operation = _saved_operation(env, power.PREPARED)
    operation["submitted_at"] = 1_000.0
    env.operations.write(operation)
    env.store.write(_record())
    env.api.post_error = APIError(429, json.dumps({"error": "Wait a minute before cycling this DevKit again"}))

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert not env.op_path.exists()


@pytest.mark.parametrize("phase", [
    power.CYCLE_SUBMITTED, power.CYCLE_COMPLETED, power.WAITING_FOR_DEVICE, power.RECONNECTING,
])
def test_rerun_in_every_post_submit_phase_never_cycles_again(env, phase):
    _saved_operation(env, phase)
    env.store.write(_record())

    result = invoke([])  # non-interactive, no --yes: no confirmation is due

    assert result.exit_code == 0, result.output
    assert env.api.posts() == []
    assert "no new cycle will be sent" in result.output
    polled = [c for c in env.api.calls if c[1].startswith(power.POWER_COMMANDS_PATH + "/")]
    assert bool(polled) == (phase == power.CYCLE_SUBMITTED)
    env.connect.assert_called_once()
    assert not env.op_path.exists()


# Ended allocations ----------------------------------------------------------


GONE = APIError(401, json.dumps({"error": "Invalid allocation credential"}))
EXPIRED = APIError(409, json.dumps({"error": "Allocation is not ready or has expired"}))


def _assert_ended_and_forgotten(env, result):
    assert result.exit_code == 1
    assert "allocation has ended" in result.output
    assert "Rerun" not in result.output
    assert not env.op_path.exists()
    assert [s for s in env.store.list() if s["allocation_id"] == ALLOCATION] == []
    assert env.api.posts() == []


@pytest.mark.parametrize("phase", [power.WAITING_FOR_DEVICE, power.RECONNECTING])
def test_resuming_a_cycle_keeps_an_allocation_the_service_extended(env, phase):
    """The cycle stopped the old tunnel itself; past the recorded end, the service decides."""
    _saved_operation(env, phase)
    env.store.write(dict(_record(), expires_at=1))
    env.remote_session.return_value = ("disconnected", {"expires_at": 9_999_999_999})

    result = invoke([])

    assert "allocation has ended" not in result.output
    env.remote_session.assert_called()
    env.connect.assert_called_once()


def _next_allocation_cycles_normally(env):
    env.connect.side_effect = None
    env.connect.return_value = dict(_record("f" * 32, allocation_id=OTHER_ALLOCATION), target="10.252.9.2")
    env.store.write(_record("e" * 32, allocation_id=OTHER_ALLOCATION))
    env.api.states = ["running", "completed"]

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert [c[2]["action"] for c in env.api.posts()] == ["cycle"]


@pytest.mark.parametrize("phase", [power.CYCLE_COMPLETED, power.WAITING_FOR_DEVICE, power.RECONNECTING])
def test_locally_expired_allocation_drops_the_saved_cycle(env, phase):
    _saved_operation(env, phase)
    env.store.write(dict(_record(), expires_at=1))

    result = invoke([])

    _assert_ended_and_forgotten(env, result)
    env.connect.assert_not_called()
    assert env.api.calls == []
    _next_allocation_cycles_normally(env)


@pytest.mark.parametrize("error", [GONE, EXPIRED])
def test_service_reporting_the_allocation_ended_drops_the_saved_cycle(env, error):
    _saved_operation(env, power.RECONNECTING)
    env.store.write(_record())
    env.connect.side_effect = error

    result = invoke([])

    _assert_ended_and_forgotten(env, result)
    _next_allocation_cycles_normally(env)


def test_allocation_ended_while_reconnect_cleanup_wraps_it(env):
    _saved_operation(env, power.RECONNECTING)
    env.store.write(_record())
    try:
        try:
            raise EXPIRED
        except APIError as inner:
            raise CloudExError("Connection failed and cleanup is pending: x") from inner
    except CloudExError as wrapped:
        env.connect.side_effect = wrapped

    result = invoke([])

    _assert_ended_and_forgotten(env, result)


def test_allocation_removed_while_waiting_for_the_old_peer(env):
    _saved_operation(env, power.WAITING_FOR_DEVICE)
    env.store.write(_record())
    env.api.ice_sessions = [GONE]

    result = invoke([])

    _assert_ended_and_forgotten(env, result)
    env.connect.assert_not_called()


def test_peer_cleanup_wait_stops_at_once_for_an_ended_allocation():
    api = Mock()
    api.call.side_effect = EXPIRED
    with pytest.raises(APIError):
        power.wait_for_peer_cleanup(api, Mock(), timeout=600)
    assert api.call.call_count == 1


def test_expired_allocation_while_waiting_for_the_old_peer_is_dropped(env):
    _saved_operation(env, power.WAITING_FOR_DEVICE)
    env.store.write(_record())
    env.api.ice_sessions = [EXPIRED]

    result = invoke([])

    _assert_ended_and_forgotten(env, result)
    env.connect.assert_not_called()
    assert power.sleep.call_count == 0


def test_expired_allocation_between_reconnect_attempts_is_dropped(env):
    _saved_operation(env, power.RECONNECTING)
    env.store.write(_record())
    attempts = _connect_failing_with(env, [_not_joined()])
    env.api.ice_sessions = [EXPIRED]

    result = invoke([])

    _assert_ended_and_forgotten(env, result)
    assert len(attempts) == 1


def test_status_poll_on_a_removed_allocation_drops_the_submitted_cycle(env):
    _saved_operation(env, power.CYCLE_SUBMITTED)
    env.store.write(_record())
    env.api.get_error = GONE

    result = invoke([])

    assert result.exit_code == 1
    assert "allocation has ended" in result.output
    assert COMMAND in result.output
    assert not env.op_path.exists()
    assert env.api.posts() == []
    env.connect.assert_not_called()


def test_ended_allocation_authorizes_before_stopping_its_tunnel(env, monkeypatch):
    _saved_operation(env, power.CYCLE_COMPLETED)
    env.store.write(dict(_record(), expires_at=1, forwarder_pid=4242))
    order = []
    monkeypatch.setattr(commands, "_authorize_tunnel_cleanup", lambda s: order.append("authorize"))
    commands.stop_local_forwarder.side_effect = lambda s: order.append("stop")

    result = invoke([])

    _assert_ended_and_forgotten(env, result)
    assert order == ["authorize", "stop"]
    assert "could not be stopped" not in result.output


def test_ended_allocation_with_an_unstoppable_tunnel_says_so(env, monkeypatch):
    _saved_operation(env, power.CYCLE_COMPLETED)
    env.store.write(dict(_record(), expires_at=1, forwarder_pid=4242))
    monkeypatch.setattr(commands, "_authorize_tunnel_cleanup", Mock())
    commands.stop_local_forwarder.side_effect = CloudExError("administrator authorization was not granted")

    result = invoke([])

    assert result.exit_code == 1
    output = result.output.replace("\n", " ")
    assert "allocation has ended" in output
    assert "could not be stopped" in output
    assert "sima-cli cloudex disconnect --session bbbbbbbb" in output
    assert not env.op_path.exists()
    assert [s["session_id"] for s in env.store.list()] == ["b" * 32]


def test_finished_cycle_rerun_after_the_allocation_ended_only_clears(env):
    _saved_operation(env, power.COMPLETED)
    env.store.write(dict(_record(), expires_at=1))

    result = invoke([])

    assert result.exit_code == 0, result.output
    assert "allocation has ended" not in result.output
    assert not env.op_path.exists()


def test_transient_authentication_failure_is_still_resumable(env):
    _saved_operation(env, power.RECONNECTING)
    env.store.write(_record())
    env.connect.side_effect = APIError(401, json.dumps({"error": "invalid, expired, or replayed authentication"}))

    result = invoke([])

    assert result.exit_code == 1
    assert power.PARTIAL_SUCCESS in result.output.replace("\n", " ")
    assert json.loads(env.op_path.read_text())["phase"] == power.RECONNECTING
    assert [s["session_id"] for s in env.store.list()] == ["b" * 32]


def test_completed_phase_rerun_only_clears_record(env):
    _saved_operation(env, power.COMPLETED)
    env.store.write(_record())

    result = invoke([])

    assert result.exit_code == 0, result.output
    assert env.api.calls == []
    env.connect.assert_not_called()
    assert not env.op_path.exists()


def test_poll_timeout_keeps_record_and_rerun_resumes_polling(env, monkeypatch):
    env.store.write(_record())
    env.api.states = ["running"]
    monkeypatch.setattr(power, "COMMAND_TIMEOUT_SECONDS", 0)

    first = invoke(["--yes"])

    assert first.exit_code == 1
    assert "has not finished yet" in first.output
    assert json.loads(env.op_path.read_text())["phase"] == power.CYCLE_SUBMITTED

    env.api.states = ["completed"]
    second = invoke([])

    assert second.exit_code == 0, second.output
    assert len(env.api.posts()) == 1


def test_ctrl_c_keeps_record_for_resume(env):
    env.store.write(_record())
    env.api.states = [KeyboardInterrupt()]

    result = invoke(["--yes"])

    assert result.exit_code == 130
    assert "Rerun sima-cli cloudex power-cycle to resume" in result.output
    assert json.loads(env.op_path.read_text())["phase"] == power.CYCLE_SUBMITTED


def test_failed_command_reports_sanitized_reason_and_clears_record(env):
    env.store.write(_record())
    env.api.states = [server_command("failed", error="relay\x1b[31m unavailable\nnow")]

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert "Power cycle failed (command {}): relay [31m unavailable now".format(COMMAND) in result.output
    assert "\x1b" not in result.output
    assert not env.op_path.exists()
    env.connect.assert_not_called()


def test_unknown_command_on_resume_is_kept_and_points_to_abandon(env):
    _saved_operation(env, power.CYCLE_SUBMITTED)
    env.store.write(_record())
    env.api.get_error = APIError(404, '{"error":"not found"}')

    result = invoke([])

    assert result.exit_code == 1
    assert "--abandon" in result.output
    assert env.op_path.exists()
    assert env.api.posts() == []


def test_abandon_discards_record_without_sending(env):
    _saved_operation(env, power.CYCLE_SUBMITTED)
    env.store.write(_record())

    result = invoke(["--abandon", "--yes"])

    assert result.exit_code == 0, result.output
    assert not env.op_path.exists()
    assert env.api.calls == []


def test_unreadable_record_blocks_new_cycles(env):
    env.store.write(_record())
    env.op_path.parent.mkdir(parents=True, exist_ok=True)
    env.op_path.write_text("{not json")

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert "unreadable" in result.output
    assert env.api.calls == []


def test_resume_without_session_record_requires_matching_key(env, tmp_path):
    _saved_operation(env, power.CYCLE_COMPLETED)
    other = tmp_path / "other"
    other.write_text(_key(OTHER_ALLOCATION))
    other.chmod(0o600)
    mine = tmp_path / "mine"
    mine.write_text(_key())
    mine.chmod(0o600)

    missing = invoke([])
    assert missing.exit_code == 2 and "--key-file or --key-stdin" in missing.output

    # A key for another allocation selects no pending operation; it starts a
    # fresh, separately confirmed cycle for that allocation instead.
    mismatched = invoke(["--key-file", str(other)])
    assert mismatched.exit_code == 2 and "--yes is required" in mismatched.output

    resumed = invoke(["--key-file", str(mine)])
    assert resumed.exit_code == 0, resumed.output
    assert env.api.posts() == []


# Reconnection --------------------------------------------------------------


def test_no_reconnect_stops_after_power_event(env):
    env.store.write(_record())

    result = invoke(["--yes", "--no-reconnect"])

    assert result.exit_code == 0, result.output
    assert "Relay cycle completed" in result.output
    assert "may still be booting" in result.output and "stale" in result.output
    assert "reconnected" not in result.output
    env.connect.assert_not_called()
    commands.stop_local_forwarder.assert_not_called()
    assert not env.op_path.exists()
    assert env.store.list(), "the allocation's record is never released by power-cycle"


def _not_joined():
    return DeviceNotJoinedError("CloudEx connection setup deadline expired")


def test_waits_while_device_has_not_joined_then_reconnects(env):
    env.store.write(_record())
    offline = _not_joined()
    successful = env.connect.side_effect
    attempts = []

    def flaky(profile, store, progress, **kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            for old in store.list():
                store.delete(old["session_id"])
            raise offline
        return successful(profile, store, progress, **kwargs)

    env.connect.side_effect = flaky

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert len(attempts) == 3
    assert "power-cycled and CloudEx reconnected" in result.output
    assert power.sleep.call_count >= 2


def _connect_failing_with(env, errors):
    successful = env.connect.side_effect
    attempts = []

    def flaky(profile, store, progress, **kwargs):
        attempts.append(1)
        if errors:
            for old in store.list():
                store.delete(old["session_id"])
            raise errors.pop(0)
        return successful(profile, store, progress, **kwargs)

    env.connect.side_effect = flaky
    return attempts


def test_not_joined_wrapped_in_a_cleanup_error_is_still_waited_out(env):
    env.store.write(_record())
    try:
        try:
            raise _not_joined()
        except DeviceNotJoinedError as inner:
            raise CloudExError("Connection failed and cleanup is pending: remote tunnel cleanup is "
                               "still pending. Run cloudex disconnect again.") from inner
    except CloudExError as wrapped:
        attempts = _connect_failing_with(env, [wrapped])

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert len(attempts) == 2


def test_previous_ice_cleanup_pending_is_waited_out(env):
    env.store.write(_record())
    pending = APIError(409, json.dumps({"error": power.PREVIOUS_CLEANUP_PENDING_ERROR}))
    attempts = _connect_failing_with(env, [pending])

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert len(attempts) == 2


def test_retry_waits_for_the_failed_attempts_ice_session_to_clear(env):
    env.store.write(_record())
    attempts = _connect_failing_with(env, [_not_joined()])
    held = APIError(409, json.dumps({"error": "signaling session is closed or expired"}))
    gone = APIError(404, json.dumps({"error": "ICE session not found"}))
    # First 404 belongs to the post-cycle peer wait; the retry then sees the lock clear.
    env.api.ice_sessions = [gone, held, held, gone]

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert len(attempts) == 2
    ice_checks = [c for c in env.api.calls if c[:2] == ("GET", "/v1/p2p/ice-sessions")]
    assert len(ice_checks) == 4


def test_previous_tunnel_cleanup_pending_while_reconciling_is_waited_out(env):
    # connect() reconciles the pre-cycle tunnel first; a booting DevKit cannot confirm its stop.
    env.store.write(_record())
    attempts = _connect_failing_with(env, [CleanupPendingError("remote tunnel cleanup is still pending")])

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert len(attempts) == 2


def test_failed_cleanup_probe_reports_the_reconnect_failure(env):
    env.store.write(_record())
    _connect_failing_with(env, [_not_joined()])
    gone = APIError(404, json.dumps({"error": "ICE session not found"}))
    env.api.ice_sessions = [gone, APIError(503, json.dumps({"error": "busy"}))]

    result = invoke(["--yes"])

    assert result.exit_code == 1
    output = result.output.replace("\n", " ")
    assert power.PARTIAL_SUCCESS in output
    assert "Last error: CloudEx connection setup deadline expired" in output
    assert json.loads(env.op_path.read_text())["phase"] == power.RECONNECTING


def _start_failed():
    # What Kerrigan's devices.p2p.ice.start reports while the DevKit is still booting.
    return DeviceStartFailedError("allocation missing, expired or in use; host diagnostics: x")


def test_booting_devkit_whose_ice_start_fails_is_retried_until_it_connects(env):
    env.store.write(_record())
    attempts = _connect_failing_with(env, [_start_failed(), _start_failed(), _start_failed()])

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert len(attempts) == 4
    assert "power-cycled and CloudEx reconnected" in result.output
    assert power.PARTIAL_SUCCESS not in result.output.replace("\n", " ")
    assert env.store.list(), "the allocation is never released"


def test_ice_start_failing_until_the_deadline_is_partial_success(env, monkeypatch):
    env.store.write(_record())
    _connect_failing_with(env, [_start_failed() for _ in range(5)])
    monkeypatch.setattr(power, "DEVICE_RETURN_TIMEOUT_SECONDS", 0)

    result = invoke(["--yes"])

    assert result.exit_code == 1
    output = result.output.replace("\n", " ")
    assert power.PARTIAL_SUCCESS in output
    assert "allocation missing, expired or in use" in output
    assert json.loads(env.op_path.read_text())["phase"] == power.RECONNECTING


def test_ice_start_failure_wrapped_in_a_cleanup_error_is_still_retried(env):
    env.store.write(_record())
    try:
        try:
            raise _start_failed()
        except DeviceStartFailedError as inner:
            raise CloudExError("Connection failed and cleanup is pending: x") from inner
    except CloudExError as wrapped:
        attempts = _connect_failing_with(env, [wrapped])

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert len(attempts) == 2


def test_device_that_joined_and_then_failed_is_not_retried(env):
    env.store.write(_record())
    attempts = _connect_failing_with(env, [DirectHandshakeError("ICE connection state Failed")])

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert len(attempts) == 1
    assert power.PARTIAL_SUCCESS in result.output.replace("\n", " ")
    assert json.loads(env.op_path.read_text())["phase"] == power.RECONNECTING


def _device_offline():
    # Vulcan's ICE-session refusal while the allocated DevKit is not connectable
    # (sima-neat/vulcan#598, merged into sima-neat/vulcan#586).
    return APIError(409, json.dumps({"error": "Allocated device is offline, stale, unhealthy, "
                                              "in maintenance or no longer Development"}))


def test_readiness_signals():
    assert power.device_not_ready(_device_offline())
    assert power.device_not_ready(_not_joined())
    assert power.device_not_ready(CleanupPendingError("remote tunnel cleanup is still pending"))
    assert not power.device_not_ready(DirectHandshakeError("deadline expired"))
    # Another 409 is not a readiness signal.
    assert not power.device_not_ready(APIError(409, json.dumps({"error": "Power control is unavailable for this DevKit"})))
    assert not power.device_not_ready(APIError(409, json.dumps({"error": "an ICE session is already active for this allocation"})))


def test_offline_devkit_after_the_cycle_is_waited_out_until_it_connects(env):
    env.store.write(_record())
    attempts = _connect_failing_with(env, [_device_offline(), _device_offline(), _device_offline()])

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert len(attempts) == 4
    assert "power-cycled and CloudEx reconnected" in result.output
    assert power.PARTIAL_SUCCESS not in result.output.replace("\n", " ")


def test_devkit_still_offline_at_the_deadline_is_partial_success(env, monkeypatch):
    env.store.write(_record())
    _connect_failing_with(env, [_device_offline() for _ in range(5)])
    monkeypatch.setattr(power, "DEVICE_RETURN_TIMEOUT_SECONDS", 0)

    result = invoke(["--yes"])

    assert result.exit_code == 1
    output = result.output.replace("\n", " ")
    assert power.PARTIAL_SUCCESS in output
    assert "Allocated device is offline" in output
    assert json.loads(env.op_path.read_text())["phase"] == power.RECONNECTING


def test_offline_refusal_wrapped_in_a_cleanup_error_is_still_waited_out(env):
    env.store.write(_record())
    try:
        try:
            raise _device_offline()
        except APIError as inner:
            raise CloudExError("Connection failed and cleanup is pending: x") from inner
    except CloudExError as wrapped:
        attempts = _connect_failing_with(env, [wrapped])

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert len(attempts) == 2


def test_other_conflict_after_the_cycle_is_not_retried(env):
    env.store.write(_record())
    attempts = _connect_failing_with(env, [APIError(409, json.dumps({"error": "Power control is unavailable for this DevKit"}))])

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert len(attempts) == 1
    assert power.PARTIAL_SUCCESS in result.output.replace("\n", " ")

def test_reconnect_timeout_is_partial_success_and_resumable(env, monkeypatch):
    env.store.write(_record())
    offline = _not_joined()
    successful = env.connect.side_effect

    def offline_connect(profile, store, progress, **kwargs):
        for old in store.list():
            store.delete(old["session_id"])
        raise offline

    env.connect.side_effect = offline_connect
    monkeypatch.setattr(power, "DEVICE_RETURN_TIMEOUT_SECONDS", 0)

    first = invoke(["--yes"])

    assert first.exit_code == 1
    assert "Relay cycle completed" in first.output
    assert power.PARTIAL_SUCCESS in first.output.replace("\n", " ")
    assert json.loads(env.op_path.read_text())["phase"] == power.RECONNECTING
    # The stale record (and its credential) survives connect()'s reconciliation.
    assert [s["session_id"] for s in env.store.list()] == ["b" * 32]
    _assert_no_secret(env, first)

    env.connect.side_effect = successful
    second = invoke([])

    assert second.exit_code == 0, second.output
    assert len(env.api.posts()) == 1
    assert "Power-cycle modalix-123?" not in second.output
    assert not env.op_path.exists()


def test_local_cleanup_failure_is_partial_success(env):
    env.store.write(_record())
    commands.stop_local_forwarder.side_effect = CloudExError("the local tunnel process could not be stopped")

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert power.PARTIAL_SUCCESS in result.output.replace("\n", " ")
    assert json.loads(env.op_path.read_text())["phase"] == power.CYCLE_COMPLETED
    env.connect.assert_not_called()


def test_waits_for_backend_peer_cleanup_before_reconnect(env):
    env.store.write(_record())
    env.api.ice_sessions = [{"session_id": "f" * 32, "status": "closing"},
                            APIError(409, '{"error":"session closed or expired"}'),
                            APIError(404, '{"error":"not found"}')]

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    ice_checks = [c for c in env.api.calls if c[:2] == ("GET", "/v1/p2p/ice-sessions")]
    assert len(ice_checks) == 3
    assert "Previous CloudEx connection closed" in result.output


# Signed transport -----------------------------------------------------------


def test_submit_signs_every_retry_with_a_fresh_nonce_and_identical_body(tmp_path, monkeypatch):
    monkeypatch.setattr("sima_cli.cloudex.client.time.sleep", Mock())
    responses = [Mock(ok=False, status_code=503, text="busy"),
                 Mock(ok=True, status_code=202, json=Mock(return_value={"command_id": COMMAND, "status": "queued"}))]
    request = Mock(side_effect=responses)
    monkeypatch.setattr(tls, "request", request)
    api = CloudExAPI("https://p2p.example.test", "user-1", SECRET, ALLOCATION)
    store = power.OperationStore(tmp_path)
    operation = power.new_operation(ALLOCATION, None, "modalix-123")
    store.write(operation)

    power.submit_cycle(api, store, operation)

    first, second = request.call_args_list
    assert api.last_uncertain is True  # the 503 attempt's outcome is unknown
    assert first.kwargs["data"] == second.kwargs["data"]
    assert json.loads(first.kwargs["data"]) == {"request_id": operation["request_id"], "action": "cycle"}
    assert first.kwargs["headers"]["x-p2p-nonce"] != second.kwargs["headers"]["x-p2p-nonce"]
    for call in (first, second):
        headers = call.kwargs["headers"]
        assert headers["x-p2p-allocation-id"] == ALLOCATION
        assert headers["x-p2p-requester"] == "user-1"
        assert {"x-p2p-timestamp", "x-p2p-signature"} <= set(headers)
        assert SECRET not in json.dumps(headers)
    assert store.list()[0]["phase"] == power.CYCLE_SUBMITTED
    assert store.list()[0]["command_id"] == COMMAND


def _real_api_posting(monkeypatch, replies):
    monkeypatch.setattr("sima_cli.cloudex.client.time.sleep", Mock())
    monkeypatch.setattr(tls, "request", Mock(side_effect=replies))
    return CloudExAPI("https://p2p.example.test", "user-1", SECRET, ALLOCATION)


def _in_progress_reply():
    return Mock(ok=False, status_code=409, text=json.dumps({"error": "A power cycle is already in progress"}))


def test_definite_in_progress_replies_are_another_requests_cycle(tmp_path, monkeypatch):
    # The HTTP client retries 409 itself; four definite answers prove nothing was accepted.
    api = _real_api_posting(monkeypatch, [_in_progress_reply() for _ in range(4)])
    store = power.OperationStore(tmp_path)
    operation = power.new_operation(ALLOCATION, None, "x")
    store.write(operation)

    with pytest.raises(power.PowerCycleRejected):
        power.submit_cycle(api, store, operation)
    assert store.list() == []


def test_in_progress_after_a_timed_out_attempt_keeps_the_request(tmp_path, monkeypatch):
    api = _real_api_posting(monkeypatch, [requests.Timeout()] + [_in_progress_reply() for _ in range(3)])
    store = power.OperationStore(tmp_path)
    operation = power.new_operation(ALLOCATION, None, "x")
    store.write(operation)

    with pytest.raises(power.PowerCyclePending):
        power.submit_cycle(api, store, operation)
    assert store.list()[0]["request_id"] == operation["request_id"]


def test_gateway_throttling_after_a_timed_out_attempt_keeps_the_request(tmp_path, monkeypatch):
    throttled = Mock(ok=False, status_code=429, text=json.dumps({"message": "Too Many Requests"}))
    api = _real_api_posting(monkeypatch, [requests.Timeout()] + [throttled] * 3)
    store = power.OperationStore(tmp_path)
    operation = power.new_operation(ALLOCATION, None, "x")
    store.write(operation)

    with pytest.raises(power.PowerCyclePending):
        power.submit_cycle(api, store, operation)
    assert store.list()[0]["request_id"] == operation["request_id"]


def test_gateway_throttling_on_a_rerun_keeps_the_request(tmp_path, monkeypatch):
    throttled = Mock(ok=False, status_code=429, text=json.dumps({"message": "Too Many Requests"}))
    api = _real_api_posting(monkeypatch, [throttled] * 4)
    store = power.OperationStore(tmp_path)
    operation = dict(power.new_operation(ALLOCATION, None, "x"), submitted_at=1_000.0)
    store.write(operation)

    with pytest.raises(power.PowerCyclePending, match="--abandon"):
        power.submit_cycle(api, store, operation)
    assert store.list()[0]["request_id"] == operation["request_id"]


def test_cooldown_after_a_timed_out_attempt_is_still_final(tmp_path, monkeypatch):
    # The application's 429 follows the request-ID lookup: an accepted attempt would be replayed.
    cooldown = Mock(ok=False, status_code=429,
                    text=json.dumps({"error": "Wait a minute before cycling this DevKit again"}))
    api = _real_api_posting(monkeypatch, [requests.Timeout()] + [cooldown] * 3)
    store = power.OperationStore(tmp_path)
    operation = power.new_operation(ALLOCATION, None, "x")
    store.write(operation)

    with pytest.raises(power.PowerCycleRejected):
        power.submit_cycle(api, store, operation)
    assert store.list() == []


def test_missing_route_after_a_timed_out_attempt_keeps_the_request(tmp_path, monkeypatch):
    # The first attempt may have been accepted before power control was disabled.
    route_gone = Mock(ok=False, status_code=404, text=json.dumps({"error": "route not found"}))
    api = _real_api_posting(monkeypatch, [requests.Timeout(), route_gone])
    store = power.OperationStore(tmp_path)
    operation = power.new_operation(ALLOCATION, None, "x")
    store.write(operation)

    with pytest.raises(power.PowerCyclePending):
        power.submit_cycle(api, store, operation)
    assert store.list()[0]["request_id"] == operation["request_id"]


def test_missing_route_on_a_single_first_attempt_is_final(tmp_path, monkeypatch):
    route_gone = Mock(ok=False, status_code=404, text=json.dumps({"error": "route not found"}))
    api = _real_api_posting(monkeypatch, [route_gone])
    store = power.OperationStore(tmp_path)
    operation = power.new_operation(ALLOCATION, None, "x")
    store.write(operation)

    with pytest.raises(power.PowerCycleRejected, match="not enabled"):
        power.submit_cycle(api, store, operation)
    assert store.list() == []


def test_uncertainty_does_not_leak_into_the_next_call(monkeypatch):
    api = _real_api_posting(monkeypatch, [requests.Timeout(), Mock(ok=True, json=Mock(return_value={})),
                                          Mock(ok=True, json=Mock(return_value={}))])
    api.call("GET", "/v1/p2p/ice-sessions")
    assert api.last_uncertain is True
    api.call("GET", "/v1/p2p/ice-sessions")
    assert api.last_uncertain is False


def test_invalid_command_id_is_not_interpolated_into_a_path(tmp_path):
    api = Mock()
    api.call.return_value = {"command_id": "../admin", "status": "queued"}
    store = power.OperationStore(tmp_path)
    operation = power.new_operation(ALLOCATION, None, "x")
    store.write(operation)

    with pytest.raises(power.PowerCyclePending):
        power.submit_cycle(api, store, operation)
    assert store.list()[0]["phase"] == power.PREPARED


def test_abandon_discards_an_unreadable_record(env):
    env.op_path.parent.mkdir(parents=True, exist_ok=True)
    env.op_path.write_text("{not json")

    result = invoke(["--abandon", "--yes"])

    assert result.exit_code == 0, result.output
    assert "Discarded unreadable power-cycle state" in result.output
    assert not env.op_path.exists()
    assert env.api.calls == []


def test_retained_record_after_failed_reconnect_drops_stopped_forwarder(env, monkeypatch):
    env.store.write(dict(_record(), forwarder_pid=4242))

    def offline_connect(profile, store, progress, **kwargs):
        for old in store.list():
            store.delete(old["session_id"])
        raise _not_joined()

    env.connect.side_effect = offline_connect
    monkeypatch.setattr(power, "DEVICE_RETURN_TIMEOUT_SECONDS", 0)

    result = invoke(["--yes"])

    assert result.exit_code == 1
    retained, = env.store.list()
    assert "forwarder_pid" not in retained
    assert retained["status"] == "disconnected"
    assert retained["api_secret"] == SECRET  # the credential survives for resume


def test_targeted_abandon_never_discards_another_allocations_unreadable_record(env):
    env.store.write(_record())
    other = env.op_path.parent / (OTHER_ALLOCATION + ".json")
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text('{"phase":"from_a_newer_client"}')

    result = invoke(["--abandon", "--session", "bbb", "--yes"])

    assert result.exit_code == 0, result.output
    assert "No pending CloudEx power cycle" in result.output
    assert other.exists()
    assert env.api.calls == []


def test_selected_devkit_cycles_past_another_allocations_unreadable_record(env):
    env.store.write(_record())
    other = env.op_path.parent / (OTHER_ALLOCATION + ".json")
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("{not json")

    result = invoke(["--session", "bbb", "--yes"])

    assert result.exit_code == 0, result.output
    assert len(env.api.posts()) == 1
    assert other.read_text() == "{not json"


def test_unselected_run_still_reports_any_unreadable_record(env):
    env.store.write(_record())
    other = env.op_path.parent / (OTHER_ALLOCATION + ".json")
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("{not json")

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert "unreadable" in result.output
    assert env.api.calls == []


def test_targeted_abandon_discards_its_own_unreadable_record(env):
    env.store.write(_record())
    env.op_path.parent.mkdir(parents=True, exist_ok=True)
    env.op_path.write_text("{not json")

    result = invoke(["--abandon", "--session", "bbb", "--yes"])

    assert result.exit_code == 0, result.output
    assert not env.op_path.exists()


def test_unremovable_unreadable_entry_is_a_clean_error(env):
    env.op_path.mkdir(parents=True)

    result = invoke(["--abandon", "--yes"])

    assert result.exit_code == 1
    assert "could not be removed" in result.output
    assert env.op_path.exists()


def test_concurrent_creation_loses_the_race_without_posting(env, monkeypatch):
    env.store.write(_record())
    rival = power.new_operation(ALLOCATION, "b" * 32, "modalix-123")
    original_create = power.OperationStore.create

    def racing_create(store, operation):
        # Another run records its operation between our scan and our create.
        original_create(store, rival)
        return original_create(store, operation)

    monkeypatch.setattr(power.OperationStore, "create", racing_create)

    result = invoke(["--yes"])

    assert result.exit_code == 1
    assert "already pending or in progress" in result.output
    assert env.api.posts() == []
    assert json.loads(env.op_path.read_text())["request_id"] == rival["request_id"]


def test_create_never_replaces_an_existing_record(tmp_path):
    store = power.OperationStore(tmp_path)
    first = power.new_operation(ALLOCATION, None, "x")
    store.create(first)

    with pytest.raises(power.OperationExists):
        store.create(power.new_operation(ALLOCATION, None, "x"))

    saved, = store.list()
    assert saved["request_id"] == first["request_id"]
    assert stat.S_IMODE(os.stat(store._path(ALLOCATION)).st_mode) == 0o600
    assert [n for n in os.listdir(store.directory) if n.endswith(".tmp")] == []


@pytest.mark.skipif(os.name == "nt", reason="directory fsync is POSIX-only")
@pytest.mark.parametrize("method", ["create", "write"])
def test_record_writes_sync_the_directory_entry(tmp_path, monkeypatch, method):
    store = power.OperationStore(tmp_path)
    synced = []
    real_fsync = os.fsync

    def tracking_fsync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            synced.append(descriptor)
        real_fsync(descriptor)

    monkeypatch.setattr(power.os, "fsync", tracking_fsync)

    getattr(store, method)(power.new_operation(ALLOCATION, None, "x"))

    assert synced, "the containing directory must be fsynced after the rename"


def _track_directory_syncs(monkeypatch):
    synced = []
    real_fsync = os.fsync

    def tracking_fsync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            synced.append(os.stat(descriptor).st_ino)
        real_fsync(descriptor)

    monkeypatch.setattr(power.os, "fsync", tracking_fsync)
    return synced


@pytest.mark.skipif(os.name == "nt", reason="directory fsync is POSIX-only")
def test_first_record_syncs_the_parents_of_created_directories(tmp_path, monkeypatch):
    # The entries naming new directories live in their parents.
    root = tmp_path / "home" / "cloudex"
    store = power.OperationStore(root)
    synced = _track_directory_syncs(monkeypatch)

    with store.lock(ALLOCATION):  # the command's order: lock, then record
        store.create(power.new_operation(ALLOCATION, None, "x"))

    for parent in (tmp_path, tmp_path / "home", root):
        assert os.stat(parent).st_ino in synced
    assert os.stat(store.directory).st_ino in synced


@pytest.mark.skipif(os.name == "nt", reason="directory fsync is POSIX-only")
def test_existing_directory_syncs_no_parent(tmp_path, monkeypatch):
    store = power.OperationStore(tmp_path)
    store.write(power.new_operation(ALLOCATION, None, "x"))
    synced = _track_directory_syncs(monkeypatch)

    store.write(power.new_operation(ALLOCATION, None, "x"))

    assert synced == [os.stat(store.directory).st_ino]


@pytest.mark.skipif(os.name == "nt", reason="directory fsync is POSIX-only")
@pytest.mark.parametrize("remove", ["delete", "discard"])
def test_record_removal_syncs_the_directory(tmp_path, monkeypatch, remove):
    # Otherwise a crash could resurrect an abandoned request for a later --yes run.
    store = power.OperationStore(tmp_path)
    store.write(power.new_operation(ALLOCATION, None, "x"))
    synced = _track_directory_syncs(monkeypatch)

    if remove == "delete":
        store.delete(ALLOCATION)
    else:
        store.discard(store._path(ALLOCATION))

    assert synced == [os.stat(store.directory).st_ino]
    assert store.list() == []


def test_create_falls_back_to_exclusive_open_without_hard_links(tmp_path, monkeypatch):
    def no_links(_source, _target):
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(power.os, "link", no_links)
    store = power.OperationStore(tmp_path)
    first = power.new_operation(ALLOCATION, None, "x")

    store.create(first)
    with pytest.raises(power.OperationExists):
        store.create(power.new_operation(ALLOCATION, None, "x"))

    saved, = store.list()
    assert saved["request_id"] == first["request_id"]
    assert stat.S_IMODE(os.stat(store._path(ALLOCATION)).st_mode) == 0o600
    assert [n for n in os.listdir(store.directory) if n.endswith(".tmp")] == []


@pytest.mark.skipif(os.name == "nt", reason="directory fsync is POSIX-only")
def test_directory_sync_is_best_effort_where_unsupported(tmp_path, monkeypatch):
    real_fsync = os.fsync

    def no_directory_sync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError(22, "Invalid argument")
        real_fsync(descriptor)

    monkeypatch.setattr(power.os, "fsync", no_directory_sync)
    store = power.OperationStore(tmp_path)

    store.write(power.new_operation(ALLOCATION, None, "x"))

    assert len(store.list()) == 1


def test_failed_fallback_write_leaves_no_unreadable_record(tmp_path, monkeypatch):
    monkeypatch.setattr(power.os, "link", Mock(side_effect=OSError(1, "Operation not permitted")))
    real_fsync = os.fsync
    store = power.OperationStore(tmp_path)
    final = store._path(ALLOCATION)

    def failing_fsync(descriptor):
        if os.path.exists(final) and os.fstat(descriptor).st_ino == os.stat(final).st_ino:
            raise OSError(28, "No space left on device")
        real_fsync(descriptor)

    monkeypatch.setattr(power.os, "fsync", failing_fsync)

    with pytest.raises(CloudExError, match="could not be created"):
        store.create(power.new_operation(ALLOCATION, None, "x"))
    assert store.list() == []
    assert os.listdir(store.directory) == []


def test_concurrent_run_for_the_same_allocation_is_refused(env):
    _saved_operation(env, power.CYCLE_SUBMITTED)
    env.store.write(_record())

    with env.operations.lock(ALLOCATION):
        result = invoke([])

    assert result.exit_code == 1
    assert "already handling the power cycle" in result.output
    assert env.api.calls == []
    env.connect.assert_not_called()


def test_fresh_run_is_refused_while_another_run_holds_the_lock(env):
    env.store.write(_record())

    with env.operations.lock(ALLOCATION):
        result = invoke(["--yes"])

    assert result.exit_code == 1
    assert env.api.posts() == []
    assert not env.op_path.exists()


def test_resume_rereads_the_record_under_the_lock(env, monkeypatch):
    _saved_operation(env, power.PREPARED)
    env.store.write(_record())
    real_lock = power.OperationStore.lock

    @contextlib.contextmanager
    def lock_after_other_run_finished(store, allocation_id):
        # Another run completed and removed the record while we waited to start.
        store.delete(allocation_id)
        with real_lock(store, allocation_id):
            yield

    monkeypatch.setattr(power.OperationStore, "lock", lock_after_other_run_finished)

    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert "already finished by another sima-cli run" in result.output
    assert env.api.calls == []
    assert not env.op_path.exists()


def test_cleanup_keeps_connections_created_after_the_cycle(env):
    operation = _saved_operation(env, power.CYCLE_COMPLETED)
    operation["cycle_completed_at"] = 1_000
    env.operations.write(operation)
    env.store.write(dict(_record("b" * 32), created_at=900))
    env.store.write(dict(_record("e" * 32), created_at=2_000))

    result = invoke([])

    assert result.exit_code == 0, result.output
    stopped = [c.args[0]["session_id"] for c in commands.stop_local_forwarder.call_args_list]
    assert stopped == ["b" * 32]


def test_completed_cycle_records_its_completion_time(env):
    env.store.write(_record())
    seen = {}
    real_stop = commands._stop_obsolete_forwarders

    def capture(store, allocation_id, cutoff, **kwargs):
        seen["cutoff"] = cutoff
        seen["record"] = json.loads(env.op_path.read_text())
        return real_stop(store, allocation_id, cutoff, **kwargs)

    with patch.object(commands, "_stop_obsolete_forwarders", capture):
        result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert seen["record"]["phase"] == power.CYCLE_COMPLETED
    assert seen["cutoff"] == seen["record"]["cycle_completed_at"]


def test_lock_unsupported_filesystem_does_not_block_runs(env, monkeypatch):
    _saved_operation(env, power.CYCLE_SUBMITTED)
    env.store.write(_record())
    monkeypatch.setattr(power, "_try_lock", Mock(side_effect=OSError(37, "No locks available")))

    result = invoke([])

    assert result.exit_code == 0, result.output
    assert env.api.posts() == []
    assert commands.LOCK_UNSUPPORTED_WARNING in result.output


def test_supported_locking_prints_no_warning(env):
    env.store.write(_record())

    result = invoke(["--yes", "--no-reconnect"])

    assert result.exit_code == 0, result.output
    assert "does not support file locking" not in result.output


def test_completion_first_seen_on_resume_keeps_tunnels_made_after_submission(env):
    operation = _saved_operation(env, power.CYCLE_SUBMITTED)
    operation["submitted_at"] = 1_000
    env.operations.write(operation)
    env.api.states = ["completed"]
    env.store.write(dict(_record("b" * 32), created_at=900))
    # The user reconnected by hand after the relay cycled but before this resume.
    env.store.write(dict(_record("e" * 32), created_at=1_500))

    result = invoke([])

    assert result.exit_code == 0, result.output
    stopped = [c.args[0]["session_id"] for c in commands.stop_local_forwarder.call_args_list]
    assert stopped == ["b" * 32]


def test_submission_cutoff_judges_tunnels_by_their_attempt_start(env):
    # Completion was not watched, so the cutoff is the submission. The service refuses
    # new peers from then until the cycle is final and disconnects the one it found.
    operation = _saved_operation(env, power.CYCLE_SUBMITTED)
    operation["submitted_at"] = 1_000.0
    env.operations.write(operation)
    env.api.states = ["completed"]
    env.store.write(dict(_record("b" * 32), created_at=900, connected_at=905))
    # In flight at submission: the service disconnected it before the cycle.
    env.store.write(dict(_record("c" * 32), created_at=950, connected_at=1_010.5))
    # Attempt begun after submission: it can only have come up after the cycle.
    env.store.write(dict(_record("e" * 32), created_at=1_200, connected_at=1_205.5))

    result = invoke([])

    assert result.exit_code == 0, result.output
    stopped = [c.args[0]["session_id"] for c in commands.stop_local_forwarder.call_args_list]
    assert sorted(stopped) == ["b" * 32, "c" * 32]


def test_reusing_a_newer_tunnel_drops_the_stopped_pre_cycle_record(env):
    _saved_operation(env, power.RECONNECTING)
    env.store.write(dict(_record("b" * 32), status="disconnected"))  # stopped before the cycle
    newer = dict(_record("e" * 32), status="connected", target="10.252.9.2")
    env.store.write(newer)
    env.connect.side_effect = lambda profile, store, progress, **kwargs: newer  # reused as is

    result = invoke([])

    assert result.exit_code == 0, result.output
    assert [s["session_id"] for s in env.store.list()] == ["e" * 32]


def test_reconnect_keeps_another_allocations_and_running_records(env):
    _saved_operation(env, power.RECONNECTING)
    env.store.write(dict(_record("b" * 32), status="disconnected", forwarder_pid=4242))
    env.store.write(dict(_record("c" * 32, allocation_id=OTHER_ALLOCATION), status="disconnected"))
    newer = dict(_record("e" * 32), status="connected")
    env.store.write(newer)
    env.connect.side_effect = lambda profile, store, progress, **kwargs: newer

    result = invoke([])

    assert result.exit_code == 0, result.output
    assert sorted(s["session_id"] for s in env.store.list()) == ["b" * 32, "c" * 32, "e" * 32]


def test_watched_running_cutoff_reaches_cleanup_as_connection_time(env, monkeypatch):
    env.store.write(_record())  # default fake replies: running, then completed
    seen = {}
    real_stop = commands._stop_obsolete_forwarders

    def capture(store, allocation_id, cutoff, by_attempt=False):
        seen["by_attempt"] = by_attempt
        return real_stop(store, allocation_id, cutoff, by_attempt)

    monkeypatch.setattr(commands, "_stop_obsolete_forwarders", capture)
    result = invoke(["--yes"])

    assert result.exit_code == 0, result.output
    assert seen["by_attempt"] is False


def test_observed_cutoff_still_judges_tunnels_by_connection_time():
    # A parallel connect() begun before a watched "running" reply may come up after the cycle.
    assert not commands._created_before({"created_at": 950, "connected_at": 1_500.0}, 1_000.0)
    assert commands._created_before({"created_at": 950, "connected_at": 1_500.0}, 1_000.0, by_attempt=True)


def test_tunnel_up_within_the_cycles_second_is_ordered_by_subsecond_time(tmp_path, monkeypatch):
    api = Mock()
    api.call.side_effect = [server_command("running"), server_command("completed")]
    monkeypatch.setattr(power, "sleep", Mock())
    monkeypatch.setattr(power.time, "time", lambda: 1_000.25)
    store = power.OperationStore(tmp_path)
    operation = power.new_operation(ALLOCATION, None, "x")
    store.write(operation)

    operation.update(phase=power.CYCLE_SUBMITTED, command_id=COMMAND, submitted_at=999.5)
    store.write(operation)
    power.wait_for_cycle(api, store, operation, Mock())

    cutoff = power.cycle_completed_at(store.load(ALLOCATION))
    assert cutoff == 1_000.25
    assert not commands._created_before({"created_at": 999, "connected_at": 1_000.75}, cutoff)
    assert commands._created_before({"created_at": 990, "connected_at": 1_000.10}, cutoff)


def test_whole_second_cutoff_from_an_older_record_rounds_up():
    assert power.cycle_completed_at({"cycle_completed_at": 1_000}) == 1_001
    assert power.cycle_completed_at({"cycle_completed_at": 1_000.25}) == 1_000.25
    # A tunnel up in the same (rounded-down) second is uncertain: stop it.
    assert commands._created_before({"connected_at": 1_000.3}, power.cycle_completed_at({"cycle_completed_at": 1_000}))


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_dangling_record_symlink_is_unreadable_not_absent(tmp_path):
    store = power.OperationStore(tmp_path)
    os.makedirs(store.directory)
    os.symlink(str(tmp_path / "missing"), os.path.join(store.directory, ALLOCATION + ".json"))

    with pytest.raises(power.UnreadableOperation):
        store.load(ALLOCATION)
    with pytest.raises(power.UnreadableOperation):
        store.list()


def _polls_two_seconds_apart(monkeypatch, statuses):
    """Each status reply arrives 2 s after the previous one."""
    now = [100.0]
    replies = iter(statuses)

    def call(method, path, data=None, deadline=None):
        now[0] += 2.0
        return server_command(next(replies))

    monkeypatch.setattr(power, "sleep", Mock())
    monkeypatch.setattr(power.time, "time", lambda: now[0])
    return Mock(call=Mock(side_effect=call))


def _wait_to_completion(tmp_path, api):
    store = power.OperationStore(tmp_path)
    operation = dict(power.new_operation(ALLOCATION, None, "x"), phase=power.CYCLE_SUBMITTED,
                     command_id=COMMAND, submitted_at=90.0)
    store.write(operation)
    power.wait_for_cycle(api, store, operation, Mock())
    return store.load(ALLOCATION)


def test_watched_cutoff_is_the_last_reply_that_said_running(tmp_path, monkeypatch):
    api = _polls_two_seconds_apart(monkeypatch, ["running", "running", "completed"])

    saved = _wait_to_completion(tmp_path, api)

    assert saved["cycle_completed_at"] == 104.0  # the second "running" reply, not "completed" at 106
    assert saved["completion_observed"] is True
    # Came up after the relay finished but before the "completed" reply: kept.
    assert not commands._created_before({"connected_at": 105.0}, power.cycle_completed_at(saved))


def test_jump_from_queued_to_completed_falls_back_to_the_submission(tmp_path, monkeypatch):
    # No reply said "running": when the cycle ended is unknown (PR #438 review).
    api = _polls_two_seconds_apart(monkeypatch, ["awaiting_disconnect", "queued", "received", "completed"])

    saved = _wait_to_completion(tmp_path, api)

    assert saved["cycle_completed_at"] == 90.0  # submitted_at, not the "completed" reply at 108
    assert saved["completion_observed"] is False
    # Up after the cycle but before the "completed" reply: its attempt began after submission.
    assert not commands._created_before({"created_at": 104, "connected_at": 106.0},
                                        power.cycle_completed_at(saved), by_attempt=True)

def test_first_submission_time_keeps_subsecond_precision(tmp_path, monkeypatch):
    api = Mock()
    api.call.return_value = server_command("queued")
    monkeypatch.setattr(power.time, "time", lambda: 1_234.5)
    store = power.OperationStore(tmp_path)
    operation = power.new_operation(ALLOCATION, None, "x")
    store.write(operation)

    power.submit_cycle(api, store, operation)

    assert store.load(ALLOCATION)["submitted_at"] == 1_234.5


def test_resume_hints_name_the_public_invocation(env, monkeypatch):
    env.store.write(_record())
    _connect_failing_with(env, [DirectHandshakeError("ICE connection state Failed")])

    partial = invoke(["--yes"])

    # The partial-success sentence stays as agreed in vulcan#238, and it now
    # names the command that works, so nothing is appended to it.
    assert power.PARTIAL_SUCCESS in partial.output.replace("\n", " ")
    assert "Resume with:" not in partial.output
    assert " -i cloudex" not in partial.output

    env.api.states = [KeyboardInterrupt()]
    env.operations.delete(ALLOCATION)
    interrupted = invoke(["--yes"])

    assert interrupted.exit_code == 130
    assert "Rerun sima-cli cloudex power-cycle to resume" in interrupted.output


def test_exact_server_response_shape_drives_submit_and_wait_to_completed(tmp_path, monkeypatch):
    # Field names and status values as returned by Vulcan's /v1/p2p/power-commands.
    api = Mock()
    api.call.side_effect = [
        server_command("awaiting_disconnect"),
        server_command("awaiting_disconnect", disconnect_forced=True),
        server_command("queued"),
        server_command("received"),
        server_command("running"),
        server_command("completed", updated_at=1_090),
    ]
    monkeypatch.setattr(power, "sleep", Mock())
    store = power.OperationStore(tmp_path)
    operation = power.new_operation(ALLOCATION, None, "modalix-123")
    store.write(operation)
    progress = Mock()

    assert power.submit_cycle(api, store, operation) == "awaiting_disconnect"
    power.wait_for_cycle(api, store, operation, progress)

    assert api.call.call_args_list[0].args == (
        "POST", power.POWER_COMMANDS_PATH, {"request_id": operation["request_id"], "action": "cycle"})
    for call in api.call.call_args_list[1:]:
        assert call.args == ("GET", power.POWER_COMMANDS_PATH + "/" + COMMAND)
    assert store.load(ALLOCATION)["phase"] == power.CYCLE_COMPLETED
    assert store.load(ALLOCATION)["command_id"] == COMMAND
    labels = [c.args[0] for c in progress.update.call_args_list]
    assert "Power cycle requested" in labels
    assert "Power cycle accepted by the appliance" in labels


def test_legacy_state_field_is_not_mistaken_for_status(tmp_path, monkeypatch):
    api = Mock()
    api.call.return_value = {"command_id": COMMAND, "state": "completed"}
    monkeypatch.setattr(power, "sleep", Mock())
    store = power.OperationStore(tmp_path)
    operation = dict(power.new_operation(ALLOCATION, None, "x"), phase=power.CYCLE_SUBMITTED,
                     command_id=COMMAND, submitted_at=1_000)
    store.write(operation)

    with pytest.raises(power.PowerCyclePending):
        power.wait_for_cycle(api, store, operation, Mock())
    assert store.load(ALLOCATION)["phase"] == power.CYCLE_SUBMITTED


def test_completion_watched_live_uses_the_observed_time(tmp_path, monkeypatch):
    api = Mock()
    api.call.side_effect = [{"status": "running"}, {"status": "completed"}]
    monkeypatch.setattr(power, "sleep", Mock())
    monkeypatch.setattr(power.time, "time", lambda: 5_000)
    store = power.OperationStore(tmp_path)
    operation = dict(power.new_operation(ALLOCATION, None, "x"), phase=power.CYCLE_SUBMITTED,
                     command_id=COMMAND, submitted_at=1_000)
    store.write(operation)

    power.wait_for_cycle(api, store, operation, Mock())

    assert store.load(ALLOCATION)["cycle_completed_at"] == 5_000


def _lock_that_runs(monkeypatch, action):
    real_lock = power.OperationStore.lock

    @contextlib.contextmanager
    def lock(store, allocation_id):
        action(store)  # what another run did while we waited for confirmation
        with real_lock(store, allocation_id) as locked:
            yield locked

    monkeypatch.setattr(power.OperationStore, "lock", lock)


def test_abandon_keeps_a_newer_operation_recorded_while_confirming(env, monkeypatch):
    _saved_operation(env, power.CYCLE_SUBMITTED)
    env.store.write(_record())
    newer = dict(power.new_operation(ALLOCATION, "b" * 32, "modalix-123"),
                 phase=power.CYCLE_SUBMITTED, command_id="p2p-power-newer")
    _lock_that_runs(monkeypatch, lambda store: store.write(newer))

    result = invoke(["--abandon", "--yes"])

    assert result.exit_code == 0, result.output
    assert "nothing was discarded" in result.output
    assert json.loads(env.op_path.read_text())["request_id"] == newer["request_id"]


def test_abandon_keeps_a_record_repaired_while_confirming(env, monkeypatch):
    env.op_path.parent.mkdir(parents=True, exist_ok=True)
    env.op_path.write_text("{not json")
    replacement = dict(power.new_operation(ALLOCATION, None, "modalix-123"),
                       phase=power.CYCLE_SUBMITTED, command_id=COMMAND)
    _lock_that_runs(monkeypatch, lambda store: store.write(replacement))

    result = invoke(["--abandon", "--yes"])

    assert result.exit_code == 0, result.output
    assert "nothing was discarded" in result.output
    assert json.loads(env.op_path.read_text())["request_id"] == replacement["request_id"]


def test_retained_newer_connection_skips_old_peer_wait(env):
    operation = _saved_operation(env, power.WAITING_FOR_DEVICE)
    operation.update(cycle_completed_at=1_000, completion_observed=True)
    env.operations.write(operation)
    env.store.write(dict(_record("e" * 32), created_at=2_000))
    env.api.ice_sessions = [{"session_id": "f" * 32, "status": "connected_direct"}]

    result = invoke([])

    assert result.exit_code == 0, result.output
    assert [c for c in env.api.calls if c[:2] == ("GET", "/v1/p2p/ice-sessions")] == []
    assert "made after the power cycle is kept" in result.output
    env.connect.assert_called_once()


def test_unobserved_completion_still_waits_for_old_peer_cleanup(env):
    # The cutoff is only the submission time: a "newer" tunnel may predate the power cut.
    operation = _saved_operation(env, power.WAITING_FOR_DEVICE)
    operation.update(cycle_completed_at=1_000, completion_observed=False)
    env.operations.write(operation)
    env.store.write(dict(_record("e" * 32), created_at=2_000))

    result = invoke([])

    assert result.exit_code == 0, result.output
    assert [c for c in env.api.calls if c[:2] == ("GET", "/v1/p2p/ice-sessions")]
    assert "made after the power cycle is kept" not in result.output


def test_completion_observed_flag_is_recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(power, "sleep", Mock())
    store = power.OperationStore(tmp_path)
    for states, observed in (([server_command("running"), server_command("completed")], True),
                             ([server_command("completed")], False)):
        api = Mock()
        api.call.side_effect = states
        operation = dict(power.new_operation(ALLOCATION, None, "x"), phase=power.CYCLE_SUBMITTED,
                         command_id=COMMAND, submitted_at=1_000)
        store.write(operation)
        power.wait_for_cycle(api, store, operation, Mock())
        assert store.load(ALLOCATION)["completion_observed"] is observed


def test_retry_after_lost_response_keeps_the_first_submission_time(env, monkeypatch):
    env.store.write(_record())
    env.api.post_error = CloudExError("CloudEx API is unavailable")
    monkeypatch.setattr(power.time, "time", lambda: 1_000.0)

    first = invoke(["--yes"])

    assert first.exit_code == 1
    saved = json.loads(env.op_path.read_text())
    assert saved["phase"] == power.PREPARED and saved["submitted_at"] == 1_000

    env.api.post_error = None
    env.api.states = ["completed"]  # already finished: completion is not watched live
    monkeypatch.setattr(power.time, "time", lambda: 9_000.0)
    seen = {}
    real_stop = commands._stop_obsolete_forwarders

    def capture(store, allocation_id, cutoff, **kwargs):
        seen["cutoff"] = cutoff
        return real_stop(store, allocation_id, cutoff, **kwargs)

    monkeypatch.setattr(commands, "_stop_obsolete_forwarders", capture)
    second = invoke(["--yes"])

    assert second.exit_code == 0, second.output
    first_body, second_body = [c[2] for c in env.api.posts()]
    assert first_body == second_body
    assert seen["cutoff"] == 1_000


def test_submission_time_is_persisted_before_the_post(env):
    env.store.write(_record())
    seen = {}
    env.api.on_post = lambda body: seen.update(json.loads(env.op_path.read_text()))

    result = invoke(["--yes", "--no-reconnect"])

    assert result.exit_code == 0, result.output
    assert seen["phase"] == power.PREPARED
    assert isinstance(seen["submitted_at"], (int, float)) and not isinstance(seen["submitted_at"], bool)


@pytest.mark.parametrize("local_status", ["failed", "recovery-failed"])
def test_power_cycle_drops_dead_forwarder_report_before_repeated_reconnect(tmp_path, monkeypatch, local_status):
    from sima_cli.cloudex import client

    store = SessionStore(tmp_path / "cloudex")
    session = dict(_record(), created_at=900, forwarder_pid=123)
    store.write(session)
    report = store.runtime_paths(session["session_id"])[2]
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps({"status": local_status}))
    monkeypatch.setattr(commands, "_authorize_tunnel_cleanup", Mock())
    monkeypatch.setattr(commands, "stop_local_forwarder", Mock())
    commands._stop_obsolete_forwarders(store, ALLOCATION, 1000)
    assert not report.exists()
    assert store.list()[0]["status"] == "disconnected"
    assert "forwarder_pid" not in store.list()[0]

    monkeypatch.setattr(client, "_forwarder_running", lambda _: False)
    monkeypatch.setattr(client, "_remote_session", lambda *_a, **_k: ("failed", None))
    monkeypatch.setattr(commands, "_authorize_supported_host", Mock())
    monkeypatch.setattr(commands.power, "device_not_ready", lambda _: False)
    monkeypatch.setattr(commands.power, "allocation_ended", lambda _: False)
    disconnect = Mock(side_effect=lambda old, store, *_args, **_kwargs: store.delete(old["session_id"]))
    monkeypatch.setattr(client, "disconnect_session", disconnect)
    profile = dict(environment=session["environment"], api_url=session["api_url"], requester=session["requester"],
                   allocation_id=ALLOCATION, allocation_secret=SECRET)
    connected = dict(_record("d" * 32), status="connected")
    attempts = []
    def reconnect(profile, store, progress):
        assert client._reconcile_existing_connection(profile, store, progress) is None
        attempts.append(True)
        if len(attempts) == 1:
            raise CloudExError("transient setup failure")
        store.write(connected)
        return connected
    monkeypatch.setattr(commands, "connect", reconnect)
    with pytest.raises(power.PowerCyclePending):
        commands._reconnect_after_cycle(profile, store, session, "devkit")
    assert store.list()[0]["status"] == "disconnected"
    assert commands._reconnect_after_cycle(profile, store, session, "devkit") == connected
    assert len(attempts) == 2
    assert disconnect.call_count == 2


def test_stopping_legacy_forwarder_keeps_remote_id_for_direct_cleanup(tmp_path, monkeypatch):
    from sima_cli.cloudex import client
    store = SessionStore(tmp_path / "cloudex")
    local_id, remote_id = "b" * 32, "e" * 32
    store.write(dict(_record(local_id), created_at=900, forwarder_pid=123))
    report = store.runtime_paths(local_id)[2]
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps({"session_id": remote_id, "status": "recovery-failed"}))
    monkeypatch.setattr(commands, "_authorize_tunnel_cleanup", Mock())
    monkeypatch.setattr(commands, "stop_local_forwarder", Mock())
    commands._stop_obsolete_forwarders(store, ALLOCATION, 1000)
    session = store.list()[0]
    assert session["remote_session_id"] == remote_id
    assert not report.exists()
    api = Mock()
    api.call.side_effect = [{"status": "closing"}, {"status": "closed", "cleanup_confirmed": True}]
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))
    client.disconnect_session(session, store, Mock(), authorize=False)
    assert [call.args for call in api.call.call_args_list] == [
        ("DELETE", "/v1/p2p/ice-sessions/" + remote_id),
        ("GET", "/v1/p2p/ice-sessions/" + remote_id),
    ]



def test_power_cycle_ignores_expired_records_when_selecting(env):
    env.store.write(dict(_record("e" * 32, OTHER_ALLOCATION, "expired-board"), expires_at=1))
    env.store.write(_record())
    result = invoke(["--yes", "--no-reconnect"])
    assert result.exit_code == 0, result.output
    assert "expired-board" not in result.output
    assert env.api.profiles[0]["allocation_id"] == ALLOCATION
    assert len(env.api.posts()) == 1


def test_power_cycle_only_expired_records_sends_nothing(env):
    env.store.write(dict(_record(), expires_at=1))
    result = invoke(["--yes"])
    assert result.exit_code == 0, result.output
    assert "No unexpired CloudEx connections" in result.output
    assert env.api.calls == []


def test_power_cycle_picker_receives_only_unexpired_records(env, monkeypatch):
    env.store.write(dict(_record("c" * 32, "c" * 32, "expired-board"), expires_at=1))
    env.store.write(_record())
    env.store.write(_record("e" * 32, OTHER_ALLOCATION, "second-board"))
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)
    chooser = Mock(side_effect=lambda sessions: sessions[:1])
    monkeypatch.setattr(commands, "_choose_session", chooser)
    result = invoke(["--yes", "--no-reconnect"])
    assert result.exit_code == 0, result.output
    assert len(chooser.call_args.args[0]) == 2
    assert all(s["device"] != "expired-board" for s in chooser.call_args.args[0])



def test_power_cycle_reconnect_profile_retains_board_metadata():
    record = dict(_record(), device_id="actual-board-123", location="Toronto")
    profile = commands._session_profile(record)
    assert profile["device_id"] == "actual-board-123"
    assert profile["location"] == "Toronto"


def test_expired_session_cannot_start_a_power_cycle(env):
    env.store.write(dict(_record(), expires_at=1))
    result = invoke(["--session", "bbb", "--yes"])
    assert result.exit_code == 1
    assert env.api.calls == []


@pytest.mark.parametrize("phase", [power.PREPARED, power.CYCLE_SUBMITTED])
def test_missing_saved_cycle_credential_explained_before_prompt(env, monkeypatch, phase):
    _saved_operation(env, phase)
    # A different current allocation must not supply credentials for the saved request.
    env.store.write(_record("e" * 32, OTHER_ALLOCATION, "current-board"))
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)
    result = invoke([], input="")
    output = result.output.replace("\n", " ")
    assert "An unfinished power-cycle request is saved for modalix-123" in output
    assert ALLOCATION in output
    assert "local connection record is missing" in output
    assert "allocation credential needed to resume it" in output
    assert "--abandon" in output
    assert "sends nothing to the DevKit" in output
    assert "--session SESSION_ID" in output
    assert result.output.index("An unfinished power-cycle") < result.output.index("CloudEx allocation key")
    assert env.api.calls == []
    assert env.op_path.exists()
    _assert_no_secret(env, result)


def test_missing_saved_cycle_credential_explained_noninteractively(env):
    _saved_operation(env, power.PREPARED)
    result = invoke(["--yes"])
    output = result.output.replace("\n", " ")
    assert result.exit_code == 2
    assert "unfinished power-cycle request" in output
    assert "modalix-123" in output
    assert "--abandon" in output
    assert "--session SESSION_ID" in output
    assert "--key-file or --key-stdin" in output
    assert env.api.calls == []
    _assert_no_secret(env, result)
