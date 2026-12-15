# sima-cli TLS and cryptography inventory

Engineering record for [sima-neat/sima-cli#471](https://github.com/sima-neat/sima-cli/issues/471): where
sima-cli opens an encrypted channel or checks a signature, which library does it, and what is and is not
qualified. It is a source inventory. Nothing below has been tested against staging endpoints, and nothing
here says a path negotiates post-quantum key exchange.

Keep it current when a network client is added or moved onto the shared policy.

## The shared policy

`sima_cli/utils/tls.py` holds the one TLS policy sima-cli applies itself:

* TLS 1.0 and 1.1 are refused; TLS 1.2 is the floor, and TLS 1.3 is negotiated whenever both ends
  support it (the maximum is left to the TLS library).
* Certificate and hostname verification are unchanged, and so is the trust store: requests still
  supplies certifi, or `REQUESTS_CA_BUNDLE` / `CURL_CA_BUNDLE` / `verify=`, per connection. The policy
  context starts with no CA certificates of its own.
* Through a proxy, the TLS session to the destination follows the policy. The TLS leg to an `https://`
  proxy itself keeps urllib3's defaults.
* Key-exchange groups, signature algorithms and cipher suites are not set by sima-cli. They come from
  the OpenSSL (or LibreSSL) that Python links, so post-quantum capability is a property of the runtime,
  not of sima-cli.

urllib3 2 already refuses TLS 1.0 and 1.1. The policy matters where requests runs on urllib3 1.26, which
`requests>=2.32.4` still allows, and gives one place to tighten later. Removing TLS 1.2 is a later,
separately qualified step.

`sima-cli tls-info [--probe URL] [--json]` reports the runtime identity (Python, TLS library,
requests/urllib3/certifi, CA bundle and overrides, proxies with credentials redacted) and, per probe, the
negotiated protocol, cipher, certificate key and signature algorithm. It reports the key-exchange group
only where Python can read it (`SSLSocket.group`, Python 3.15+); elsewhere the group and the post-quantum
status are `unknown`. A probe connects directly and says when sima-cli's own traffic to that host would
go through a proxy instead.

Not every client reads the environment. These set `trust_env = False`, so they ignore
`REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE` and every proxy variable: they verify against certifi and
connect directly.

* Downloads from `artifacts.neat.sima.ai` and internal Artifactory (`sima_cli/download/downloader.py`).
* Parallel downloads when no session is passed in (`sima_cli/download/parallel.py`).
* Model Zoo (`sima_cli/model_zoo/model.py`) and App Zoo (`sima_cli/app_zoo/app.py`).
* Update and SWU indexes (`sima_cli/update/query.py`, `sima_cli/update/host.py`,
  `sima_cli/update/swu_artifacts.py`).
* The Artifactory helpers (`sima_cli/utils/artifactory.py`) and the Artifactory container-tag lookup
  (`sima_cli/utils/container_registries.py`).

A private CA or a proxy configured only in the environment therefore does not reach them. `tls-info`
says so in its probe output. When a CA bundle variable is set, it also repeats each handshake against
certifi alone (`ignoring_environment` in `--json`), so the report shows what these clients will see.
The `trust_env` choice itself predates the TLS policy.

## Python HTTPS clients

| Consumer | Source | Library | Destination | Policy |
| --- | --- | --- | --- | --- |
| CloudEx API, allocation services | `sima_cli/cloudex/client.py` (`CloudExAPI.call`, `json_request`) | requests | CloudEx/Arthas API, NeatOps, Developer Portal allocation API | yes |
| Auth0 device login and refresh | `sima_cli/auth/auth0.py` | requests | Auth0 tenant | yes |
| Model Registry | `sima_cli/models/client.py` (`_new_session`) | requests, retry adapter | Model Registry and its download redirects | yes |
| Insight media catalog (`sima-cli media`) | `sima_cli/media/catalog.py` (`new_session`) | requests, retry adapter | `artifacts.neat.sima.ai/media-assets` index and video files | yes |
| Vulcan artifacts, CloudEx forwarder metadata | `sima_cli/vulcan/artifacts.py` (`ArtifactClient`) | requests | `artifacts.neat.sima.ai` and redirects | yes (default session) |
| Downloads | `sima_cli/download/downloader.py`, `sima_cli/download/parallel.py` | requests | Artifactory, `artifacts.neat.sima.ai`, arbitrary URLs | yes |
| Developer Portal session and EULA | `sima_cli/auth/devportal.py` | requests (cookie session) | Developer Portal, `docs.sima.ai` downloads | yes |
| GitHub release assets | `sima_cli/install/github_assets.py`, `sima_cli/install/metadata_installer.py` | requests | GitHub API and asset CDN | yes |
| Package builder | `sima_cli/install/package_builder.py` | requests | package sources | yes |
| Playbooks | `sima_cli/playbooks/manager.py` | requests | playbook sources | yes for archive downloads; git checkouts are listed under other transports |
| Model Zoo, App Zoo | `sima_cli/model_zoo/model.py`, `sima_cli/app_zoo/app.py` | requests | Artifactory | yes |
| Firmware and update index | `sima_cli/update/query.py`, `sima_cli/update/host.py`, `sima_cli/update/swu_artifacts.py`, `sima_cli/update/swu_certificate.py` | requests | Artifactory, `artifacts.neat.sima.ai` | yes |
| Artifactory helpers | `sima_cli/utils/artifactory.py`, `sima_cli/utils/network.py` | requests, raw socket reachability probe | Artifactory | yes (the socket probe opens no TLS session) |
| Container registries | `sima_cli/utils/container_registries.py` | requests | Artifactory and GitHub registry APIs | yes |
| Local SDK registry readiness | `sima_cli/sdk/container_registry.py` | urllib | `http://127.0.0.1` | not TLS |
| SDK component manifest | `sima_cli/sdk/utils.py` | requests | SDK manifest host | yes |
| PyPI update check | `sima_cli/utils/pkg_update_check.py` | urllib, then pip | PyPI | **no**: urllib and pip have their own TLS stacks, outside requests; qualified with the installers |
| Hugging Face models (`hf:` resources) | `sima_cli/install/metadata_installer.py` (`snapshot_download`) | `huggingface-hub` and its own HTTP client | Hugging Face Hub and CDN | **no**: the library builds its own sessions; needs its own qualification |

## Other transports and trust boundaries

| Boundary | Source | What decides the cryptography | Notes |
| --- | --- | --- | --- |
| Bootstrap installer | `scripts/install/install.py` | urllib on the host Python | Reads `artifacts.neat.sima.ai` and PyPI. Must keep working after endpoints harden, or users cannot install or update. |
| Platform installers | `scripts/install/linux-mac.sh`, `scripts/install/windows.bat` | pip on the host Python; Windows may download Python 3.12.6 | Each runtime needs its own TLS-library qualification. |
| Self-update | `sima_cli/upgrade/selfupdate.py` | pip | |
| Other pip and git subprocesses | `sima_cli/install/metadata_installer.py` (`pip3 download`), `sima_cli/install/optiview.py`, `sima_cli/update/bmaptool.py` (`git clone` from GitHub, then `pip install`), `sima_cli/utils/pcie.py`, `sima_cli/playbooks/manager.py` (`git ls-remote` and `git clone` of `gh:`/`bb:` sources when git is installed; the requests path is only the archive fallback) | pip, git and their TLS libraries | Outside Python's `ssl` module entirely for git. |
| Native CloudEx forwarder | `sima_cli/cloudex/installer.py` downloads it; the binary is built in Kerrigan | The forwarder's own TLS/WireGuard/TURN stack | Changing Python does not qualify it. Downloads are SHA-256-checked against metadata fetched over the policy session; checksums are not signatures and do not authenticate the metadata independently. |
| Device SSH | `sima_cli/update/remote.py`, `sima_cli/update/netboot.py`, `sima_cli/update/netboot_device.py`, `sima_cli/utils/pcie.py` | Paramiko | Host keys are accepted with `AutoAddPolicy` (trust on every first use, never pinned). KEX and host-key algorithms are Paramiko's defaults. |
| SWUpdate certificate | `sima_cli/update/swu_certificate.py` | `cryptography` parsing | Parsing the certificate does not qualify the device's SWUpdate verifier or secure-boot chain. |
| Local Neat SDK readiness probe | `sima_cli/sdk/neat.py` | `http.client` with an unverified context | Deliberately unverified, localhost only, carries no token. Scoped to readiness; never use it for cloud access. |
| Local Sentinel | `sima_cli/peripherals/sentinel.py` | Unix socket | Not TLS. |
| Docker | `sima_cli/utils/docker.py`, `sima_cli/sdk/` | the Docker daemon | Image pulls use the daemon's TLS and trust, not sima-cli's. |

## Signatures and tokens (separate from transport)

These do not change with TLS 1.3 or hybrid key exchange and need their own migration plan:

* CloudEx API requests are HMAC-SHA256 signed with a per-allocation secret (`sima_cli/cloudex/client.py`).
* Auth0 and NeatOps issue JWT access tokens; sima-cli stores and forwards them and does not verify their
  signatures itself.
* Web PKI certificates of every HTTPS endpoint above; `tls-info --probe` reports the key type and
  signature algorithm of each.
* Paramiko host keys on DevKits.
* Firmware (SWUpdate) signing and the secure-boot chain on the device.
* Forwarder and artifact integrity: SHA-256 checksums from metadata, no detached signatures.

## Open work tracked by #471

* Qualify the paths that cannot take the requests adapter, per runtime: urllib and pip (update check,
  bootstrap installer, self-update, the other pip subprocesses), git clones, and `huggingface-hub`.
* A platform/runtime matrix (Linux, macOS, Windows, SDK containers, DevKit images) recording the Python-
  linked TLS library, requests/urllib3, trust store and forwarder build, from `sima-cli tls-info --json`
  runs on each.
* Runtimes with hybrid ML-KEM support (OpenSSL 3.5+) and an installer/upgrade path to them.
* Staging end-to-end runs (login and refresh, model and artifact download, install and update, CloudEx
  allocate/connect/reconnect/disconnect) against TLS 1.3-only and hybrid-PQ endpoints, and through
  TLS-intercepting proxies.
* Qualified minimum CLI and forwarder versions recorded in the Vulcan rollout gate.
