"""`sima-cli media`: the catalog index and the downloads are served by a fake session, never the network."""

import hashlib
import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from sima_cli.cli import main
from sima_cli.media import catalog
from sima_cli.media.catalog import (
    DEFAULT_INDEX_URL,
    INDEX_SCHEMA,
    MediaCatalogError,
    asset_url,
    default_filename,
    resolve_destination,
    resolve_index_url,
    select_asset,
    summarize_sources,
)

INDEX_URL = "https://media.example/catalog/index.json"
HIGHWAY_1080_H264 = b"highway 1080p30 h264"
HIGHWAY_720_HEVC = b"highway 720p30 hevc"


def _asset(source_id, profile, codec, content, height, fps, container="mp4"):
    return {
        "source_id": source_id,
        "source_title": source_id.title(),
        "profile": profile,
        "codec": codec,
        "container": container,
        "path": f"{source_id}/{profile}/{profile}_{codec}.{container}",
        "bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "width": height * 16 // 9,
        "height": height,
        "fps": fps,
        "duration": "30.0",
    }


def _index():
    return {
        "schema": INDEX_SCHEMA,
        "generated_at": "2026-12-01T00:00:00Z",
        "sources": [
            {"id": "sj_highway", "title": "San Jose Highway", "description": "Highway traffic.",
             "file": "sj_highway.mp4", "url": "https://docs.example/sj_highway.mp4"},
            {"id": "parking", "title": "Parking", "description": "Cars.", "file": "parking.mp4",
             "url": "https://docs.example/parking.mp4"},
        ],
        "assets": [
            _asset("sj_highway", "720p30", "hevc", HIGHWAY_720_HEVC, 720, 30),
            _asset("sj_highway", "1080p30", "h264", HIGHWAY_1080_H264, 1080, 30),
            _asset("sj_highway", "1080p120", "h264", b"fast", 1080, 120),
            _asset("sj_highway", "720p30", "mjpeg", b"mjpeg", 720, 30, container="avi"),
            _asset("parking", "480p30", "h264", b"parking", 480, 30),
        ],
    }


class FakeResponse:
    def __init__(self, status_code=200, body=b"", payload=None):
        self.status_code = status_code
        self.body = body
        self.payload = payload

    def json(self):
        if self.payload is None:
            raise ValueError("not JSON")
        return self.payload

    def iter_content(self, chunk_size=1):
        for start in range(0, len(self.body), 4):
            yield self.body[start:start + 4]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.requested = []

    def get(self, url, **_kwargs):
        self.requested.append(url)
        route = self.routes.get(url)
        if route is None:
            return FakeResponse(404)
        if isinstance(route, FakeResponse):
            return route
        if isinstance(route, dict):
            return FakeResponse(payload=route)
        return FakeResponse(body=route)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _routes(index=None, **files):
    routes = {INDEX_URL: _index() if index is None else index}
    defaults = {
        "sj_highway/1080p30/1080p30_h264.mp4": HIGHWAY_1080_H264,
        "sj_highway/720p30/720p30_hevc.mp4": HIGHWAY_720_HEVC,
    }
    defaults.update(files)
    for path, body in defaults.items():
        routes["https://media.example/catalog/" + path] = body
    return routes


def _invoke(arguments, session):
    with patch("sima_cli.cli.check_for_update", return_value=False), \
            patch("sima_cli.media.commands.new_session", return_value=session):
        return CliRunner().invoke(main, ["media", *arguments, "--index-url", INDEX_URL])


# ---------- catalog ----------

def test_index_url_comes_from_option_then_environment_then_default(monkeypatch):
    monkeypatch.delenv("SIMA_MEDIA_INDEX_URL", raising=False)
    assert resolve_index_url() == DEFAULT_INDEX_URL
    monkeypatch.setenv("SIMA_MEDIA_INDEX_URL", "https://env.example/index.json")
    assert resolve_index_url() == "https://env.example/index.json"
    assert resolve_index_url("http://flag.example/index.json") == "http://flag.example/index.json"


def test_index_url_must_be_http():
    with pytest.raises(MediaCatalogError) as error:
        resolve_index_url("file:///tmp/index.json")
    assert error.value.code == "invalid_index_url"


def test_sources_list_profiles_by_resolution_and_their_codecs():
    sources = summarize_sources(_index())
    assert [source["id"] for source in sources] == ["sj_highway", "parking"]
    highway = sources[0]
    assert highway["title"] == "San Jose Highway"
    assert highway["profiles"] == ["1080p120", "1080p30", "720p30"]
    assert highway["codecs"] == ["h264", "hevc", "mjpeg"]
    assert len(highway["variants"]) == 4


def test_select_asset_by_id_profile_and_codec():
    asset = select_asset(_index(), "sj_highway", "720p30", "hevc")
    assert asset["path"] == "sj_highway/720p30/720p30_hevc.mp4"


def test_unknown_id_lists_available_ids():
    with pytest.raises(MediaCatalogError) as error:
        select_asset(_index(), "nope", "1080p30", "h264")
    assert error.value.code == "unknown_media"
    assert "parking, sj_highway" in str(error.value)


def test_missing_combination_lists_profiles_and_codecs():
    with pytest.raises(MediaCatalogError) as error:
        select_asset(_index(), "sj_highway", "1080p30", "hevc")
    message = str(error.value)
    assert error.value.code == "unavailable_variant"
    assert "Profiles: 1080p120, 1080p30, 720p30" in message
    assert "Codecs: h264, hevc, mjpeg" in message
    assert "Codecs in 1080p30: h264" in message


def test_file_url_is_relative_to_the_index_folder():
    asset = select_asset(_index(), "sj_highway", "1080p30", "h264")
    assert asset_url(INDEX_URL, asset) == "https://media.example/catalog/sj_highway/1080p30/1080p30_h264.mp4"


@pytest.mark.parametrize("path", ["../secret.mp4", "/abs.mp4", "https://evil.example/x.mp4", "", None])
def test_unusable_asset_paths_are_refused(path):
    with pytest.raises(MediaCatalogError):
        asset_url(INDEX_URL, {"path": path})


def test_default_filename_names_id_profile_and_codec():
    asset = select_asset(_index(), "sj_highway", "720p30", "mjpeg")
    assert default_filename(asset) == "sj_highway_720p30_mjpeg.avi"


def test_destination_is_a_file_or_a_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert resolve_destination(None, "a.mp4") == tmp_path / "a.mp4"
    assert resolve_destination(str(tmp_path), "a.mp4") == tmp_path / "a.mp4"
    assert resolve_destination("new/", "a.mp4").resolve() == tmp_path / "new" / "a.mp4"
    assert resolve_destination("video.mp4", "a.mp4").resolve() == tmp_path / "video.mp4"


# ---------- media list ----------

def test_list_prints_ids_titles_profiles_and_codecs():
    result = _invoke(["list"], FakeSession(_routes()))
    assert result.exit_code == 0, result.output
    assert "sj_highway" in result.stdout
    assert "San Jose Highway" in result.stdout
    assert "1080p120, 1080p30, 720p30" in result.stdout
    assert "h264, hevc, mjpeg" in result.stdout


def test_list_json_is_parseable_with_root_diagnostics_on_stderr():
    with patch("sima_cli.cli.check_for_update", side_effect=lambda *_: print("update diagnostic")), \
            patch("sima_cli.media.commands.new_session", return_value=FakeSession(_routes())):
        result = CliRunner().invoke(main, ["media", "list", "--json", "--index-url", INDEX_URL])
    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["index_url"] == INDEX_URL
    assert document["schema"] == INDEX_SCHEMA
    assert [source["id"] for source in document["sources"]] == ["sj_highway", "parking"]
    assert document["sources"][1]["profiles"] == ["480p30"]
    assert "Environment:" in result.stderr


def test_list_reads_the_index_url_from_the_environment(monkeypatch):
    monkeypatch.setenv("SIMA_MEDIA_INDEX_URL", INDEX_URL)
    session = FakeSession(_routes())
    with patch("sima_cli.cli.check_for_update", return_value=False), \
            patch("sima_cli.media.commands.new_session", return_value=session):
        result = CliRunner().invoke(main, ["media", "list"])
    assert result.exit_code == 0, result.output
    assert session.requested == [INDEX_URL]


def test_list_refuses_an_unknown_schema_as_json():
    index = dict(_index(), schema="something.else.v2")
    result = _invoke(["list", "--json"], FakeSession(_routes(index=index)))
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "unsupported_schema"


def test_list_reports_an_unreachable_index():
    result = _invoke(["list"], FakeSession({INDEX_URL: FakeResponse(503)}))
    assert result.exit_code == 1
    assert "HTTP 503" in result.output


# ---------- media get ----------

def test_get_downloads_the_default_profile_and_codec_into_the_current_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = _invoke(["get", "sj_highway"], FakeSession(_routes()))
    assert result.exit_code == 0, result.output
    assert (tmp_path / "sj_highway_1080p30_h264.mp4").read_bytes() == HIGHWAY_1080_H264
    assert "SHA-256 checked" in result.stdout


def test_get_with_profile_codec_and_output_file(tmp_path):
    target = tmp_path / "out" / "video.mp4"
    result = _invoke(["get", "sj_highway", "--profile", "720p30", "--codec", "hevc", "-o", str(target)],
                     FakeSession(_routes()))
    assert result.exit_code == 0, result.output
    assert target.read_bytes() == HIGHWAY_720_HEVC


def test_get_into_an_existing_folder_uses_the_default_name(tmp_path):
    result = _invoke(["get", "sj_highway", "-o", str(tmp_path)], FakeSession(_routes()))
    assert result.exit_code == 0, result.output
    assert (tmp_path / "sj_highway_1080p30_h264.mp4").is_file()


def test_get_json_reports_the_result(tmp_path):
    target = tmp_path / "video.mp4"
    result = _invoke(["get", "sj_highway", "-o", str(target), "--json"], FakeSession(_routes()))
    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["path"] == str(target.resolve())
    assert document["sha256"] == hashlib.sha256(HIGHWAY_1080_H264).hexdigest()
    assert document["url"] == "https://media.example/catalog/sj_highway/1080p30/1080p30_h264.mp4"
    assert document["skipped"] is False
    assert (document["profile"], document["codec"], document["height"]) == ("1080p30", "h264", 1080)


def test_get_skips_a_file_that_already_has_the_catalog_sha(tmp_path):
    target = tmp_path / "video.mp4"
    target.write_bytes(HIGHWAY_1080_H264)
    session = FakeSession(_routes())
    result = _invoke(["get", "sj_highway", "-o", str(target), "--json"], session)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["skipped"] is True
    assert session.requested == [INDEX_URL]


def test_get_never_replaces_a_different_file(tmp_path):
    target = tmp_path / "video.mp4"
    target.write_bytes(b"my own video")
    session = FakeSession(_routes())
    result = _invoke(["get", "sj_highway", "-o", str(target)], session)
    assert result.exit_code == 1
    assert "already exists" in result.output
    assert target.read_bytes() == b"my own video"
    assert session.requested == [INDEX_URL]


def test_get_fails_and_keeps_nothing_when_the_sha_does_not_match(tmp_path):
    target = tmp_path / "video.mp4"
    tampered = b"x" * len(HIGHWAY_1080_H264)
    result = _invoke(["get", "sj_highway", "-o", str(target), "--json"],
                     FakeSession(_routes(**{"sj_highway/1080p30/1080p30_h264.mp4": tampered})))
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "checksum_mismatch"
    assert list(tmp_path.iterdir()) == []


def test_get_missing_combination_as_json_lists_what_exists(tmp_path):
    result = _invoke(["get", "sj_highway", "--profile", "4kp30", "--json", "-o", str(tmp_path)],
                     FakeSession(_routes()))
    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "unavailable_variant"
    assert error["available_profiles"] == ["1080p120", "1080p30", "720p30"]
    assert error["available_codecs"] == ["h264", "hevc", "mjpeg"]
    assert list(tmp_path.iterdir()) == []


def test_get_unknown_id_fails_with_a_clear_message():
    result = _invoke(["get", "nope"], FakeSession(_routes()))
    assert result.exit_code == 1
    assert "No video with id 'nope'" in result.output


def test_get_reports_a_missing_file_on_the_server(tmp_path):
    routes = _routes()
    del routes["https://media.example/catalog/sj_highway/1080p30/1080p30_h264.mp4"]
    result = _invoke(["get", "sj_highway", "-o", str(tmp_path / "v.mp4")], FakeSession(routes))
    assert result.exit_code == 1
    assert "HTTP 404" in result.output


def test_large_files_use_the_parallel_downloader_with_the_catalog_sha(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "PARALLEL_MIN_SIZE", 1)
    calls = []

    def fake_parallel(url, destination, size, etag="", *, expected_sha="", session=None, timeout=30):
        calls.append((url, size, expected_sha))
        destination.write_bytes(HIGHWAY_1080_H264)
        return True

    monkeypatch.setattr(catalog, "download_parallel", fake_parallel)
    session = FakeSession(_routes())
    result = _invoke(["get", "sj_highway", "-o", str(tmp_path / "v.mp4")], session)
    assert result.exit_code == 0, result.output
    assert calls == [("https://media.example/catalog/sj_highway/1080p30/1080p30_h264.mp4",
                      len(HIGHWAY_1080_H264), hashlib.sha256(HIGHWAY_1080_H264).hexdigest())]
    assert session.requested == [INDEX_URL]


def test_large_files_fall_back_to_one_stream_without_range_support(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "PARALLEL_MIN_SIZE", 1)
    monkeypatch.setattr(catalog, "download_parallel", lambda *args, **kwargs: False)
    result = _invoke(["get", "sj_highway", "-o", str(tmp_path / "v.mp4")], FakeSession(_routes()))
    assert result.exit_code == 0, result.output
    assert (tmp_path / "v.mp4").read_bytes() == HIGHWAY_1080_H264


def test_media_help_is_listed_at_top_level():
    with patch("sima_cli.cli.check_for_update", return_value=False):
        result = CliRunner().invoke(main, ["--help"])
    assert "media" in result.output
