"""Find the troot_blob.be to program: a user file, or the one in a release."""
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import click

from sima_cli.update.spi_flash.errors import SpiFlashError
from sima_cli.update.spi_flash.programmer import MAX_ADDRESSABLE_BYTES, format_size

TROOT_BLOB_NAME = "troot_blob.be"
BOARD = "modalix"
SWTYPE = "elxr"
FLAVOR = "headless"


@dataclass(frozen=True)
class TrootImage:
    data: bytes
    path: str
    sha256: str
    origin: str                      # for the summary line "Image"
    archive: Optional[str] = None    # release archive the blob came from
    user_supplied: bool = False

    @property
    def size(self) -> int:
        return len(self.data)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_user_file(path: str) -> TrootImage:
    """Read a user-supplied blob, checking it is a real, non-empty file that fits."""
    if not path.strip():
        raise SpiFlashError(
            "--troot_file was given an empty path.",
            "Give the path to the troot_blob.be file. An unset shell variable gives an empty path.",
        )
    target = Path(path).expanduser()
    if not target.exists():
        raise SpiFlashError(f"--troot_file {path}: the file does not exist.", "Check the path and run this command again.")
    if not target.is_file():
        raise SpiFlashError(f"--troot_file {path}: not a regular file.", "Give the path to the troot_blob.be file itself.")
    try:
        data = target.read_bytes()
    except OSError as error:
        raise SpiFlashError(
            f"--troot_file {path}: the file cannot be read ({error.strerror or error}).",
            "Check the file's permissions and run this command again.",
        ) from error
    if not data:
        raise SpiFlashError(f"--troot_file {path}: the file is empty.", "Give a complete troot_blob.be file.")
    if len(data) > MAX_ADDRESSABLE_BYTES:
        raise SpiFlashError(
            f"--troot_file {path}: the file ({len(data):,} bytes) is larger than the largest SPI flash "
            f"this programmer can address ({format_size(MAX_ADDRESSABLE_BYTES)}).",
            "Check that this is a tRoot image (troot_blob.be).",
        )
    resolved = str(target.resolve())
    return TrootImage(data=data, path=resolved, sha256=_digest(data), origin=resolved, user_supplied=True)


def _is_url(value: str) -> bool:
    return bool(re.match(r"^https?://", value or ""))


def _download_failure(reference: str, internal: bool, error: BaseException) -> SpiFlashError:
    reason = str(error).strip() if not isinstance(error, SystemExit) else ""
    reason = re.sub(r"^[❌⚠️ ]+", "", reason).strip()
    login = "sima-cli -i login" if internal else "sima-cli login"
    hint = [f"Check your network connection and that you are logged in (`{login}`), then run this command again."]
    if internal:
        hint.append("Internal builds also need the VPN or the corporate network.")
    message = f"Could not download the tRoot image for release '{reference}'"
    return SpiFlashError(message + (f": {reason}" if reason else "."), hint)


def _relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def fetch_release_image(version_or_url: Optional[str], *, internal: bool,
                        allow_daily_fallback: bool = False, prepare=None) -> TrootImage:
    """Download the minimal netboot archive of a release and take troot_blob.be from it.

    Uses the same resolver and managed cache as ``bootimg --netboot``, without
    the eMMC image. ``prepare`` is injectable for tests.
    """
    if version_or_url and not _is_url(version_or_url) and os.path.exists(version_or_url):
        raise click.UsageError(
            f"'{version_or_url}' is a local file. Use --troot_file to program a local troot_blob.be."
        )
    if prepare is None:
        from sima_cli.update.netboot import _prepare_downloaded_netboot_assets as prepare
    from sima_cli.utils.tag import resolve_version

    if _is_url(version_or_url or ""):
        reference = version_or_url
    else:
        try:
            reference = resolve_version(version_or_url, internal=internal)
        except click.ClickException as error:
            raise _download_failure(version_or_url or "ga", internal, error) from error

    try:
        assets = prepare(
            reference, BOARD, SWTYPE, internal, FLAVOR,
            allow_daily_fallback=allow_daily_fallback, include_emmc=False,
        )
    except (click.Abort, KeyboardInterrupt):
        raise
    except (Exception, SystemExit) as error:
        # Legacy download helpers print their own error and raise SystemExit;
        # some even exit with status 0. None of that may look like success here.
        raise _download_failure(reference, internal, error) from error

    version = assets.version or reference
    if _is_url(version) and not _is_url(reference):
        # Public releases resolve to the archive URL; name the release the user asked for.
        version = reference
    archive = assets.source_archive or "the release archive"
    content = Path(assets.cache_dir) / "content"
    label = f"release {version} ({BOARD}, {SWTYPE})"
    selected = getattr(assets, "troot_image_path", None)
    if getattr(assets, "troot_explicit", False) and selected and Path(selected).is_file():
        # A complete internal set downloads its troot_blob.be on its own; its
        # minimal archive may carry a different copy, which is not the one to use.
        # Anything else is taken from the archive and must be unambiguous below.
        path = Path(selected)
        data = path.read_bytes()
        digest = _digest(data)
        ignored = [
            other for other in sorted(content.rglob(TROOT_BLOB_NAME))
            if other.is_file() and other.resolve() != path.resolve() and _digest(other.read_bytes()) != digest
        ]
        if ignored:
            names = ", ".join(_relative(other, content) for other in ignored)
            click.echo(f"ℹ️  Using {_relative(path, content)}; ignoring the archive's other "
                       f"{TROOT_BLOB_NAME}: {names}.")
    else:
        candidates = sorted(path for path in content.rglob(TROOT_BLOB_NAME) if path.is_file())
        if not candidates:
            raise SpiFlashError(
                f"Release {version} has no {TROOT_BLOB_NAME} in {archive}.",
                "Choose another release with -v, or give the file with --troot_file.",
            )
        blobs = {}
        for candidate in candidates:
            candidate_data = candidate.read_bytes()
            blobs.setdefault(_digest(candidate_data), (candidate, candidate_data))
        if len(blobs) > 1:
            names = ", ".join(_relative(candidate, content) for candidate in candidates)
            raise SpiFlashError(
                f"Release {version} has {len(candidates)} different {TROOT_BLOB_NAME} files in {archive}: {names}.",
                "sima-cli cannot tell which one to program. Give the right file with --troot_file.",
            )
        digest, (path, data) = next(iter(blobs.items()))
    if not data:
        raise SpiFlashError(f"The {TROOT_BLOB_NAME} in release {version} ({archive}) is empty.",
                            "Choose another release with -v, or give the file with --troot_file.")
    return TrootImage(data=data, path=str(path), sha256=digest, origin=f"{TROOT_BLOB_NAME} from {label}",
                      archive=archive)
