# sima-cli

`sima-cli` is a lightweight command-line tool to interface with the SiMa Developer Portal. It allows users to authenticate, download models and firmware, and manage updates for SiMa devices.

## 🔧 Features

- Login with browser-based or manual authentication.
- Download resources via full URL or URI.
- List and download models and apps.
- Update firmware from version or URL.
- Automatically detects board vs PCIe host environment.

---

## 💻 For Developers

### 📁 Project Structure

```
sima-cli/
├── sima_cli/          # CLI source code
│   ├── cli.py         # Main CLI entry point
│   ├── __version__.py # Version string
│   ├── auth/          # Authentication logic
│   ├── download/      # Download logic
│   ├── update/        # Firmware update logic
│   ├── model_zoo/     # Model zoo interactions
│   ├── app_zoo/       # App zoo interactions
│   ├── install/       # Component installation (hostdriver, optiview, metadata)
│   ├── sdk/           # SDK container management
│   ├── deploy_only/   # Device and MPK management
│   │   ├── device/    # Device connection and lifecycle
│   │   └── mpk/       # MPK package deployment
│   ├── storage/       # NVMe and SD card utilities
│   ├── network/       # Network configuration (board-side)
│   ├── serial/        # Serial console access
│   ├── discover/      # Device discovery
│   ├── mla/           # MLA memory telemetry
│   ├── peripherals/   # DevKit peripheral discovery, read from SiMa Sentinel
│   ├── upgrade/       # Self-update mechanism
│   ├── data/          # Embedded configuration files
│   └── utils/         # Environment detection, config, APIs
├── tests/
│   ├── unit/          # Fast tests with mocked external dependencies
│   └── e2e/           # Opt-in tests that require real containers/devices/services
├── pyproject.toml     # Build config (PEP 517/518)
├── setup.cfg          # Package config
├── setup.py           # Dynamic setup script
├── requirements.txt   # Dependencies
└── README.md          # User documentation
```

---

### SDK release mapping

Model Compiler compatibility belongs to the SDK repository's `components.json`,
published at `https://artifacts.neat.sima.ai/sdk/components.json`. The CLI reads
its top-level `model_compiler` map using the exact SDK version from
`/etc/sdk-release`, retaining all numeric components. Each entry declares a
compiler `version`, `installer` (`neat` or `legacy`), and supported `architectures`.

SDK 3.0.0 and 3.0.0.0 select compiler 3.0.0; SDK 3.0.0.1 selects 3.0.0.1;
SDK 3.0.0.2 selects 3.0.0.2. There are no version ranges or default compiler.
Unknown SDKs, unsupported architectures, invalid catalogs, and download failures
stop compiler setup with a Click error. `--no-model-compiler` skips it entirely.
The catalog cannot supply arbitrary installer arguments. Normal package metadata
compatibility checks still apply during installation.

Add new mappings in the SDK repository, increase the catalog revision, and
publish through its reviewed main-build workflow. Refresh
`tests/unit/pkg-metadata/sdk-components.json` from that catalog when changing the
contract. Run `python -m pytest tests/unit/test_sdk_release_mapping.py tests/unit/test_sdk_image_detection.py`.

### 🏗 Build Instructions

#### 1. Install dev dependencies

```bash
python3 -m pip install --user virtualenv  # one-time
python3 -m virtualenv venv
source venv/bin/activate
pip install -r requirements.txt -r dev-requirements.txt
```

> ℹ️ If your shell cannot find `virtualenv` or `pip` after the user install, export `PATH="$HOME/.local/bin:$PATH"` before running the commands.  
> If your system Python includes `ensurepip`, you can fall back to `python3 -m venv venv`.

#### 2. Install package locally

```bash
pip install -e .
```

#### 3. Run CLI tool

```bash
sima-cli help
```

---

### 🧪 Run Tests

```bash
./scripts/run-tests.sh
```

The default suite is `unit`, which is suitable for a local macOS development
loop and CI presubmit jobs. End-to-end tests are explicit:

```bash
./scripts/run-tests.sh unit
./scripts/run-tests.sh e2e
./scripts/run-tests.sh compat
./scripts/run-tests.sh all
```

Extra arguments are passed through to pytest:

```bash
./scripts/run-tests.sh unit -q
```

The compatibility suite builds and installs a `sima-cli` wheel on any installed
Python interpreters from 3.8 through 3.14, then validates the installed package
and CLI version. Missing interpreters are skipped locally; CI can require the
full matrix with:

```bash
./scripts/run-tests.sh compat --strict
```

On macOS, install missing compatibility interpreters with pyenv:

```bash
brew install pyenv
./scripts/run-tests.sh compat --install-missing --strict
```

CI passes the wheel built by the build job into the compatibility suite:

```bash
./scripts/run-tests.sh compat --strict --wheel dist/sima_cli-*.whl
```

---

### 📦 Build and Publish to PyPI

```bash
# Build wheel and sdist
python -m build

# Upload using Twine
twine upload dist/*
```

> ⚠ Make sure your version number is updated in `setup.cfg` or `pyproject.toml` before release.

---

### 🔗 Related Links

- [SiMa Developer Portal](https://community.sima.ai/)

### Artifact request resilience

The direct-file downloader uses a 10-second connection timeout and a 60-second
read-inactivity timeout for its preliminary HEAD and sequential GET requests.
Before response headers arrive, connection/read timeouts and connection failures
are retried up to three total attempts with 1- and 2-second backoff. HTTP 429,
500, 502, 503, and 504 responses also receive these bounded retries. Other HTTP
errors and TLS certificate errors fail immediately.

These retries do not replay an interrupted response body or change the separate
parallel-download path. Existing partial-file validators, resume checks, and
atomic publication continue to protect downloaded artifacts.

### CloudEx browser login and allocation

CloudEx separates external Arthas access from internal Vulcan access. Without
`-i`, `cloudex login` uses the Developer Portal, and `cloudex logout` clears only
Developer Portal credentials. The key-based commands work without `-i` and never
use Vulcan credentials or sessions: `connect` with a key file, a key on standard
input or the hidden prompt of `--key-prompt`, plus `list`, `disconnect`, `update`
and `power-cycle`.
The NeatOps lease commands (`devices`, `request`, `release`) refuse without
`-i` and are hidden from help and from the generated public command reference,
which `sima-cli -i cloudex --help` lists again under "Internal NeatOps
commands". `connect --allocation`, a non-production `--environment` and `update
--branch` refuse without `-i` too; the reference marks each of them as internal
rather than hiding it, because the generator lists a command's options whether
or not they are hidden.

#### Connecting with no key at all

`sima-cli cloudex connect`, with no options, signs you in to the Developer
Portal if you are signed out, lists the DevKits already allocated to you, asks
which one to connect to, and connects. The connection key is fetched for the
chosen DevKit, decoded in memory and handed to the tunnel; it is never written
to disk. Reconnecting after a dropped session is the same command again, because
a grant's key is reusable for its whole term.

```bash
sima-cli cloudex connect          # choose among your own DevKits
sima-cli -i cloudex connect       # the same choice over your Vulcan allocations
```

On Arthas you do not pick a board and do not ask for one: an operator assigns
you a DevKit, a board is booked for it at once, and you are emailed when it is
ready. So the list is a choice among what you already hold, never a search for a
free board — `request` is Vulcan's, and stays behind `-i`. Each row
shows the profile, the granted board's hardware type and DevKit software release
where the service reports them, the grant's state and when its term ends. Only
`ready` and `connected` grants are listed; with none, the command says so and
exits without error, naming any request still waiting for an operator. With
exactly one, it connects without asking.

Arthas is read through `GET /v1/developer/devkit-requests` and its single-grant
read. **That surface answers only on the activation host**, which is what
`arthas-prod` and `arthas-dev` in `sima_cli/data/resources_public.yaml` name:
Arthas's balancer puts `/v1/*` behind staff sign-in and denies the
unauthenticated, and the paths carried past it are the appliance's and the
tunnel's, not the developer's. The activation host is matched ahead of that rule
and its nginx passes `/v1/developer/` to the service and nothing else. A DevKit's
connection key carries the console origin instead, for the `/v1/p2p/` routes the
tunnel uses. Two origins, two jobs; do not collapse them.

`USE_STAGING_DEV_PORTAL` selects both halves at once, because an access token
minted by one Auth0 tenant is refused by the other deployment. The token must
carry that deployment's own API audience, which is not the Developer Portal's
documentation audience. **The audience is not compiled in**: one deployment's
differs from another's, so it is read at run time from `GET /config.json` on the
activation host, which the container writes from the very issuer and audience the
service checks tokens against. A 404 there is a deployment nobody finished, and
the command says so; a document naming a different sign-in domain than this CLI
uses is reported as that mismatch rather than as an unexplained 401.

The refresh token stored by portal sign-in is exchanged for an Arthas-audience
access token at each invocation and kept only in memory, so this path adds no
credential file of its own. The token it gets back is checked for the audience it
asked for, because a tenant that has not been told about this API can answer with
a token for the original audience instead, which every developer route would then
refuse. Until the tenant offers Arthas as an API audience for this CLI's public
client (sima-neat/arthas#595), either the exchange is refused or the token comes
back for the wrong audience, and both say which audience is missing;
`--key-file` is unaffected. Where a tenant rotates refresh tokens, the
replacement is written back into the portal's own token file, because the one it
replaces is dead and the next command would otherwise demand a fresh sign-in;
where nothing is rotated, nothing is written.

Keep `--key-file`, `--key-stdin` or `--key-prompt` for a key you already hold —
a connection shared with someone else, among other cases. Supplying a key skips
sign-in and the listing entirely, and only one of the three may be used at a
time.

Use `sima-cli -i cloudex ...` (or `sima-cli cloudex -i ...`) for internal Vulcan
production. `SIMA_CLI_INTERNAL=1` also selects internal access. Internal commands
that need NeatOps automatically open browser login if you are signed out or your
saved login has expired, then continue the original command. Valid credentials
are refreshed silently. Permission failures and service outages do not start a
new login. `cloudex login` is also available explicitly. Examples:

```bash
sima-cli -i cloudex login
sima-cli -i cloudex devices
sima-cli -i cloudex devices --available-only
sima-cli -i cloudex devices --json --available-only
sima-cli -i cloudex request --duration 4h
# Or choose a specific available device:
# sima-cli -i cloudex request --device DEVICE_ID --cluster APPLIANCE_ID --duration 1h
sima-cli -i cloudex connect --allocation ALLOCATION_ID
sima-cli -i cloudex release ALLOCATION_ID
sima-cli -i cloudex logout
```

The `devices` table and interactive `request` selection include a Location
column, with `Unknown` when the service supplies no location. The request
allocation summary also includes location.

`devices --json` writes one JSON document to stdout with a `devices` array.
Each entry contains `id`, `cluster_id`, `name`, `type`, `firmware`, `location`,
`allocation_id`, and boolean `available`; missing metadata and allocation IDs
are `null`. Allocations whose devices disappeared from inventory remain listed
with `available: false`. `--available-only` filters unavailable entries from
both table and JSON output. An empty result is `{"devices": []}`. Login messages
and the pre-release notice go to stderr, leaving stdout parseable.

Use `-i` together with `--environment staging` to select Vulcan staging.
Production and staging credentials are stored separately. Login opens the browser on the same computer as the CLI and
waits up to three minutes for the loopback callback on `127.0.0.1:47182`.

A browser elsewhere cannot reach that callback, so the CLI signs in with a
device code instead when it runs over SSH, in a container, without a browser or
with `HEADLESS_CLIENT=1`, provided the dashboard advertises `auth.deviceLogin`
in `/cli-config.json`. It prints a link, a code and the code's expiry to stderr:
open the link on any computer, sign in, and approve only if the page shows the
same code. `sima-cli -i cloudex login --device-code` selects this method on any
machine and fails if the dashboard does not support it. NeatOps relays a
one-time authorization code, never tokens; the PKCE verifier stays in the CLI,
which exchanges the code with Cognito itself.

Authentication uses authorization code with PKCE and the dashboard's active
Cognito app client and SSO provider. The CLI stores tokens in a mode-0600 file
under `~/.sima-cli/cloudex/`, refreshes them when needed, and never prints them.

Request checks your lease limits, offers available devices, reserves the chosen
device, waits up to three minutes for preparation, and connects through the
existing CloudEx forwarder. If preparation or connection fails, the allocation
ID is printed for inspection, reconnection, or release. A failed or ambiguous
request is never automatically retried with a new allocation ID. Disconnecting
a tunnel and logging out retain the device lease; `release` ends it and starts
server-side cleanup. Existing allocation-key connection commands still work.

The tunnel keeps running after `request` or `connect` returns, until
`cloudex disconnect` or the end of the lease. It does not depend on the shell
that started it, so it also works when `request` or `connect` is the only
command of a terminal session, as in the PowerShell example below.

On Windows, run CloudEx in WSL; the forwarder is packaged for Linux and macOS
only. The tunnel's interface and route are created inside WSL, not in Windows,
so run SSH in WSL as well. From PowerShell, for example:

```powershell
wsl -e bash -lc 'sima-cli -i cloudex request'
wsl ssh sima@DEVKIT_ADDRESS
```

While the tunnel is up, it keeps the WSL distribution running even with no WSL
window open (checked on WSL 2.7.10). Once the tunnel ends, WSL can stop the
distribution as usual.

The paired Vulcan change publishes `/cli-config.json` and registers the exact
loopback callback on both dashboard OAuth clients. Deploy that change before
using CLI login; no credential or mutable client ID must be copied into the CLI.

### SDK-managed editor components

For code-server SDKs, setup detects `/usr/local/bin/sdk-components` and queries
`sdk-components resolve --json` inside the container as the mapped user. Schema 1
returns the SDK release, cohort, qualification status, source, architecture,
editor engine versions, and exact managed extension versions. Setup displays
these pins and delegates each selected agent to `sdk-components install --json
--extension ID@VERSION --extensions-dir /absolute/path`. The SDK rechecks the
catalog at installation and verifies artifact identity/checksum, installed version,
and persistent update pin. sima-cli does not edit pins for these managed agents.

Existing qualification-aware SDK images do not need this new interface. If it
is absent, setup detects the shipped code-server wrapper and passes bare managed
IDs to it. Exact user overrides are passed through for the SDK to approve or
reject; `@latest` selects the SDK-approved version, not the gallery's latest.
The wrapper owns catalog selection and artifact verification. Setup then reads
the editor profile to verify the installed version and persistent pin and reports
the installed version. It does not skip an existing install or overwrite SDK pins.
Exact qualified versions are shown before installation only when the structured
resolver is available; shipped wrappers report the resolved version afterward.

Neither managed path uses CLI compatibility pins. SDKs without qualification
support retain the older extension-manifest/compatibility behavior. Missing
wrapper files in a qualification-aware image, or an unavailable, incompatible,
revoked, malformed, or unsupported resolver response are errors, including during
offline setup when no compatible cached data exists. Only explicit SDK
candidate-test settings permit candidate installation through the shell
interface; setup does not enable them or the panel's fallback policy.

Resolution and installation failures stop setup with a nonzero exit status and
retain the SDK container for repair. Installer stdout/stderr is preserved, and
setup does not print its final success message. Selected Studio installation
failures also stop setup. Qualification failures are not retried by sima-cli;
legacy installers retain their existing transient retry behavior.

## CloudEx address negotiation

New connections probe the installed native forwarder's `--capabilities` output
before requesting `stable-v1` addresses. Older or pinned forwarders retain the
legacy request. An older server's exact unsupported-field refusal is retried
once without negotiation, using the same request ID and setup deadline.
Other failures are preserved. Reusing an active connection returns before
installation or capability probing, so this negotiation does not replace its
process, addresses or routes.

Stable assignments remain an opt-in control-plane rollout requiring compatible
Kerrigan appliance/device components and an explicit target allowlist. The CLI
continues to use the server-returned addresses. Linux/macOS multi-device and NFS
qualification is required before rollout; capability support alone does not
establish that qualification.
