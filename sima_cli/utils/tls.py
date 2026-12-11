"""TLS policy shared by sima-cli's cloud HTTPS clients.

The policy is deliberately narrow: refuse TLS 1.0 and 1.1, and leave every other
choice to the runtime. TLS 1.3 is preferred because OpenSSL negotiates the
highest version both sides support; TLS 1.2 stays available for the coordinated
migration. Certificate and hostname verification are unchanged, and so is the
trust store: requests still supplies its CA bundle (certifi, or
``REQUESTS_CA_BUNDLE`` and ``verify=``) for every connection.

urllib3 2 already refuses TLS 1.0 and 1.1, but requests also accepts urllib3
1.26, where the floor depends on the Python build. Mounting this adapter makes
the floor the same everywhere it is used.

This module says nothing about post-quantum key exchange. Which key-exchange
groups are offered is decided by the OpenSSL that Python links, not by
sima-cli; ``sima-cli tls-info`` reports what can be observed.
"""

import ssl

import requests
from requests.adapters import HTTPAdapter
from requests.utils import DEFAULT_CA_BUNDLE_PATH, extract_zipped_paths
from urllib3.util.ssl_ import create_urllib3_context

MINIMUM_TLS_VERSION = ssl.TLSVersion.TLSv1_2
_ACCEPTABLE_MINIMUMS = (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3)


def client_context():
    """Return a fresh urllib3 client context that refuses TLS older than 1.2.

    The context starts with no trust anchors: requests loads its CA bundle into
    it per connection, exactly as it does for urllib3's own contexts.
    """
    context = create_urllib3_context()
    if context.minimum_version not in _ACCEPTABLE_MINIMUMS:
        context.minimum_version = MINIMUM_TLS_VERSION
    return context


class TLSPolicyAdapter(HTTPAdapter):
    """An ``HTTPAdapter`` whose HTTPS connections follow the sima-cli TLS policy.

    Each adapter owns one context. urllib3 loads the request's CA bundle into
    it, so an adapter must not be shared between sessions that verify against
    different bundles.

    ``verify=False`` behaves as in plain requests: no certificate or hostname
    checks, still at least TLS 1.2. Those requests get a second, unverified
    context in pools of their own, so they never weaken the verified context
    that other requests on the same adapter use.
    """

    def init_poolmanager(self, *args, **kwargs):
        # HTTPAdapter.__init__ and __setstate__ both come through here.
        self._tls_context = client_context()
        self._unverified_context = client_context()
        self._unverified_context.check_hostname = False
        self._unverified_context.verify_mode = ssl.CERT_NONE
        kwargs.setdefault("ssl_context", self._tls_context)
        super().init_poolmanager(*args, **kwargs)

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        # urllib3 refuses to switch a context with check_hostname on to
        # CERT_NONE, and switching the shared one would unverify every pool.
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(request, verify, cert)
        if verify is False:
            pool_kwargs["ssl_context"] = self._unverified_context
        return host_params, pool_kwargs

    def cert_verify(self, conn, url, verify, cert):
        # requests 2.32.0-2.32.4 load no CA bundle for verify=True, relying on
        # a preloaded certifi context that is skipped once an adapter brings
        # its own. Name the bundle explicitly so every supported requests
        # verifies against the same certifi bundle by default.
        if verify is True:
            verify = extract_zipped_paths(DEFAULT_CA_BUNDLE_PATH)
        super().cert_verify(conn, url, verify, cert)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        # Through a proxy, the TLS session to the destination is still ours to
        # set. The proxy's own TLS leg, for an https:// proxy, keeps urllib3's
        # defaults and its trust store.
        proxy_kwargs.setdefault("ssl_context", self._tls_context)
        return super().proxy_manager_for(proxy, **proxy_kwargs)


def apply_policy(session, adapter=None):
    """Mount the TLS policy for ``https://`` on ``session`` and return it."""
    session.mount("https://", adapter if adapter is not None else TLSPolicyAdapter())
    return session


def new_session():
    """Return a ``requests.Session`` that follows the TLS policy."""
    return apply_policy(requests.Session())


def request(method, url, **kwargs):
    """``requests.request`` under the TLS policy, with a session per call."""
    with new_session() as session:
        return session.request(method, url, **kwargs)
