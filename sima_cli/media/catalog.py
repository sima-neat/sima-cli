"""Read the public Insight media catalog and download its videos by source id.

The catalog is one public ``index.json`` (schema ``sima.neat.insight.media-assets.index.v1``)
whose ``assets`` name files relative to the folder that holds the index. Insight reads the same
index, so this module and Insight see the same videos.
"""

from __future__ import annotations

import hashlib
import os
import re
import urllib.parse
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from tqdm import tqdm
from urllib3.util.retry import Retry

from sima_cli.__version__ import __version__
from sima_cli.download.parallel import PARALLEL_MIN_SIZE, download_parallel
from sima_cli.utils import tls
from sima_cli.utils.streaming import DOWNLOAD_CHUNK_SIZE, write_stream

DEFAULT_INDEX_URL = "https://artifacts.neat.sima.ai/media-assets/index.json"
INDEX_URL_ENV = "SIMA_MEDIA_INDEX_URL"
INDEX_SCHEMA = "sima.neat.insight.media-assets.index.v1"
DEFAULT_PROFILE = "1080p30"
DEFAULT_CODEC = "h264"
TIMEOUT = 30
TRANSIENT_STATUS_CODES = (429, 502, 503, 504)
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")
_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")


class MediaCatalogError(RuntimeError):
    """A media catalog failure with a stable, machine-readable ``code``."""

    def __init__(self, message: str, code: str = "catalog_error", details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def resolve_index_url(override: Optional[str] = None) -> str:
    """The index URL from ``--index-url``, then ``SIMA_MEDIA_INDEX_URL``, then the public catalog."""
    value = (override or os.environ.get(INDEX_URL_ENV) or DEFAULT_INDEX_URL).strip()
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise MediaCatalogError(f"Media catalog index URL must be an HTTP(S) URL: {value}", code="invalid_index_url")
    return value


def new_session() -> requests.Session:
    session = requests.Session()
    retries = Retry(
        total=3,
        connect=3,
        read=3,
        status=3,
        backoff_factor=0.5,
        status_forcelist=TRANSIENT_STATUS_CODES,
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    session.mount("http://", HTTPAdapter(max_retries=retries))
    tls.apply_policy(session, tls.TLSPolicyAdapter(max_retries=retries))
    session.headers.update({"User-Agent": f"sima-cli/{__version__} media"})
    return session


def load_index(index_url: str, session: requests.Session) -> Dict[str, Any]:
    """Fetch and check the catalog index."""
    try:
        response = session.get(index_url, timeout=TIMEOUT, headers={"Accept": "application/json"})
    except requests.RequestException as exc:
        raise MediaCatalogError(f"Could not reach the media catalog at {index_url}: {exc}", code="network_error") from exc
    with response:
        if response.status_code >= 400:
            raise MediaCatalogError(
                f"The media catalog at {index_url} returned HTTP {response.status_code}.", code="http_error"
            )
        try:
            index = response.json()
        except ValueError as exc:
            raise MediaCatalogError(f"The media catalog at {index_url} is not valid JSON.", code="invalid_index") from exc
    if not isinstance(index, dict):
        raise MediaCatalogError(f"The media catalog at {index_url} is not a JSON object.", code="invalid_index")
    schema = index.get("schema")
    if schema != INDEX_SCHEMA:
        raise MediaCatalogError(
            f"The media catalog at {index_url} has schema {schema!r}; this sima-cli reads {INDEX_SCHEMA!r}.",
            code="unsupported_schema",
        )
    if not isinstance(index.get("sources"), list) or not isinstance(index.get("assets"), list):
        raise MediaCatalogError(
            f"The media catalog at {index_url} has no sources or assets list.", code="invalid_index"
        )
    return index


def _assets(index: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [asset for asset in index.get("assets", []) if isinstance(asset, dict)]


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _ordered_profiles(assets: List[Dict[str, Any]]) -> List[str]:
    """Profiles from the highest resolution and frame rate to the lowest."""
    rank: Dict[str, Tuple[float, float]] = {}
    for asset in assets:
        profile = asset.get("profile")
        if profile:
            key = (_number(asset.get("height")), _number(asset.get("fps")))
            rank[profile] = max(rank.get(profile, key), key)
    return sorted(rank, key=lambda profile: (rank[profile][0], rank[profile][1], profile), reverse=True)


def _ordered_codecs(assets: List[Dict[str, Any]]) -> List[str]:
    return sorted({str(asset["codec"]) for asset in assets if asset.get("codec")})


def _variant(asset: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("profile", "codec", "container", "width", "height", "fps", "duration", "bytes", "sha256", "path")
    return {key: asset.get(key) for key in keys}


def summarize_sources(index: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One entry per catalog source, with the profiles and codecs it is available in."""
    assets = _assets(index)
    summaries = []
    for source in index.get("sources", []):
        if not isinstance(source, dict) or not source.get("id"):
            continue
        own = [asset for asset in assets if asset.get("source_id") == source["id"]]
        summaries.append({
            "id": source["id"],
            "title": source.get("title") or "",
            "description": source.get("description") or "",
            "profiles": _ordered_profiles(own),
            "codecs": _ordered_codecs(own),
            "variants": [_variant(asset) for asset in own],
        })
    return summaries


def select_asset(index: Dict[str, Any], source_id: str, profile: str, codec: str) -> Dict[str, Any]:
    """The asset of ``source_id`` in ``profile`` and ``codec``, or an error naming what exists."""
    assets = _assets(index)
    own = [asset for asset in assets if asset.get("source_id") == source_id]
    known = {source.get("id") for source in index.get("sources", []) if isinstance(source, dict)}
    if not own and source_id not in known:
        ids = sorted(str(item) for item in known if item)
        raise MediaCatalogError(
            f"No video with id {source_id!r} in the media catalog. Available ids: {', '.join(ids) or 'none'}. "
            "Run `sima-cli media list` to see them.",
            code="unknown_media",
            details={"available_ids": ids},
        )
    for asset in own:
        if asset.get("profile") == profile and asset.get("codec") == codec:
            return asset
    profiles = _ordered_profiles(own)
    codecs = _ordered_codecs(own)
    codecs_for_profile = _ordered_codecs([asset for asset in own if asset.get("profile") == profile])
    message = (
        f"{source_id} has no {profile} {codec} file. "
        f"Profiles: {', '.join(profiles) or 'none'}. Codecs: {', '.join(codecs) or 'none'}."
    )
    if codecs_for_profile:
        message += f" Codecs in {profile}: {', '.join(codecs_for_profile)}."
    raise MediaCatalogError(
        message,
        code="unavailable_variant",
        details={"available_profiles": profiles, "available_codecs": codecs,
                 "codecs_for_profile": codecs_for_profile},
    )


def asset_url(index_url: str, asset: Dict[str, Any]) -> str:
    """The file URL: the asset ``path`` relative to the folder that holds the index."""
    path = asset.get("path")
    parts = PurePosixPath(path).parts if isinstance(path, str) else ()
    if not parts or PurePosixPath(path).is_absolute() or ".." in parts or "://" in path:
        raise MediaCatalogError(f"The catalog entry has an unusable path: {path!r}", code="invalid_index")
    return urllib.parse.urljoin(index_url, urllib.parse.quote(path))


def default_filename(asset: Dict[str, Any]) -> str:
    """``<id>_<profile>_<codec>.<container>``, for example ``sj_highway_1080p30_h264.mp4``."""
    container = asset.get("container") or PurePosixPath(str(asset.get("path", ""))).suffix.lstrip(".") or "bin"
    stem = f"{asset.get('source_id')}_{asset.get('profile')}_{asset.get('codec')}"
    return _UNSAFE_FILENAME.sub("_", f"{stem}.{container}")


def resolve_destination(output: Optional[str], filename: str) -> Path:
    """No ``-o``: the current folder. An existing folder or a path ending in a separator: a file in it.
    Anything else: the file path itself."""
    if not output:
        return Path.cwd() / filename
    path = Path(output).expanduser()
    if output.endswith(("/", os.sep)) or path.is_dir():
        return path / filename
    return path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(DOWNLOAD_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _expected(asset: Dict[str, Any]) -> Tuple[int, str]:
    size = asset.get("bytes")
    sha = asset.get("sha256")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0 or not isinstance(sha, str) or not _SHA256.fullmatch(sha):
        raise MediaCatalogError("The catalog entry has no valid size and SHA-256.", code="invalid_index")
    return size, sha.lower()


def download_asset(url: str, asset: Dict[str, Any], destination: Path,
                   session: requests.Session, show_progress: bool = True) -> bool:
    """Download ``asset`` to ``destination`` and check its SHA-256.

    Returns False when the destination already holds the same file. A different file already at
    the destination is never replaced.
    """
    size, sha = _expected(asset)
    if destination.is_dir():
        raise MediaCatalogError(f"{destination} is a folder.", code="file_exists")
    if destination.exists():
        if sha256_file(destination) == sha:
            return False
        raise MediaCatalogError(
            f"{destination} already exists and is not this catalog file (SHA-256 differs). "
            "It was not replaced; remove it or choose another path with -o.",
            code="file_exists",
        )
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if size >= PARALLEL_MIN_SIZE and _download_parallel(url, destination, size, sha, session):
            return True
        _download_sequential(url, destination, size, sha, session, show_progress)
    except MediaCatalogError:
        raise
    except ValueError as exc:
        raise MediaCatalogError(f"Download of {url} failed its check: {exc}.", code="checksum_mismatch") from exc
    except requests.RequestException as exc:
        raise MediaCatalogError(f"Download of {url} failed: {exc}", code="network_error") from exc
    except OSError as exc:
        raise MediaCatalogError(f"Could not write {destination}: {exc}", code="filesystem_error") from exc
    return True


def _download_parallel(url: str, destination: Path, size: int, sha: str, session: requests.Session) -> bool:
    try:
        return download_parallel(url, destination, size, expected_sha=sha, session=session, timeout=TIMEOUT)
    except PermissionError as exc:
        raise MediaCatalogError(f"The media catalog refused {url}.", code="http_error") from exc


def _download_sequential(url: str, destination: Path, size: int, sha: str,
                         session: requests.Session, show_progress: bool) -> None:
    with session.get(url, stream=True, timeout=TIMEOUT, headers={"Accept-Encoding": "identity"}) as response:
        if response.status_code >= 400:
            raise MediaCatalogError(f"The media catalog returned HTTP {response.status_code} for {url}.",
                                    code="http_error")
        with tqdm(desc=f"⬇️  Downloading {destination.name}", total=size, unit="B", unit_scale=True,
                  unit_divisor=1024, disable=not show_progress) as bar:
            def chunks():
                for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_SIZE):
                    bar.update(len(chunk))
                    yield chunk

            write_stream(chunks(), destination, expected_size=size, expected_sha=sha)
