# `sima-cli sdk setup`

Initialize SDK environment and select components to start.

Parent command: [`sima-cli sdk`](./sima-cli-sdk.md)

## Usage

```bash
sima-cli sdk setup [OPTIONS]
```

## Options

| Name | Description |
| --- | --- |
| `--noninteractive, --non-interactive, -n` | Run in non-interactive mode (auto-select defaults). |
| `-y, --yes` | Accept setup defaults; install Model Compiler from a local ZIP if available, otherwise online. |
| `--devkit` | Configure DevKit integration for setup. Use '--devkit <IP>'. |
| `--code-server-without-password` | Disable code-server password authentication and bind editor ports to 127.0.0.1 for an authenticated gateway. Requires container recreation. |
| `--enable-cloudex-inside-sdk` | Allow CloudEx tunnels inside Neat SDK with NET_ADMIN and /dev/net/tun. Off by default; containers missing these permissions require recreation. |
| `--no-insight` | Start Neat SDK without Insight UI/video/WebRTC port mappings. |
| `--insight-video-channels` | Number of Insight video channels to configure (four exposed ports per channel). (default: 4) |
| `--no-model-compiler, --no-model-sdk` | Skip Model Compiler extension setup. --no-model-sdk is kept for compatibility. |
| `--all-extensions` | Install Codex and Claude VS Code extensions without prompting. Neat is installed automatically. SDK_SKIP_CODING_AGENT_INSTALL overrides this option. |
| `--minimal` | Skip optional Neat SDK container extras for CI compilation jobs. |
| `--workspace` | Host workspace directory to mount into SDK containers instead of ~/workspace. |
| `--persistent-network-profile` | Allow setup to install a persistent NetworkManager shared-network repair profile without prompting. |
| `--no-container-registry` | Skip the local registry that lets a configured DevKit download images built in the SDK. |
| `--container-registry-port` | Use this host port for the local DevKit container registry. Existing stored images are kept. |
| `--image` | Start only the SDK image matching this repository:tag or tag (e.g. 'ghcr.io/sima-neat/sdk:latest' or 'latest'). Repeatable; skips the selection prompt. |

## CloudEx inside the SDK

Tunnel permissions are disabled by default for new Neat SDK containers. To run
CloudEx from inside the SDK, explicitly opt in:

```bash
sima-cli sdk setup --enable-cloudex-inside-sdk --image ghcr.io/sima-neat/sdk:latest
```

This adds `--cap-add=NET_ADMIN` and `--device=/dev/net/tun:/dev/net/tun` to the
Neat SDK container without enabling `--privileged`. Setup prints a warning:
processes with this capability can change interfaces, routes, and firewall
rules, potentially redirecting or disrupting container traffic. With host
networking, changes can affect the Docker host. Enable it only for trusted SDK
workloads that need to create CloudEx tunnel interfaces inside the container.
It does not connect a CloudEx session automatically.

Setup inspects the permissions of a container you choose to keep, including a
stopped container. If it already has `NET_ADMIN` and TUN device access, setup
reuses it. Otherwise, back up files stored only inside the container and choose
to recreate it. Setup validates all keep/recreate choices and checks the active
Docker daemon's TUN device before removing any selected container. The device
check also works when Docker runs in a Linux VM or on a remote host.

`sima-cli sdk start` preserves CloudEx access from an existing enabled container,
including when it recreates that container interactively or with `-y`/`-n`, and
prints a preservation notice. It does not grant CloudEx access to a new or
previously restricted container. To remove the permission, recreate the container
using `sima-cli sdk setup` without the flag. Omitting the flag does not revoke
permissions on a container you keep. The flag applies only to Neat SDK images;
other SDK types receive no additional permissions.

## Arguments

None.

## Full Help

```text
Usage: sima-cli sdk setup [OPTIONS]

  Initialize SDK environment and select components to start.

  Model Compiler retains its local/online/skip installation menu. The
  Codex/Claude extension selection follows.

  Set CODE_SERVER_WITHOUT_PASSWORD=1 or pass --code-server-without-password
  for code-server behind an authenticated gateway with trusted HTTPS.
  Passwordless HTTP and HTTPS editor ports bind to 127.0.0.1 only; the gateway
  must reach them through the Docker host loopback interface. The option only
  applies when code-server is detected in the SDK image; OpenVSCode
  authentication remains unchanged. Existing code-server containers must be
  recreated. Keep password authentication for direct remote HTTPS access to
  retain the login page certificate-help flow.

Options:
  -n, --noninteractive, --non-interactive
                                  Run in non-interactive mode (auto-select
                                  defaults).
  -y, --yes                       Accept setup defaults; install Model
                                  Compiler from a local ZIP if available,
                                  otherwise online.
  --devkit TEXT                   Configure DevKit integration for setup. Use
                                  '--devkit <IP>'.
  --code-server-without-password  Disable code-server password authentication
                                  and bind editor ports to 127.0.0.1 for an
                                  authenticated gateway. Requires container
                                  recreation.
  --enable-cloudex-inside-sdk     Allow CloudEx tunnels inside Neat SDK with
                                  NET_ADMIN and /dev/net/tun. Off by default;
                                  containers missing these permissions require
                                  recreation.
  --no-insight                    Start Neat SDK without Insight
                                  UI/video/WebRTC port mappings.
  --insight-video-channels INTEGER RANGE
                                  Number of Insight video channels to
                                  configure (four exposed ports per channel).
                                  [default: 4; 1<=x<=80]
  --no-model-compiler, --no-model-sdk
                                  Skip Model Compiler extension setup. --no-
                                  model-sdk is kept for compatibility.
  --all-extensions                Install Codex and Claude VS Code extensions
                                  without prompting. Neat is installed
                                  automatically. SDK_SKIP_CODING_AGENT_INSTALL
                                  overrides this option.
  --minimal                       Skip optional Neat SDK container extras for
                                  CI compilation jobs.
  --workspace DIRECTORY           Host workspace directory to mount into SDK
                                  containers instead of ~/workspace.
  --persistent-network-profile    Allow setup to install a persistent
                                  NetworkManager shared-network repair profile
                                  without prompting.
  --no-container-registry         Skip the local registry that lets a
                                  configured DevKit download images built in
                                  the SDK.
  --container-registry-port INTEGER RANGE
                                  Use this host port for the local DevKit
                                  container registry. Existing stored images
                                  are kept.  [1<=x<=65535]
  --image TEXT                    Start only the SDK image matching this
                                  repository:tag or tag (e.g. 'ghcr.io/sima-
                                  neat/sdk:latest' or 'latest'). Repeatable;
                                  skips the selection prompt.
  --help                          Show this message and exit.
```
