"""A fake aardvark_py module driving a simulated SPI NOR flash.

The fake mirrors the aardvark_py call signatures sima-cli uses, so the
programmer, transport and error mapping run unchanged against it.
"""
from array import array
from types import SimpleNamespace


class SimulatedFlash:
    """SPI NOR with WEL/WIP, chip erase, page program and fast read (3-byte addresses)."""

    def __init__(self, size=1 << 20, jedec=(0xEF, 0x40, 0x14)):
        self.memory = bytearray(b"\xA5" * size)  # not erased: proves erase happens
        self.jedec = jedec
        self.write_enabled = False
        self.busy_polls = 0
        self.erases = 0
        self.connected = True   # FORCE_RECOVERY low connects the flash
        self.corrupt_offset = None

    def transfer(self, out):
        if not out:
            return b""
        if not self.connected:
            return bytes([0xFF] * len(out))
        command = out[0]
        response = bytearray(len(out))
        if self.busy_polls and command in (0x06, 0x02, 0xC7):
            return bytes(response)   # like real NOR: ignored while a write is in progress
        if command == 0x9F:
            response[1:4] = bytes(self.jedec)
        elif command == 0x06:
            self.write_enabled = True
        elif command == 0x05:
            response[1] = 0x01 if self.busy_polls > 0 else 0x00
            if self.busy_polls:
                self.busy_polls -= 1
        elif command == 0xC7:
            if self.write_enabled:
                self.memory[:] = b"\xFF" * len(self.memory)
                self.erases += 1
                self.busy_polls = 3
            self.write_enabled = False
        elif command == 0x02:
            address = (out[1] << 16) | (out[2] << 8) | out[3]
            if self.write_enabled:
                for index, value in enumerate(out[4:]):
                    self.memory[address + index] &= value   # NOR: program only clears bits
                self.busy_polls = 1
            self.write_enabled = False
        elif command == 0x0B:
            address = (out[1] << 16) | (out[2] << 8) | out[3]
            data = self.memory[address:address + len(out) - 5]
            if self.corrupt_offset is not None and address <= self.corrupt_offset < address + len(data):
                data = bytearray(data)
                data[self.corrupt_offset - address] ^= 0xFF
            response[5:] = data
        return bytes(response)


class FakeAardvarkApi:
    AA_CONFIG_SPI_GPIO = 0x01
    AA_TARGET_POWER_NONE = 0x00
    AA_SPI_BITORDER_MSB = 0
    AA_GPIO_SCL = 0x01
    AA_GPIO_SDA = 0x02
    AA_LIBRARY_LOADED = True

    def __init__(self, flash=None, ports=((0, 2238123456),), open_status=None, firmware=0x0333):
        self.flash = flash or SimulatedFlash()
        self.ports = list(ports)            # (raw port incl. 0x8000 flag, unique id)
        self.open_status = open_status      # force aa_open_ext to fail with this status
        self.firmware = firmware
        self.gpio_log = []
        self.open_handles = set()
        self.opens = 0
        self.closes = 0
        # per-transfer results: None = ok, int = status, "raise", or ("short", n): only the
        # first n bytes reach the flash before chip select is released, or ("sent", status):
        # the whole transfer reaches the flash but the adapter reports status.
        self.fail_plan = []
        self.gpio_fail_values = set()       # aa_gpio_set values that return -6 instead
        self.interrupt_on_page = None
        self.unplug_on_page = None
        self.pages_written = 0

    # -- general ----------------------------------------------------------
    def array_u08(self, n):
        return array("B", [0] * n)

    def aa_find_devices_ext(self, devices, ids):
        ports = array("H", [port for port, _ in self.ports])
        uids = array("I", [uid for _, uid in self.ports])
        return len(self.ports), ports, uids

    def aa_open_ext(self, port):
        version = SimpleNamespace(software=0x0528, firmware=self.firmware, hardware=0x0150,
                                  sw_req_by_fw=0x0500, fw_req_by_sw=0x0333, api_req_by_sw=0x0528)
        ext = SimpleNamespace(version=version, features=0x1B)
        if self.open_status is not None:
            return self.open_status, ext
        if not any((raw & 0x7FFF) == port for raw, _ in self.ports):
            return -7, ext
        self.opens += 1
        handle = 100 + self.opens
        self.open_handles.add(handle)
        return handle, ext

    def aa_unique_id(self, handle):
        return self.ports[0][1] if self.ports else 0

    def aa_close(self, handle):
        self.closes += 1
        self.open_handles.discard(handle)
        return 1

    def aa_status_string(self, status):
        return {-6: "AA_COMMUNICATION_ERROR", -202: "AA_SPI_WRITE_ERROR"}.get(status, "AA_ERROR")

    def aa_configure(self, handle, config):
        return config

    def aa_target_power(self, handle, mask):
        return mask

    def aa_spi_configure(self, handle, polarity, phase, order):
        return 0

    def aa_spi_bitrate(self, handle, khz):
        return khz

    def aa_gpio_direction(self, handle, mask):
        return 0

    def aa_gpio_set(self, handle, value):
        if handle not in self.open_handles:
            raise RuntimeError("invalid handle")
        if value in self.gpio_fail_values:
            return -6   # AA_COMMUNICATION_ERROR, reported as a return code like the real API
        self.gpio_log.append(value)
        # SDA low = FORCE_RECOVERY asserted = mux connects flash to the Aardvark.
        self.flash.connected = not (value & self.AA_GPIO_SDA)
        return 0

    # -- SPI --------------------------------------------------------------
    def aa_spi_write(self, handle, data_out, data_in):
        if handle not in self.open_handles:
            return -9, data_in
        out = bytes(data_out)
        if out and out[0] == 0x02:
            if self.unplug_on_page is not None and self.pages_written == self.unplug_on_page:
                self.ports = []
                self.open_handles.clear()
                return -6, data_in
            if self.interrupt_on_page is not None and self.pages_written == self.interrupt_on_page:
                raise KeyboardInterrupt()
        if self.fail_plan:
            planned = self.fail_plan.pop(0)
            if planned == "raise":
                raise OSError("usb gone")
            if isinstance(planned, tuple) and planned[0] == "short":
                self.flash.transfer(out[:planned[1]])
                return planned[1], data_in
            if isinstance(planned, tuple) and planned[0] == "sent":
                self.flash.transfer(out)
                return planned[1], data_in
            if planned is not None:
                return planned, data_in
        response = self.flash.transfer(out)
        if out and out[0] == 0x02:
            self.pages_written += 1
        if isinstance(data_in, int):
            return len(out), array("B")
        return len(out), array("B", response)
