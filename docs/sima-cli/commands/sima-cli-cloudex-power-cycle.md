# `sima-cli cloudex power-cycle`

Power-cycle your allocated DevKit and reconnect CloudEx.

Parent command: [`sima-cli cloudex`](./sima-cli-cloudex.md)

## Usage

```bash
sima-cli cloudex power-cycle [OPTIONS]
```

## Options

| Name | Description |
| --- | --- |
| `--session` | Session ID or unique prefix of the DevKit to power-cycle. |
| `--key-file` | Read the allocation key from a mode-0600 file. |
| `--key-stdin` | Read the allocation key from standard input (requires --yes). |
| `--yes` | Do not ask for confirmation; required without an interactive terminal. |
| `--no-reconnect` | Stop after the relay power event instead of reconnecting CloudEx. |
| `--abandon` | Discard a pending power-cycle record without sending anything. |

## Arguments

None.

## Full Help

```text
Usage: sima-cli cloudex power-cycle [OPTIONS]

  Power-cycle your allocated DevKit and reconnect CloudEx.

  A rerun resumes an interrupted power cycle without cycling again.

Options:
  --session TEXT   Session ID or unique prefix of the DevKit to power-cycle.
  --key-file FILE  Read the allocation key from a mode-0600 file.
  --key-stdin      Read the allocation key from standard input (requires
                   --yes).
  --yes            Do not ask for confirmation; required without an
                   interactive terminal.
  --no-reconnect   Stop after the relay power event instead of reconnecting
                   CloudEx.
  --abandon        Discard a pending power-cycle record without sending
                   anything.
  --help           Show this message and exit.
```
