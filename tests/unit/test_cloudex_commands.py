import base64
import contextlib
import json
import re
import os
import select
import signal
import sys
import time
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

from sima_cli.cli import main
from sima_cli.cloudex import commands


@pytest.fixture(autouse=True)
def _authorize_cloudex(monkeypatch):
    monkeypatch.setattr(commands, "_with_inventory_metadata", lambda sessions: sessions)
    authorize = Mock()
    monkeypatch.setattr(commands, "authorize_admin", authorize)
    return authorize


def _session(session_id, device):
    return {
        "session_id": session_id,
        "allocation_id": "a" * 32,
        "device": device,
        "device_id": device,
        "target": "10.252.1.2",
        "ice_path": "direct",
        "expires_at": 2_000_000_000,
    }


def invoke_main(arguments, **kwargs):
    with patch("sima_cli.cli._initialize_main_context"):
        return CliRunner().invoke(main, ["-i"] + arguments, **kwargs)


def test_cloudex_is_listed_in_root_help_without_the_neatops_request():
    """devices and release reach Arthas without -i; request leases NeatOps only."""
    root = invoke_main(["--help"])
    direct = CliRunner().invoke(commands.cloudex_group, ["--help"], env={"SIMA_CLI_INTERNAL": "0"})

    assert root.exit_code == 0
    assert "cloudex" in root.output
    assert direct.exit_code == 0
    for command in ("connect", "disconnect", "list", "update", "devices", "release"):
        assert command in direct.output
    assert not re.search(r"^\s+request\b", direct.output, re.MULTILINE)
    assert "Internal NeatOps commands" not in direct.output
    assert invoke_main(["cloudex", "request", "--help"]).exit_code == 0


@pytest.mark.parametrize("arguments,environment", [
    (["-i", "cloudex", "--help"], {"SIMA_CLI_INTERNAL": "0"}),
    (["cloudex", "-i", "--help"], {"SIMA_CLI_INTERNAL": "0"}),
    (["cloudex", "--help"], {"SIMA_CLI_INTERNAL": "1"}),
])
def test_internal_help_still_lists_the_neatops_request(arguments, environment):
    with patch("sima_cli.cli._initialize_main_context"):
        internal = CliRunner().invoke(main, arguments, env=environment)

    assert internal.exit_code == 0, internal.output
    assert "Internal NeatOps commands" in internal.output
    for command in ("devices", "request", "release"):
        assert command in internal.output


def test_connect_prompts_for_backend_key_without_putting_it_in_argv(monkeypatch):
    """--key-prompt keeps the hidden prompt; bare connect now lists DevKits (#444)."""
    session = _session("b" * 32, "ll2")
    monkeypatch.setattr(commands, "decode_key", Mock(return_value={"profile": True}))
    connect = Mock(return_value=session)
    monkeypatch.setattr(commands, "connect", connect)

    result = invoke_main(["cloudex", "connect", "--key-prompt"], input="encoded\n")

    assert result.exit_code == 0, result.output
    assert "encoded" not in result.output
    assert "Authorizing encrypted tunnel access" in result.output
    assert "Connected to ll2" in result.output
    assert "ssh sima@10.252.1.2" in result.output
    assert connect.call_args.kwargs == {"attempts": None, "transport": "auto"}


@pytest.mark.parametrize("environment", ["vulcan-staging", "vulcan-production"])
def test_connect_decodes_supported_key_from_prompt(monkeypatch, environment):
    profile = {
        "environment": environment,
        "api_url": "https://{}.example.test".format(environment),
        "requester": "user-1",
        "allocation_id": "a" * 32,
        "allocation_secret": "s" * 48,
    }
    encoded = base64.b64encode(json.dumps(profile).encode()).decode()
    connect = Mock(return_value=_session("b" * 32, "ll2"))
    monkeypatch.setattr(commands, "connect", connect)

    result = invoke_main(["cloudex", "connect", "--key-prompt"], input=encoded + "\n")

    assert result.exit_code == 0, result.output
    assert connect.call_args.args[0] == profile
    assert "Connected to ll2" in result.output
    assert encoded not in result.output
    assert profile["allocation_secret"] not in result.output


def test_connect_verbose_prints_sanitized_connection_stages(monkeypatch):
    session = _session("b" * 32, "ll2")
    monkeypatch.setattr(commands, "decode_key", Mock(return_value={"profile": True}))

    def staged_connect(_profile, _store, progress, **_kwargs):
        progress.update("joined authenticated signaling session")
        progress.update("ICE connectivity established")
        return session

    monkeypatch.setattr(commands, "connect", staged_connect)

    result = invoke_main(["cloudex", "connect", "--key-prompt", "--verbose"], input="encoded\n")

    assert result.exit_code == 0, result.output
    assert "joined authenticated signaling session" in result.output
    assert "ICE connectivity established" in result.output
    assert "encoded" not in result.output


def test_connect_does_not_accept_allocation_key_in_argv():
    result = invoke_main(["cloudex", "connect", "--key", "encoded"])

    assert result.exit_code == 2
    # Python 3.8 uses Click 8.1, whose option-error punctuation differs.
    assert any(message in result.output for message in (
        "No such option '--key'", "No such option: --key",
    ))


def test_connect_reads_protected_key_file(tmp_path, monkeypatch):
    key_file = tmp_path / "cloudex-key"
    key_file.write_text("encoded\n")
    key_file.chmod(0o600)
    session = _session("b" * 32, "ll2")
    decode = Mock(return_value={"profile": True})
    monkeypatch.setattr(commands, "decode_key", decode)
    monkeypatch.setattr(commands, "connect", Mock(return_value=session))

    result = invoke_main(["cloudex", "connect", "--key-file", str(key_file)])

    assert result.exit_code == 0, result.output
    decode.assert_called_once_with("encoded")


def test_connect_rejects_key_file_with_broad_permissions(tmp_path, monkeypatch):
    key_file = tmp_path / "cloudex-key"
    key_file.write_text("encoded\n")
    key_file.chmod(0o644)

    result = invoke_main(["cloudex", "connect", "--key-file", str(key_file)])

    assert result.exit_code == 1
    assert "mode 0600" in result.output


def test_connect_reads_key_from_stdin_for_automation(monkeypatch):
    session = _session("b" * 32, "ll2")
    decode = Mock(return_value={"profile": True})
    monkeypatch.setattr(commands, "decode_key", decode)
    monkeypatch.setattr(commands, "connect", Mock(return_value=session))

    result = invoke_main(["cloudex", "connect", "--key-stdin"], input="encoded\n")

    assert result.exit_code == 0, result.output
    decode.assert_called_once_with("encoded")


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")
def test_key_stdin_at_a_terminal_does_not_echo_the_pasted_key():
    import pty

    script = (
        "from sima_cli.cloudex import commands\n"
        "commands.decode_key = lambda key: print('RECEIVED', len(key))\n"
        "print('STARTED', flush=True)\n"
        "commands._read_allocation_profile(key_stdin=True)\n"
    )
    pid, terminal = pty.fork()
    if pid == 0:
        os.execv(sys.executable, [sys.executable, "-c", script])
    output = b""
    pasted = False
    deadline = time.monotonic() + 30
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([terminal], [], [], 0.5)
            if ready:
                try:
                    chunk = os.read(terminal, 4096)
                except OSError:  # Linux reports a closed terminal this way.
                    break
                if not chunk:
                    break
                output += chunk
            elif not pasted and b"STARTED" in output:
                # Quiet after starting: the command is now waiting for the key.
                os.write(terminal, b"pasted-secret-key\n")
                pasted = True
    finally:
        os.close(terminal)
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)

    assert b"RECEIVED 17" in output, output
    assert b"pasted-secret-key" not in output


def test_update_defaults_to_develop_and_reports_installed_version(monkeypatch):
    forwarder = "/usr/local/bin/kerrigan-p2p-forwarder"
    update = Mock(return_value={
        "branch": "develop",
        "version": "0.1.0+abc1234",
        "artifact": "abc1234",
        "path": forwarder,
    })
    monkeypatch.setattr(commands, "install_forwarder", update)

    result = invoke_main(["cloudex", "update"])

    assert result.exit_code == 0, result.output
    assert "updated from develop" in result.output
    assert "0.1.0+abc1234" in result.output
    assert forwarder in result.output
    assert update.call_args.args[0] == "develop"


def test_update_accepts_explicit_branch(monkeypatch):
    update = Mock(return_value={
        "branch": "release/test",
        "version": "1.0",
        "artifact": "abc1234",
        "path": "/usr/local/bin/kerrigan-p2p-forwarder",
    })
    monkeypatch.setattr(commands, "install_forwarder", update)

    result = invoke_main(["cloudex", "update", "--branch", "release/test"])

    assert result.exit_code == 0, result.output
    assert update.call_args.args[0] == "release/test"


def test_external_update_installs_the_released_branch_and_refuses_another(monkeypatch):
    """--branch chooses which build runs as root, so it stays internal (#443)."""
    update = Mock(return_value={
        "branch": "develop",
        "version": "0.1.0+abc1234",
        "artifact": "abc1234",
        "path": "/usr/local/bin/kerrigan-p2p-forwarder",
    })
    monkeypatch.setattr(commands, "install_forwarder", update)
    runner = CliRunner()

    allowed = runner.invoke(commands.cloudex_group, ["update"], env={"SIMA_CLI_INTERNAL": "0"})
    refused = runner.invoke(
        commands.cloudex_group, ["update", "--branch", "feature/x"], env={"SIMA_CLI_INTERNAL": "0"}
    )

    assert allowed.exit_code == 0, allowed.output
    assert update.call_args.args[0] == "develop"
    assert refused.exit_code != 0
    assert "requires -i" in refused.output
    assert update.call_count == 1


def test_update_on_native_windows_skips_sudo_and_reports_unsupported_package(
    monkeypatch, _authorize_cloudex
):
    monkeypatch.setattr(commands.os, "name", "nt")
    monkeypatch.setattr(
        commands,
        "install_forwarder",
        Mock(side_effect=commands.CloudExError(
            "CloudEx forwarder packages are unavailable for Windows amd64"
        )),
    )

    result = invoke_main(["cloudex", "update"])

    assert result.exit_code == 1
    assert "packages are unavailable for Windows" in result.output
    _authorize_cloudex.assert_not_called()


def test_disconnect_requires_selection_for_multiple_noninteractive_sessions(monkeypatch):
    store = Mock()
    store.list.return_value = [_session("a" * 32, "one"), _session("b" * 32, "two")]
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))

    result = invoke_main(["cloudex", "disconnect"])

    assert result.exit_code == 1
    assert "use --session ID or --all" in result.output


def test_disconnect_all_handles_each_session(monkeypatch):
    store = Mock()
    sessions = [_session("a" * 32, "one"), _session("b" * 32, "two")]
    store.list.return_value = sessions
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    disconnect = Mock(return_value="disconnected")
    monkeypatch.setattr(commands, "disconnect_session", disconnect)

    result = invoke_main(["cloudex", "disconnect", "--all"])

    assert result.exit_code == 0, result.output
    assert disconnect.call_count == 2
    assert "Disconnected one" in result.output
    assert "Disconnected two" in result.output


def test_disconnect_authorizes_running_forwarder_before_progress(monkeypatch, _authorize_cloudex):
    store = Mock()
    session = _session("a" * 32, "one")
    store.list.return_value = [session]
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    monkeypatch.setattr(commands, "disconnect_requires_admin", Mock(return_value=True))
    events = []
    _authorize_cloudex.side_effect = lambda: events.append("authorize")

    class TrackingProgress(commands.StageProgress):
        def __enter__(self):
            events.append("progress")
            return super().__enter__()

    monkeypatch.setattr(commands, "StageProgress", TrackingProgress)
    disconnect = Mock(return_value="disconnected")
    monkeypatch.setattr(commands, "disconnect_session", disconnect)

    result = invoke_main(["cloudex", "disconnect"])

    assert result.exit_code == 0, result.output
    assert events == ["authorize", "progress"]
    assert disconnect.call_args.kwargs == {"authorize": False}
    assert "Authorizing local tunnel cleanup" in result.output


def test_disconnect_skips_admin_authorization_without_running_forwarder(
    monkeypatch, _authorize_cloudex
):
    store = Mock()
    store.list.return_value = [_session("a" * 32, "one")]
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    monkeypatch.setattr(commands, "disconnect_requires_admin", Mock(return_value=False))
    disconnect = Mock(return_value="disconnected")
    monkeypatch.setattr(commands, "disconnect_session", disconnect)

    result = invoke_main(["cloudex", "disconnect"])

    assert result.exit_code == 0, result.output
    _authorize_cloudex.assert_not_called()
    assert disconnect.call_args.kwargs == {"authorize": False}


def test_disconnect_interactive_uses_checkbox_for_multiple_sessions(monkeypatch):
    store = Mock()
    sessions = [_session("a" * 32, "one"), _session("b" * 32, "two")]
    store.list.return_value = sessions
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    checkbox = Mock()
    checkbox.return_value.execute.return_value = [sessions[1]["session_id"]]
    monkeypatch.setattr("InquirerPy.inquirer.checkbox", checkbox)
    disconnect = Mock(return_value="disconnected")
    monkeypatch.setattr(commands, "disconnect_session", disconnect)
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)

    result = invoke_main(["cloudex", "disconnect"])

    assert result.exit_code == 0, result.output
    assert disconnect.call_args.args[0] == sessions[1]
    assert "Disconnected two" in result.output
    choices = checkbox.call_args.kwargs["choices"]
    assert [choice["value"] for choice in choices] == [session["session_id"] for session in sessions]


def test_disconnect_interactive_allows_no_checkbox_selection(monkeypatch):
    store = Mock()
    store.list.return_value = [_session("a" * 32, "one"), _session("b" * 32, "two")]
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    checkbox = Mock()
    checkbox.return_value.execute.return_value = []
    monkeypatch.setattr("InquirerPy.inquirer.checkbox", checkbox)
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)

    result = invoke_main(["cloudex", "disconnect"])

    assert result.exit_code == 0, result.output
    assert "No CloudEx connections selected" in result.output


def test_disconnect_reports_when_stale_record_preserves_newer_session(monkeypatch):
    store = Mock()
    store.list.return_value = [_session("a" * 32, "one")]
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    monkeypatch.setattr(commands, "disconnect_session", Mock(return_value="stale"))

    result = invoke_main(["cloudex", "disconnect"])

    assert result.exit_code == 0, result.output
    assert "newer connection retained" in result.output


def test_disconnect_expired_record_does_not_request_admin_authorization(monkeypatch, _authorize_cloudex):
    store = Mock()
    session = _session("a" * 32, "one")
    session["expires_at"] = 1
    store.list.return_value = [session]
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    monkeypatch.setattr(commands, "disconnect_session", Mock(return_value="expired"))

    result = invoke_main(["cloudex", "disconnect"])

    assert result.exit_code == 0, result.output
    _authorize_cloudex.assert_not_called()


def test_list_shows_relative_and_absolute_allocation_expiry(monkeypatch):
    monkeypatch.setenv("COLUMNS", "240")
    store = Mock()
    store.list.return_value = [_session("a" * 32, "one")]
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    monkeypatch.setattr(commands.time, "time", lambda: 1_999_996_300)
    monkeypatch.setattr(
        commands,
        "inspect_session",
        Mock(return_value={"connected": True, "status": "connected", "path": "direct"}),
    )

    result = invoke_main(["cloudex", "list"])

    assert result.exit_code == 0, result.output
    assert "Expires" in result.output
    assert "in 1h 1m" in result.output
    assert "2033-05-18 03:33 UTC" in result.output


def _disconnected(reason, status="disconnected"):
    return {"connected": False, "status": status, "reason": reason, "path": "direct"}


def _list(monkeypatch, statuses):
    store = Mock()
    store.list.return_value = [_session(str(index) * 32, "devkit-{}".format(index)) for index in range(len(statuses))]
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    monkeypatch.setattr(commands, "inspect_session", Mock(side_effect=statuses))
    # Wide enough that no table cell wraps.
    monkeypatch.setenv("COLUMNS", "200")
    return invoke_main(["cloudex", "list"])


def test_list_shows_why_a_session_is_not_connected(monkeypatch):
    result = _list(monkeypatch, [
        _disconnected("server: [bold]closing[/bold]"),
        _disconnected("tunnel stopped", status="cleanup pending"),
    ])

    assert result.exit_code == 0, result.output
    assert "server: [bold]closing[/bold]" in result.output
    assert "cleanup pending" in result.output
    assert "tunnel stopped" in result.output
    assert "cloudex disconnect" not in result.output


def test_list_hides_records_reported_as_expired(monkeypatch):
    result = _list(monkeypatch, [
        _disconnected(commands.LEASE_EXPIRED),
        {"connected": True, "status": "connected", "reason": commands.LEASE_EXPIRED, "path": "direct"},
        _disconnected("tunnel stopped"),
    ])

    assert result.exit_code == 0, result.output
    assert "devkit-0" not in result.output
    assert "devkit-1" not in result.output
    assert "devkit-2" in result.output
    assert "lease expired" not in result.output


def test_expiry_text_marks_expired_sessions():
    assert commands._expiry_text(2_000_000_000, now=2_000_000_125) == (
        "expired 2m ago\n2033-05-18 03:33 UTC"
    )


def test_list_benchmark_reports_both_directions_and_leaves_failed_tunnel_connected(monkeypatch):
    monkeypatch.setenv("COLUMNS", "240")
    store = Mock()
    sessions = [_session("a" * 32, "one"), _session("b" * 32, "two")]
    store.list.return_value = sessions
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    monkeypatch.setattr(commands, "find_forwarder", Mock(return_value="forwarder"))
    monkeypatch.setattr(
        commands,
        "inspect_session",
        Mock(return_value={"connected": True, "status": "connected", "path": "direct"}),
    )
    benchmark = Mock(side_effect=[
        {
            "parallel_streams": 8,
            "latency_ms": 8.5,
            "host_to_device_throughput_mbps": 51.2,
            "host_to_device_transferred_bytes": 6400000,
            "device_to_host_throughput_mbps": 47.3,
            "device_to_host_transferred_bytes": 5900000,
        },
        commands.CloudExError("listener unavailable"),
    ])
    monkeypatch.setattr(commands, "run_benchmark", benchmark)

    result = invoke_main(["cloudex", "list", "--benchmark", "--duration", "3"])

    assert result.exit_code == 0, result.output
    assert "H→D" in result.output
    assert "D→H" in result.output
    assert "8 parallel" in result.output
    assert "51.2 Mbps" in result.output
    assert "47.3 Mbps" in result.output
    assert "Connection benchmarks" not in result.output
    assert "Operation failed" not in result.output
    assert "Benchmark unavailable for two" in result.output
    assert "Some benchmarks were unavailable" in result.output


def test_session_table_colors_an_unverified_link_amber():
    from rich.console import Console

    table = commands._session_table([
        (_session("a" * 32, "one"), _disconnected("CloudEx unreachable", "link unverified"), {}),
    ])
    segments = list(Console(no_color=False, width=200).render(table))
    assert any("unknown" in segment.text and segment.style.color.name == "yellow" for segment in segments)


def test_session_table_explains_running_tunnels_with_unknown_service_status():
    from rich.text import Text

    status = _disconnected("CloudEx status unavailable", "link unverified")
    table = commands._session_table([(_session("a" * 32, "one"), status, {})])
    state = Text.from_markup(table.columns[0]._cells[0]).plain
    assert state == (
        "● running (status unknown)\n"
        "Tunnel process is running; CloudEx service status check failed. Try again in a minute."
    )
    assert status["status"] == "link unverified"


@pytest.mark.parametrize("benchmark", [False, True])
def test_list_skips_expired_records_before_inspection(monkeypatch, benchmark):
    expired = dict(_session("a" * 32, "expired-board"), expires_at=1)
    active = dict(_session("b" * 32, "active-board"), device_id="device-123456789",
                  location="San Jose [lab]")
    store = Mock()
    store.list.return_value = [expired, active]
    monkeypatch.setattr(commands, "_store", lambda: store)
    inspect = Mock(return_value={"connected": False, "status": "disconnected", "path": "direct"})
    monkeypatch.setattr(commands, "inspect_session", inspect)
    monkeypatch.setattr(commands, "find_forwarder", lambda: "/unused")
    monkeypatch.setenv("COLUMNS", "260")
    result = invoke_main(["cloudex", "list"] + (["--benchmark"] if benchmark else []))
    assert result.exit_code == 0, result.output
    inspect.assert_called_once_with(active, store)
    assert "expired-board" not in result.output
    assert "device-123456789" in result.output
    assert "San Jose [lab]" in result.output
    assert "Device ID" in result.output
    store.delete.assert_not_called()


def test_choice_label_distinguishes_device_and_session_ids():
    record = dict(_session("b" * 32, "Modalix"), device_id="actual-device-123", location="Toronto")
    label = commands._session_choice_label(record)
    assert label.startswith("Device ID: actual-device-123 ·")
    assert "Modalix" not in label
    assert "Session: bbbbbbbb" in label
    assert "Location: Toronto" in label


def test_list_only_expired_records_does_not_probe(monkeypatch):
    store = Mock()
    store.list.return_value = [dict(_session("a" * 32, "old-board"), expires_at=1)]
    monkeypatch.setattr(commands, "_store", lambda: store)
    inspect = Mock()
    monkeypatch.setattr(commands, "inspect_session", inspect)
    result = invoke_main(["cloudex", "list"])
    assert result.exit_code == 0, result.output
    assert "No CloudEx connections" in result.output
    # Long past its end: nothing recent to point out.
    assert "reconnect" not in result.output
    inspect.assert_not_called()


def test_list_keeps_a_session_the_service_has_extended(monkeypatch):
    """A record past its recorded end stays listed while the service says it runs on."""
    extended = dict(_session("a" * 32, "extended-board"), expires_at=1)
    store = Mock()
    store.list.return_value = [extended]
    monkeypatch.setattr(commands, "_store", lambda: store)

    def over(session, _store):
        session["expires_at"] = 9_999_999_999
        return False

    monkeypatch.setattr(commands, "session_over", over)
    inspect = Mock(return_value={"connected": True, "status": "connected", "path": "direct"})
    monkeypatch.setattr(commands, "inspect_session", inspect)
    monkeypatch.setenv("COLUMNS", "200")

    result = invoke_main(["cloudex", "list"])

    assert result.exit_code == 0, result.output
    inspect.assert_called_once_with(extended, store)
    assert "extended-board" in result.output
    assert "2286-11-20" in result.output


def test_list_points_to_reconnecting_after_a_relayed_tunnel_ends_at_its_old_time(monkeypatch):
    """A TURN tunnel closes at its recorded end even when the DevKit was extended."""
    monkeypatch.setattr(commands.time, "time", lambda: 2_000_000_000)
    store = Mock()
    store.list.return_value = [
        dict(_session("a" * 32, "just-ended"), expires_at=2_000_000_000 - 300),
        dict(_session("b" * 32, "weeks-ago"), expires_at=2_000_000_000 - 30 * 86400),
    ]
    monkeypatch.setattr(commands, "_store", lambda: store)
    monkeypatch.setattr(commands, "inspect_session", Mock())

    result = _invoke_external(["list"])

    assert result.exit_code == 0, result.output
    assert "No CloudEx connections" in result.output
    assert ("1 connection ended at its recorded time. If your DevKit was extended, "
            "reconnect with sima-cli cloudex connect.") in " ".join(result.output.split())
    assert "just-ended" not in result.output


def _invoke_external(arguments):
    """The Developer Portal (Arthas) side, without -i."""
    return CliRunner().invoke(commands.cloudex_group, arguments, env={"SIMA_CLI_INTERNAL": "0"})


def test_list_says_nothing_of_extensions_for_internal_leases(monkeypatch):
    """NeatOps leases are not extended this way, and -i reconnects differently."""
    monkeypatch.setattr(commands.time, "time", lambda: 2_000_000_000)
    store = Mock()
    store.list.return_value = [dict(_session("a" * 32, "lease"), expires_at=2_000_000_000 - 300)]
    monkeypatch.setattr(commands, "_store", lambda: store)

    result = invoke_main(["cloudex", "list"])  # invoke_main passes -i

    assert result.exit_code == 0, result.output
    assert "reconnect" not in result.output


def test_list_counts_connections_hidden_after_inspection_too(monkeypatch):
    monkeypatch.setattr(commands.time, "time", lambda: 2_000_000_000)
    live = dict(_session("a" * 32, "live-board"), expires_at=2_000_000_000 + 3600)
    lapsed = dict(_session("b" * 32, "lapsed-board"), expires_at=2_000_000_000 + 3600)
    ended = dict(_session("c" * 32, "ended-board"), expires_at=2_000_000_000 - 60)
    store = Mock()
    store.list.return_value = [live, lapsed, ended]
    monkeypatch.setattr(commands, "_store", lambda: store)

    def inspect(session, _store):
        if session is lapsed:
            # The clock passed its end between the first check and the inspection.
            session["expires_at"] = 2_000_000_000 - 120
            return {"connected": False, "status": "disconnected", "path": "direct",
                    "reason": commands.LEASE_EXPIRED}
        return {"connected": True, "status": "connected", "path": "direct"}

    monkeypatch.setattr(commands, "inspect_session", inspect)
    monkeypatch.setenv("COLUMNS", "200")

    result = _invoke_external(["list"])

    assert result.exit_code == 0, result.output
    assert "live-board" in result.output
    assert "2 connections ended at their recorded time." in " ".join(result.output.split())


@pytest.fixture
def device_login(monkeypatch, tmp_path):
    """A NeatOps deployment that signs this headless machine in with a device code."""
    from sima_cli.cloudex import neatops

    dashboard = neatops.DASHBOARDS["production"]
    claims = base64.urlsafe_b64encode(b'{"email": "dev@example.com"}').decode().rstrip("=")
    responses = {
        dashboard + "/cli-config.json": (200, {"apiBase": dashboard + "/api", "auth": {
            "enabled": True, "domain": "https://login.example.com", "clientId": "client",
            "redirectUri": neatops.REDIRECT_URI, "deviceLogin": {"enabled": True, "path": "/cli/login"}}}),
        dashboard + "/api/cli/login": (200, {
            "device_code": "private-device", "user_code": "ABCD-EFGH", "expires_in": 600, "interval": 5,
            "verification_uri": dashboard + "/#cli-login",
            "verification_uri_complete": dashboard + "/?user_code=ABCD-EFGH#cli-login"}),
        dashboard + "/api/cli/login/token": (200, {
            "authorization_code": "private-code", "redirect_uri": dashboard + "/"}),
        "https://login.example.com/oauth2/token": (200, {
            "access_token": "private-access", "id_token": "e30." + claims + ".private-signature",
            "refresh_token": "private-refresh", "expires_in": 3600}),
        dashboard + "/api/devkits": (200, {"devices": []}),
    }
    monkeypatch.setattr(neatops, "DEFAULT_ROOT", tmp_path)
    monkeypatch.setattr(neatops, "_is_headless", lambda: True)
    monkeypatch.setattr(neatops, "_json_request", lambda method, url, **kwargs: responses[url])
    monkeypatch.setattr(neatops.time, "sleep", lambda seconds: None)
    return responses


def test_devices_json_device_login_leaves_only_json_on_stdout(device_login):
    result = invoke_main(["cloudex", "devices", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"devices": []}
    assert "https://ops.neat.sima.ai/?user_code=ABCD-EFGH#cli-login" in result.stderr
    assert "shows this code: ABCD-EFGH" in result.stderr
    assert "expires in 10 minutes" in result.stderr
    assert "as dev@example.com" in result.stderr
    assert "private" not in result.stdout + result.stderr


@pytest.mark.parametrize("arguments", [["login"], ["login", "--device-code"]])
def test_login_prints_the_code_on_stderr_and_names_the_account(device_login, tmp_path, arguments):
    result = invoke_main(["cloudex"] + arguments)
    assert result.exit_code == 0, result.output
    assert "ABCD-EFGH" in result.stderr and "ABCD-EFGH" not in result.stdout
    assert "Signed in to NeatOps (production) as dev@example.com" in result.stdout
    assert "private" not in result.stdout + result.stderr
    assert (tmp_path / "neatops-production.json").exists()


@pytest.mark.parametrize("environment,email,hint", [
    ("production", "dev@example.com", "Not you? Run sima-cli -i cloudex logout.\n"),
    ("staging", "dev@example.com", "Not you? Run sima-cli -i cloudex logout --environment staging.\n"),
    ("production", None, None),
])
def test_login_says_how_to_leave_an_account_it_names(capsys, environment, email, hint):
    commands._neatops_login(Mock(environment=environment, login=Mock(return_value=email)))
    output = capsys.readouterr().out
    assert "Signed in to NeatOps ({})".format(environment) in output
    assert output.endswith(hint) if hint else "Not you?" not in output


def test_forced_device_code_needs_server_support(device_login):
    del device_login["https://ops.neat.sima.ai/cli-config.json"][1]["auth"]["deviceLogin"]
    result = invoke_main(["cloudex", "login", "--device-code"])
    assert result.exit_code == 1
    assert "does not support device-code sign-in yet" in result.stderr


def test_device_code_without_internal_is_refused_before_any_sign_in(monkeypatch):
    portal = Mock()
    monkeypatch.setattr("sima_cli.auth.devportal.login_external", portal)
    result = CliRunner().invoke(commands.cloudex_group, ["login", "--device-code"], env={"SIMA_CLI_INTERNAL": "0"})
    assert result.exit_code == 2
    assert "requires -i" in result.stderr and "Developer Portal" in result.stderr
    portal.assert_not_called()


def test_interrupted_device_login_exits_cleanly_and_saves_nothing(device_login, monkeypatch, tmp_path):
    from sima_cli.cloudex import neatops

    monkeypatch.setattr(neatops.time, "sleep", Mock(side_effect=KeyboardInterrupt))
    result = invoke_main(["cloudex", "devices", "--json"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.stdout == "" and "Aborted!" in result.stderr
    assert not (tmp_path / "neatops-production.json").exists()
