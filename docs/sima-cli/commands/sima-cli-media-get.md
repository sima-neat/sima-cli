# `sima-cli media get`

Download catalog video ID and check its SHA-256.

Parent command: [`sima-cli media`](./sima-cli-media.md)

## Usage

```bash
sima-cli media get [OPTIONS] ID
```

## Options

| Name | Description |
| --- | --- |
| `--profile` | Resolution and frame rate, as `media list` shows them. (default: 1080p30) |
| `--codec` | Codec: h264, hevc or mjpeg. (default: h264) |
| `-o, --output` | File to write, or a folder for <ID>_<PROFILE>_<CODEC>.<ext>. Default: that name in the current folder. |
| `--index-url` | Catalog index to read instead of https://artifacts.neat.sima.ai/media-assets/index.json (also SIMA_MEDIA_INDEX_URL). |
| `--json` | Print a machine-readable result. |

## Arguments

| Name | Description |
| --- | --- |
| `ID` | (required) |

## Full Help

```text
Usage: sima-cli media get [OPTIONS] ID

  Download catalog video ID and check its SHA-256.

  A file already at the destination with the same SHA-256 is kept and not
  downloaded again. A different file there is never replaced.

Options:
  --profile TEXT     Resolution and frame rate, as `media list` shows them.
                     [default: 1080p30]
  --codec TEXT       Codec: h264, hevc or mjpeg.  [default: h264]
  -o, --output PATH  File to write, or a folder for
                     <ID>_<PROFILE>_<CODEC>.<ext>. Default: that name in the
                     current folder.
  --index-url URL    Catalog index to read instead of
                     https://artifacts.neat.sima.ai/media-assets/index.json
                     (also SIMA_MEDIA_INDEX_URL).
  --json             Print a machine-readable result.
  --help             Show this message and exit.
```
