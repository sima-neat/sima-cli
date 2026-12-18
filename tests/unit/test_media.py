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


# ---------- index fetch and catalog edge cases ----------

class RaisingSession(FakeSession):
    def __init__(self, routes, failures):
        super().__init__(routes)
        self.failures = failures

    def get(self, url, **kwargs):
        if url in self.failures:
            self.requested.append(url)
            raise self.failures[url]
        return super().get(url, **kwargs)


def test_new_session_retries_get_and_names_sima_cli():
    session = catalog.new_session()
    try:
        assert session.headers["User-Agent"].endswith(" media")
        from sima_cli.utils.tls import TLSPolicyAdapter
        assert isinstance(session.get_adapter("https://artifacts.neat.sima.ai/"), TLSPolicyAdapter)
        retries = session.get_adapter("https://artifacts.neat.sima.ai/").max_retries
        assert retries.total == 3
        assert 503 in retries.status_forcelist
        assert session.get_adapter("http://example.test/").max_retries.total == 3
    finally:
        session.close()


def test_list_reports_a_network_error_as_json():
    import requests
    session = RaisingSession({}, {INDEX_URL: requests.ConnectionError("refused")})
    result = _invoke(["list", "--json"], session)
    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "network_error"
    assert "refused" in error["message"]


@pytest.mark.parametrize("response, code", [
    (FakeResponse(body=b"<html>"), "invalid_index"),
    (FakeResponse(payload=["not", "an", "object"]), "invalid_index"),
    (FakeResponse(payload={"schema": INDEX_SCHEMA, "sources": []}), "invalid_index"),
    (FakeResponse(payload={"sources": [], "assets": []}), "unsupported_schema"),
])
def test_list_refuses_a_bad_index(response, code):
    result = _invoke(["list", "--json"], FakeSession({INDEX_URL: response}))
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == code


def test_list_says_when_the_catalog_has_no_videos():
    index = {"schema": INDEX_SCHEMA, "sources": [], "assets": []}
    result = _invoke(["list"], FakeSession({INDEX_URL: index}))
    assert result.exit_code == 0, result.output
    assert "The media catalog has no videos." in result.stdout


def test_list_with_an_invalid_index_url_option_fails_without_a_request():
    session = FakeSession(_routes())
    with patch("sima_cli.cli.check_for_update", return_value=False), \
            patch("sima_cli.media.commands.new_session", return_value=session):
        result = CliRunner().invoke(main, ["media", "list", "--index-url", "ftp://x/index.json"])
    assert result.exit_code == 1
    assert "must be an HTTP(S) URL" in result.output
    assert session.requested == []


def test_summary_skips_malformed_entries_and_tolerates_odd_numbers():
    index = _index()
    index["sources"] += ["not a dict", {"title": "no id"}]
    index["assets"] += [
        "not a dict",
        {"source_id": "parking", "codec": "hevc"},
        {"source_id": "parking", "profile": "odd", "codec": "h264", "height": "tall", "fps": None},
    ]
    sources = summarize_sources(index)
    assert [source["id"] for source in sources] == ["sj_highway", "parking"]
    assert sources[1]["profiles"] == ["480p30", "odd"]
    assert sources[1]["codecs"] == ["h264", "hevc"]


def test_a_source_with_no_files_reports_no_profiles():
    index = _index()
    index["sources"].append({"id": "empty", "title": "Empty"})
    with pytest.raises(MediaCatalogError) as error:
        select_asset(index, "empty", "1080p30", "h264")
    assert error.value.code == "unavailable_variant"
    assert "Profiles: none. Codecs: none." in str(error.value)


def test_unknown_profile_message_has_no_per_profile_codecs():
    with pytest.raises(MediaCatalogError) as error:
        select_asset(_index(), "sj_highway", "4kp30", "h264")
    assert "Codecs in" not in str(error.value)
    assert error.value.details["codecs_for_profile"] == []


def test_unknown_codec_through_the_cli_lists_codecs():
    result = _invoke(["get", "sj_highway", "--codec", "av1"], FakeSession(_routes()))
    assert result.exit_code == 1
    assert "sj_highway has no 1080p30 av1 file" in result.output
    assert "Codecs in 1080p30: h264" in result.output


def test_unknown_id_as_json_lists_ids():
    result = _invoke(["get", "nope", "--json"], FakeSession(_routes()))
    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "unknown_media"
    assert error["available_ids"] == ["parking", "sj_highway"]


def test_default_filename_falls_back_to_the_path_suffix_and_sanitizes():
    asset = {"source_id": "a b/c", "profile": "720p30", "codec": "h264", "path": "x/y/z.mkv"}
    assert default_filename(asset) == "a_b_c_720p30_h264.mkv"
    assert default_filename({"source_id": "a", "profile": "p", "codec": "c", "path": "x/noext"}) == "a_p_c.bin"


def test_output_with_a_trailing_separator_creates_the_folder(tmp_path):
    result = _invoke(["get", "sj_highway", "-o", str(tmp_path / "new") + "/"], FakeSession(_routes()))
    assert result.exit_code == 0, result.output
    assert (tmp_path / "new" / "sj_highway_1080p30_h264.mp4").read_bytes() == HIGHWAY_1080_H264


def test_output_expands_the_home_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert resolve_destination("~/v.mp4", "a.mp4") == tmp_path / "v.mp4"


def test_get_uses_the_index_url_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMA_MEDIA_INDEX_URL", INDEX_URL)
    session = FakeSession(_routes())
    with patch("sima_cli.cli.check_for_update", return_value=False), \
            patch("sima_cli.media.commands.new_session", return_value=session):
        result = CliRunner().invoke(main, ["media", "get", "sj_highway", "-o", str(tmp_path / "v.mp4")])
    assert result.exit_code == 0, result.output
    assert session.requested[0] == INDEX_URL


def test_the_index_url_option_wins_over_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMA_MEDIA_INDEX_URL", "https://env.example/index.json")
    session = FakeSession(_routes())
    result = _invoke(["get", "sj_highway", "-o", str(tmp_path / "v.mp4")], session)
    assert result.exit_code == 0, result.output
    assert session.requested[0] == INDEX_URL


def test_get_text_says_when_the_file_is_already_there(tmp_path):
    target = tmp_path / "video.mp4"
    target.write_bytes(HIGHWAY_1080_H264)
    result = _invoke(["get", "sj_highway", "-o", str(target)], FakeSession(_routes()))
    assert result.exit_code == 0, result.output
    assert "already this file" in result.stdout


def test_a_different_file_as_json_reports_file_exists(tmp_path):
    target = tmp_path / "video.mp4"
    target.write_bytes(b"mine")
    result = _invoke(["get", "sj_highway", "-o", str(target), "--json"], FakeSession(_routes()))
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "file_exists"
    assert target.read_bytes() == b"mine"


def test_a_short_download_fails_the_size_check(tmp_path):
    result = _invoke(["get", "sj_highway", "-o", str(tmp_path / "v.mp4"), "--json"],
                     FakeSession(_routes(**{"sj_highway/1080p30/1080p30_h264.mp4": b"short"})))
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "checksum_mismatch"
    assert list(tmp_path.iterdir()) == []


# ---------- download_asset directly ----------

def _highway():
    return select_asset(_index(), "sj_highway", "1080p30", "h264")


FILE_URL = "https://media.example/catalog/sj_highway/1080p30/1080p30_h264.mp4"


@pytest.mark.parametrize("change", [
    {"bytes": None}, {"bytes": True}, {"bytes": -1}, {"sha256": "abc"}, {"sha256": None},
])
def test_an_entry_without_a_valid_size_or_sha_is_refused(tmp_path, change):
    with pytest.raises(MediaCatalogError) as error:
        catalog.download_asset(FILE_URL, dict(_highway(), **change), tmp_path / "v.mp4", FakeSession({}))
    assert error.value.code == "invalid_index"


def test_a_folder_at_the_destination_is_refused(tmp_path):
    with pytest.raises(MediaCatalogError) as error:
        catalog.download_asset(FILE_URL, _highway(), tmp_path, FakeSession({}))
    assert error.value.code == "file_exists"


def test_a_network_error_during_the_download_is_reported(tmp_path):
    import requests
    session = RaisingSession({}, {FILE_URL: requests.ConnectionError("reset")})
    with pytest.raises(MediaCatalogError) as error:
        catalog.download_asset(FILE_URL, _highway(), tmp_path / "v.mp4", session, show_progress=False)
    assert error.value.code == "network_error"
    assert not (tmp_path / "v.mp4").exists()


def test_an_unwritable_destination_is_a_filesystem_error(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_bytes(b"")
    with pytest.raises(MediaCatalogError) as error:
        catalog.download_asset(FILE_URL, _highway(), blocker / "sub" / "v.mp4",
                               FakeSession({FILE_URL: HIGHWAY_1080_H264}), show_progress=False)
    assert error.value.code == "filesystem_error"


def test_a_refused_parallel_download_is_an_http_error(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "PARALLEL_MIN_SIZE", 1)

    def refuse(*args, **kwargs):
        raise PermissionError("expired")

    monkeypatch.setattr(catalog, "download_parallel", refuse)
    with pytest.raises(MediaCatalogError) as error:
        catalog.download_asset(FILE_URL, _highway(), tmp_path / "v.mp4", FakeSession({}))
    assert error.value.code == "http_error"


def test_a_parallel_sha_mismatch_is_a_checksum_error(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "PARALLEL_MIN_SIZE", 1)

    def mismatch(*args, **kwargs):
        raise ValueError("Downloaded artifact SHA-256 mismatch")

    monkeypatch.setattr(catalog, "download_parallel", mismatch)
    with pytest.raises(MediaCatalogError) as error:
        catalog.download_asset(FILE_URL, _highway(), tmp_path / "v.mp4", FakeSession({}))
    assert error.value.code == "checksum_mismatch"


def test_sha256_file_hashes_the_whole_file(tmp_path):
    target = tmp_path / "f"
    target.write_bytes(HIGHWAY_720_HEVC)
    assert catalog.sha256_file(target) == hashlib.sha256(HIGHWAY_720_HEVC).hexdigest()


def test_media_is_a_quiet_stdout_group():
    from sima_cli import cli
    assert "media" in cli.QUIET_STDOUT_SUBCOMMANDS
    assert "media" in cli.main.commands
