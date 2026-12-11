#!/usr/bin/env python3
"""
Minimal Auth0 Device Authorization Flow client with persistent tokens.

- Works in both headless and interactive (browser-available) environments.
- Stores tokens at ~/.sima-cli/tokens.json and auto-refreshes if expired.
- Welcomes the user after successful authentication (using ID token claims).
"""

import os
import sys
import time
import json
import base64
import requests
import webbrowser
import click
from typing import Dict, Iterable, Optional, Tuple

from sima_cli.utils import tls
from sima_cli.utils.config_loader import load_resource_config
from sima_cli.auth.token_lock import remove_token_file, token_file_lock

# ─────────────────────────────────────────────
# Global constants
# ─────────────────────────────────────────────
HOME_DIR = os.path.expanduser("~/.sima-cli")
TOKEN_FILE = os.path.join(HOME_DIR, ".tokens.json")
COOKIE_FILE = os.path.join(HOME_DIR, ".sima-cli-cookies.txt")
CSRF_FILE = os.path.join(HOME_DIR, ".sima-cli-csrf.json")
PROD_USERINFO_AUDIENCE = "https://sima-ai.us.auth0.com/userinfo"
STAGING_USERINFO_AUDIENCE = "https://dev-d3sxf54xfkcifph2.us.auth0.com/userinfo"
USERINFO_AUDIENCE = PROD_USERINFO_AUDIENCE
LATEST_EULA_GRANT = "LatestEULA"
DOC_ACCESS_GRANT = "DocsAccess"
DOC_ACCESS_GRANT_ALIASES = (DOC_ACCESS_GRANT, "DocAccess")
PROD_DISCOURSE_URL = "https://community.sima.ai/login"
STAGING_DISCOURSE_URL = "https://community-dev.sima.ai/login"
# (connect, read) seconds for device-login calls to Auth0, so a stalled
# network cannot hold the login until its code expires.
AUTH_HTTP_TIMEOUT = (10, 30)

# ─────────────────────────────────────────────
# Configuration loader
# ─────────────────────────────────────────────
def get_auth_config(cfg=None):
    """
    Load and return authentication configuration based on environment.

    If USE_STAGING_DEV_PORTAL is set to true (1/true/yes),
    loads 'auth-dev' under 'public', otherwise 'auth-prod'.
    """
    if cfg is None:
        cfg = load_resource_config()

    use_staging = os.getenv("USE_STAGING_DEV_PORTAL", "false").lower() in ("1", "true", "yes")
    auth_cfg = cfg.get("public", {}).get("auth-dev" if use_staging else "auth-prod", {})

    auth0_domain = auth_cfg.get("domain")
    client_id = auth_cfg.get("client-id")
    audience = auth_cfg.get("audience")
    scopes = auth_cfg.get("scopes")

    device_code_url = f"https://{auth0_domain}/oauth/device/code" if auth0_domain else None
    token_url = f"https://{auth0_domain}/oauth/token" if auth0_domain else None

    return {
        "AUTH0_DOMAIN": auth0_domain,
        "CLIENT_ID": client_id,
        "AUDIENCE": audience,
        "SCOPES": scopes,
        "DEVICE_CODE_URL": device_code_url,
        "TOKEN_URL": token_url,
    }


# ─────────────────────────────────────────────
# Token persistence utilities
# ─────────────────────────────────────────────
def save_tokens(tokens: dict):
    """Save tokens to ~/.sima-cli/.tokens.json."""
    with token_file_lock(TOKEN_FILE):
        with open(TOKEN_FILE, "w") as f:
            json.dump(tokens, f, indent=2)


def load_tokens() -> Optional[Dict]:
    """Load tokens if available."""
    if not os.path.exists(TOKEN_FILE):
        return None
    try:
        with open(TOKEN_FILE, "r") as f:
            return json.load(f)
    except Exception as e:
        print(f"⚠️ Failed to load tokens: {e}")
        return None


def clear_external_login_state():
    """Remove cached external-auth state so the next login starts cleanly."""
    for path in (TOKEN_FILE, COOKIE_FILE, CSRF_FILE):
        if os.path.exists(path):
            try:
                if path == TOKEN_FILE:
                    remove_token_file(path)
                else:
                    os.remove(path)
            except Exception as e:
                print(f"⚠️ Failed to delete {path}: {e}")


def is_token_valid(tokens: dict) -> bool:
    """Check if access token still valid based on expires_in field."""
    if not tokens:
        return False
    issued_at = tokens.get("timestamp", 0)
    expires_in = tokens.get("expires_in", 0)
    return (time.time() - issued_at) < (expires_in - 60)  # 1-min safety margin


def refresh_access_token(auth_cfg, refresh_token):
    """Attempt to refresh access token using the refresh token."""
    data = {
        "grant_type": "refresh_token",
        "client_id": auth_cfg["CLIENT_ID"],
        "refresh_token": refresh_token,
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded"}

    resp = tls.request("POST", auth_cfg["TOKEN_URL"], data=data, headers=headers)
    if resp.status_code == 200:
        print("🔄 Access token refreshed successfully.")
        new_tokens = resp.json()
        if "refresh_token" not in new_tokens:
            new_tokens["refresh_token"] = refresh_token
        new_tokens["timestamp"] = int(time.time())
        save_tokens(new_tokens)
        return new_tokens
    else:
        print(f"❌ Failed to refresh token: {resp.text}")
        return None


# ─────────────────────────────────────────────
# Auth0 device flow
# ─────────────────────────────────────────────
def is_browser_available():
    """Detect whether the environment can open a browser.

    Returns False if the HEADLESS_CLIENT environment variable is set to a truthy value.
    """
    # Explicitly disable browser if headless mode is requested
    if os.getenv("HEADLESS_CLIENT", "false").lower() in ("1", "true", "yes"):
        return False

    try:
        webbrowser.get()
        return True
    except webbrowser.Error:
        return False


def _discourse_sign_in_url() -> str:
    if os.getenv("USE_STAGING_DEV_PORTAL", "false").lower() in ("1", "true", "yes"):
        return STAGING_DISCOURSE_URL
    return PROD_DISCOURSE_URL


def _expected_userinfo_audience() -> str:
    if os.getenv("USE_STAGING_DEV_PORTAL", "false").lower() in ("1", "true", "yes"):
        return STAGING_USERINFO_AUDIENCE
    return PROD_USERINFO_AUDIENCE


def _as_iterable(value) -> Iterable:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return value
    return [value]


def _access_token_claims(tokens: dict) -> dict:
    return decode_jwt_payload(tokens.get("access_token", ""))


def _access_token_has_userinfo_audience(claims: dict) -> bool:
    return _expected_userinfo_audience() in _as_iterable(claims.get("aud"))


def _access_token_has_grant(claims: dict, grant: str) -> bool:
    grant_names = DOC_ACCESS_GRANT_ALIASES if grant in DOC_ACCESS_GRANT_ALIASES else (grant,)
    for claim_name, claim_value in claims.items():
        if claim_name in ("permissions", "grants", "roles") or claim_name.endswith(("/permissions", "/grants", "/roles")):
            if any(grant_name in _as_iterable(claim_value) for grant_name in grant_names):
                return True

    scope = claims.get("scope")
    if isinstance(scope, str) and any(grant_name in scope.split() for grant_name in grant_names):
        return True

    return False


def access_token_has_doc_access(tokens: dict) -> bool:
    return _access_token_has_grant(_access_token_claims(tokens), DOC_ACCESS_GRANT)


def access_token_has_latest_eula(tokens: dict) -> bool:
    return _access_token_has_grant(_access_token_claims(tokens), LATEST_EULA_GRANT)


def _validate_access_token_requirements(tokens: dict) -> Tuple[bool, Dict[str, bool]]:
    claims = _access_token_claims(tokens)
    checks = {
        "doc_access": _access_token_has_grant(claims, DOC_ACCESS_GRANT),
        "latest_eula": _access_token_has_grant(claims, LATEST_EULA_GRANT),
        "userinfo_audience": _access_token_has_userinfo_audience(claims),
    }
    return checks["doc_access"] and checks["latest_eula"] and checks["userinfo_audience"], checks


def _prompt_for_discourse_sign_in(checks: Dict[str, bool]) -> bool:
    discourse_url = _discourse_sign_in_url()
    missing = []
    if not checks.get("latest_eula"):
        missing.append("LatestEULA grant")
    if not checks.get("userinfo_audience"):
        missing.append(f"{_expected_userinfo_audience()} audience")

    click.echo("")
    click.secho("Developer Portal sign-in is required before sima-cli can continue.", fg="yellow")
    if missing:
        click.echo(f"Missing from the access token: {', '.join(missing)}.")
    click.echo("Please sign in to Discourse / Developer Portal and accept the EULA if prompted.")

    if is_browser_available():
        click.echo(f"Opening sign-in page: {click.style(discourse_url, fg='cyan', bold=True)}")
        try:
            webbrowser.open(discourse_url)
        except Exception:
            click.echo("Browser could not be opened automatically. Open this link manually:")
            click.secho(discourse_url, fg="cyan", bold=True)
    else:
        click.echo("Browser not available. Open this link manually:")
        click.secho(discourse_url, fg="cyan", bold=True)

    return click.confirm("Have you signed in to Discourse / Developer Portal?", default=True)


def _ensure_access_token_requirements(tokens: dict, auth_cfg: dict) -> Optional[dict]:
    while True:
        valid, checks = _validate_access_token_requirements(tokens)
        if valid:
            return tokens
        if not checks.get("doc_access"):
            return tokens

        if not _prompt_for_discourse_sign_in(checks):
            clear_external_login_state()
            click.echo("Logged out. Run `sima-cli login` again after signing in to Developer Portal.")
            return None

        refresh_token = tokens.get("refresh_token")
        if not refresh_token:
            click.echo("Unable to refresh your access token after Developer Portal sign-in.")
            clear_external_login_state()
            click.echo("Logged out. Run `sima-cli login` again.")
            return None

        refreshed = refresh_access_token(auth_cfg, refresh_token)
        if not refreshed:
            clear_external_login_state()
            click.echo("Logged out. Run `sima-cli login` again.")
            return None

        tokens = refreshed

def request_device_code(auth_cfg):
    """Step 1: Request device code from Auth0."""
    data = {
        "client_id": auth_cfg["CLIENT_ID"],
        "scope": auth_cfg["SCOPES"],
        "audience": auth_cfg["AUDIENCE"],
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded"}

    try:
        resp = tls.request(
            "POST", auth_cfg["DEVICE_CODE_URL"], data=data, headers=headers, timeout=AUTH_HTTP_TIMEOUT
        )
    except requests.RequestException as exc:
        click.echo(f"❌ Could not reach the login server: {exc}", err=True)
        raise
    if resp.status_code != 200:
        click.echo(f"❌ Error {resp.status_code}: {resp.text}", err=True)
        resp.raise_for_status()
    return resp.json()


def poll_for_token(auth_cfg, device_code, interval, expires_in=None):
    """Step 2: Poll for user authorization until the device code expires."""
    deadline = time.monotonic() + expires_in if expires_in else None
    click.echo(f"⏳ Waiting for authorization. Complete the browser login above; checking every {interval} seconds.", err=True)
    while True:
        time.sleep(interval)
        if deadline is not None and time.monotonic() >= deadline:
            click.echo("❌ Device code expired — restart the flow.", err=True)
            sys.exit(1)
        try:
            resp = tls.request(
                "POST",
                auth_cfg["TOKEN_URL"],
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": device_code,
                    "client_id": auth_cfg["CLIENT_ID"],
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=AUTH_HTTP_TIMEOUT,
            )
        except requests.RequestException as exc:
            # A dropped or stalled connection is often brief; keep polling until the code expires.
            click.echo(f"⚠️  Login server did not respond ({exc.__class__.__name__}); retrying in {interval} seconds.", err=True)
            continue

        if resp.status_code == 200:
            click.echo("✅ sima-cli authorized!", err=True)
            tokens = resp.json()
            tokens["timestamp"] = int(time.time())
            save_tokens(tokens)
            return tokens

        data = resp.json()
        error = data.get("error")
        if error == "authorization_pending":
            continue
        elif error == "slow_down":
            interval += 5
        elif error == "expired_token":
            click.echo("❌ Device code expired — restart the flow.", err=True)
            sys.exit(1)
        else:
            click.echo(f"❌ Error: {resp.text}", err=True)
            sys.exit(1)


def login_auth0(auth_cfg):
    """Perform Auth0 Device Authorization flow."""
    data = request_device_code(auth_cfg)

    verify_url = data["verification_uri"]
    user_code = data["user_code"]
    verify_complete = data.get("verification_uri_complete") or f"{verify_url}?user_code={user_code}"
    expires_in = data["expires_in"] // 60

    # Style the clickable or highlighted URL
    highlighted_url = click.style(verify_complete, fg="cyan", bold=True)
    highlighted_code = click.style(user_code, fg="yellow", bold=True)

    click.echo("🔐 sima-cli needs you to authorize this device login.", err=True)
    click.echo(f"⏰ Login link/code expires in {expires_in} minutes.\n", err=True)

    # Auto-open browser if possible
    if is_browser_available() and verify_complete and webbrowser.open(verify_complete):
        click.echo(f"🌐 Opening browser for login → {highlighted_url}", err=True)
        click.echo("After signing in, return to this terminal. sima-cli will continue automatically.", err=True)
    else:
        click.echo("⚠️  A browser could not be opened from this environment.", err=True)
        click.echo("Action required:", err=True)
        click.echo("  1. Open this URL in a browser on your workstation:", err=True)
        click.echo(f"     {highlighted_url}", err=True)
        click.echo("  2. Sign in with your SiMa Developer Portal account.", err=True)
        click.echo(f"  3. If prompted, confirm this code: {highlighted_code}", err=True)
        click.echo("  4. Return to this terminal. sima-cli will continue automatically after authorization.", err=True)

    return poll_for_token(auth_cfg, data["device_code"], data["interval"], expires_in=data["expires_in"])

# ─────────────────────────────────────────────
# Decode ID token for user info
# ─────────────────────────────────────────────
def decode_jwt_payload(id_token: str) -> dict:
    """Decode the middle (payload) section of a JWT without verifying signature."""
    try:
        parts = id_token.split(".")
        if len(parts) != 3:
            return {}
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        decoded = base64.urlsafe_b64decode(payload_b64)
        return json.loads(decoded)
    except Exception:
        return {}

def extract_email(claims: dict) -> Optional[str]:
    """
    Extract email from common Auth0 / OIDC claim locations.
    Returns None if not found.
    """
    # 1️⃣ Standard OIDC
    if "email" in claims:
        return claims["email"]

    # 2️⃣ Namespaced user_info (your case)
    for key, value in claims.items():
        if isinstance(value, dict) and "email" in value:
            return value["email"]

    return None


def print_welcome_message(tokens: dict):
    """Print a friendly, colorful welcome message using click styling."""
    id_token = tokens.get("id_token")
    if not id_token:
        return

    claims = decode_jwt_payload(id_token)
    name = claims.get("name") or claims.get("nickname") or extract_email(claims) or "developer"

    # Styled parts
    styled_name = click.style(name, fg="yellow", bold=True)
    portal_name = click.style("SiMa Developer Portal", fg="cyan", bold=True)
    emoji = click.style("🎉", fg="magenta", bold=True)

    # stderr, like the login prompts, so it is not mixed into a command's stdout result.
    click.echo("\n" + click.style("═" * 60, fg="bright_black"), err=True)
    click.echo(f"{emoji}  Welcome back, {styled_name} ({extract_email(claims)})!  {emoji}", err=True)
    click.echo(f"    You are now signed in to the {portal_name}.", err=True)
    click.echo(click.style("═" * 60, fg="bright_black") + "\n", err=True)

# ─────────────────────────────────────────────
# Unified token access
# ─────────────────────────────────────────────
def get_or_refresh_tokens(force=False):
    """Get a valid access token; refresh or reauthenticate if needed."""
    auth_cfg = get_auth_config()
    tokens = load_tokens()

    if tokens and is_token_valid(tokens) and not force:
        tokens = _ensure_access_token_requirements(tokens, auth_cfg)
        if tokens:
            return tokens
        return None

    if tokens and tokens.get("refresh_token"):
        refreshed = refresh_access_token(auth_cfg, tokens["refresh_token"])
        if refreshed:
            refreshed = _ensure_access_token_requirements(refreshed, auth_cfg)
            if refreshed:
                print_welcome_message(refreshed)
                return refreshed
            return None
        click.echo("⚠️ Refresh failed, falling back to new login.", err=True)

    new_tokens = login_auth0(auth_cfg)
    new_tokens = _ensure_access_token_requirements(new_tokens, auth_cfg)
    if not new_tokens:
        return None
    print_welcome_message(new_tokens)
    return new_tokens

def get_cached_access_token():
    tokens = load_tokens()
    if tokens:
        return tokens.get('access_token')
    
    return None

# ─────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────
if __name__ == "__main__":
    try:
        tokens = get_or_refresh_tokens()
        print("\n🎟️ Tokens ready for use:")
        print(json.dumps(tokens, indent=2)[:500])  # truncated for safety
    except KeyboardInterrupt:
        print("\n🛑 Aborted by user.")
