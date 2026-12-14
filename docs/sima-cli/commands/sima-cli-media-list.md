# `sima-cli media list`

List catalog videos: id, title, and the profiles and codecs each is available in.

Parent command: [`sima-cli media`](./sima-cli-media.md)

## Usage

```bash
sima-cli media list [OPTIONS]
```

## Options

| Name | Description |
| --- | --- |
| `--index-url` | Catalog index to read instead of https://artifacts.neat.sima.ai/media-assets/index.json (also SIMA_MEDIA_INDEX_URL). |
| `--json` | Print machine-readable JSON. |

## Arguments

None.

## Full Help

```text
Usage: sima-cli media list [OPTIONS]

  List catalog videos: id, title, and the profiles and codecs each is
  available in.

Options:
  --index-url URL  Catalog index to read instead of
                   https://artifacts.neat.sima.ai/media-assets/index.json
                   (also SIMA_MEDIA_INDEX_URL).
  --json           Print machine-readable JSON.
  --help           Show this message and exit.
```
