"""The shared TLS policy, the clients that use it, and `sima-cli tls-info`, against real local TLS servers."""

import datetime
import json
import os
import pickle
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
import requests
from click.testing import CliRunner
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from sima_cli.utils import tls
from sima_cli.tls_info import commands, diagnostics


def _name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _certificate(subject, issuer, key, signing_key, *, ca, dns_names=(), days=2):
    """A certificate that passes VERIFY_X509_STRICT, which Python 3.13+ sets in its default contexts.

    Strict checking wants key identifiers on both sides and a KeyUsage that fits the role, as every
    real certificate has.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (x509.CertificateBuilder()
               .subject_name(_name(subject)).issuer_name(_name(issuer))
               .public_key(key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now - datetime.timedelta(minutes=5))
               .not_valid_after(now + datetime.timedelta(days=days))
               .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
               .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
               .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signing_key.public_key()),
                              critical=False)
               .add_extension(x509.KeyUsage(
                   digital_signature=not ca, content_commitment=False, key_encipherment=False,
                   data_encipherment=False, key_agreement=False, key_cert_sign=ca, crl_sign=ca,
                   encipher_only=False, decipher_only=False), critical=True))
    if not ca:
        builder = builder.add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
    if dns_names:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(name) for name in dns_names]), critical=False)
    return builder.sign(signing_key, hashes.SHA256())


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    """A private CA and a leaf certificate for `localhost` only (not 127.0.0.1)."""
    root = tmp_path_factory.mktemp("pki")
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_cert = _certificate("Test CA", "Test CA", ca_key, ca_key, ca=True)
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf_cert = _certificate("localhost", "Test CA", leaf_key, ca_key, ca=False, dns_names=["localhost"])
    (root / "ca.pem").write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    (root / "leaf.pem").write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    (root / "leaf.key").write_bytes(leaf_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return root


class _Hello(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"hello"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _TLSServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, context):
        self.context = context
        super().__init__(("127.0.0.1", 0), _Hello)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return self.context.wrap_socket(connection, server_side=True), address

    def handle_error(self, request, client_address):
        pass  # failed handshakes are the point of several tests


@pytest.fixture
def tls_server(pki):
    servers = []

    def start(minimum, maximum, ciphers=None):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        if ciphers:
            context.set_ciphers(ciphers)
        context.minimum_version = minimum
        context.maximum_version = maximum
        context.load_cert_chain(str(pki / "leaf.pem"), str(pki / "leaf.key"))
        server = _TLSServer(context)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1]

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


TLS12 = (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_2)
TLS13 = (ssl.TLSVersion.TLSv1_3, ssl.TLSVersion.TLSv1_3)


# --- the policy itself ---------------------------------------------------------------------------

def test_client_context_refuses_tls_older_than_1_2_even_when_urllib3_would_allow_it():
    permissive = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    permissive.minimum_version = ssl.TLSVersion.TLSv1
    with patch.object(tls, "create_urllib3_context", return_value=permissive):
        assert tls.client_context().minimum_version == ssl.TLSVersion.TLSv1_2


def test_client_context_keeps_a_stricter_minimum_and_the_library_maximum():
    strict = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    strict.minimum_version = ssl.TLSVersion.TLSv1_3
    with patch.object(tls, "create_urllib3_context", return_value=strict):
        assert tls.client_context().minimum_version == ssl.TLSVersion.TLSv1_3
    assert tls.client_context().maximum_version == ssl.TLSVersion.MAXIMUM_SUPPORTED


def test_client_context_adds_no_trust_anchors_of_its_own():
    # requests supplies certifi or REQUESTS_CA_BUNDLE per connection; the policy must not widen that.
    assert tls.client_context().cert_store_stats()["x509_ca"] == 0


def test_each_adapter_has_its_own_context_also_after_unpickling():
    first, second = tls.TLSPolicyAdapter(), tls.TLSPolicyAdapter()
    assert first._tls_context is not second._tls_context
    assert first.poolmanager.connection_pool_kw["ssl_context"] is first._tls_context
    restored = pickle.loads(pickle.dumps(first))
    assert restored.poolmanager.connection_pool_kw["ssl_context"] is restored._tls_context


def test_the_destination_session_through_a_proxy_uses_the_policy():
    adapter = tls.TLSPolicyAdapter()
    manager = adapter.proxy_manager_for("http://proxy.invalid:3128")
    assert manager.connection_pool_kw["ssl_context"] is adapter._tls_context


def test_apply_policy_mounts_https_only():
    session = tls.new_session()
    assert isinstance(session.get_adapter("https://example.invalid"), tls.TLSPolicyAdapter)
    assert not isinstance(session.get_adapter("http://example.invalid"), tls.TLSPolicyAdapter)


# --- the policy on the wire ----------------------------------------------------------------------

@pytest.mark.parametrize("versions", [TLS12, TLS13], ids=["tls1.2-only", "tls1.3-only"])
def test_policy_session_connects_to_tls_1_2_and_tls_1_3_servers(tls_server, pki, versions):
    if versions == TLS13 and not ssl.HAS_TLSv1_3:
        pytest.skip("this TLS library has no TLS 1.3")
    port = tls_server(*versions)
    with tls.new_session() as session:
        response = session.get("https://localhost:{}/".format(port), verify=str(pki / "ca.pem"), timeout=5)
    assert response.text == "hello"


def test_dual_version_server_negotiates_tls_1_3(tls_server, pki):
    if not ssl.HAS_TLSv1_3:
        pytest.skip("this TLS library has no TLS 1.3")
    port = tls_server(ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3)
    result = diagnostics.probe("https://localhost:{}/".format(port), context=_verifying_context(pki))
    assert result["tls_version"] == "TLSv1.3"


def test_policy_session_refuses_a_tls_1_1_server(tls_server, pki):
    try:
        port = tls_server(ssl.TLSVersion.TLSv1_1, ssl.TLSVersion.TLSv1_1, ciphers="DEFAULT:@SECLEVEL=0")
    except ssl.SSLError:
        pytest.skip("this TLS library cannot serve TLS 1.1")
    with tls.new_session() as session, pytest.raises(requests.exceptions.SSLError):
        session.get("https://localhost:{}/".format(port), verify=str(pki / "ca.pem"), timeout=5)


def test_policy_session_still_verifies_the_certificate(tls_server):
    port = tls_server(*TLS12)
    with tls.new_session() as session, pytest.raises(requests.exceptions.SSLError, match="certificate verify failed"):
        session.get("https://localhost:{}/".format(port), timeout=5)  # private CA is not in certifi


def test_policy_session_still_verifies_the_hostname(tls_server, pki):
    port = tls_server(*TLS12)
    with tls.new_session() as session, pytest.raises(requests.exceptions.SSLError):
        session.get("https://127.0.0.1:{}/".format(port), verify=str(pki / "ca.pem"), timeout=5)


def test_verify_false_skips_checks_like_plain_requests(tls_server):
    port = tls_server(*TLS12)
    url = "https://127.0.0.1:{}/".format(port)  # untrusted CA and a hostname mismatch
    assert tls.request("GET", url, verify=False, timeout=5).text == "hello"


def test_verify_false_does_not_unverify_other_requests_on_the_session(tls_server):
    port = tls_server(*TLS12)
    url = "https://localhost:{}/".format(port)
    with tls.new_session() as session:
        assert session.get(url, verify=False, timeout=5).text == "hello"
        with pytest.raises(requests.exceptions.SSLError):
            session.get(url, timeout=5)
        assert session.get(url, verify=False, timeout=5).text == "hello"


def test_verify_false_still_refuses_tls_1_1(tls_server):
    try:
        port = tls_server(ssl.TLSVersion.TLSv1_1, ssl.TLSVersion.TLSv1_1, ciphers="DEFAULT:@SECLEVEL=0")
    except ssl.SSLError:
        pytest.skip("this TLS library cannot serve TLS 1.1")
    with pytest.raises(requests.exceptions.SSLError):
        tls.request("GET", "https://localhost:{}/".format(port), verify=False, timeout=5)


def test_policy_session_verifies_against_the_default_bundle_without_verify(tls_server, pki, monkeypatch):
    # requests 2.32.0-2.32.4 load no bundle for verify=True into an adapter's own context.
    for name in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tls, "DEFAULT_CA_BUNDLE_PATH", str(pki / "ca.pem"))
    port = tls_server(*TLS12)
    with tls.new_session() as session:
        assert session.get("https://localhost:{}/".format(port), timeout=5).text == "hello"


def test_policy_session_honors_requests_ca_bundle(tls_server, pki, monkeypatch):
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(pki / "ca.pem"))
    port = tls_server(*TLS12)
    assert tls.request("GET", "https://localhost:{}/".format(port), timeout=5).text == "hello"


# --- clients moved onto the policy ---------------------------------------------------------------

def test_model_registry_session_keeps_retries_under_the_policy():
    from sima_cli.models.client import _new_session

    adapter = _new_session().get_adapter("https://models.invalid")
    assert isinstance(adapter, tls.TLSPolicyAdapter)
    assert adapter.max_retries.total == 3


def test_artifact_client_default_session_uses_the_policy():
    from sima_cli.vulcan.artifacts import ArtifactClient

    assert isinstance(ArtifactClient().session.get_adapter("https://artifacts.invalid"), tls.TLSPolicyAdapter)


def test_parallel_download_default_worker_session_uses_the_policy():
    from sima_cli.download.parallel import worker_session

    with worker_session(None) as client:
        assert isinstance(client.get_adapter("https://downloads.invalid"), tls.TLSPolicyAdapter)
        assert client.trust_env is False


def _policy_applied(name, following):
    """True when `tls.apply_policy(<name>)` comes before `name` is bound to anything else."""
    import re

    applied = re.compile(r"\btls\.apply_policy\({}\b".format(re.escape(name)))
    rebound = re.compile(r"^\s*(?:{0}\s*=[^=]|with .* as {0}\b)".format(re.escape(name)))
    for line in following:
        code = line.split("#", 1)[0]
        if applied.search(code):
            return True
        if rebound.search(code) or "requests.Session()" in code:
            return False
    return False


def test_no_https_client_in_the_package_bypasses_the_policy():
    """Every requests call and session in sima_cli goes through sima_cli.utils.tls.

    A bare requests.get/post/... or a requests.Session() not followed by tls.apply_policy would reach the
    network with the runtime's TLS floor instead of sima-cli's. security/tls-inventory.md lists the clients.
    """
    import pathlib
    import re

    package = pathlib.Path(tls.__file__).resolve().parents[1]
    bare_call = re.compile(r"\brequests\.(get|post|put|patch|delete|head|options|request)\(")
    named_session = re.compile(r"^\s*(?:(\w+) = requests\.Session\(\)|with requests\.Session\(\) as (\w+):)")
    offenders = []
    for path in sorted(package.rglob("*.py")):
        if path.name == "tls.py" and path.parent.name == "utils":
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, 1):
            code = line.split("#", 1)[0]
            if bare_call.search(code):
                offenders.append("{}:{}: {}".format(path.relative_to(package), number, line.strip()))
            if "requests.Session()" not in code:
                continue
            # The policy must be mounted on this very session soon after it is made (models adds retries
            # in between). Any other way of making a session is flagged, so it gets looked at.
            match = named_session.match(code)
            name = match and (match.group(1) or match.group(2))
            if not name or not _policy_applied(name, lines[number:number + 15]):
                offenders.append("{}:{}: {}".format(path.relative_to(package), number, line.strip()))
    assert offenders == []


# --- tls-info --------------------------------------------------------------------------------------

def _verifying_context(pki):
    context = tls.client_context()
    context.load_verify_locations(str(pki / "ca.pem"))
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def test_fixture_certificates_pass_the_strict_checks_python_3_13_enables(tls_server, pki):
    # CI runs the unit tests on 3.12; set the 3.13+ default flags here so it catches weak fixtures too.
    port = tls_server(*TLS12)
    context = _verifying_context(pki)
    context.verify_flags |= ssl.VERIFY_X509_STRICT | getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
    result = diagnostics.probe("https://localhost:{}/".format(port), context=context)
    assert result["ok"] is True, result


def test_probe_reports_protocol_cipher_and_certificate(tls_server, pki):
    port = tls_server(*TLS12)
    result = diagnostics.probe("https://localhost:{}/some/path?token=secret".format(port),
                               context=_verifying_context(pki))
    assert result["ok"] is True
    assert result["origin"] == "https://localhost:{}".format(port)
    assert result["tls_version"] == "TLSv1.2"
    assert result["cipher"]
    assert result["certificate"]["public_key"] == "EC-secp256r1"
    assert result["certificate"]["subject"] == "CN=localhost"


def test_probe_never_infers_post_quantum_without_a_group(tls_server, pki):
    port = tls_server(*TLS13) if ssl.HAS_TLSv1_3 else tls_server(*TLS12)
    with _no_group():
        result = diagnostics.probe("https://localhost:{}/".format(port), context=_verifying_context(pki))
    assert result["key_exchange_group"] == "unknown"
    assert result["post_quantum_key_exchange"] == "unknown"


class _no_group:
    """Hide SSLSocket.group, as on Python < 3.15, for the duration of a block."""

    def __enter__(self):
        self.saved = ssl.SSLSocket.__dict__.get("group")
        if self.saved is not None:
            delattr(ssl.SSLSocket, "group")

    def __exit__(self, *exc):
        if self.saved is not None:
            ssl.SSLSocket.group = self.saved


@pytest.mark.parametrize("group,expected", [
    ("X25519MLKEM768", "hybrid"), ("SecP256r1MLKEM768", "hybrid"), ("MLKEM768", "post-quantum only"),
    ("X25519Kyber768Draft00", "hybrid (pre-standard Kyber)"),
    ("x25519", "classical"), ("secp384r1", "classical"), ("prime256v1", "classical"), ("ffdhe2048", "classical"),
    ("brainpoolP256r1tls13", "classical"), ("SomeFutureGroup", "unrecognized group"), (None, "unknown"),
])
def test_post_quantum_status_comes_from_the_group_name_only(group, expected):
    assert diagnostics._post_quantum(group) == expected


def test_probe_classifies_an_untrusted_certificate(tls_server):
    port = tls_server(*TLS12)
    result = diagnostics.probe("https://localhost:{}/".format(port))
    assert result["ok"] is False
    assert result["error"]["kind"] == "certificate_untrusted"


def test_probe_classifies_a_hostname_mismatch(tls_server, pki):
    port = tls_server(*TLS12)
    result = diagnostics.probe("https://127.0.0.1:{}/".format(port), context=_verifying_context(pki))
    assert result["error"]["kind"] == "hostname_mismatch"


def test_probe_classifies_a_protocol_version_mismatch(tls_server, pki):
    if not ssl.HAS_TLSv1_3:
        pytest.skip("this TLS library has no TLS 1.3")
    port = tls_server(*TLS13)
    context = _verifying_context(pki)
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    result = diagnostics.probe("https://localhost:{}/".format(port), context=context)
    assert result["error"]["kind"] == "protocol_version"


def test_probe_reports_an_unusable_ca_bundle_instead_of_crashing(tmp_path, monkeypatch):
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(tmp_path / "missing.pem"))
    with patch.object(diagnostics.socket, "create_connection", side_effect=OSError("refused")) as connect:
        result = diagnostics.probe("https://example.invalid/")
    # Only the certifi view of clients that ignore the variable connects; the broken bundle never does.
    connect.assert_called_once()
    assert result["error"]["kind"] == "ca_bundle_unusable"
    assert "missing.pem" in result["error"]["message"]
    assert result["ignoring_environment"]["error"]["kind"] == "connection_failed"


def test_probe_shows_what_clients_ignoring_the_environment_see(tls_server, pki, monkeypatch):
    # A private CA in REQUESTS_CA_BUNDLE: honoring clients succeed, trust_env=False clients (certifi) fail.
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(pki / "ca.pem"))
    port = tls_server(*TLS12)
    result = diagnostics.probe("https://localhost:{}/".format(port))
    assert result["ok"] is True
    assert result["ignoring_environment"]["ok"] is False
    assert result["ignoring_environment"]["error"]["kind"] == "certificate_untrusted"

    text = CliRunner().invoke(commands.tls_info, ["--probe", "https://localhost:{}".format(port)])
    assert text.exit_code == 0, text.output
    assert "Clients that ignore REQUESTS_CA_BUNDLE" in text.output
    assert "parallel downloads" in text.output


def test_probe_without_a_bundle_variable_has_no_second_view(tls_server, pki, monkeypatch):
    for name in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
    port = tls_server(*TLS12)
    result = diagnostics.probe("https://localhost:{}/".format(port), context=_verifying_context(pki))
    assert "ignoring_environment" not in result


def test_proxy_note_names_the_clients_that_connect_directly(monkeypatch):
    _clear_proxy_environment(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    with patch.object(diagnostics.socket, "create_connection", side_effect=OSError("refused")):
        result = CliRunner().invoke(commands.tls_info, ["--probe", "https://artifacts.neat.sima.ai"])
    assert "connect directly, as this probe does" in result.output
    assert "artifacts.neat.sima.ai and Artifactory" in result.output


@pytest.mark.parametrize("error", ["unsupported", "value"])
def test_certificate_with_a_key_cryptography_cannot_load_reads_unknown(pki, error):
    # An ML-DSA certificate on an older cryptography: the key type is unknown, the rest still reads.
    from cryptography.exceptions import UnsupportedAlgorithm

    exc = (UnsupportedAlgorithm if error == "unsupported" else ValueError)("Unknown key type: 2.16.840.1.101.3.4.3.18")
    der = x509.load_pem_x509_certificate((pki / "leaf.pem").read_bytes()).public_bytes(serialization.Encoding.DER)
    real_load = x509.load_der_x509_certificate

    def load(data):
        certificate = real_load(data)
        proxy = type("Proxy", (), {})()
        for name in ("subject", "issuer", "signature_algorithm_oid", "not_valid_after_utc", "not_valid_after"):
            if hasattr(certificate, name):
                setattr(proxy, name, getattr(certificate, name))
        proxy.public_key = lambda: (_ for _ in ()).throw(exc)
        return proxy

    with patch.object(x509, "load_der_x509_certificate", side_effect=load):
        summary = diagnostics._certificate_summary(der)
    assert summary["public_key"] == "unknown"
    assert summary["subject"] == "CN=localhost"


def test_an_error_after_the_handshake_is_never_blamed_on_the_url(tls_server, pki, monkeypatch):
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(pki / "ca.pem"))
    port = tls_server(*TLS12)
    with patch.object(diagnostics, "_certificate_summary", side_effect=ValueError("Unknown key type")):
        result = CliRunner().invoke(commands.tls_info, ["--probe", "https://localhost:{}".format(port)])
    assert result.exit_code != 2
    assert "Invalid value for '--probe'" not in result.output


def test_probe_accepts_a_ca_directory(tls_server, pki, tmp_path, monkeypatch):
    # requests' ca_cert_dir form: certificates named by subject hash.
    directory = tmp_path / "certs"
    directory.mkdir()
    ca = x509.load_pem_x509_certificate((pki / "ca.pem").read_bytes())
    digest = _subject_hash(ca)
    (directory / "{}.0".format(digest)).write_bytes((pki / "ca.pem").read_bytes())
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(directory))
    port = tls_server(*TLS12)
    result = diagnostics.probe("https://localhost:{}/".format(port))
    assert result["ok"] is True, result


def _subject_hash(certificate):
    """OpenSSL's subject hash, as `openssl x509 -hash` prints it."""
    import subprocess

    pem = certificate.public_bytes(serialization.Encoding.PEM)
    try:
        return subprocess.run(["openssl", "x509", "-noout", "-hash"], input=pem,
                              capture_output=True, check=True).stdout.decode().strip()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("the openssl command is not available to name a hashed CA directory")


def test_probe_reports_the_proxy_that_would_carry_cli_traffic(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pass@proxy.invalid:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    with patch.object(diagnostics.socket, "create_connection", side_effect=OSError("refused")):
        result = diagnostics.probe("https://example.invalid/")
    assert result["proxy"] == "http://***@proxy.invalid:3128"
    assert result["error"]["kind"] == "connection_failed"


def _clear_proxy_environment(monkeypatch):
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.mark.parametrize("variable", ["ALL_PROXY", "all_proxy"])
def test_probe_reports_an_all_proxy_like_requests_does(monkeypatch, variable):
    _clear_proxy_environment(monkeypatch)
    monkeypatch.setenv(variable, "http://proxy.invalid:3128")
    with patch.object(diagnostics.socket, "create_connection", side_effect=OSError("refused")):
        result = diagnostics.probe("https://example.invalid/")
    assert result["proxy"] == "http://proxy.invalid:3128"


def test_probe_reports_no_proxy_for_a_no_proxy_host(monkeypatch):
    _clear_proxy_environment(monkeypatch)
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("NO_PROXY", "example.invalid")
    with patch.object(diagnostics.socket, "create_connection", side_effect=OSError("refused")):
        result = diagnostics.probe("https://example.invalid/")
    assert result["proxy"] is None


@pytest.mark.parametrize("value,expected", [
    ("http://user:secret@proxy:8080/path?q=1", "http://***@proxy:8080"),
    ("https://example.com/a?token=x#frag", "https://example.com"),
    ("http://[::1]:3128", "http://[::1]:3128"),
    ("user:secret@proxy", "<redacted>"),
])
def test_redact_url_keeps_only_the_origin(value, expected):
    assert diagnostics.redact_url(value) == expected


def test_runtime_identity_reports_libraries_policy_and_redacted_proxies(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://user:secret@proxy.invalid:3128")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/etc/ssl/corp.pem")
    identity = diagnostics.runtime_identity()
    assert identity["ssl"]["library"] == ssl.OPENSSL_VERSION
    assert identity["http"]["requests"] == requests.__version__
    assert identity["policy"]["minimum_tls"] == "TLS 1.2"
    assert identity["trust"]["overrides"]["REQUESTS_CA_BUNDLE"] == "/etc/ssl/corp.pem"
    assert "SSL_CERT_FILE" not in identity["trust"]["overrides"]
    assert "secret" not in json.dumps(identity)


class _WindowsEnviron(dict):
    """Like os.environ on Windows: names stored upper-case, looked up case-insensitively."""

    def __init__(self, values):
        super().__init__({key.upper(): value for key, value in values.items()})

    def get(self, key, default=None):
        return super().get(key.upper(), default)


def test_environment_values_reports_a_windows_variable_once():
    environ = _WindowsEnviron({"REQUESTS_CA_BUNDLE": "C:\\corp.pem", "HTTPS_PROXY": "http://proxy:3128"})
    assert diagnostics._environment_values(diagnostics.CA_BUNDLE_VARIABLES, environ) == {
        "REQUESTS_CA_BUNDLE": "C:\\corp.pem"}
    assert list(diagnostics._environment_values(diagnostics.PROXY_VARIABLES, environ)) == ["HTTPS_PROXY"]


def test_environment_values_reports_both_spellings_where_both_are_set():
    environ = {"https_proxy": "http://a:1", "HTTPS_PROXY": "http://b:2", "PATH": "/bin"}
    assert diagnostics._environment_values(diagnostics.PROXY_VARIABLES, environ) == {
        "HTTPS_PROXY": "http://b:2", "https_proxy": "http://a:1"}


@pytest.mark.parametrize(
    "home, expected",
    [
        ("/usr/bin", "~/python3"),
        ("/usr/bi", "/usr/bin/python3"),
        ("/", "~/usr/bin/python3"),
    ],
)
def test_redacted_python_path_respects_directory_boundaries(monkeypatch, home, expected):
    monkeypatch.setattr(os.path, "expanduser", lambda _: os.path.normpath(home))
    monkeypatch.setattr(diagnostics.sys, "executable", os.path.normpath("/usr/bin/python3"))

    assert diagnostics.redacted_python_path() == os.path.normpath(expected)


def test_tls_info_json_and_exit_status(tls_server, pki, monkeypatch):
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(pki / "ca.pem"))
    good = tls_server(*TLS12)
    result = CliRunner().invoke(commands.tls_info, ["--json", "--probe", "https://localhost:{}".format(good)])
    assert result.exit_code == 0, result.output
    document = json.loads(result.output)
    assert document["probes"][0]["tls_version"] == "TLSv1.2"
    assert document["runtime"]["policy"]["minimum_tls"] == "TLS 1.2"

    result = CliRunner().invoke(commands.tls_info, ["--json", "--probe", "https://127.0.0.1:{}".format(good)])
    assert result.exit_code == 1
    assert json.loads(result.output)["probes"][0]["error"]["kind"] == "hostname_mismatch"


def test_tls_info_text_explains_an_unknown_group(tls_server, pki, monkeypatch):
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(pki / "ca.pem"))
    port = tls_server(*TLS12)
    with _no_group():
        result = CliRunner().invoke(commands.tls_info, ["--probe", "https://localhost:{}".format(port)])
    assert result.exit_code == 0, result.output
    assert "Post-quantum  unknown" in result.output
    assert "does not imply post-quantum" in result.output


def test_tls_info_text_explains_a_failed_direct_probe_behind_a_proxy(monkeypatch):
    _clear_proxy_environment(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    with patch.object(diagnostics.socket, "create_connection", side_effect=OSError("refused")):
        result = CliRunner().invoke(commands.tls_info, ["--probe", "https://example.invalid"])
    assert result.exit_code == 1
    assert "The probe connects directly" in result.output


def test_tls_info_rejects_a_non_https_probe():
    result = CliRunner().invoke(commands.tls_info, ["--probe", "http://example.com"])
    assert result.exit_code == 2
    assert "https://" in result.output


@pytest.mark.parametrize("url", ["https://", "https://example.com:99999", "https://example.com:port"])
def test_tls_info_rejects_an_unparseable_probe(url):
    result = CliRunner().invoke(commands.tls_info, ["--probe", url])
    assert result.exit_code == 2, result.output
    assert "--probe" in result.output


def test_tls_info_skips_the_update_check_and_keeps_stdout_parseable():
    from sima_cli import cli

    assert "tls-info" in cli.main.commands
    assert "tls-info" in cli.LOCAL_ONLY_SUBCOMMANDS
    assert "tls-info" in cli.QUIET_STDOUT_SUBCOMMANDS
