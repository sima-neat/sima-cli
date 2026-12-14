# `sima-cli cloudex devices`

Show the DevKits assigned to you and their state; with -i, NeatOps availability.

Parent command: [`sima-cli cloudex`](./sima-cli-cloudex.md)

## Usage

```bash
sima-cli cloudex devices [OPTIONS]
```

## Options

| Name | Description |
| --- | --- |
| `--environment` | Deployment to use: production (default) or staging. Selects the Developer Portal and Arthas, or Vulcan with -i. |
| `--json` | Print a JSON document with a devices array; missing values are null (requires -i). |
| `--available-only` | List only devices that are available, in table or JSON output (requires -i). |

## Arguments

None.

## Full Help

```text
Usage: sima-cli cloudex devices [OPTIONS]

  Show the DevKits assigned to you and their state; with -i, NeatOps
  availability.

Options:
  --environment [production|staging]
                                  Deployment to use: production (default) or
                                  staging. Selects the Developer Portal and
                                  Arthas, or Vulcan with -i.
  --json                          Print a JSON document with a devices array;
                                  missing values are null (requires -i).
  --available-only                List only devices that are available, in
                                  table or JSON output (requires -i).
  --help                          Show this message and exit.
```
