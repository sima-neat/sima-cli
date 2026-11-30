"""Arthas developer API and the interactive `cloudex connect` it serves (#444)."""

import pytest
from unittest.mock import Mock, patch

from click.testing import CliRunner

from sima_cli.cloudex import arthas, commands
from sima_cli.cloudex.client import CloudExError, LoginRequired

AUDIENCE = "https://arthas-production.sima.ai"
API_URL = "https://admin.cloudex.sima.ai"
TOKEN_URL = "https://auth.sima.ai/oauth/token"
CONFIGURATION = {"api_url": API_URL, "audience": AUDIENCE,
                 "client_id": "public-client", "token_url": TOKEN_URL}
REFRESH = "portal-refresh-token"
ACCESS = "arthas-audience-access-token"
KEY = "ZW5jb2RlZC1jbG91ZGV4LWtleQ=="
GRANT = "11111111-2222-3333-4444-555555555555"
OTHER_GRANT = "66666666-7777-8888-9999-aaaaaaaaaaaa"
PROFILE = {"environment": "arthas-production", "api_url": API_URL, "requester": "r",
           "allocation_id": "a" * 32, "allocation_secret": "s" * 32}


def _grant(request_id=GRANT, state="ready", **extra):
    """A developer's DevKit row. The board fields are omitted keys, never nulls."""
    row = {"id": request_id, "state": state, "profile_name": "Standard",
           "environment_profile_id": "p" * 32, "period_days": 7,
           "requested_at": "2026-11-20T09:00:00Z", "respond_by": "2026-11-23T09:00:00Z",
           "state_since": "2026-11-21T09:00:00Z", "ends_at": "2026-12-05T10:00:00Z"}
    row.update(extra)
    return row


def _page(items, next_cursor=None):
    page = {"limit": arthas.PAGE_LIMIT}
    if next_cursor is not None:
        page["next_cursor"] = next_cursor
    return {"items": items, "page": page}


@pytest.fixture
def api(monkeypatch):
    """A real client with its configuration resolved and its token exchange faked."""
    monkeypatch.setattr(arthas, "_auth_configuration", lambda: dict(CONFIGURATION))
    monkeypatch.setattr("sima_cli.auth.auth0.load_tokens", lambda: {"refresh_token": REFRESH})
    return arthas.Arthas()


@pytest.fixture
def exchanged(monkeypatch):
    """Answer the Auth0 token exchange, then every API read, in order."""
    def install(*responses):
        request = Mock(side_effect=[(200, {"access_token": ACCESS, "expires_in": 3600})]
                       + list(responses))
        monkeypatch.setattr(arthas, "_json_request", request)
        return request
    return install


# Configuration -------------------------------------------------------------

@pytest.mark.parametrize("staging,api_url,audience", [
    (None, API_URL, AUDIENCE),
    ("1", "https://arthas-staging.dev.vdp.sima.ai", "https://arthas-staging.sima.ai"),
])
def test_configuration_follows_the_portal_tenant(monkeypatch, staging, api_url, audience):
    """A token from one tenant is refused by the other deployment, so one switch picks both."""
    if staging is None:
        monkeypatch.delenv("USE_STAGING_DEV_PORTAL", raising=False)
    else:
        monkeypatch.setenv("USE_STAGING_DEV_PORTAL", staging)
    monkeypatch.setattr("sima_cli.utils.config_loader.load_resource_config", lambda: {"public": {
        "arthas-prod": {"api_url": API_URL, "audience": AUDIENCE},
        "arthas-dev": {"api_url": "https://arthas-staging.dev.vdp.sima.ai",
                       "audience": "https://arthas-staging.sima.ai"},
    }})
    monkeypatch.setattr("sima_cli.auth.auth0.get_auth_config",
                        lambda: {"CLIENT_ID": "public-client", "TOKEN_URL": TOKEN_URL})

    configuration = arthas._auth_configuration()

    assert configuration["api_url"] == api_url
    assert configuration["audience"] == audience


@pytest.mark.parametrize("service", [
    {}, {"api_url": "http://admin.cloudex.sima.ai", "audience": AUDIENCE},
    {"api_url": API_URL + "/v1", "audience": AUDIENCE}, {"api_url": API_URL},
])
def test_configuration_refuses_anything_but_an_https_origin(monkeypatch, service):
    monkeypatch.delenv("USE_STAGING_DEV_PORTAL", raising=False)
    monkeypatch.setattr("sima_cli.utils.config_loader.load_resource_config",
                        lambda: {"public": {"arthas-prod": service}})
    monkeypatch.setattr("sima_cli.auth.auth0.get_auth_config",
                        lambda: {"CLIENT_ID": "public-client", "TOKEN_URL": TOKEN_URL})

    with pytest.raises(CloudExError, match="not configured"):
        arthas._auth_configuration()


# The token -----------------------------------------------------------------

def test_access_token_asks_for_the_arthas_audience_and_keeps_it_in_memory(api, monkeypatch):
    """The stored portal token names the documentation audience, which Arthas refuses."""
    request = Mock(return_value=(200, {"access_token": ACCESS, "expires_in": 3600}))
    monkeypatch.setattr(arthas, "_json_request", request)

    assert api.access_token() == ACCESS
    assert request.call_args.args == ("POST", TOKEN_URL)
    assert request.call_args.kwargs["data"] == {
        "grant_type": "refresh_token", "client_id": "public-client",
        "refresh_token": REFRESH, "audience": AUDIENCE,
    }
    # A second need for the token reuses the one in memory.
    assert api.access_token() == ACCESS
    assert request.call_count == 1


def test_access_token_without_a_portal_sign_in_asks_for_one(api, monkeypatch):
    monkeypatch.setattr("sima_cli.auth.auth0.load_tokens", lambda: None)

    with pytest.raises(LoginRequired, match="cloudex login"):
        api.access_token()


def test_access_token_with_an_expired_refresh_token_asks_for_sign_in(api, monkeypatch):
    monkeypatch.setattr(arthas, "_json_request",
                        lambda *a, **k: (403, {"error": "invalid_grant"}))

    with pytest.raises(LoginRequired, match="sign-in expired"):
        api.access_token()


@pytest.mark.parametrize("status,payload", [
    (403, {"error": "access_denied", "error_description": "Service not enabled within domain"}),
    (400, {"error": "invalid_request"}),
])
def test_a_tenant_that_will_not_issue_the_audience_says_so_by_name(api, monkeypatch,
                                                                   status, payload):
    """The sima-neat/arthas#595 case: signing in again cannot fix it, so do not ask."""
    monkeypatch.setattr(arthas, "_json_request", lambda *a, **k: (status, payload))

    with pytest.raises(CloudExError) as failure:
        api.access_token()
    assert AUDIENCE in str(failure.value)
    assert "--key-file" in str(failure.value)
    assert not isinstance(failure.value, LoginRequired)
    assert "Service not enabled" not in str(failure.value)


@pytest.mark.parametrize("tokens", [
    {}, {"access_token": ""}, {"access_token": ACCESS},
    {"access_token": ACCESS, "expires_in": 0}, {"access_token": ACCESS, "expires_in": True},
])
def test_an_unusable_token_response_is_refused(api, monkeypatch, tokens):
    monkeypatch.setattr(arthas, "_json_request", lambda *a, **k: (200, tokens))

    with pytest.raises(CloudExError):
        api.access_token()


def test_the_client_persists_no_credential_of_its_own(api, monkeypatch):
    """The portal sign-in owns the only credential file; this client writes none.

    Unlike NeatOps, which keeps a session file of its own, this client holds its
    token on the instance: nothing here has a path to write to.
    """
    monkeypatch.setattr(arthas, "_json_request",
                        lambda *a, **k: (200, {"access_token": ACCESS, "expires_in": 3600}))
    monkeypatch.setattr("sima_cli.auth.auth0.save_tokens",
                        Mock(side_effect=AssertionError("Arthas wrote portal credentials")))
    opened = Mock(side_effect=AssertionError("Arthas opened a file"))
    monkeypatch.setattr(arthas.os, "open", opened)

    assert api.access_token() == ACCESS
    assert not hasattr(api, "path")
    opened.assert_not_called()


# Reads ---------------------------------------------------------------------

def test_call_signs_the_developer_route_with_the_arthas_token(api, exchanged):
    request = exchanged((200, {"items": [], "page": {"limit": 100}}))

    api.call("GET", "/devkit-requests", params={"limit": 100})

    assert request.call_args.args == ("GET", API_URL + "/v1/developer/devkit-requests")
    assert request.call_args.kwargs["headers"] == {"Authorization": "Bearer " + ACCESS}
    assert request.call_args.kwargs["params"] == {"limit": 100}


def test_a_refused_token_signs_in_once_and_replays_the_read(api, monkeypatch):
    """A 401 is the authorizer and has no side effects, so the same read is retried."""
    monkeypatch.setattr(arthas, "_json_request", Mock(side_effect=[
        (200, {"access_token": ACCESS, "expires_in": 3600}),
        (401, {}),
        (200, {"access_token": "second", "expires_in": 3600}),
        (200, _page([_grant()])),
    ]))
    login = Mock()
    api.on_login_required = login

    assert api.call("GET", "/devkit-requests")["items"][0]["id"] == GRANT
    login.assert_called_once_with(api)


def test_a_refused_account_is_not_a_sign_in_problem(api, exchanged):
    exchanged((403, {"error": {"code": "developer_account_not_usable"}}))
    login = Mock()
    api.on_login_required = login

    with pytest.raises(CloudExError, match="cannot use DevKits"):
        api.call("GET", "/devkit-requests")
    login.assert_not_called()


def test_a_backend_failure_does_not_echo_its_body(api, exchanged):
    exchanged((500, {"error": {"code": "x", "message": "private-secret"}}))

    with pytest.raises(CloudExError, match="HTTP 500") as failure:
        api.call("GET", "/devkit-requests")
    assert "private-secret" not in str(failure.value)


def test_devkits_follows_the_cursor_to_the_last_page(api, exchanged):
    request = exchanged((200, _page([_grant()], next_cursor="second")),
                        (200, _page([_grant(OTHER_GRANT, state="ended")])))

    rows, complete = api.devkits()

    assert [row["id"] for row in rows] == [GRANT, OTHER_GRANT]
    assert complete is True
    assert request.call_args_list[1].kwargs["params"] == {"limit": arthas.PAGE_LIMIT}
    assert request.call_args_list[2].kwargs["params"] == {"limit": arthas.PAGE_LIMIT,
                                                          "cursor": "second"}


def test_devkits_stops_at_the_page_cap_and_says_the_list_is_partial(api, monkeypatch):
    """A cursor that never ends must not loop; the caller is told rows were left unread."""
    monkeypatch.setattr(arthas, "_json_request", Mock(
        side_effect=[(200, {"access_token": ACCESS, "expires_in": 3600})]
        + [(200, _page([_grant()], next_cursor="more"))] * arthas.MAX_PAGES))

    rows, complete = api.devkits()

    assert len(rows) == arthas.MAX_PAGES
    assert complete is False


def test_connectable_keeps_the_grants_that_can_be_connected_to(api, exchanged):
    """`ready` to connect, `connected` so a dropped session resumes; nothing else."""
    exchanged((200, _page([
        _grant(state="ready"), _grant("b", state="connected"), _grant("c", state="requested"),
        _grant("d", state="declined"), _grant("e", state="ended"),
        _grant("f", state="requested"),
    ])))

    rows, waiting, complete = api.connectable()

    assert [row["state"] for row in rows] == ["ready", "connected"]
    assert waiting == 2
    assert complete is True


def test_the_key_is_read_from_the_single_grant_route(api, exchanged):
    request = exchanged((200, dict(_grant(), key=KEY)))

    assert api.key(GRANT) == KEY
    assert request.call_args.args == ("GET", API_URL + "/v1/developer/devkit-requests/" + GRANT)


@pytest.mark.parametrize("state,expected", [
    ("ended", "no longer connectable"),
    ("declined", "no longer connectable"),
    ("ready", "retry shortly"),
])
def test_a_grant_serving_no_key_explains_itself(api, exchanged, state, expected):
    exchanged((200, _grant(state=state)))

    with pytest.raises(CloudExError, match=expected):
        api.key(GRANT)


def test_another_developers_grant_is_not_found(api, exchanged):
    exchanged((404, {"error": {"code": "devkit_request_not_found"}}))

    with pytest.raises(CloudExError, match="not one of yours"):
        api.key(GRANT)


@pytest.mark.parametrize("field,expected", [
    ({"value": "1.10.0", "received_at": "2026-11-30T09:00:00Z"}, "1.10.0"),
    ({"value": "1.10.0"}, "1.10.0"),
    ("1.10.0", "1.10.0"),
    (None, None),
    ({}, None),
    ({"received_at": "2026-11-30T09:00:00Z"}, None),
    ({"value": ""}, None),
    ({"value": 110}, None),
])
def test_a_reported_observation_renders_only_its_value(field, expected):
    assert arthas.reported_value(field) == expected


# The command surface -------------------------------------------------------

@pytest.fixture
def connect(monkeypatch):
    """Bare `cloudex connect` with the tunnel, the store and sudo out of the way."""
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(commands, "_connect_profile", Mock())
    monkeypatch.setattr(commands, "decode_key", Mock(return_value=PROFILE))
    monkeypatch.setattr(commands, "_store",
                        Mock(side_effect=AssertionError("connect touched the session store")))
    monkeypatch.setattr(commands, "authorize_admin", Mock())
    return commands._connect_profile


@pytest.fixture
def portal(monkeypatch):
    """A signed-in Arthas client, and the portal login it would open if it were not."""
    client = Mock()
    client.key.return_value = KEY
    monkeypatch.setattr(commands, "Arthas", Mock(return_value=client))
    login = Mock(return_value=object())
    monkeypatch.setattr("sima_cli.auth.devportal.login_external", login)
    client.login_external = login
    return client


def _invoke(arguments, internal=False, **kwargs):
    environment = {"SIMA_CLI_INTERNAL": "1" if internal else "0"}
    return CliRunner().invoke(commands.cloudex_group, arguments, env=environment, **kwargs)


def test_bare_connect_lists_the_developers_devkits_and_connects_to_the_chosen_one(
        connect, portal, monkeypatch):
    portal.connectable.return_value = ([_grant(), _grant(OTHER_GRANT, state="connected")], 0, True)
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)

    result = _invoke(["connect"], input="2\n")

    assert result.exit_code == 0, result.output
    portal.authenticate.assert_called_once_with()
    portal.key.assert_called_once_with(OTHER_GRANT)
    connect.assert_called_once_with(PROFILE, verbose=False, attempts=None, transport="auto")
    # The key reaches decode_key and nothing else.
    assert KEY not in result.output


def test_bare_connect_shows_the_board_a_grant_carries_and_copes_without_one(
        connect, portal, monkeypatch):
    """Two grants of one profile are told apart by the board fields, or by the ID alone."""
    portal.connectable.return_value = ([
        _grant(hardware_type="16 GB",
               firmware_version={"value": "1.10.0", "received_at": "2026-11-30T09:00:00Z"}),
        _grant(OTHER_GRANT),
    ], 0, True)
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)

    result = _invoke(["connect"], input="1\n")

    assert result.exit_code == 0, result.output
    assert "16 GB" in result.output
    assert "1.10.0" in result.output
    assert GRANT[:8] in result.output and OTHER_GRANT[:8] in result.output
    portal.key.assert_called_once_with(GRANT)


def test_a_developer_with_no_devkits_is_told_so_plainly(connect, portal):
    portal.connectable.return_value = ([], 0, True)

    result = _invoke(["connect"])

    assert result.exit_code == 0, result.output
    assert "You have no DevKits allocated." in result.output
    assert "Developer Portal" in result.output
    connect.assert_not_called()
    portal.key.assert_not_called()


def test_a_developer_whose_requests_are_still_waiting_is_told_that_instead(connect, portal):
    portal.connectable.return_value = ([], 2, True)

    result = _invoke(["connect"])

    assert result.exit_code == 0, result.output
    assert "No DevKit of yours is ready to connect to yet." in result.output
    assert "2 requests are waiting" in result.output
    connect.assert_not_called()


def test_a_single_devkit_needs_no_choice(connect, portal):
    portal.connectable.return_value = ([_grant()], 0, True)

    result = _invoke(["connect"])

    assert result.exit_code == 0, result.output
    assert "Choose a DevKit" not in result.output
    portal.key.assert_called_once_with(GRANT)


def test_several_devkits_without_a_terminal_fail_closed(connect, portal):
    """CliRunner's stdin is not a terminal, which is the automation case."""
    portal.connectable.return_value = ([_grant(), _grant(OTHER_GRANT)], 0, True)

    result = _invoke(["connect"])

    assert result.exit_code == 1
    assert "--key-file" in result.output
    portal.key.assert_not_called()
    connect.assert_not_called()


def test_a_partial_listing_says_which_devkits_were_not_read(connect, portal):
    portal.connectable.return_value = ([_grant()], 0, False)

    result = _invoke(["connect"])

    assert result.exit_code == 0, result.output
    assert "most recent DevKits only" in result.output


def test_bare_connect_signs_in_through_the_developer_portal(connect, portal):
    """Sign-in is the flow `cloudex login` already uses, and runs before any spinner."""
    portal.authenticate.side_effect = lambda: commands._arthas_login(portal)
    portal.connectable.return_value = ([], 0, True)

    result = _invoke(["connect"])

    assert result.exit_code == 0, result.output
    portal.login_external.assert_called_once_with(loginDocker=False)


def test_an_abandoned_sign_in_is_an_error_and_lists_nothing(connect, portal, monkeypatch):
    monkeypatch.setattr("sima_cli.auth.devportal.login_external", Mock(return_value=None))
    portal.authenticate.side_effect = lambda: commands._arthas_login(portal)

    result = _invoke(["connect"])

    assert result.exit_code == 1
    assert "sign-in was not completed" in result.output
    portal.connectable.assert_not_called()


def test_bare_connect_never_reaches_vulcan(connect, portal, monkeypatch):
    monkeypatch.setattr(commands, "NeatOps",
                        Mock(side_effect=AssertionError("External connect reached Vulcan")))
    portal.connectable.return_value = ([], 0, True)

    assert _invoke(["connect"]).exit_code == 0


@pytest.fixture
def key_file(tmp_path):
    """A real mode-0600 key file: --key-file refuses anything else, as it did before."""
    path = tmp_path / "key.txt"
    path.write_text(KEY)
    path.chmod(0o600)
    return str(path)


def test_a_supplied_key_never_reaches_arthas(connect, portal, key_file):
    """--key-file behaves exactly as before: no sign-in, no listing, no portal call."""
    result = _invoke(["connect", "--key-file", key_file])

    assert result.exit_code == 0, result.output
    connect.assert_called_once_with(PROFILE, verbose=False, attempts=None, transport="auto")
    portal.authenticate.assert_not_called()
    portal.connectable.assert_not_called()


def test_the_hidden_key_prompt_is_still_reachable(connect, portal):
    result = _invoke(["connect", "--key-prompt"], input=KEY + "\n")

    assert result.exit_code == 0, result.output
    commands.decode_key.assert_called_once_with(KEY)
    connect.assert_called_once_with(PROFILE, verbose=False, attempts=None, transport="auto")
    portal.connectable.assert_not_called()
    assert KEY not in result.output


@pytest.mark.parametrize("arguments", [
    ["--key-prompt", "--key-stdin"],
    ["--key-prompt", "--key-file", "KEY_FILE"],
    ["--key-stdin", "--key-file", "KEY_FILE"],
])
def test_only_one_way_of_supplying_a_key_may_be_used(connect, portal, key_file, arguments):
    result = _invoke(["connect"] + [key_file if a == "KEY_FILE" else a for a in arguments])

    assert result.exit_code == 2
    assert "only one of" in result.output


# The same choice over Vulcan ----------------------------------------------

@pytest.fixture
def vulcan(monkeypatch):
    api = Mock()
    monkeypatch.setattr(commands, "NeatOps", Mock(return_value=api))
    monkeypatch.setattr(commands, "_allocation_profile", Mock(return_value=PROFILE))
    monkeypatch.setattr(commands, "Arthas",
                        Mock(side_effect=AssertionError("Internal connect reached Arthas")))
    return api


def _allocation(session_id="a" * 32, status="ready", target="target-1"):
    return {"session_id": session_id, "status": status, "cluster_id": "cluster-1",
            "target_id": target}


def test_internal_bare_connect_chooses_among_the_callers_own_allocations(
        connect, vulcan, monkeypatch):
    vulcan.call.return_value = {
        "devices": [{"cluster_id": "cluster-1", "id": "target-1", "name": "devkit-one"},
                    {"cluster_id": "cluster-1", "id": "target-2", "name": "devkit-two"}],
        "allocations": [_allocation(), _allocation("b" * 32, "active", "target-2")],
    }
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)

    result = _invoke(["connect"], internal=True, input="2\n")

    assert result.exit_code == 0, result.output
    assert "devkit-one" in result.output and "devkit-two" in result.output
    commands._allocation_profile.assert_called_once_with(vulcan, "b" * 32)
    connect.assert_called_once_with(PROFILE, verbose=False, attempts=None, transport="auto",
                                    diagnostics_api=vulcan)


@pytest.mark.parametrize("status", ["released", "releasing", "expired", "failed"])
def test_internal_bare_connect_leaves_out_allocations_that_are_over(connect, vulcan, status):
    vulcan.call.return_value = {"devices": [], "allocations": [_allocation(status=status)]}

    result = _invoke(["connect"], internal=True)

    assert result.exit_code == 0, result.output
    assert "You have no DevKits allocated." in result.output
    assert "sima-cli -i cloudex request" in result.output
    commands._allocation_profile.assert_not_called()


def test_internal_bare_connect_with_nothing_allocated_points_at_request(connect, vulcan):
    vulcan.call.return_value = {"devices": [], "allocations": []}

    result = _invoke(["connect"], internal=True)

    assert result.exit_code == 0, result.output
    assert "sima-cli -i cloudex request" in result.output
    connect.assert_not_called()
