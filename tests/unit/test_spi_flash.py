"""`sima-cli update --spi-flash` (sima-cli#507) against a simulated Aardvark and flash."""
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from sima_cli.cli import main
from sima_cli.update.spi_flash import aardvark, command, image, prereqs, programmer
from sima_cli.update.spi_flash.errors import FlashIncompleteError, SpiFlashError
from sima_cli.update.spi_flash.host import HostInfo, check_host
from tests.unit.spi_flash_fakes import FakeAardvarkApi, SimulatedFlash

LINUX = HostInfo("Linux", "x86_64", "Ubuntu 24.04 (x86_64)")
WINDOWS = HostInfo("Windows", "x86_64", "Windows 11 (x86_64)")
MAC_INTEL = HostInfo("Darwin", "x86_64", "macOS 14.6 (x86_64)")
MAC_ARM = HostInfo("Darwin", "arm64", "macOS 15.1 (arm64)")
SCL, SDA = FakeAardvarkApi.AA_GPIO_SCL, FakeAardvarkApi.AA_GPIO_SDA


def _open(api, port=0):
    transport = aardvark.AardvarkTransport(api, port, sleep=lambda _s: None)
    transport.open()
    transport.configure()
    return transport


def _program(api, data, **kwargs):
    transport = _open(api)
    kwargs.setdefault("sleep", lambda _s: None)
    return programmer.program_flash(transport, data, **kwargs)


def _image(size=3000):
    return bytes((index * 7 + 3) & 0xFF for index in range(size))


def _assert_board_released(api):
    # Mux back to the SoC (SDA high), then core out of reset (SCL low), then closed.
    assert api.gpio_log[-2:] == [SCL | SDA, SDA]
    assert not api.open_handles


# ---------------------------------------------------------------------------
# Programming sequence
# ---------------------------------------------------------------------------

def test_programs_and_verifies_like_the_comboboard_script():
    api = FakeAardvarkApi()
    data = _image(1000)

    result = _program(api, data)

    assert result.verified and result.attempts == 1
    assert bytes(api.flash.memory[:len(data)]) == data
    assert api.flash.erases == 1
    # Core into reset with mux normal, then mux to flash (FORCE_RECOVERY low).
    assert api.gpio_log[:2] == [SCL | SDA, SCL]
    _assert_board_released(api)
    assert str(result.jedec) == "EF 40 14"


def test_no_verify_skips_read_back():
    api = FakeAardvarkApi()
    api.flash.corrupt_offset = 10

    result = _program(api, _image(600), verify=False)

    assert not result.verified


def test_transient_spi_failure_is_retried_in_place():
    api = FakeAardvarkApi()
    warnings = []
    reporter = programmer.NullReporter()
    reporter.warn = warnings.append
    # JEDEC ok, write-enable ok, chip erase fails twice then succeeds. Before each
    # retry: a status read and a fresh Write Enable (both succeed).
    api.fail_plan = [None, None, -202, None, None, -202]

    result = _program(api, _image(300), reporter=reporter)

    assert result.attempts == 1
    assert any("succeeded after 3 attempts" in warning for warning in warnings)


@pytest.mark.parametrize("verify", [False, True])
def test_short_page_write_is_retried_with_a_fresh_write_enable(verify):
    # #509 review (Ji Fan): the flash clears Write Enable after a cut-short page write,
    # so a bare resend was ignored; --no-verify then reported success on a wrong flash.
    api = FakeAardvarkApi()
    data = _image(600)
    # JEDEC, WREN, erase, status x4, WREN + page 0, status, WREN, then page 1 is cut short.
    api.fail_plan = [None] * 10 + [None, None, ("short", 100)]
    warnings = []
    reporter = programmer.NullReporter()
    reporter.warn = warnings.append

    result = _program(api, data, verify=verify, reporter=reporter)

    assert bytes(api.flash.memory[:len(data)]) == data
    assert result.attempts == 1 and api.flash.erases == 1
    assert any("Page write at address 0x000100 succeeded after 2 attempts" in w for w in warnings)


@pytest.mark.parametrize("failure, erases", [(("short", 0), 1), (("sent", -6), 2)])
def test_failed_chip_erase_is_retried_with_a_fresh_write_enable(failure, erases):
    # The erase command never reached the flash, or it ran but the adapter reported an
    # error: the retry waits for the flash, sends Write Enable again and erases.
    api = FakeAardvarkApi()
    data = _image(300)
    api.fail_plan = [None, None, failure]

    result = _program(api, data)

    assert bytes(api.flash.memory[:len(data)]) == data
    assert result.attempts == 1 and api.flash.erases == erases


def test_persistent_failure_restarts_from_chip_erase_with_a_fresh_session():
    api = FakeAardvarkApi()
    # JEDEC, WREN(erase), erase, status x4 (3 busy + ready), WREN(page 0), then page 0
    # fails 3x, with a status read and a fresh Write Enable before each retry.
    api.fail_plan = [None] * 8 + [-6, None, None, -6, None, None, -6]

    result = _program(api, _image(300), retries=3)

    assert result.attempts == 2
    assert api.flash.erases == 2
    assert api.opens == 2
    _assert_board_released(api)


def test_failures_are_bounded_and_name_the_stage():
    api = FakeAardvarkApi()
    api.fail_plan = [None] + [-6] * 100

    with pytest.raises(FlashIncompleteError) as raised:
        _program(api, _image(300), retries=2)

    message = raised.value.format_message()
    assert "Erasing the flash failed" in message
    assert "2 retries" in message and "3 attempts" in message
    assert "now incomplete" in message
    _assert_board_released(api)


@pytest.mark.parametrize("jedec", [(0, 0, 0), (0xFF, 0xFF, 0xFF)])
def test_no_flash_response_stops_before_erase(jedec):
    api = FakeAardvarkApi(flash=SimulatedFlash(jedec=jedec))

    with pytest.raises(SpiFlashError) as raised:
        _program(api, _image(100))

    assert not isinstance(raised.value, FlashIncompleteError)
    text = raised.value.format_message()
    assert "No response from the SPI flash" in text
    assert "MISO and MOSI" in text and "Rev 1 and Rev 2" in text
    assert api.flash.erases == 0
    _assert_board_released(api)


def test_image_larger_than_flash_is_refused_before_erase():
    api = FakeAardvarkApi(flash=SimulatedFlash(size=1 << 16, jedec=(0xEF, 0x40, 0x10)))

    with pytest.raises(SpiFlashError) as raised:
        _program(api, _image((1 << 16) + 1))

    assert "65,537 bytes" in raised.value.message and "64 KiB" in raised.value.message
    assert api.flash.erases == 0


def test_verify_mismatch_reports_first_offset():
    api = FakeAardvarkApi()
    api.flash.corrupt_offset = 0x123

    with pytest.raises(FlashIncompleteError) as raised:
        _program(api, _image(2000))

    assert "offset 0x000123" in raised.value.message
    assert "Do not power off and use this board" in raised.value.format_message()
    _assert_board_released(api)


def test_ctrl_c_during_write_releases_board_and_says_flash_is_incomplete():
    api = FakeAardvarkApi()
    api.interrupt_on_page = 2

    with pytest.raises(FlashIncompleteError) as raised:
        _program(api, _image(2000))

    assert "interrupted while writing the flash" in raised.value.message
    _assert_board_released(api)


def test_ctrl_c_before_erase_leaves_flash_unchanged():
    api = FakeAardvarkApi()
    transport = _open(api)
    with patch.object(transport, "enter_programming_mode", side_effect=KeyboardInterrupt):
        with pytest.raises(SpiFlashError) as raised:
            programmer.program_flash(transport, _image(10), sleep=lambda _s: None)

    assert not isinstance(raised.value, FlashIncompleteError)
    assert "before the flash was changed" in raised.value.message
    assert not api.open_handles


def test_usb_unplug_during_write_is_reported_as_incomplete_flash():
    api = FakeAardvarkApi()
    api.unplug_on_page = 1

    with pytest.raises(FlashIncompleteError) as raised:
        _program(api, _image(2000), retries=2)

    assert "disconnected during programming" in raised.value.message
    assert "now incomplete" in raised.value.format_message()


def test_busy_flash_times_out_instead_of_hanging():
    flash = programmer.SpiFlash(
        SimpleNamespace(spi_transfer=lambda out, read: (len(out), b"\x00\x01"),
                        status_string=str),
        sleep=lambda _s: None, clock=iter(range(0, 10000, 100)).__next__,
    )
    with pytest.raises(programmer.TransferFailed, match="stayed busy"):
        flash.wait_ready("Chip Erase", 300)


# ---------------------------------------------------------------------------
# Adapter discovery and open errors
# ---------------------------------------------------------------------------

def test_serial_and_version_formatting():
    assert aardvark.format_serial(2238123456) == "2238-123456"
    assert aardvark.format_version(0x0333) == "3.51"


def test_multiple_adapters_require_port():
    adapters = aardvark.find_adapters(FakeAardvarkApi(ports=[(0, 2238000001), (1 | 0x8000, 2238000002)]))

    with pytest.raises(SpiFlashError) as raised:
        aardvark.select_adapter(adapters, None)

    text = raised.value.format_message()
    assert "--port" in text and "2238-000001" in text and "port 1" in text and "in use" in text
    assert aardvark.select_adapter(adapters, 0).port == 0


def test_missing_port_lists_connected_adapters():
    adapters = aardvark.find_adapters(FakeAardvarkApi())
    with pytest.raises(SpiFlashError, match="No Aardvark adapter is connected on port 3"):
        aardvark.select_adapter(adapters, 3)


def test_adapter_in_use():
    adapters = aardvark.find_adapters(FakeAardvarkApi(ports=[(0x8000, 1)]))
    with pytest.raises(SpiFlashError) as raised:
        aardvark.select_adapter(adapters, None)
    assert "Flash Center" in raised.value.format_message()


def test_open_failure_when_another_program_holds_the_adapter():
    with pytest.raises(SpiFlashError, match="already in use"):
        aardvark.AardvarkTransport(FakeAardvarkApi(open_status=-7), 0).open()


def test_firmware_too_old():
    with pytest.raises(SpiFlashError) as raised:
        aardvark.AardvarkTransport(FakeAardvarkApi(open_status=-5, firmware=0x0320), 0).open()
    text = raised.value.format_message()
    assert "firmware (3.32) is too old" in text and "3.51 or later" in text and "aaflash" in text


def test_library_too_old_for_firmware():
    with pytest.raises(SpiFlashError, match="library .* is too old"):
        aardvark.AardvarkTransport(FakeAardvarkApi(open_status=-4), 0).open()


def test_windows_driver_missing_from_library_status():
    api = FakeAardvarkApi()
    api.aa_find_devices_ext = lambda *_args: -2
    with patch.object(aardvark.sys, "platform", "win32"):
        with pytest.raises(SpiFlashError) as raised:
            aardvark.find_adapters(api)
    text = raised.value.format_message()
    assert "Total Phase USB driver is not installed" in text
    assert "usb-drivers-windows" in text and "cannot install it for you" in text


def test_no_adapter_found_on_windows_with_unpowered_driver(monkeypatch):
    api = FakeAardvarkApi(ports=[])
    monkeypatch.setattr(prereqs, "ensure_aardvark_api", lambda *_a: api)
    monkeypatch.setattr(prereqs, "windows_usb_device_state", lambda: "problem")
    with pytest.raises(SpiFlashError, match="USB driver is not installed"):
        command._check_prerequisites(WINDOWS, True, None)


def test_no_adapter_found_lists_find_result(monkeypatch):
    api = FakeAardvarkApi(ports=[])
    monkeypatch.setattr(prereqs, "ensure_aardvark_api", lambda *_a: api)
    monkeypatch.setattr(prereqs, "ensure_linux_usb_access", lambda *_a: None)
    with pytest.raises(SpiFlashError) as raised:
        command._check_prerequisites(LINUX, True, None)
    assert "No Aardvark adapter was found" in raised.value.message
    assert "aa_find_devices returned no adapters" in raised.value.format_message()


# ---------------------------------------------------------------------------
# Host and prerequisites
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("host, env_type, expected", [
    (HostInfo("FreeBSD", "x86_64", "FreeBSD (x86_64)"), "host", "only on Windows, macOS and Linux hosts"),
    (HostInfo("Linux", "x86_64", "Ubuntu on WSL (x86_64)", is_wsl=True), "host", "from WSL"),
    (HostInfo("Linux", "arm64", "Debian (arm64)"), "board", "not on a DevKit"),
])
def test_unsupported_hosts_are_blocked(host, env_type, expected):
    with pytest.raises(SpiFlashError, match=expected) as raised:
        check_host(host, env_type)
    assert "cannot work" not in raised.value.format_message()


def test_supported_hosts_pass():
    for host in (LINUX, WINDOWS, MAC_INTEL, MAC_ARM):
        check_host(host, "host")


def test_rosetta_is_shown_in_the_host_description():
    from sima_cli.update.spi_flash import host as host_module
    with patch.object(host_module.platform, "system", return_value="Darwin"), \
         patch.object(host_module.platform, "machine", return_value="x86_64"), \
         patch.object(host_module.platform, "mac_ver", return_value=("15.1", ("", "", ""), "")), \
         patch.object(host_module.subprocess, "run",
                      return_value=SimpleNamespace(returncode=0, stdout="1\n")):
        info = host_module.detect_host()
    assert info.rosetta and info.description == "macOS 15.1 (x86_64 under Rosetta)"


def test_library_installed_after_confirmation():
    module = object()
    calls = iter([(None, None, False), (module, None, True)])
    installs = []
    runner = CliRunner()
    with runner.isolation(input="y\n"):
        result = prereqs.ensure_aardvark_api(
            LINUX, False, importer=lambda: next(calls),
            installer=lambda requirement: installs.append(requirement) or (True, ""),
        )
    assert result is module and installs == ["aardvark_py>=5.40"]


def test_library_install_declined_prints_manual_command():
    with CliRunner().isolation(input="n\n"):
        with pytest.raises(SpiFlashError) as raised:
            prereqs.ensure_aardvark_api(LINUX, False, importer=lambda: (None, None, False),
                                        installer=lambda _r: pytest.fail("must not install"))
    text = raised.value.format_message()
    assert "-m pip install" in text and "sima-cli[aardvark]" in text


def test_library_install_failure_shows_pip_output():
    with pytest.raises(SpiFlashError) as raised:
        prereqs.ensure_aardvark_api(LINUX, True, importer=lambda: (None, None, False),
                                    installer=lambda _r: (False, "ERROR: No matching distribution"))
    assert "No matching distribution" in raised.value.format_message()


def test_linux_arm64_without_library_is_blocked_before_install():
    host = HostInfo("Linux", "arm64", "Ubuntu (arm64)")
    with pytest.raises(SpiFlashError) as raised:
        prereqs.ensure_aardvark_api(host, True, importer=lambda: (None, None, False),
                                    installer=lambda _r: pytest.fail("no arm64 wheel"))
    assert "not available for Linux arm64" in raised.value.message
    assert "PYTHONPATH" in raised.value.format_message()


def test_intel_mac_installs_library_from_pypi():
    module = object()
    calls = iter([(None, None, False), (module, None, True)])
    installs = []
    result = prereqs.ensure_aardvark_api(
        MAC_INTEL, True, importer=lambda: next(calls),
        installer=lambda requirement: installs.append(requirement) or (True, ""),
    )
    assert result is module and installs == ["aardvark_py>=5.40"]


def test_apple_silicon_without_library_explains_rosetta_before_install():
    with pytest.raises(SpiFlashError) as raised:
        prereqs.ensure_aardvark_api(MAC_ARM, True, importer=lambda: (None, None, False),
                                    installer=lambda _r: pytest.fail("no arm64 wheel"))
    text = raised.value.format_message()
    assert "not available for Apple Silicon Python" in raised.value.message
    assert "arch -x86_64 /usr/bin/python3 -m venv" in text
    assert "softwareupdate --install-rosetta" in text and "PYTHONPATH" in text


def test_apple_silicon_with_intel_library_that_cannot_load_explains_rosetta():
    with pytest.raises(SpiFlashError) as raised:
        prereqs.ensure_aardvark_api(MAC_ARM, True,
                                    importer=lambda: (None, "aardvark.so: incompatible architecture", True))
    assert "incompatible architecture" in raised.value.message
    assert "arch -x86_64" in raised.value.format_message()


def test_apple_silicon_with_native_library_on_pythonpath_is_supported():
    module = object()
    assert prereqs.ensure_aardvark_api(MAC_ARM, True, importer=lambda: (module, None, True)) is module


@pytest.mark.parametrize("platform_name, machine, prefixed", [
    ("darwin", "x86_64", True), ("darwin", "arm64", False), ("linux", "x86_64", False),
])
def test_pip_runs_as_intel_on_macos_x86_64(platform_name, machine, prefixed):
    seen = []
    with patch.object(prereqs.sys, "platform", platform_name), \
         patch.object(prereqs.platform, "machine", return_value=machine), \
         patch.object(prereqs.shutil, "which", return_value="/usr/bin/arch"), \
         patch.object(prereqs.subprocess, "run",
                      side_effect=lambda cmd, **_k: seen.append(cmd) or SimpleNamespace(
                          returncode=0, stdout="", stderr="")):
        assert prereqs._pip_install("aardvark_py>=5.40")[0]
    assert (seen[0][:2] == ["arch", "-x86_64"]) is prefixed


def test_linux_arm64_with_library_on_pythonpath_is_supported():
    module = object()
    host = HostInfo("Linux", "arm64", "Ubuntu (arm64)")
    assert prereqs.ensure_aardvark_api(host, True, importer=lambda: (module, None, True)) is module


def test_library_that_cannot_load_is_reported():
    with pytest.raises(SpiFlashError) as raised:
        prereqs.ensure_aardvark_api(LINUX, True, importer=lambda: (None, "aardvark.so: bad ELF", True))
    assert "could not be loaded: aardvark.so: bad ELF" in raised.value.message
    assert "--force-reinstall" in raised.value.format_message()


def test_import_traps_sys_exit_from_aardvark_py(monkeypatch):
    def broken(_name):
        raise SystemExit("Error while importing aardvark.so")
    monkeypatch.setattr(prereqs.importlib, "import_module", broken)
    assert prereqs._import_aardvark() == (None, "Error while importing aardvark.so", True)


PNPUTIL_NO_DRIVER = """Instance ID:                USB\\VID_0403&PID_E0D0\\2238123456
Device Description:         Unknown USB Device
Status:                     Problem
Problem Code:               28 (0x1C) [CM_PROB_FAILED_INSTALL]

Instance ID:                USB\\VID_046D&PID_C52B\\5&1
Device Description:         USB Receiver
Driver Name:                oem1.inf
Status:                     Started
"""

PNPUTIL_OK = """Instance ID:                USB\\VID_0403&PID_E0D0\\2238123456
Device Description:         Aardvark I2C/SPI Host Adapter
Driver Name:                oem42.inf
Status:                     Started
"""


@pytest.mark.parametrize("output, expected", [
    (PNPUTIL_NO_DRIVER, "problem"), (PNPUTIL_OK, "started"), ("", None),
])
def test_windows_driver_state_from_pnputil(output, expected):
    runner = lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=output)
    assert prereqs.windows_usb_device_state(runner) == expected


def _sysfs_device(root, name, vendor, product, bus, dev):
    device = root / name
    device.mkdir(parents=True)
    for key, value in (("idVendor", vendor), ("idProduct", product), ("busnum", bus), ("devnum", dev)):
        (device / key).write_text(f"{value}\n")


def test_linux_device_nodes_from_sysfs(tmp_path):
    _sysfs_device(tmp_path / "sys", "1-2", "0403", "e0d0", 1, 7)
    _sysfs_device(tmp_path / "sys", "1-3", "046d", "c52b", 1, 8)
    nodes = prereqs.linux_aardvark_device_nodes(tmp_path / "sys", Path("/dev/bus/usb"))
    assert nodes == [Path("/dev/bus/usb/001/007")]


def test_linux_permission_offers_and_installs_udev_rule(tmp_path):
    node = tmp_path / "007"
    node.write_text("")
    states = iter([False, True])
    installed = []
    prereqs.ensure_linux_usb_access(
        True, nodes_finder=lambda: [node], access=lambda *_a: next(states),
        rule_path=tmp_path / "99-totalphase.rules",
        installer=lambda: installed.append(True) or True, sleep=lambda _s: None,
    )
    assert installed == [True]


def test_linux_permission_declined_shows_commands_and_never_suggests_root(tmp_path):
    node = tmp_path / "007"
    node.write_text("")
    with CliRunner().isolation(input="n\n"):
        with pytest.raises(SpiFlashError) as raised:
            prereqs.ensure_linux_usb_access(
                False, nodes_finder=lambda: [node], access=lambda *_a: False,
                rule_path=tmp_path / "missing.rules", installer=lambda: pytest.fail("declined"),
            )
    text = raised.value.format_message()
    assert "99-totalphase.rules" in text and 'ATTR{idProduct}=="e0d0"' in text
    assert "Do not run sima-cli as root" in text
    assert "sudo sima-cli" not in text


def test_linux_rule_present_but_not_applied_asks_for_replug(tmp_path):
    node = tmp_path / "007"
    node.write_text("")
    rule = tmp_path / "99-totalphase.rules"
    rule.write_text("rule")
    with pytest.raises(SpiFlashError, match="permission") as raised:
        prereqs.ensure_linux_usb_access(True, nodes_finder=lambda: [node], access=lambda *_a: False,
                                        rule_path=rule)
    assert "Unplug and replug" in raised.value.format_message()


# ---------------------------------------------------------------------------
# Image selection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("setup, expected", [
    (lambda p: None, "does not exist"),
    (lambda p: p.mkdir(), "not a regular file"),
    (lambda p: p.write_bytes(b""), "empty"),
    (lambda p: p.write_bytes(b"\0" * ((1 << 24) + 1)), "larger than the largest SPI flash"),
])
def test_user_file_checks(tmp_path, setup, expected):
    path = tmp_path / "troot_blob.be"
    setup(path)
    with pytest.raises(SpiFlashError, match=expected):
        image.load_user_file(str(path))


def test_user_file_records_hash(tmp_path):
    path = tmp_path / "troot_blob.be"
    path.write_bytes(b"signed blob")
    loaded = image.load_user_file(str(path))
    assert loaded.sha256 == hashlib.sha256(b"signed blob").hexdigest() and loaded.user_supplied


def _prepared(tmp_path, files, troot=None, explicit=False):
    cache = tmp_path / "cache"
    for relative, data in files.items():
        target = cache / "content" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (cache / "content").mkdir(parents=True, exist_ok=True)
    calls = []

    def prepare(reference, board, swtype, internal, flavor, **kwargs):
        calls.append((reference, board, swtype, internal, flavor, kwargs))
        return SimpleNamespace(cache_dir=str(cache), version="3.0.0",
                               source_archive="modalix-tftp-boot-minimal.tar.gz",
                               troot_image_path=str(cache / "content" / troot) if troot else None,
                               troot_explicit=explicit)
    return prepare, calls


def test_release_image_downloads_only_minimal_archive(tmp_path):
    prepare, calls = _prepared(tmp_path, {"troot_blob.be": b"blob", "sub/troot_blob.be": b"blob"})

    with patch("sima_cli.utils.tag.resolve_version", return_value="3.0.0"):
        result = image.fetch_release_image("3.0.0", internal=False, prepare=prepare)

    assert result.data == b"blob"
    assert result.origin == "troot_blob.be from release 3.0.0 (modalix, elxr)"
    assert result.archive == "modalix-tftp-boot-minimal.tar.gz"
    assert calls == [("3.0.0", "modalix", "elxr", False, "headless",
                      {"allow_daily_fallback": False, "include_emmc": False})]


def test_public_release_is_labelled_by_version_not_archive_url(tmp_path):
    prepare, _ = _prepared(tmp_path, {"troot_blob.be": b"blob"})

    def public_prepare(*args, **kwargs):
        assets = prepare(*args, **kwargs)
        assets.version = "https://docs.sima.ai/pkg_downloads/SDK3.0.0/devkit/modalix/elxr/x.tar.gz"
        return assets

    with patch("sima_cli.utils.tag.resolve_version", return_value="3.0.0"):
        result = image.fetch_release_image(None, internal=False, prepare=public_prepare)
    assert result.origin == "troot_blob.be from release 3.0.0 (modalix, elxr)"


def test_release_without_troot_blob_names_release_and_archive(tmp_path):
    prepare, _ = _prepared(tmp_path, {"Image": b"kernel"})
    with patch("sima_cli.utils.tag.resolve_version", return_value="3.0.0"):
        with pytest.raises(SpiFlashError, match="Release 3.0.0 has no troot_blob.be in modalix-tftp-boot-minimal"):
            image.fetch_release_image(None, internal=False, prepare=prepare)


def test_internal_set_programs_the_selected_blob_not_the_archive_copy(tmp_path, capsys):
    # sima-cli#509 review: a complete internal set downloads minimal/troot_blob.be to
    # the top of the content folder; the minimal archive may carry its own copy.
    prepare, _ = _prepared(tmp_path, {"troot_blob.be": b"selected", "modalix/troot_blob.be": b"archive"},
                           troot="troot_blob.be", explicit=True)
    with patch("sima_cli.utils.tag.resolve_version", return_value="3.0.0_daily_B1"):
        result = image.fetch_release_image("3.0.0_daily_B1", internal=True, prepare=prepare)
    assert result.data == b"selected"
    assert result.path.endswith(os.path.join("content", "troot_blob.be"))
    assert "ignoring the archive's other troot_blob.be: modalix/troot_blob.be" in capsys.readouterr().out


def test_public_archive_with_conflicting_blobs_is_refused_even_with_a_netboot_pick(tmp_path):
    # Codex review on #509: netboot always records some troot_image_path; for an
    # archive-only release that pick must not hide two different blobs.
    prepare, _ = _prepared(tmp_path, {"troot_blob.be": b"one", "modalix/troot_blob.be": b"two"},
                           troot="troot_blob.be", explicit=False)
    with patch("sima_cli.utils.tag.resolve_version", return_value="3.0.0"):
        with pytest.raises(SpiFlashError, match="2 different troot_blob.be files") as raised:
            image.fetch_release_image("3.0.0", internal=False, prepare=prepare)
    assert "--troot_file" in raised.value.format_message()


def test_release_with_conflicting_troot_blobs_and_no_selection_is_refused(tmp_path):
    prepare, _ = _prepared(tmp_path, {"a/troot_blob.be": b"one", "b/troot_blob.be": b"two"})
    with patch("sima_cli.utils.tag.resolve_version", return_value="3.0.0"):
        with pytest.raises(SpiFlashError, match="2 different troot_blob.be files"):
            image.fetch_release_image("3.0.0", internal=False, prepare=prepare)


@pytest.mark.parametrize("failure", [SystemExit(0), SystemExit(1), RuntimeError("HTTP 401")])
def test_download_failures_never_look_like_success(failure):
    def prepare(*_a, **_k):
        raise failure
    with patch("sima_cli.utils.tag.resolve_version", return_value="3.0.0"):
        with pytest.raises(SpiFlashError) as raised:
            image.fetch_release_image("3.0.0", internal=True, prepare=prepare)
    assert "sima-cli -i login" in raised.value.format_message()


def test_local_file_as_version_points_to_troot_file(tmp_path):
    path = tmp_path / "troot_blob.be"
    path.write_bytes(b"x")
    with pytest.raises(click.UsageError, match="--troot_file"):
        image.fetch_release_image(str(path), internal=False, prepare=lambda *_a, **_k: None)


# ---------------------------------------------------------------------------
# End to end and CLI
# ---------------------------------------------------------------------------

def test_end_to_end_with_user_file(tmp_path, monkeypatch, capsys):
    path = tmp_path / "troot_blob.be"
    data = _image(5000)
    path.write_bytes(data)
    api = FakeAardvarkApi()
    monkeypatch.setattr(command, "detect_host", lambda: LINUX)
    monkeypatch.setattr(prereqs, "ensure_aardvark_api", lambda *_a: api)
    monkeypatch.setattr(prereqs, "ensure_linux_usb_access", lambda *_a: None)
    monkeypatch.setattr(aardvark.time, "sleep", lambda _s: None)
    monkeypatch.setattr(programmer.time, "sleep", lambda _s: None)

    command.run_spi_flash(version_or_url=None, troot_file=str(path), internal=False,
                          auto_confirm=True, port=None)

    output = capsys.readouterr()
    assert bytes(api.flash.memory[:len(data)]) == data
    assert "does not check secure-boot signatures" in output.out
    assert hashlib.sha256(data).hexdigest() in output.out
    assert "Aardvark port 0, serial 2238-123456, firmware 3.51" in output.out
    assert "[4/4] Verifying" in output.out
    assert "programmed and verified" in output.out
    _assert_board_released(api)


def test_end_to_end_on_macos_needs_no_usb_setup(tmp_path, monkeypatch, capsys):
    path = tmp_path / "troot_blob.be"
    data = _image(3000)
    path.write_bytes(data)
    api = FakeAardvarkApi()
    monkeypatch.setattr(command, "detect_host", lambda: MAC_ARM)
    monkeypatch.setattr(prereqs, "ensure_aardvark_api", lambda *_a: api)
    monkeypatch.setattr(prereqs, "ensure_linux_usb_access", lambda *_a: pytest.fail("Linux only"))
    monkeypatch.setattr(prereqs, "windows_usb_device_state", lambda *_a: pytest.fail("Windows only"))
    monkeypatch.setattr(aardvark.time, "sleep", lambda _s: None)
    monkeypatch.setattr(programmer.time, "sleep", lambda _s: None)

    command.run_spi_flash(version_or_url=None, troot_file=str(path), internal=False,
                          auto_confirm=True, port=None)

    output = capsys.readouterr()
    assert bytes(api.flash.memory[:len(data)]) == data
    assert "macOS 15.1 (arm64)" in output.out and "programmed and verified" in output.out
    _assert_board_released(api)


def test_failed_board_release_is_reported(tmp_path, monkeypatch, capsys):
    # #509 review (Ji Fan): aa_gpio_set reports errors as return codes; a failed release
    # left the core in reset while the run ended as programmed and verified, silently.
    path = tmp_path / "troot_blob.be"
    data = _image(1000)
    path.write_bytes(data)
    api = FakeAardvarkApi()
    api.gpio_fail_values = {SDA}   # the final "release core reset" step returns -6
    monkeypatch.setattr(command, "detect_host", lambda: LINUX)
    monkeypatch.setattr(prereqs, "ensure_aardvark_api", lambda *_a: api)
    monkeypatch.setattr(prereqs, "ensure_linux_usb_access", lambda *_a: None)
    monkeypatch.setattr(aardvark.time, "sleep", lambda _s: None)
    monkeypatch.setattr(programmer.time, "sleep", lambda _s: None)

    command.run_spi_flash(version_or_url=None, troot_file=str(path), internal=False,
                          auto_confirm=True, port=None)

    output = capsys.readouterr()
    text = output.out + output.err
    assert bytes(api.flash.memory[:len(data)]) == data
    assert "Could not release FORCE_RECOVERY and the core reset" in text
    assert "could not release the board from recovery mode" in text
    assert "programmed and verified" in text
    assert not api.open_handles


def test_failed_switch_into_recovery_mode_stops_before_erase():
    api = FakeAardvarkApi()
    api.gpio_fail_values = {SCL}   # asserting FORCE_RECOVERY returns -6
    with pytest.raises(SpiFlashError) as raised:
        _program(api, _image(300))
    assert "could not switch the board into recovery mode" in raised.value.message
    assert not isinstance(raised.value, FlashIncompleteError)
    assert api.flash.erases == 0 and not api.open_handles


def test_declining_the_prompt_leaves_board_untouched(tmp_path, monkeypatch):
    path = tmp_path / "troot_blob.be"
    path.write_bytes(b"blob")
    api = FakeAardvarkApi()
    monkeypatch.setattr(command, "detect_host", lambda: LINUX)
    monkeypatch.setattr(prereqs, "ensure_aardvark_api", lambda *_a: api)
    monkeypatch.setattr(prereqs, "ensure_linux_usb_access", lambda *_a: None)

    with CliRunner().isolation(input="n\n"):
        command.run_spi_flash(version_or_url=None, troot_file=str(path), internal=False,
                              auto_confirm=False, port=None)

    assert api.gpio_log == [] and api.flash.erases == 0 and not api.open_handles


def test_unexpected_errors_hide_traceback_without_verbose(monkeypatch):
    monkeypatch.setattr(command, "_run", lambda **_k: (_ for _ in ()).throw(ValueError("boom")))
    with pytest.raises(SpiFlashError) as raised:
        command.run_spi_flash(version_or_url=None, troot_file=None, internal=False,
                              auto_confirm=True, port=None)
    assert "--verbose" in raised.value.format_message()


def _invoke(args):
    with patch("sima_cli.cli.check_for_update", return_value=False), \
         patch("sima_cli.cli.get_environment_type", return_value=("host", "linux")), \
         patch("sima_cli.update.spi_flash.run_spi_flash") as run, \
         patch("sima_cli.cli.handle_update") as handle_update, \
         patch("sima_cli.cli.perform_update") as perform_update:
        result = CliRunner().invoke(main, args, obj={})
    return result, run, handle_update, perform_update


def test_cli_dispatches_spi_flash_options():
    result, run, handle_update, perform_update = _invoke(
        ["-i", "update", "--spi-flash", "-v", "3.0.0", "--port", "1", "--no-verify", "--retry", "4", "-f", "-y"])

    assert result.exit_code == 0, result.output
    run.assert_called_once_with(
        version_or_url="3.0.0", troot_file=None, internal=True, auto_confirm=True, port=1,
        verify=False, retries=4, allow_daily_fallback=True, verbose=False, env_type="host",
    )
    handle_update.assert_not_called()
    perform_update.assert_not_called()


def test_cli_positional_version_and_defaults():
    result, run, _, _ = _invoke(["update", "--spi-flash", "ga"])
    assert result.exit_code == 0, result.output
    kwargs = run.call_args.kwargs
    assert kwargs["version_or_url"] == "ga" and kwargs["verify"] is True and kwargs["retries"] == 10


@pytest.mark.parametrize("extra, name", [
    (["--ip", "10.0.0.2"], "--ip"), (["--troot_only"], "--troot_only"), (["--swap"], "--swap"),
    (["--reset-overlay"], "--reset-overlay"), (["--inspect"], "--inspect"),
    (["--dryrun"], "--dryrun"), (["--reboot"], "--reboot"),
])
def test_cli_rejects_incompatible_options(extra, name):
    result, run, _, _ = _invoke(["update", "--spi-flash"] + extra)
    assert result.exit_code == 2 and name in result.output
    run.assert_not_called()


def test_cli_troot_file_excludes_version(tmp_path):
    result, run, _, _ = _invoke(["update", "--spi-flash", "--troot_file", "x.be", "-v", "3.0.0"])
    assert result.exit_code == 2 and "--troot_file cannot be combined" in result.output
    run.assert_not_called()


@pytest.mark.parametrize("args", [["--port", "0"], ["--no-verify"], ["--retry", "3"], ["--troot_file", "x"]])
def test_cli_spi_options_require_spi_flash(args):
    result, run, handle_update, _ = _invoke(["update"] + args)
    assert result.exit_code == 2 and "requires --spi-flash" in result.output
    handle_update.assert_not_called()


def test_empty_troot_file_fails_instead_of_programming_the_release_image():
    # `--troot_file "$SIGNED_BLOB"` with the variable unset must not fall back to GA.
    with patch("sima_cli.cli.check_for_update", return_value=False), \
         patch("sima_cli.cli.get_environment_type", return_value=("host", "linux")), \
         patch.object(command, "detect_host", return_value=LINUX), \
         patch.object(prereqs, "ensure_aardvark_api") as library, \
         patch.object(command, "fetch_release_image") as fetch:
        result = CliRunner().invoke(main, ["-y", "update", "--spi-flash", "--troot_file", ""], obj={})
    assert result.exit_code == 1
    assert "--troot_file was given an empty path" in result.output
    library.assert_not_called()
    fetch.assert_not_called()


def test_empty_troot_file_with_a_version_is_a_usage_error():
    result, run, _, _ = _invoke(["update", "--spi-flash", "--troot_file", "", "-v", "3.0.0"])
    assert result.exit_code == 2 and "cannot be combined" in result.output
    run.assert_not_called()


def test_unsupported_os_is_blocked_before_any_download_or_usb_access():
    bsd = HostInfo("FreeBSD", "x86_64", "FreeBSD 14 (x86_64)")
    with patch("sima_cli.cli.check_for_update", return_value=False), \
         patch("sima_cli.cli.get_environment_type", return_value=("host", "freebsd")), \
         patch.object(command, "detect_host", return_value=bsd), \
         patch.object(prereqs, "ensure_aardvark_api") as library, \
         patch.object(command, "fetch_release_image") as fetch:
        result = CliRunner().invoke(main, ["update", "--spi-flash"], obj={})
    assert result.exit_code == 1
    assert "supported only on Windows, macOS and Linux hosts" in result.output
    library.assert_not_called()
    fetch.assert_not_called()
