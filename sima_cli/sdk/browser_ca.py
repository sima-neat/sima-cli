"""Stage only the verified public mkcert CA for the SDK login download."""
from contextlib import suppress
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import click
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa


def _verify_issuer(ca, cert_dir: Path) -> None:
    """Raise unless ``ca`` is a CA that signed the SDK certificate in ``cert_dir``."""
    leaf = x509.load_pem_x509_certificate((cert_dir / "neat-sdk.pem").read_bytes())
    if leaf.issuer != ca.subject or not ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
        raise ValueError("not the issuing CA")
    key = ca.public_key()
    if isinstance(key, rsa.RSAPublicKey):
        key.verify(leaf.signature, leaf.tbs_certificate_bytes, padding.PKCS1v15(), leaf.signature_hash_algorithm)
    elif isinstance(key, ec.EllipticCurvePublicKey):
        key.verify(leaf.signature, leaf.tbs_certificate_bytes, ec.ECDSA(leaf.signature_hash_algorithm))
    else:
        raise ValueError("unsupported CA key")


def publish_browser_ca(cert_dir: Path, mkcert=None) -> bool:
    destination = cert_dir / "sima-sdk-rootCA.pem"
    temporary = None
    leaf_unverified = False
    try:
        mkcert = mkcert or shutil.which("mkcert")
        if not mkcert:
            raise ValueError("mkcert unavailable")
        result = subprocess.run([mkcert, "-CAROOT"], check=True, capture_output=True,
                                text=True, timeout=5)
        root = Path(result.stdout.strip())
        if not root.is_absolute():
            raise ValueError("CA directory must be absolute")
        ca = x509.load_pem_x509_certificate((root / "rootCA.pem").read_bytes())
        try:
            _verify_issuer(ca, cert_dir)
        except Exception:
            # A self-signed fallback certificate has no issuing CA, so re-issuing it cannot help.
            with suppress(Exception):
                leaf = x509.load_pem_x509_certificate((cert_dir / "neat-sdk.pem").read_bytes())
                leaf_unverified = leaf.issuer != leaf.subject
            raise
        # Serialize the parsed certificate, never copy arbitrary CA file contents.
        with tempfile.NamedTemporaryFile(dir=cert_dir, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(ca.public_bytes(serialization.Encoding.PEM))
        temporary.chmod(0o644)
        os.replace(temporary, destination)
        return True
    except Exception:
        # Keep a staged CA that still signs the current certificate, e.g. after the
        # host mkcert CA was replaced; only an exact public certificate qualifies.
        with suppress(Exception):
            staged = destination.read_bytes()
            ca = x509.load_pem_x509_certificate(staged)
            if staged == ca.public_bytes(serialization.Encoding.PEM):
                _verify_issuer(ca, cert_dir)
                return True
        if leaf_unverified:
            click.secho(f"⚠️  The SDK certificate was not issued by the current mkcert CA, so the browser "
                        f"CA download is unavailable. Delete {cert_dir / 'neat-sdk.pem'} and rerun setup "
                        "to re-issue it.", fg="yellow")
        # Cleanup is best effort: optional browser help must not break setup.
        # The download endpoint independently verifies any certificate left behind.
        with suppress(OSError):
            destination.unlink(missing_ok=True)
        return False
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
