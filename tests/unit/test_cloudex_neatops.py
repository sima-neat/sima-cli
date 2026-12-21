import hashlib
import base64
import json
import os
import threading
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import click
import pytest
import requests
from sima_cli.utils import tls
from click.testing import CliRunner

from sima_cli.cloudex import neatops, commands
from sima_cli.cloudex.client import CloudExError


@pytest.fixture
def api(tmp_path):
    client = neatops.NeatOps("staging", root=tmp_path)
    client.config = {"apiBase": client.dashboard + "/api", "auth": {
        "enabled": True, "domain": "https://login.example.com", "clientId": "sso-client",
        "redirectUri": neatops.REDIRECT_URI, "identityProvider": "Workspace"}}
    return client


def tokens(**kwargs):
    return {"access_token": "private-access", "refresh_token": "private-refresh", "expires_in": 3600, **kwargs}


def test_browser_login_uses_pkce_and_rejects_wrong_state(api, monkeypatch):
    callbacks, urls, workers = [], [], []
    def browser(url):
        urls.append(url)
        params = parse_qs(urlsplit(url).query)
        def respond():
            for state in ("wrong-state", params["state"][0]):
                callbacks.append(requests.get(neatops.REDIRECT_URI,
                    params={"state": state, "code": "private-code"}, timeout=5).status_code)
        worker = threading.Thread(target=respond)
        workers.append(worker)
        worker.start()
    monkeypatch.setattr(neatops.webbrowser, "open", browser)
    exchange = Mock(return_value=tokens())
    monkeypatch.setattr(api, "_exchange", exchange)
    announced = []
    api.login(announced.append)
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()
    assert callbacks == [400, 200]
    params = parse_qs(urlsplit(urls[0]).query)
    assert params["identity_provider"] == ["Workspace"]
    assert params["redirect_uri"] == [neatops.REDIRECT_URI]
    arguments = exchange.call_args.args[0]
    digest = hashlib.sha256(arguments["code_verifier"].encode()).digest()
    assert params["code_challenge"] == [base64.urlsafe_b64encode(digest).decode().rstrip("=")]
    assert arguments["code"] == "private-code"
    assert "private" not in announced[0]
    assert api.access_token() == "private-access"
    if os.name != "nt":
        assert api.path.stat().st_mode & 0o777 == 0o600


def test_login_timeout_saves_no_credentials(api, monkeypatch):
    monkeypatch.setattr(neatops.webbrowser, "open", lambda _: False)
    with pytest.raises(CloudExError, match="timed out"):
        api.login(lambda _: None, timeout=0)
    assert not api.path.exists()


def test_expired_access_refresh_preserves_refresh_token(api, monkeypatch):
    api._save(tokens(expires_in=1))
    exchange = Mock(return_value={"access_token": "new-access", "expires_in": 3600})
    monkeypatch.setattr(api, "_exchange", exchange)
    assert api.access_token() == "new-access"
    assert json.loads(api.path.read_text())["refresh_token"] == "private-refresh"
    exchange.assert_called_once_with({"grant_type": "refresh_token", "refresh_token": "private-refresh"})


def test_client_policy_change_requires_new_login(api, monkeypatch):
    api._save(tokens())
    api.config["auth"]["clientId"] = "new-sso-client"
    with pytest.raises(CloudExError, match="policy changed"):
        api.access_token()


def test_environment_credentials_are_separate(api):
    api._save(tokens())
    production = neatops.NeatOps(root=api.path.parent)
    assert api.path != production.path
    with pytest.raises(CloudExError, match="Sign in first"):
        production._read_session()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")
def test_shared_or_symlink_credentials_rejected(api):
    api._save(tokens())
    api.path.chmod(0o644)
    with pytest.raises(CloudExError, match="0600"):
        api.access_token()
    target = api.path.with_name("target.json")
    api.path.rename(target)
    api.path.symlink_to(target)
    with pytest.raises(CloudExError, match="Sign in first"):
        api.access_token()


def test_signed_api_request_does_not_follow_redirects(api, monkeypatch):
    api._save(tokens())
    response = Mock(status_code=200)
    response.json.return_value = {"devices": []}
    request = Mock(return_value=response)
    monkeypatch.setattr(tls, "request", request)
    assert api.call("GET", "/devkits") == {"devices": []}
    assert request.call_args.kwargs["allow_redirects"] is False
    assert request.call_args.kwargs["headers"] == {"Authorization": "Bearer private-access"}


@pytest.mark.parametrize("status", [302, 401, 403, 409, 500])
def test_api_errors_never_expose_response_secrets(api, monkeypatch, status):
    api._save(tokens())
    monkeypatch.setattr(neatops, "_json_request", lambda *a, **k: (status, {"message": "private-secret"}))
    with pytest.raises(CloudExError) as exc:
        api.call("GET", "/devkits")
    assert "private-secret" not in str(exc.value)


def test_config_rejects_cross_origin_api(api, monkeypatch):
    config = {**api.config, "apiBase": "https://attacker.example/api"}
    api.config = None
    monkeypatch.setattr(neatops, "_json_request", lambda *a, **k: (200, config))
    with pytest.raises(CloudExError, match="configuration"):
        api.configuration()


def test_logout_revokes_refresh_and_removes_credentials(api, monkeypatch):
    api._save(tokens())
    request = Mock(return_value=(200, {}))
    monkeypatch.setattr(neatops, "_json_request", request)
    api.logout()
    assert not api.path.exists()
    assert request.call_args.args[1].endswith("/oauth2/revoke")
    assert request.call_args.kwargs["data"]["token"] == "private-refresh"


def test_failed_revocation_retains_credentials_for_retry(api, monkeypatch):
    api._save(tokens())
    monkeypatch.setattr(neatops, "_json_request", lambda *a, **k: (500, {}))
    with pytest.raises(CloudExError, match="revocation"):
        api.logout()
    assert api.path.exists()


DEVICE = {"name": "ll2", "id": "device-id", "cluster_id": "appliance-id", "available": True}
AID = "a" * 32
PROFILE = {"environment": "staging", "api_url": "https://p2p.example.com", "requester": "user",
           "allocation_id": AID, "allocation_secret": "s" * 48}


@pytest.fixture
def command_api(monkeypatch):
    api = Mock()
    def call(method, path, data=None):
        if path == "/users/me/entitlement":
            return {"entitlement": {"max_active_leases": 1, "max_lease_duration_seconds": 14400}}
        if path == "/devkits":
            return {"devices": [DEVICE], "allocations": []}
        return {"session_id": AID}
    api.call.side_effect = call
    monkeypatch.setattr(commands, "NeatOps", Mock(return_value=api))
    monkeypatch.setattr(commands, "_authorize_supported_host", Mock())
    return api


def test_request_selects_device_allocates_then_connects(command_api, monkeypatch):
    monkeypatch.setattr(commands.uuid, "uuid4", lambda: Mock(hex=AID))
    profile = Mock(return_value=PROFILE)
    connect = Mock()
    monkeypatch.setattr(commands, "_allocation_profile", profile)
    monkeypatch.setattr(commands, "_connect_profile", connect)
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "request", "--duration", "4h", "--environment", "staging"], input="1\n")
    assert result.exit_code == 0, result.output
    command_api.call.assert_any_call("POST", "/devkits/allocations", {"request_id": AID,
        "cluster_id": "appliance-id", "target_id": "device-id", "duration_seconds": 14400})
    profile.assert_called_once_with(command_api, AID)
    connect.assert_called_once_with(PROFILE, verbose=False, diagnostics_api=command_api, announce_authorization=False)
    assert "allocation_secret" not in result.output


def test_request_announces_tunnel_authorization_once_before_the_first_sudo_prompt(command_api, monkeypatch):
    monkeypatch.setattr(commands.uuid, "uuid4", lambda: Mock(hex=AID))
    monkeypatch.setattr(commands, "_allocation_profile", lambda *a: PROFILE)
    monkeypatch.setattr(commands, "_store", Mock())
    monkeypatch.setattr(commands, "connect", Mock(return_value={
        "session_id": "b" * 32, "device": "ll2", "target": "10.252.1.2", "ice_path": "direct",
    }))
    events = []
    print_line = commands.console.print

    def record_print(*args, **kwargs):
        if args and "Authorizing encrypted tunnel access" in str(args[0]):
            events.append("announce")
        print_line(*args, **kwargs)

    monkeypatch.setattr(commands.console, "print", record_print)
    commands._authorize_supported_host.side_effect = lambda: events.append("sudo")
    api_call = command_api.call.side_effect

    def record_call(method, path, data=None):
        if method == "POST":
            events.append("reserve")
        return api_call(method, path, data)

    command_api.call.side_effect = record_call

    result = CliRunner().invoke(commands.cloudex_group, ["-i", "request", "--device", "device-id"])

    assert result.exit_code == 0, result.output
    # The second check only renews sudo's cache before the forwarder starts.
    assert events == ["announce", "sudo", "reserve", "sudo"]
    assert result.output.count("Authorizing encrypted tunnel access") == 1


def test_request_rejects_duration_before_allocating(command_api):
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "request", "--duration", "7d"])
    assert result.exit_code != 0
    assert "lease limit" in result.output
    assert command_api.call.call_count == 1


def test_failed_connection_displays_resume_and_release(command_api, monkeypatch):
    monkeypatch.setattr(commands.uuid, "uuid4", lambda: Mock(hex=AID))
    monkeypatch.setattr(commands, "_allocation_profile", lambda *a: PROFILE)
    monkeypatch.setattr(commands, "_connect_profile", Mock(side_effect=CloudExError("Tunnel failed")))
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "request", "--device", "device-id", "--environment", "staging"])
    assert result.exit_code != 0
    assert "cloudex connect --allocation " + AID in result.output
    assert "cloudex release " + AID in result.output
    assert "--environment staging" in result.output
    assert not any(c.args[0] == "DELETE" for c in command_api.call.call_args_list)


def test_waits_for_ready_before_fetching_profile(monkeypatch):
    api = Mock()
    api.call.side_effect = [
        {"allocations": [{"session_id": AID, "status": "reserving"}]},
        {"allocations": [{"session_id": AID, "status": "ready"}]}, PROFILE]
    monkeypatch.setattr(commands.time, "sleep", lambda _: None)
    assert commands._allocation_profile(api, AID) == PROFILE
    assert api.call.call_args.args == ("POST", "/devkits/allocations/" + AID + "/profile", {})


def test_preparation_timeout_retains_allocation():
    api = Mock()
    api.call.return_value = {"allocations": [{"session_id": AID, "status": "reserving"}]}
    with pytest.raises(CloudExError, match="retained"):
        commands._allocation_profile(api, AID, timeout=0)
    api.call.assert_called_once_with("GET", "/devkits")


def test_connect_allocation_skips_manual_key_prompt(command_api, monkeypatch):
    monkeypatch.setattr(commands, "_allocation_profile", Mock(return_value=PROFILE))
    connect = Mock()
    monkeypatch.setattr(commands, "_connect_profile", connect)
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "connect", "--allocation", AID])
    assert result.exit_code == 0, result.output
    connect.assert_called_once_with(PROFILE, verbose=False, attempts=None, transport="auto", diagnostics_api=command_api)


def test_release_disconnects_only_matching_local_allocation(command_api, monkeypatch):
    sessions = [{"allocation_id": AID}, {"allocation_id": "b" * 32}]
    store = Mock()
    store.list.return_value = sessions
    monkeypatch.setattr(commands, "_store", lambda: store)
    disconnect = Mock()
    monkeypatch.setattr(commands, "disconnect_session", disconnect)
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "release", AID])
    assert result.exit_code == 0, result.output
    assert disconnect.call_count == 1
    assert disconnect.call_args.args[0] == sessions[0]
    command_api.call.assert_called_once_with("DELETE", "/devkits/allocations/" + AID)


def test_release_authorizes_active_tunnel_before_progress_and_releases_after_disconnect(command_api, monkeypatch):
    session = {"allocation_id": AID, "forwarder_pid": 123}
    store = Mock()
    store.list.return_value = [session]
    monkeypatch.setattr(commands, "_store", lambda: store)
    monkeypatch.setattr(commands, "disconnect_requires_admin", lambda _: True)
    events = []
    commands._authorize_supported_host.side_effect = lambda: events.append("sudo")

    class TrackingProgress(commands.StageProgress):
        def __enter__(self):
            events.append("progress")
            return super().__enter__()

    monkeypatch.setattr(commands, "StageProgress", TrackingProgress)
    disconnect = Mock(side_effect=lambda *args, **kwargs: events.append("disconnect"))
    monkeypatch.setattr(commands, "disconnect_session", disconnect)
    command_api.call.side_effect = lambda *_: events.append("release")

    result = CliRunner().invoke(commands.cloudex_group, ["-i", "release", AID])

    assert result.exit_code == 0, result.output
    assert events == ["sudo", "progress", "disconnect", "release"]
    assert disconnect.call_args.kwargs == {"authorize": False}
    assert "Authorizing local tunnel cleanup" in result.output


@pytest.mark.parametrize("sudo_denied", [True, False])
def test_release_keeps_lease_if_local_tunnel_is_still_running(command_api, monkeypatch, sudo_denied):
    store = Mock()
    store.list.return_value = [{"allocation_id": AID, "forwarder_pid": 123}]
    monkeypatch.setattr(commands, "_store", lambda: store)
    monkeypatch.setattr(commands, "disconnect_requires_admin", lambda _: True)
    if sudo_denied:
        commands._authorize_supported_host.side_effect = CloudExError("administrator authorization was not granted")
    disconnect = Mock(side_effect=CloudExError("local tunnel cleanup is still pending"))
    monkeypatch.setattr(commands, "disconnect_session", disconnect)

    result = CliRunner().invoke(commands.cloudex_group, ["-i", "release", AID])

    assert result.exit_code != 0
    assert "Lease release skipped because its local CloudEx tunnel is still running." in result.output
    assert disconnect.call_count == (0 if sudo_denied else 1)
    command_api.call.assert_not_called()


def test_release_without_id_releases_only_the_selected_allocation(command_api, monkeypatch):
    other_id = "b" * 32
    first = {"session_id": AID, "cluster_id": DEVICE["cluster_id"], "target_id": DEVICE["id"], "status": "active"}
    second = {"session_id": other_id, "cluster_id": "removed-appliance", "target_id": "offline-kit", "status": "ready"}
    command_api.call.side_effect = [{"devices": [DEVICE], "allocations": [first, second]}, {}]
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)
    checkbox = Mock()
    checkbox.return_value.execute.return_value = [other_id]
    monkeypatch.setattr("InquirerPy.inquirer.checkbox", checkbox)
    store = Mock()
    store.list.return_value = [{"allocation_id": AID}, {"allocation_id": other_id}]
    monkeypatch.setattr(commands, "_store", lambda: store)
    disconnect = Mock()
    monkeypatch.setattr(commands, "disconnect_session", disconnect)

    result = CliRunner().invoke(commands.cloudex_group, ["-i", "release", "--environment", "staging"])

    assert result.exit_code == 0, result.output
    choices = checkbox.call_args.kwargs["choices"]
    assert [choice["value"] for choice in choices] == [AID, other_id]
    assert DEVICE["name"] in choices[0]["name"]
    assert "offline-kit" in choices[1]["name"]
    assert [c.args for c in command_api.call.call_args_list] == [
        ("GET", "/devkits"), ("DELETE", "/devkits/allocations/" + other_id),
    ]
    disconnect.assert_called_once()
    assert disconnect.call_args.args[0] == {"allocation_id": other_id}


@pytest.mark.parametrize("has_allocation", [False, True])
def test_release_without_selection_does_not_delete(command_api, monkeypatch, has_allocation):
    allocation = {"session_id": AID, "cluster_id": DEVICE["cluster_id"], "target_id": DEVICE["id"], "status": "active"}
    command_api.call.side_effect = [{"devices": [DEVICE], "allocations": [allocation] if has_allocation else []}]
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)
    checkbox = Mock()
    checkbox.return_value.execute.return_value = []
    monkeypatch.setattr("InquirerPy.inquirer.checkbox", checkbox)
    store = Mock()
    monkeypatch.setattr(commands, "_store", store)

    result = CliRunner().invoke(commands.cloudex_group, ["-i", "release"])

    assert result.exit_code == 0, result.output
    if has_allocation:
        assert "No CloudEx allocations selected" in result.output
        assert checkbox.call_args.kwargs["mandatory"] is False
    else:
        assert "no CloudEx allocations" in result.output
        checkbox.assert_not_called()
    command_api.call.assert_called_once_with("GET", "/devkits")
    store.assert_not_called()


def test_release_checklist_continues_after_a_selected_lease_fails(command_api, monkeypatch):
    other_id = "b" * 32
    allocations = [{"session_id": aid, "cluster_id": "appliance", "target_id": aid[:8], "status": "active"}
                   for aid in (AID, other_id, "c" * 32)]
    command_api.call.side_effect = [{"allocations": allocations}, CloudExError("Unavailable"), {}]
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)
    monkeypatch.setattr(commands, "_store", lambda: Mock(list=Mock(return_value=[])))
    checkbox = Mock()
    checkbox.return_value.execute.return_value = [AID, other_id]
    monkeypatch.setattr("InquirerPy.inquirer.checkbox", checkbox)

    result = CliRunner().invoke(commands.cloudex_group, ["-i", "release"])

    assert result.exit_code != 0
    assert "{}: Lease release failed: Unavailable".format(AID) in result.output
    assert "Lease released;" in result.output
    assert [c.args for c in command_api.call.call_args_list] == [
        ("GET", "/devkits"), ("DELETE", "/devkits/allocations/" + AID),
        ("DELETE", "/devkits/allocations/" + other_id),
    ]


def test_release_without_id_requires_a_terminal(command_api):
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "release"])

    assert result.exit_code == 2
    assert "Provide an allocation ID" in result.output
    command_api.call.assert_not_called()


def test_cancelled_browser_login_keeps_previous_credentials(api, monkeypatch):
    api._save(tokens())
    before = api.path.read_bytes()
    workers = []
    def browser(url):
        state = parse_qs(urlsplit(url).query)["state"][0]
        worker = threading.Thread(target=lambda: requests.get(neatops.REDIRECT_URI,
            params={"state": state, "error": "access_denied", "error_description": "private-detail"}, timeout=5))
        workers.append(worker)
        worker.start()
    monkeypatch.setattr(neatops.webbrowser, "open", browser)
    with pytest.raises(CloudExError, match="cancelled or rejected"):
        api.login(lambda _: None)
    for worker in workers:
        worker.join(5)
    assert api.path.read_bytes() == before


def test_no_available_devices_never_allocates(command_api):
    command_api.call.side_effect = [
        {"entitlement": {"max_active_leases": 1, "max_lease_duration_seconds": 3600}},
        {"devices": [{**DEVICE, "available": False}], "allocations": []}]
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "request", "--device", "device-id"])
    assert result.exit_code != 0
    assert "No matching devices" in result.output
    assert command_api.call.call_count == 2


def test_ambiguous_request_failure_is_not_retried(command_api, monkeypatch):
    call = command_api.call.side_effect
    def fail_request(method, path, data=None):
        if method == "POST":
            raise CloudExError("NeatOps is unavailable")
        return call(method, path, data)
    command_api.call.side_effect = fail_request
    monkeypatch.setattr(commands.uuid, "uuid4", lambda: Mock(hex=AID))
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "request", "--device", "device-id"])
    assert result.exit_code != 0
    assert AID in result.output
    assert sum(c.args[0] == "POST" for c in command_api.call.call_args_list) == 1


def test_existing_lease_limit_does_not_request_another_device(command_api):
    command_api.call.side_effect = [
        {"entitlement": {"max_active_leases": 1, "max_lease_duration_seconds": 3600}},
        {"devices": [DEVICE], "allocations": [{"session_id": AID}]}]
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "request", "--device", "device-id"])
    assert result.exit_code != 0
    assert "lease limit is reached" in result.output
    assert command_api.call.call_count == 2


def test_root_cloudex_login_bypasses_developer_portal_initialization(monkeypatch):
    import sima_cli.cli as cli
    initialize = Mock(side_effect=AssertionError("Unexpected portal initialization"))
    monkeypatch.setattr(cli, "_initialize_main_context", initialize)
    login = Mock()
    monkeypatch.setattr(commands, "_neatops_login", login)
    result = CliRunner().invoke(cli.main, ["cloudex", "login"], env={"SIMA_CLI_INTERNAL": "1"})
    assert result.exit_code == 0, result.output
    initialize.assert_not_called()
    login.assert_called_once()


@pytest.mark.parametrize("cleanup_error", ["tunnel API unavailable", "remote tunnel cleanup is still pending"])
@pytest.mark.parametrize("lease_release_fails", [False, True])
def test_release_attempts_lease_delete_after_cleanup_failure(
    command_api, monkeypatch, tmp_path, cleanup_error, lease_release_fails
):
    from sima_cli.cloudex.client import SessionStore

    store = SessionStore(tmp_path)
    session = {"session_id": "b" * 32, "allocation_id": AID, "target": "10.252.1.2"}
    store.write(session)
    monkeypatch.setattr(commands, "_store", lambda: store)
    monkeypatch.setattr(commands, "disconnect_session", Mock(side_effect=CloudExError(cleanup_error)))
    if lease_release_fails:
        command_api.call.side_effect = CloudExError("NeatOps unavailable")

    result = CliRunner().invoke(commands.cloudex_group, ["-i", "release", AID, "--environment", "staging"])

    assert result.exit_code != 0
    command_api.call.assert_called_once_with("DELETE", "/devkits/allocations/" + AID)
    assert cleanup_error in result.output
    assert "Local retry state retained" in result.output
    assert "cloudex disconnect" in result.output
    assert store.list() == [session]
    if lease_release_fails:
        assert "Lease release failed: NeatOps unavailable" in result.output
        assert "Lease released;" not in result.output
    else:
        assert "Lease released;" in result.output


def test_release_continues_other_tunnel_cleanup_after_one_failure(command_api, monkeypatch):
    sessions = [{"allocation_id": AID, "session_id": "b" * 32},
                {"allocation_id": AID, "session_id": "c" * 32}]
    store = Mock()
    store.list.return_value = sessions
    monkeypatch.setattr(commands, "_store", lambda: store)
    disconnect = Mock(side_effect=[CloudExError("offline"), "disconnected"])
    monkeypatch.setattr(commands, "disconnect_session", disconnect)

    result = CliRunner().invoke(commands.cloudex_group, ["-i", "release", AID])

    assert result.exit_code != 0
    assert disconnect.call_count == 2
    assert [call.args[0] for call in disconnect.call_args_list] == sessions
    command_api.call.assert_called_once_with("DELETE", "/devkits/allocations/" + AID)


@pytest.fixture
def auto_login(api):
    callback = Mock(side_effect=lambda client: client._save(tokens(access_token="new-access")))
    api.on_login_required = callback
    return callback


@pytest.mark.parametrize("session_state", ["missing", "expired", "refresh-rejected", "policy-changed", "malformed"])
def test_api_automatically_signs_in_and_continues_original_request(api, auto_login, monkeypatch, session_state):
    if session_state in {"expired", "refresh-rejected"}:
        api._save(tokens(expires_in=1, refresh_token=None if session_state == "expired" else "old-refresh"))
    elif session_state == "policy-changed":
        api._save(tokens())
        api.config["auth"]["clientId"] = "updated-sso-client"
    elif session_state == "malformed":
        api.path.write_text("{broken-json")
        api.path.chmod(0o600)
    def request(method, url, **kwargs):
        if url.endswith("/oauth2/token"):
            return 400, {"error": "invalid_grant"}
        return 200, {"session_id": AID}
    request_mock = Mock(side_effect=request)
    monkeypatch.setattr(neatops, "_json_request", request_mock)
    data = {"request_id": AID, "target_id": "device-id"}

    assert api.call("POST", "/devkits/allocations", data) == {"session_id": AID}

    auto_login.assert_called_once_with(api)
    api_requests = [call for call in request_mock.call_args_list if call.args[1].endswith("/devkits/allocations")]
    assert len(api_requests) == 1
    assert api_requests[0].kwargs["json"] == data
    assert api_requests[0].kwargs["headers"] == {"Authorization": "Bearer new-access"}


def test_valid_session_does_not_start_browser_login(api, auto_login, monkeypatch):
    api._save(tokens())
    monkeypatch.setattr(neatops, "_json_request", Mock(return_value=(200, {"devices": []})))
    assert api.call("GET", "/devkits") == {"devices": []}
    auto_login.assert_not_called()


@pytest.mark.parametrize("status", [403, 409, 500])
def test_permissions_and_service_errors_do_not_start_login_or_retry(api, auto_login, monkeypatch, status):
    api._save(tokens())
    request = Mock(return_value=(status, {}))
    monkeypatch.setattr(neatops, "_json_request", request)
    with pytest.raises(CloudExError):
        api.call("POST", "/devkits/allocations", {"request_id": AID})
    auto_login.assert_not_called()
    assert request.call_count == 1


def test_refresh_service_failure_does_not_start_login(api, auto_login, monkeypatch):
    api._save(tokens(expires_in=1))
    monkeypatch.setattr(neatops, "_json_request", Mock(return_value=(503, {})))
    with pytest.raises(CloudExError):
        api.call("GET", "/devkits")
    auto_login.assert_not_called()


def test_authorizer_401_retries_same_request_once_after_browser_login(api, auto_login, monkeypatch):
    api._save(tokens())
    request = Mock(side_effect=[(401, {}), (200, {"session_id": AID})])
    monkeypatch.setattr(neatops, "_json_request", request)
    data = {"request_id": AID}
    assert api.call("POST", "/devkits/allocations", data) == {"session_id": AID}
    auto_login.assert_called_once_with(api)
    assert request.call_count == 2
    assert [call.kwargs["json"] for call in request.call_args_list] == [data, data]
    assert request.call_args.kwargs["headers"] == {"Authorization": "Bearer new-access"}


def test_rejected_new_login_does_not_loop(api, auto_login, monkeypatch):
    request = Mock(return_value=(401, {}))
    monkeypatch.setattr(neatops, "_json_request", request)
    with pytest.raises(CloudExError, match="access denied"):
        api.call("GET", "/devkits")
    auto_login.assert_called_once_with(api)
    assert request.call_count == 1


def test_cancelled_automatic_login_does_not_send_allocation_request(api, auto_login, monkeypatch):
    auto_login.side_effect = CloudExError("NeatOps sign-in was cancelled or rejected")
    request = Mock()
    monkeypatch.setattr(neatops, "_json_request", request)
    with pytest.raises(CloudExError, match="cancelled"):
        api.call("POST", "/devkits/allocations", {"request_id": AID})
    request.assert_not_called()
    auto_login.assert_called_once_with(api)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")
def test_insecure_credentials_do_not_trigger_automatic_login(api, auto_login):
    api._save(tokens())
    api.path.chmod(0o644)
    with pytest.raises(CloudExError, match="0600"):
        api.call("GET", "/devkits")
    auto_login.assert_not_called()


def test_command_api_enables_automatic_browser_login(monkeypatch):
    factory = Mock()
    monkeypatch.setattr(commands, "NeatOps", factory)
    with click.Context(commands.cloudex_group, obj={"internal": True}):
        assert commands._neatops_api("staging") == factory.return_value
    factory.assert_called_once_with("staging", on_login_required=commands._neatops_login)


@pytest.mark.parametrize("arguments", [
    ["connect", "--allocation", AID],
    ["request", "--device", "device-id"], ["request", "--duration", "4h"],
    ["request", "--cluster", "c"], ["request", "--verbose"],
    ["devices", "--json"], ["devices", "--available-only"],
])
def test_vulcan_lease_operations_require_internal_and_never_touch_vulcan(monkeypatch, arguments):
    api = Mock(side_effect=AssertionError("External command reached Vulcan"))
    store = Mock(side_effect=AssertionError("External command accessed internal sessions"))
    authorize = Mock(side_effect=AssertionError("External command requested administrator access"))
    monkeypatch.setattr(commands, "NeatOps", api)
    monkeypatch.setattr(commands, "_store", store)
    monkeypatch.setattr(commands, "_authorize_supported_host", authorize)
    result = CliRunner().invoke(commands.cloudex_group, arguments, env={"SIMA_CLI_INTERNAL": "0"})
    assert result.exit_code != 0
    assert "requires -i" in result.output or "require -i" in result.output
    api.assert_not_called()
    store.assert_not_called()
    authorize.assert_not_called()


@pytest.mark.parametrize("arguments", [
    ["connect", "--key-stdin"], ["update"], ["list"], ["disconnect"],
])
def test_key_based_operations_run_without_internal_and_never_touch_vulcan(monkeypatch, arguments):
    """Arthas carries the key-based flow, so these must not ask for -i (#443)."""
    api = Mock(side_effect=AssertionError("External command reached Vulcan"))
    monkeypatch.setattr(commands, "NeatOps", api)
    monkeypatch.setattr(commands, "_store", Mock(return_value=Mock(list=Mock(return_value=[]))))
    monkeypatch.setattr(commands, "_authorize_supported_host", Mock())
    monkeypatch.setattr(commands, "decode_key", Mock(return_value={"profile": True}))
    monkeypatch.setattr(commands, "connect", Mock(return_value={
        "session_id": "b" * 32, "device": "ll2", "target": "10.252.1.2", "ice_path": "relay",
    }))
    monkeypatch.setattr(commands, "install_forwarder", Mock(return_value={
        "branch": "main", "version": "1.2.3", "path": "/tmp/forwarder",
    }))
    result = CliRunner().invoke(
        commands.cloudex_group, arguments, input="key\n", env={"SIMA_CLI_INTERNAL": "0"}
    )
    assert result.exit_code == 0, result.output
    assert "requires -i" not in result.output
    api.assert_not_called()


@pytest.mark.parametrize("arguments", [
    ["connect", "--environment", "staging"], ["login", "--environment", "staging"],
    ["logout", "--environment", "staging"], ["devices", "--environment", "staging"],
    ["release", "--environment", "staging"],
])
def test_external_environment_selects_arthas_and_never_vulcan(monkeypatch, arguments):
    """Without -i, --environment picks the Developer Portal and Arthas pair (#491)."""
    api = Mock(side_effect=AssertionError("External command reached Vulcan"))
    monkeypatch.setattr(commands, "NeatOps", api)
    monkeypatch.delenv("USE_STAGING_DEV_PORTAL", raising=False)
    seen = []

    def stop(*_args, **_kwargs):
        from sima_cli.auth import devportal
        seen.append((os.environ.get("USE_STAGING_DEV_PORTAL"), devportal.DEV_PORTAL))
        raise CloudExError("stopped here")

    monkeypatch.setattr(commands, "_arthas_api", stop)
    monkeypatch.setattr("sima_cli.auth.devportal.login_external", stop)
    monkeypatch.setattr("sima_cli.auth.auth0.clear_external_login_state", stop)
    CliRunner().invoke(commands.cloudex_group, arguments, env={"SIMA_CLI_INTERNAL": "0"})
    assert seen == [("true", "https://community-dev.sima.ai")]
    api.assert_not_called()


def test_external_cloudex_login_uses_developer_portal_only(monkeypatch):
    portal_login = Mock(return_value=object())
    vulcan_login = Mock()
    monkeypatch.setattr("sima_cli.auth.devportal.login_external", portal_login)
    monkeypatch.setattr(commands, "NeatOps", vulcan_login)
    result = CliRunner().invoke(commands.cloudex_group, ["login"], env={"SIMA_CLI_INTERNAL": "0"})
    assert result.exit_code == 0, result.output
    portal_login.assert_called_once_with(force=False, loginDocker=False, validateDocs=True)
    vulcan_login.assert_not_called()
    assert "Developer Portal" in result.output


def _portal_whose_docs_check_fails(monkeypatch):
    """Stored tokens are there; the docs portal's session check cannot be reached."""
    from sima_cli.auth import devportal
    docs = Mock(side_effect=requests.ConnectionError(
        "HTTPSConnectionPool(host='docs-dev.sima.ai', port=443): NameResolutionError"))
    monkeypatch.setattr(devportal.requests.Session, "get", docs)
    stored = Mock(return_value={"access_token": "docs-token", "refresh_token": "refresh"})
    monkeypatch.setattr(devportal, "get_or_refresh_tokens", stored)
    monkeypatch.setattr(devportal, "access_token_has_doc_access", Mock(return_value=True))
    monkeypatch.setattr(commands, "NeatOps", Mock(side_effect=AssertionError("Vulcan")))
    return docs, stored


@pytest.mark.parametrize("arguments,environment", [
    (["login", "--environment", "staging"], {}),
    (["login"], {"USE_STAGING_DEV_PORTAL": "1"}),
    (["login", "--environment", "staging"], {"USE_STAGING_DEV_PORTAL": "true"}),
])
def test_staging_cloudex_login_does_not_ask_the_docs_portal(monkeypatch, arguments, environment):
    """On staging, signed in is signed in: the docs portal's check is not Arthas's business.

    docs-dev.sima.ai was shut down after the Coalition security review and has no
    DNS record, and that check used to turn a sign-in that had already stored
    fresh tokens into "sign-in was not completed".
    """
    docs, stored = _portal_whose_docs_check_fails(monkeypatch)

    result = CliRunner().invoke(commands.cloudex_group, arguments,
                                env={"SIMA_CLI_INTERNAL": "0", **environment})

    assert result.exit_code == 0, result.output
    assert "Signed in to the Developer Portal" in result.output
    assert "Error validating session" not in result.output
    stored.assert_called_once_with(force=False)
    docs.assert_not_called()


@pytest.mark.parametrize("arguments", [["login", "--environment", "production"], ["login"]])
def test_production_cloudex_login_still_asks_the_docs_portal(monkeypatch, arguments):
    """Production keeps the docs check: docs.sima.ai is up, and only staging was agreed."""
    from sima_cli.auth import devportal
    docs, _stored = _portal_whose_docs_check_fails(monkeypatch)

    result = CliRunner().invoke(commands.cloudex_group, arguments, env={"SIMA_CLI_INTERNAL": "0"})

    assert result.exit_code != 0
    assert "sign-in was not completed" in result.output
    assert [call.args[0] for call in docs.call_args_list] == [devportal.DUMMY_CHECK_URL] * 2
    assert devportal.DUMMY_CHECK_URL == "https://docs.sima.ai/pkg_downloads/validation"


def test_external_cloudex_logout_preserves_vulcan_credentials(monkeypatch):
    clear_portal = Mock()
    vulcan_api = Mock()
    monkeypatch.setattr("sima_cli.auth.auth0.clear_external_login_state", clear_portal)
    monkeypatch.setattr(commands, "NeatOps", vulcan_api)
    result = CliRunner().invoke(commands.cloudex_group, ["logout"], env={"SIMA_CLI_INTERNAL": "0"})
    assert result.exit_code == 0, result.output
    clear_portal.assert_called_once_with()
    vulcan_api.assert_not_called()


@pytest.mark.parametrize("arguments,environment", [
    (["-i", "cloudex", "login"], {"SIMA_CLI_INTERNAL": "0"}),
    (["cloudex", "-i", "login"], {"SIMA_CLI_INTERNAL": "0"}),
    (["cloudex", "login"], {"SIMA_CLI_INTERNAL": "1"}),
])
def test_internal_cloudex_login_selects_vulcan_production(monkeypatch, arguments, environment):
    from sima_cli.cli import main
    factory = Mock()
    portal_login = Mock()
    login = Mock()
    monkeypatch.setattr(commands, "NeatOps", factory)
    monkeypatch.setattr(commands, "_neatops_login", login)
    monkeypatch.setattr("sima_cli.auth.devportal.login_external", portal_login)
    result = CliRunner().invoke(main, arguments, env=environment)
    assert result.exit_code == 0, result.output
    factory.assert_called_once_with("production")
    login.assert_called_once_with(factory.return_value, device_code=False)
    portal_login.assert_not_called()


def test_internal_staging_is_explicit_and_separate(monkeypatch):
    factory = Mock()
    monkeypatch.setattr(commands, "NeatOps", factory)
    monkeypatch.setattr(commands, "_neatops_login", Mock())
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "login", "--environment", "staging"])
    assert result.exit_code == 0, result.output
    factory.assert_called_once_with("staging")


def test_external_cloudex_help_remains_available():
    result = CliRunner().invoke(commands.cloudex_group, ["request", "--help"], env={"SIMA_CLI_INTERNAL": "0"})
    assert result.exit_code == 0, result.output
    assert "--duration" in result.output


def test_external_production_contradicting_the_staging_variable_is_refused(monkeypatch):
    factory = Mock()
    portal_login = Mock()
    monkeypatch.setattr(commands, "NeatOps", factory)
    monkeypatch.setattr("sima_cli.auth.devportal.login_external", portal_login)
    result = CliRunner().invoke(commands.cloudex_group, ["login", "--environment", "production"],
                                env={"SIMA_CLI_INTERNAL": "0", "USE_STAGING_DEV_PORTAL": "true"})
    assert result.exit_code != 0
    assert "contradicts USE_STAGING_DEV_PORTAL" in result.output
    factory.assert_not_called()
    portal_login.assert_not_called()


def test_external_staging_variable_alone_still_selects_staging(monkeypatch):
    portal_login = Mock(return_value=object())
    monkeypatch.setattr("sima_cli.auth.devportal.login_external", portal_login)
    result = CliRunner().invoke(commands.cloudex_group, ["login", "--environment", "staging"],
                                env={"SIMA_CLI_INTERNAL": "0", "USE_STAGING_DEV_PORTAL": "1"})
    assert result.exit_code == 0, result.output
    portal_login.assert_called_once_with(force=False, loginDocker=False, validateDocs=False)


def test_internal_logout_preserves_developer_portal_credentials(monkeypatch):
    factory = Mock()
    clear_portal = Mock()
    monkeypatch.setattr(commands, "NeatOps", factory)
    monkeypatch.setattr("sima_cli.auth.auth0.clear_external_login_state", clear_portal)
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "logout"])
    assert result.exit_code == 0, result.output
    factory.assert_called_once_with("production")
    factory.return_value.logout.assert_called_once_with()
    clear_portal.assert_not_called()


def test_root_external_login_uses_portal_without_internal_initialization(monkeypatch):
    import sima_cli.cli as cli
    initialize = Mock(side_effect=AssertionError("Unexpected root initialization"))
    portal_login = Mock(return_value=object())
    vulcan_api = Mock()
    monkeypatch.setattr(cli, "_initialize_main_context", initialize)
    monkeypatch.setattr("sima_cli.auth.devportal.login_external", portal_login)
    monkeypatch.setattr(commands, "NeatOps", vulcan_api)
    result = CliRunner().invoke(cli.main, ["cloudex", "login"], env={"SIMA_CLI_INTERNAL": "0"})
    assert result.exit_code == 0, result.output
    initialize.assert_not_called()
    portal_login.assert_called_once_with(force=False, loginDocker=False, validateDocs=True)
    vulcan_api.assert_not_called()



@pytest.mark.parametrize("reason,timing", [("failed", None), ("direct", {"setup_ms": 1420})])
@pytest.mark.parametrize("client_info", [None, {"host_os": "Linux (Ubuntu)", "host_os_version": "24.04", "host_arch": "x86_64", "sima_cli_version": "2.1.24"}])
def test_diagnostics_report_uses_cached_neatops_token_without_reauthentication(api, monkeypatch, reason, timing, client_info):
    api._save(tokens())
    request = Mock(return_value=(202, {"status": "accepted"}))
    monkeypatch.setattr(neatops, "_json_request", request)
    allocation, session = "a" * 32, "b" * 32
    stages = ["ICE connection state Failed"] if reason == "failed" else ["WireGuard handshake confirmed"]
    api.report_cloudex_diagnostics(allocation, session, reason, stages, timing=timing, client=client_info)
    expected = {"session_id": session, "reason": reason, "stages": stages}
    if client_info:
        expected["client"] = client_info
    if timing:
        expected["timing"] = timing
    request.assert_called_once_with(
        "POST", api.config["apiBase"] + f"/devkits/allocations/{allocation}/diagnostics",
        timeout=3, headers={"Authorization": "Bearer private-access"},
        json=expected,
    )



def test_allocation_profile_carries_device_id_and_location(monkeypatch):
    api = Mock()
    api.call.side_effect = [
        {"allocations": [{"session_id": AID, "status": "ready", "cluster_id": "lab",
                          "target_id": "modalix-actual-123"}],
         "devices": [{"cluster_id": "lab", "id": "modalix-actual-123", "geo": "Toronto"}]},
        dict(PROFILE),
    ]
    profile = commands._allocation_profile(api, AID)
    assert profile["device_id"] == "modalix-actual-123"
    assert profile["location"] == "Toronto"



def test_existing_internal_sessions_get_inventory_location_without_reconnect(monkeypatch):
    sessions = [{"environment": "vulcan-production", "allocation_id": AID,
                 "device_id": "board-123"},
                {"environment": "vulcan-production", "allocation_id": AID}]
    api = Mock()
    api.call.return_value = {
        "allocations": [{"session_id": AID, "cluster_id": "lab", "target_id": "board-123"}],
        "devices": [{"id": "board-123", "cluster_id": "lab", "geo": "Toronto"},
                    {"id": "board-123", "cluster_id": "other-lab", "geo": "Wrong location"}],
    }
    factory = Mock(return_value=api)
    monkeypatch.setattr(commands, "NeatOps", factory)
    monkeypatch.setattr(commands, "_internal_cloudex", lambda: True)
    result = commands._with_inventory_metadata(sessions)
    assert all(s["location"] == "Toronto" and s["device_id"] == "board-123" for s in result)
    assert "location" not in sessions[0]
    factory.assert_called_once_with("production")
    api.call.assert_called_once_with("GET", "/devkits")


def test_missing_inventory_credentials_keep_cached_metadata(monkeypatch):
    session = {"environment": "vulcan-staging", "allocation_id": AID, "device_id": "board-123"}
    api = Mock()
    api.call.side_effect = CloudExError("sign-in required")
    monkeypatch.setattr(commands, "NeatOps", Mock(return_value=api))
    monkeypatch.setattr(commands, "_internal_cloudex", lambda: True)
    assert commands._with_inventory_metadata([session]) == [session]


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("available_only", [False, True])
def test_devices_location_and_availability_filter(command_api, monkeypatch, json_output, available_only):
    from rich.console import Console
    monkeypatch.setattr(commands, "console", Console(width=240))
    allocation = {"session_id": AID, "cluster_id": DEVICE["cluster_id"], "target_id": "busy"}
    orphan = {"session_id": "b" * 32, "cluster_id": "gone", "target_id": "orphan"}
    command_api.call.side_effect = [{"devices": [
        {**DEVICE, "geo": "Toronto [lab]", "type": "modalix", "firmware": "3.1"},
        {**DEVICE, "id": "busy", "available": False},
    ], "allocations": [allocation, orphan]}]
    args = ["-i", "devices"] + (["--json"] if json_output else []) + (["--available-only"] if available_only else [])
    result = CliRunner().invoke(commands.cloudex_group, args)
    assert result.exit_code == 0, result.output
    if json_output:
        rows = json.loads(result.stdout)["devices"]
        assert rows[0] == {"id": DEVICE["id"], "cluster_id": DEVICE["cluster_id"],
                           "name": "ll2", "type": "modalix", "firmware": "3.1",
                           "location": "Toronto [lab]", "allocation_id": None, "available": True}
        assert len(rows) == (1 if available_only else 3)
        if not available_only:
            assert rows[1]["allocation_id"] == AID
            assert rows[1]["location"] is None
            assert rows[2]["id"] == "orphan"
            assert rows[2]["available"] is False
    else:
        assert "Location" in result.stdout and "Toronto [lab]" in result.stdout
        assert ("busy" in result.stdout) is not available_only
        assert ("orphan" in result.stdout) is not available_only
        if not available_only:
            assert "Unknown" in result.stdout


@pytest.mark.parametrize("inventory", [{}, {"devices": [{**DEVICE, "available": False}]}])
def test_devices_json_empty_available_list(command_api, inventory):
    command_api.call.side_effect = [inventory]
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "devices", "--available-only", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"devices": []}


def test_devices_json_root_keeps_login_and_banner_on_stderr(command_api):
    from sima_cli.cli import main
    def inventory(*args):
        commands.console.print("Browser login required")
        return {"devices": [DEVICE]}
    command_api.call.side_effect = inventory
    result = CliRunner().invoke(main, ["-i", "cloudex", "devices", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["devices"][0]["id"] == DEVICE["id"]
    assert "Browser login required" in result.stderr
    assert "Pre-release software" in result.stderr


def test_devices_json_api_failure_has_no_document(command_api):
    command_api.call.side_effect = CloudExError("NeatOps unavailable")
    result = CliRunner().invoke(commands.cloudex_group, ["-i", "devices", "--json"])
    assert result.exit_code != 0
    assert result.stdout == ""
    assert "NeatOps unavailable" in result.stderr


@pytest.mark.parametrize("explicit_device", [False, True])
def test_request_displays_location(command_api, monkeypatch, explicit_device):
    from rich.console import Console
    monkeypatch.setattr(commands, "console", Console(width=240))
    monkeypatch.setattr(commands, "_allocation_profile", Mock(return_value=PROFILE))
    monkeypatch.setattr(commands, "_connect_profile", Mock())
    original_call = command_api.call.side_effect
    command_api.call.side_effect = lambda method, path, *args: (
        {"devices": [{**DEVICE, "geo": "Toronto [lab]"}], "allocations": []}
        if path == "/devkits" else original_call(method, path, *args))
    args = ["-i", "request"] + (["--device", DEVICE["id"]] if explicit_device else [])
    result = CliRunner().invoke(commands.cloudex_group, args, input="1\n")
    assert result.exit_code == 0, result.output
    assert "Toronto [lab]" in result.stdout
    if not explicit_device:
        assert "Location" in result.stdout


DASHBOARD = neatops.DASHBOARDS["staging"]
STARTED = {"device_code": "private-device", "user_code": "ABCD-EFGH",
           "verification_uri": DASHBOARD + "/#cli-login",
           "verification_uri_complete": DASHBOARD + "/?user_code=ABCD-EFGH#cli-login",
           "expires_in": 600, "interval": 5}
APPROVED = (200, {"authorization_code": "private-code", "redirect_uri": DASHBOARD + "/"})
PENDING = (400, {"error": "authorization_pending"})


def id_token(**claims):
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "e30." + body + ".signature"


class DeviceServer:
    """Answer the NeatOps and Cognito calls of one sign-in, on a clock that only sleep moves."""

    def __init__(self, monkeypatch):
        self.now, self.sleeps, self.requests = 1000.0, [], []
        self.started, self.answers = (200, dict(STARTED)), [APPROVED]
        self.exchanged = (200, tokens(id_token=id_token(email="dev@example.com")))
        monkeypatch.setattr(neatops.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(neatops.time, "sleep", self.sleep)
        monkeypatch.setattr(neatops, "_json_request", self.request)

    def sleep(self, seconds):
        assert seconds > 0
        self.sleeps.append(seconds)
        self.now += seconds
        assert self.now <= 1000 + neatops.MAX_CODE_LIFETIME, "still waiting after the code expired"

    def request(self, method, url, **kwargs):
        self.requests.append((url, kwargs))
        if url.endswith("/oauth2/token"):
            return self.exchanged
        if url.endswith("/cli/login"):
            return self.started
        assert url == DASHBOARD + "/api/cli/login/token"
        # The last answer repeats; sleep fails a wait that outlives the code.
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
def device(api, monkeypatch):
    api.config["auth"]["deviceLogin"] = {"enabled": True, "path": "/cli/login"}
    monkeypatch.setattr(neatops, "_is_headless", lambda: True)
    monkeypatch.setattr(neatops, "LoginServer", Mock(side_effect=AssertionError("loopback used")))
    return DeviceServer(monkeypatch)


def test_device_login_waits_for_approval_then_exchanges_its_own_verifier(api, device):
    device.answers = [PENDING, PENDING, APPROVED]
    announced = Mock()
    assert api.login(announced) == "dev@example.com"
    announced.assert_called_once_with(STARTED["verification_uri_complete"], "ABCD-EFGH", 600)
    assert device.sleeps == [5, 5, 5]
    url, started = device.requests[0]
    assert url == DASHBOARD + "/api/cli/login"
    body = started["json"]
    assert set(body) == {"client_id", "code_challenge", "code_challenge_method", "client"}
    assert body["client_id"] == "sso-client" and body["code_challenge_method"] == "S256"
    assert set(body["client"]) == {"name", "version", "os"} and all(body["client"].values())
    assert device.requests[1][1]["json"] == {"client_id": "sso-client", "device_code": "private-device"}
    url, exchange = device.requests[-1]
    assert url == "https://login.example.com/oauth2/token"
    verifier = exchange["data"].pop("code_verifier")
    assert exchange["data"] == {"client_id": "sso-client", "grant_type": "authorization_code",
                                "code": "private-code", "redirect_uri": DASHBOARD + "/"}
    digest = hashlib.sha256(verifier.encode()).digest()
    assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == body["code_challenge"]
    assert verifier not in json.dumps([kwargs for _url, kwargs in device.requests[:-1]])
    assert api.access_token() == "private-access"


def test_device_login_slows_down_when_asked(api, device):
    device.answers = [(400, {"error": "slow_down"}), PENDING, (400, {"error": "slow_down"}), APPROVED]
    api.login(Mock())
    assert device.sleeps == [5, 10, 10, 15]


@pytest.mark.parametrize("failure", [CloudExError("NeatOps is unavailable"), (429, {}), (500, {}), (503, {})])
def test_device_login_survives_failures_while_polling(api, device, failure):
    device.answers = [failure, PENDING, failure, APPROVED]
    api.login(Mock())
    assert api.access_token() == "private-access"


@pytest.mark.parametrize("answer", [PENDING, CloudExError("NeatOps is unavailable"), (503, {})])
def test_device_login_stops_waiting_when_the_code_expires(api, device, answer):
    device.answers = [answer]
    with pytest.raises(CloudExError, match="expired before it was approved; run .*--environment staging"):
        api.login(Mock())
    assert sum(device.sleeps) == 600


@pytest.mark.parametrize("answer,message", [
    ((400, {"error": "access_denied"}), "denied in the browser; run sima-cli -i cloudex login --environment staging"),
    ((400, {"error": "expired_token"}), "code expired; run sima-cli -i cloudex login --environment staging"),
    ((400, {"error": "invalid_request", "detail": "private-detail"}), "rejected"),
    ((400, {}), "rejected"), ((400, {"error": ["access_denied"]}), "rejected"),
    ((302, {}), "rejected"), ((403, {"error": "authorization_pending"}), "rejected"),
    ((200, {}), "invalid sign-in response"),
    ((200, {"authorization_code": 7, "redirect_uri": DASHBOARD + "/"}), "invalid sign-in response"),
    ((200, {"authorization_code": "private-code"}), "invalid sign-in address"),
    ((200, {"authorization_code": "private-code", "redirect_uri": "https://evil.example/"}), "invalid sign-in address"),
])
def test_failed_device_login_explains_itself_and_keeps_credentials(api, device, answer, message):
    api._save(tokens(access_token="previous"))
    before = api.path.read_bytes()
    device.answers = [PENDING, answer]
    with pytest.raises(CloudExError, match=message) as failure:
        api.login(Mock())
    assert "private" not in str(failure.value) and "evil" not in str(failure.value)
    assert api.path.read_bytes() == before
    assert not any(url.endswith("/oauth2/token") for url, _ in device.requests)


def test_rejected_exchange_after_device_login_keeps_credentials(api, device):
    api._save(tokens(access_token="previous"))
    before = api.path.read_bytes()
    device.exchanged = (400, {"error": "invalid_grant"})
    with pytest.raises(CloudExError, match="rejected; run sima-cli -i cloudex login --environment staging"):
        api.login(Mock())
    assert api.path.read_bytes() == before


@pytest.mark.parametrize("field", ["verification_uri", "verification_uri_complete"])
@pytest.mark.parametrize("url", [
    "https://evil.example/", "http://ops.stg.neat.sima.ai/", DASHBOARD + ".evil.example/",
    DASHBOARD + "@evil.example/", DASHBOARD + ":8443/", DASHBOARD + "\\@evil.example/",
    neatops.DASHBOARDS["production"] + "/", DASHBOARD + "/\x1b[2J", DASHBOARD + "/\n", DASHBOARD + "/a b", None, 7,
])
def test_device_login_never_shows_an_address_outside_the_dashboard(api, device, field, url):
    device.started[1][field] = url
    announced = Mock()
    with pytest.raises(CloudExError, match="invalid sign-in address"):
        api.login(announced)
    announced.assert_not_called()
    assert len(device.requests) == 1


@pytest.mark.parametrize("change", [
    {"device_code": None}, {"device_code": ""}, {"user_code": None}, {"user_code": "\x1b[31m-ABCD"},
    {"user_code": "ABCD-EFGH\n"}, {"interval": None}, {"interval": "5"}, {"interval": 0}, {"interval": True},
    {"interval": float("nan")}, {"expires_in": None}, {"expires_in": -1}, {"expires_in": "600"},
    {"expires_in": float("nan")},
])
def test_device_login_rejects_malformed_responses(api, device, change):
    device.started[1].update(change)
    announced = Mock()
    with pytest.raises(CloudExError, match="invalid device-code sign-in response"):
        api.login(announced)
    announced.assert_not_called()


@pytest.mark.parametrize("status", [302, 400, 404, 429, 500])
def test_device_login_that_cannot_start_never_falls_back(api, device, status):
    device.started = (status, {"message": "private-detail"})
    with pytest.raises(CloudExError, match="HTTP {}".format(status)) as failure:
        api.login(Mock())
    assert "private" not in str(failure.value)
    assert not api.path.exists()


def test_device_login_bounds_server_supplied_times(api, device):
    device.started[1].update(interval=10 ** 400, expires_in=float("inf"))
    device.answers = [PENDING]
    announced = Mock()
    with pytest.raises(CloudExError, match="expired"):
        api.login(announced)
    assert announced.call_args.args[2] == neatops.MAX_CODE_LIFETIME
    assert max(device.sleeps) == neatops.MAX_POLL_INTERVAL
    assert sum(device.sleeps) == neatops.MAX_CODE_LIFETIME


def test_device_login_never_polls_without_a_pause(api, device):
    device.started[1]["interval"] = 0.001
    api.login(Mock())
    assert device.sleeps == [neatops.MIN_POLL_INTERVAL]


@pytest.mark.parametrize("advertised", [
    None, True, {}, {"enabled": False, "path": "/cli/login"}, {"enabled": "true", "path": "/cli/login"},
    {"enabled": True}, {"enabled": True, "path": "@evil.example/login"}, {"enabled": True, "path": "/../login"},
    {"enabled": True, "path": "//evil.example"}, {"enabled": True, "path": "/cli/login?x=1"},
])
def test_server_without_device_login_keeps_the_browser_flow(api, monkeypatch, advertised):
    if advertised is not None:
        api.config["auth"]["deviceLogin"] = advertised
    monkeypatch.setattr(neatops, "_is_headless", lambda: True)
    browser = Mock(return_value="browser-code")
    monkeypatch.setattr(api, "_browser_authorization", browser)
    exchange = Mock(return_value=tokens())
    monkeypatch.setattr(api, "_exchange", exchange)
    assert api.login(Mock()) is None
    assert exchange.call_args.args[0]["code"] == "browser-code"
    assert exchange.call_args.args[0]["redirect_uri"] == neatops.REDIRECT_URI
    with pytest.raises(CloudExError, match="does not support device-code sign-in"):
        api.login(Mock(), device_code=True)
    browser.assert_called_once()


def test_machine_with_a_browser_keeps_the_browser_flow_unless_forced(api, device, monkeypatch):
    monkeypatch.setattr(neatops, "_is_headless", lambda: False)
    browser = Mock(return_value="browser-code")
    monkeypatch.setattr(api, "_browser_authorization", browser)
    api.login(Mock())
    browser.assert_called_once()
    assert [url for url, _ in device.requests] == ["https://login.example.com/oauth2/token"]
    assert api.login(Mock(), device_code=True) == "dev@example.com"
    browser.assert_called_once()


@pytest.fixture
def desktop(monkeypatch):
    """A local machine with a browser: no headless signal is present."""
    from sima_cli.network import network
    from sima_cli.utils import env
    for name in ("HEADLESS_CLIENT", "KUBERNETES_SERVICE_HOST", "SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(neatops.webbrowser, "get", Mock())
    process = Mock()
    process.name.return_value = "bash"
    process.parents.return_value = []
    monkeypatch.setattr(network.psutil, "Process", lambda: process)
    present = set()
    monkeypatch.setattr(env.os.path, "exists", lambda path: path in present)
    return process, present


def test_desktop_is_not_headless(desktop):
    assert neatops._is_headless() is False


@pytest.mark.parametrize("name,value", [
    ("HEADLESS_CLIENT", "1"), ("KUBERNETES_SERVICE_HOST", "10.0.0.1"), ("SSH_CONNECTION", "a b"),
    ("SSH_CLIENT", "a b"), ("SSH_TTY", "/dev/pts/1"),
])
def test_headless_environment_variables(desktop, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert neatops._is_headless() is True


@pytest.mark.parametrize("path", ["/.dockerenv", "/run/.containerenv"])
def test_containers_are_headless(desktop, path):
    desktop[1].add(path)
    assert neatops._is_headless() is True


def test_palette_sdk_is_headless(desktop, monkeypatch):
    monkeypatch.setattr("sima_cli.utils.env.is_palette_sdk", lambda: True)
    assert neatops._is_headless() is True


def test_machine_without_a_browser_is_headless(desktop, monkeypatch):
    monkeypatch.setattr(neatops.webbrowser, "get", Mock(side_effect=neatops.webbrowser.Error))
    assert neatops._is_headless() is True


def test_ssh_is_detected_after_sudo_and_an_unreadable_process_tree_is_not_headless(desktop):
    from sima_cli.network import network
    desktop[0].name.return_value = "sshd"
    assert neatops._is_headless() is True
    desktop[0].name.side_effect = network.psutil.AccessDenied()
    assert neatops._is_headless() is False


@pytest.mark.parametrize("token", [None, "", "not-a-jwt", id_token(), id_token(email=7), id_token(email="a\x1b[2J@b")])
def test_missing_or_unprintable_email_is_not_shown(token):
    assert neatops._account_email(tokens(id_token=token)) is None
