# `sima-cli cloudex request`

Ask for a DevKit; with -i, lease a NeatOps device and connect to it.

Parent command: [`sima-cli cloudex`](./sima-cli-cloudex.md)

## Usage

```bash
sima-cli cloudex request [OPTIONS]
```

## Options

| Name | Description |
| --- | --- |
| `--profile` | Profile name or ID to ask for; otherwise choose among those offered. |
| `--days` | Days to ask for, up to your account's maximum; otherwise asked, or 3. |
| `--device` | Device ID or exact name; otherwise choose interactively (requires -i). |
| `--cluster` | Appliance ID, to disambiguate devices (requires -i). |
| `--duration` | Lease duration, 1h unless given (requires -i). |
| `--environment` | Deployment to use: production (default) or staging. Selects the Developer Portal and Arthas, or Vulcan with -i. |
| `--verbose` | Print sanitized connection stages (requires -i). |

## Arguments

None.

## Full Help

```text
Usage: sima-cli cloudex request [OPTIONS]

  Ask for a DevKit; with -i, lease a NeatOps device and connect to it.

  Without -i this asks Arthas for a DevKit of one of the profiles offered to
  you, for a number of days. An operator approves the request and names the
  board; follow it with sima-cli cloudex devices and connect with sima-cli
  cloudex connect once it is ready.

Options:
  --profile TEXT                  Profile name or ID to ask for; otherwise
                                  choose among those offered.
  --days INTEGER RANGE            Days to ask for, up to your account's
                                  maximum; otherwise asked, or 3.  [x>=1]
  --device TEXT                   Device ID or exact name; otherwise choose
                                  interactively (requires -i).
  --cluster TEXT                  Appliance ID, to disambiguate devices
                                  (requires -i).
  --duration [1h|4h|8h|1d|7d|4w]  Lease duration, 1h unless given (requires
                                  -i).
  --environment [production|staging]
                                  Deployment to use: production (default) or
                                  staging. Selects the Developer Portal and
                                  Arthas, or Vulcan with -i.
  --verbose                       Print sanitized connection stages (requires
                                  -i).
  --help                          Show this message and exit.
```
