"""Third-party prerequisites for the Total Phase Aardvark adapter.

What each host needs, and who installs it:

* Every host: the Aardvark Software API library. sima-cli installs Total
  Phase's own ``aardvark_py`` package from PyPI after asking (or with ``-y``).
  sima-cli does not bundle the library: Total Phase licenses it, and it may
  only be used with Total Phase hardware.
* Windows: the Total Phase USB driver. Total Phase distributes it only from
  their website, behind a login, so the user installs it. It must be
  installed before the adapter is plugged in.
* macOS: no driver and no permission setup. Total Phase publishes the
  library for Intel Macs only, so on Apple Silicon sima-cli must run under
  an Intel Python (Rosetta 2) unless Total Phase supplied a native build.
* Linux: no kernel driver, but a udev rule so the adapter can be opened
  without root. sima-cli offers to install the rule with sudo; it never
  suggests running sima-cli itself as root.
"""
import importlib
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional, Tuple

import click

from sima_cli.update.spi_flash.errors import SpiFlashError
from sima_cli.update.spi_flash.host import HostInfo

AARDVARK_PACKAGE = "aardvark_py"
AARDVARK_REQUIREMENT = "aardvark_py>=5.40"

# USB ID of the Aardvark I2C/SPI Host Adapter (usb.ids: "Total Phase Aardvark
# I2C/SPI Host Adapter"). The vendor ID is FTDI's; the product ID is Total Phase's.
AARDVARK_USB_VENDOR = "0403"
AARDVARK_USB_PRODUCT = "e0d0"

# Hosts for which Total Phase publishes an aardvark_py wheel on PyPI.
PYPI_WHEEL_HOSTS = {
    ("Windows", "x86_64"), ("Windows", "x86"),
    ("Darwin", "x86_64"),
    ("Linux", "x86_64"), ("Linux", "x86"),
}

WINDOWS_DRIVER_PAGE = "https://www.totalphase.com/products/usb-drivers-windows/"
AARDVARK_DOWNLOADS_PAGE = "https://www.totalphase.com/products/aardvark-i2cspi/"

UDEV_RULE_PATH = Path("/etc/udev/rules.d/99-totalphase.rules")
UDEV_RULE = (
    "# Total Phase Aardvark I2C/SPI Host Adapter: allow non-root access (installed by sima-cli)\n"
    f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{AARDVARK_USB_VENDOR}", '
    f'ATTR{{idProduct}}=="{AARDVARK_USB_PRODUCT}", MODE="0666"\n'
)

SYSFS_USB_DEVICES = Path("/sys/bus/usb/devices")
DEV_BUS_USB = Path("/dev/bus/usb")


# ---------------------------------------------------------------------------
# Aardvark Software API (aardvark_py)
# ---------------------------------------------------------------------------

def _import_aardvark() -> Tuple[Optional[object], Optional[str], bool]:
    """Import aardvark_py.

    Returns (module, problem, installed). aardvark_py calls sys.exit() when its
    native library cannot load, so SystemExit is trapped here, not propagated.
    """
    try:
        module = importlib.import_module(AARDVARK_PACKAGE)
    except ImportError as error:
        if isinstance(error, ModuleNotFoundError) and error.name == AARDVARK_PACKAGE:
            return None, None, False
        return None, str(error), True
    except SystemExit as error:
        return None, str(error.code or error), True
    except Exception as error:  # OSError from a broken .so/.dll, for example
        return None, str(error), True
    if not getattr(module, "AA_LIBRARY_LOADED", False):
        return None, (
            "the aardvark_py Python module and its native library have incompatible versions"
        ), True
    return module, None, True


def _manual_install_lines(host: HostInfo):
    python = sys.executable or "python"
    quoted = f'"{python}"' if host.system == "Windows" else shlex.quote(python)
    return [
        f'Install it with:  {quoted} -m pip install "{AARDVARK_REQUIREMENT}"',
        'or install sima-cli with the extra:  pip install "sima-cli[aardvark]"',
    ]


def _is_apple_silicon(host: HostInfo) -> bool:
    return host.system == "Darwin" and host.machine == "arm64"


def _apple_silicon_lines():
    return [
        "Total Phase publishes aardvark_py for Intel Macs only, and this Python runs natively",
        "on Apple Silicon. Run sima-cli with an Intel Python under Rosetta 2 instead:",
        "  softwareupdate --install-rosetta --agree-to-license   (once, if Rosetta is missing)",
        "  arch -x86_64 /usr/bin/python3 -m venv ~/sima-cli-x86",
        '  arch -x86_64 ~/sima-cli-x86/bin/python -m pip install "sima-cli[aardvark]"',
        "  arch -x86_64 ~/sima-cli-x86/bin/python -m sima_cli update --spi-flash ...",
        "Or, if Total Phase has given you the Aardvark Software API for Apple Silicon, add its",
        "python folder (aardvark_py.py and the aardvark library) to PYTHONPATH.",
    ]


def _unsupported_library_host(host: HostInfo) -> SpiFlashError:
    if _is_apple_silicon(host):
        return SpiFlashError(
            "The Total Phase Aardvark library is not available for Apple Silicon Python.",
            _apple_silicon_lines(),
        )
    return SpiFlashError(
        f"The Total Phase Aardvark library is not available for {host.os_name} {host.machine}.",
        [
            "Total Phase publishes aardvark_py for Windows and Linux on x86 and x86_64, and for",
            "Intel Macs, only.",
            "Run this command on an x86_64 Windows, macOS or Linux PC, or, if Total Phase has given you",
            "the Aardvark Software API for this host, add its python folder (aardvark_py.py and",
            "the aardvark library) to PYTHONPATH and run this command again.",
        ],
    )


def _pip_install(requirement: str) -> Tuple[bool, str]:
    command = [sys.executable, "-m", "pip", "install", "--upgrade", requirement]
    if sys.platform == "darwin" and platform.machine() == "x86_64" and shutil.which("arch"):
        # Under Rosetta a universal Python could start pip natively on arm64,
        # which would then look for an arm64 wheel that does not exist.
        command = ["arch", "-x86_64"] + command
    try:
        completed = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as error:
        return False, str(error)
    output = (completed.stdout or "") + (completed.stderr or "")
    return completed.returncode == 0, output


def ensure_aardvark_api(
    host: HostInfo,
    auto_confirm: bool,
    *,
    importer: Callable[[], Tuple[Optional[object], Optional[str], bool]] = _import_aardvark,
    installer: Callable[[str], Tuple[bool, str]] = _pip_install,
):
    """Return the aardvark_py module, installing it after asking if needed."""
    module, problem, installed = importer()
    if module is not None:
        return module

    if installed:
        if (host.system, host.machine) in PYPI_WHEEL_HOSTS:
            python = sys.executable or "python"
            lines = [
                "Reinstall it, then run this command again:",
                f'  "{python}" -m pip install --force-reinstall "{AARDVARK_REQUIREMENT}"',
            ]
        elif _is_apple_silicon(host):
            lines = _apple_silicon_lines()
        else:
            lines = [
                f"Use the Aardvark Software API built for {host.os_name} {host.machine} from",
                f"{AARDVARK_DOWNLOADS_PAGE} (Downloads), or run this command on an x86_64 PC.",
            ]
        raise SpiFlashError(
            f"The Total Phase Aardvark library is installed but could not be loaded: {problem}",
            lines,
        )

    if (host.system, host.machine) not in PYPI_WHEEL_HOSTS:
        raise _unsupported_library_host(host)

    click.echo("The Total Phase Aardvark Software API (aardvark_py) is required to drive the adapter.")
    click.echo("It is published on PyPI by Total Phase under the Total Phase License, and may be used")
    click.echo("only with Total Phase hardware.")
    if not auto_confirm and not click.confirm(
        f"Install {AARDVARK_REQUIREMENT} into this Python environment now?", default=True
    ):
        raise SpiFlashError(
            "The Total Phase Aardvark library is not installed.", _manual_install_lines(host)
        )

    click.echo(f"⬇️  Installing {AARDVARK_REQUIREMENT} ...")
    ok, output = installer(AARDVARK_REQUIREMENT)
    if not ok:
        tail = [line for line in output.strip().splitlines() if line.strip()][-3:]
        raise SpiFlashError(
            "Installing the Total Phase Aardvark library failed.",
            ([f"pip: {line}" for line in tail] if tail else []) + _manual_install_lines(host),
        )
    importlib.invalidate_caches()
    module, problem, _ = importer()
    if module is None:
        raise SpiFlashError(
            "The Total Phase Aardvark library was installed but could not be loaded"
            + (f": {problem}" if problem else "."),
            "Run this command again. If it fails again, reinstall it: " + _manual_install_lines(host)[0],
        )
    click.echo("✅ Installed the Total Phase Aardvark library.")
    return module


# ---------------------------------------------------------------------------
# Windows USB driver
# ---------------------------------------------------------------------------

def windows_driver_missing_error() -> SpiFlashError:
    return SpiFlashError(
        "The Total Phase USB driver is not installed.",
        [
            "sima-cli cannot install it for you: Total Phase distributes it only from their website.",
            f'1. Download "USB Drivers - Windows" from {WINDOWS_DRIVER_PAGE}',
            "   (a free Total Phase account is required).",
            "2. Run the installer, then unplug and replug the Aardvark.",
            "3. Run this command again.",
        ],
    )


def windows_usb_device_state(runner=subprocess.run) -> Optional[str]:
    """Return how Windows sees a plugged-in Aardvark: None, "started" or "problem".

    Without the Total Phase driver the adapter still enumerates in Plug and
    Play (as an unknown device with its USB ID) but has no working driver.
    Returns None if no Aardvark is connected or pnputil cannot tell.
    """
    try:
        completed = runner(
            ["pnputil", "/enum-devices", "/connected"],
            capture_output=True, text=True, check=False,
        )
    except (OSError, ValueError):
        return None
    if completed.returncode != 0:
        return None
    usb_id = f"VID_{AARDVARK_USB_VENDOR}&PID_{AARDVARK_USB_PRODUCT}".upper()
    found = None
    for block in (completed.stdout or "").replace("\r\n", "\n").split("\n\n"):
        if usb_id not in block.upper():
            continue
        status_lines = [
            line.split(":", 1)[1].strip().lower()
            for line in block.splitlines()
            if line.strip().lower().startswith("status:") and ":" in line
        ]
        has_driver = any(
            line.strip().lower().startswith("driver name:") for line in block.splitlines()
        )
        if status_lines and status_lines[0] == "started" and has_driver:
            found = "started"
        else:
            return "problem"
    return found


# ---------------------------------------------------------------------------
# Linux udev permissions
# ---------------------------------------------------------------------------

def linux_aardvark_device_nodes(sysfs_root: Path = SYSFS_USB_DEVICES, dev_root: Path = DEV_BUS_USB):
    """Return the /dev/bus/usb nodes of connected Aardvark adapters."""
    nodes = []
    try:
        entries = sorted(sysfs_root.iterdir())
    except OSError:
        return nodes
    for entry in entries:
        try:
            vendor = (entry / "idVendor").read_text().strip().lower()
            product = (entry / "idProduct").read_text().strip().lower()
            if vendor != AARDVARK_USB_VENDOR or product != AARDVARK_USB_PRODUCT:
                continue
            bus = int((entry / "busnum").read_text().strip())
            device = int((entry / "devnum").read_text().strip())
        except (OSError, ValueError):
            continue
        nodes.append(dev_root / f"{bus:03d}" / f"{device:03d}")
    return nodes


def inaccessible_linux_nodes(nodes, access=os.access):
    return [node for node in nodes if node.exists() and not access(str(node), os.R_OK | os.W_OK)]


def udev_install_commands():
    rule = UDEV_RULE.splitlines()[-1]
    return [
        f"echo '{rule}' | sudo tee {UDEV_RULE_PATH}",
        f"sudo chmod 644 {UDEV_RULE_PATH}",
        "sudo udevadm control --reload-rules && sudo udevadm trigger",
    ]


def linux_permission_error(rule_present: bool) -> SpiFlashError:
    if rule_present:
        return SpiFlashError(
            "This user does not have permission to open the Aardvark adapter.",
            [
                f"The udev rule {UDEV_RULE_PATH} is installed. Unplug and replug the Aardvark,",
                "then run this command again. If that does not help, check that the rule matches",
                f"USB ID {AARDVARK_USB_VENDOR}:{AARDVARK_USB_PRODUCT} (see `lsusb`). Do not run sima-cli as root.",
            ],
        )
    return SpiFlashError(
        "This user does not have permission to open the Aardvark adapter.",
        ["Install the Total Phase udev rule, then unplug and replug the Aardvark:"]
        + [f"  {command}" for command in udev_install_commands()]
        + ["Do not run sima-cli as root."],
    )


def _install_udev_rule(runner=subprocess.run) -> bool:
    if not shutil.which("sudo"):
        return False
    with tempfile.NamedTemporaryFile("w", suffix=".rules", delete=False) as handle:
        handle.write(UDEV_RULE)
        staged = handle.name
    try:
        steps = [
            ["sudo", "install", "-m", "644", staged, str(UDEV_RULE_PATH)],
            ["sudo", "udevadm", "control", "--reload-rules"],
            ["sudo", "udevadm", "trigger", "--subsystem-match=usb",
             f"--attr-match=idVendor={AARDVARK_USB_VENDOR}"],
            ["sudo", "udevadm", "settle"],
        ]
        for step in steps:
            if runner(step, check=False).returncode != 0:
                return False
        return True
    except OSError:
        return False
    finally:
        try:
            os.unlink(staged)
        except OSError:
            pass


def ensure_linux_usb_access(
    auto_confirm: bool,
    *,
    nodes_finder=linux_aardvark_device_nodes,
    access=os.access,
    rule_path: Path = UDEV_RULE_PATH,
    installer=_install_udev_rule,
    sleep=time.sleep,
) -> None:
    """Make connected Aardvark adapters usable without root, offering the udev rule."""
    blocked = inaccessible_linux_nodes(nodes_finder(), access)
    if not blocked:
        return
    if rule_path.exists():
        raise linux_permission_error(rule_present=True)

    click.echo("Linux needs a udev rule so this user can open the Aardvark adapter without root.")
    if not auto_confirm and not click.confirm(
        f"Install {rule_path} now? This runs sudo and may ask for your password.", default=True
    ):
        raise linux_permission_error(rule_present=False)
    if not installer():
        raise linux_permission_error(rule_present=False)
    click.echo(f"✅ Installed {rule_path}.")

    for _ in range(10):
        if not inaccessible_linux_nodes(nodes_finder(), access):
            return
        sleep(0.5)
    raise SpiFlashError(
        "The udev rule is installed, but this user still cannot open the Aardvark adapter.",
        "Unplug and replug the Aardvark, then run this command again.",
    )
