"""Arthas developer API and the interactive `cloudex connect` it serves (#444)."""

import base64
import builtins
import json
import os
import stat
import time

import pytest
import requests
from sima_cli.utils import tls
from unittest.mock import Mock, patch

from click.testing import CliRunner

from sima_cli.cloudex import arthas, commands
from sima_cli.cloudex.client import CloudExError, LoginRequired

AUDIENCE = "https://arthas-production.sima.ai"
API_URL = "https://admin.cloudex.sima.ai"
TOKEN_URL = "https://auth.sima.ai/oauth/token"
SIGN_IN_DOMAIN = "auth.sima.ai"
LOCAL = {"api_url": API_URL, "client_id": "public-client", "token_url": TOKEN_URL,
         "sign_in_domain": SIGN_IN_DOMAIN}
REFRESH = "portal-refresh-token"
ACCESS = "arthas-audience-access-token"
KEY = "ZW5jb2RlZC1jbG91ZGV4LWtleQ=="
GRANT = "11111111-2222-3333-4444-555555555555"
OTHER_GRANT = "66666666-7777-8888-9999-aaaaaaaaaaaa"
PROFILE = {"environment": "arthas-production", "api_url": API_URL, "requester": "r",
           "allocation_id": "a" * 32, "allocation_secret": "s" * 32}
NO_DEVKITS = "You have no DevKits allocated."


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
    monkeypatch.setattr(arthas, "_local_configuration", lambda: dict(LOCAL))
    monkeypatch.setattr(arthas, "_published_audience", lambda *_a: AUDIENCE)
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

def _local(monkeypatch, service, staging=None):
    if staging is None:
        monkeypatch.delenv("USE_STAGING_DEV_PORTAL", raising=False)
    else:
        monkeypatch.setenv("USE_STAGING_DEV_PORTAL", staging)
    monkeypatch.setattr("sima_cli.utils.config_loader.load_resource_config",
                        lambda: {"public": service})
    monkeypatch.setattr("sima_cli.auth.auth0.get_auth_config",
                        lambda: {"CLIENT_ID": "public-client", "TOKEN_URL": TOKEN_URL,
                                 "AUTH0_DOMAIN": SIGN_IN_DOMAIN})


@pytest.mark.parametrize("staging,api_url", [
    (None, API_URL),
    ("1", "https://activation.arthas-staging.dev.vdp.sima.ai"),
])
def test_configuration_follows_the_portal_tenant(monkeypatch, staging, api_url):
    """A token from one tenant is refused by the other deployment, so one switch picks both."""
    _local(monkeypatch, {
        "arthas-prod": {"api_url": API_URL},
        "arthas-dev": {"api_url": "https://activation.arthas-staging.dev.vdp.sima.ai"},
    }, staging)

    assert arthas._local_configuration()["api_url"] == api_url


@pytest.mark.parametrize("service", [
    {}, {"api_url": "http://activation.cloudex.sima.ai"}, {"api_url": API_URL + "/v1"},
])
def test_configuration_refuses_anything_but_an_https_origin(monkeypatch, service):
    _local(monkeypatch, {"arthas-prod": service})

    with pytest.raises(CloudExError, match="not configured"):
        arthas._local_configuration()


# The audience the deployment publishes ------------------------------------

def _published(audience=AUDIENCE, domain=SIGN_IN_DOMAIN):
    return {"auth0": {"domain": domain, "clientId": "portal-spa", "audience": audience},
            "links": {}}


def test_the_audience_is_read_from_the_deployment_not_compiled_in(monkeypatch):
    """One image serves staging and production and their audiences differ."""
    request = Mock(return_value=(200, _published()))
    monkeypatch.setattr(arthas, "_json_request", request)

    assert arthas._published_audience(API_URL, SIGN_IN_DOMAIN) == AUDIENCE
    assert request.call_args.args == ("GET", API_URL + "/config.json")


def test_a_deployment_that_published_nothing_says_so(monkeypatch):
    """A 404 is a site nobody finished deploying, which is staging today."""
    monkeypatch.setattr(arthas, "_json_request", lambda *a, **k: (404, {}))

    with pytest.raises(CloudExError, match="has not published its sign-in settings") as failure:
        arthas._published_audience(API_URL, SIGN_IN_DOMAIN)
    assert "--key-file" in str(failure.value)


@pytest.mark.parametrize("published", [
    {}, {"auth0": {}}, {"auth0": {"audience": ""}}, {"auth0": {"audience": 7}},
    {"auth0": "not an object"},
])
def test_a_deployment_publishing_no_audience_says_so(monkeypatch, published):
    monkeypatch.setattr(arthas, "_json_request", lambda *a, **k: (200, published))

    with pytest.raises(CloudExError, match="published no API audience"):
        arthas._published_audience(API_URL, SIGN_IN_DOMAIN)


def test_a_deployment_trusting_another_tenant_is_warned_about_not_refused(monkeypatch):
    """The service compares the issuer byte for byte, so this would be a bare 401.

    Warned rather than refused: the deployment reads that host out of a secret
    and may spell the same tenant another way, and refusing would kill a working
    path over a name.
    """
    monkeypatch.setattr(arthas, "_json_request",
                        lambda *a, **k: (200, _published(domain="auth-dev.sima.ai")))
    warnings = []

    assert arthas._published_audience(API_URL, SIGN_IN_DOMAIN, warnings.append) == AUDIENCE
    assert len(warnings) == 1
    assert "auth-dev.sima.ai" in warnings[0]
    assert "USE_STAGING_DEV_PORTAL" in warnings[0]


@pytest.mark.parametrize("domain", [SIGN_IN_DOMAIN, SIGN_IN_DOMAIN + "/", None, "", 7])
def test_a_tenant_that_agrees_or_says_nothing_is_not_warned_about(monkeypatch, domain):
    monkeypatch.setattr(arthas, "_json_request",
                        lambda *a, **k: (200, _published(domain=domain)))
    warnings = []

    assert arthas._published_audience(API_URL, SIGN_IN_DOMAIN, warnings.append) == AUDIENCE
    assert warnings == []


def test_an_audience_with_a_path_is_taken_as_published(monkeypatch):
    """An Auth0 API identifier is an opaque string, not an address we dial."""
    identifier = "https://arthas-production.sima.ai/api/"
    monkeypatch.setattr(arthas, "_json_request",
                        lambda *a, **k: (200, _published(audience=identifier)))

    assert arthas._published_audience(API_URL, SIGN_IN_DOMAIN) == identifier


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


def test_the_client_persists_no_credential_of_its_own(api, monkeypatch, tmp_path):
    """The portal sign-in owns the only credential file; this client writes none.

    Unlike NeatOps, which keeps a session file of its own, this client holds its
    token on the instance. Proved by giving the process a home of its own and
    watching every write, rather than by naming the ways a file could be opened.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(arthas, "_json_request",
                        lambda *a, **k: (200, {"access_token": ACCESS, "expires_in": 3600}))
    written = []
    real_open = builtins.open

    def watched_open(path, mode="r", *args, **kwargs):
        if any(flag in mode for flag in ("w", "a", "x", "+")):
            written.append(str(path))
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", watched_open)
    monkeypatch.setattr(arthas.os, "open",
                        Mock(side_effect=AssertionError("Arthas opened a file descriptor")))

    assert api.access_token() == ACCESS
    assert api._token == ACCESS  # on the instance, and nowhere else
    assert written == []
    assert list(tmp_path.iterdir()) == []


def test_an_unreachable_tenant_is_not_reported_as_an_unreachable_devkit_service(api,
                                                                                 monkeypatch):
    """The token exchange talks to the Developer Portal's tenant, not to Arthas."""
    monkeypatch.setattr(tls, "request", Mock(side_effect=requests.RequestException()))

    with pytest.raises(CloudExError, match="The Developer Portal is unavailable"):
        api.access_token()


def test_an_unreachable_devkit_service_says_so(api, monkeypatch, exchanged):
    """And a read of the service itself still names the service."""
    monkeypatch.setattr(arthas, "_json_request", Mock(side_effect=[
        (200, {"access_token": ACCESS, "expires_in": 3600}),
        CloudExError("Arthas is unavailable; check your connection and retry"),
    ]))

    with pytest.raises(CloudExError, match="Arthas is unavailable"):
        api.call("GET", "/devkit-requests")


@pytest.mark.parametrize("status", sorted(arthas.TRANSIENT_TOKEN_STATUSES))
def test_a_rate_limit_or_an_outage_is_not_called_a_refusal(api, monkeypatch, status):
    """429 and 5xx say nothing about which audiences this client may ask for, and
    naming the audience would send the developer after a configuration that is
    fine. They are told to retry instead."""
    monkeypatch.setattr(arthas, "_json_request", lambda *a, **k: (status, {}))

    with pytest.raises(CloudExError) as failure:
        api.access_token()
    message = str(failure.value)
    assert "HTTP {}".format(status) in message
    assert "retry shortly" in message
    assert AUDIENCE not in message
    assert "--key-file" not in message
    assert not isinstance(failure.value, LoginRequired)


@pytest.mark.parametrize("status,payload", [
    (403, {"error": "access_denied"}),
    (400, {"error": "invalid_request"}),
    (401, {"error": "invalid_client"}),
])
def test_a_refusal_by_the_tenant_still_names_the_audience(api, monkeypatch, status, payload):
    """The permanent case keeps the message that names what is missing."""
    monkeypatch.setattr(arthas, "_json_request", lambda *a, **k: (status, payload))

    with pytest.raises(CloudExError) as failure:
        api.access_token()
    assert AUDIENCE in str(failure.value)
    assert "--key-file" in str(failure.value)


def test_a_transient_status_is_read_before_the_body(api, monkeypatch):
    """A failing proxy can return anything; a 503 does not establish that the
    stored sign-in is spent, so it must not force a browser sign-in."""
    monkeypatch.setattr(arthas, "_json_request",
                        lambda *a, **k: (503, {"error": "invalid_grant"}))

    with pytest.raises(CloudExError) as failure:
        api.access_token()
    assert "retry shortly" in str(failure.value)
    assert not isinstance(failure.value, LoginRequired)


@pytest.mark.parametrize("section", ["arthas-prod", "arthas-dev"])
def test_the_packaged_configuration_reads_the_developer_surface_on_the_activation_host(section):
    """Arthas puts /v1/* behind staff sign-in and denies the unauthenticated.

    Only the activation host is matched ahead of that rule, and its nginx passes
    /v1/developer/ to the service and nothing else. The console origin a DevKit's
    key carries serves the tunnel's /v1/p2p/ routes, and every call made here
    against it would be refused by the balancer before reaching the service.
    """
    from sima_cli.utils.config_loader import load_resource_config

    service = load_resource_config()["public"][section]

    assert service["api_url"].startswith("https://activation.")
    # And the audience stays the deployment's to publish, not ours to compile in.
    assert "audience" not in service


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
    """Sign-in is the flow `cloudex login` already uses, and runs before any spinner.

    Forced: this is reached only when the stored sign-in cannot authorize, and an
    unforced one would stop at a still-valid access token (#450).
    """
    portal.authenticate.side_effect = lambda: commands._arthas_login(portal)
    portal.connectable.return_value = ([], 0, True)

    result = _invoke(["connect"])

    assert result.exit_code == 0, result.output
    portal.login_external.assert_called_once_with(force=True, loginDocker=False)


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


def _jwt(audiences):
    """An access token whose `aud` claim can be read, as Auth0's are."""
    payload = base64.urlsafe_b64encode(json.dumps({"aud": audiences}).encode()).decode()
    return "header." + payload.rstrip("=") + ".signature"


# The audience the token actually carries ----------------------------------

@pytest.mark.parametrize("audiences", [AUDIENCE, [AUDIENCE], [AUDIENCE, "https://x/userinfo"]])
def test_a_token_naming_the_audience_is_accepted(api, monkeypatch, audiences):
    token = _jwt(audiences)
    monkeypatch.setattr(arthas, "_json_request",
                        lambda *a, **k: (200, {"access_token": token, "expires_in": 3600}))

    assert api.access_token() == token


@pytest.mark.parametrize("audiences", [
    "https://docs.sima.ai", ["https://docs.sima.ai", "https://x/userinfo"], [],
])
def test_a_token_for_another_audience_is_refused_by_name(api, monkeypatch, audiences):
    """Asking is not getting: a tenant that was never told about this API can
    answer with a token for the audience the sign-in was originally for, which
    every developer route would refuse. Catch it here, not as a bare 401."""
    monkeypatch.setattr(arthas, "_json_request",
                        lambda *a, **k: (200, {"access_token": _jwt(audiences),
                                               "expires_in": 3600}))

    with pytest.raises(CloudExError) as failure:
        api.access_token()
    assert AUDIENCE in str(failure.value)
    assert "--key-file" in str(failure.value)
    assert not isinstance(failure.value, LoginRequired)


def test_an_opaque_token_is_left_for_the_service_to_judge(api, monkeypatch):
    """No `aud` to read is not evidence of the wrong audience."""
    monkeypatch.setattr(arthas, "_json_request",
                        lambda *a, **k: (200, {"access_token": "opaque", "expires_in": 3600}))

    assert api.access_token() == "opaque"


# A rotated refresh token --------------------------------------------------

@pytest.mark.parametrize("returned", [None, REFRESH, "", 7])
def test_a_tenant_that_rotates_nothing_writes_nothing(api, monkeypatch, returned):
    """Rotation off is every tenant that leaves it off, and costs them no write."""
    tokens = {"access_token": ACCESS, "expires_in": 3600}
    if returned is not None:
        tokens["refresh_token"] = returned
    monkeypatch.setattr(arthas, "_json_request", lambda *a, **k: (200, tokens))
    written = Mock(side_effect=AssertionError("Arthas rewrote portal credentials"))
    monkeypatch.setattr(arthas, "_rewrite_portal_tokens", written)

    api.access_token()

    written.assert_not_called()


# Rows hold whatever the service sent ---------------------------------------

@pytest.mark.parametrize("name", [
    "Modalix [/8GB]",      # a closing-tag shape, which raised MarkupError
    "Standard [dim]edge",  # a real style name, which was silently swallowed
    "Standard [16GB]",
])
def test_a_bracketed_profile_name_is_shown_rather_than_read_as_markup(connect, portal, name):
    """Profiles and board types are named by operators, so brackets are ordinary."""
    portal.connectable.return_value = ([_grant(profile_name=name)], 0, True)

    result = _invoke(["connect"])

    assert result.exit_code == 0, result.output
    assert name in result.output
    portal.key.assert_called_once_with(GRANT)


@pytest.mark.parametrize("field,value", [
    ("profile_name", 7),
    ("hardware_type", {"value": "16 GB", "received_at": "2026-11-30T09:00:00Z"}),
    ("state", 1),
    ("hardware_type", ["16 GB"]),
])
def test_a_field_that_is_not_text_does_not_break_the_listing(connect, portal, field, value):
    """A listing that cannot be drawn leaves the developer with no way in at all."""
    portal.connectable.return_value = ([_grant(**{field: value})], 0, True)

    result = _invoke(["connect"])

    assert result.exit_code == 0, result.output
    portal.key.assert_called_once_with(GRANT)


def test_a_truncated_listing_with_nothing_connectable_does_not_claim_there_is_nothing(
        connect, portal):
    """Said before the empty case, which would otherwise be a false statement."""
    portal.connectable.return_value = ([], 0, False)

    result = _invoke(["connect"])

    assert result.exit_code == 0, result.output
    assert "most recent DevKits only" in result.output


# How the rotated token is written -----------------------------------------

@pytest.fixture
def portal_tokens(monkeypatch, tmp_path):
    """A real portal token file, at the mode portal sign-in leaves it."""
    path = tmp_path / ".tokens.json"
    stored = {"access_token": "docs-token", "refresh_token": REFRESH, "expires_in": 86400}
    path.write_text(json.dumps(stored))
    path.chmod(0o600)
    monkeypatch.setattr("sima_cli.auth.auth0.TOKEN_FILE", str(path))
    monkeypatch.setattr("sima_cli.auth.auth0.load_tokens", lambda: json.loads(path.read_text()))
    return path


def _rotating(monkeypatch, rotated="rotated-refresh-token"):
    monkeypatch.setattr(arthas, "_json_request", lambda *a, **k: (200, {
        "access_token": ACCESS, "expires_in": 3600, "refresh_token": rotated}))


def test_a_rotated_token_is_written_whole_and_keeps_the_other_fields(api, monkeypatch,
                                                                     portal_tokens):
    _rotating(monkeypatch)

    api.access_token()

    assert json.loads(portal_tokens.read_text()) == {
        "access_token": "docs-token", "refresh_token": "rotated-refresh-token",
        "expires_in": 86400,
    }


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")
@pytest.mark.parametrize("mode", [
    0o600,
    # What `auth0.save_tokens` actually leaves behind: a plain open(), so
    # 0666 & ~umask. mkstemp creates at 0600, so a mode that is NOT 0600 is the
    # only one that can observe whether the original's is carried across.
    0o640,
    0o644,
])
def test_a_rotated_token_does_not_change_the_files_permissions(api, monkeypatch, portal_tokens,
                                                               mode):
    """A replace-by-rename must not hand the portal's credential a fresh mode."""
    portal_tokens.chmod(mode)
    _rotating(monkeypatch)

    api.access_token()

    assert stat.S_IMODE(portal_tokens.stat().st_mode) == mode


def test_the_write_leaves_no_temporary_file_behind(api, monkeypatch, portal_tokens):
    _rotating(monkeypatch)

    api.access_token()

    assert sorted(path.name for path in portal_tokens.parent.iterdir()) == [
        portal_tokens.name, portal_tokens.name + ".lock"]


def test_a_write_that_fails_still_hands_over_the_devkit(api, monkeypatch, portal_tokens):
    """The exchange already succeeded; only a later command pays, with one sign-in."""
    _rotating(monkeypatch)
    monkeypatch.setattr(arthas, "_rewrite_portal_tokens",
                        Mock(side_effect=OSError("read-only file system")))
    warnings = []
    api.on_warning = warnings.append

    assert api.access_token() == ACCESS
    assert len(warnings) == 1
    assert str(portal_tokens) in warnings[0]
    assert "rotated-refresh-token" not in warnings[0]


def test_a_failed_write_is_survivable_with_nobody_listening(api, monkeypatch, portal_tokens):
    _rotating(monkeypatch)
    monkeypatch.setattr(arthas, "_rewrite_portal_tokens", Mock(side_effect=OSError()))

    assert api.access_token() == ACCESS


def test_the_rotated_value_never_reaches_the_terminal(connect, monkeypatch, portal_tokens):
    """A credential in command output is a credential in a terminal scrollback.

    Driven through the real client and the real warning, with a rotation that
    happens and a write that fails, because a mocked client warns about nothing.
    """
    monkeypatch.setattr(arthas, "_local_configuration", lambda: dict(LOCAL))
    monkeypatch.setattr(arthas, "_published_audience", lambda *_a: AUDIENCE)
    monkeypatch.setattr(arthas, "_json_request", Mock(side_effect=[
        (200, {"access_token": ACCESS, "expires_in": 3600,
               "refresh_token": "rotated-refresh-token"}),
        (200, _page([])),
    ]))
    monkeypatch.setattr(arthas, "_rewrite_portal_tokens", Mock(side_effect=OSError()))

    result = _invoke(["connect"])

    assert result.exit_code == 0, result.output
    assert "Could not record the refreshed Developer Portal sign-in" in result.output
    assert "rotated-refresh-token" not in result.output
    assert ACCESS not in result.output
    assert REFRESH not in result.output


def test_an_interrupted_write_leaves_the_sign_in_intact(api, monkeypatch, portal_tokens):
    """Why this is a rename and not a truncating write: a half-written token
    file locks the developer out of every sima-cli command, not just this one."""
    before = portal_tokens.read_bytes()
    _rotating(monkeypatch)
    monkeypatch.setattr(arthas.os, "replace", Mock(side_effect=OSError("interrupted")))
    warnings = []
    api.on_warning = warnings.append

    assert api.access_token() == ACCESS
    assert portal_tokens.read_bytes() == before
    assert len(warnings) == 1
    assert sorted(path.name for path in portal_tokens.parent.iterdir()) == [
        portal_tokens.name, portal_tokens.name + ".lock"]


def test_a_rotated_token_is_kept_even_when_the_audience_is_refused(api, monkeypatch,
                                                                   portal_tokens):
    """The defect this guards: a rotating tenant kills the token the moment it
    answers 200, and a wrong-audience answer is the expected one until the
    tenant offers this audience. Refusing and discarding in the same breath
    would burn the developer's portal sign-in on every single attempt."""
    monkeypatch.setattr(arthas, "_json_request", lambda *a, **k: (200, {
        "access_token": _jwt("https://docs.sima.ai"), "expires_in": 3600,
        "refresh_token": "rotated-refresh-token"}))

    with pytest.raises(CloudExError, match="will not issue"):
        api.access_token()

    assert json.loads(portal_tokens.read_text())["refresh_token"] == "rotated-refresh-token"


@pytest.mark.parametrize("tokens", [
    {"expires_in": 3600},
    {"access_token": ACCESS, "expires_in": 0},
])
def test_a_rotated_token_is_kept_even_when_the_answer_is_unusable(api, monkeypatch,
                                                                  portal_tokens, tokens):
    monkeypatch.setattr(arthas, "_json_request",
                        lambda *a, **k: (200, dict(tokens, refresh_token="rotated")))

    with pytest.raises(CloudExError):
        api.access_token()

    assert json.loads(portal_tokens.read_text())["refresh_token"] == "rotated"


@pytest.mark.parametrize("payload", ['"a string"', "[1,2]", "17", "null"])
def test_a_token_whose_payload_is_not_an_object_is_left_to_the_service(api, monkeypatch,
                                                                       payload):
    """A JWT-shaped token carrying valid JSON that is not an object read as a
    crash rather than a refusal."""
    encoded = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    token = "header." + encoded + ".signature"
    monkeypatch.setattr(arthas, "_json_request",
                        lambda *a, **k: (200, {"access_token": token, "expires_in": 3600}))

    assert api.access_token() == token


# A dead refresh token behind a live access token (#450) --------------------

def test_a_revoked_refresh_token_is_replaced_even_while_the_access_token_lives(
        connect, monkeypatch, tmp_path):
    """The exchange asks with the refresh token and nothing else, so it reports
    `invalid_grant` while the cached access token may be valid for hours --
    after a revocation, or after a rotated token this process failed to persist.

    An unforced sign-in short-circuits on that live access token, in two
    separate places, and leaves the dead refresh token on disk; the exchange
    then fails a second time on the same credential and the automatic sign-in
    this command promises never happens.
    """
    path = tmp_path / ".tokens.json"
    path.write_text(json.dumps({"access_token": "docs-token", "refresh_token": "revoked",
                                "expires_in": 86400, "timestamp": time.time()}))
    monkeypatch.setattr("sima_cli.auth.auth0.TOKEN_FILE", str(path))
    monkeypatch.setattr("sima_cli.auth.auth0.load_tokens",
                        lambda: json.loads(path.read_text()))
    monkeypatch.setattr(arthas, "_local_configuration", lambda: dict(LOCAL))
    monkeypatch.setattr(arthas, "_published_audience", lambda *_a: AUDIENCE)

    def portal_login(force=False, loginDocker=True):
        # What the real one does: unforced, a live access token means "already
        # signed in" and the refresh token is never touched.
        if force:
            path.write_text(json.dumps({"access_token": "docs-token",
                                        "refresh_token": "reissued",
                                        "expires_in": 86400, "timestamp": time.time()}))
        return object()

    monkeypatch.setattr("sima_cli.auth.devportal.login_external", portal_login)

    def exchange(method, url, **kwargs):
        if url.endswith("/oauth/token"):
            if kwargs["data"]["refresh_token"] == "revoked":
                return 403, {"error": "invalid_grant"}
            return 200, {"access_token": ACCESS, "expires_in": 3600}
        return 200, _page([])

    monkeypatch.setattr(arthas, "_json_request", exchange)

    result = _invoke(["connect"])

    assert result.exit_code == 0, result.output
    assert "Signed in to the Developer Portal." in result.output
    assert NO_DEVKITS in result.output
    assert json.loads(path.read_text())["refresh_token"] == "reissued"


@pytest.mark.parametrize("change", ["login", "logout", "rotation"])
def test_exchange_does_not_overwrite_a_session_changed_while_pending(
        api, monkeypatch, portal_tokens, change):
    from sima_cli.auth import auth0

    # Use the real missing-file behavior; the fixture's reader assumes existence.
    monkeypatch.setattr(auth0, "load_tokens", lambda: (
        json.loads(portal_tokens.read_text()) if portal_tokens.exists() else None))
    newer = {"access_token": "new-account-access", "refresh_token": "new-account-refresh",
             "expires_in": 3600}

    def exchange(*args, **kwargs):
        assert kwargs["data"]["refresh_token"] == REFRESH
        if change == "login":
            auth0.save_tokens(newer)
        elif change == "logout":
            auth0.clear_external_login_state()
        else:
            api._keep_rotated_refresh_token(REFRESH, newer["refresh_token"])
        return 200, {"access_token": ACCESS, "expires_in": 3600,
                     "refresh_token": "late-rotated-refresh"}

    monkeypatch.setattr(arthas, "_json_request", exchange)

    assert api.access_token() == ACCESS
    if change == "logout":
        assert not portal_tokens.exists()
    elif change == "login":
        assert json.loads(portal_tokens.read_text()) == newer
    else:
        assert json.loads(portal_tokens.read_text())["refresh_token"] == newer["refresh_token"]


def test_a_nested_credential_write_is_not_absorbed_as_a_failed_write(api, monkeypatch,
                                                                     portal_tokens):
    """This path files OSError, ValueError and TypeError as a write that did not
    happen, warns and carries on -- right for a full disk, wrong for a
    programming mistake, which must not be able to reach a release quietly."""
    from sima_cli.auth import auth0
    from sima_cli.auth.token_lock import NestedCredentialWrite, token_file_lock

    _rotating(monkeypatch)

    def writer_that_locks_again(_tokens):
        with token_file_lock(auth0.TOKEN_FILE):  # the mistake the guard names
            pass

    monkeypatch.setattr(arthas, "_rewrite_portal_tokens", writer_that_locks_again)
    warnings = []
    api.on_warning = warnings.append

    with pytest.raises(NestedCredentialWrite):
        api.access_token()

    assert warnings == []


# A credential another process rotated mid-flight ---------------------------

def _invalid_grant():
    return 403, {"error": "invalid_grant"}


def test_a_token_another_process_rotated_is_picked_up_without_a_browser(api, monkeypatch,
                                                                        portal_tokens):
    """Two `cloudex connect` processes can read one refresh token and both send
    it; the second is refused because the first rotated it. The replacement is
    already on disk, so re-read and use it rather than opening a browser."""
    attempts = []

    def exchange(_method, _url, **kwargs):
        sent = kwargs["data"]["refresh_token"]
        attempts.append(sent)
        if sent == REFRESH:
            # The other process has just written its replacement.
            portal_tokens.write_text(json.dumps({"access_token": "docs-token",
                                                 "refresh_token": "rotated-by-the-other",
                                                 "expires_in": 86400}))
            return _invalid_grant()
        return 200, {"access_token": ACCESS, "expires_in": 3600}

    monkeypatch.setattr(arthas, "_json_request", exchange)
    api.on_login_required = Mock(side_effect=AssertionError("asked for a browser sign-in"))

    assert api.access_token() == ACCESS
    assert attempts == [REFRESH, "rotated-by-the-other"]


def test_an_unchanged_credential_is_not_sent_twice(api, monkeypatch, portal_tokens):
    """Re-sending a token the file still holds would only fail the same way."""
    request = Mock(return_value=_invalid_grant())
    monkeypatch.setattr(arthas, "_json_request", request)

    with pytest.raises(LoginRequired, match="sign-in expired"):
        api.access_token()
    assert request.call_count == 1


def test_the_retry_happens_at_most_once(api, monkeypatch, portal_tokens):
    """A rotation racing every attempt must not retry for ever.

    The fake refuses a third exchange rather than letting one happen, because a
    retry written as a loop would spin here for ever and hang this suite instead
    of failing it.
    """
    attempts = []

    def exchange(_method, _url, **kwargs):
        attempts.append(kwargs["data"]["refresh_token"])
        assert len(attempts) <= 2, "the exchange retried more than once: {}".format(attempts)
        portal_tokens.write_text(json.dumps({"refresh_token": "rotated-{}".format(
            len(attempts)), "expires_in": 86400}))
        return _invalid_grant()

    monkeypatch.setattr(arthas, "_json_request", exchange)

    with pytest.raises(LoginRequired, match="sign-in expired"):
        api.access_token()
    assert attempts == [REFRESH, "rotated-1"]


def test_a_logout_mid_flight_is_not_retried_around(api, monkeypatch, portal_tokens):
    """There is no credential left to retry with, and recreating one would undo
    the logout the developer asked for."""
    from sima_cli.auth import auth0

    monkeypatch.setattr(auth0, "load_tokens", lambda: (
        json.loads(portal_tokens.read_text()) if portal_tokens.exists() else None))
    attempts = []

    def exchange(_method, _url, **kwargs):
        attempts.append(kwargs["data"]["refresh_token"])
        portal_tokens.unlink()
        return _invalid_grant()

    monkeypatch.setattr(arthas, "_json_request", exchange)

    with pytest.raises(LoginRequired, match="sign-in expired"):
        api.access_token()
    assert attempts == [REFRESH]
    assert not portal_tokens.exists()


# Asking for, listing and giving back a DevKit (#491) -----------------------

PROFILE_ID = "0b8c7a40-1111-4222-8333-944444444444"
OTHER_PROFILE_ID = "0b8c7a40-5555-4666-8777-988888888888"


def _allowance(**extra):
    allowance = {"entitled": True, "device_access": True, "max_at_once": 2, "max_days": 7,
                 "permitted_profile_ids": [PROFILE_ID],
                 "permitted_profiles": [{"id": PROFILE_ID, "name": "Standard",
                                         "hardware_type": "16 GB"}],
                 "counted": 0}
    allowance.update(extra)
    return allowance


def test_a_request_posts_the_profile_and_period_as_arthas_takes_them(api, exchanged):
    request = exchanged((201, _grant(state="requested")))

    created = api.request_devkit(PROFILE_ID, 5)

    assert created["state"] == "requested"
    assert request.call_args.args == ("POST", API_URL + "/v1/developer/devkit-requests")
    assert request.call_args.kwargs["json"] == {"environment_profile_id": PROFILE_ID,
                                                "period_days": 5}


def test_a_release_posts_an_empty_body_which_arthas_requires(api, exchanged):
    request = exchanged((200, _grant(state="ended", end_reason="released_by_you")))

    api.release(GRANT)

    assert request.call_args.args == (
        "POST", API_URL + "/v1/developer/devkit-requests/{}/release".format(GRANT))
    assert request.call_args.kwargs["json"] == {}


def test_a_read_sends_no_body(api, exchanged):
    request = exchanged((200, _allowance()))

    api.allowance()

    assert request.call_args.args == ("GET", API_URL + "/v1/developer/device-allowance")
    assert "json" not in request.call_args.kwargs


@pytest.mark.parametrize("status,code,message", [
    (409, "device_quota_reached", "You already have 2 of the 2 DevKits your account allows at "
                                  "once, counting requests still waiting. Release one before "
                                  "asking for another."),
    (409, "device_access_not_granted", "Your account doesn't include DevKit access, so this "
                                       "request can't be sent."),
    (409, "entitlement_profile_not_permitted", "Your account doesn't include that profile."),
    (422, "validation_failed", "A DevKit period is between 1 and 7 days."),
    (503, "sdk_command_not_published", "This DevKit can't be released right now."),
])
def test_a_refusal_is_shown_in_arthas_own_words(api, exchanged, status, code, message):
    exchanged((status, {"error": {"code": code, "message": message}}))

    with pytest.raises(CloudExError) as failure:
        api.request_devkit(PROFILE_ID, 3)

    assert str(failure.value) == message


@pytest.mark.parametrize("call", [
    lambda api: api.allowance(),
    lambda api: api.request_devkit(PROFILE_ID, 3),
])
def test_a_missing_route_is_not_called_someone_elses_devkit(api, exchanged, call):
    exchanged((404, {}))

    with pytest.raises(CloudExError) as failure:
        call(api)

    assert "not one of yours" not in str(failure.value)
    assert "HTTP 404" in str(failure.value)


def test_a_worded_404_outside_a_lookup_is_shown_as_it_stands(api, exchanged):
    exchanged((404, {"error": {"code": "profile_not_found", "message": "No such profile."}}))

    with pytest.raises(CloudExError) as failure:
        api.request_devkit(PROFILE_ID, 3)

    assert str(failure.value) == "No such profile."


def test_a_refusal_without_an_envelope_stays_generic(api, exchanged):
    exchanged((409, {"detail": "something else", "key": KEY}))

    with pytest.raises(CloudExError) as failure:
        api.request_devkit(PROFILE_ID, 3)

    assert "HTTP 409" in str(failure.value)
    assert KEY not in str(failure.value)


@pytest.fixture
def leasing(portal, monkeypatch):
    """The command surface over a signed-in client that offers one profile."""
    monkeypatch.setenv("COLUMNS", "200")
    portal.allowance.return_value = _allowance()
    portal.request_devkit.return_value = _grant(state="requested", period_days=3,
                                                id=GRANT)
    portal.devkits.return_value = ([], True)
    monkeypatch.setattr(commands, "NeatOps",
                        Mock(side_effect=AssertionError("An external command reached Vulcan")))
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: False)
    return portal


def test_request_asks_arthas_for_the_only_profile_and_says_it_waits(leasing):
    result = _invoke(["request"])

    assert result.exit_code == 0, result.output
    leasing.authenticate.assert_called_once_with()
    leasing.request_devkit.assert_called_once_with(PROFILE_ID, 3)
    assert "Request sent" in result.output
    assert "waiting for an operator" in result.output
    # Sent is not ready: nothing here may claim a DevKit before Arthas does.
    assert "DevKit ready" not in result.output


def test_request_against_staging_points_every_suggestion_at_staging(leasing, monkeypatch):
    monkeypatch.delenv("USE_STAGING_DEV_PORTAL", raising=False)
    from sima_cli.auth import devportal
    seen = {}

    def request_devkit(profile_id, days):
        seen["variable"] = os.environ.get("USE_STAGING_DEV_PORTAL")
        seen["portal"] = devportal.DEV_PORTAL
        return _grant(state="requested", period_days=days, id=GRANT)

    leasing.request_devkit.side_effect = request_devkit

    result = _invoke(["request", "--environment", "staging", "--days", "2"])

    assert result.exit_code == 0, result.output
    assert seen == {"variable": "true", "portal": "https://community-dev.sima.ai"}
    # Scoped to the command: nothing after it in the process is left on staging.
    assert "USE_STAGING_DEV_PORTAL" not in os.environ
    assert devportal.DEV_PORTAL == "https://community.sima.ai"
    leasing.request_devkit.assert_called_once_with(PROFILE_ID, 2)
    assert "sima-cli cloudex devices --environment staging" in result.output
    assert "sima-cli cloudex connect --environment staging" in result.output


def test_a_request_granted_at_once_suggests_connecting_and_does_not_connect(leasing, connect):
    leasing.request_devkit.return_value = _grant(state="ready")

    result = _invoke(["request"])

    assert result.exit_code == 0, result.output
    assert "DevKit ready" in result.output
    assert "sima-cli cloudex connect" in result.output
    connect.assert_not_called()


def test_request_chooses_a_named_profile_case_blind(leasing):
    leasing.allowance.return_value = _allowance(permitted_profiles=[
        {"id": PROFILE_ID, "name": "Standard", "hardware_type": "16 GB"},
        {"id": OTHER_PROFILE_ID, "name": "Large", "hardware_type": "32 GB"},
    ])

    result = _invoke(["request", "--profile", "large", "--days", "1"])

    assert result.exit_code == 0, result.output
    leasing.request_devkit.assert_called_once_with(OTHER_PROFILE_ID, 1)


def test_request_prompts_for_a_profile_and_days_in_a_terminal(leasing, monkeypatch):
    leasing.allowance.return_value = _allowance(max_days=4, permitted_profiles=[
        {"id": PROFILE_ID, "name": "Standard", "hardware_type": "16 GB"},
        {"id": OTHER_PROFILE_ID, "name": "Large", "hardware_type": "32 GB"},
    ])
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)

    result = _invoke(["request"], input="2\n4\n")

    assert result.exit_code == 0, result.output
    assert "Large" in result.output and "Standard" in result.output
    leasing.request_devkit.assert_called_once_with(OTHER_PROFILE_ID, 4)


def test_request_without_a_terminal_and_several_profiles_asks_for_profile(leasing):
    leasing.allowance.return_value = _allowance(permitted_profiles=[
        {"id": PROFILE_ID, "name": "Standard", "hardware_type": "16 GB"},
        {"id": OTHER_PROFILE_ID, "name": "Large", "hardware_type": "32 GB"},
    ])

    result = _invoke(["request"])

    assert result.exit_code != 0
    assert "--profile" in result.output
    leasing.request_devkit.assert_not_called()


@pytest.mark.parametrize("allowance,arguments,words", [
    (_allowance(entitled=False, device_access=False, permitted_profiles=[], max_days=0,
                max_at_once=0), [], "can't request a DevKit yet"),
    (_allowance(device_access=False), [], "doesn't include DevKit access"),
    (_allowance(permitted_profiles=[]), [], "No DevKit profile is offered"),
    (_allowance(counted=2), [], "You already have 2 of the 2 DevKits"),
    (_allowance(max_days=3), ["--days", "5"], "allows at most 3"),
    (_allowance(), ["--profile", "Huge"], "No profile offered to you is called Huge"),
])
def test_request_refuses_in_words_before_asking_arthas(leasing, allowance, arguments, words):
    leasing.allowance.return_value = allowance

    result = _invoke(["request"] + arguments)

    assert result.exit_code != 0
    assert words in result.output
    leasing.request_devkit.assert_not_called()


def test_request_leaves_an_unstated_access_field_to_arthas(leasing):
    allowance = _allowance()
    del allowance["entitled"], allowance["device_access"]
    leasing.allowance.return_value = allowance

    result = _invoke(["request"])

    assert result.exit_code == 0, result.output
    leasing.request_devkit.assert_called_once_with(PROFILE_ID, 3)


def test_request_reports_the_period_arthas_recorded(leasing):
    leasing.request_devkit.return_value = _grant(state="requested", period_days=5, id=GRANT)

    result = _invoke(["request", "--days", "7"])

    assert result.exit_code == 0, result.output
    assert "for 5 days" in result.output
    assert "for 7 days" not in result.output


def test_request_shows_arthas_refusal_as_it_stands(leasing):
    leasing.request_devkit.side_effect = CloudExError("Arthas's own sentence.")

    result = _invoke(["request"])

    assert result.exit_code != 0
    assert "Arthas's own sentence." in result.output


def test_request_refuses_vulcan_options_without_internal_and_arthas_options_with_it(leasing):
    external = _invoke(["request", "--device", "x"])
    internal = _invoke(["request", "--profile", "Standard"], internal=True)

    assert external.exit_code != 0 and "require -i" in external.output
    assert internal.exit_code != 0 and "cannot be used with -i" in internal.output
    leasing.request_devkit.assert_not_called()


def test_devices_lists_waiting_granted_and_ended_requests(leasing):
    leasing.devkits.return_value = ([
        _grant(state="requested", id="aaaaaaaa-0000-0000-0000-000000000000"),
        _grant(state="ready", id="bbbbbbbb-0000-0000-0000-000000000000",
               approved_period_days=5),
        _grant(state="ended", end_reason="released_by_you",
               id="cccccccc-0000-0000-0000-000000000000"),
        _grant(state="declined", decline_note="No [boards] this week",
               id="dddddddd-0000-0000-0000-000000000000"),
    ], True)

    result = _invoke(["devices"])

    assert result.exit_code == 0, result.output
    for prefix in ("aaaaaaaa", "bbbbbbbb", "cccccccc", "dddddddd"):
        assert prefix in result.output
    assert "requested" in result.output
    assert "released by you" in result.output
    assert "No [boards] this week" in result.output
    assert "sima-cli cloudex connect" in result.output
    # Given back early: when it ended, not the term it would have run to.
    assert "2026-11-21 09:00 UTC" in result.output
    assert result.output.count("2026-12-05 10:00 UTC") == 1


def test_devices_says_plainly_when_nothing_was_asked(leasing):
    result = _invoke(["devices"])

    assert result.exit_code == 0, result.output
    assert "You have not asked for a DevKit yet" in result.output


def test_release_by_prefix_disconnects_the_local_tunnel_first(leasing, monkeypatch):
    leasing.devkits.return_value = ([_grant(state="connected")], True)
    leasing.release.return_value = _grant(state="ended", end_reason="released_by_you")
    order = []
    monkeypatch.setattr(commands, "decode_key", Mock(return_value=PROFILE))
    store = Mock()
    store.list.return_value = [{"session_id": "s" * 32, "allocation_id": "a" * 32},
                               {"session_id": "t" * 32, "allocation_id": "b" * 32}]
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    monkeypatch.setattr(commands, "_authorize_tunnel_cleanup", Mock())
    monkeypatch.setattr(commands, "disconnect_session",
                        Mock(side_effect=lambda session, *_a, **_k: order.append(session["session_id"])))
    leasing.release.side_effect = lambda request_id: order.append(request_id) or _grant(
        state="ended", end_reason="released_by_you")

    leasing.devkit.return_value = _grant(state="connected", key=KEY)

    result = _invoke(["release", GRANT[:8]])

    assert result.exit_code == 0, result.output
    leasing.devkit.assert_called_once_with(GRANT)
    assert order == ["s" * 32, GRANT]
    assert "ended (released by you)" in result.output


def test_release_withdraws_a_waiting_request_without_reading_a_key(leasing, monkeypatch):
    leasing.devkits.return_value = ([_grant(state="requested")], True)
    leasing.release.return_value = _grant(state="ended", end_reason="withdrawn")
    monkeypatch.setattr(commands, "_store", Mock(return_value=Mock(list=Mock(return_value=[]))))

    result = _invoke(["release", GRANT])

    assert result.exit_code == 0, result.output
    leasing.devkit.assert_not_called()
    leasing.release.assert_called_once_with(GRANT)
    assert "ended (withdrawn)" in result.output


def test_release_keeps_the_devkit_while_its_tunnel_cannot_be_stopped(leasing, monkeypatch):
    leasing.devkits.return_value = ([_grant(state="connected")], True)
    leasing.devkit.return_value = _grant(state="connected", key=KEY)
    monkeypatch.setattr(commands, "decode_key", Mock(return_value=PROFILE))
    store = Mock()
    store.list.return_value = [{"session_id": "s" * 32, "allocation_id": "a" * 32}]
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    monkeypatch.setattr(commands, "_authorize_tunnel_cleanup", Mock())
    monkeypatch.setattr(commands, "disconnect_session", Mock(side_effect=CloudExError("sudo")))
    monkeypatch.setattr(commands, "disconnect_requires_admin", Mock(return_value=True))

    result = _invoke(["release", GRANT])

    assert result.exit_code != 0
    assert "still running" in result.output
    leasing.release.assert_not_called()


def test_release_refuses_an_unknown_or_ambiguous_prefix(leasing):
    leasing.devkits.return_value = ([_grant(), _grant(GRANT[:8] + "-ffff-ffff-ffff-ffffffffffff")], True)

    unknown = _invoke(["release", "deadbeef"])
    ambiguous = _invoke(["release", GRANT[:8]])

    assert unknown.exit_code != 0 and "No DevKit request of yours matches" in unknown.output
    assert ambiguous.exit_code != 0 and "ambiguous" in ambiguous.output
    leasing.release.assert_not_called()


def test_release_refuses_a_blank_id_rather_than_matching_every_request(leasing):
    # " " strips to an empty prefix, which every ID starts with: the one request
    # in the listing must not be released on it.
    leasing.devkits.return_value = ([_grant()], True)

    result = _invoke(["release", "  "])

    assert result.exit_code != 0
    assert "blank" in result.output
    leasing.release.assert_not_called()


def test_release_choices_call_only_a_waiting_request_waiting():
    granted = _grant(state="ready")
    del granted["ends_at"]

    waiting = commands._request_choice_label(_grant(state="requested"))
    no_term = commands._request_choice_label(granted)

    assert "· waiting ·" in waiting
    assert "waiting" not in no_term and "· — ·" in no_term


def test_release_without_an_id_or_a_terminal_asks_for_one(leasing):
    leasing.devkits.return_value = ([_grant()], True)

    result = _invoke(["release"])

    assert result.exit_code != 0
    assert "Provide a request ID" in result.output
    leasing.release.assert_not_called()


def test_release_offers_only_what_can_still_be_given_back(leasing, monkeypatch):
    leasing.devkits.return_value = ([
        _grant(state="ended", end_reason="term", id="cccccccc-0000-0000-0000-000000000000"),
        _grant(state="requested"),
    ], True)
    leasing.release.return_value = _grant(state="ended", end_reason="withdrawn")
    monkeypatch.setattr(commands, "_interactive_session_selection_available", lambda: True)
    monkeypatch.setattr(commands, "_store", Mock(return_value=Mock(list=Mock(return_value=[]))))
    offered = []

    def choose(choices, **_kwargs):
        offered.extend(choice["value"] for choice in choices)
        return set(offered)

    monkeypatch.setattr(commands, "_select_checkboxes", choose)

    result = _invoke(["release"])

    assert result.exit_code == 0, result.output
    assert offered == [GRANT]
    leasing.release.assert_called_once_with(GRANT)


@pytest.mark.parametrize("answer", [
    CloudExError("Arthas request failed (HTTP 503)"),
    _grant(state="connected"),  # granted, yet served without its key
])
def test_release_is_skipped_when_the_devkits_tunnel_cannot_be_identified(leasing, monkeypatch,
                                                                         answer):
    """Not knowing which tunnel is the DevKit's is not knowing there is none."""
    leasing.devkits.return_value = ([_grant(state="connected")], True)
    if isinstance(answer, Exception):
        leasing.devkit.side_effect = answer
    else:
        leasing.devkit.return_value = answer
    store = Mock()
    store.list.return_value = [{"session_id": "s" * 32, "allocation_id": "a" * 32}]
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    disconnect = Mock()
    monkeypatch.setattr(commands, "disconnect_session", disconnect)

    result = _invoke(["release", GRANT])

    assert result.exit_code != 0
    assert "Release skipped" in result.output
    leasing.release.assert_not_called()
    disconnect.assert_not_called()


def test_release_goes_ahead_when_no_tunnel_is_recorded_at_all(leasing, monkeypatch):
    leasing.devkits.return_value = ([_grant(state="connected")], True)
    leasing.devkit.side_effect = CloudExError("Arthas request failed (HTTP 503)")
    leasing.release.return_value = _grant(state="ended", end_reason="released_by_you")
    monkeypatch.setattr(commands, "_store", Mock(return_value=Mock(list=Mock(return_value=[]))))

    result = _invoke(["release", GRANT])

    assert result.exit_code == 0, result.output
    leasing.release.assert_called_once_with(GRANT)


def test_release_of_a_request_beyond_the_listing_reads_it_before_deciding(leasing, monkeypatch):
    """A full ID the capped listing did not reach has no state until it is read."""
    leasing.devkits.return_value = ([_grant(OTHER_GRANT)], False)
    leasing.devkit.return_value = _grant(state="connected", key=KEY)
    leasing.release.return_value = _grant(state="ended", end_reason="released_by_you")
    monkeypatch.setattr(commands, "decode_key", Mock(return_value=PROFILE))
    store = Mock()
    store.list.return_value = [{"session_id": "s" * 32, "allocation_id": "a" * 32}]
    monkeypatch.setattr(commands, "_store", Mock(return_value=store))
    monkeypatch.setattr(commands, "_authorize_tunnel_cleanup", Mock())
    disconnect = Mock()
    monkeypatch.setattr(commands, "disconnect_session", disconnect)

    result = _invoke(["release", GRANT])

    assert result.exit_code == 0, result.output
    leasing.devkit.assert_called_once_with(GRANT)
    assert disconnect.call_count == 1
    leasing.release.assert_called_once_with(GRANT)


def test_release_by_prefix_needs_a_full_id_when_the_listing_is_incomplete(leasing):
    # The prefix matches the one request read, but an unread one may share it.
    leasing.devkits.return_value = ([_grant()], False)

    result = _invoke(["release", GRANT[:8]])

    assert result.exit_code != 0
    assert "full request ID" in result.output
    leasing.devkit.assert_not_called()
    leasing.release.assert_not_called()


def test_release_by_full_id_still_works_when_the_listing_is_incomplete(leasing, monkeypatch):
    leasing.devkits.return_value = ([_grant(state="requested")], False)
    leasing.release.return_value = _grant(state="ended", end_reason="withdrawn")
    monkeypatch.setattr(commands, "_store", Mock(return_value=Mock(list=Mock(return_value=[]))))

    result = _invoke(["release", GRANT.upper()])

    assert result.exit_code == 0, result.output
    leasing.release.assert_called_once_with(GRANT)


@pytest.mark.parametrize("complete", [True, False])
def test_devices_shows_full_ids_when_release_needs_them(leasing, complete):
    # With an incomplete listing release takes only a full ID, so devices must
    # show one; a complete listing keeps the short prefix release accepts.
    leasing.devkits.return_value = ([_grant()], complete)

    result = _invoke(["devices"])

    assert result.exit_code == 0, result.output
    assert (GRANT in result.output) is not complete
    assert GRANT[:8] in result.output


def test_devices_full_ids_leave_the_table_readable_in_80_columns(leasing, monkeypatch):
    # The full IDs follow the table rather than widening its first column,
    # which would squeeze every other column down to an ellipsis.
    monkeypatch.setenv("COLUMNS", "80")
    leasing.devkits.return_value = ([_grant(state="requested")], False)

    result = _invoke(["devices"])

    assert result.exit_code == 0, result.output
    assert "Standard" in result.output and "requested" in result.output
    assert any(line.split()[:1] == [GRANT] for line in result.output.splitlines())
