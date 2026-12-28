"""Total Phase Aardvark transport for the tRoot SPI flash programmer.

The GPIO sequence matches SiMa's ``aaspi_program_comboboard.py``:

* SCL drives the core reset: high holds the core in reset.
* SDA drives FORCE_RECOVERY, which selects the SPI mux: low connects the
  on-module QSPI flash to the Aardvark, high returns it to the SoC.

Other programmers can be added later by implementing the same methods
(``spi_transfer``, ``enter_programming_mode``, ``restart``,
``restore_board``, ``close``) that :mod:`programmer` uses.
"""
import sys
import time
from array import array
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from sima_cli.update.spi_flash.errors import SpiFlashError
from sima_cli.update.spi_flash.prereqs import (
    AARDVARK_DOWNLOADS_PAGE,
    windows_driver_missing_error,
)

SPI_BITRATE_KHZ = 8000
SPI_MODE = 0            # polarity 0 / phase 0, as documented for the comboboard script
MAX_ADAPTERS = 16
GPIO_SETTLE_SECONDS = 0.5

# Aardvark status codes (aardvark_py). Kept here so error handling does not
# depend on which aardvark_py version is installed.
AA_UNABLE_TO_LOAD_LIBRARY = -1
AA_UNABLE_TO_LOAD_DRIVER = -2
AA_UNABLE_TO_LOAD_FUNCTION = -3
AA_INCOMPATIBLE_LIBRARY = -4
AA_INCOMPATIBLE_DEVICE = -5
AA_COMMUNICATION_ERROR = -6
AA_UNABLE_TO_OPEN = -7
AA_PORT_NOT_FREE = 0x8000


class AdapterDisconnected(Exception):
    """The adapter vanished (for example, the USB cable was pulled)."""


@dataclass(frozen=True)
class AdapterPort:
    port: int
    unique_id: int
    in_use: bool

    @property
    def serial(self) -> str:
        return format_serial(self.unique_id)

    def describe(self) -> str:
        state = " (in use by another program)" if self.in_use else ""
        return f"port {self.port}, serial {self.serial}{state}"


def format_serial(unique_id: int) -> str:
    if not unique_id:
        return "unknown"
    return f"{unique_id // 1000000:04d}-{unique_id % 1000000:06d}"


def format_version(value: int) -> str:
    return f"{(value >> 8) & 0xFF}.{value & 0xFF:02d}"


def status_text(api, status: int) -> str:
    try:
        text = api.aa_status_string(status)
    except Exception:
        text = None
    if isinstance(text, str) and text:
        return f"{text} ({status})"
    return f"Aardvark status {status}"


def _in_use_error(port: int) -> SpiFlashError:
    return SpiFlashError(
        f"The Aardvark on port {port} is already in use by another program.",
        "Close Total Phase Flash Center, Control Center, or any other sima-cli, then run this command again.",
    )


def _driver_error(api, status: int) -> SpiFlashError:
    if sys.platform == "win32":
        return windows_driver_missing_error()
    return SpiFlashError(
        f"The Aardvark library could not load its USB driver: {status_text(api, status)}.",
        "Unplug and replug the Aardvark, then run this command again.",
    )


def find_adapters(api) -> List[AdapterPort]:
    """List connected adapters. Raises SpiFlashError when the library itself fails."""
    result = api.aa_find_devices_ext(MAX_ADAPTERS, MAX_ADAPTERS)
    if isinstance(result, int):
        count, ports, ids = result, [], []
    else:
        count, ports, ids = result
    if count < 0:
        if count == AA_UNABLE_TO_LOAD_DRIVER:
            raise _driver_error(api, count)
        raise SpiFlashError(
            f"The Aardvark library could not list adapters: {status_text(api, count)}.",
            "Unplug and replug the Aardvark, then run this command again.",
        )
    adapters = []
    for index in range(min(count, len(ports))):
        raw = int(ports[index])
        unique_id = int(ids[index]) if index < len(ids) else 0
        adapters.append(AdapterPort(raw & ~AA_PORT_NOT_FREE & 0xFFFF, unique_id, bool(raw & AA_PORT_NOT_FREE)))
    return adapters


class AardvarkTransport:
    """One open Aardvark, configured for SPI master and two GPIO outputs."""

    def __init__(self, api, port: int, *, warn: Callable[[str], None] = lambda _m: None,
                 sleep: Callable[[float], None] = time.sleep):
        self.api = api
        self.port = port
        self.warn = warn
        self.sleep = sleep
        self.handle: Optional[int] = None
        self.release_failed = False   # set when restore_board could not release the board
        self.unique_id = 0
        self.firmware = 0
        self.hardware = 0
        self.software = 0
        self.bitrate_khz: Optional[int] = None

    # -- identity ---------------------------------------------------------
    @property
    def serial(self) -> str:
        return format_serial(self.unique_id)

    def describe(self) -> str:
        parts = [f"Aardvark port {self.port}", f"serial {self.serial}"]
        if self.firmware:
            parts.append(f"firmware {format_version(self.firmware)}")
        return ", ".join(parts)

    def status_string(self, status: int) -> str:
        return status_text(self.api, status)

    # -- lifecycle --------------------------------------------------------
    def open(self) -> "AardvarkTransport":
        api = self.api
        handle, ext = api.aa_open_ext(self.port)
        version = getattr(ext, "version", None)
        if version is not None:
            self.firmware = getattr(version, "firmware", 0) or 0
            self.hardware = getattr(version, "hardware", 0) or 0
            self.software = getattr(version, "software", 0) or 0
        if handle <= 0:
            raise self._open_error(handle, version)
        self.handle = handle
        try:
            self.unique_id = int(api.aa_unique_id(handle) or 0)
        except Exception:
            self.unique_id = 0
        return self

    def _open_error(self, status: int, version) -> Exception:
        api = self.api
        if status == AA_UNABLE_TO_OPEN:
            if not any(adapter.port == self.port for adapter in find_adapters(api)):
                return AdapterDisconnected(f"No Aardvark adapter is connected on port {self.port}.")
            return _in_use_error(self.port)
        if status == AA_INCOMPATIBLE_DEVICE:
            current = format_version(getattr(version, "firmware", 0) or 0)
            required = format_version(getattr(version, "fw_req_by_sw", 0) or 0)
            return SpiFlashError(
                f"The Aardvark firmware ({current}) is too old for the Aardvark library (needs {required} or later).",
                [
                    "Update the adapter firmware with Total Phase's aaflash utility, included in the",
                    f"Aardvark firmware download at {AARDVARK_DOWNLOADS_PAGE}, then run this command again.",
                ],
            )
        if status == AA_INCOMPATIBLE_LIBRARY:
            current = format_version(getattr(version, "software", 0) or 0)
            required = format_version(getattr(version, "sw_req_by_fw", 0) or 0)
            return SpiFlashError(
                f"The Aardvark library ({current}) is too old for this adapter's firmware (needs {required} or later).",
                [
                    'Upgrade it with:  python -m pip install --upgrade "aardvark_py"',
                    f"or use the latest Aardvark Software API from {AARDVARK_DOWNLOADS_PAGE}.",
                ],
            )
        if status == AA_UNABLE_TO_LOAD_DRIVER:
            return _driver_error(api, status)
        if status == AA_COMMUNICATION_ERROR:
            return SpiFlashError(
                f"The Aardvark on port {self.port} is not responding.",
                "Unplug and replug the Aardvark, then run this command again.",
            )
        return SpiFlashError(
            f"Unable to open the Aardvark on port {self.port}: {status_text(api, status)}.",
            "Unplug and replug the Aardvark, then run this command again.",
        )

    def configure(self) -> None:
        """Enable SPI master and GPIO, without driving target power."""
        api = self.api
        handle = self.handle
        result = api.aa_configure(handle, api.AA_CONFIG_SPI_GPIO)
        if result < 0:
            self.warn(f"Configuring the Aardvark returned {self.status_string(result)}.")
        api.aa_target_power(handle, api.AA_TARGET_POWER_NONE)
        result = api.aa_spi_configure(handle, SPI_MODE >> 1, SPI_MODE & 1, api.AA_SPI_BITORDER_MSB)
        if result < 0:
            self.warn(f"Configuring SPI returned {self.status_string(result)}.")
        bitrate = api.aa_spi_bitrate(handle, SPI_BITRATE_KHZ)
        if bitrate < 0:
            self.warn(f"Setting the SPI bitrate returned {self.status_string(bitrate)}.")
        else:
            self.bitrate_khz = bitrate
        api.aa_gpio_direction(handle, api.AA_GPIO_SDA | api.AA_GPIO_SCL)

    def _gpio_set(self, value: int) -> Optional[str]:
        """Drive SDA/SCL. aardvark_py reports errors as negative return codes, not exceptions."""
        result = self.api.aa_gpio_set(self.handle, value)
        if isinstance(result, int) and result < 0:
            return self.status_string(result)
        return None

    def enter_programming_mode(self) -> None:
        """Hold the core in reset, then switch the SPI mux to the flash."""
        api = self.api
        problem = self._gpio_set(api.AA_GPIO_SCL | api.AA_GPIO_SDA)
        if problem is None:
            self.sleep(GPIO_SETTLE_SECONDS)
            # SDA low: FORCE_RECOVERY asserted, mux connects the flash to the Aardvark.
            problem = self._gpio_set(api.AA_GPIO_SCL)
        if problem is not None:
            raise SpiFlashError(
                f"The Aardvark could not switch the board into recovery mode: {problem}.",
                "Unplug and replug the Aardvark, then run this command again. The flash was not changed.",
            )
        self.sleep(GPIO_SETTLE_SECONDS)

    def _release_mux(self) -> Optional[str]:
        api = self.api
        return self._gpio_set(api.AA_GPIO_SCL | api.AA_GPIO_SDA)

    def restore_board(self) -> bool:
        """Return the mux to the SoC, then release the core reset.

        Never raises. Returns False, warns and sets release_failed when either
        step fails, so the board may still be held in reset.
        """
        if self.handle is None:
            return True
        api = self.api
        try:
            problem = self._release_mux()
            self.sleep(0.2)
            problem = self._gpio_set(api.AA_GPIO_SDA) or problem
        except Exception as error:  # adapter unplugged, for example
            problem = str(error)
        if problem is None:
            return True
        self.release_failed = True
        self.warn(
            f"Could not release FORCE_RECOVERY and the core reset ({problem}). The board may still be "
            "held in reset: power it off and disconnect the Aardvark before using it."
        )
        return False

    def close(self) -> None:
        if self.handle is None:
            return
        handle, self.handle = self.handle, None
        try:
            self.api.aa_close(handle)
        except Exception as error:
            self.warn(f"Closing the Aardvark failed: {error}")

    def restart(self, delay: float) -> None:
        """Close and reopen the adapter, as restarting the original script did."""
        if self.handle is not None:
            try:
                self._release_mux()
                self.sleep(0.2)
            except Exception:
                pass
        self.close()
        self.sleep(delay)
        try:
            self.open()
        except SpiFlashError:
            if not any(adapter.port == self.port for adapter in find_adapters(self.api)):
                raise AdapterDisconnected(f"The Aardvark on port {self.port} is no longer connected.")
            raise
        self.configure()
        self.enter_programming_mode()

    # -- SPI --------------------------------------------------------------
    def spi_transfer(self, data_out: bytes, read: bool) -> Tuple[int, bytes]:
        """Full-duplex transfer. Returns (count or negative status, bytes read)."""
        api = self.api
        out = array("B", data_out)
        data_in = api.array_u08(len(out)) if read else 0
        count, received = api.aa_spi_write(self.handle, out, data_in)
        return count, (bytes(received) if read and received is not None else b"")


def select_adapter(adapters: List[AdapterPort], port: Optional[int]) -> AdapterPort:
    """Pick the adapter to use, or explain why none can be chosen."""
    listing = [f"  {adapter.describe()}" for adapter in adapters]
    if port is not None:
        match = next((adapter for adapter in adapters if adapter.port == port), None)
        if match is None:
            raise SpiFlashError(
                f"No Aardvark adapter is connected on port {port}.",
                (["Connected adapters:"] + listing) if adapters else
                ["No Aardvark adapter was found. Check the USB cable."],
            )
        if match.in_use:
            raise _in_use_error(port)
        return match
    if len(adapters) > 1:
        raise SpiFlashError(
            f"{len(adapters)} Aardvark adapters are connected.",
            ["Choose one with --port N:"] + listing,
        )
    adapter = adapters[0]
    if adapter.in_use:
        raise _in_use_error(adapter.port)
    return adapter
