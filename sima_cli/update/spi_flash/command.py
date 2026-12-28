"""``sima-cli update --spi-flash``: program the tRoot SPI flash through an Aardvark.

Order matters. Nothing is downloaded until the host, the Aardvark library,
the USB driver or udev rule, and the adapter all check out; nothing touches
the board until the user confirms.
"""
import time
import traceback
from contextlib import contextmanager
from typing import Optional

import click
from rich.console import Console
from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn, TimeRemainingColumn

from sima_cli.update.spi_flash import aardvark as aardvark_module
from sima_cli.update.spi_flash import prereqs
from sima_cli.update.spi_flash.errors import WIRING_URL, SpiFlashError
from sima_cli.update.spi_flash.host import check_host, detect_host
from sima_cli.update.spi_flash.image import fetch_release_image, load_user_file
from sima_cli.update.spi_flash.programmer import DEFAULT_RETRIES, program_flash

SECURE_BOOT_WARNING = (
    "sima-cli does not check secure-boot signatures. "
    "A blob signed with the wrong key can stop this board from booting."
)
STAGE_WIDTH = 34


class ConsoleReporter:
    """Numbered stages, one line each, with progress bars for long steps."""

    def __init__(self, console: Optional[Console] = None):
        self.console = console or Console(highlight=False)
        self._progress = None

    def _line(self, index: int, total: int, label: str, outcome: str) -> None:
        prefix = f"[{index}/{total}] {label} "
        self.console.print(f"{prefix:.<{STAGE_WIDTH}} {outcome}", markup=False)

    @contextmanager
    def stage(self, index: int, total: int, label: str):
        start = time.monotonic()
        with self.console.status(f"[{index}/{total}] {label} ...", spinner="dots"):
            try:
                yield
            except BaseException:
                self._line(index, total, label, "failed")
                raise
        self._line(index, total, label, f"done ({time.monotonic() - start:.1f} s)")

    @contextmanager
    def progress(self, index: int, total: int, label: str, size: int):
        start = time.monotonic()
        if not self.console.is_terminal:
            # Logs and pipes get one line per stage, without a live bar.
            try:
                yield lambda _done: None
            except BaseException:
                self._line(index, total, label, "failed")
                raise
            self._line(index, total, label, f"done ({time.monotonic() - start:.1f} s)")
            return
        progress = Progress(
            TextColumn(f"[{index}/{total}] {label}"),
            BarColumn(bar_width=24),
            TaskProgressColumn(),
            TimeRemainingColumn(),
            console=self.console,
            transient=True,
        )
        task = progress.add_task(label, total=size)
        self._progress = progress
        progress.start()
        try:
            yield lambda done: progress.update(task, completed=done)
        except BaseException:
            progress.stop()
            self._progress = None
            self._line(index, total, label, "failed")
            raise
        progress.stop()
        self._progress = None
        self._line(index, total, label, f"done ({time.monotonic() - start:.1f} s)")

    def info(self, text: str) -> None:
        self.console.print(f"      {text}", markup=False, style="dim", soft_wrap=True)

    def warn(self, text: str) -> None:
        console = self._progress.console if self._progress is not None else self.console
        console.print(f"   ⚠️  {text}", markup=False, style="yellow", soft_wrap=True)


def _print_summary(host, transport, image) -> None:
    click.echo("")
    click.secho("tRoot SPI flash programming", bold=True)
    rows = [
        ("Host", host.description),
        ("Adapter", transport.describe()),
        ("Image", image.origin),
    ]
    if image.archive:
        rows.append(("Archive", image.archive))
    rows += [("SHA-256", image.sha256), ("Size", f"{image.size:,} bytes")]
    for name, value in rows:
        click.echo(f"  {name:<10}  {value}")
    click.echo("")
    if image.user_supplied:
        click.secho(f"⚠️  {SECURE_BOOT_WARNING}", fg="yellow")
        click.echo("")
    click.echo("Check before continuing:")
    click.echo("  • The board is powered on and the Aardvark is wired to the SPI header.")
    click.echo(f"    Wiring: {WIRING_URL}")
    click.echo("  • Do not remove power or the cable until programming finishes.")
    click.echo("")


def _check_prerequisites(host, auto_confirm: bool, port: Optional[int]):
    """Library, driver/udev and adapter selection. Returns (api, transport) with the adapter open."""
    api = prereqs.ensure_aardvark_api(host, auto_confirm)
    if host.system == "Linux":
        prereqs.ensure_linux_usb_access(auto_confirm)

    adapters = aardvark_module.find_adapters(api)
    if not adapters:
        if host.system == "Windows" and prereqs.windows_usb_device_state() == "problem":
            raise prereqs.windows_driver_missing_error()
        hint = ["Check the USB cable, and that the Aardvark's LED is on.",
                "aa_find_devices returned no adapters."]
        if host.system == "Windows":
            hint.append(
                "If this is the first time on this PC, install the Total Phase USB driver "
                f"({prereqs.WINDOWS_DRIVER_PAGE}) and replug the adapter."
            )
        raise SpiFlashError("No Aardvark adapter was found.", hint)

    selected = aardvark_module.select_adapter(adapters, port)
    transport = aardvark_module.AardvarkTransport(api, selected.port)
    try:
        transport.open()
    except aardvark_module.AdapterDisconnected as error:
        raise SpiFlashError(str(error), "Check the USB cable and run this command again.") from error
    except SpiFlashError:
        if host.system == "Linux" and prereqs.inaccessible_linux_nodes(prereqs.linux_aardvark_device_nodes()):
            raise prereqs.linux_permission_error(prereqs.UDEV_RULE_PATH.exists())
        raise
    if not transport.unique_id:
        transport.unique_id = selected.unique_id
    return api, transport


def run_spi_flash(*, version_or_url: Optional[str], troot_file: Optional[str], internal: bool,
                  auto_confirm: bool, port: Optional[int], verify: bool = True,
                  retries: int = DEFAULT_RETRIES, allow_daily_fallback: bool = False,
                  verbose: bool = False, env_type: str = "host") -> None:
    try:
        _run(version_or_url=version_or_url, troot_file=troot_file, internal=internal,
             auto_confirm=auto_confirm, port=port, verify=verify, retries=retries,
             allow_daily_fallback=allow_daily_fallback, env_type=env_type)
    except (click.ClickException, click.Abort):
        raise
    except KeyboardInterrupt:
        raise click.Abort()
    except Exception as error:
        if verbose:
            traceback.print_exc()
        raise SpiFlashError(
            f"Unexpected error: {error}",
            None if verbose else "Run the command again with --verbose to see the details.",
        ) from error


def _run(*, version_or_url, troot_file, internal, auto_confirm, port, verify, retries,
         allow_daily_fallback, env_type) -> None:
    host = detect_host()
    check_host(host, env_type)

    if troot_file is not None:
        image = load_user_file(troot_file)   # fail fast on a bad path, before touching USB

    api, transport = _check_prerequisites(host, auto_confirm, port)
    programming_started = False
    try:
        if troot_file is None:
            if internal:
                from sima_cli.utils.config_loader import internal_resource_exists

                if not internal_resource_exists():
                    raise SpiFlashError(
                        "Internal resources are not configured on this machine.",
                        "Configure the internal resource map, or run without -i to use the public release.",
                    )
            image = fetch_release_image(version_or_url, internal=internal,
                                        allow_daily_fallback=allow_daily_fallback)

        _print_summary(host, transport, image)
        if not auto_confirm and not click.confirm("Program the tRoot SPI flash now?", default=False):
            click.echo("Cancelled. The board was not changed.")
            return

        reporter = ConsoleReporter()
        transport.warn = reporter.warn
        transport.configure()
        click.echo("")
        programming_started = True
        result = program_flash(transport, image.data, verify=verify, retries=retries, reporter=reporter)
    finally:
        if not programming_started:
            transport.close()

    click.echo("")
    if result.verified:
        click.secho("✅ tRoot SPI flash programmed and verified.", fg="green")
    else:
        click.secho("✅ tRoot SPI flash programmed (read-back verify skipped with --no-verify).", fg="green")
    if transport.release_failed:
        click.secho("⚠️  sima-cli could not release the board from recovery mode (see the warning above).",
                    fg="yellow")
    click.echo("Next: power off the board, disconnect the Aardvark, and power it on again.")
