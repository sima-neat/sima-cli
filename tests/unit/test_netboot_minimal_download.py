"""include_emmc=False: the tRoot SPI path downloads only the minimal netboot archive."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sima_cli.update import netboot, netboot_artifacts, updater
from sima_cli.update.netboot_artifacts import NetbootImageSelection

MINIMAL = "https://af/soc-images/x/3.0.0_B9/artifacts/minimal/modalix-tftp-boot-minimal.tar.gz"
PALETTE = "https://af/soc-images/x/3.0.0_B9/artifacts/palette/elxr-palette-modalix-3.0.0-arm64.img.gz"
TROOT = "https://af/soc-images/x/3.0.0_B9/artifacts/minimal/troot_blob.be"


def test_internal_set_without_emmc_skips_palette_image():
    selection = NetbootImageSelection("3.0.0_B9", urls=(MINIMAL, PALETTE, TROOT))
    with patch.object(netboot_artifacts, "_download_set", return_value=["ok"]) as download:
        netboot_artifacts.download_selected_netboot_image(selection, "modalix", include_emmc=False)
        netboot_artifacts.download_selected_netboot_image(selection, "modalix")

    assert download.call_args_list[0].args[0] == [MINIMAL, TROOT]
    assert list(download.call_args_list[1].args[0]) == [MINIMAL, PALETTE, TROOT]


def test_legacy_internal_set_passes_flag_to_download():
    selection = NetbootImageSelection("2.1.3_B1", legacy=True)
    with patch.object(updater, "_download_image", return_value=["ok"]) as download:
        netboot_artifacts.download_selected_netboot_image(selection, "modalix", include_emmc=False)
    assert download.call_args.kwargs["include_emmc"] is False


def test_public_netboot_download_without_emmc_fetches_one_file(tmp_path):
    fetched = []

    def fake_download(url, dest, internal=False):
        fetched.append(url)
        path = Path(dest) / Path(url).name
        path.write_bytes(b"archive")
        return str(path)

    with patch.object(updater, "download_file_from_url", side_effect=fake_download), \
         patch.object(updater, "_extract_required_files", return_value=[str(tmp_path / "troot_blob.be")]):
        updater._download_image(MINIMAL, "modalix", False, "netboot", swtype="elxr",
                                destination_dir=str(tmp_path), include_emmc=False)

    assert fetched == [MINIMAL]


def test_prepared_assets_record_release_and_keep_existing_cache_keys(tmp_path):
    def fake_download(*_args, **kwargs):
        destination = Path(kwargs["destination_dir"])
        (destination / "troot_blob.be").write_bytes(b"blob")
        return [str(destination / "troot_blob.be")]

    with patch.object(netboot.tempfile, "gettempdir", return_value=str(tmp_path)), \
            patch.object(netboot, "resolve_image_reference", return_value="3.0.0"), \
            patch.object(netboot, "_resolve_firmware_url", return_value=MINIMAL + "?sig=1"), \
            patch.object(netboot, "download_image", side_effect=fake_download) as download:
        minimal = netboot._prepare_downloaded_netboot_assets(
            "3.0.0", "modalix", "elxr", False, "headless", include_emmc=False)
        full = netboot._prepare_downloaded_netboot_assets(
            "3.0.0", "modalix", "elxr", False, "headless")

    assert download.call_args_list[0].kwargs["include_emmc"] is False
    assert "include_emmc" not in download.call_args_list[1].kwargs
    assert minimal.cache_dir != full.cache_dir
    assert minimal.version == "3.0.0"
    assert minimal.source_archive == "modalix-tftp-boot-minimal.tar.gz"
    assert minimal.troot_image_path.endswith("troot_blob.be")
    assert minimal.troot_explicit is False   # public archive: the blob came from the archive


def test_cache_lock_waits_on_windows(tmp_path):
    calls = []

    def locking(_fd, mode, _length):
        calls.append(mode)
        if len(calls) < 3:
            raise OSError("deadlock avoided")   # LK_LOCK gives up after ~10 s

    fake_msvcrt = SimpleNamespace(LK_LOCK=2, locking=locking)
    with patch.dict(sys.modules, {"msvcrt": fake_msvcrt}), patch.object(netboot.os, "name", "nt"):
        with (tmp_path / "entry.lock").open("a+") as lock_file:
            netboot._lock_cache_exclusive(lock_file)
            lock_file.seek(0)
            assert lock_file.read() == "\0"

    assert calls == [2, 2, 2]


def test_classification_prefers_the_top_level_troot_blob(tmp_path):
    # "modalix/troot_blob.be" sorts before "troot_blob.be"; the top-level blob is the
    # one a complete internal set downloads explicitly (sima-cli#509 review).
    from sima_cli.update.netboot import _classify_prepared_assets

    content = tmp_path / "content"
    (content / "modalix").mkdir(parents=True)
    (content / "modalix" / "troot_blob.be").write_bytes(b"archive")
    (content / "troot_blob.be").write_bytes(b"selected")
    assets = _classify_prepared_assets(tmp_path, "modalix", "elxr", require_emmc=False)
    assert assets.troot_image_path == str(content / "troot_blob.be")


def test_internal_set_marks_its_separately_downloaded_troot_blob_explicit(tmp_path):
    from sima_cli.update import netboot_artifacts

    base = "https://artifacts.example/soc-images/modalix/3.0.0_B1/artifacts/"
    selection = netboot_artifacts.NetbootImageSelection(
        "3.0.0_B1", urls=(base + "minimal/modalix-tftp-boot-minimal.tar.gz",
                          base + "palette/modalix.img.gz", base + "minimal/troot_blob.be"))

    def fake_download(_selection, _board, _flavor, **kwargs):
        destination = Path(kwargs["destination_dir"])
        (destination / "troot_blob.be").write_bytes(b"selected")
        (destination / "modalix").mkdir()
        (destination / "modalix" / "troot_blob.be").write_bytes(b"archive")
        return [str(destination / "modalix" / "Image"), str(destination / "troot_blob.be")]

    with patch.object(netboot.tempfile, "gettempdir", return_value=str(tmp_path)), \
            patch.object(netboot_artifacts, "resolve_netboot_image_selection", return_value=selection) as resolve, \
            patch.object(netboot_artifacts, "download_selected_netboot_image", side_effect=fake_download):
        assets = netboot._prepare_downloaded_netboot_assets(
            "3.0.0_B1", "modalix", "elxr", True, "headless", include_emmc=False)

    assert assets.troot_explicit is True
    assert resolve.call_args.kwargs["include_emmc"] is False
    assert Path(assets.troot_image_path).read_bytes() == b"selected"
