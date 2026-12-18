import base64
import contextlib
import json
import os
import select
import signal
import stat
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sima_cli.cloudex import client, installer


@pytest.fixture(autouse=True)
def host_platform(monkeypatch):
    # Lifecycle tests must not depend on tools installed on the test host.
    monkeypatch.setattr(client, "sys", SimpleNamespace(platform="linux", version_info=sys.version_info))
    monkeypatch.setattr(client, "_forwarder_address_schemes", Mock(return_value=frozenset()))


def allocation_profile(environment="vulcan-staging"):
    return {
        "environment": environment,
        "api_url": "https://cloudex.example.test",
        "requester": "user-1",
        "allocation_id": "a" * 32,
        "allocation_secret": "s" * 48,
    }


def session_record(session_id="b" * 32):
    profile = allocation_profile()
    return {
        "version": 1,
        "session_id": session_id,
        "environment": profile["environment"],
        "api_url": profile["api_url"],
        "requester": profile["requester"],
        "allocation_id": profile["allocation_id"],
        "api_secret": profile["allocation_secret"],
        "forwarder_pid": 123,
        "status": "connected",
        "target": "10.252.1.2",
    }


@pytest.mark.parametrize("environment", [
    "vulcan-staging", "vulcan-production", "arthas-staging", "arthas-production",
    "custom-environment",
])
def test_decode_key_accepts_exact_allocation_contract(environment):
    profile = allocation_profile(environment)
    encoded = base64.b64encode(json.dumps(profile).encode()).decode()

    assert client.decode_key(encoded) == profile


@pytest.mark.parametrize("environment", ["", None, 123, [], {}])
def test_decode_key_rejects_invalid_environment(environment):
    profile = allocation_profile(environment)
    encoded = base64.b64encode(json.dumps(profile).encode()).decode()

    with pytest.raises(client.CloudExError, match="invalid value"):
        client.decode_key(encoded)


@pytest.mark.parametrize(
    "value",
    ["not-base64", base64.b64encode(b"[]").decode(), base64.b64encode(b"{}").decode()],
)
def test_decode_key_rejects_invalid_profiles(value):
    with pytest.raises(client.CloudExError, match="--key"):
        client.decode_key(value)


def test_session_store_keeps_independent_secure_records(tmp_path):
    store = client.SessionStore(tmp_path / "cloudex")
    first = session_record("a" * 32)
    second = session_record("b" * 32)

    store.write(first)
    store.write(second)

    assert [item["session_id"] for item in store.list()] == ["a" * 32, "b" * 32]
    assert stat.S_IMODE(store.path(first["session_id"]).stat().st_mode) == 0o600
    assert stat.S_IMODE(store.sessions_dir.stat().st_mode) == 0o700


def test_session_store_preserves_only_failed_forwarder_log(tmp_path):
    store = client.SessionStore(tmp_path / "cloudex")
    session_id = "f" * 32
    runtime, config, report, log = store.runtime_paths(session_id)
    runtime.mkdir(parents=True)
    config.write_text('{"signaling_token":"secret"}')
    report.write_text('{"status":"failed"}')
    log.write_text("kerrigan-p2p-forwarder: session configuration accepted\n")
    log.chmod(0o600)
    store.write_recovery({"session_id": session_id, "status": "creating"})

    store.delete(session_id, preserve_log=True)

    assert log.read_text().startswith("kerrigan-p2p-forwarder")
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert not config.exists()
    assert not report.exists()
    assert not store.recovery_path(session_id).exists()


def test_session_store_migrates_incomplete_rows_out_of_connection_list(tmp_path):
    store = client.SessionStore(tmp_path / "cloudex")
    incomplete = session_record("c" * 32)
    incomplete.pop("target")
    incomplete["status"] = "cleanup-pending"
    store.write(incomplete)

    assert store.list() == []
    assert not store.path(incomplete["session_id"]).exists()
    assert store.list_recovery() == [incomplete]
    assert stat.S_IMODE(store.recovery_path(incomplete["session_id"]).stat().st_mode) == 0o600


def test_forwarder_override_is_authoritative(tmp_path, monkeypatch):
    override = tmp_path / "missing-forwarder"
    monkeypatch.setenv("SIMA_CLOUDEX_FORWARDER", str(override))
    monkeypatch.setattr(client.shutil, "which", Mock(return_value="/usr/local/bin/kerrigan-p2p-forwarder"))

    with pytest.raises(client.CloudExError, match="not installed"):
        client.find_forwarder()

    client.shutil.which.assert_not_called()


@pytest.mark.parametrize("environment", [
    "vulcan-staging", "vulcan-production", "arthas-staging", "arthas-production",
    "custom-environment",
])
@pytest.mark.parametrize("restored", [False, True])
def test_api_signs_allocation_scoped_request(monkeypatch, environment, restored):
    response = Mock(ok=True)
    response.json.return_value = {"status": "connected_direct"}
    request = Mock(return_value=response)
    monkeypatch.setattr(client.tls, "request", request)
    profile = allocation_profile(environment)
    # Routing must use api_url, independently of the descriptive environment.
    profile["api_url"] = "https://independent-backend.example.test"
    encoded = base64.b64encode(json.dumps(profile).encode()).decode()
    decoded = client.decode_key(encoded)
    if restored:
        session = dict(decoded, api_secret=decoded["allocation_secret"])
        api = client.CloudExAPI.from_session(session)
    else:
        api = client.CloudExAPI.from_profile(decoded)

    assert api.call("POST", "/v1/p2p/ice-sessions", {"request_id": "b" * 32}) == {
        "status": "connected_direct"
    }

    assert request.call_args.args == ("POST", profile["api_url"] + "/v1/p2p/ice-sessions")
    kwargs = request.call_args.kwargs
    assert kwargs["headers"]["x-p2p-allocation-id"] == "a" * 32
    assert len(kwargs["headers"]["x-p2p-signature"]) == 64
    assert "allocation_secret" not in kwargs["data"].decode()


@pytest.mark.parametrize("path", ["direct", "relay"])
@pytest.mark.parametrize("schemes,expected_scheme", [
    (frozenset(), None), (frozenset({"stable-v1"}), "stable-v1"),
    (frozenset({"stable-v1", "stable-v2"}), "stable-v2"),
])
@pytest.mark.parametrize("host,bootstrap", [("linux", False), ("darwin", False), ("darwin", True)])
def test_connect_persists_connected_session_and_removes_ephemeral_config(tmp_path, monkeypatch, host, bootstrap, path, schemes, expected_scheme):
    client.sys.platform = host
    monkeypatch.setattr(client, "_forwarder_address_schemes", Mock(return_value=schemes))
    which = Mock(return_value="/opt/homebrew/bin/tool")
    if bootstrap:
        which.side_effect = [None, None, "/opt/homebrew/bin/brew",
                             "/opt/homebrew/bin/wg", "/opt/homebrew/bin/wireguard-go"]
    monkeypatch.setattr(client.shutil, "which", which)
    brew = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(client.subprocess, "run", brew)
    store = client.SessionStore(tmp_path / "cloudex")
    forwarder = tmp_path / "forwarder"
    forwarder.write_text("binary")
    forwarder.chmod(0o755)
    process = Mock(pid=123, poll=Mock(return_value=None))
    allocated = {
        "session_id": "d" * 32,
        "diagnostics": True,
        "diagnostics_version": 2 if path == "direct" else 1,
        "diagnostics_metadata": path == "direct",
        "expires_at": "9999999999",
        "target_id": "ll2",
        "device_id": "modalix-actual-id",
        "location": "Toronto lab",
        "wireguard": {"remote_address": "10.252.1.2/32"},
        "extension_url": "https://arthas.example/v1/p2p/ice-sessions/end",
    }
    api = Mock()
    api.url = allocation_profile()["api_url"]
    api.requester = allocation_profile()["requester"]
    api.secret = allocation_profile()["allocation_secret"]
    api.allocation_id = allocation_profile()["allocation_id"]
    api.call.return_value = allocated
    monkeypatch.setattr(installer, "ensure_forwarder", Mock(return_value=forwarder))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))
    configs = []

    def start(command, **_kwargs):
        # The configuration is removed once connected, so read it as the forwarder would.
        with open(command[command.index("--config") + 1], encoding="utf-8") as stream:
            configs.append(json.load(stream))
        return process

    popen = Mock(side_effect=start)
    monkeypatch.setattr(client.subprocess, "Popen", popen)
    wait_forwarder = Mock(return_value={"status": "connected", "path": path})
    monkeypatch.setattr(client, "_wait_forwarder", wait_forwarder)
    monkeypatch.setattr(client.time, "time", Mock(return_value=1000.25))

    cleanup = Mock()
    monkeypatch.setattr(client, "disconnect_session", cleanup)
    upload = Mock(side_effect=client.CloudExError("Diagnostics unavailable"))
    result = client.connect(allocation_profile(), store, Mock(), attempts=1, transport="p2p", report_diagnostics=upload)
    cleanup.assert_not_called()
    assert upload.call_args.args == (api.allocation_id, allocated["session_id"], path, [])
    if path == "direct":
        assert upload.call_args.kwargs["timing"]["setup_ms"] >= 0
        assert upload.call_args.kwargs["client"]["sima_cli_version"] == client.__version__
    else:
        assert upload.call_args.kwargs == {}

    if bootstrap:
        assert brew.call_args.args[0] == ["/opt/homebrew/bin/brew", "install", "wireguard-tools", "wireguard-go"]
    else:
        brew.assert_not_called()
    assert result["device"] == "ll2"
    assert result["device_id"] == "modalix-actual-id"
    assert result["location"] == "Toronto lab"
    assert result["target"] == "10.252.1.2"
    assert result["ice_path"] == path
    assert result["expires_at"] == 9999999999.0
    assert store.list()[0]["api_secret"] == allocation_profile()["allocation_secret"]
    # Sub-second: power-cycle cleanup orders this tunnel against the relay cycle.
    assert store.list()[0]["connected_at"] == 1000.25
    assert not store.runtime_paths(result["session_id"])[1].exists()
    # The forwarder follows an operator's extension through this URL (kerrigan#378);
    # dropping it would end every extended session at its original deadline.
    assert configs[0]["extension_url"] == allocated["extension_url"]
    assert not {"diagnostics", "diagnostics_version", "diagnostics_metadata"} & set(configs[0])
    command = popen.call_args.args[0]
    assert command[:3] == ["sudo", "-n", "--"]
    if host == "darwin":
        assert command[3:6] == ["/usr/bin/env", "PATH=" + client.MACOS_TUNNEL_PATH, str(forwarder)]
    else:
        assert command[3] == str(forwarder)
    assert popen.call_args.kwargs["stdin"] is client.subprocess.DEVNULL
    assert popen.call_args.kwargs.items() >= client._own_process_group().items()
    # A new session would drop the terminal that sudo -n's cached credentials need.
    assert "start_new_session" not in popen.call_args.kwargs
    create_data = {"request_id": result["session_id"]}
    if expected_scheme:
        create_data["address_scheme"] = expected_scheme
    api.call.assert_called_once_with(
        "POST", "/v1/p2p/ice-sessions", create_data,
        deadline=1060.25,
    )
    assert result["remote_session_id"] == "d" * 32
    assert wait_forwarder.call_args.args[4] == 1060.25


@pytest.mark.parametrize("version,expected", [
    ((3, 10, 12), {"preexec_fn": os.setpgrp}),
    ((3, 11, 0), {"process_group": 0}),
])
def test_own_process_group_uses_native_option_when_available(version, expected):
    client.sys.version_info = version
    assert client._own_process_group() == expected


@pytest.mark.skipif(not hasattr(os, "setpgrp"), reason="needs POSIX process groups")
@pytest.mark.parametrize("own_group,survives", [(False, False), (True, True)])
def test_forwarder_survives_exit_of_one_command_terminal_session(own_group, survives):
    # Issue #425: `wsl -e bash -lc '... cloudex connect'` makes connect the
    # session leader of its terminal. Its exit sends SIGHUP to the terminal's
    # foreground process group, which used to include the forwarder.
    import pty

    read_end, write_end = os.pipe()
    leader, terminal = pty.fork()
    if leader == 0:
        try:
            options = client._own_process_group() if own_group else {}
            forwarder = subprocess.Popen(
                ["sleep", "30"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, pass_fds=(write_end,), **options,
            )
            os.write(write_end, b"%d\n" % forwarder.pid)
        finally:
            os._exit(0)
    os.close(write_end)
    forwarder = None
    try:
        forwarder = int(os.read(read_end, 32))
        os.waitpid(leader, 0)
        # The pipe reaches EOF only once the forwarder, its last holder, exits.
        ready, _, _ = select.select([read_end], [], [], 1.0)
        exited = bool(ready) and os.read(read_end, 1) == b""
    finally:
        if forwarder:
            try:
                os.kill(forwarder, signal.SIGKILL)
            except ProcessLookupError:
                pass
        os.close(read_end)
        os.close(terminal)
    assert exited is not survives


def test_connection_deadline_honors_shorter_server_setup_expiry(monkeypatch):
    monkeypatch.setattr(client.time, "time", Mock(return_value=1000))

    assert client._connection_deadline({
        "setup_expires_at": 1045,
        "expires_at": 5000,
    }, 1060) == 1045


def test_wait_forwarder_timeout_prints_sanitized_diagnostic_log(tmp_path, monkeypatch):
    session_id = "b" * 32
    report = tmp_path / "report.json"
    log = tmp_path / "forwarder.log"
    log.write_text(
        "untrusted output that must not be printed\n"
        "kerrigan-p2p-forwarder: joined authenticated signaling session\n"
    )
    process = Mock(poll=Mock(return_value=None))
    clock = Mock(return_value=1998.9)
    monkeypatch.setattr(client.time, "time", clock)

    def reach_deadline(_seconds):
        clock.return_value = 1999
        with log.open("a") as stream:
            stream.write("kerrigan-p2p-forwarder: WireGuard public key received through signaling\n")
            stream.write("kerrigan-p2p-forwarder: ICE connection state Failed\n")

    monkeypatch.setattr(client.time, "sleep", reach_deadline)

    with pytest.raises(client.DirectHandshakeError, match="deadline expired") as raised:
        client._wait_forwarder(
            session_id, process, report, log, 1999, Mock()
        )

    message = str(raised.value)
    assert "Forwarder log" in message
    assert "last host stage: WireGuard public key received through signaling" in message
    assert "ICE connection state Failed" in message
    assert "untrusted output" not in message


@pytest.mark.parametrize("stages, remote, expected", [
    (["joined authenticated signaling session"], "waiting_for_device", client.DeviceNotJoinedError),
    # The host saw the DevKit's credentials even though the last poll predates them.
    (["joined authenticated signaling session", "remote ICE credentials received"],
     "waiting_for_device", client.DirectHandshakeError),
    (["joined authenticated signaling session"], "gathering_candidates", client.DirectHandshakeError),
    # The DevKit joined and the forwarder moved past that stage before failing.
    (["joined authenticated signaling session", "remote ICE credentials received",
      "selected ICE path direct", "WireGuard public key sent through signaling"],
     "waiting_for_device", client.DirectHandshakeError),
    # The host itself never reached signaling; the DevKit is not to blame.
    (["session configuration accepted"], "waiting_for_device", client.DirectHandshakeError),
])
def test_wait_forwarder_reports_a_devkit_that_never_joined(tmp_path, monkeypatch, stages, remote, expected):
    log = tmp_path / "forwarder.log"
    log.write_text("".join("kerrigan-p2p-forwarder: {}\n".format(stage) for stage in stages))
    clock = Mock(return_value=1998.9)
    monkeypatch.setattr(client.time, "time", clock)
    monkeypatch.setattr(client.time, "sleep", lambda _seconds: setattr(clock, "return_value", 1999))

    with pytest.raises(client.DirectHandshakeError, match="deadline expired") as raised:
        client._wait_forwarder(
            "b" * 32, Mock(poll=Mock(return_value=None)), tmp_path / "report.json", log, 1999, Mock(),
            remote_status=lambda _deadline: {"status": remote},
        )

    assert type(raised.value) is expected


@pytest.mark.parametrize("confirmation", ["report", "log"])
def test_wait_forwarder_accepts_confirmation_at_deadline(tmp_path, monkeypatch, confirmation):
    session_id = "b" * 32
    report = tmp_path / "report.json"
    log = tmp_path / "forwarder.log"
    log.write_text("kerrigan-p2p-forwarder: selected ICE path relay\n")
    clock = Mock(return_value=99.9)
    monkeypatch.setattr(client.time, "time", clock)

    def confirm(_seconds):
        clock.return_value = 100
        if confirmation == "report":
            report.write_text(json.dumps({
                "session_id": session_id, "status": "connected", "path": "relay",
            }))
        else:
            with log.open("a") as stream:
                stream.write("kerrigan-p2p-forwarder: WireGuard handshake confirmed\n")

    monkeypatch.setattr(client.time, "sleep", confirm)
    process = Mock(poll=Mock(return_value=None))
    remote_status = Mock(return_value={})

    result = client._wait_forwarder(
        session_id, process, report, log, 100, Mock(), remote_status=remote_status,
    )

    assert result == {"session_id": session_id, "status": "connected", "path": "relay"}
    remote_status.assert_called_once_with(100)


def test_wait_forwarder_extends_p2p_attempt_when_it_selects_relay(tmp_path, monkeypatch):
    session_id = "b" * 32
    report = tmp_path / "report.json"
    log = tmp_path / "forwarder.log"
    log.write_text(
        "kerrigan-p2p-forwarder: selected ICE path relay\n"
        "kerrigan-p2p-forwarder: starting WireGuard tunnel\n"
    )
    clock = Mock(return_value=100)
    monkeypatch.setattr(client.time, "time", clock)

    def confirm(_seconds):
        clock.return_value = 105
        report.write_text(json.dumps({
            "session_id": session_id, "status": "connected", "path": "relay",
        }))

    monkeypatch.setattr(client.time, "sleep", confirm)
    process = Mock(poll=Mock(return_value=None))
    remote_status = Mock(return_value={})

    result = client._wait_forwarder(
        session_id, process, report, log, 100, Mock(),
        remote_status=remote_status, relay_deadline=115,
    )

    assert result["path"] == "relay"
    assert result["status"] == "connected"
    remote_status.assert_called_once_with(115)


def test_failed_connect_keeps_the_reported_host_diagnostics(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    forwarder = tmp_path / "forwarder"
    forwarder.write_text("binary")
    forwarder.chmod(0o755)
    process = Mock(pid=123, poll=Mock(return_value=None))
    allocated = {
        "session_id": "d" * 32,
        "expires_at": 9999999999,
        "target_id": "ll2",
        "wireguard": {"remote_address": "10.252.1.2/32"},
    }
    api = Mock()
    api.url = allocation_profile()["api_url"]
    api.requester = allocation_profile()["requester"]
    api.secret = allocation_profile()["allocation_secret"]
    api.allocation_id = allocation_profile()["allocation_id"]

    def api_call(method, _path, _data=None, **_kwargs):
        if method == "POST":
            return allocated
        if method == "DELETE":
            return {"status": "closing"}
        return {"status": "closed", "cleanup_confirmed": True}

    api.call.side_effect = api_call
    monkeypatch.setattr(installer, "ensure_forwarder", Mock(return_value=forwarder))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))
    monkeypatch.setattr(client.subprocess, "Popen", Mock(return_value=process))
    monkeypatch.setattr(client, "_stop_forwarder", Mock())

    def fail_after_start(_session_id, _process, _report, log_path, *_args, **_kwargs):
        log_path.write_text("kerrigan-p2p-forwarder: joined authenticated signaling session\n")
        raise client.CloudExError("DevKit ICE startup failed; host diagnostics: " + str(log_path))

    monkeypatch.setattr(client, "_wait_forwarder", fail_after_start)

    with pytest.raises(client.CloudExError, match="host diagnostics") as raised:
        client.connect(allocation_profile(), store, Mock(), attempts=1, transport="p2p")

    log_path = store.runtime_paths(next(store.runtime_dir.iterdir()).name)[3]
    assert str(log_path) in str(raised.value)
    assert log_path.exists()
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
    assert not store.runtime_paths(log_path.parent.name)[1].exists()
    assert not store.runtime_paths(log_path.parent.name)[2].exists()


def test_forwarder_failure_explains_sudo_terminal_requirement(tmp_path):
    log = tmp_path / "forwarder.log"
    log.write_text("sudo: a password is required\n")

    assert client._forwarder_failure(log) == (
        "administrator authorization is required; run CloudEx from an interactive terminal"
    )


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        (
            "kernel WireGuard is unavailable and wireguard-go is unavailable",
            "this kernel lacks WireGuard support and the wireguard-go fallback is not installed",
        ),
        (
            "assign WireGuard address",
            "the host could not assign the CloudEx tunnel address",
        ),
        (
            "add WireGuard route",
            "the host could not add the CloudEx device route",
        ),
        (
            "configure WireGuard peer",
            "the host could not configure the CloudEx WireGuard peer",
        ),
    ],
)
def test_forwarder_failure_preserves_safe_linux_tunnel_diagnostic(
    tmp_path, detail, expected
):
    log = tmp_path / "forwarder.log"
    log.write_text(
        "kerrigan-p2p-forwarder: starting WireGuard tunnel\n"
        "kerrigan-p2p-forwarder: {}\n".format(detail)
    )

    assert client._forwarder_failure(log) == (
        expected + "; last stage: starting WireGuard tunnel"
    )


def test_wait_forwarder_preserves_path_when_handshake_log_wins_report_race(tmp_path):
    session_id = "b" * 32
    report = tmp_path / "report.json"
    report.write_text(json.dumps({
        "session_id": session_id,
        "status": "checking",
        "path": "direct",
    }))
    log = tmp_path / "forwarder.log"
    log.write_text(
        "kerrigan-p2p-forwarder: selected ICE path direct\n"
        "kerrigan-p2p-forwarder: WireGuard handshake confirmed\n"
    )
    process = Mock(poll=Mock(return_value=None))

    result = client._wait_forwarder(
        session_id, process, report, log, 9999999999, Mock()
    )

    assert result == {"session_id": session_id, "status": "connected", "path": "direct"}


def test_wait_forwarder_surfaces_devkit_failure_and_diagnostic_paths(tmp_path):
    session_id = "b" * 32
    report = tmp_path / "report.json"
    log = tmp_path / "forwarder.log"
    log.write_text("kerrigan-p2p-forwarder: joined authenticated signaling session\n")
    process = Mock(poll=Mock(return_value=None))
    device_log = "/var/lib/kerrigan/ice-diagnostics/" + session_id + ".forwarder.log"

    with pytest.raises(client.CloudExError, match="DevKit ICE startup failed") as raised:
        client._wait_forwarder(
            session_id,
            process,
            report,
            log,
            9999999999,
            Mock(),
            remote_status=lambda _deadline: {
                "status": "failed",
                "last_error": "DevKit ICE startup failed; device diagnostics: " + device_log,
            },
        )

    assert device_log in str(raised.value)
    assert str(log) in str(raised.value)
    # Distinct for the power-cycle reconnect, and never retried by connect() itself.
    assert type(raised.value) is client.DeviceStartFailedError
    assert not isinstance(raised.value, client.DirectHandshakeError)


def test_plain_connect_fails_fast_when_the_allocated_devkit_is_offline(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    forwarder = tmp_path / "forwarder"
    forwarder.write_text("binary")
    forwarder.chmod(0o755)
    offline = client.APIError(409, json.dumps({
        "error": "Allocated device is offline, stale, unhealthy, in maintenance or no longer Development"}))
    api = Mock(url=allocation_profile()["api_url"], requester=allocation_profile()["requester"],
               secret=allocation_profile()["allocation_secret"],
               allocation_id=allocation_profile()["allocation_id"])
    posts = []

    def api_call(method, path, _data=None, **_kwargs):
        if method == "POST":
            posts.append(path)
            raise offline
        raise client.APIError(404, '{"error":"ICE session not found"}')

    api.call.side_effect = api_call
    monkeypatch.setattr(installer, "ensure_forwarder", Mock(return_value=forwarder))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))
    monkeypatch.setattr(client, "_stop_forwarder", Mock())

    with pytest.raises(client.APIError) as raised:
        client.connect(allocation_profile(), store, Mock())  # auto transport: up to 3 attempts

    assert raised.value is offline  # same error and message as before
    assert posts == ["/v1/p2p/ice-sessions"]


def test_plain_connect_fails_fast_when_the_devkit_side_fails_to_start(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    forwarder = tmp_path / "forwarder"
    forwarder.write_text("binary")
    forwarder.chmod(0o755)
    allocated = {"session_id": "d" * 32, "expires_at": 9999999999, "target_id": "ll2",
                 "wireguard": {"remote_address": "10.252.1.2/32"}}
    api = Mock(url=allocation_profile()["api_url"], requester=allocation_profile()["requester"],
               secret=allocation_profile()["allocation_secret"],
               allocation_id=allocation_profile()["allocation_id"])
    posts = []

    def api_call(method, path, _data=None, **_kwargs):
        if method == "POST":
            posts.append(path)
            return allocated
        if method == "DELETE":
            return {"status": "closing"}
        return {"status": "closed", "cleanup_confirmed": True}

    api.call.side_effect = api_call
    monkeypatch.setattr(installer, "ensure_forwarder", Mock(return_value=forwarder))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))
    monkeypatch.setattr(client.subprocess, "Popen", Mock(return_value=Mock(pid=123, poll=Mock(return_value=None))))
    monkeypatch.setattr(client, "_stop_forwarder", Mock())
    monkeypatch.setattr(client, "_wait_forwarder", Mock(side_effect=client.DeviceStartFailedError(
        "allocation missing, expired or in use; host diagnostics: x")))

    with pytest.raises(client.DeviceStartFailedError, match="allocation missing"):
        client.connect(allocation_profile(), store, Mock())  # auto transport: up to 3 attempts

    assert [p for p in posts if p == "/v1/p2p/ice-sessions"] == ["/v1/p2p/ice-sessions"]


def test_connect_installs_develop_forwarder_when_missing(tmp_path, monkeypatch):
    from sima_cli.cloudex import installer

    store = client.SessionStore(tmp_path / "cloudex")
    forwarder = tmp_path / "kerrigan-p2p-forwarder"
    api = Mock(
        url=allocation_profile()["api_url"],
        requester=allocation_profile()["requester"],
        secret=allocation_profile()["allocation_secret"],
        allocation_id=allocation_profile()["allocation_id"],
    )
    api.call.side_effect = client.APIError(403, "rejected")
    monkeypatch.setattr(installer, "find_forwarder", Mock(side_effect=client.CloudExError("missing")))
    install = Mock(return_value={"path": forwarder})
    monkeypatch.setattr(installer, "install_forwarder", install)
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))

    with pytest.raises(client.APIError, match="rejected"):
        client.connect(allocation_profile(), store, Mock(), attempts=1, transport="p2p")

    assert install.call_args.args[0] == "develop"
    assert install.call_args.kwargs["progress"] is not None


def test_connect_reuses_live_tunnel_for_same_allocation(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    session["ice_path"] = "unknown"
    store.write(session)
    monkeypatch.setattr(installer, "ensure_forwarder", Mock(return_value=tmp_path / "forwarder"))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(
        client,
        "inspect_session",
        Mock(return_value={"connected": True, "status": "connected", "path": "direct"}),
    )
    api = Mock()
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))

    result = client.connect(allocation_profile(), store, Mock(), attempts=1, transport="p2p")

    assert result["session_id"] == session["session_id"]
    assert result["ice_path"] == "direct"
    api.call.assert_not_called()
    installer.ensure_forwarder.assert_not_called()
    client._forwarder_address_schemes.assert_not_called()


def test_remote_session_id_migrates_from_forwarder_report(tmp_path):
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    _runtime, _config, report, _log = store.runtime_paths(session["session_id"])
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps({
        "session_id": "e" * 32,
        "status": "connected",
        "path": "direct",
    }))

    assert client._remote_session_id(session, store) == "e" * 32


@pytest.mark.parametrize("expired,running,local_status,remote_status,reason", [
    (True, False, "failed", "not found", client.LEASE_EXPIRED),
    (True, True, "connected", "connected_relay", client.LEASE_EXPIRED),
    (False, False, "failed", "not found", "tunnel stopped"),
    (False, True, "failed", "not found", "tunnel failed"),
    (False, True, "connected", "not found", "closed on server"),
    (False, True, "connected", "closed", "closed on server"),
    (False, True, "connected", "unavailable", "CloudEx status unavailable"),
    (False, True, "connected", "waiting_for_device", "server: waiting_for_device"),
    (False, True, "connected", "connected_relay", None),
])
def test_disconnect_reason_names_the_first_failed_check(expired, running, local_status, remote_status, reason):
    assert client._disconnect_reason(
        expired=expired, running=running, local_status=local_status, remote_status=remote_status,
    ) == reason


@pytest.mark.parametrize("response,expected", [
    ({"status": "connected_direct"}, "connected_direct"),
    ({}, "unknown"),
    (client.APIError(404, "not found"), "not found"),
    (client.APIError(409, '{"error":"session closed or expired"}'), "closed"),
    (client.APIError(409, '{"error":"conflict"}'), "API error (HTTP 409)"),
    (client.APIError(500, "internal error"), "unavailable"),
    (client.TransportError("network unreachable"), "unavailable"),
    (client.CloudExError("invalid configuration"), "API error"),
    (client.APIError(401, "unauthorized"), "API error (HTTP 401)"),
    (client.APIError(403, "forbidden"), "API error (HTTP 403)"),
])
def test_remote_status_separates_closed_sessions_from_unreachable_service(tmp_path, monkeypatch, response, expected):
    api = Mock()
    if isinstance(response, Exception):
        api.call.side_effect = response
    else:
        api.call.return_value = response
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))

    assert client._remote_status(session_record(), client.SessionStore(tmp_path / "cloudex")) == expected


def _inspect(tmp_path, monkeypatch, session, *, running=True, report=None, remote="connected_direct"):
    store = client.SessionStore(tmp_path / "cloudex")
    if report is not None:
        report_path = store.runtime_paths(session["session_id"])[2]
        report_path.parent.mkdir(parents=True)
        report_path.write_text(json.dumps(report))
    monkeypatch.setattr(client, "_forwarder_running", lambda _pid: running)
    monkeypatch.setattr(client, "_remote_session", lambda _session, _store: (remote, None))
    return client.inspect_session(session, store)


def test_inspect_session_gives_no_reason_for_a_connected_session(tmp_path, monkeypatch):
    status = _inspect(tmp_path, monkeypatch, session_record(), report={"status": "connected", "path": "direct"})

    assert status["connected"] is True
    assert status["reason"] is None


def test_inspect_session_reports_an_expired_lease_before_other_failures(tmp_path, monkeypatch):
    session = dict(session_record(), expires_at=1)

    status = _inspect(tmp_path, monkeypatch, session, running=False, report={"status": "failed"}, remote="not found")

    assert (status["status"], status["reason"]) == ("disconnected", client.LEASE_EXPIRED)


def test_inspect_session_flags_an_expired_lease_whose_tunnel_still_works(tmp_path, monkeypatch):
    # A local clock running ahead of the service, or a teardown that hasn't happened yet.
    session = dict(session_record(), expires_at=1)

    status = _inspect(tmp_path, monkeypatch, session, report={"status": "connected", "path": "direct"})

    assert (status["connected"], status["status"], status["reason"]) == (True, "connected", client.LEASE_EXPIRED)


def test_inspect_session_marks_an_unverified_tunnel_without_claiming_disconnection(tmp_path, monkeypatch):
    status = _inspect(tmp_path, monkeypatch, session_record(), report={"status": "connected"}, remote="unavailable")

    assert status["connected"] is False
    assert (status["status"], status["reason"]) == ("link unverified", "CloudEx status unavailable")


def test_inspect_session_explains_a_cleanup_pending_record(tmp_path, monkeypatch):
    session = dict(session_record(), status="cleanup-pending")

    status = _inspect(tmp_path, monkeypatch, session, running=False, remote="closed")

    assert (status["status"], status["reason"]) == ("cleanup pending", "tunnel stopped")


def test_rejected_create_does_not_disconnect_existing_owner(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    api = Mock(
        url=allocation_profile()["api_url"],
        requester=allocation_profile()["requester"],
        secret=allocation_profile()["allocation_secret"],
        allocation_id=allocation_profile()["allocation_id"],
    )
    api.call.side_effect = client.APIError(
        409, '{"error":"an ICE session is already active for this allocation"}'
    )
    monkeypatch.setattr(installer, "ensure_forwarder", Mock(return_value=tmp_path / "forwarder"))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))
    cleanup = Mock()
    monkeypatch.setattr(client, "disconnect_session", cleanup)

    with pytest.raises(client.APIError):
        client.connect(allocation_profile(), store, Mock(), attempts=1, transport="p2p")

    cleanup.assert_not_called()
    assert store.list() == []


def test_disconnect_stale_id_closes_allocation_active_session(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    store.write(session)
    active_id = "c" * 32
    api = Mock()
    api.call.side_effect = [
        client.APIError(404, "not found"),
        {"session_id": active_id, "status": "connected_direct"},
        {"status": "closing"},
        {"status": "closed", "cleanup_confirmed": True},
    ]
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client, "_stop_forwarder", Mock())

    client.disconnect_session(session, store, Mock())

    assert [call.args[:2] for call in api.call.call_args_list] == [
        ("DELETE", "/v1/p2p/ice-sessions/" + session["session_id"]),
        ("GET", "/v1/p2p/ice-sessions"),
        ("DELETE", "/v1/p2p/ice-sessions/" + active_id),
        ("GET", "/v1/p2p/ice-sessions/" + active_id),
    ]
    assert store.list() == []


def test_disconnect_expired_record_deletes_locally_without_api_request(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    session["expires_at"] = 1
    store.write(session)
    api = Mock()
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))
    authorize = Mock()
    monkeypatch.setattr(client, "authorize_admin", authorize)
    monkeypatch.setattr(client, "_forwarder_running", Mock(return_value=False))
    monkeypatch.setattr(client, "_stop_forwarder", Mock())

    result = client.disconnect_session(session, store, Mock())

    assert result == "expired"
    api.call.assert_not_called()
    authorize.assert_not_called()
    assert store.list() == []


def test_disconnect_unexpired_record_without_forwarder_skips_admin_authorization(
    tmp_path, monkeypatch
):
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    store.write(session)
    api = Mock()
    api.call.side_effect = [
        {"status": "closing"},
        {"status": "closed", "cleanup_confirmed": True},
    ]
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))
    authorize = Mock()
    monkeypatch.setattr(client, "authorize_admin", authorize)
    monkeypatch.setattr(client, "_forwarder_running", Mock(return_value=False))
    monkeypatch.setattr(client, "_stop_forwarder", Mock())

    assert client.disconnect_session(session, store, Mock()) == "disconnected"

    authorize.assert_not_called()
    assert store.list() == []


def test_disconnect_unexpired_record_with_forwarder_authorizes_before_stop(
    tmp_path, monkeypatch
):
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    store.write(session)
    api = Mock()
    api.call.side_effect = [
        {"status": "closing"},
        {"status": "closed", "cleanup_confirmed": True},
    ]
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))
    events = []
    monkeypatch.setattr(client, "_forwarder_running", Mock(return_value=True))
    monkeypatch.setattr(client, "authorize_admin", lambda: events.append("authorize"))
    monkeypatch.setattr(client, "_stop_forwarder", lambda _session: events.append("stop"))

    assert client.disconnect_session(session, store, Mock()) == "disconnected"

    assert events == ["authorize", "stop"]
    assert store.list() == []


def test_disconnect_recognizes_legacy_numeric_string_expiration(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    session["expires_at"] = "1"
    store.write(session)
    api = Mock()
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))
    monkeypatch.setattr(client, "_forwarder_running", Mock(return_value=False))

    assert client.disconnect_session(session, store, Mock()) == "expired"

    api.call.assert_not_called()
    assert store.list() == []


def test_disconnect_closed_session_waits_for_allocation_cleanup(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    store.write(session)
    api = Mock()
    api.call.side_effect = [
        client.APIError(409, '{"error":"session closed or expired"}'),
        client.APIError(409, '{"error":"session closed or expired"}'),
        client.APIError(404, "not found"),
    ]
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client, "_stop_forwarder", Mock())
    monkeypatch.setattr(client.time, "sleep", Mock())

    client.disconnect_session(session, store, Mock())

    assert [call.args[:2] for call in api.call.call_args_list] == [
        ("DELETE", "/v1/p2p/ice-sessions/" + session["session_id"]),
        ("GET", "/v1/p2p/ice-sessions"),
        ("GET", "/v1/p2p/ice-sessions"),
    ]
    assert store.list() == []


def test_disconnect_stale_record_preserves_newer_recorded_session(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    stale = session_record("b" * 32)
    current = session_record("c" * 32)
    store.write(stale)
    store.write(current)
    api = Mock()
    api.call.side_effect = [
        client.APIError(404, "not found"),
        {"session_id": current["session_id"], "status": "connected_direct"},
    ]
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client, "_stop_forwarder", Mock())

    result = client.disconnect_session(stale, store, Mock())

    assert result == "stale"
    assert [item["session_id"] for item in store.list()] == [current["session_id"]]
    assert [call.args[:2] for call in api.call.call_args_list] == [
        ("DELETE", "/v1/p2p/ice-sessions/" + stale["session_id"]),
        ("GET", "/v1/p2p/ice-sessions"),
    ]


def test_disconnect_failure_preserves_retry_state(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    store.write(session)
    api = Mock()
    api.call.side_effect = client.CloudExError("offline")
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client, "_stop_forwarder", Mock())

    with pytest.raises(client.CloudExError, match="offline"):
        client.disconnect_session(session, store, Mock())

    assert store.list()[0]["session_id"] == session["session_id"]


def test_stop_does_not_signal_reused_non_forwarder_pid(monkeypatch):
    monkeypatch.setattr(client, "_process_running", Mock(return_value=True))
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout="/usr/bin/python service.py\n"))
    monkeypatch.setattr(client.subprocess, "run", run)

    client._stop_forwarder({"forwarder_pid": 123})

    assert run.call_count == 1
    assert run.call_args.args[0][0] == "ps"


def test_forwarder_running_sees_name_past_bsd_ps_truncation(monkeypatch):
    """The macOS sudo launcher's command line is longer than BSD ps prints by default."""
    command = " ".join(
        ["sudo", "-n", "--", "/usr/bin/env", "PATH=" + client.MACOS_TUNNEL_PATH,
         "/Users/dev/.sima-cli/cloudex/forwarder/1.2.3/" + client.FORWARDER_NAME,
         "session", "--role", "user", "--config", "/tmp/c.json", "--report", "/tmp/r.json"]
    )
    assert command.find(client.FORWARDER_NAME) > 79

    def bsd_ps(args, **_kwargs):
        # BSD ps cuts the line at the window width (79 columns without a
        # terminal) unless -ww asks for unlimited width.
        shown = command if "-ww" in args else command[:79]
        return SimpleNamespace(returncode=0, stdout=shown + "\n")

    monkeypatch.setattr(client, "_process_running", Mock(return_value=True))
    monkeypatch.setattr(client.subprocess, "run", bsd_ps)

    assert client._forwarder_running(86573) is True


def test_benchmark_requires_bidirectional_metrics(monkeypatch):
    report = {
        "parallel_streams": 8,
        "latency_ms": 8.5,
        "host_to_device_throughput_mbps": 51.2,
        "host_to_device_transferred_bytes": 6400000,
        "device_to_host_throughput_mbps": 47.3,
        "device_to_host_transferred_bytes": 5900000,
    }
    monkeypatch.setattr(
        client.subprocess,
        "run",
        Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(report))),
    )

    assert client.run_benchmark("forwarder", "10.252.1.2", 10) == report

    del report["device_to_host_throughput_mbps"]
    client.subprocess.run.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(report))
    with pytest.raises(client.CloudExError, match="bidirectional"):
        client.run_benchmark("forwarder", "10.252.1.2", 10)


@pytest.mark.parametrize("brew_bin", ["/opt/homebrew/bin", "/usr/local/bin"])
def test_macos_forwarder_finds_homebrew_with_restricted_path(monkeypatch, brew_bin):
    client.sys.platform = "darwin"
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    which = Mock(side_effect=lambda name, path: brew_bin + "/" + name
                 if brew_bin in path.split(":") else None)
    monkeypatch.setattr(client.shutil, "which", which)

    assert client._forwarder_sudo_prefix() == [
        "sudo", "-n", "--", "/usr/bin/env", "PATH=" + client.MACOS_TUNNEL_PATH,
    ]
    assert [call.args[0] for call in which.call_args_list] == ["wg", "wireguard-go"]
    assert all(call.kwargs["path"] == client.MACOS_TUNNEL_PATH for call in which.call_args_list)


@pytest.mark.parametrize("brew_bin", ["/opt/homebrew/bin", "/usr/local/bin"])
@pytest.mark.parametrize("missing", [("wg",), ("wireguard-go",), ("wg", "wireguard-go")])
def test_macos_installs_missing_dependencies_as_user(monkeypatch, brew_bin, missing):
    client.sys.platform = "darwin"
    installed = set()

    def which(name, path):
        assert path == client.MACOS_TUNNEL_PATH
        return None if name in missing and name not in installed else brew_bin + "/" + name

    def install(command, **kwargs):
        installed.update(missing)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(client.shutil, "which", which)
    run = Mock(side_effect=install)
    monkeypatch.setattr(client.subprocess, "run", run)
    prefix = client._forwarder_sudo_prefix(progress=Mock())
    assert prefix == ["sudo", "-n", "--", "/usr/bin/env", "PATH=" + client.MACOS_TUNNEL_PATH]
    run.assert_called_once()
    assert run.call_args.args[0] == [brew_bin + "/brew", "install", *[
        "wireguard-tools" if name == "wg" else name for name in missing]]
    assert run.call_args.kwargs["env"]["PATH"] == client.MACOS_TUNNEL_PATH
    assert run.call_args.kwargs["stdin"] is client.subprocess.DEVNULL
    assert run.call_args.kwargs["timeout"] == 600


@pytest.mark.parametrize("failure", ["no-brew", "exit", "timeout", "oserror", "still-missing"])
def test_macos_dependency_failure_stops_before_session_request(monkeypatch, tmp_path, failure):
    client.sys.platform = "darwin"
    monkeypatch.setattr(client.shutil, "which", lambda name, path:
                        "/opt/homebrew/bin/brew" if name == "brew" and failure != "no-brew" else None)
    run = Mock(return_value=SimpleNamespace(returncode=0, stderr="", stdout=""))
    if failure == "exit":
        run.return_value = SimpleNamespace(returncode=1, stderr="brew install failed", stdout="")
    elif failure == "timeout":
        run.side_effect = client.subprocess.TimeoutExpired("brew", 600)
    elif failure == "oserror":
        run.side_effect = OSError("brew unavailable")
    monkeypatch.setattr(client.subprocess, "run", run)
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client, "_reconcile_existing_connection", Mock(return_value=None))
    api = Mock()
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))
    install = Mock()
    monkeypatch.setattr(installer, "ensure_forwarder", install)

    with pytest.raises(client.CloudExError) as error:
        client.connect(allocation_profile(), client.SessionStore(tmp_path), Mock())

    expected = {"no-brew": "Install Homebrew", "exit": "brew install failed",
                "timeout": "Could not install", "oserror": "Could not install",
                "still-missing": "still cannot find"}
    assert expected[failure] in str(error.value)
    api.call.assert_not_called()
    install.assert_not_called()
    if failure == "no-brew":
        run.assert_not_called()


@pytest.mark.parametrize("detail", ["WireGuard is unavailable", "start wireguard-go"])
def test_macos_forwarder_failure_includes_install_instruction(tmp_path, detail):
    client.sys.platform = "darwin"
    log = tmp_path / "forwarder.log"
    log.write_text("kerrigan-p2p-forwarder: starting WireGuard tunnel\n" + detail)

    message = client._forwarder_failure(log)

    assert "brew install wireguard-tools" in message
    assert message.endswith("; last stage: starting WireGuard tunnel")


def test_cloudex_diagnostics_posts_only_safe_stages_for_the_remote_session(tmp_path):
    store = client.SessionStore(tmp_path)
    local_id, sid = "a" * 32, "b" * 32
    _, _, _, log = store.runtime_paths(local_id)
    log.parent.mkdir(parents=True)
    log.write_text("kerrigan-p2p-forwarder: ICE connection state Failed\n"
                   "kerrigan-p2p-forwarder: ICE diagnostics phase=selected elapsed_ms=1148 pairs=6\n"
                   "kerrigan-p2p-forwarder: signaling token=fixture-secret\n")
    calls = []

    class API:
        def call(self, method, route, data, **kwargs):
            calls.append((method, route, data))
            raise client.CloudExError("diagnostics temporarily unavailable")

    session = {"session_id": local_id, "remote_session_id": sid}
    client._submit_diagnostics(API(), session, store, "failed")
    assert calls == []
    session["diagnostics"] = True
    client._submit_diagnostics(API(), session, store, "failed")
    assert calls == [("PUT", f"/v1/p2p/ice-sessions/{sid}/diagnostics",
                      {"reason": "failed", "stages": ["ICE connection state Failed"]})]
    client._submit_diagnostics(API(), session, store, "direct", setup_ms=1520)
    assert len(calls) == 1
    session["diagnostics_version"] = 2
    client._submit_diagnostics(API(), session, store, "direct", setup_ms=1520)
    assert calls[-1] == ("PUT", f"/v1/p2p/ice-sessions/{sid}/diagnostics", {
        "reason": "direct", "stages": ["ICE connection state Failed"],
        "timing": {"setup_ms": 1520, "ice_selection_ms": 1148},
    })


def test_failed_connection_reports_after_attempting_cleanup(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path)
    profile = allocation_profile()
    sid = "d" * 32
    api = Mock(url=profile["api_url"], requester=profile["requester"],
               secret=profile["allocation_secret"], allocation_id=profile["allocation_id"])
    api.call.return_value = {"session_id": sid, "diagnostics": True, "expires_at": 9999999999}
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client, "_forwarder_sudo_prefix", Mock(return_value=[]))
    monkeypatch.setattr(installer, "ensure_forwarder", Mock(return_value=tmp_path / "forwarder"))
    monkeypatch.setattr(client.subprocess, "Popen", Mock(return_value=Mock(pid=123)))
    operations = []

    def fail(_sid, _process, _report_path, log_path, *_args, **_kwargs):
        log_path.write_text("kerrigan-p2p-forwarder: ICE connection state Failed\n")
        raise client.CloudExError("Original tunnel failure")

    def cleanup(*_args, **_kwargs):
        operations.append("cleanup")

    def report(allocation_id, session_id, reason, stages):
        operations.append((allocation_id, session_id, reason, stages))
        raise client.CloudExError("Diagnostics unavailable")

    monkeypatch.setattr(client, "_wait_forwarder", fail)
    monkeypatch.setattr(client, "disconnect_session", cleanup)
    with pytest.raises(client.CloudExError, match="Original tunnel failure"):
        client.connect(profile, store, Mock(), attempts=1, transport="p2p", report_diagnostics=report)
    assert operations == ["cleanup", (profile["allocation_id"], sid, "failed", ["ICE connection state Failed"])]


def test_auto_connect_moves_to_relay_after_one_direct_preferred_attempt(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path)
    profile = allocation_profile()
    api = Mock(url=profile["api_url"], requester=profile["requester"],
               secret=profile["allocation_secret"], allocation_id=profile["allocation_id"])
    api.call.return_value = {"session_id": "d" * 32, "expires_at": 9999999999,
                             "wireguard": {"remote_address": "10.252.1.2/32"}}
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client, "_forwarder_sudo_prefix", Mock(return_value=[]))
    monkeypatch.setattr(installer, "ensure_forwarder", Mock(return_value=tmp_path / "forwarder"))
    monkeypatch.setattr(client, "disconnect_session", Mock())
    transports = []

    def start(command, **_kwargs):
        with open(command[command.index("--config") + 1], encoding="utf-8") as stream:
            configuration = json.load(stream)
        transports.append(configuration["transport"])
        return Mock(pid=123)

    monkeypatch.setattr(client.subprocess, "Popen", start)
    clock = Mock(return_value=1000)
    monkeypatch.setattr(client.time, "time", clock)

    def wait_for_attempt(_sid, _process, _report, _log, deadline, _progress, **_kwargs):
        if len(transports) == 1:
            # The direct path is tried first, but only with what can be spared.
            assert deadline == 1000 + client.DIRECT_SETUP_WINDOW_SECONDS
            clock.return_value = deadline
            raise client.DirectHandshakeError("No usable path")
        # The relay keeps a window that can finish a handshake, not the remainder.
        assert deadline == 1060
        assert deadline - clock.return_value >= client.RELAY_SETUP_WINDOW_SECONDS
        return {"status": "connected", "path": "relay"}

    wait = Mock(side_effect=wait_for_attempt)
    monkeypatch.setattr(client, "_wait_forwarder", wait)

    result = client.connect(profile, store, Mock())

    assert transports == ["p2p", "routed"]
    assert result["ice_path"] == "relay"
    assert client.disconnect_session.call_count == 1


def test_auto_plan_reserves_the_relay_window_before_spending_on_direct():
    plan = client._attempt_plan("auto", None)

    assert [transport for transport, _budget in plan] == ["p2p", "routed"]
    assert plan[0][1] == client.DIRECT_SETUP_WINDOW_SECONDS
    assert plan[1][1] >= client.RELAY_SETUP_WINDOW_SECONDS
    assert sum(budget for _transport, budget in plan) == client.CONNECTION_SETUP_TIMEOUT_SECONDS


def test_auto_plan_drops_direct_attempts_that_cannot_hold_a_handshake():
    plan = client._attempt_plan("auto", 5)

    direct = [budget for transport, budget in plan if transport == "p2p"]
    relay = [budget for transport, budget in plan if transport == "routed"]
    # Five direct attempts do not fit beside the reserved relay window, so the
    # plan makes fewer of them rather than starving the relay.
    assert len(direct) < 5
    assert min(direct) >= client.MIN_DIRECT_SETUP_WINDOW_SECONDS
    assert relay == [client.RELAY_SETUP_WINDOW_SECONDS]


@pytest.mark.parametrize("transport,attempts,expected", [
    ("turn", None, [("routed", 60)]),
    ("p2p", None, [("p2p", 20)] * 3),
    ("p2p", 2, [("p2p", 30)] * 2),
])
def test_explicit_transport_plans_keep_their_whole_budget(transport, attempts, expected):
    assert client._attempt_plan(transport, attempts) == expected


def test_all_paths_failed_names_each_path_and_its_budget(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path)
    profile = allocation_profile()
    api = Mock(url=profile["api_url"], requester=profile["requester"],
               secret=profile["allocation_secret"], allocation_id=profile["allocation_id"])
    api.call.return_value = {"session_id": "d" * 32, "expires_at": 9999999999,
                             "wireguard": {"remote_address": "10.252.1.2/32"}}
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client, "_forwarder_sudo_prefix", Mock(return_value=[]))
    monkeypatch.setattr(installer, "ensure_forwarder", Mock(return_value=tmp_path / "forwarder"))
    monkeypatch.setattr(client, "disconnect_session", Mock())
    monkeypatch.setattr(client.subprocess, "Popen", Mock(return_value=Mock(pid=123)))
    clock = Mock(return_value=1000)
    monkeypatch.setattr(client.time, "time", clock)

    def expire(_sid, _process, _report, _log, deadline, _progress, **_kwargs):
        clock.return_value = deadline
        raise client.DirectHandshakeError("ICE stayed in Checking")

    monkeypatch.setattr(client, "_wait_forwarder", expire)

    with pytest.raises(client.CloudExError) as failure:
        client.connect(profile, store, Mock())

    message = str(failure.value)
    assert "direct (20s budget)" in message
    assert "relay (40s budget)" in message
    assert "ICE stayed in Checking" in message


def test_untried_paths_are_reported_as_untried():
    plan = [("p2p", 20.0), ("routed", 40.0)]

    assert client._paths_attempted(plan, [20.0]) == (
        "direct (20s budget), relay (not tried; the connection deadline expired)"
    )


def test_direct_attempt_cannot_spend_the_window_reserved_for_the_relay(tmp_path, monkeypatch):
    """A p2p attempt whose ICE selects the relay must not starve the relay attempt."""
    store = client.SessionStore(tmp_path)
    profile = allocation_profile()
    api = Mock(url=profile["api_url"], requester=profile["requester"],
               secret=profile["allocation_secret"], allocation_id=profile["allocation_id"])
    api.call.return_value = {"session_id": "d" * 32, "expires_at": 9999999999,
                             "wireguard": {"remote_address": "10.252.1.2/32"}}
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client, "_forwarder_sudo_prefix", Mock(return_value=[]))
    monkeypatch.setattr(installer, "ensure_forwarder", Mock(return_value=tmp_path / "forwarder"))
    monkeypatch.setattr(client, "disconnect_session", Mock())
    monkeypatch.setattr(client.subprocess, "Popen", Mock(return_value=Mock(pid=123)))
    clock = Mock(return_value=1000)
    monkeypatch.setattr(client.time, "time", clock)
    windows = []

    def wait_for_attempt(_sid, _process, _report, _log, deadline, _progress, **kwargs):
        windows.append((deadline, kwargs["relay_deadline"]))
        # The forwarder would run until the later of the two deadlines.
        clock.return_value = max(deadline, kwargs["relay_deadline"])
        if len(windows) == 1:
            raise client.DirectHandshakeError("ICE selected the relay but stalled")
        return {"status": "connected", "path": "relay"}

    monkeypatch.setattr(client, "_wait_forwarder", wait_for_attempt)

    result = client.connect(profile, store, Mock())

    direct_deadline, direct_relay_deadline = windows[0]
    relay_deadline = windows[1][0]
    assert direct_relay_deadline == direct_deadline
    assert relay_deadline - direct_deadline >= client.RELAY_SETUP_WINDOW_SECONDS
    assert result["ice_path"] == "relay"


def _relay_extension_windows(tmp_path, monkeypatch, *, setup_window=None,
                             expires_at=9999999999, attempts=None, teardown=0,
                             connect_on=2, overrun=0.0):
    """Record the (deadline, relay_deadline) each attempt receives.

    Each attempt creates its own ICE session, and the service stamps that
    session with setup_expires_at = min(allocation term, now + setup window),
    so a later attempt gets a fresh window. The fake API does the same.
    """
    store = client.SessionStore(tmp_path)
    profile = allocation_profile()
    api = Mock(url=profile["api_url"], requester=profile["requester"],
               secret=profile["allocation_secret"], allocation_id=profile["allocation_id"])

    def allocate(method, _path, *_args, **_kwargs):
        allocated = {"session_id": "d" * 32, "expires_at": expires_at,
                     "wireguard": {"remote_address": "10.252.1.2/32"}}
        if setup_window is not None and method == "POST":
            allocated["setup_expires_at"] = min(expires_at, client.time.time() + setup_window)
        return allocated

    api.call.side_effect = allocate
    monkeypatch.setattr(client.CloudExAPI, "from_profile", Mock(return_value=api))
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client, "_forwarder_sudo_prefix", Mock(return_value=[]))
    monkeypatch.setattr(installer, "ensure_forwarder", Mock(return_value=tmp_path / "forwarder"))
    monkeypatch.setattr(client.subprocess, "Popen", Mock(return_value=Mock(pid=123)))
    clock = Mock(return_value=1000)
    monkeypatch.setattr(client.time, "time", clock)
    windows = []

    def tear_down(*_args, **_kwargs):
        # Teardown takes wall-clock time of its own, as it does on a real DevKit.
        clock.return_value += teardown

    monkeypatch.setattr(client, "disconnect_session", Mock(side_effect=tear_down))

    def wait_for_attempt(_sid, _process, _report, _log, deadline, _progress, **kwargs):
        windows.append((deadline, kwargs["relay_deadline"]))
        # The ICE path lands on the relay, so the extension decides the window.
        # An attempt returns a moment after its deadline, as polling does.
        clock.return_value = max(deadline, kwargs["relay_deadline"]) + overrun
        if len(windows) < connect_on:
            raise client.DirectHandshakeError("ICE selected the relay but stalled")
        return {"status": "connected", "path": "relay"}

    monkeypatch.setattr(client, "_wait_forwarder", wait_for_attempt)
    client.connect(profile, store, Mock(), attempts=attempts)
    return windows


def test_a_short_session_setup_window_does_not_release_the_relay_reservation(
    tmp_path, monkeypatch
):
    """setup_expires_at is per session, so the next attempt gets a fresh window."""
    windows = _relay_extension_windows(tmp_path, monkeypatch, setup_window=40)

    direct_deadline, direct_relay_deadline = windows[0]
    assert direct_relay_deadline == direct_deadline == 1020
    assert windows[1][0] - direct_deadline >= client.RELAY_SETUP_WINDOW_SECONDS


def test_direct_attempt_keeps_the_relay_extension_when_the_lease_is_too_short(
    tmp_path, monkeypatch
):
    """With no room left in the term, finishing the handshake in hand wins."""
    windows = _relay_extension_windows(tmp_path, monkeypatch, expires_at=1030)

    # The lease ends at 1030, so no routed attempt can be given its 35s window.
    assert windows[0] == (1020, 1030)


def test_several_direct_attempts_still_leave_the_relay_its_window(tmp_path, monkeypatch):
    """--attempts must not buy direct time out of the relay's reservation.

    The plan leaves the relay exactly its window, so a direct attempt that
    returns a moment late used to release the extension and let the next direct
    attempt take the relay's share.
    """
    windows = _relay_extension_windows(tmp_path, monkeypatch, attempts=2, connect_on=3,
                                       overrun=0.5)

    assert len(windows) == 3
    for deadline, relay_deadline in windows[:2]:
        assert relay_deadline == deadline
    # The routed attempt starts where the last direct attempt stopped.
    assert windows[2][0] - windows[1][0] >= client.RELAY_SETUP_WINDOW_SECONDS


@pytest.mark.parametrize("attempts,teardown,relay_attempt", [
    (None, 25, 1),
    (None, 45, 1),
    # Two direct attempts leave the relay exactly its window, so two slow
    # teardowns used to eat it, and a slower pair skipped the relay outright.
    (2, 25, 2),
    (2, 40, 2),
])
def test_teardown_between_attempts_does_not_spend_the_relay_window(
    tmp_path, monkeypatch, attempts, teardown, relay_attempt
):
    """Cleanup can hold for tens of seconds; the untried path keeps its window."""
    windows = _relay_extension_windows(tmp_path, monkeypatch, attempts=attempts,
                                       teardown=teardown, connect_on=relay_attempt + 1)

    assert len(windows) == relay_attempt + 1
    relay_started = windows[relay_attempt - 1][0] + teardown
    assert windows[relay_attempt][0] - relay_started >= client.RELAY_SETUP_WINDOW_SECONDS


def test_an_extended_direct_attempt_reports_the_window_it_may_use(tmp_path, monkeypatch):
    """With no relay attempt to protect, the extension is part of the budget."""
    plan = client._attempt_plan("p2p", 2)
    assert [transport for transport, _budget in plan] == ["p2p", "p2p"]
    assert client._paths_attempted(plan, [client.RELAY_SETUP_WINDOW_SECONDS, 25.0]) == (
        "direct (35s budget), direct (25s budget)"
    )


@pytest.mark.parametrize("failure,unverified", [
    (client.requests.Timeout("timeout"), True),
    (client.requests.ConnectionError("offline"), True),
    (client.requests.exceptions.ChunkedEncodingError("response dropped"), True),
    (client.requests.exceptions.SSLError("certificate rejected"), False),
    (client.requests.RequestException("invalid request"), False),
    (client.APIError(401, "unauthorized"), False),
    (client.APIError(403, "forbidden"), False),
    (client.APIError(503, "unavailable"), True),
    (client.CloudExError("invalid origin"), False),
])
def test_transient_failures_preserve_an_unverified_link(tmp_path, monkeypatch, failure, unverified):
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    store.write(session)
    report = store.runtime_paths(session["session_id"])[2]
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps({"status": "connected"}))
    monkeypatch.setattr(client, "_forwarder_running", lambda _: True)
    monkeypatch.setattr(client.time, "sleep", lambda _: None)
    if isinstance(failure, client.requests.RequestException):
        monkeypatch.setattr(client.tls, "request", Mock(side_effect=failure))
    else:
        monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(side_effect=failure))
    disconnect = Mock()
    monkeypatch.setattr(client, "disconnect_session", disconnect)

    assert client.inspect_session(session, store)["status"] == ("link unverified" if unverified else "disconnected")
    if unverified:
        before = store.path(session["session_id"]).read_bytes()
        with pytest.raises(client.CloudExError, match="left untouched.*Try again in a minute.*sima-cli cloudex disconnect"):
            client._reconcile_existing_connection(allocation_profile(), store, Mock())
        disconnect.assert_not_called()
        assert store.path(session["session_id"]).read_bytes() == before
    else:
        assert client._reconcile_existing_connection(allocation_profile(), store, Mock()) is None
        disconnect.assert_called_once()


def test_unverified_sibling_does_not_block_a_connected_tunnel(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    stale, live = session_record("b" * 32), session_record("c" * 32)
    store.write(stale)
    store.write(live)
    monkeypatch.setattr(client, "inspect_session", lambda record, _: {
        "connected": record["session_id"] == live["session_id"],
        "status": "connected" if record["session_id"] == live["session_id"] else "link unverified",
        "path": "direct",
    })
    disconnect = Mock()
    monkeypatch.setattr(client, "disconnect_session", disconnect)

    assert client._reconcile_existing_connection(allocation_profile(), store, Mock())["session_id"] == live["session_id"]
    disconnect.assert_not_called()


@pytest.mark.parametrize("local_status", ["failed", "recovery-failed", "reconnecting", "cleanup-pending"])
def test_connect_still_retries_cleanup_for_non_connected_records(tmp_path, monkeypatch, local_status):
    store = client.SessionStore(tmp_path / "cloudex")
    session = dict(session_record(), status=local_status)
    store.write(session)
    monkeypatch.setattr(client, "_forwarder_running", lambda _: False)
    monkeypatch.setattr(client, "_remote_session", lambda *_: ("closed", None))
    disconnect = Mock()
    monkeypatch.setattr(client, "disconnect_session", disconnect)

    assert client._reconcile_existing_connection(allocation_profile(), store, Mock()) is None
    disconnect.assert_called_once()
    assert disconnect.call_args.args[:2] == (session, store)
    assert disconnect.call_args.kwargs == {"authorize": False}


@pytest.mark.parametrize("running,expired", [(False, False), (True, True)])
def test_unverified_link_requires_a_running_unexpired_forwarder(tmp_path, monkeypatch, running, expired):
    session = dict(session_record(), expires_at=1) if expired else session_record()
    status = _inspect(tmp_path, monkeypatch, session, running=running, report={"status": "connected"}, remote="unavailable")
    assert status["status"] == "disconnected"


@pytest.mark.parametrize("remote", ["not found", "closed", "expired"])
@pytest.mark.parametrize("running", [False, True])
def test_terminal_server_session_overrides_a_running_failed_forwarder(tmp_path, monkeypatch, remote, running):
    session = session_record()
    status = _inspect(tmp_path, monkeypatch, session, running=running,
                      report={"status": "recovery-failed"}, remote=remote)
    assert status["status"] == "disconnected"
    store = client.SessionStore(tmp_path / "cloudex")
    store.write(session)
    disconnect = Mock()
    monkeypatch.setattr(client, "disconnect_session", disconnect)
    assert client._reconcile_existing_connection(allocation_profile(), store, Mock()) is None
    disconnect.assert_called_once()


@pytest.mark.parametrize("local_status", ["failed", "recovery-failed"])
@pytest.mark.parametrize("running", [False, True])
def test_only_live_explicit_recovery_failure_blocks_replacing_a_remote_session(tmp_path, monkeypatch, local_status, running):
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    store.write(session)
    monkeypatch.setattr(client, "_read_report", lambda _: {"status": local_status})
    monkeypatch.setattr(client, "_forwarder_running", lambda _: running)
    monkeypatch.setattr(client, "_remote_session", lambda *_: ("failed", None))
    disconnect = Mock()
    monkeypatch.setattr(client, "disconnect_session", disconnect)
    if local_status == "recovery-failed" and running:
        before = store.path(session["session_id"]).read_bytes()
        with pytest.raises(client.CloudExError, match="Use sima-cli cloudex disconnect") as exc:
            client._reconcile_existing_connection(allocation_profile(), store, Mock())
        assert "Automatic recovery has failed" in str(exc.value)
        assert "wait" not in str(exc.value).lower()
        assert "cloudex release" not in str(exc.value)
        assert store.path(session["session_id"]).read_bytes() == before
        disconnect.assert_not_called()
    else:
        assert client._reconcile_existing_connection(allocation_profile(), store, Mock()) is None
        disconnect.assert_called_once()


@pytest.mark.parametrize("stale_status", ["reconnecting", "recovery failed", "cleanup pending"])
def test_connected_sibling_precedes_recovery_guards(tmp_path, monkeypatch, stale_status):
    store = client.SessionStore(tmp_path / "cloudex")
    stale, live = session_record("b" * 32), session_record("c" * 32)
    store.write(stale)
    store.write(live)
    monkeypatch.setattr(client, "inspect_session", lambda record, _: {
        "connected": record["session_id"] == live["session_id"],
        "status": "connected" if record["session_id"] == live["session_id"] else stale_status,
        "path": "direct",
    })
    disconnect = Mock()
    monkeypatch.setattr(client, "disconnect_session", disconnect)
    assert client._reconcile_existing_connection(allocation_profile(), store, Mock())["session_id"] == live["session_id"]
    disconnect.assert_not_called()


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_cleanup_pending_is_retried_and_only_a_failed_retry_blocks_connect(tmp_path, monkeypatch, cleanup_fails):
    store = client.SessionStore(tmp_path / "cloudex")
    session = dict(session_record(), status="cleanup-pending")
    store.write(session)
    monkeypatch.setattr(client, "_forwarder_running", lambda _: False)
    monkeypatch.setattr(client, "_remote_session", lambda *_: ("closed", None))
    disconnect = Mock(side_effect=client.CleanupPendingError("still pending") if cleanup_fails else None)
    monkeypatch.setattr(client, "disconnect_session", disconnect)
    if cleanup_fails:
        with pytest.raises(client.CleanupPendingError):
            client._reconcile_existing_connection(allocation_profile(), store, Mock())
        assert store.list() == [session]
    else:
        assert client._reconcile_existing_connection(allocation_profile(), store, Mock()) is None
    disconnect.assert_called_once()


def test_expired_cleanup_pending_is_disconnected_and_removed_locally(tmp_path, monkeypatch):
    store = client.SessionStore(tmp_path / "cloudex")
    session = dict(session_record(), status="cleanup-pending", expires_at=1)
    store.write(session)
    monkeypatch.setattr(client, "_forwarder_running", lambda _: False)
    monkeypatch.setattr(client, "_remote_session", lambda *_: ("not found", None))
    api = Mock()
    monkeypatch.setattr(client.CloudExAPI, "from_session", api)
    assert client.inspect_session(session, store)["status"] == "disconnected"
    assert client._reconcile_existing_connection(allocation_profile(), store, Mock()) is None
    assert store.list() == []
    api.assert_not_called()


@pytest.mark.parametrize("age,remote,expected", [
    (0, "connected_direct", "reconnecting"),
    (119, "unavailable", "reconnecting"),
    (125, "unavailable", "reconnecting"),
    (150, "unavailable", "reconnecting"),
    (0, "unavailable", "reconnecting"),
    (0, "not found", "disconnected"),
    (0, "closed", "disconnected"),
    (0, "API error (HTTP 403)", "reconnecting"),
    (151, "API error (HTTP 403)", "disconnected"),
    (0, "expired", "disconnected"),
    (151, "connected_direct", "disconnected"),
    (151, "unavailable", "disconnected"),
    (-10, "connected_direct", "disconnected"),
])
def test_reconnecting_requires_fresh_evidence_and_a_nonterminal_server(tmp_path, monkeypatch, age, remote, expected):
    from datetime import datetime, timezone
    now = 1_900_000_000
    monkeypatch.setattr(client.time, "time", lambda: now)
    monkeypatch.setattr(client, "_read_report", lambda _: {
        "status": "reconnecting", "updated_at": datetime.fromtimestamp(now - age, timezone.utc).isoformat(),
    })
    monkeypatch.setattr(client, "_forwarder_running", lambda _: True)
    probe = Mock(return_value=(remote, None))
    monkeypatch.setattr(client, "_remote_session", probe)
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    store.write(session)
    assert client.inspect_session(session, store)["status"] == expected
    probe.assert_called_once_with(session, store, deadline=now + client.RECOVERY_STATUS_TIMEOUT_SECONDS)
    if expected == "reconnecting":
        disconnect = Mock()
        monkeypatch.setattr(client, "disconnect_session", disconnect)
        with pytest.raises(client.CloudExError, match="Use sima-cli cloudex disconnect"):
            client._reconcile_existing_connection(allocation_profile(), store, Mock())
        disconnect.assert_not_called()


@pytest.mark.parametrize("updated_at", [
    None, "invalid", "2030-01-01T00:00:00", 123,
    "2026-12-03T12:34:56.1234567890Z", "2026-12-03T12:34:56.1",
    "2026-12-03T12:34:56.123456789+25:00", "2026-13-03T12:34:56Z",
])
def test_invalid_recovery_timestamp_cannot_preserve_a_session(updated_at):
    assert client._fresh_recovery_report({"updated_at": updated_at}) is False


def test_reconnecting_api_check_stops_at_its_transport_deadline(tmp_path, monkeypatch):
    now = [1_900_000_000]
    monkeypatch.setattr(client.time, "time", lambda: now[0])
    def timeout(*args, **kwargs):
        assert kwargs["timeout"] == 3
        now[0] += 3
        raise client.requests.Timeout("timed out")
    request = Mock(side_effect=timeout)
    monkeypatch.setattr(client.tls, "request", request)
    assert client._remote_status(session_record(), client.SessionStore(tmp_path / "cloudex"), deadline=now[0] + 3) == "unavailable"
    request.assert_called_once()


@pytest.mark.parametrize("environment", [
    "vulcan-staging", "vulcan-production", "staging", "production", "custom-label",
])
@pytest.mark.parametrize("status", ["reconnecting", "recovery failed"])
def test_recovery_guidance_does_not_infer_internal_access_from_environment(tmp_path, monkeypatch, environment, status):
    store = client.SessionStore(tmp_path / "cloudex")
    store.write(session_record())
    monkeypatch.setattr(client, "inspect_session", lambda *_: {"connected": False, "status": status})
    with pytest.raises(client.CloudExError) as exc:
        client._reconcile_existing_connection(allocation_profile(environment), store, Mock())
    message = str(exc.value)
    assert message.startswith("Use sima-cli cloudex disconnect")
    assert "cloudex release" not in message
    if status == "reconnecting":
        assert "wait a moment and retry connect" in message
    else:
        assert "Automatic recovery has failed" in message
        assert "wait" not in message.lower()


@pytest.mark.parametrize("http_status,preserve", [
    (429, True), (500, True), (502, True), (503, True), (504, True),
    (401, False), (403, False), (404, False), (409, False), (501, False),
])
def test_http_status_failure_preserves_only_transient_control_plane_errors(tmp_path, monkeypatch, http_status, preserve):
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    store.write(session)
    before = store.path(session["session_id"]).read_bytes()
    monkeypatch.setattr(client, "_read_report", lambda _: {"status": "connected"})
    monkeypatch.setattr(client, "_forwarder_running", lambda _: True)
    monkeypatch.setattr(client.time, "sleep", lambda _: None)
    request = Mock(return_value=Mock(ok=False, status_code=http_status, text="service error"))
    monkeypatch.setattr(client.tls, "request", request)
    disconnect = Mock()
    monkeypatch.setattr(client, "disconnect_session", disconnect)

    if preserve:
        with pytest.raises(client.CloudExError, match="sima-cli cloudex disconnect"):
            client._reconcile_existing_connection(allocation_profile(), store, Mock())
        disconnect.assert_not_called()
        assert store.path(session["session_id"]).read_bytes() == before
    else:
        assert client._reconcile_existing_connection(allocation_profile(), store, Mock()) is None
        disconnect.assert_called_once()
    assert request.call_count == (4 if http_status in {409, 429, 500, 502, 503, 504} else 1)


@pytest.mark.parametrize("failure", [
    client.requests.exceptions.SSLError("certificate failure"),
    client.CloudExError("invalid origin"),
])
def test_local_api_failures_do_not_claim_a_server_response(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(client, "_read_report", lambda _: {"status": "connected"})
    monkeypatch.setattr(client, "_forwarder_running", lambda _: True)
    monkeypatch.setattr(client.time, "sleep", lambda _: None)
    if isinstance(failure, client.requests.RequestException):
        monkeypatch.setattr(client.tls, "request", Mock(side_effect=failure))
    else:
        monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(side_effect=failure))
    result = client.inspect_session(session_record(), client.SessionStore(tmp_path / "cloudex"))
    assert result["status"] == "disconnected"
    assert result["reason"] == "CloudEx API error"


@pytest.mark.parametrize("fraction", ["", ".1", ".12", ".123", ".1234", ".12345", ".123456", ".1234567", ".12345678", ".123456789"])
@pytest.mark.parametrize("zone", ["Z", "+00:00", "+05:30", "-07:00"])
def test_forwarder_rfc3339nano_report_preserves_reconnecting_session(tmp_path, monkeypatch, fraction, zone):
    from datetime import datetime
    seconds = "2026-12-03T12:34:56"
    now = datetime.fromisoformat(seconds + ("+00:00" if zone == "Z" else zone)).timestamp() + 2
    monkeypatch.setattr(client.time, "time", lambda: now)
    monkeypatch.setattr(client, "_read_report", lambda _: {"status": "reconnecting", "updated_at": seconds + fraction + zone})
    monkeypatch.setattr(client, "_forwarder_running", lambda _: True)
    monkeypatch.setattr(client, "_remote_session", lambda *_args, **_kwargs: ("unavailable", None))
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    store.write(session)
    before = store.path(session["session_id"]).read_bytes()
    disconnect = Mock()
    monkeypatch.setattr(client, "disconnect_session", disconnect)
    assert client.inspect_session(session, store)["status"] == "reconnecting"
    with pytest.raises(client.CloudExError):
        client._reconcile_existing_connection(allocation_profile(), store, Mock())
    disconnect.assert_not_called()
    assert store.path(session["session_id"]).read_bytes() == before


@pytest.mark.parametrize("failure,preserved", [
    (client.requests.ConnectionError("DNS or Wi-Fi unavailable"), True),
    (client.requests.Timeout("immediate timeout"), True),
    (client.requests.exceptions.ChunkedEncodingError("response dropped"), True),
    (client.requests.exceptions.SSLError("certificate invalid"), False),
    (429, True), (500, True), (502, True), (503, True), (504, True), (409, False), (401, False), (403, False),
])
def test_immediate_api_failures_keep_their_classification_at_recovery_deadline(tmp_path, monkeypatch, failure, preserved):
    from datetime import datetime, timezone
    now = [1_900_000_000.0]
    monkeypatch.setattr(client.time, "time", lambda: now[0])
    monkeypatch.setattr(client.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    report = {"status": "reconnecting", "updated_at": datetime.fromtimestamp(now[0], timezone.utc).isoformat()}
    monkeypatch.setattr(client, "_read_report", lambda _: report)
    monkeypatch.setattr(client, "_forwarder_running", lambda _: True)
    request = Mock()
    if isinstance(failure, Exception):
        request.side_effect = failure
    else:
        request.return_value = Mock(ok=False, status_code=failure, text="service error")
    monkeypatch.setattr(client.tls, "request", request)
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    store.write(session)
    before = store.path(session["session_id"]).read_bytes()
    result = client.inspect_session(session, store)
    assert result["status"] == "reconnecting"
    assert result["remote_status"] == ("unavailable" if preserved else "API error" if isinstance(failure, Exception) else "API error (HTTP {})".format(failure))
    retried = not isinstance(failure, int) or failure in client.TRANSIENT_API_STATUSES | {409}
    assert now[0] == (1_900_000_003.0 if retried else 1_900_000_000.0)
    assert request.call_count == (3 if retried else 1)
    disconnect = Mock()
    monkeypatch.setattr(client, "disconnect_session", disconnect)
    with pytest.raises(client.CloudExError):
        client._reconcile_existing_connection(allocation_profile(), store, Mock())
    disconnect.assert_not_called()
    assert store.path(session["session_id"]).read_bytes() == before


@pytest.mark.parametrize("remote", ["API error", "API error (HTTP 401)", "API error (HTTP 403)", "API error (HTTP 409)"])
def test_fresh_live_recovery_is_preserved_when_api_verification_fails(tmp_path, monkeypatch, remote):
    from datetime import datetime, timezone
    now = 1_900_000_000
    monkeypatch.setattr(client.time, "time", lambda: now)
    monkeypatch.setattr(client, "_read_report", lambda _: {
        "status": "reconnecting", "updated_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
    })
    monkeypatch.setattr(client, "_forwarder_running", lambda _: True)
    monkeypatch.setattr(client, "_remote_session", lambda *_args, **_kwargs: (remote, None))
    store = client.SessionStore(tmp_path / "cloudex")
    session = session_record()
    store.write(session)
    before = store.path(session["session_id"]).read_bytes()
    disconnect = Mock()
    monkeypatch.setattr(client, "disconnect_session", disconnect)
    assert client.inspect_session(session, store)["status"] == "reconnecting"
    with pytest.raises(client.CloudExError):
        client._reconcile_existing_connection(allocation_profile(), store, Mock())
    disconnect.assert_not_called()
    assert store.path(session["session_id"]).read_bytes() == before


def test_creation_deadline_with_already_active_response_still_runs_cleanup(tmp_path, monkeypatch):
    now = [1_900_000_000.0]
    monkeypatch.setattr(client.time, "time", lambda: now[0])
    monkeypatch.setattr(client.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    monkeypatch.setattr(client, "CONNECTION_SETUP_TIMEOUT_SECONDS", 3)
    monkeypatch.setattr(client, "_attempt_plan", lambda *_: [("p2p", 3)])
    monkeypatch.setattr(client, "authorize_admin", Mock())
    monkeypatch.setattr(client, "_forwarder_sudo_prefix", Mock(return_value=[]))
    monkeypatch.setattr(installer, "ensure_forwarder", Mock(return_value=tmp_path / "forwarder"))
    request = Mock(return_value=Mock(ok=False, status_code=409, text=json.dumps({
        "error": "an ICE session is already active for this allocation",
    })))
    monkeypatch.setattr(client.tls, "request", request)
    store = client.SessionStore(tmp_path / "cloudex")
    cleanup = Mock(side_effect=lambda session, *_args, **_kwargs: store.delete(session["session_id"]))
    monkeypatch.setattr(client, "disconnect_session", cleanup)
    with pytest.raises(client.CloudExError, match="timed out during connection setup") as exc:
        client.connect(allocation_profile(), store, Mock(), attempts=1, transport="p2p")
    assert not isinstance(exc.value, client.APIError)
    assert request.call_count == 3
    cleanup.assert_called_once()
    assert store.list_recovery() == []


@pytest.mark.parametrize("preserve", [False, True])
@pytest.mark.parametrize("request_elapsed", [0, 3])
def test_network_failure_cause_survives_deadline_backoff(monkeypatch, preserve, request_elapsed):
    now = [100.0]
    monkeypatch.setattr(client.time, "time", lambda: now[0])
    monkeypatch.setattr(client.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    failure = client.requests.ConnectionError("DNS lookup failed")
    def fail(*_args, **_kwargs):
        now[0] += request_elapsed
        raise failure
    monkeypatch.setattr(client.tls, "request", Mock(side_effect=fail))
    api = client.CloudExAPI.from_profile(allocation_profile())
    with pytest.raises(client.CloudExError) as exc:
        api.call("GET", "/v1/p2p/ice-sessions/" + "a" * 32,
                 deadline=103, preserve_deadline_error=preserve)
    assert isinstance(exc.value, client.TransportError) == preserve
    assert exc.value.__cause__ is failure


@pytest.mark.parametrize("via_neatops", [False, True])
def test_diagnostics_client_metadata_requires_capability_and_excludes_private_host_data(tmp_path, monkeypatch, via_neatops):
    store = client.SessionStore(tmp_path)
    session = {"session_id": "a" * 32, "remote_session_id": "b" * 32,
               "diagnostics": True, "diagnostics_version": 2}
    api = Mock(allocation_id="allocation")
    upload = Mock() if via_neatops else None
    monkeypatch.setattr(client.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(client.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(client.platform, "mac_ver", lambda: ("15.4.1", (), "arm64"))
    monkeypatch.setattr(client.platform, "node", lambda: "private-hostname")
    client._submit_diagnostics(api, session, store, "failed", upload)
    payload = upload.call_args.kwargs if upload else api.call.call_args.args[2]
    assert "client" not in payload
    session["diagnostics_metadata"] = True
    client._submit_diagnostics(api, session, store, "failed", upload)
    payload = upload.call_args.kwargs if upload else api.call.call_args.args[2]
    assert payload["client"] == {"host_os": "macOS", "host_os_version": "15.4.1", "host_arch": "arm64", "sima_cli_version": client.__version__}
    assert "private-hostname" not in json.dumps(payload)


@pytest.mark.parametrize("system,distribution,expected_type,expected_version", [
    ("Darwin", {}, "macOS", "15.4.1"),
    ("Linux", {"NAME": "Ubuntu", "VERSION_ID": "24.04"}, "Linux (Ubuntu)", "24.04"),
    ("Linux", {"NAME": "Debian GNU/Linux", "VERSION_ID": "12"}, "Linux (Debian GNU Linux)", "12"),
    ("Linux", {}, "Linux", "kernel 6.8.0"),
])
def test_host_diagnostics_uses_os_product_version(system, distribution, expected_type, expected_version, monkeypatch):
    monkeypatch.setattr(client.platform, "system", lambda: system)
    monkeypatch.setattr(client.platform, "mac_ver", lambda: ("15.4.1", (), "arm64"))
    monkeypatch.setattr(client.platform, "freedesktop_os_release", lambda: distribution, raising=False)
    monkeypatch.setattr(client.platform, "release", lambda: "6.8.0")
    result = client._host_diagnostic_context()
    assert result["host_os"] == expected_type
    assert result["host_os_version"] == expected_version


def test_host_diagnostics_handles_missing_linux_release_file(monkeypatch):
    monkeypatch.setattr(client.platform, "system", lambda: "Linux")
    monkeypatch.setattr(client.platform, "release", lambda: "6.8.0")
    def missing():
        raise OSError("no os-release")
    monkeypatch.setattr(client.platform, "freedesktop_os_release", missing, raising=False)
    assert client._host_diagnostic_context()["host_os_version"] == "kernel 6.8.0"


@pytest.mark.parametrize("via_neatops", [False, True])
@pytest.mark.parametrize("reason", ["direct", "failed"])
def test_diagnostics_metadata_failure_does_not_prevent_report(tmp_path, monkeypatch, via_neatops, reason):
    session = {"session_id": "a" * 32, "remote_session_id": "b" * 32,
               "diagnostics": True, "diagnostics_version": 2, "diagnostics_metadata": True}
    api = Mock(allocation_id="allocation")
    upload = Mock() if via_neatops else None
    collect = Mock(side_effect=ValueError("invalid OS metadata"))
    monkeypatch.setattr(client, "_host_diagnostic_context", collect)

    client._submit_diagnostics(api, session, client.SessionStore(tmp_path), reason, upload)

    collect.assert_called_once_with()
    if via_neatops:
        upload.assert_called_once_with("allocation", "b" * 32, reason, [])
        api.call.assert_not_called()
    else:
        api.call.assert_called_once()
        assert api.call.call_args.args == ("PUT", "/v1/p2p/ice-sessions/" + "b" * 32 + "/diagnostics",
                                          {"reason": reason, "stages": []})


@pytest.mark.parametrize("distribution,kernel,expected_type,expected_version", [
    ({"NAME": "Ubuntu", "VERSION_ID": "24.04"}, "6.6.87.2-microsoft-standard-WSL2", "Linux (Ubuntu WSL2)", "24.04"),
    ({}, "6.6.87.2-MICROSOFT-standard-WSL2", "Linux (WSL2)", "kernel 6.6.87.2-MICROSOFT-standard-WSL2"),
    ({"NAME": "Ubuntu", "VERSION_ID": "24.04"}, "6.8.0-generic", "Linux (Ubuntu)", "24.04"),
    ({}, "6.8.0-generic", "Linux", "kernel 6.8.0-generic"),
])
def test_host_diagnostics_identifies_wsl2_without_changing_linux(distribution, kernel, expected_type, expected_version, monkeypatch):
    monkeypatch.setattr(client.platform, "system", lambda: "Linux")
    monkeypatch.setattr(client.platform, "freedesktop_os_release", lambda: distribution, raising=False)
    monkeypatch.setattr(client.platform, "release", lambda: kernel)
    result = client._host_diagnostic_context()
    assert result["host_os"] == expected_type
    assert result["host_os_version"] == expected_version
    assert client.re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+() -]{0,95}", result["host_os"])


@pytest.mark.parametrize("payload,expected", [
    ({"session_id": "s", "allocation_id": "a"}, {}),
    ({"device": {"id": "actual-id", "location": "Lab"}}, {"device_id": "actual-id", "location": "Lab"}),
    ({"target_id": "board-1"}, {"device_id": "board-1"}),
])
def test_device_metadata_never_substitutes_session_or_allocation_ids(payload, expected):
    assert client.device_metadata(payload) == expected


# An operator's extension, followed by the forwarder (kerrigan#378) -------------

def _extended_store(tmp_path, expires_at=1000):
    store = client.SessionStore(tmp_path / "cloudex")
    session = dict(session_record(), expires_at=expires_at, remote_session_id="e" * 32)
    store.write(session)
    return store, session


@pytest.mark.parametrize("answer,recorded", [
    ({"status": "connected_direct", "expires_at": 5000}, 5000),
    ({"status": "connected_direct", "expires_at": 500}, 1000),   # never earlier
    ({"status": "connected_direct", "expires_at": True}, 1000),
    ({"status": "connected_direct"}, 1000),
    (None, 1000),                                                # no answer
])
def test_inspect_session_records_only_a_later_end(tmp_path, monkeypatch, answer, recorded):
    store, session = _extended_store(tmp_path)
    monkeypatch.setattr(client, "_forwarder_running", lambda _pid: True)
    monkeypatch.setattr(client, "_remote_session",
                        lambda *_a, **_k: ((answer or {}).get("status", "unavailable"), answer))
    monkeypatch.setattr(client.time, "time", lambda: 2000)

    status = client.inspect_session(session, store)

    assert session["expires_at"] == recorded
    assert store.list()[0]["expires_at"] == recorded
    assert (status["reason"] == client.LEASE_EXPIRED) is (recorded < 2000)


def test_inspect_session_never_recreates_a_record_removed_meanwhile(tmp_path, monkeypatch):
    store, session = _extended_store(tmp_path)
    store.delete(session["session_id"])
    monkeypatch.setattr(client, "_forwarder_running", lambda _pid: True)
    monkeypatch.setattr(client, "_remote_session",
                        lambda *_a, **_k: ("connected_direct", {"expires_at": 5000}))

    client.inspect_session(session, store)

    assert store.list() == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX file locks")
def test_a_disconnect_during_the_refresh_still_removes_the_record(tmp_path, monkeypatch):
    """The refresh must not write back a record deleted between its read and its write."""
    store, session = _extended_store(tmp_path)
    write = store._write
    deleting = threading.Thread(target=client.SessionStore(store.root).delete,
                                args=(session["session_id"],))

    def write_while_deleting(record, path):
        deleting.start()
        deleting.join(0.2)
        assert deleting.is_alive()  # held back until the refresh is done
        write(record, path)

    monkeypatch.setattr(store, "_write", write_while_deleting)

    store.extend(session["session_id"], 5000)
    deleting.join(5)

    assert not deleting.is_alive()
    assert store.list() == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX file locks")
def test_a_write_during_the_refresh_is_not_undone_by_it(tmp_path, monkeypatch):
    """A power cycle clearing the old forwarder must not get its PID back."""
    store, session = _extended_store(tmp_path)
    write = store._write
    changed = {key: value for key, value in session.items() if key != "forwarder_pid"}
    writing = threading.Thread(target=client.SessionStore(store.root).write, args=(changed,))

    def write_while_writing(record, path):
        writing.start()
        writing.join(0.2)
        assert writing.is_alive()
        write(record, path)

    monkeypatch.setattr(store, "_write", write_while_writing)

    store.extend(session["session_id"], 5000)
    writing.join(5)

    assert store.list() == [changed]


def test_a_failed_write_leaves_no_credentials_behind(tmp_path, monkeypatch):
    store, session = _extended_store(tmp_path)
    monkeypatch.setattr(client.os, "replace", Mock(side_effect=PermissionError("in use")))

    store.extend(session["session_id"], 5000)

    assert list(store.sessions_dir.glob("*.tmp")) == []
    assert store.list()[0]["expires_at"] == 1000


def test_the_refresh_changes_only_the_end_of_the_stored_record(tmp_path):
    """Another command may have changed the record since this one read it."""
    store, session = _extended_store(tmp_path)
    changed = {key: value for key, value in session.items() if key != "forwarder_pid"}
    store.write(changed)

    assert client._record_later_end(session, store, {"expires_at": 5000}) is True

    assert session["expires_at"] == 5000
    assert store.list() == [dict(changed, expires_at=5000)]


def test_without_a_lock_the_refresh_is_not_stored_and_deletion_still_works(tmp_path, monkeypatch):
    store, session = _extended_store(tmp_path)

    @contextlib.contextmanager
    def unavailable():
        yield False

    monkeypatch.setattr(store, "_records_lock", unavailable)

    assert client._record_later_end(session, store, {"expires_at": 5000}) is True
    assert session["expires_at"] == 5000  # this command still knows the new end
    assert store.list()[0]["expires_at"] == 1000

    store.delete(session["session_id"])
    assert store.list() == []


def test_session_over_asks_nothing_before_the_recorded_end(tmp_path, monkeypatch):
    store, session = _extended_store(tmp_path, expires_at=9_999_999_999)
    remote = Mock()
    monkeypatch.setattr(client, "_remote_session", remote)

    assert client.session_over(session, store) is False
    remote.assert_not_called()


def test_session_over_asks_nothing_once_the_forwarder_has_stopped(tmp_path, monkeypatch):
    store, session = _extended_store(tmp_path)
    remote = Mock()
    monkeypatch.setattr(client, "_remote_session", remote)
    monkeypatch.setattr(client, "_forwarder_running", lambda _pid: False)

    assert client.session_over(session, store) is True
    remote.assert_not_called()


def test_session_over_can_ask_for_a_tunnel_stopped_on_purpose(tmp_path, monkeypatch):
    """A power cycle stops the old forwarder itself; the allocation may still run on."""
    store, session = _extended_store(tmp_path)
    remote = Mock(return_value=("disconnected", {"expires_at": 9_999_999_999}))
    monkeypatch.setattr(client, "_remote_session", remote)
    monkeypatch.setattr(client, "_forwarder_running", lambda _pid: False)

    assert client.session_over(session, store, without_tunnel=True) is False
    remote.assert_called_once()


@pytest.mark.parametrize("answer,over", [
    (("connected_direct", {"expires_at": 9_999_999_999}), False),
    (("unavailable", None), True),
    (("API error (HTTP 409)", None), True),
])
def test_session_over_reads_the_end_before_giving_up_a_running_tunnel(tmp_path, monkeypatch,
                                                                       answer, over):
    store, session = _extended_store(tmp_path)
    remote = Mock(return_value=answer)
    monkeypatch.setattr(client, "_remote_session", remote)
    monkeypatch.setattr(client, "_forwarder_running", lambda _pid: True)
    monkeypatch.setattr(client.time, "time", lambda: 2000)

    assert client.session_over(session, store) is over
    assert remote.call_args.kwargs["deadline"] == 2000 + client.RECOVERY_STATUS_TIMEOUT_SECONDS
    assert store.list()[0]["expires_at"] == (1000 if over else 9_999_999_999)


def test_disconnect_closes_an_extended_session_on_the_server(tmp_path, monkeypatch):
    """Past the recorded end, an extended session is still the server's to close."""
    store, session = _extended_store(tmp_path)
    monkeypatch.setattr(client, "session_over", lambda *_a: False)
    monkeypatch.setattr(client, "_stop_forwarder", Mock())
    api = Mock()
    api.call.return_value = {"session_id": "e" * 32, "cleanup_confirmed": True}
    monkeypatch.setattr(client.CloudExAPI, "from_session", Mock(return_value=api))

    try:
        client.disconnect_session(session, store, Mock(), authorize=False)
    except client.CloudExError:
        pass  # Only the DELETE matters here, not the rest of the cleanup.

    assert api.call.call_args_list[0].args == ("DELETE", "/v1/p2p/ice-sessions/" + "e" * 32)

