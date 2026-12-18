"""Host-side lifecycle support for temporary CloudEx WireGuard sessions."""

import base64
import contextlib
import hashlib
import hmac
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests

from sima_cli.__version__ import __version__
from sima_cli.utils import tls


DEFAULT_ROOT = Path.home() / ".sima-cli" / "cloudex"
FORWARDER_NAME = "kerrigan-p2p-forwarder"
MACOS_TUNNEL_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"
MACOS_WIREGUARD_INSTALL = "Install WireGuard CLI support with: brew install wireguard-tools"
# Reports change only on state transitions. Allow scheduling/reporting margin
# beyond the forwarder's 120-second recovery budget, without trusting a PID forever.
RECOVERY_REPORT_MAX_AGE_SECONDS = 150
RECOVERY_STATUS_TIMEOUT_SECONDS = 3
TRANSIENT_API_STATUSES = {429, 500, 502, 503, 504}
CONNECTION_SETUP_TIMEOUT_SECONDS = 60
RELAY_SETUP_WINDOW_SECONDS = 35
DIRECT_SETUP_WINDOW_SECONDS = 20
MIN_DIRECT_SETUP_WINDOW_SECONDS = 12
DIRECT_ONLY_ATTEMPTS = 3
TRANSPORT_LABELS = {"p2p": "direct", "routed": "relay"}
DIAGNOSTIC_LOG_LINES = 50
ICE_SELECTION_TIMING = re.compile(r"ICE diagnostics phase=selected elapsed_ms=([0-9]{1,6}) pairs=[0-9]{1,6}")
MAX_DIAGNOSTIC_TIMING_MS = 900_000
LEASE_EXPIRED = "lease expired"
# Tunnel address schemes, best first. stable-v1 is 10.252 only; stable-v2
# accepts any of 10.251-10.254, one range per cloud environment.
ADDRESS_SCHEME_V1 = "stable-v1"
ADDRESS_SCHEME_V2 = "stable-v2"
ADDRESS_SCHEME_PREFERENCE = (ADDRESS_SCHEME_V2, ADDRESS_SCHEME_V1)
SAFE_FORWARDER_STAGES = {
    "session configuration accepted",
    "joined authenticated signaling session",
    "local ICE credentials sent",
    "remote ICE credentials received",
    "selected ICE path direct",
    "selected ICE path relay",
    "ICE connectivity established",
    "starting WireGuard tunnel",
    "WireGuard public key sent through signaling",
    "WireGuard public key received through signaling",
    "WireGuard public key acknowledged through signaling",
    "WireGuard handshake confirmed",
    "signaling authorization rejected",
    "signaling session not found",
    "signaling session conflict",
    "signaling rate limited",
}
UPLOAD_FORWARDER_STAGES = SAFE_FORWARDER_STAGES | {
    "ICE candidate gathering complete",
    "ICE connection state Checking",
    "ICE connection state Connected",
    "ICE connection state Completed",
    "ICE connection state Disconnected",
    "ICE connection state Failed",
    "ICE connection state Closed",
}


class CloudExError(RuntimeError):
    """A user-actionable CloudEx failure."""


class LoginRequired(CloudExError):
    """The caller must sign in before this request can be authorized.

    Raised by the allocation services -- NeatOps for Vulcan, Arthas for the
    Developer Portal -- so a command can open browser sign-in and retry, while
    permission failures and outages stay ordinary errors that do not.
    """


def json_request(method, url, service, *, timeout=20, **kwargs):
    """Call an allocation service and read a JSON object back, or nothing.

    Redirects are never followed: every one of these is an authorized API call
    to a configured origin, and a redirect elsewhere must not carry the
    Authorization header with it. A body that is not a JSON object reads as
    empty, so a caller branches on the status rather than on a type.
    """
    try:
        response = tls.request(method, url, timeout=timeout, allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise CloudExError(
            "{} is unavailable; check your connection and retry".format(service)) from None
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return response.status_code, payload


def https_origin(value, message):
    """Return an HTTPS origin with no path, credentials, query or fragment.

    Service addresses come from configuration this process reads rather than
    from the caller, and a bare origin is all any of them is allowed to be, so
    anything else is a misconfiguration rather than a request to normalize.
    """
    if not isinstance(value, str):
        raise CloudExError(message)
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in {"", "/"}):
        raise CloudExError(message)
    return value.rstrip("/")


class TransportError(CloudExError):
    """The API could not be reached because of a timeout or connection failure."""


class APIError(CloudExError):
    def __init__(self, status, detail):
        self.status = status
        self.detail = detail
        super().__init__("CloudEx API {}: {}".format(status, detail))


class DirectHandshakeError(CloudExError):
    """A direct path failed and may succeed with fresh ICE candidates."""


class DeviceStartFailedError(CloudExError):
    """The service reported that the DevKit side of the ICE session failed to start.

    Kerrigan fails devices.p2p.ice.start at once, without waiting, while a
    DevKit is still booting after a power cycle (or its old peer is still
    recorded), so the power-cycle reconnect retries it; a plain connect does not.
    """


class CleanupPendingError(CloudExError):
    """The service still holds a closed session until the appliance confirms cleanup."""


class DeviceNotJoinedError(DirectHandshakeError):
    """Setup expired while the service still reported the DevKit as not joined.

    `/v1/p2p/ice-sessions` accepts a session without checking the DevKit, so a
    DevKit that is still booting shows up only as a session it never joins.
    """


def decode_key(value):
    """Decode and validate an allocation key without persisting the key itself."""
    try:
        raw = base64.b64decode(value.strip(), validate=True)
        profile = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CloudExError("--key must be a valid Base64 CloudEx allocation key") from exc
    required = {"environment", "api_url", "requester", "allocation_id", "allocation_secret"}
    if not isinstance(profile, dict) or set(profile) != required:
        raise CloudExError("--key is not a valid CloudEx allocation key")
    if not all(isinstance(profile.get(name), str) and profile[name] for name in required):
        raise CloudExError("--key contains an invalid value")
    if len(profile["allocation_secret"]) < 32:
        raise CloudExError("--key contains an invalid allocation secret")
    # The environment is a descriptive label; api_url selects the backend.
    return profile


def _signature(secret, method, path, requester, timestamp, nonce, body):
    message = "\n".join((
        "kerrigan-p2p-v1",
        method.upper(),
        path,
        requester,
        timestamp,
        nonce,
        hashlib.sha256(body).hexdigest(),
    ))
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


class CloudExAPI:
    def __init__(self, url, requester, secret, allocation_id):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise CloudExError("CloudEx API must be an HTTPS origin")
        self.url = url.rstrip("/")
        self.requester = requester
        self.secret = secret
        self.allocation_id = allocation_id
        # Whether the last call gave up on an attempt whose outcome is unknown
        # (no reply, or a 5xx) before retrying: the service may still have
        # completed it. A 409/429 reply is a definite answer and does not count.
        self.last_uncertain = False

    @classmethod
    def from_profile(cls, profile):
        return cls(
            profile["api_url"],
            profile["requester"],
            profile["allocation_secret"],
            profile["allocation_id"],
        )

    @classmethod
    def from_session(cls, session):
        return cls(
            session["api_url"],
            session["requester"],
            session["api_secret"],
            session["allocation_id"],
        )

    def call(self, method, path, data=None, deadline=None, *, preserve_deadline_error=False):
        body = json.dumps(data, separators=(",", ":")).encode() if data is not None else b""
        self.last_uncertain = False
        last_error = None
        last_cause = None
        for attempt in range(4):
            remaining = deadline - time.time() if deadline is not None else None
            if remaining is not None and remaining <= 0:
                if preserve_deadline_error and last_error is not None:
                    raise last_error from last_cause
                raise CloudExError("CloudEx API request timed out during connection setup") from last_cause
            timestamp = str(int(time.time()))
            nonce = uuid.uuid4().hex
            headers = {
                "content-type": "application/json",
                "x-p2p-requester": self.requester,
                "x-p2p-timestamp": timestamp,
                "x-p2p-nonce": nonce,
                "x-p2p-signature": _signature(
                    self.secret, method, path, self.requester, timestamp, nonce, body
                ),
                "x-p2p-allocation-id": self.allocation_id,
            }
            try:
                response = tls.request(
                    method,
                    self.url + path,
                    data=body or None,
                    headers=headers,
                    timeout=min(15, remaining) if remaining is not None else 15,
                )
            except requests.RequestException as exc:
                transport_failure = isinstance(
                    exc, (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError)
                ) and not isinstance(exc, requests.exceptions.SSLError)
                error_type = TransportError if transport_failure else CloudExError
                last_error = error_type("CloudEx API is unavailable")
                last_cause = exc
                if attempt == 3 or (preserve_deadline_error and deadline is not None and time.time() >= deadline):
                    raise last_error from exc
                self.last_uncertain = True
            else:
                if response.ok:
                    try:
                        return response.json()
                    except ValueError as exc:
                        raise CloudExError("CloudEx API returned an invalid response") from exc
                detail = response.text[:4096]
                last_error = APIError(response.status_code, detail)
                last_cause = None
                if attempt == 3 or response.status_code not in TRANSIENT_API_STATUSES | {409}:
                    raise last_error
                if response.status_code >= 500:
                    self.last_uncertain = True
            delay = 0.5 * (attempt + 1)
            if deadline is not None:
                delay = min(delay, max(0, deadline - time.time()))
                if delay <= 0:
                    if preserve_deadline_error:
                        raise last_error from last_cause
                    raise CloudExError("CloudEx API request timed out during connection setup") from last_cause
            time.sleep(delay)
        raise AssertionError("unreachable")


class SessionStore:
    """Mode-0600, one-file-per-session state prepared for concurrent sessions."""

    def __init__(self, root=None):
        self.root = Path(root or DEFAULT_ROOT).expanduser()
        self.sessions_dir = self.root / "sessions"
        self.recovery_dir = self.root / "recovery"
        self.runtime_dir = self.root / "runtime"

    def ensure(self):
        self.sessions_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.recovery_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.sessions_dir.chmod(0o700)
        self.recovery_dir.chmod(0o700)
        self.runtime_dir.chmod(0o700)

    def path(self, session_id):
        return self.sessions_dir / (session_id + ".json")

    def recovery_path(self, session_id):
        return self.recovery_dir / (session_id + ".json")

    def runtime_paths(self, session_id):
        directory = self.runtime_dir / session_id
        return directory, directory / "config.json", directory / "report.json", directory / "forwarder.log"

    def _write(self, session, path):
        self.ensure()
        temporary = path.with_suffix(".tmp")
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(session, stream, separators=(",", ":"), sort_keys=True)
            os.replace(str(temporary), str(path))
        except BaseException:
            # It holds the session's credentials, and nothing else removes it.
            with contextlib.suppress(OSError):
                temporary.unlink()
            raise
        path.chmod(0o600)

    def write(self, session):
        # Under the lock extend() holds, so neither replaces the other's change
        # or temporary file. Without the lock the record is still written.
        with self._records_lock():
            self._write(session, self.path(session["session_id"]))

    @contextlib.contextmanager
    def _records_lock(self):
        """Serialize a record's conditional update with other writes and its deletion.

        Held for local reads and writes only, never across a request. The lock
        file is separate and never removed, because records are replaced and
        unlinked. Yields False where it cannot be taken (a filesystem without
        locks, an unwritable store), so each caller decides what is safe then.
        """
        descriptor = None
        locked = False
        try:
            try:
                self.ensure()
                descriptor = os.open(str(self.root / "sessions.lock"), os.O_RDWR | os.O_CREAT, 0o600)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                locked = True
            except OSError:
                pass
            yield locked
        finally:
            if descriptor is not None:
                os.close(descriptor)  # Releases the lock.

    def extend(self, session_id, expires_at):
        """Move a stored record's end later, if the record is still there.

        Rereads the record under the lock and changes that one field, so a
        record another command deleted is never recreated with its credentials,
        and fields another command changed are not put back. Nothing is stored
        without the lock, or where the write fails: the end is then read from
        the service again next time.
        """
        with self._records_lock() as locked:
            if not locked:
                return
            path = self.path(session_id)
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                if record["expires_at"] < expires_at:
                    record["expires_at"] = expires_at
                    self._write(record, path)
            except (OSError, ValueError, KeyError, TypeError):
                return

    def write_recovery(self, session):
        """Retain cleanup evidence without presenting it as a connection."""
        self._write(session, self.recovery_path(session["session_id"]))

    def clear_recovery(self, session_id):
        self.recovery_path(session_id).unlink(missing_ok=True)

    def delete(self, session_id, preserve_log=False):
        """Delete session credentials and state, optionally retaining safe evidence.

        Forwarder logs contain lifecycle stages and packet counters, not the
        signaling credentials stored in config.json. Failed connects may cite
        this path to the user, so the log must outlive successful cleanup.
        """
        # Without the lock the record still goes: only extend() needs to hold back.
        with self._records_lock():
            self.path(session_id).unlink(missing_ok=True)
        self.clear_recovery(session_id)
        directory, config, report, log = self.runtime_paths(session_id)
        for path in (config, report):
            path.unlink(missing_ok=True)
        if not preserve_log:
            log.unlink(missing_ok=True)
        try:
            directory.rmdir()
        except (FileNotFoundError, OSError):
            pass

    @staticmethod
    def _read_records(directory):
        try:
            paths = sorted(directory.glob("*.json"))
        except OSError as exc:
            raise CloudExError("CloudEx session state cannot be read") from exc
        sessions = []
        for path in paths:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                if value.get("session_id") == path.stem:
                    sessions.append(value)
            except (OSError, ValueError, AttributeError):
                continue
        return sessions

    def list(self):
        """List established connections, migrating old incomplete rows."""
        sessions = self._read_records(self.sessions_dir)
        visible = []
        for session in sessions:
            target = session.get("target")
            if isinstance(target, str) and target:
                visible.append(session)
                continue
            self.write_recovery(session)
            self.path(session["session_id"]).unlink(missing_ok=True)
        return visible

    def list_recovery(self):
        # Trigger migration of records written by older sima-cli builds.
        self.list()
        return self._read_records(self.recovery_dir)


def find_forwarder():
    override = os.environ.get("SIMA_CLOUDEX_FORWARDER")
    # An explicit path is authoritative. This supports controlled installations
    # and avoids silently using a different system binary after a bad override.
    if override:
        candidates = [override]
    else:
        candidates = []
        discovered = shutil.which(FORWARDER_NAME)
        if discovered:
            candidates.append(discovered)
        candidates.extend(["/usr/local/bin/" + FORWARDER_NAME, "/usr/bin/" + FORWARDER_NAME])
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return Path(candidate)
    raise CloudExError(
        "CloudEx native forwarder is not installed; install the current Kerrigan P2P host package"
    )


def authorize_admin():
    try:
        result = subprocess.run(["sudo", "-v"], check=False)
    except OSError as exc:
        raise CloudExError("sudo is required to create the encrypted tunnel") from exc
    if result.returncode:
        raise CloudExError("administrator authorization was not granted")


def _read_report(path):
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return report if isinstance(report, dict) else {}


def _forwarder_stages_seen(log_path):
    """Every known lifecycle stage the forwarder has logged, in any order."""
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return set()
    prefix = "kerrigan-p2p-forwarder:"
    stages = {line[len(prefix):].strip() if line.startswith(prefix) else line.strip() for line in lines}
    return stages & SAFE_FORWARDER_STAGES


def _forwarder_log_state(log_path):
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "", ""
    last_stage = ""
    selected_path = ""
    for line in lines:
        prefix = "kerrigan-p2p-forwarder:"
        stage = line[len(prefix):].strip() if line.startswith(prefix) else line.strip()
        if stage in SAFE_FORWARDER_STAGES:
            last_stage = stage
        if stage in {"selected ICE path direct", "selected ICE path relay"}:
            selected_path = stage.rsplit(" ", 1)[-1]
    return last_stage, selected_path


def _host_diagnostic_context():
    system = platform.system()
    os_type = system
    version = ""
    if system == "Darwin":
        os_type = "macOS"
        version = platform.mac_ver()[0]
        if not version:
            version = "Darwin " + platform.release()
    elif system == "Linux":
        try:
            distribution = platform.freedesktop_os_release()
        except (AttributeError, OSError):
            distribution = {}
        name = distribution.get("NAME", "").replace("/", " ")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+() -]{0,79}", name):
            name = distribution.get("ID", "")
        kernel_release = platform.release()
        labels = [name] if name and name != "Linux" else []
        if "microsoft" in kernel_release.casefold():
            labels.append("WSL2")
        if labels:
            os_type = "Linux (" + " ".join(labels) + ")"
        version = distribution.get("VERSION_ID") or distribution.get("VERSION") or "kernel " + kernel_release
    else:
        version = platform.release()
    values = {"host_os": os_type, "host_os_version": version,
              "host_arch": platform.machine(), "sima_cli_version": __version__}
    return {key: value for key, value in values.items()
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+() -]{0,95}", value)}


def _submit_diagnostics(api, session, store, reason, report_diagnostics=None, *, setup_ms=None):
    sid = session.get("remote_session_id")
    if session.get("diagnostics") is not True or not _valid_session_id(sid):
        return
    supports_timing = session.get("diagnostics_version") == 2
    if reason == "direct" and not supports_timing:
        return
    log_path = store.runtime_paths(session["session_id"])[3]
    stages = []
    timing = {}
    if supports_timing and setup_ms is not None and 0 <= setup_ms <= MAX_DIAGNOSTIC_TIMING_MS:
        timing["setup_ms"] = setup_ms
    try:
        limit = 64 * 1024
        fd = os.open(str(log_path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as log:
            info = os.fstat(log.fileno())
            if stat.S_ISREG(info.st_mode):
                log.seek(max(0, info.st_size - limit))
                if log.tell():
                    log.readline(limit)
                for line in log.read(limit).decode("utf-8", errors="replace").splitlines():
                    prefix = "kerrigan-p2p-forwarder:"
                    event = line[len(prefix):].strip() if line.startswith(prefix) else line.strip()
                    if event in UPLOAD_FORWARDER_STAGES and (not stages or stages[-1] != event):
                        stages.append(event)
                    elif supports_timing:
                        selection = ICE_SELECTION_TIMING.fullmatch(event)
                        if selection and int(selection[1]) <= MAX_DIAGNOSTIC_TIMING_MS:
                            timing["ice_selection_ms"] = int(selection[1])
    except OSError:
        pass
    try:
        stages = stages[-32:]
        extra = {"timing": timing} if timing else {}
        if session.get("diagnostics_metadata") is True:
            try:
                client = _host_diagnostic_context()
            except Exception:
                # Host metadata is optional and must not disrupt a connection.
                client = None
            if client:
                extra["client"] = client
        if report_diagnostics is not None:
            report_diagnostics(api.allocation_id, sid, reason, stages, **extra)
        else:
            api.call("PUT", "/v1/p2p/ice-sessions/" + sid + "/diagnostics",
                     {"reason": reason, "stages": stages, **extra}, deadline=time.time() + 2)
    except CloudExError:
        # Evidence upload must never prevent connecting or releasing a lease.
        pass


def _diagnostic_log_excerpt(log_path):
    """Return bounded, credential-free native diagnostics for terminal output."""
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    prefix = "kerrigan-p2p-forwarder:"
    safe = [line.strip() for line in lines if line.startswith(prefix)]
    if not safe:
        return ""
    return "\n".join(safe[-DIAGNOSTIC_LOG_LINES:])


def _connection_deadline(allocated, overall_deadline=None):
    """Bound connection establishment independently from the session lifetime."""
    deadline = (overall_deadline if overall_deadline is not None
                else time.time() + CONNECTION_SETUP_TIMEOUT_SECONDS)
    for field in ("setup_expires_at", "expires_at"):
        try:
            candidate = float(allocated[field])
        except (KeyError, TypeError, ValueError):
            continue
        deadline = min(deadline, candidate)
    return deadline


def _lease_deadline(allocated):
    """The allocation's own term, or None when the response does not state one.

    setup_expires_at belongs to the session in hand: the service writes it per
    ICE session as min(allocation term, now + setup window), so a later attempt
    creates a session with a fresh setup window and only the term carries over.
    """
    try:
        return float(allocated["expires_at"])
    except (KeyError, TypeError, ValueError):
        return None


def _attempt_plan(transport, attempts, budget=CONNECTION_SETUP_TIMEOUT_SECONDS):
    """Split the connection deadline into per-attempt budgets, relay share first.

    A routed handshake needs RELAY_SETUP_WINDOW_SECONDS, and on a network that
    gathers only a relay candidate it is the only path that can connect. So the
    relay keeps its window from the start instead of inheriting whatever the
    direct attempts leave behind, and auto mode makes fewer direct attempts
    rather than ending on a relay attempt too short to finish a handshake.
    """
    if transport == "turn":
        return [("routed", budget)]
    if transport == "p2p":
        count = DIRECT_ONLY_ATTEMPTS if attempts is None else attempts
        return [("p2p", budget / count)] * count
    requested = 1 if attempts is None else attempts
    direct_window = min(requested * DIRECT_SETUP_WINDOW_SECONDS,
                        max(0.0, budget - RELAY_SETUP_WINDOW_SECONDS))
    count = min(requested, int(direct_window // MIN_DIRECT_SETUP_WINDOW_SECONDS))
    plan = [("p2p", direct_window / count)] * count if count else []
    return plan + [("routed", budget - sum(attempt for _transport, attempt in plan))]


def _paths_attempted(plan, budgets):
    """Describe each planned path and the setup budget it actually received."""
    described = []
    for index, (transport, _budget) in enumerate(plan):
        label = TRANSPORT_LABELS.get(transport, transport)
        if index < len(budgets):
            described.append("{} ({:.0f}s budget)".format(label, budgets[index]))
        else:
            described.append("{} (not tried; the connection deadline expired)".format(label))
    return ", ".join(described)


def _all_paths_failed(plan, budgets, error):
    detail = str(error) if error else "no connection attempt completed"
    return CloudExError(
        "CloudEx could not connect over any path. Tried: {}. Last failure: {}".format(
            _paths_attempted(plan, budgets), detail
        )
    )


def _forwarder_failure(log_path):
    stage, _ = _forwarder_log_state(log_path)
    suffix = "; last stage: " + stage if stage else ""
    try:
        detail = log_path.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        detail = ""
    mappings = {
        "a password is required": "administrator authorization is required; run CloudEx from an interactive terminal",
        "a terminal is required": "administrator authorization is required; run CloudEx from an interactive terminal",
        "no tty present": "administrator authorization is required; run CloudEx from an interactive terminal",
        "iproute2 is unavailable": "iproute2 is required to create the encrypted tunnel",
        "kernel wireguard is unavailable and wireguard-go is unavailable": "this kernel lacks WireGuard support and the wireguard-go fallback is not installed",
        "create userspace wireguard interface": "the wireguard-go fallback could not create the encrypted tunnel interface",
        "create wireguard interface": "the host could not create a kernel or userspace WireGuard interface",
        "assign wireguard address": "the host could not assign the CloudEx tunnel address",
        "start wireguard interface": "the host could not activate the CloudEx tunnel interface",
        "add wireguard route": "the host could not add the CloudEx device route",
        "configure wireguard interface": "the host could not configure the CloudEx tunnel interface",
        "configure wireguard peer": "the host could not configure the CloudEx WireGuard peer",
        "bind wireguard bridge": "the host could not bind the local CloudEx packet bridge",
        "trigger wireguard handshake": "the host could not send the initial CloudEx handshake packet",
        "wireguard key setup failed": "the host could not generate a WireGuard key pair",
        "receive wireguard public key": "WireGuard peer-key exchange timed out",
        "wireguard handshake timed out": "WireGuard handshake timed out after ICE connected",
        "join signaling": "the native forwarder could not join the signaling session",
        "wireguard is unavailable": "WireGuard support is unavailable on this host",
        "start wireguard-go": "the WireGuard interface could not start",
        "invalid session config": "the native forwarder rejected the session configuration",
    }
    if sys.platform == "darwin":
        for needle in ("wireguard is unavailable", "start wireguard-go"):
            mappings[needle] += ". " + MACOS_WIREGUARD_INSTALL
    for needle, message in mappings.items():
        if needle in detail:
            return message + suffix
    return "the native forwarder exited before connecting" + suffix


def _process_running(pid):
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _forwarder_running(pid):
    """Avoid signaling an unrelated process if a stale PID has been reused."""
    if not _process_running(pid):
        return False
    try:
        # The recorded PID is sudo's. On macOS its command line carries an
        # `env PATH=...` prefix that puts the forwarder name past the column
        # where BSD ps truncates without -ww, so a live tunnel looked stopped.
        result = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "command="],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and FORWARDER_NAME in result.stdout


def _wait_forwarder(session_id, process, report_path, log_path, deadline, progress,
                    remote_status=None, *, relay_deadline=None):
    previous = None
    next_remote_check = 0.0
    device_waiting = False
    while True:
        # Read local state even at the deadline. The forwarder can complete
        # between the previous poll and the end of the setup window.
        stage, selected_path = _forwarder_log_state(log_path)
        report = _read_report(report_path)
        if report.get("session_id") != session_id:
            report = {}
        if report.get("status") == "connected":
            return report
        if report.get("status") == "failed":
            raise CloudExError(_forwarder_failure(log_path))
        path = report.get("path")
        if path not in {"direct", "relay"}:
            path = selected_path
        if stage == "WireGuard handshake confirmed":
            # The log can precede the final report. Retain the selected path
            # from the checking report or the lifecycle log in that case.
            return {"session_id": session_id, "status": "connected", "path": path or "unknown"}
        if path == "relay" and relay_deadline is not None:
            deadline = max(deadline, relay_deadline)
        if time.time() >= deadline:
            break
        if stage and stage != previous:
            progress.update({
                "joined authenticated signaling session": "Host joined signaling; waiting for DevKit",
                "local ICE credentials sent": "Host ICE credentials sent; waiting for DevKit",
                "remote ICE credentials received": "DevKit joined; checking ICE paths",
            }.get(stage, stage))
            previous = stage
        if remote_status is not None and time.monotonic() >= next_remote_check:
            next_remote_check = time.monotonic() + 1
            try:
                remote = remote_status(deadline)
            except CloudExError:
                remote = None
            if isinstance(remote, dict):
                remote_state = remote.get("status")
                device_waiting = remote_state == "waiting_for_device"
                if remote_state == "failed":
                    detail = remote.get("last_error")
                    if not isinstance(detail, str) or not detail.strip():
                        detail = "DevKit ICE startup failed"
                    raise DeviceStartFailedError(
                        detail.replace("\n", " ")[:300] + "; host diagnostics: " + str(log_path)
                    )
                if remote_state == "waiting_for_device":
                    progress.update("Host joined signaling; waiting for DevKit startup")
                elif remote_state == "gathering_candidates":
                    progress.update("Both peers joined; exchanging ICE candidates")
        remaining = deadline - time.time()
        if remaining <= 0:
            continue
        if process.poll() is not None:
            raise CloudExError(_forwarder_failure(log_path) + "; host diagnostics: " + str(log_path))
        time.sleep(min(0.2, remaining))
    last_stage = "; last host stage: " + stage if stage else ""
    diagnostics = _diagnostic_log_excerpt(log_path)
    log_output = "\nForwarder log ({}):\n{}".format(log_path, diagnostics) if diagnostics else ""
    # The service reports waiting_for_device until both roles join. Blame the
    # DevKit only when the host's own log shows the host joined and never
    # received the DevKit's credentials: the last status poll can predate them.
    seen = _forwarder_stages_seen(log_path)
    devkit_absent = ("joined authenticated signaling session" in seen
                     and "remote ICE credentials received" not in seen)
    error = DeviceNotJoinedError if device_waiting and devkit_absent else DirectHandshakeError
    raise error(
        "CloudEx connection setup deadline expired" + last_stage
        + "; host diagnostics: " + str(log_path) + log_output
    )


def device_metadata(source):
    """Read board identity separately from allocation and ICE session IDs."""
    nested = source.get("device")
    nested = nested if isinstance(nested, dict) else {}
    result = {}
    for field, keys in (("device_id", ("device_id", "target_id", "devkit_id")),
                        ("location", ("location", "device_location", "geo"))):
        for values, candidates in ((source, keys), (nested, keys + (("id",) if field == "device_id" else ()))):
            value = next((values[k] for k in candidates
                          if isinstance(values.get(k), str) and values[k].strip()), None)
            if value:
                result[field] = value
                break
    return result


def _device_label(allocated, allocation_id):
    for key in ("target_id", "device_id", "devkit_id", "device_name", "name"):
        value = allocated.get(key)
        if isinstance(value, str) and value:
            return value
    device = allocated.get("device")
    if isinstance(device, dict):
        for key in ("display_name", "name", "target_id", "id"):
            value = device.get(key)
            if isinstance(value, str) and value:
                return value
    return "DevKit " + allocation_id[:8]


def _creation_definitely_rejected(error):
    if not isinstance(error, APIError):
        return False
    if error.status in {401, 403}:
        return True
    if error.status != 409:
        return False
    try:
        detail = json.loads(error.detail).get("error", "")
    except (TypeError, ValueError):
        detail = str(error.detail)
    return detail == "an ICE session is already active for this allocation"


def _valid_session_id(value):
    return isinstance(value, str) and len(value) == 32 and all(
        character in "0123456789abcdef" for character in value
    )


def _remote_session_id(session, store):
    """Resolve the service session ID, including records from older clients."""
    candidate = session.get("remote_session_id")
    if _valid_session_id(candidate):
        return candidate
    _runtime, _config, report_path, _log = store.runtime_paths(session["session_id"])
    candidate = _read_report(report_path).get("session_id")
    return candidate if _valid_session_id(candidate) else session["session_id"]


def _reconcile_existing_connection(profile, store, progress):
    """Reuse a live allocation owner or clean stale state before reconnecting."""
    existing = [
        session for session in store.list()
        if session.get("allocation_id") == profile["allocation_id"]
    ]
    inspected = [(session, inspect_session(session, store)) for session in existing]
    for session, status in inspected:
        if status["connected"]:
            progress.update("Existing CloudEx tunnel is already connected")
            session["ice_path"] = status["path"]
            session["remote_session_id"] = _remote_session_id(session, store)
            store.write(session)
            return session
    if any(status["status"] == "link unverified" for _, status in inspected):
        raise CloudExError(
            "Your existing CloudEx tunnel is still running and was left untouched, "
            "but its status could not be confirmed with the CloudEx service. "
            "Your DevKit may still be reachable. Try again in a minute, or run "
            "sima-cli cloudex disconnect to end the session before connecting again."
        )
    if any(status["status"] == "recovery failed" for _, status in inspected):
        raise CloudExError(
            "Use sima-cli cloudex disconnect to end the existing session before connecting again. "
            "Automatic recovery has failed; this connect attempt left the session untouched."
        )
    if any(status["status"] == "reconnecting" for _, status in inspected):
        raise CloudExError(
            "Use sima-cli cloudex disconnect if you want to end the existing session. "
            "The tunnel is recovering from a network interruption and was left untouched; "
            "wait a moment and retry connect."
        )
    for session, _status in inspected:
        progress.update("Cleaning up a previous CloudEx tunnel")
        disconnect_session(session, store, progress, authorize=False)
    return None


def _forwarder_sudo_prefix(progress=None):
    """Install missing macOS tools as the user, then expose them through sudo."""
    prefix = ["sudo", "-n", "--"]
    if sys.platform != "darwin":
        return prefix
    missing = [name for name in ("wg", "wireguard-go")
               if shutil.which(name, path=MACOS_TUNNEL_PATH) is None]
    if missing:
        brew = shutil.which("brew", path=MACOS_TUNNEL_PATH)
        if brew is None:
            raise CloudExError(
                "CloudEx requires {} on macOS. Install Homebrew, then retry CloudEx; "
                "missing WireGuard dependencies will be installed automatically.".format(
                    ", ".join(missing)
                )
            )
        packages = ["wireguard-tools" if name == "wg" else name for name in missing]
        if progress:
            progress.update("Installing missing WireGuard dependencies with Homebrew")
        environment = dict(os.environ, PATH=MACOS_TUNNEL_PATH)
        try:
            result = subprocess.run(
                [brew, "install", *packages],
                env=environment, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=600,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CloudExError(
                "Could not install WireGuard dependencies with Homebrew. " + MACOS_WIREGUARD_INSTALL
            ) from exc
        if result.returncode:
            detail = (result.stderr or result.stdout or "Homebrew failed").strip()
            raise CloudExError("WireGuard dependency installation failed: " + detail[-1024:])
        missing = [name for name in ("wg", "wireguard-go")
                   if shutil.which(name, path=MACOS_TUNNEL_PATH) is None]
        if missing:
            raise CloudExError(
                "Homebrew completed but CloudEx still cannot find: {}. {}".format(
                    ", ".join(missing), MACOS_WIREGUARD_INSTALL
                )
            )
    return prefix + ["/usr/bin/env", "PATH=" + MACOS_TUNNEL_PATH]


def _own_process_group():
    """Detach the forwarder from the caller's job, as an interactive shell would.

    When connect is the only command of a terminal session (``bash -lc``,
    ``wsl -e``, ``ssh -t host cmd``), that session's exit sends SIGHUP to the
    foreground process group, and sudo relays it to the forwarder. A separate
    process group avoids that. start_new_session would also drop the
    controlling terminal that sudo's cached credentials are scoped to.
    """
    if sys.version_info >= (3, 11):
        return {"process_group": 0}
    return {"preexec_fn": os.setpgrp}


def _forwarder_address_schemes(forwarder):
    """Return the address schemes the pinned forwarder binary lists.

    Old or operator-pinned binaries list none and keep the legacy scheme.
    """
    try:
        result = subprocess.run([str(forwarder), "--capabilities"], check=True,
                                capture_output=True, text=True, timeout=2)
        payload = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return frozenset()
    schemes = payload.get("address_schemes") if isinstance(payload, dict) else None
    if not isinstance(schemes, list):
        return frozenset()
    return frozenset(scheme for scheme in schemes if isinstance(scheme, str))


def _api_error_message(exc):
    """The server's refusal text, from a JSON {"error": ...} envelope or bare."""
    try:
        envelope = json.loads(exc.detail)
    except (TypeError, ValueError):
        return exc.detail  # Retain compatibility with an unwrapped error message.
    return envelope.get("error") if isinstance(envelope, dict) else None


def _create_ice_session(api, request_id, address_schemes, deadline):
    def create(scheme):
        data = {"request_id": request_id}
        if scheme:
            data["address_scheme"] = scheme
        return api.call("POST", "/v1/p2p/ice-sessions", data, deadline=deadline)

    scheme = next((s for s in ADDRESS_SCHEME_PREFERENCE if s in address_schemes), None)
    try:
        return create(scheme)
    except APIError as exc:
        # Both refusals below are validation errors returned before a session
        # is created, so each retry reuses the same idempotency key and
        # deadline. Every other error, and any error on a retry, is final.
        if not (scheme and exc.status == 400):
            raise
        refusal = _api_error_message(exc)
        if refusal == "ICE session creation requires request_id only":
            return create(None)  # Older servers reject any extra field.
        if (refusal == "unsupported address_scheme" and scheme == ADDRESS_SCHEME_V2
                and ADDRESS_SCHEME_V1 in address_schemes):
            return create(ADDRESS_SCHEME_V1)  # Servers that predate stable-v2.
        raise


def connect(profile, store, progress, attempts=None, transport="auto", *, report_diagnostics=None):
    """Create a session and return its durable local record."""
    from .installer import ensure_forwarder

    authorize_admin()
    api = CloudExAPI.from_profile(profile)
    existing = _reconcile_existing_connection(profile, store, progress)
    if existing:
        return existing
    sudo_prefix = _forwarder_sudo_prefix(progress=progress)
    # Pin the installed version before probing, so a later symlink switch
    # cannot make the session use a different binary than the one negotiated.
    forwarder = Path(ensure_forwarder(progress=progress)).resolve()
    address_schemes = _forwarder_address_schemes(forwarder)
    plan = _attempt_plan(transport, attempts)
    last_error = None
    budgets = []
    # The deadline bounds the setup windows, not the teardown between them.
    connection_deadline = time.time() + CONNECTION_SETUP_TIMEOUT_SECONDS
    for number, (selected_transport, attempt_budget) in enumerate(plan, 1):
        now = time.time()
        if now >= connection_deadline:
            break
        started = time.monotonic()
        # The last attempt also inherits what the earlier ones did not spend, so
        # a direct path that fails fast hands its remaining budget to the relay.
        attempt_deadline = (connection_deadline if number == len(plan)
                            else min(connection_deadline, now + attempt_budget))
        # P2P can also select TURN. Give an attempt that uses relay a longer
        # setup window while preserving the overall and server deadlines.
        relay_deadline = min(connection_deadline, now + RELAY_SETUP_WINDOW_SECONDS)
        routed_follows = any(later == "routed" for later, _budget in plan[number:])
        if selected_transport == "routed":
            attempt_deadline = max(attempt_deadline, relay_deadline)
        budgets.append(attempt_deadline - now)
        session_id = uuid.uuid4().hex
        session = {
            "version": 1,
            "session_id": session_id,
            "environment": profile["environment"],
            "api_url": api.url,
            "requester": api.requester,
            "allocation_id": api.allocation_id,
            "api_secret": api.secret,
            "created_at": int(time.time()),
            "status": "creating",
        }
        store.write_recovery(session)
        progress.update("Requesting a DevKit session over the {} path ({}/{})".format(
            TRANSPORT_LABELS.get(selected_transport, selected_transport), number, len(plan)
        ))
        try:
            allocated = _create_ice_session(api, session_id, address_schemes, attempt_deadline)
            if not isinstance(allocated, dict):
                raise CloudExError("CloudEx API returned an invalid session configuration")
            remote_session_id = allocated.get("session_id")
            if not _valid_session_id(remote_session_id):
                raise CloudExError("CloudEx API returned an invalid session identifier")
            session["remote_session_id"] = remote_session_id
            if allocated.get("diagnostics") is True:
                session["diagnostics"] = True
                if allocated.get("diagnostics_version") == 2:
                    session["diagnostics_version"] = 2
                if allocated.get("diagnostics_metadata") is True:
                    session["diagnostics_metadata"] = True
            store.write_recovery(session)
            try:
                expires_at = float(allocated["expires_at"])
            except (KeyError, TypeError, ValueError) as exc:
                raise CloudExError("CloudEx API returned an invalid session expiration") from exc
            runtime, config_path, report_path, log_path = store.runtime_paths(session_id)
            runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
            report_path.touch(mode=0o600, exist_ok=False)
            config = dict(allocated)
            config.pop("diagnostics", None)
            config.pop("diagnostics_version", None)
            config.pop("diagnostics_metadata", None)
            config["transport"] = selected_transport
            config_path.write_text(json.dumps(config, separators=(",", ":")), encoding="utf-8")
            config_path.chmod(0o600)
            with log_path.open("x", encoding="utf-8") as log:
                process = subprocess.Popen(
                    sudo_prefix + [
                        str(forwarder), "session", "--role", "user",
                        "--config", str(config_path), "--report", str(report_path),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log,
                    text=True,
                    **_own_process_group(),
                )
            log_path.chmod(0o600)
            session.update(status="connecting", forwarder_pid=process.pid)
            store.write_recovery(session)
            # The allocation can expire before the planned window ends, so
            # report the window this attempt was given, not the planned one.
            effective_deadline = _connection_deadline(allocated, attempt_deadline)
            effective_relay_deadline = _connection_deadline(allocated, relay_deadline)
            lease_deadline = _lease_deadline(allocated)
            if routed_follows and (lease_deadline is None or lease_deadline - effective_deadline
                                   >= RELAY_SETUP_WINDOW_SECONDS):
                # The routed attempt after this one owns the window the plan
                # reserved, so a direct attempt that lands on the relay must not
                # spend it. Only the allocation's term can deny that attempt its
                # window, because its session gets a setup window of its own;
                # where the term itself is that short, finishing the handshake
                # already in hand is the better bet.
                effective_relay_deadline = effective_deadline
            # A budget is what the attempt may use, extension included.
            budgets[-1] = max(0.0, max(effective_deadline, effective_relay_deadline) - now)
            report = _wait_forwarder(
                remote_session_id,
                process,
                report_path,
                log_path,
                effective_deadline,
                progress,
                remote_status=lambda deadline: api.call(
                    "GET", "/v1/p2p/ice-sessions/" + remote_session_id,
                    deadline=deadline,
                ),
                relay_deadline=effective_relay_deadline,
            )
            wireguard = allocated.get("wireguard") or {}
            target = str(wireguard.get("remote_address") or "").partition("/")[0]
            if not target:
                raise CloudExError("CloudEx response did not include a WireGuard target")
            session.update(
                status="connected",
                # Sub-second: the power-cycle cleanup orders this against the cycle.
                connected_at=time.time(),
                expires_at=expires_at,
                ice_path=report.get("path", "unknown"),
                target=target,
                device=_device_label(dict(profile, **allocated), api.allocation_id),
                **dict(device_metadata(profile), **device_metadata(allocated)),
            )
            store.write(session)
            store.clear_recovery(session_id)
            config_path.unlink(missing_ok=True)
        except BaseException as exc:
            last_error = exc
            if _creation_definitely_rejected(exc):
                store.delete(session_id)
                raise
            progress.update("Cleaning up the failed connection attempt")
            try:
                disconnect_session(
                    session, store, progress, authorize=False, preserve_log=True
                )
            except Exception as cleanup_error:
                session["status"] = "cleanup-pending"
                store.write_recovery(session)
                raise CloudExError(
                    "Connection failed and cleanup is pending: {}. Run cloudex disconnect again.".format(cleanup_error)
                ) from exc
            finally:
                if isinstance(exc, Exception):
                    _submit_diagnostics(api, session, store, "failed", report_diagnostics)
            if not isinstance(exc, DirectHandshakeError):
                raise
            if number == len(plan):
                raise _all_paths_failed(plan, budgets, exc) from exc
            if routed_follows:
                # Tearing down a failed attempt, which the service can hold
                # while the appliance confirms, and any time an attempt spends
                # past its own deadline are not the untried relay's to lose, so
                # the deadline moves with them. That waiting has already
                # happened; the plan still hands out only its own 60s of setup
                # windows, and the allocation's term still bounds every one.
                connection_deadline += max(0.0, time.time() - attempt_deadline)
            next_transport = plan[number][0]
            progress.update("Connection setup timed out. Retrying over the relay" if next_transport == "routed"
                            else "Connection setup timed out. Retrying with fresh ICE candidates")
        else:
            if session["ice_path"] in {"direct", "relay"}:
                setup_ms = round((time.monotonic() - started) * 1000)
                _submit_diagnostics(api, session, store, session["ice_path"], report_diagnostics, setup_ms=setup_ms)
            return session
    raise _all_paths_failed(plan, budgets, last_error) from last_error


def _cleanup_pending(error):
    if not isinstance(error, APIError) or error.status != 409:
        return False
    try:
        detail = json.loads(error.detail).get("error", "")
    except (TypeError, ValueError):
        detail = str(error.detail)
    return detail in {"signaling session is closed or expired", "session closed or expired"}


def _active_allocation_session(api, progress, timeout=120):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return api.call("GET", "/v1/p2p/ice-sessions")
        except APIError as exc:
            if exc.status == 404:
                return None
            if not _cleanup_pending(exc):
                raise
        if time.monotonic() >= deadline:
            raise CleanupPendingError("remote tunnel cleanup is still pending")
        progress.update("Waiting for DevKit cleanup")
        time.sleep(1)


def _stop_forwarder(session):
    pid = session.get("forwarder_pid")
    if not _forwarder_running(pid):
        return
    result = subprocess.run(
        ["sudo", "-n", "kill", "-TERM", str(pid)],
        stdin=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode:
        raise CloudExError("the local tunnel process could not be stopped")
    deadline = time.monotonic() + 10
    while _forwarder_running(pid):
        if time.monotonic() >= deadline:
            raise CloudExError("local tunnel cleanup is still pending")
        time.sleep(0.1)


def stop_local_forwarder(session):
    """Stop only this host's forwarder; leave remote and allocation state alone."""
    _stop_forwarder(session)


def session_expired(session, now=None):
    """Whether a recorded allocation has passed its locally signed deadline."""
    expires_at = session.get("expires_at")
    if isinstance(expires_at, bool):
        return False
    try:
        deadline = float(expires_at)
    except (TypeError, ValueError):
        return False
    return deadline <= (time.time() if now is None else now)


def disconnect_requires_admin(session):
    """Whether disconnecting this record must stop a privileged process."""
    return _forwarder_running(session.get("forwarder_pid"))


def disconnect_session(session, store, progress, authorize=True, preserve_log=False):
    """Remove one local and remote session, preserving state until confirmed."""
    if session_over(session, store):
        # The allocation cannot be revived after its signed deadline.  Avoid a
        # remote cleanup request which will only fail once the service has
        # already discarded the session, but still stop a surviving local
        # forwarder before removing its credentials and runtime state.
        progress.update("Removing expired local CloudEx record")
        if disconnect_requires_admin(session):
            if authorize:
                authorize_admin()
            _stop_forwarder(session)
        store.delete(session["session_id"], preserve_log=preserve_log)
        return "expired"
    if authorize and disconnect_requires_admin(session):
        authorize_admin()
    api = CloudExAPI.from_session(session)
    progress.update("Stopping the local encrypted tunnel")
    _stop_forwarder(session)
    progress.update("Requesting DevKit tunnel cleanup")
    session_id = session["session_id"]
    remote_session_id = _remote_session_id(session, store)
    recovery_record = store.recovery_path(session_id).exists()
    closed_id = None
    try:
        api.call("DELETE", "/v1/p2p/ice-sessions/" + remote_session_id)
        closed_id = remote_session_id
    except APIError as exc:
        if exc.status != 404 and not _cleanup_pending(exc):
            raise
        # A terminal session can remain allocation-owned while the DevKit
        # finishes cleanup.  The service reports that state as 409 rather
        # than accepting another DELETE, so reconcile through the
        # allocation-scoped endpoint before attempting a new connection.
        active = _active_allocation_session(api, progress)
        if active:
            candidate = active.get("session_id")
            if not isinstance(candidate, str) or len(candidate) != 32:
                raise CloudExError("the active CloudEx session has an invalid identifier")
            recorded_ids = {
                _remote_session_id(recorded, store)
                for recorded in store.list()
                if recorded.get("session_id") != session_id
            }
            if candidate in recorded_ids:
                # This record is stale, but the allocation has since been
                # reconnected and that newer owner is also known locally.
                # Removing it would violate the user's explicit selection.
                store.delete(session_id, preserve_log=preserve_log)
                return "stale"
            try:
                api.call("DELETE", "/v1/p2p/ice-sessions/" + candidate)
                closed_id = candidate
            except APIError as delete_error:
                if delete_error.status != 404:
                    raise
    if closed_id:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                remote = api.call("GET", "/v1/p2p/ice-sessions/" + closed_id)
            except APIError as exc:
                if exc.status == 404:
                    break
                if _cleanup_pending(exc):
                    progress.update("Waiting for DevKit cleanup")
                    time.sleep(1)
                    continue
                raise
            if remote.get("cleanup_confirmed"):
                break
            progress.update("Waiting for DevKit cleanup")
            time.sleep(1)
        else:
            session["status"] = "cleanup-pending"
            if recovery_record:
                store.write_recovery(session)
            else:
                store.write(session)
            raise CleanupPendingError("remote tunnel cleanup is still pending")
    store.delete(session_id, preserve_log=preserve_log)
    return "disconnected"


def _remote_status(session, store, deadline=None):
    """Return service state, distinguishing transport loss from definite API errors."""
    return _remote_session(session, store, deadline)[0]


def _remote_session(session, store, deadline=None):
    """The service's state for a session, and its answer where it gave one.

    The answer is what the status was read from, so whoever needs another of
    its fields -- the session's current end -- costs no second request.
    """
    try:
        remote_session_id = _remote_session_id(session, store)
        # Preserve status-probe evidence without changing creation-timeout cleanup.
        remote = CloudExAPI.from_session(session).call(
            "GET", "/v1/p2p/ice-sessions/" + remote_session_id,
            **({"deadline": deadline, "preserve_deadline_error": True} if deadline is not None else {})
        )
    except APIError as exc:
        if exc.status == 404:
            return "not found", None
        if exc.status in TRANSIENT_API_STATUSES:
            return "unavailable", None
        status = "closed" if _cleanup_pending(exc) else "API error (HTTP {})".format(exc.status)
        return status, None
    except TransportError:
        return "unavailable", None
    except CloudExError:
        return "API error", None
    if not isinstance(remote, dict):
        return "unknown", None
    return str(remote.get("status", "unknown")), remote


def _record_later_end(session, store, remote):
    """Move a session's recorded end to the later one the service holds; never earlier.

    An operator can extend a DevKit while it is connected, and the forwarder
    follows that by itself (Kerrigan's `allocation-end-query-v1`): it asks the
    service shortly before its deadline and moves it, with no client process
    left running to be told. So the record learns the new end only when this
    client next reads the session. Without that, every check against the
    recorded end would give up a tunnel that is still working. An earlier or
    missing value changes nothing, as it changes nothing in the forwarder.
    Returns whether the record moved.
    """
    value = remote.get("expires_at") if isinstance(remote, dict) else None
    recorded = session.get("expires_at")
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or isinstance(recorded, bool) or not isinstance(recorded, (int, float))
            or value <= recorded):
        return False
    session["expires_at"] = value
    store.extend(session["session_id"], value)
    return True


def session_over(session, store, *, without_tunnel=False):
    """Whether a recorded session has ended, asking the service before giving up a live tunnel.

    The recorded end is the one the session was started with, or the latest
    this client has read since. Past it, a session whose forwarder still runs
    may have been extended, so its end is read from the service once before
    it is treated as over; a stopped forwarder means no tunnel to keep, and
    nothing is asked. An unreachable service leaves the recorded end standing,
    which is the behaviour before extensions existed.

    `without_tunnel` asks even with no forwarder running, for a caller that
    stopped the tunnel itself and is deciding whether the allocation lives on:
    a power cycle stops the old forwarder before it reconnects.
    """
    if not session_expired(session):
        return False
    if not without_tunnel and not _forwarder_running(session.get("forwarder_pid")):
        return True
    _status, remote = _remote_session(
        session, store, deadline=time.time() + RECOVERY_STATUS_TIMEOUT_SECONDS)
    _record_later_end(session, store, remote)
    return session_expired(session)


def _disconnect_reason(*, expired, running, local_status, remote_status):
    """Name the first failed check, or the expired lease while its tunnel still works."""
    if expired:
        return LEASE_EXPIRED
    if not running:
        return "tunnel stopped"
    if local_status != "connected":
        return "tunnel {}".format(local_status)
    if remote_status in {"not found", "closed"}:
        return "closed on server"
    if remote_status == "unavailable":
        return "CloudEx status unavailable"
    if remote_status.startswith("API error"):
        return "CloudEx " + remote_status
    if not remote_status.startswith("connected_"):
        return "server: {}".format(remote_status)
    return None


def _fresh_recovery_report(report):
    """Never let a live PID give an old recovery report unlimited authority."""
    try:
        # Go emits RFC3339Nano with 0-9 fractional digits. Python 3.8-3.10
        # fromisoformat accepts only 3 or 6; normalize to microseconds first.
        match = re.fullmatch(
            r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
            r"(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:[0-9]{2})",
            report["updated_at"],
        )
        if not match:
            return False
        seconds, fraction, zone = match.groups()
        microseconds = (fraction or "").ljust(6, "0")[:6]
        updated_at = datetime.fromisoformat(seconds + "." + microseconds + zone.replace("Z", "+00:00"))
        age = time.time() - updated_at.timestamp()
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return False
    return 0 <= age <= RECOVERY_REPORT_MAX_AGE_SECONDS


def inspect_session(session, store):
    """Return a credential-free connection view; remote errors become status."""
    _runtime, _config, report_path, _log = store.runtime_paths(session["session_id"])
    report = _read_report(report_path)
    running = _forwarder_running(session.get("forwarder_pid"))
    local_status = report.get("status", session.get("status", "unknown"))
    expired = session_expired(session)
    if running and not expired and local_status == "reconnecting":
        # Use a short request/retry budget, not a hard wall-clock limit:
        # requests does not bound DNS and times connect/read separately.
        # The report's age independently bounds local recovery evidence.
        remote_status, remote = _remote_session(
            session, store, deadline=time.time() + RECOVERY_STATUS_TIMEOUT_SECONDS)
    else:
        remote_status, remote = _remote_session(session, store)
    if _record_later_end(session, store, remote):
        expired = session_expired(session)
    remote_terminal = remote_status in {"not found", "closed", "expired"}
    connected = running and local_status == "connected" and remote_status.startswith("connected_")
    status = (
        "connected" if connected
        else "cleanup pending" if not expired and session.get("status") == "cleanup-pending"
        else "link unverified" if running and not expired
        and local_status == "connected" and remote_status == "unavailable"
        else "reconnecting" if running and not expired and local_status == "reconnecting"
        and _fresh_recovery_report(report) and not remote_terminal
        else "recovery failed" if running and not expired and not remote_terminal
        and local_status == "recovery-failed"
        else "disconnected"
    )
    return {
        "connected": connected,
        "status": status,
        "reason": ("Waiting for the existing network path to recover" if status == "reconnecting"
                   else _disconnect_reason(expired=expired, running=running,
                                           local_status=local_status, remote_status=remote_status)),
        "path": report.get("path", session.get("ice_path", "unknown")),
        "remote_status": remote_status,
    }


def run_benchmark(forwarder, target, duration_seconds):
    try:
        completed = subprocess.run(
            [str(forwarder), "benchmark", "--target", target, "--duration", "{}s".format(duration_seconds)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2 * duration_seconds + 20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CloudExError("benchmark could not run") from exc
    if completed.returncode:
        raise CloudExError("benchmark did not complete")
    try:
        report = json.loads(completed.stdout)
        result = {
            "parallel_streams": int(report["parallel_streams"]),
            "latency_ms": float(report["latency_ms"]),
            "host_to_device_throughput_mbps": float(report["host_to_device_throughput_mbps"]),
            "host_to_device_transferred_bytes": int(report["host_to_device_transferred_bytes"]),
            "device_to_host_throughput_mbps": float(report["device_to_host_throughput_mbps"]),
            "device_to_host_transferred_bytes": int(report["device_to_host_transferred_bytes"]),
        }
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise CloudExError("benchmark returned an invalid bidirectional report") from exc
    if result["parallel_streams"] < 2 or any(value <= 0 for value in result.values()):
        raise CloudExError("benchmark returned an invalid bidirectional report")
    return result
