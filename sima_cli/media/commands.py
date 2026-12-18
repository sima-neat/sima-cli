"""`sima-cli media`: list and download videos from the public Insight media catalog, without Insight."""

from __future__ import annotations

import json
from typing import Any, Dict, NoReturn, Optional

import click
from tabulate import tabulate

from .catalog import (
    DEFAULT_CODEC,
    DEFAULT_INDEX_URL,
    DEFAULT_PROFILE,
    INDEX_URL_ENV,
    MediaCatalogError,
    asset_url,
    default_filename,
    download_asset,
    load_index,
    new_session,
    resolve_destination,
    resolve_index_url,
    select_asset,
    summarize_sources,
)


def _echo_json(payload: Any) -> None:
    click.echo(json.dumps(payload, indent=2, sort_keys=True))


def _fail(exc: MediaCatalogError, json_output: bool) -> NoReturn:
    """Report a failure as JSON on stdout with --json, else as a Click error."""
    if json_output:
        _echo_json({"error": {"code": exc.code, "message": str(exc), **exc.details}})
        raise click.exceptions.Exit(1)
    raise click.ClickException(str(exc)) from exc


def _index_url_option(function):
    return click.option(
        "--index-url",
        default=None,
        metavar="URL",
        help=f"Catalog index to read instead of {DEFAULT_INDEX_URL} (also {INDEX_URL_ENV}).",
    )(function)


def _json_option(help_text: str):
    return click.option("--json", "json_output", is_flag=True, help=help_text)


MEDIA_HELP = (
    "List and download videos from the public Insight media catalog.\n\n"
    "Insight reads the same catalog, so the ids match its media catalog. No sign-in "
    "and no running Insight are needed.\n\n"
    "\b\n"
    "Examples:\n"
    "  sima-cli media list\n"
    "  sima-cli media list --json\n"
    "  sima-cli media get sj_highway\n"
    "  sima-cli media get sj_highway --profile 720p30 --codec hevc -o ./video.mp4"
)


def register_media_commands(main: click.Group) -> None:
    @main.group(name="media", help=MEDIA_HELP, short_help="List and download videos from the Insight media catalog.")
    def media() -> None:
        pass

    @media.command(name="list")
    @_index_url_option
    @_json_option("Print machine-readable JSON.")
    def list_command(index_url: Optional[str], json_output: bool) -> None:
        """List catalog videos: id, title, and the profiles and codecs each is available in."""
        try:
            url = resolve_index_url(index_url)
            with new_session() as session:
                index = load_index(url, session)
        except MediaCatalogError as exc:
            _fail(exc, json_output)
        sources = summarize_sources(index)
        if json_output:
            _echo_json({
                "index_url": url,
                "schema": index.get("schema"),
                "generated_at": index.get("generated_at"),
                "sources": sources,
            })
            return
        if not sources:
            click.echo("The media catalog has no videos.")
            return
        rows = [[s["id"], s["title"], ", ".join(s["profiles"]), ", ".join(s["codecs"])] for s in sources]
        click.echo(tabulate(rows, headers=["ID", "Title", "Profiles", "Codecs"], tablefmt="simple"))
        click.echo(f"\nDownload one with: sima-cli media get <ID> [--profile {DEFAULT_PROFILE}] [--codec {DEFAULT_CODEC}]")

    @media.command(name="get")
    @click.argument("media_id", metavar="ID")
    @click.option("--profile", default=DEFAULT_PROFILE, show_default=True,
                  help="Resolution and frame rate, as `media list` shows them.")
    @click.option("--codec", default=DEFAULT_CODEC, show_default=True, help="Codec: h264, hevc or mjpeg.")
    @click.option("-o", "--output", default=None, metavar="PATH",
                  help="File to write, or a folder for <ID>_<PROFILE>_<CODEC>.<ext>. Default: that name in the "
                       "current folder.")
    @_index_url_option
    @_json_option("Print a machine-readable result.")
    def get_command(media_id: str, profile: str, codec: str, output: Optional[str],
                    index_url: Optional[str], json_output: bool) -> None:
        """Download catalog video ID and check its SHA-256.

        A file already at the destination with the same SHA-256 is kept and not downloaded again.
        A different file there is never replaced.
        """
        try:
            url = resolve_index_url(index_url)
            with new_session() as session:
                index = load_index(url, session)
                asset = select_asset(index, media_id, profile, codec)
                file_url = asset_url(url, asset)
                destination = resolve_destination(output, default_filename(asset))
                downloaded = download_asset(file_url, asset, destination, session, show_progress=not json_output)
        except MediaCatalogError as exc:
            _fail(exc, json_output)
        result: Dict[str, Any] = {
            "id": media_id,
            "profile": profile,
            "codec": codec,
            "container": asset.get("container"),
            "width": asset.get("width"),
            "height": asset.get("height"),
            "fps": asset.get("fps"),
            "bytes": asset.get("bytes"),
            "sha256": asset.get("sha256"),
            "url": file_url,
            "path": str(destination.resolve()),
            "skipped": not downloaded,
        }
        if json_output:
            _echo_json(result)
        elif downloaded:
            click.echo(f"✅ Saved {media_id} {profile} {codec} to {result['path']} (SHA-256 checked).")
        else:
            click.echo(f"✅ {result['path']} is already this file (SHA-256 matches); not downloaded again.")
