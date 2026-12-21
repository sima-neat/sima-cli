# `sima-cli cloudex login`

Sign in to the Developer Portal, or the internal service with -i.

Parent command: [`sima-cli cloudex`](./sima-cli-cloudex.md)

## Usage

```bash
sima-cli cloudex login [OPTIONS]
```

## Options

| Name | Description |
| --- | --- |
| `--environment` | Deployment to use: production (default) or staging. Selects the Developer Portal and Arthas, or Vulcan with -i. |
| `--device-code` | Sign in by approving a code in a browser on any computer (requires -i, where it is automatic over SSH, in a container or without a browser). |

## Arguments

None.

## Full Help

```text
Usage: sima-cli cloudex login [OPTIONS]

  Sign in to the Developer Portal, or the internal service with -i.

Options:
  --environment [production|staging]
                                  Deployment to use: production (default) or
                                  staging. Selects the Developer Portal and
                                  Arthas, or Vulcan with -i.
  --device-code                   Sign in by approving a code in a browser on
                                  any computer (requires -i, where it is
                                  automatic over SSH, in a container or
                                  without a browser).
  --help                          Show this message and exit.
```
