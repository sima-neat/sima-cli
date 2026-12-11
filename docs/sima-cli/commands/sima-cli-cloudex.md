# `sima-cli cloudex`

Ask for a DevKit and connect to it over an encrypted tunnel.

Parent command: [`sima-cli`](./sima-cli.md)

## Usage

```bash
sima-cli cloudex [OPTIONS] COMMAND [ARGS]...
```

## Options

| Name | Description |
| --- | --- |
| `-i, --internal` | Use the internal SiMa CloudEx service, authorized SiMa employees only. |

## Arguments

None.

## Subcommands

- [`sima-cli cloudex connect`](./sima-cli-cloudex-connect.md): Connect to a DevKit allocated to you; with no options, choose from your own.
- [`sima-cli cloudex devices`](./sima-cli-cloudex-devices.md): Show your DevKit requests and their state; with -i, NeatOps availability.
- [`sima-cli cloudex disconnect`](./sima-cli-cloudex-disconnect.md): Disconnect one or all CloudEx sessions.
- [`sima-cli cloudex list`](./sima-cli-cloudex-list.md): List locally recorded CloudEx connections.
- [`sima-cli cloudex login`](./sima-cli-cloudex-login.md): Sign in to the Developer Portal, or the internal service with -i.
- [`sima-cli cloudex logout`](./sima-cli-cloudex-logout.md): Sign out of the Developer Portal, or the internal service with -i; keep leases.
- [`sima-cli cloudex power-cycle`](./sima-cli-cloudex-power-cycle.md): Power-cycle your allocated DevKit and reconnect CloudEx.
- [`sima-cli cloudex release`](./sima-cli-cloudex-release.md): Give back a DevKit or withdraw a request; with -i, release NeatOps allocations.
- [`sima-cli cloudex request`](./sima-cli-cloudex-request.md): Ask for a DevKit; with -i, lease a NeatOps device and connect to it.
- [`sima-cli cloudex update`](./sima-cli-cloudex-update.md): Install or update the native CloudEx forwarder.

## Full Help

```text
Usage: sima-cli cloudex [OPTIONS] COMMAND [ARGS]...

  Ask for a DevKit and connect to it over an encrypted tunnel.

Options:
  -i, --internal  Use the internal SiMa CloudEx service, authorized SiMa
                  employees only.
  --help          Show this message and exit.

Commands:
  connect      Connect to a DevKit allocated to you; with no options,...
  devices      Show your DevKit requests and their state; with -i,...
  disconnect   Disconnect one or all CloudEx sessions.
  list         List locally recorded CloudEx connections.
  login        Sign in to the Developer Portal, or the internal service...
  logout       Sign out of the Developer Portal, or the internal service...
  power-cycle  Power-cycle your allocated DevKit and reconnect CloudEx.
  release      Give back a DevKit or withdraw a request; with -i, release...
  request      Ask for a DevKit; with -i, lease a NeatOps device and...
  update       Install or update the native CloudEx forwarder.
```
