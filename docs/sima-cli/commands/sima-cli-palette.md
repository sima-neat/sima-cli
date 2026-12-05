# `sima-cli palette`

Discover, download, and install Neat build artifacts.

Parent command: [`sima-cli`](./sima-cli.md)

## Usage

```bash
sima-cli palette [OPTIONS] COMMAND [ARGS]...
```

## Options

| Name | Description |
| --- | --- |
| `--dev` | Use dev artifacts. |
| `--stg, --staging` | Use staging artifacts. |
| `--prd, --prod` | Use production artifacts. |
| `--env` | Artifact environment. Defaults to production. |
| `--base-url` | Override the artifact base URL. |

## Arguments

None.

## Subcommands

- [`sima-cli palette artifacts`](./sima-cli-palette-artifacts.md): Download artifacts for REPO and branch or tag REF.
- [`sima-cli palette download`](./sima-cli-palette-download.md): Download a Neat package's metadata resources without installing it.
- [`sima-cli palette install`](./sima-cli-palette-install.md): Install a Neat artifact package from TARGET.
- [`sima-cli palette sdk`](./sima-cli-palette-sdk.md): Launch the Neat SDK tool environment.

## Full Help

```text
Usage: sima-cli palette [OPTIONS] COMMAND [ARGS]...

  Discover, download, and install Neat build artifacts.

Options:
  --dev                           Use dev artifacts.
  --stg, --staging                Use staging artifacts.
  --prd, --prod                   Use production artifacts.
  --env [dev|stg|staging|prd|prod|production]
                                  Artifact environment. Defaults to
                                  production.
  --base-url TEXT                 Override the artifact base URL.
  --help                          Show this message and exit.

Commands:
  artifacts  Download artifacts for REPO and branch or tag REF.
  download   Download a Neat package's metadata resources without...
  install    Install a Neat artifact package from TARGET.
  sdk        Launch the Neat SDK tool environment.
```
