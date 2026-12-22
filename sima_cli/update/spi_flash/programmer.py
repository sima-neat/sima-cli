"""SPI NOR programming sequence ported from SiMa's ``aaspi_program_comboboard.py``.

Commands, page size, read chunk and retry policy match the script:

* each SPI transfer is retried up to ``retries`` times, one second apart;
* when a transfer still fails, the adapter is closed and reopened and
  programming restarts from chip erase, as restarting the script did.

A retried chip erase or page write first waits for the flash and sends Write
Enable again: the flash clears Write Enable after every write command, even a
cut-short one, so the script's bare resend was silently ignored.

Changes from the script, as requested in sima-cli#507: the JEDEC ID is read
before erasing (so an unpowered or miswired board fails before anything is
written), busy-waits have a timeout, full restarts are bounded, verify is on
by default, and the board is released on every exit path, including Ctrl-C.
"""
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Optional

from sima_cli.update.spi_flash.aardvark import AdapterDisconnected
from sima_cli.update.spi_flash.errors import WIRING_URL, FlashIncompleteError, SpiFlashError

# SPI NOR commands (3-byte addressing).
CMD_WRITE_ENABLE = 0x06
CMD_READ_STATUS = 0x05
CMD_CHIP_ERASE = 0xC7
CMD_PAGE_PROGRAM = 0x02
CMD_FAST_READ = 0x0B
CMD_READ_JEDEC_ID = 0x9F
STATUS_WIP = 0x01

PAGE_SIZE = 256
READ_CHUNK = 1024
MAX_ADDRESSABLE_BYTES = 1 << 24   # 3-byte addresses

DEFAULT_RETRIES = 10
SPI_RETRY_DELAY = 1.0
FLASH_RESTART_DELAY = 2.0
MAX_FLASH_ATTEMPTS = 3
ERASE_TIMEOUT_SECONDS = 400.0
PAGE_PROGRAM_TIMEOUT_SECONDS = 5.0


class TransferFailed(Exception):
    """An SPI transfer kept failing after every retry."""

    def __init__(self, description: str, attempts: int, reason: str):
        super().__init__(f"{description} failed after {attempts} attempts: {reason}")
        self.description = description
        self.attempts = attempts
        self.reason = reason


@dataclass(frozen=True)
class JedecId:
    manufacturer: int
    memory_type: int
    capacity: int

    @property
    def responded(self) -> bool:
        raw = (self.manufacturer, self.memory_type, self.capacity)
        return raw != (0, 0, 0) and raw != (0xFF, 0xFF, 0xFF)

    @property
    def size_bytes(self) -> Optional[int]:
        """Flash size from the capacity byte (2**N bytes), when it looks valid."""
        if 0x10 <= self.capacity <= 0x22:
            return 1 << self.capacity
        return None

    def __str__(self) -> str:
        return f"{self.manufacturer:02X} {self.memory_type:02X} {self.capacity:02X}"


def format_size(size: int) -> str:
    if size >= 1 << 20 and size % (1 << 20) == 0:
        return f"{size >> 20} MiB"
    if size >= 1 << 10 and size % (1 << 10) == 0:
        return f"{size >> 10} KiB"
    return f"{size:,} bytes"


def first_mismatch(expected: bytes, actual: bytes) -> Optional[int]:
    for offset in range(min(len(expected), len(actual))):
        if expected[offset] != actual[offset]:
            return offset
    if len(expected) != len(actual):
        return min(len(expected), len(actual))
    return None


class SpiFlash:
    """Flash commands over a transport, with the script's per-transfer retries."""

    def __init__(self, transport, retries: int = DEFAULT_RETRIES, *,
                 warn: Callable[[str], None] = lambda _m: None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        if retries < 1:
            raise ValueError("retries must be at least 1")
        self.transport = transport
        self.retries = retries
        self.warn = warn
        self.sleep = sleep
        self.clock = clock

    def transfer(self, data_out: bytes, description: str, read: bool = False,
                 before_retry: Optional[Callable[[], None]] = None) -> bytes:
        """Send one SPI transfer, retrying a failed or short transfer.

        before_retry runs before each resend; write commands use it to send
        Write Enable again.
        """
        expected = len(data_out)
        reason = "no response"
        for attempt in range(1, self.retries + 1):
            if attempt > 1 and before_retry is not None:
                before_retry()
            try:
                count, data_in = self.transport.spi_transfer(data_out, read)
            except Exception as error:  # e.g. the USB device disappeared mid-call
                count, data_in = None, b""
                reason = f"raised {error}"
            if count == expected:
                if attempt > 1:
                    self.warn(f"{description} succeeded after {attempt} attempts.")
                return data_in
            if count is not None and count < 0:
                reason = self.transport.status_string(count)
            elif count is not None:
                reason = f"transferred {count} of {expected} bytes"
            self.warn(f"{description} failed (attempt {attempt}/{self.retries}): {reason}")
            if attempt < self.retries:
                self.sleep(SPI_RETRY_DELAY)
        raise TransferFailed(description, self.retries, reason)

    def read_jedec_id(self) -> JedecId:
        data = self.transfer(bytes([CMD_READ_JEDEC_ID, 0, 0, 0]), "Read flash JEDEC ID", read=True)
        return JedecId(data[1], data[2], data[3])

    def wait_ready(self, description: str, timeout: float) -> None:
        deadline = self.clock() + timeout
        while True:
            status = self.transfer(bytes([CMD_READ_STATUS, 0]), "Read flash status", read=True)
            if not status[1] & STATUS_WIP:
                return
            if self.clock() >= deadline:
                raise TransferFailed(description, 1, f"the flash stayed busy for {timeout:.0f} s")
            self.sleep(0.001)

    def write_enable(self, description: str = "Write Enable") -> None:
        self.transfer(bytes([CMD_WRITE_ENABLE]), description)

    def _rearm(self, description: str, timeout: float) -> Callable[[], None]:
        """Before resending a write command: let any partial write finish, then Write Enable."""
        def rearm():
            self.wait_ready(description, timeout)
            self.write_enable(f"Write Enable before retrying {description[0].lower()}{description[1:]}")
        return rearm

    def chip_erase(self) -> None:
        self.write_enable("Write Enable before chip erase")
        self.transfer(bytes([CMD_CHIP_ERASE]), "Chip Erase",
                      before_retry=self._rearm("Chip Erase", ERASE_TIMEOUT_SECONDS))
        self.wait_ready("Chip Erase", ERASE_TIMEOUT_SECONDS)

    def program(self, data: bytes, on_progress: Callable[[int], None] = lambda _n: None) -> None:
        written = 0
        while written < len(data):
            address = written
            page = data[address:address + PAGE_SIZE]
            self.write_enable(f"Write Enable before page 0x{address:06X}")
            command = bytes([CMD_PAGE_PROGRAM, (address >> 16) & 0xFF, (address >> 8) & 0xFF, address & 0xFF])
            # A cut-short page write may have programmed part of the page; resending
            # the same bytes is safe, as NOR programming only clears bits.
            self.transfer(command + page, f"Page write at address 0x{address:06X}",
                          before_retry=self._rearm(f"Page write at address 0x{address:06X}",
                                                   PAGE_PROGRAM_TIMEOUT_SECONDS))
            self.wait_ready(f"Page write at address 0x{address:06X}", PAGE_PROGRAM_TIMEOUT_SECONDS)
            # Advance only after the page is programmed.
            written += len(page)
            on_progress(written)

    def read(self, length: int, on_progress: Callable[[int], None] = lambda _n: None) -> bytes:
        result = bytearray()
        address = 0
        while address < length:
            size = min(READ_CHUNK, length - address)
            command = bytes([CMD_FAST_READ, (address >> 16) & 0xFF, (address >> 8) & 0xFF, address & 0xFF, 0])
            data = self.transfer(command + bytes(size), f"Flash read at address 0x{address:06X}", read=True)
            result += data[5:5 + size]
            address += size
            on_progress(address)
        return bytes(result)


class NullReporter:
    """Reporter interface used by :func:`program_flash`; prints nothing."""

    @contextmanager
    def stage(self, index: int, total: int, label: str):
        yield

    @contextmanager
    def progress(self, index: int, total: int, label: str, size: int):
        yield lambda _n: None

    def info(self, text: str) -> None:
        pass

    def warn(self, text: str) -> None:
        pass


def _wiring_hint():
    return [
        "Check that the board is powered on and the Aardvark is wired to the SPI header.",
        "On a Modalix DevKit, MISO and MOSI are on opposite pins for SoM Rev 1 and Rev 2.",
        f"Wiring: {WIRING_URL}",
    ]


@dataclass
class ProgramResult:
    jedec: JedecId
    attempts: int
    verified: bool


def program_flash(transport, data: bytes, *, verify: bool = True, retries: int = DEFAULT_RETRIES,
                  reporter=None, sleep: Callable[[float], None] = time.sleep,
                  clock: Callable[[], float] = time.monotonic) -> ProgramResult:
    """Erase, write and (optionally) verify ``data`` at address 0.

    The transport must already be open and configured. It is always restored
    (mux back to the SoC, core out of reset) and closed before this returns
    or raises, including on Ctrl-C.
    """
    reporter = reporter or NullReporter()
    flash = SpiFlash(transport, retries, warn=reporter.warn, sleep=sleep, clock=clock)
    total = 4 if verify else 3
    erased = False
    stage = "Entering recovery mode"
    try:
        with reporter.stage(1, total, "Entering recovery mode"):
            transport.enter_programming_mode()
            try:
                jedec = flash.read_jedec_id()
            except TransferFailed as failure:
                raise SpiFlashError(
                    f"The Aardvark could not read the SPI flash: {failure.reason}.", _wiring_hint()
                ) from failure
            if not jedec.responded:
                raise SpiFlashError(
                    f"No response from the SPI flash (JEDEC ID reads {jedec}).", _wiring_hint()
                )
            limit = min(jedec.size_bytes or MAX_ADDRESSABLE_BYTES, MAX_ADDRESSABLE_BYTES)
            if len(data) > limit:
                raise SpiFlashError(
                    f"The image ({len(data):,} bytes) is larger than the SPI flash ({format_size(limit)}).",
                    "Check that you selected the right troot_blob.be for this board. The flash was not changed.",
                )
        size_text = format_size(jedec.size_bytes) if jedec.size_bytes else "unknown size"
        reporter.info(f"Flash JEDEC ID {jedec}, {size_text}")

        attempt = 1
        while True:
            try:
                stage = "Erasing the flash"
                with reporter.stage(2, total, "Erasing flash"):
                    erased = True
                    flash.chip_erase()
                stage = "Writing the flash"
                with reporter.progress(3, total, "Writing", len(data)) as update:
                    flash.program(data, update)
                break
            except TransferFailed as failure:
                if attempt >= MAX_FLASH_ATTEMPTS:
                    raise FlashIncompleteError(
                        f"{stage} failed: {failure.description} kept failing after {failure.attempts} "
                        f"retries, in each of {attempt} attempts ({failure.reason}).",
                        _wiring_hint()[:1] + [
                            "Then run this command again before you power off the board.",
                        ],
                    ) from failure
                reporter.warn(
                    f"{stage} failed ({failure}). Reopening the Aardvark and restarting from chip erase "
                    f"(attempt {attempt + 1} of {MAX_FLASH_ATTEMPTS})."
                )
                stage = "Reopening the Aardvark"
                try:
                    transport.restart(FLASH_RESTART_DELAY)
                except SpiFlashError as error:
                    raise FlashIncompleteError(error.message, error.hint_lines) from error
                attempt += 1

        if verify:
            stage = "Verifying the flash"
            with reporter.progress(4, total, "Verifying", len(data)) as update:
                try:
                    readback = flash.read(len(data), update)
                except TransferFailed as failure:
                    raise FlashIncompleteError(
                        f"Verifying the flash failed: {failure}.",
                        "Run this command again. Do not power off and use this board until it passes.",
                    ) from failure
            offset = first_mismatch(data, readback)
            if offset is not None:
                raise FlashIncompleteError(
                    f"Verify failed: the flash differs from the image at offset 0x{offset:06X}.",
                    "Run this command again. Do not power off and use this board until it passes.",
                )
        return ProgramResult(jedec=jedec, attempts=attempt, verified=verify)
    except AdapterDisconnected as error:
        if erased:
            raise FlashIncompleteError(
                "The Aardvark was disconnected during programming.",
                "Reconnect it and run this command again before you power off the board.",
            ) from error
        raise SpiFlashError(
            "The Aardvark was disconnected.",
            "Reconnect it and run this command again. The flash was not changed.",
        ) from error
    except KeyboardInterrupt:
        if erased:
            raise FlashIncompleteError(f"Programming was interrupted while {stage[0].lower() + stage[1:]}.")
        raise SpiFlashError(
            "Programming was cancelled before the flash was changed.",
            "The board is unchanged. Run this command again when you are ready.",
        )
    finally:
        transport.restore_board()
        transport.close()
