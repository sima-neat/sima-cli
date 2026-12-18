"""Decide whether this host may program the tRoot SPI flash.

Windows, macOS and Linux PCs are supported: Total Phase ships the Aardvark
Software API for all three. WSL cannot see the adapter without usbipd, and a
DevKit cannot program its own flash.
"""
import platform
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from sima_cli.update.spi_flash.errors import SpiFlashError

_ARCH_ALIASES = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "x64": "x86_64",
    "i386": "x86",
    "i686": "x86",
    "x86": "x86",
    "aarch64": "arm64",
    "arm64": "arm64",
}


@dataclass(frozen=True)
class HostInfo:
    system: str        # "Windows", "Linux", "Darwin", ...
    machine: str       # normalized: "x86_64", "x86", "arm64", or the raw value
    description: str   # for the summary, e.g. "Windows 11 (x86_64)"
    is_wsl: bool = False
    rosetta: bool = False  # an Intel (x86_64) Python running on Apple Silicon

    @property
    def os_name(self) -> str:
        return {"Darwin": "macOS"}.get(self.system, self.system or "this OS")


def normalize_machine(machine: str) -> str:
    return _ARCH_ALIASES.get((machine or "").strip().lower(), (machine or "unknown").strip() or "unknown")


def _is_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/version").read_text(errors="ignore").lower()
    except OSError:
        return False


def _windows_name() -> str:
    try:
        build = sys.getwindowsversion().build  # type: ignore[attr-defined]
    except AttributeError:
        build = 0
    # platform.release() reports "10" on Windows 11 with older Pythons.
    release = platform.release() or ""
    if release == "10" and build >= 22000:
        release = "11"
    return f"Windows {release}".strip()


def _running_under_rosetta(runner=None) -> bool:
    try:
        completed = (runner or subprocess.run)(
            ["sysctl", "-n", "sysctl.proc_translated"], capture_output=True, text=True, check=False
        )
    except (OSError, ValueError):
        return False
    return completed.returncode == 0 and (completed.stdout or "").strip() == "1"


def _linux_name() -> str:
    try:
        for line in Path("/etc/os-release").read_text(errors="ignore").splitlines():
            if line.startswith("PRETTY_NAME="):
                name = line.split("=", 1)[1].strip().strip('"')
                if name:
                    return name
    except OSError:
        pass
    return "Linux"


def detect_host() -> HostInfo:
    system = platform.system()
    machine = normalize_machine(platform.machine())
    is_wsl = system == "Linux" and _is_wsl()
    rosetta = system == "Darwin" and machine == "x86_64" and _running_under_rosetta()
    if system == "Windows":
        name = _windows_name()
    elif system == "Linux":
        name = _linux_name() + (" on WSL" if is_wsl else "")
    elif system == "Darwin":
        name = f"macOS {platform.mac_ver()[0]}".strip()
    else:
        name = system or "Unknown OS"
    arch = f"{machine} under Rosetta" if rosetta else machine
    return HostInfo(
        system=system, machine=machine, description=f"{name} ({arch})", is_wsl=is_wsl, rosetta=rosetta
    )


def check_host(host: HostInfo, env_type: str) -> None:
    """Stop before any download when this machine cannot program the flash."""
    if env_type == "board":
        raise SpiFlashError(
            "--spi-flash runs on a PC, not on a DevKit.",
            "Run this command on a Windows, macOS or Linux PC connected to the Aardvark adapter.",
        )
    if host.is_wsl:
        raise SpiFlashError(
            "--spi-flash cannot reach the Aardvark adapter from WSL.",
            [
                "USB devices are not visible inside WSL by default.",
                "Install sima-cli on Windows itself and run this command from PowerShell.",
            ],
        )
    if host.system not in ("Windows", "Darwin", "Linux"):
        raise SpiFlashError(
            "--spi-flash is supported only on Windows, macOS and Linux hosts.",
            "Run this command on a Windows, macOS or Linux PC connected to the Aardvark adapter.",
        )
