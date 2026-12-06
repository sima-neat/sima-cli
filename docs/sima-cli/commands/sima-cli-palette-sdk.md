# `sima-cli palette sdk`

Launch the Neat SDK tool environment.

Parent command: [`sima-cli palette`](./sima-cli-palette.md)

## Usage

```bash
sima-cli palette sdk [OPTIONS] [CMD]...
```

## Options

None.

## Arguments

| Name | Description |
| --- | --- |
| `CMD` | Optional passthrough command and arguments. All remaining tokens are joined and executed inside the selected SDK container with `bash -lc`; if omitted, sima-cli opens an interactive login shell. (accepts zero or more values) |

## Full Help

```text
Usage: sima-cli palette sdk [OPTIONS] [CMD]...

  Launch the Neat SDK tool environment.

  If CMD is provided, all remaining tokens are executed inside the matching
  running container with bash -lc. If CMD is omitted, sima-cli opens an
  interactive login shell.

  If no matching Neat SDK container is running, one stopped Neat SDK container
  is started and the command is retried. When several stopped containers
  match, sima-cli prompts you to select one before starting it.

  Examples:
      sima-cli sdk neat
      sima-cli sdk neat python --version
      sima-cli sdk neat "python app.py --config config.json"

Options:
  --help  Show this message and exit.
```
