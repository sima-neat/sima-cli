"""NeatOps browser authentication and personal device allocation API."""

import base64
import hashlib
import json
import os
import platform
import re
import secrets
import stat
import tempfile
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from sima_cli.__version__ import __version__

from .client import (
    CloudExError,
    DEFAULT_ROOT,
    LoginRequired,
    _host_diagnostic_context,
    https_origin,
    json_request,
)

DASHBOARDS = {
    "production": "https://ops.neat.sima.ai",
    "staging": "https://ops.stg.neat.sima.ai",
}
REDIRECT_URI = "http://127.0.0.1:47182/callback"
# Bounds in seconds for what the server says about a device-code sign-in, so a
# bad value can neither hammer the service nor keep the terminal waiting.
MIN_POLL_INTERVAL, MAX_POLL_INTERVAL = 1, 60
MAX_CODE_LIFETIME = 900


def _origin(value):
    return https_origin(value, "NeatOps configuration requires an HTTPS origin")


def _json_request(method, url, **kwargs):
    return json_request(method, url, "NeatOps", **kwargs)


def _is_headless():
    """Whether a browser on this machine is unlikely to reach the CLI's loopback port."""
    from sima_cli.auth.auth0 import is_browser_available
    from sima_cli.network.network import _is_ssh_session
    from sima_cli.utils.env import is_container

    if not is_browser_available() or is_container():
        return True
    try:
        return _is_ssh_session()
    except RuntimeError:
        return False  # Unknown: keep the browser sign-in this machine has always used.


def _account_email(tokens):
    """Read the email to display from the ID token; it authorizes nothing."""
    from sima_cli.auth.auth0 import decode_jwt_payload, extract_email

    claims = decode_jwt_payload(tokens.get("id_token"))
    email = extract_email(claims) if isinstance(claims, dict) else None
    return email if isinstance(email, str) and email and email.isprintable() else None


def _positive_seconds(value, maximum):
    """Return a server-supplied duration capped at maximum, or None if it is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        return None
    return min(value, maximum)


class LoginServer(HTTPServer):
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(2)
        return connection, address


class LoginCallback(BaseHTTPRequestHandler):
    """Only accept the matching loopback OAuth response; never log its code."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        parsed = urlsplit(self.path)
        params = parse_qs(parsed.query)
        valid = (self.headers.get("Host") == "127.0.0.1:47182"
                 and parsed.path == "/callback"
                 and params.get("state") == [self.server.oauth_state])
        code = params.get("code", [])
        error = params.get("error", [])
        valid = valid and ((len(code) == 1 and not error) or (len(error) == 1 and not code))
        if valid:
            self.server.oauth_result = {"code": code[0]} if code else {"error": True}
        self.send_response(200 if valid else 400)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(b"Return to sima-cli to finish signing in." if valid else b"Invalid sign-in response.")


class NeatOps:
    def __init__(self, environment="production", root=None, on_login_required=None):
        self.environment = environment
        self.dashboard = DASHBOARDS[environment]
        self.path = Path(root or DEFAULT_ROOT) / ("neatops-" + environment + ".json")
        self.config = None
        self.on_login_required = on_login_required
        self._login_attempted = False

    def configuration(self):
        if self.config is None:
            status, config = _json_request("GET", self.dashboard + "/cli-config.json")
            if status != 200:
                raise CloudExError("NeatOps CLI login is not configured on this dashboard yet")
            auth = config.get("auth", {})
            if (not isinstance(auth, dict) or auth.get("enabled") is not True
                    or not isinstance(auth.get("clientId"), str) or not auth["clientId"]
                    or auth.get("redirectUri") != REDIRECT_URI
                    or config.get("apiBase") != self.dashboard + "/api"):
                raise CloudExError("NeatOps CLI login configuration is unavailable or invalid")
            try:
                _origin(auth["domain"])
            except (KeyError, TypeError, ValueError):
                raise CloudExError("NeatOps sign-in domain is invalid") from None
            self.config = config
        return self.config

    def _save(self, tokens):
        auth = self.configuration()["auth"]
        if not isinstance(tokens.get("access_token"), str) or not tokens["access_token"]:
            raise CloudExError("NeatOps sign-in did not return an access token")
        lifetime = tokens.get("expires_in")
        if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or lifetime <= 0:
            raise CloudExError("NeatOps sign-in returned an invalid token lifetime")
        session = {"access_token": tokens["access_token"], "refresh_token": tokens.get("refresh_token"),
                   "expires_at": time.time() + lifetime, "client_id": auth["clientId"], "domain": auth["domain"]}
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, temporary = tempfile.mkstemp(prefix=".neatops-", dir=str(self.path.parent))
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump(session, stream)
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return session["access_token"]

    def _exchange(self, parameters):
        auth = self.configuration()["auth"]
        status, tokens = _json_request("POST", auth["domain"].rstrip("/") + "/oauth2/token",
                                       data={"client_id": auth["clientId"], **parameters})
        if status == 400 and parameters.get("grant_type") == "refresh_token" and tokens.get("error") == "invalid_grant":
            raise LoginRequired("NeatOps sign-in expired; run sima-cli -i cloudex login again")
        if status != 200:
            raise CloudExError("NeatOps sign-in expired or was rejected; run sima-cli -i cloudex login --environment {} again"
                               .format(self.environment))
        return tokens

    def _device_login_url(self):
        """Return the device-code endpoint the dashboard advertises, or None."""
        config = self.configuration()
        advertised = config["auth"].get("deviceLogin")
        if not isinstance(advertised, dict) or advertised.get("enabled") is not True:
            return None
        path = advertised.get("path")
        if not isinstance(path, str) or not re.fullmatch(r"(/[A-Za-z0-9_-]+)+", path):
            return None
        return config["apiBase"] + path

    def _dashboard_url(self, value):
        """Accept a server-supplied URL only on the dashboard's own origin."""
        if (not isinstance(value, str) or not re.fullmatch(r"[!-\[\]-~]+", value)
                or not value.startswith(self.dashboard + "/")):
            raise CloudExError("NeatOps returned an invalid sign-in address")
        return value

    def login(self, announce, timeout=180, *, device_code=False):
        """Sign in and return the account's email, or None if the tokens omit it.

        announce receives the URL to open. For a device-code sign-in it also
        receives the code to compare and its lifetime in seconds. That method is
        used when device_code demands it, or when the dashboard advertises it
        and this machine is headless; timeout applies only to the other one.
        """
        endpoint = self._device_login_url()
        if device_code and endpoint is None:
            raise CloudExError("NeatOps ({}) does not support device-code sign-in yet; run sima-cli -i cloudex "
                               "login --environment {} without --device-code".format(self.environment, self.environment))
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        if endpoint is not None and (device_code or _is_headless()):
            code, redirect_uri = self._device_authorization(endpoint, challenge, announce)
        else:
            code, redirect_uri = self._browser_authorization(challenge, announce, timeout), REDIRECT_URI
        tokens = self._exchange({"grant_type": "authorization_code", "code": code,
                                 "code_verifier": verifier, "redirect_uri": redirect_uri})
        self._save(tokens)
        return _account_email(tokens)

    def _device_authorization(self, endpoint, challenge, announce):
        """Have a browser on any computer approve this sign-in, and collect its code.

        NeatOps relays a one-time Cognito authorization code, never tokens, and
        the code is useless without the PKCE verifier, which stays here.
        """
        client_id = self.configuration()["auth"]["clientId"]
        retry = "run sima-cli -i cloudex login --environment {} --device-code".format(self.environment)
        status, started = _json_request("POST", endpoint, json={
            "client_id": client_id, "code_challenge": challenge, "code_challenge_method": "S256",
            "client": {"name": "sima-cli", "version": __version__,
                       "os": _host_diagnostic_context().get("host_os") or platform.system()}})
        if status != 200:
            raise CloudExError("NeatOps could not start device-code sign-in (HTTP {}); wait a minute, then {}".format(status, retry))
        device_code, user_code = started.get("device_code"), started.get("user_code")
        interval = _positive_seconds(started.get("interval"), MAX_POLL_INTERVAL)
        lifetime = _positive_seconds(started.get("expires_in"), MAX_CODE_LIFETIME)
        if (not isinstance(device_code, str) or not device_code or interval is None or lifetime is None
                or not isinstance(user_code, str) or not re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{4}", user_code)):
            raise CloudExError("NeatOps returned an invalid device-code sign-in response")
        self._dashboard_url(started.get("verification_uri"))
        url = self._dashboard_url(started.get("verification_uri_complete"))
        interval = max(interval, MIN_POLL_INTERVAL)
        deadline = time.monotonic() + lifetime
        announce(url, user_code, lifetime)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CloudExError("The sign-in code expired before it was approved; {} for a new one".format(retry))
            time.sleep(min(interval, remaining))
            try:
                status, answer = _json_request("POST", endpoint + "/token",
                                               json={"client_id": client_id, "device_code": device_code})
            except CloudExError:
                continue  # A dropped connection is often brief; the code is still valid.
            if status == 200:
                code = answer.get("authorization_code")
                if not isinstance(code, str) or not code:
                    raise CloudExError("NeatOps returned an invalid sign-in response; {} again".format(retry))
                return code, self._dashboard_url(answer.get("redirect_uri"))
            if status == 429 or status >= 500:
                continue
            error = answer.get("error") if status == 400 else None
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += 5
                continue
            if error == "access_denied":
                raise CloudExError("The sign-in was denied in the browser; {} to try again".format(retry))
            if error == "expired_token":
                raise CloudExError("The sign-in code expired; {} for a new one".format(retry))
            raise CloudExError("NeatOps rejected the device-code sign-in (HTTP {}); {} again".format(status, retry))

    def _browser_authorization(self, challenge, announce, timeout):
        """Open a browser on this computer and collect its code on the loopback port."""
        auth = self.configuration()["auth"]
        state = secrets.token_urlsafe(32)
        parameters = {"response_type": "code", "client_id": auth["clientId"], "redirect_uri": REDIRECT_URI,
                      "scope": "openid email profile", "state": state, "code_challenge_method": "S256",
                      "code_challenge": challenge}
        if auth.get("identityProvider"):
            parameters["identity_provider"] = auth["identityProvider"]
        url = auth["domain"].rstrip("/") + "/oauth2/authorize?" + urlencode(parameters)
        try:
            server = LoginServer(("127.0.0.1", 47182), LoginCallback)
        except OSError:
            raise CloudExError("CloudEx sign-in needs local port 47182; close another login and retry") from None
        with server:
            server.oauth_state = state
            server.oauth_result = None
            server.timeout = 0.5
            announce(url)
            try:
                webbrowser.open(url)
            except webbrowser.Error:
                pass  # The terminal also displays the URL for manual opening.
            deadline = time.monotonic() + timeout
            while server.oauth_result is None and time.monotonic() < deadline:
                server.handle_request()
            result = server.oauth_result
        if result is None:
            raise CloudExError("NeatOps sign-in timed out; run sima-cli -i cloudex login again")
        if result.get("error"):
            raise CloudExError("NeatOps sign-in was cancelled or rejected")
        return result["code"]

    def _read_session(self):
        try:
            # Refuse symlinks and shared credential files, as for CloudEx keys.
            descriptor = os.open(str(self.path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor) as stream:
                mode = os.fstat(stream.fileno()).st_mode
                if not stat.S_ISREG(mode):
                    raise CloudExError("NeatOps credential file must be a regular file")
                if os.name != "nt" and mode & 0o077:
                    raise CloudExError("NeatOps credential file must have mode 0600")
                session = json.load(stream)
            return session
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            raise LoginRequired("Sign in first with sima-cli -i cloudex login --environment " + self.environment) from None
        except OSError:
            raise CloudExError("Sign in first with sima-cli -i cloudex login --environment " + self.environment) from None

    def access_token(self, *, allow_refresh=True):
        auth = self.configuration()["auth"]
        session = self._read_session()
        try:
            if session["client_id"] != auth["clientId"] or session["domain"] != auth["domain"]:
                raise ValueError("Sign-in policy changed")
            if session["expires_at"] > time.time() + 60:
                return session["access_token"]
            refresh = session.get("refresh_token")
        except (ValueError, KeyError, TypeError):
            raise LoginRequired("Sign-in policy changed; run sima-cli -i cloudex login again") from None
        if not refresh or not allow_refresh:
            raise LoginRequired("NeatOps sign-in expired; run sima-cli -i cloudex login again")
        tokens = self._exchange({"grant_type": "refresh_token", "refresh_token": refresh})
        tokens.setdefault("refresh_token", refresh)
        return self._save(tokens)

    def logout(self):
        if self.path.exists():
            # Revoke the CLI's refresh token without signing the browser out.
            auth = self.configuration()["auth"]
            session = self._read_session()
            if session.get("refresh_token"):
                status, _ = _json_request("POST", auth["domain"].rstrip("/") + "/oauth2/revoke",
                                          data={"client_id": session["client_id"], "token": session["refresh_token"]})
                if status != 200:
                    raise CloudExError("NeatOps token revocation failed; retry logout")
            self.path.unlink()

    def _authenticate(self):
        if self.on_login_required is None or self._login_attempted:
            raise LoginRequired("Sign in again with sima-cli -i cloudex login --environment " + self.environment)
        self._login_attempted = True
        self.on_login_required(self)
        return self.access_token()

    def report_cloudex_diagnostics(self, allocation_id, session_id, reason, stages, *, timing=None, client=None):
        token = self.access_token(allow_refresh=False)
        config = self.configuration()
        path = f"/devkits/allocations/{allocation_id}/diagnostics"
        report = {"session_id": session_id, "reason": reason, "stages": stages}
        if timing:
            report["timing"] = timing
        if client:
            report["client"] = client
        status, _ = _json_request("POST", config["apiBase"] + path, timeout=3,
                                  headers={"Authorization": "Bearer " + token},
                                  json=report)
        if status != 202:
            raise CloudExError("NeatOps did not accept CloudEx diagnostics")

    def call(self, method, path, data=None):
        config = self.configuration()
        try:
            token = self.access_token()
        except LoginRequired:
            token = self._authenticate()

        def request(access_token):
            return _json_request(method, config["apiBase"] + path,
                                 headers={"Authorization": "Bearer " + access_token}, json=data)

        status, payload = request(token)
        # A 401 from the authorizer has no side effects, so retry the same
        # request once after sign-in. Permission failures and outages do not
        # trigger login or replay allocation requests.
        if status == 401 and self.on_login_required is not None and not self._login_attempted:
            status, payload = request(self._authenticate())
        if status in {401, 403}:
            raise CloudExError("NeatOps access denied; sign in again or check your device permissions")
        if not 200 <= status < 300:
            # Do not print backend response bodies, which could contain credentials.
            raise CloudExError("NeatOps request failed (HTTP {}); check availability and lease limits in My Devices".format(status))
        return payload
