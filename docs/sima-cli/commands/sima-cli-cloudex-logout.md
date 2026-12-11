# `sima-cli cloudex logout`

Sign out of the Developer Portal, or the internal service with -i; keep leases.

Parent command: [`sima-cli cloudex`](./sima-cli-cloudex.md)

## Usage

```bash
sima-cli cloudex logout [OPTIONS]
```

## Options

| Name | Description |
| --- | --- |
| `--environment` | Deployment to use: production (default) or staging. Selects the Developer Portal and Arthas, or Vulcan with -i. |

## Arguments

None.

## Full Help

```text
Usage: sima-cli cloudex logout [OPTIONS]

  Sign out of the Developer Portal, or the internal service with -i; keep
  leases.

Options:
  --environment [production|staging]
                                  Deployment to use: production (default) or
                                  staging. Selects the Developer Portal and
                                  Arthas, or Vulcan with -i.
  --help                          Show this message and exit.
```
