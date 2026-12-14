# `sima-cli cloudex release`

Give back a DevKit or withdraw a request; with -i, release NeatOps allocations.

Parent command: [`sima-cli cloudex`](./sima-cli-cloudex.md)

## Usage

```bash
sima-cli cloudex release [OPTIONS] [ID]
```

## Options

| Name | Description |
| --- | --- |
| `--environment` | Deployment to use: production (default) or staging. Selects the Developer Portal and Arthas, or Vulcan with -i. |

## Arguments

| Name | Description |
| --- | --- |
| `[ID]` |  |

## Full Help

```text
Usage: sima-cli cloudex release [OPTIONS] [ID]

  Give back a DevKit or withdraw a request; with -i, release NeatOps
  allocations.

  ID is a request ID, or a unique prefix of one, from sima-cli cloudex
  devices; with -i it is an allocation ID. Omit it in an interactive terminal
  to choose. Local CloudEx tunnels to the DevKit are disconnected first.

Options:
  --environment [production|staging]
                                  Deployment to use: production (default) or
                                  staging. Selects the Developer Portal and
                                  Arthas, or Vulcan with -i.
  --help                          Show this message and exit.
```
