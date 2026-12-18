# `sima-cli media`

List and download videos from the public Insight media catalog.

Parent command: [`sima-cli`](./sima-cli.md)

## Usage

```bash
sima-cli media [OPTIONS] COMMAND [ARGS]...
```

## Options

None.

## Arguments

None.

## Subcommands

- [`sima-cli media get`](./sima-cli-media-get.md): Download catalog video ID and check its SHA-256.
- [`sima-cli media list`](./sima-cli-media-list.md): List catalog videos: id, title, and the profiles and codecs each is available in.

## Full Help

```text
Usage: sima-cli media [OPTIONS] COMMAND [ARGS]...

  List and download videos from the public Insight media catalog.

  Insight reads the same catalog, so the ids match its media catalog. No sign-
  in and no running Insight are needed.

  Examples:
    sima-cli media list
    sima-cli media list --json
    sima-cli media get sj_highway
    sima-cli media get sj_highway --profile 720p30 --codec hevc -o ./video.mp4

Options:
  --help  Show this message and exit.

Commands:
  get   Download catalog video ID and check its SHA-256.
  list  List catalog videos: id, title, and the profiles and codecs each...
```
