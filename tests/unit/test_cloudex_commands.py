import base64
import json
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

from sima_cli.cli import main
from sima_cli.cloudex import commands


@pytest.fixture(autouse=True)
def _authorize_cloudex(monkeypatch):
    authorize = Mock()
    monkeypatch.setattr(commands, "authorize_admin", authorize)
    return authorize


def _session(session_id, device):
    return {
        "session_id": session_id,
        "allocation_id": "a" * 32,
        "device": device,
        "target": "10.252.1.2",
        "ice_path": "direct",
        "expires_at": 2_000_000_000,
    }


def invoke_main(arguments, **kwargs):
    with patch("sima_cli.cli._initialize_main_context"):
        return CliRunner().invoke(main, ["-i"] + arguments, **kwargs)


def test_cloudex_is_listed_in_root_help_without_its_internal_commands():
    root = invoke_main(["--help"])
    direct = CliRunner().invoke(commands.cloudex_group, ["--help"], env={"SIMA_CLI_INTERNAL": "0"})

    assert root.exit_code == 0
    assert "cloudex" in root.output
    assert direct.exit_code == 0
    assert "connect" in direct.output
    assert "disconnect" in direct.output
    assert "list" in direct.output
    assert "update" in direct.output
    # The NeatOps lease commands stay internal; -i keeps them usable.
    for internal in ("devices", "request", "release"):
        assert internal not in direct.output
    assert invoke_main(["cloudex", "devices", "--help"]).exit_code == 0


@pytest.mark.parametrize("arguments,environment", [
    (["-i", "cloudex", "--help"], {"SIMA_CLI_INTERNAL": "0"}),
    (["cloudex", "-i", "--help"], {"SIMA_CLI_INTERNAL": "0"}),
    (["cloudex", "--help"], {"SIMA_CLI_INTERNAL": "1"}),
])
def test_internal_help_still_lists_the_neatops_lease_commands(arguments, environment):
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


def test_list_tells_how_to_remove_expired_records(monkeypatch):
    result = _list(monkeypatch, [
        _disconnected(commands.LEASE_EXPIRED),
        {"connected": True, "status": "connected", "reason": commands.LEASE_EXPIRED, "path": "direct"},
        _disconnected("tunnel stopped"),
    ])

    assert result.exit_code == 0, result.output
    assert "● connected" in result.output
    assert result.output.count("lease expired") == 2
    assert result.output.count("Run sima-cli cloudex disconnect to remove expired records.") == 1


def test_expiry_text_marks_expired_sessions():
    assert commands._expiry_text(2_000_000_000, now=2_000_000_125) == (
        "expired 2m ago\n2033-05-18 03:33 UTC"
    )


def test_list_benchmark_reports_both_directions_and_leaves_failed_tunnel_connected(monkeypatch):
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
