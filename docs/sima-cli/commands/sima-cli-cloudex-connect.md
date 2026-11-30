# `sima-cli cloudex connect`

Connect to a DevKit allocated to you; with no options, choose from your own.

Parent command: [`sima-cli cloudex`](./sima-cli-cloudex.md)

## Usage

```bash
sima-cli cloudex connect [OPTIONS]
```

## Options

| Name | Description |
| --- | --- |
| `--key-file` | Read the allocation key from a mode-0600 file. |
| `--key-stdin` | Read the allocation key from standard input for automation. |
| `--key-prompt` | Ask for an allocation key at a hidden prompt instead of listing your DevKits. |
| `--allocation` | Connect to an internal allocation ID without copying a key (requires -i). |
| `--environment` | Vulcan environment (requires -i). (default: production) |
| `--transport` | Troubleshooting only: force a connection path instead of trying direct first, then the relay. |
| `--attempts` | Troubleshooting only: the most direct attempts to make before the relay attempt. |
| `--verbose` | Print each sanitized connection stage for troubleshooting. |

## Arguments

None.

## Full Help

```text
Usage: sima-cli cloudex connect [OPTIONS]

  Connect to a DevKit allocated to you; with no options, choose from your own.

  With no key and no allocation, this signs in to the SiMa Developer Portal if
  needed, lists the DevKits already allocated to you, and connects to the one
  you pick. Its key is held in memory only. With -i the same choice is made
  over your internal Vulcan allocations.

Options:
  --key-file FILE                 Read the allocation key from a mode-0600
                                  file.
  --key-stdin                     Read the allocation key from standard input
                                  for automation.
  --key-prompt                    Ask for an allocation key at a hidden prompt
                                  instead of listing your DevKits.
  --allocation TEXT               Connect to an internal allocation ID without
                                  copying a key (requires -i).
  --environment [production|staging]
                                  Vulcan environment (requires -i).  [default:
                                  production]
  --verbose                       Print each sanitized connection stage for
                                  troubleshooting.
  --help                          Show this message and exit.
```
