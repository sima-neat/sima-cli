"""Arthas developer API: the DevKits already granted to the signed-in developer.

On Arthas a developer does not pick a board and cannot bring one into being.
They ask the Developer Portal for a profile and a number of days, an operator
approves and names the board, and from then on the grant is theirs for its
term. So this module only ever *reads* what they already hold -- there is no
"request a device" here, which is NeatOps' vocabulary and would be wrong.

**Nothing in this module writes to disk.** The Developer Portal sign-in owns
the only credential file this process keeps, and it is the one ``cloudex
login`` already writes; the access token for Arthas's own audience is derived
from the refresh token in it and kept in memory for the life of the command,
and a DevKit's CloudEx key is handed straight to ``decode_key`` without ever
reaching a file.

The access token must carry Arthas's API audience: the Developer Portal's own
audience authorizes documentation, not this service, and every developer route
refuses a token that does not name it.
"""

import os
import time

import requests

from .client import CloudExError, LoginRequired, https_origin

API_PATH = "/v1/developer"
# The states whose grant may be connected to: `ready` for a grant waiting for
# its first connection, `connected` so a dropped session is resumed by running
# the same command again. The key is reusable for the whole term.
CONNECTABLE_STATES = ("ready", "connected")
WAITING_STATE = "requested"
# Rows a developer holds are few, but declined and ended requests accumulate
# ahead of a long-running grant in a newest-first page, so the listing follows
# cursors instead of reading only the first page. The cap keeps a runaway
# cursor from looping; a developer who reaches it is told the list is partial.
PAGE_LIMIT = 100
MAX_PAGES = 20
# Enough to cover a connection attempt without re-asking Auth0 mid-command,
# and short enough that a long-lived process does not hold a stale token.
TOKEN_SAFETY_MARGIN_SECONDS = 60


def _json_request(method, url, *, timeout=20, **kwargs):
    try:
        response = requests.request(method, url, timeout=timeout, allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise CloudExError("Arthas is unavailable; check your connection and retry") from None
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return response.status_code, payload


def _auth_configuration():
    """The Developer Portal sign-in this CLI already uses, and the Arthas it pairs with.

    Imported here rather than at module scope so the CloudEx commands keep
    loading on a host whose Developer Portal configuration is unreadable, and
    so tests can patch the portal functions where they are defined.
    """
    from sima_cli.auth.auth0 import get_auth_config
    from sima_cli.utils.config_loader import load_resource_config

    config = load_resource_config()
    staging = os.getenv("USE_STAGING_DEV_PORTAL", "false").lower() in ("1", "true", "yes")
    # One switch for both halves: a token from the staging tenant is refused by
    # production Arthas and the other way round, so the service follows the
    # tenant rather than a selector of its own.
    service = config.get("public", {}).get("arthas-dev" if staging else "arthas-prod", {})
    if not isinstance(service, dict):
        service = {}
    auth = get_auth_config()
    if not auth.get("CLIENT_ID") or not auth.get("TOKEN_URL"):
        raise CloudExError("Developer Portal sign-in is not configured in this sima-cli build")
    return {
        "api_url": https_origin(service.get("api_url"),
                                "Arthas is not configured in this sima-cli build"),
        "audience": https_origin(service.get("audience"),
                                 "Arthas is not configured in this sima-cli build"),
        "client_id": auth["CLIENT_ID"],
        "token_url": auth["TOKEN_URL"],
    }


def reported_value(field):
    """The value out of a reported-observation field, or None where there is none.

    Arthas renders an observation as the value and the two timestamps that
    belong to it. Only the value is shown here -- a software release does not
    age the way a reading does -- and the field is absent, never null, wherever
    nothing has been reported.
    """
    if isinstance(field, dict):
        value = field.get("value")
        return value if isinstance(value, str) and value else None
    return field if isinstance(field, str) and field else None


class Arthas:
    """Read-only client for the developer's own DevKit grants.

    The token lives in this instance and nowhere else, so one command's sign-in
    is not inherited by the next invocation of sima-cli -- the Developer Portal
    credentials are.
    """

    def __init__(self, on_login_required=None):
        self.config = None
        self.on_login_required = on_login_required
        self._login_attempted = False
        self._token = None
        self._token_expires_at = 0.0

    def configuration(self):
        if self.config is None:
            self.config = _auth_configuration()
        return self.config

    def _portal_refresh_token(self):
        from sima_cli.auth.auth0 import load_tokens

        tokens = load_tokens() or {}
        refresh = tokens.get("refresh_token")
        if not isinstance(refresh, str) or not refresh:
            raise LoginRequired("Sign in first with sima-cli cloudex login")
        return refresh

    def access_token(self):
        """Exchange the Developer Portal refresh token for an Arthas-audience token.

        The token the portal sign-in stored names the documentation audience,
        which every developer route here refuses, so a token for this service's
        own audience is asked for each time one is needed and kept only in
        memory.
        """
        config = self.configuration()
        if self._token and self._token_expires_at > time.time() + TOKEN_SAFETY_MARGIN_SECONDS:
            return self._token
        refresh = self._portal_refresh_token()
        status, tokens = _json_request("POST", config["token_url"], data={
            "grant_type": "refresh_token",
            "client_id": config["client_id"],
            "refresh_token": refresh,
            "audience": config["audience"],
        })
        if status == 200:
            token = tokens.get("access_token")
            lifetime = tokens.get("expires_in")
            if not isinstance(token, str) or not token:
                raise CloudExError("Developer Portal sign-in did not return an access token")
            if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or lifetime <= 0:
                raise CloudExError("Developer Portal sign-in returned an invalid token lifetime")
            self._token = token
            self._token_expires_at = time.time() + lifetime
            return token
        if tokens.get("error") == "invalid_grant":
            raise LoginRequired("Developer Portal sign-in expired; run sima-cli cloudex login again")
        # Everything else at this point is the tenant refusing to issue a token
        # for this audience at all, which is a deployment fact rather than
        # anything the developer can fix by signing in again. Name the audience
        # so the refusal is diagnosable without the response body, which is not
        # printed here for the reason no backend body is.
        raise CloudExError(
            "The Developer Portal will not issue a token for {} (HTTP {}). This sima-cli "
            "cannot reach your DevKits until that audience is enabled for it; connect with "
            "sima-cli cloudex connect --key-file FILE meanwhile.".format(config["audience"], status)
        )

    def _authenticate(self):
        if self.on_login_required is None or self._login_attempted:
            raise LoginRequired("Sign in again with sima-cli cloudex login")
        self._login_attempted = True
        self._token = None
        self._token_expires_at = 0.0
        self.on_login_required(self)
        return self.access_token()

    def authenticate(self):
        """Hold a usable token, opening browser sign-in if there is none.

        Called before a command starts any progress display: sign-in prints a
        URL and waits for a browser, which a spinner would swallow.
        """
        try:
            return self.access_token()
        except LoginRequired:
            return self._authenticate()

    def call(self, method, path, params=None):
        config = self.configuration()
        token = self.authenticate()

        def request(access_token):
            return _json_request(method, config["api_url"] + API_PATH + path,
                                 headers={"Authorization": "Bearer " + access_token},
                                 params=params)

        status, payload = request(token)
        # A 401 is the authorizer refusing the token and has no side effects, so
        # the same read is retried once after sign-in. A 403 is an account this
        # service will not act for, where signing in again changes nothing.
        if status == 401 and self.on_login_required is not None and not self._login_attempted:
            status, payload = request(self._authenticate())
        if status == 401:
            raise CloudExError("Arthas refused your Developer Portal sign-in; "
                               "run sima-cli cloudex login again")
        if status == 403:
            raise CloudExError("Your Developer Portal account cannot use DevKits; "
                               "check your account in the SiMa Developer Portal")
        if status == 404:
            raise CloudExError("That DevKit is not one of yours, or no longer exists")
        if not 200 <= status < 300:
            # Do not print backend response bodies, which could carry a key.
            raise CloudExError(
                "Arthas request failed (HTTP {}); check your DevKits in the SiMa "
                "Developer Portal".format(status)
            )
        return payload

    def devkits(self):
        """Every DevKit request of the caller's, newest first, and whether that is all.

        Returns the rows and a completeness flag: False where the cap on pages
        was reached and rows beyond it were not read.
        """
        rows = []
        cursor = None
        for _page in range(MAX_PAGES):
            params = {"limit": PAGE_LIMIT}
            if cursor is not None:
                params["cursor"] = cursor
            payload = self.call("GET", "/devkit-requests", params=params)
            items = payload.get("items")
            if isinstance(items, list):
                rows.extend(item for item in items if isinstance(item, dict))
            page = payload.get("page")
            cursor = page.get("next_cursor") if isinstance(page, dict) else None
            # Absent on the last page rather than null, so this is the end.
            if not isinstance(cursor, str) or not cursor:
                return rows, True
        return rows, False

    def connectable(self):
        """The grants that may be connected to, and how many requests are still waiting."""
        rows, complete = self.devkits()
        ready = [row for row in rows if row.get("state") in CONNECTABLE_STATES]
        waiting = sum(1 for row in rows if row.get("state") == WAITING_STATE)
        return ready, waiting, complete

    def key(self, request_id):
        """The CloudEx key for one grant, served only while that grant may be used."""
        payload = self.call("GET", "/devkit-requests/" + str(request_id))
        key = payload.get("key")
        if not isinstance(key, str) or not key:
            state = payload.get("state")
            if state in CONNECTABLE_STATES or state is None:
                raise CloudExError("Arthas served no connection key for that DevKit; retry shortly")
            raise CloudExError(
                "That DevKit is no longer connectable (it reads {}); choose another "
                "or request one in the SiMa Developer Portal".format(state)
            )
        return key
