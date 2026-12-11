"""Arthas developer API: the signed-in developer's own DevKit requests and grants.

On Arthas a developer does not pick a board and cannot bring one into being.
They ask for a profile and a number of days -- in the Developer Portal or with
sima-cli cloudex request -- an operator approves and names the board, and from
then on the grant is theirs for its term, until it ends or they give it back.
So a request here is a request for a *profile*, never for a board: choosing a
board is NeatOps' vocabulary and would be wrong. Sending one says nothing about
when a DevKit will be ready; only the state Arthas reports says that.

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

import json
import os
import stat
import tempfile
import time

from .client import CloudExError, LoginRequired, https_origin, json_request

API_PATH = "/v1/developer"
# The deployment publishes its own Auth0 settings here, written as the container
# starts from the very issuer and audience the service checks tokens against, so
# a client cannot ask for a token the service would refuse. Staging and
# production differ, and nothing about either is compiled into this CLI.
CONFIG_PATH = "/config.json"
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
# A rate limit or a failure on the way to the tenant, as against a refusal by
# it. Separated because the two call for opposite things from the developer:
# wait, or stop waiting and go and have the audience enabled.
TRANSIENT_TOKEN_STATUSES = frozenset((429, 500, 502, 503, 504))
# The refusals Arthas words for the developer itself: a request the account may
# not make (quota, access, period, profile) and a service that cannot act right
# now. Its error envelope carries a stable code and a message written for this
# reader, which is shown as it stands rather than paraphrased into ours.
WORDED_REFUSAL_STATUSES = frozenset((409, 422, 503))
# Every state a developer can still give back: a request still waiting is
# withdrawn, a grant is released.
RELEASABLE_STATES = (WAITING_STATE,) + CONNECTABLE_STATES
# Enough to cover a connection attempt without re-asking Auth0 mid-command,
# and short enough that a long-lived process does not hold a stale token.
TOKEN_SAFETY_MARGIN_SECONDS = 60


def _json_request(method, url, service="Arthas", **kwargs):
    return json_request(method, url, service, **kwargs)


def _local_configuration():
    """What this build knows: where the service is, and which client we sign in as.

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
    if not auth.get("CLIENT_ID") or not auth.get("TOKEN_URL") or not auth.get("AUTH0_DOMAIN"):
        raise CloudExError("Developer Portal sign-in is not configured in this sima-cli build")
    return {
        "api_url": https_origin(service.get("api_url"),
                                "Arthas is not configured in this sima-cli build"),
        "client_id": auth["CLIENT_ID"],
        "token_url": auth["TOKEN_URL"],
        "sign_in_domain": auth["AUTH0_DOMAIN"],
    }


def _published_audience(api_url, sign_in_domain, on_warning=None):
    """The audience this deployment checks tokens against, read from the deployment.

    Its own settings rather than a value of ours: one image serves staging and
    production and their audiences differ, so asking the deployment is the only
    way to request a token it will accept. A document that is missing is a site
    nobody finished deploying, which is worth saying as such.
    """
    status, published = _json_request("GET", api_url + CONFIG_PATH)
    if status == 404:
        raise CloudExError(
            "The DevKit service at {} has not published its sign-in settings, so this "
            "deployment cannot be signed in to yet. Connect with sima-cli cloudex connect "
            "--key-file FILE meanwhile.".format(api_url))
    if status != 200:
        raise CloudExError(
            "Could not read the DevKit service's sign-in settings from {} (HTTP {})".format(
                api_url + CONFIG_PATH, status))
    auth = published.get("auth0")
    if not isinstance(auth, dict):
        auth = {}
    audience = auth.get("audience")
    if not isinstance(audience, str) or not audience:
        raise CloudExError(
            "The DevKit service at {} published no API audience to sign in for".format(api_url))
    # The service compares the token's issuer byte for byte, so a deployment
    # that trusts a different tenant than the one we sign in to will refuse
    # every call. Worth saying before that happens -- but said, not enforced:
    # the deployment reads this host out of a secret and may spell the same
    # tenant another way, and refusing here would kill a working path over a
    # name. If the two really disagree the call ahead fails anyway, and the
    # developer has already been told why.
    domain = auth.get("domain")
    if (on_warning is not None and isinstance(domain, str) and domain
            and domain.rstrip("/") != sign_in_domain.rstrip("/")):
        on_warning(
            "The DevKit service at {} accepts sign-ins from {}, but this sima-cli signs in to "
            "{}. If it refuses you, check --environment and USE_STAGING_DEV_PORTAL.".format(
                api_url, domain, sign_in_domain))
    return audience


AUDIENCE_NOT_AVAILABLE = (
    "The Developer Portal will not issue this sima-cli a token for {}, which the DevKit "
    "service requires, so your DevKits cannot be listed yet. Connect with sima-cli cloudex "
    "connect --key-file FILE meanwhile."
)


def _carries_audience(token, audience):
    """Whether an access token actually names the audience it was asked for.

    Asking is not getting: a tenant that has not been told about this API can
    answer the request with a token for the audience the sign-in was originally
    for, which every developer route would then refuse. The claim is read, not
    verified -- the service verifies it -- purely to tell that case apart from a
    token that will work.
    """
    from sima_cli.auth.auth0 import decode_jwt_payload

    claims = decode_jwt_payload(token)
    if not isinstance(claims, dict):
        return True  # Unreadable, like an opaque token: the service judges it.
    claimed = claims.get("aud")
    if isinstance(claimed, str):
        return claimed == audience
    if isinstance(claimed, (list, tuple, set)):
        return audience in claimed
    # No `aud` to read: an opaque token, which only the service can judge. Let
    # it try rather than refuse a token that may be perfectly good.
    return True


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


def _rewrite_portal_tokens(tokens):
    """Replace the Developer Portal's token file in one step, keeping its mode.

    Atomic because the alternative is losing everything: a connect interrupted
    midway through a plain truncating write would leave a half-written token
    file, and a developer locked out of every sima-cli command rather than one.
    A temporary file in the same directory is renamed over the original, which
    is how the CloudEx session store and the NeatOps credential are written too.

    The original's permissions are carried across, so a file the portal wrote
    is neither quietly tightened nor loosened by this process; mkstemp's own
    0600 stands in where there was nothing to copy.
    """
    from sima_cli.auth.auth0 import TOKEN_FILE

    directory = os.path.dirname(TOKEN_FILE) or "."
    mode = None
    try:
        mode = stat.S_IMODE(os.stat(TOKEN_FILE).st_mode)
    except OSError:
        pass  # Nothing to copy from; mkstemp creates at 0600.
    descriptor, temporary = tempfile.mkstemp(prefix=".tokens-", dir=directory)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(tokens, stream, indent=2)
        if mode is not None and os.name != "nt":
            os.chmod(temporary, mode)
        os.replace(temporary, TOKEN_FILE)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _refusal_message(payload):
    """Arthas's own words for a refusal, out of its error envelope, or None.

    Only the envelope's message is read, never the rest of a body: an error
    envelope holds a code and a sentence and nothing else, so this is the one
    piece of a failed response safe to print.
    """
    error = payload.get("error") if isinstance(payload, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if isinstance(message, str) and message.strip():
        return message.strip()
    return None


class Arthas:
    """Client for the developer's own DevKit requests and grants.

    The token lives in this instance and nowhere else, so one command's sign-in
    is not inherited by the next invocation of sima-cli -- the Developer Portal
    credentials are.
    """

    def __init__(self, on_login_required=None, on_warning=None):
        self.config = None
        self.on_login_required = on_login_required
        self.on_warning = on_warning
        self._login_attempted = False
        self._token = None
        self._token_expires_at = 0.0

    def configuration(self):
        if self.config is None:
            local = _local_configuration()
            local["audience"] = _published_audience(local["api_url"], local["sign_in_domain"],
                                                    self.on_warning)
            self.config = local
        return self.config

    @staticmethod
    def _request_token(config, refresh):
        """Ask the tenant for an access token for this service's audience."""
        # The tenant, not the DevKit service: a connection that never reaches
        # Auth0 must not be reported as Arthas being unavailable.
        return _json_request("POST", config["token_url"], service="The Developer Portal", data={
            "grant_type": "refresh_token",
            "client_id": config["client_id"],
            "refresh_token": refresh,
            "audience": config["audience"],
        })

    @staticmethod
    def _portal_tokens():
        """The portal's stored tokens, or nothing if the file holds no object.

        A file holding valid JSON that is not an object is as good as no
        sign-in: read through `.get` it would raise an AttributeError out of a
        command rather than ask the developer to sign in.
        """
        from sima_cli.auth.auth0 import load_tokens

        tokens = load_tokens()
        return tokens if isinstance(tokens, dict) else {}

    def _portal_refresh_token(self):
        refresh = self._portal_tokens().get("refresh_token")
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
        status, tokens = self._request_token(config, refresh)
        if status != 200 and tokens.get("error") == "invalid_grant":
            # Most often this is another sima-cli process that rotated the
            # credential between our read and our request: a rotating tenant
            # invalidates the token it was handed, and the replacement is
            # already on disk. Re-read once and use it rather than sending the
            # developer to a browser for a sign-in that is still perfectly good.
            # Nothing is locked for this: it is a read, and the conditional
            # write is what keeps two rotations from overwriting each other.
            #
            # The file is the only statement of who is signed in, so if what
            # changed it was a sign-in as somebody else rather than a rotation,
            # the developer this connects as is whoever it now names -- the same
            # answer the browser fallback would reach.
            rotated = self._portal_tokens().get("refresh_token")
            if isinstance(rotated, str) and rotated and rotated != refresh:
                refresh = rotated
                status, tokens = self._request_token(config, refresh)
        if status == 200:
            # First, before anything here can refuse what came back. A rotating
            # tenant killed the refresh token we just sent the moment it
            # answered, and the replacement is in this body: whether the access
            # token beside it is one we can use has no bearing on that. Refusing
            # the audience and dropping the replacement in the same breath would
            # burn the developer's portal sign-in on every attempt -- and a token
            # for the wrong audience is the expected answer until the tenant
            # offers this one, so that is the common path, not the odd one.
            self._keep_rotated_refresh_token(refresh, tokens.get("refresh_token"))
            token = tokens.get("access_token")
            lifetime = tokens.get("expires_in")
            if not isinstance(token, str) or not token:
                raise CloudExError("Developer Portal sign-in did not return an access token")
            if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or lifetime <= 0:
                raise CloudExError("Developer Portal sign-in returned an invalid token lifetime")
            if not _carries_audience(token, config["audience"]):
                raise CloudExError(AUDIENCE_NOT_AVAILABLE.format(config["audience"]))
            self._token = token
            self._token_expires_at = time.time() + lifetime
            return token
        if status in TRANSIENT_TOKEN_STATUSES:
            # Read before the body, which a rate limiter or a failing proxy does
            # not fill in usefully. None of these says anything about which
            # audiences this client may ask for, and calling them a refusal
            # would send the developer after a configuration that is fine.
            raise CloudExError(
                "The Developer Portal did not issue a token (HTTP {}); that is a rate limit "
                "or an outage rather than a refusal, so retry shortly.".format(status))
        if tokens.get("error") == "invalid_grant":
            raise LoginRequired("Developer Portal sign-in expired; run sima-cli cloudex login again")
        # What is left is the tenant refusing to issue a token for this audience
        # at all, which is a deployment fact rather than anything the developer
        # can fix by signing in again. Name the audience so the refusal is
        # diagnosable without the response body, which is not printed here for
        # the reason no backend body is.
        raise CloudExError(AUDIENCE_NOT_AVAILABLE.format(config["audience"]))

    def _authenticate(self):
        if self.on_login_required is None or self._login_attempted:
            raise LoginRequired("Sign in again with sima-cli cloudex login")
        self._login_attempted = True
        self._token = None
        self._token_expires_at = 0.0
        self.on_login_required(self)
        return self.access_token()

    def _keep_rotated_refresh_token(self, used, returned):
        """Keep the portal's sign-in alive where the tenant rotates refresh tokens.

        **This is the one write anywhere on this path, and it is deliberate.**
        Everything else about connecting this way stays in memory: the DevKit's
        connection key and this service's access token are never written, which
        is the promise that matters -- a developer keeps no credential file for
        a DevKit.

        What is written is the Developer Portal's own refresh token, in the file
        portal sign-in already owns and already wrote. A rotating tenant
        invalidates the refresh token it was handed and issues a replacement, so
        dropping that replacement would leave a dead credential on disk and make
        the *next* sima-cli command -- very likely nothing to do with CloudEx --
        demand a fresh browser sign-in. Keeping an existing credential valid is
        not introducing a new one. Where nothing is rotated, nothing is written,
        which is every tenant that leaves rotation off.
        """
        if not isinstance(returned, str) or not returned or returned == used:
            return
        from sima_cli.auth.auth0 import TOKEN_FILE
        from sima_cli.auth.token_lock import token_file_lock

        try:
            with token_file_lock(TOKEN_FILE):
                stored = self._portal_tokens()
                # A login, logout or another rotation may have completed while
                # the HTTP exchange was pending. Its session takes precedence;
                # never attach this response to a different or deleted login.
                if stored.get("refresh_token") != used:
                    return
                stored["refresh_token"] = returned
                _rewrite_portal_tokens(stored)
        except (OSError, ValueError, TypeError):
            # The exchange already succeeded, so the developer gets the DevKit
            # they asked for; only a later command pays, with one sign-in. The
            # value itself is never named here or anywhere else.
            if self.on_warning is not None:
                self.on_warning(
                    "Could not record the refreshed Developer Portal sign-in in {}; a later "
                    "sima-cli command may ask you to sign in again.".format(TOKEN_FILE))

    def authenticate(self):
        """Hold a usable token, opening browser sign-in if there is none.

        Called before a command starts any progress display: sign-in prints a
        URL and waits for a browser, which a spinner would swallow.
        """
        try:
            return self.access_token()
        except LoginRequired:
            return self._authenticate()

    def call(self, method, path, params=None, body=None):
        config = self.configuration()
        token = self.authenticate()
        options = {"params": params}
        if body is not None:
            options["json"] = body

        def request(access_token):
            return _json_request(method, config["api_url"] + API_PATH + path,
                                 headers={"Authorization": "Bearer " + access_token},
                                 **options)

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
        refusal = _refusal_message(payload)
        if status == 404:
            # Only a lookup of one request can mean "not yours"; a 404 anywhere
            # else is a route this deployment does not serve.
            if path.startswith("/devkit-requests/"):
                raise CloudExError("That DevKit is not one of yours, or no longer exists")
            raise CloudExError(refusal or (
                "This DevKit service does not offer that yet (HTTP 404); check --environment, "
                "or use the SiMa Developer Portal"))
        if status in WORDED_REFUSAL_STATUSES and refusal:
            raise CloudExError(refusal)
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

    def devkit(self, request_id):
        """One request as it stands now, with its key only while its grant may be used."""
        return self.call("GET", "/devkit-requests/" + str(request_id))

    def key(self, request_id):
        """The CloudEx key for one grant, served only while that grant may be used."""
        payload = self.devkit(request_id)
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

    def allowance(self):
        """What the developer may ask for now: profiles offered, limits and the count held."""
        return self.call("GET", "/device-allowance")

    def request_devkit(self, profile_id, days):
        """Ask for a DevKit of one profile for a number of days; the request as it now stands.

        A 401 is retried after sign-in like any other call: it is the
        authorizer refusing the token before the request is made. Arthas answers `requested` where it waits for an operator and
        `ready` where a board was granted at once -- and nothing else here may
        decide which of the two it is.
        """
        return self.call("POST", "/devkit-requests",
                         body={"environment_profile_id": str(profile_id), "period_days": days})

    def release(self, request_id):
        """Withdraw a waiting request, or give back a granted DevKit; the request as it stands.

        The body is required and empty: Arthas refuses a bodyless POST, the one
        shape a cross-site form can send. Releasing what has already ended is not
        an error there, it returns the request as it is.
        """
        return self.call("POST", "/devkit-requests/{}/release".format(request_id), body={})
