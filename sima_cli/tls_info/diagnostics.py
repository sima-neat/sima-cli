"""What the TLS stack behind sima-cli is, and what one HTTPS endpoint negotiates with it.

Everything reported here is observed, never inferred. TLS 1.3 or an AES cipher
says nothing about post-quantum key exchange; the key-exchange group is only
reported when this Python can read it (``SSLSocket.group``, new in Python
3.15). Otherwise it is "unknown", and so is the post-quantum status.
"""

import os
import platform
import re
import socket
import ssl
import sys
from urllib.parse import urlsplit, urlunsplit

import requests
import urllib3
from requests.utils import DEFAULT_CA_BUNDLE_PATH, extract_zipped_paths, get_environ_proxies, select_proxy

from sima_cli.__version__ import __version__
from sima_cli.utils import tls

UNKNOWN = "unknown"
# requests honors these two; the OpenSSL ones below change urllib, pip and git, not requests.
CA_BUNDLE_VARIABLES = ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")
OPENSSL_TRUST_VARIABLES = ("SSL_CERT_FILE", "SSL_CERT_DIR")
PROXY_VARIABLES = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY")
# Clients that set trust_env = False: they ignore REQUESTS_CA_BUNDLE, CURL_CA_BUNDLE and every proxy
# variable, verify against certifi and connect directly. Keep in step with security/tls-inventory.md.
TRUST_ENV_FALSE_CLIENTS = ("downloads from artifacts.neat.sima.ai and Artifactory", "parallel downloads",
                           "Model Zoo", "App Zoo", "update and SWU indexes", "Artifactory helpers",
                           "Artifactory container tags")


def redact_url(value):
    """Drop credentials, path, query and fragment: an origin is all a report needs."""
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "<unparseable>"
    if not parts.scheme or not host:
        return value if "@" not in value else "<redacted>"
    netloc = "[{}]".format(host) if ":" in host else host
    if port is not None:
        netloc = "{}:{}".format(netloc, port)
    if parts.username is not None or parts.password is not None:
        netloc = "***@" + netloc
    return urlunsplit((parts.scheme, netloc, "", "", ""))


def _version_name(version):
    if version == ssl.TLSVersion.MAXIMUM_SUPPORTED:
        version = ssl.TLSVersion.TLSv1_3 if getattr(ssl, "HAS_TLSv1_3", False) else ssl.TLSVersion.TLSv1_2
    elif version == ssl.TLSVersion.MINIMUM_SUPPORTED:
        return "lowest the TLS library allows"
    return version.name.replace("TLSv", "TLS ").replace("_", ".")


def _package_version(module_name):
    try:
        module = __import__(module_name)
    except ImportError:
        return None
    return getattr(module, "__version__", None)


def _environment_values(names, environ=None):
    """The set variables among ``names``, in any case, each under the name it is actually set as.

    Walking the environment rather than looking names up keeps Windows, whose
    variable names are case-insensitive, from reporting one variable twice.
    """
    wanted = {name.upper() for name in names}
    environ = os.environ if environ is None else environ
    return {key: value for key, value in sorted(environ.items()) if value and key.upper() in wanted}


def runtime_identity():
    """The libraries that carry sima-cli's HTTPS traffic, as this process loaded them."""
    policy = tls.client_context()
    proxies = {
        name: value if name.upper() == "NO_PROXY" else redact_url(value)
        for name, value in _environment_values(PROXY_VARIABLES).items()
    }
    return {
        "sima_cli": __version__,
        "python": {
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "executable": redacted_python_path(),
            "platform": platform.platform(),
        },
        "ssl": {
            "library": ssl.OPENSSL_VERSION,
            "has_tls_1_3": bool(getattr(ssl, "HAS_TLSv1_3", False)),
            "reports_key_exchange_group": hasattr(ssl.SSLSocket, "group"),
        },
        "http": {
            "requests": requests.__version__,
            "urllib3": urllib3.__version__,
            "certifi": _package_version("certifi"),
        },
        "policy": {
            "minimum_tls": _version_name(policy.minimum_version),
            "maximum_tls": _version_name(policy.maximum_version),
        },
        "trust": {
            "default_ca_bundle": DEFAULT_CA_BUNDLE_PATH,
            "overrides": _environment_values(CA_BUNDLE_VARIABLES),
            "ignored_by_requests": _environment_values(OPENSSL_TRUST_VARIABLES),
        },
        "proxies": proxies,
    }


def _ca_bundle():
    """The bundle requests would verify against, honoring the same variables."""
    return (os.environ.get("REQUESTS_CA_BUNDLE")
            or os.environ.get("CURL_CA_BUNDLE")
            or DEFAULT_CA_BUNDLE_PATH)


# Classical (EC)DHE groups as OpenSSL and IANA name them; only these read as "classical".
_CLASSICAL_GROUP = re.compile(r"(X25519|X448|SECP\d+R1|PRIME256V1|P\d{3}|FFDHE\d+|BRAINPOOLP\d+R1(TLS13)?)")


def _post_quantum(group):
    """Post-quantum status read from the group name alone; an unfamiliar name is not guessed at."""
    if not group:
        return UNKNOWN
    name = group.upper().replace("-", "").replace("_", "")
    if "MLKEM" in name:
        # X25519MLKEM768, SecP256r1MLKEM768: a classical group combined with ML-KEM.
        return "post-quantum only" if name.startswith("MLKEM") else "hybrid"
    if "KYBER" in name:
        # X25519Kyber768Draft00: the pre-standard draft that ML-KEM replaced.
        return "hybrid (pre-standard Kyber)"
    if _CLASSICAL_GROUP.fullmatch(name):
        return "classical"
    return "unrecognized group"


def _certificate_summary(der):
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives.asymmetric import ec, ed448, ed25519, rsa
    except ImportError:
        return None
    try:
        from cryptography.exceptions import UnsupportedAlgorithm
    except ImportError:  # very old cryptography
        UnsupportedAlgorithm = ValueError
    try:
        certificate = x509.load_der_x509_certificate(der)
    except ValueError:
        return None
    try:
        key = certificate.public_key()
    except (ValueError, UnsupportedAlgorithm):
        # A key this cryptography cannot load, such as ML-DSA on older releases.
        key = None
    if key is None:
        public_key = UNKNOWN
    elif isinstance(key, rsa.RSAPublicKey):
        public_key = "RSA-{}".format(key.key_size)
    elif isinstance(key, ec.EllipticCurvePublicKey):
        public_key = "EC-{}".format(key.curve.name)
    elif isinstance(key, ed25519.Ed25519PublicKey):
        public_key = "Ed25519"
    elif isinstance(key, ed448.Ed448PublicKey):
        public_key = "Ed448"
    else:
        public_key = type(key).__name__
    not_after = getattr(certificate, "not_valid_after_utc", None) or certificate.not_valid_after
    return {
        "subject": certificate.subject.rfc4514_string(),
        "issuer": certificate.issuer.rfc4514_string(),
        "not_after": not_after.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "public_key": public_key,
        "signature_algorithm": getattr(certificate.signature_algorithm_oid, "_name", None)
        or certificate.signature_algorithm_oid.dotted_string,
    }


def _classify(exc):
    if isinstance(exc, ssl.SSLCertVerificationError):
        message = exc.verify_message or str(exc)
        # OpenSSL says "Hostname mismatch" or "IP address mismatch".
        kind = "hostname_mismatch" if "mismatch" in message.lower() else "certificate_untrusted"
        return kind, message
    if isinstance(exc, ssl.SSLError):
        reason = (exc.reason or "").upper()
        if any(marker in reason for marker in ("PROTOCOL_VERSION", "UNSUPPORTED_PROTOCOL",
                                               "WRONG_VERSION_NUMBER", "NO_PROTOCOLS_AVAILABLE")):
            return "protocol_version", exc.reason or str(exc)
        # The kind follows what the TLS library reports. A server that refuses
        # every offered version may answer with a generic handshake_failure
        # alert (OpenSSL 1.1.1 surfaces it that way), which cannot be told
        # apart from other handshake failures, so it stays handshake_failed.
        return "handshake_failed", exc.reason or str(exc)
    if isinstance(exc, socket.timeout):
        return "timeout", "no answer within the timeout"
    if isinstance(exc, socket.gaierror):
        return "name_resolution", str(exc)
    return "connection_failed", str(exc)


def parse_probe_url(url):
    """Return (host, port) of an https:// URL, or raise ValueError for anything else."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("a probe needs an https:// URL")
    return parts.hostname, parts.port or 443  # .port raises ValueError for a bad port


def _verifying_context(bundle):
    """A policy context that trusts ``bundle``, a file or (as requests allows) a hashed directory."""
    context = tls.client_context()
    if os.path.isdir(bundle):
        context.load_verify_locations(capath=bundle)
    else:
        context.load_verify_locations(cafile=bundle)
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def _handshake(host, port, context, timeout):
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with context.wrap_socket(raw, server_hostname=host) as connection:
                cipher = connection.cipher()
                group = connection.group() if hasattr(connection, "group") else None
                return {
                    "ok": True,
                    "tls_version": connection.version(),
                    "cipher": cipher[0] if cipher else None,
                    "key_exchange_group": group or UNKNOWN,
                    "post_quantum_key_exchange": _post_quantum(group),
                    "certificate": _certificate_summary(connection.getpeercert(binary_form=True)),
                }
    except (OSError, ssl.SSLError) as exc:
        kind, message = _classify(exc)
        return {"ok": False, "error": {"kind": kind, "message": message}}


def _handshake_with_bundle(host, port, bundle, timeout):
    try:
        context = _verifying_context(bundle)
    except (OSError, ssl.SSLError) as exc:
        return {"ok": False, "error": {"kind": "ca_bundle_unusable",
                                       "message": "{}: {}".format(bundle, getattr(exc, "strerror", None) or exc)}}
    return _handshake(host, port, context, timeout)


def probe(url, timeout=10.0, context=None):
    """Handshake with ``url``'s origin under the sima-cli policy and report what was agreed.

    The connection is direct and trusts the bundle requests would use by
    default, REQUESTS_CA_BUNDLE or CURL_CA_BUNDLE included. Several clients set
    ``trust_env = False`` and ignore those variables and the proxy settings
    (see TRUST_ENV_FALSE_CLIENTS). When a bundle variable is set, the result
    also carries ``ignoring_environment``: the same handshake against certifi
    alone, which is what those clients see. When a proxy would carry
    sima-cli's other traffic to this host, ``proxy`` names it: the TLS session
    through it may be a different one, terminated by the proxy.
    """
    host, port = parse_probe_url(url)
    result = {
        "origin": redact_url(url),
        "connection": "direct",
        # The same selection requests makes, ALL_PROXY and NO_PROXY included.
        "proxy": redact_url(select_proxy(url, get_environ_proxies(url)) or "") or None,
    }
    if context is not None:
        result.update(_handshake(host, port, context, timeout))
        return result
    bundle = _ca_bundle()
    result.update(_handshake_with_bundle(host, port, bundle, timeout))
    default_bundle = extract_zipped_paths(DEFAULT_CA_BUNDLE_PATH)
    if bundle not in (DEFAULT_CA_BUNDLE_PATH, default_bundle):
        ignoring = _handshake_with_bundle(host, port, default_bundle, timeout)
        result["ignoring_environment"] = {"ca_bundle": default_bundle, "ok": ignoring["ok"]}
        if not ignoring["ok"]:
            result["ignoring_environment"]["error"] = ignoring["error"]
    return result


def redacted_python_path():
    """The interpreter, with the home directory shortened so reports can be shared."""
    home = os.path.expanduser("~")
    path = sys.executable or ""
    if not home or home == "~":
        return path
    if path == home:
        return "~"
    prefix = os.path.join(home, "")
    if path.startswith(prefix):
        return "~" + os.sep + path[len(prefix):]
    return path
