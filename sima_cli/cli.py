import os
import shutil
import sys
from sima_cli.auth.token_lock import remove_token_file
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
import click
from rich.console import Console
from rich.panel import Panel
from rich.text import Text
from sima_cli.utils.env import get_environment_type
from sima_cli.update.updater import perform_update
from sima_cli.update.host import install_host_package
from sima_cli.update.swu import handle_update
from sima_cli.model_zoo.model import list_models, download_model, describe_model
from sima_cli.app_zoo.app import list_apps, download_app, describe_app
from sima_cli.utils.config_loader import internal_resource_exists
from sima_cli.mla.meminfo import MemoryTelemetryError, monitor_simaai_mem_chart
from sima_cli.__version__ import __version__ 
from sima_cli.utils.config import CONFIG_PATH
from sima_cli.install.optiview import install_optiview
from sima_cli.install.hostdriver import install_hostdriver
from sima_cli.install.metadata_installer import (
    MetadataAccessForbidden,
    install_from_metadata,
    metadata_resolver,
)
from sima_cli.serial.serial import connect_serial
from sima_cli.storage.nvme import nvme_format, nvme_remount
from sima_cli.storage.sdcard import sdcard_format
from sima_cli.network.network import network_menu
from sima_cli.utils.pkg_update_check import check_for_update
from sima_cli.utils.container_registries import docker_logout_from_registry, install_from_cr
from sima_cli.utils.env import is_devkit_running_elxr, is_modalix_devkit
from sima_cli.sdk.commands import register_sdk_commands
from sima_cli.deploy_only.mpk.commands import register_mpk_commands
from sima_cli.deploy_only.device.commands import register_device_commands
from sima_cli.utils.tag import resolve_version
from sima_cli.utils.artifactory import check_artifactory_reachability
from sima_cli.app_zoo.commands import register_appzoo_commands
from sima_cli.install.registry import register_packages_commands
from sima_cli.upgrade.selfupdate import register_selfupdate_command
from sima_cli.playbooks import register_playbook_commands
from sima_cli.vulcan import register_vulcan_commands
from sima_cli.models import register_models_commands
from sima_cli.peripherals import register_peripherals_commands
from sima_cli.cloudex import register_cloudex_commands
from sima_cli.media import register_media_commands
from sima_cli.tls_info import register_tls_info_commands
from sima_cli.vulcan.commands import (
    ENV_METAVAR,
    _environment_shortcut_options,
    _normalize_environment_option,
    _resolve_environment,
    install_vulcan_package,
)

def _configure_stdio() -> None:
    for stream in (getattr(sys, "stdout", None), getattr(sys, "stderr", None)):
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        try:
            # line_buffering: without a TTY (docker exec, pipes, CI) Python buffers
            # stdout in blocks, so prompts such as the device-login link stay
            # invisible while the command waits on them.
            stream.reconfigure(errors="replace", line_buffering=True)
        except (OSError, ValueError):
            # Best-effort only: some stream implementations do not support
            # runtime reconfiguration; safely continue with default behavior.
            continue


def _command_name_from_argv(argv):
    for arg in argv[1:]:
        if arg in ("-i", "--internal"):
            continue
        if arg.startswith("-"):
            continue
        return arg
    return None


def _should_rerun_after_update(argv):
    args = argv[1:]
    if not args:
        return False
    if any(arg in ("-h", "--help", "-?") for arg in args):
        return False

    command_name = _command_name_from_argv(argv)
    return command_name not in (None, "selfupdate", "version")


def _allows_external_prerelease_fallback(argv):
    """Return whether this invocation explicitly allows update mirror fallback."""
    args = argv[1:]
    return "update" in args and any(arg in ("-f", "--force") for arg in args)


def _update_auto_confirm_requested(argv):
    """Return whether an update invocation requests non-interactive confirmation."""
    return _command_name_from_argv(argv) == "update" and any(
        arg in ("-y", "--yes") for arg in argv[1:]
    )


def _rerun_current_command() -> None:
    env = os.environ.copy()
    env["SIMA_CLI_CHECK_FOR_UPDATE"] = "0"
    cmd = [sys.executable, "-m", "sima_cli", *sys.argv[1:]]
    click.secho("✅ Update complete. Re-running the original command with the current sima-cli.", fg="green")
    os.execvpe(sys.executable, cmd, env)


# Command groups whose stdout is a machine-readable document: root diagnostics go to stderr for them.
QUIET_STDOUT_SUBCOMMANDS = ("models", "peripherals", "media", "tls-info")
# Command groups that only read the machine they run on: no PyPI update check and no Artifactory
# gate before them, so they work offline and never prompt or exit early. tls-info belongs here
# because it diagnoses the very TLS stack an update check would depend on.
LOCAL_ONLY_SUBCOMMANDS = ("peripherals", "tls-info")


def _initialize_main_context(ctx, internal, yes):
    _configure_stdio()
    auto_accept_update = yes or _update_auto_confirm_requested(sys.argv)
    previous_auto_accept = os.environ.get("SIMA_CLI_AUTO_ACCEPT_UPDATE")
    if auto_accept_update:
        os.environ["SIMA_CLI_AUTO_ACCEPT_UPDATE"] = "1"
    try:
        if (ctx.invoked_subcommand not in LOCAL_ONLY_SUBCOMMANDS
                and check_for_update('sima-cli') and _should_rerun_after_update(sys.argv)):
            _rerun_current_command()
    finally:
        if auto_accept_update:
            if previous_auto_accept is None:
                os.environ.pop("SIMA_CLI_AUTO_ACCEPT_UPDATE", None)
            else:
                os.environ["SIMA_CLI_AUTO_ACCEPT_UPDATE"] = previous_auto_accept
    ctx.ensure_object(dict)

    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)

    # Allow env override if --internal not explicitly passed
    if not internal:
        internal = os.getenv("SIMA_CLI_INTERNAL", "0") in ("1", "true", "yes")

    local_only = ctx.invoked_subcommand in LOCAL_ONLY_SUBCOMMANDS
    defer_artifactory_access = local_only or ctx.invoked_subcommand == "update" or ctx.meta.get("daily_netboot", False)
    if internal and not internal_resource_exists() and not defer_artifactory_access:
        click.echo("❌ You have specified -i or --internal argument to access internal resources, but you do not have an internal resource map configured.")
        click.echo("Refer to the confluence page to find out how to configure internal resource map.")
        exit(0)

    internal_reachable = True
    if internal and not local_only:
        internal_reachable = check_artifactory_reachability()

    if internal and not internal_reachable and not defer_artifactory_access and not _allows_external_prerelease_fallback(sys.argv):
        click.secho("❌ You have specified -i or --internal argument to access internal resources, but you can't connect to Artifactory.", fg='red')
        click.secho("Please make sure you are connected to VPN or are on the corporate network.", fg='red')
        exit(0)

    if internal and not internal_reachable and not defer_artifactory_access:
        click.secho(
            "⚠️  Internal resources are unreachable. --force allows this update to use the external pre-release mirror.",
            fg="yellow",
        )

    ctx.obj["internal"] = internal
    ctx.obj["internal_reachable"] = internal_reachable
    ctx.obj["yes"] = yes

    env_type, env_subtype = get_environment_type()

    if internal:
        click.echo(f"🔧 Environment: {env_type} ({env_subtype}) | Internal: {internal}")
    else:
        click.echo(f"🔧 Environment: {env_type} ({env_subtype})")


class InspectionAwareGroup(click.Group):
    def parse_args(self, ctx, args):
        # Capture the actual Click arguments (also works with CliRunner), before
        # the root callback can perform a CLI self-update or network login.
        options = args[:args.index('--')] if '--' in args else args
        ctx.meta['daily_netboot'] = (
            _command_name_from_argv(['sima-cli'] + options) == 'bootimg'
            and any(arg in ('--netboot', '-n', '--autoflash', '-a') for arg in options)
        )
        if _command_name_from_argv(['sima-cli'] + options) == 'update' and any(arg in ('--inspect', '--swap', '--reset-overlay') for arg in options):
            ctx.meta['update_inspect'] = True
        return super().parse_args(ctx, args)


# Entry point for the CLI tool using Click's command group decorator
@click.group(cls=InspectionAwareGroup, context_settings=dict(help_option_names=["-h", "--help", "-?"], max_content_width=120))
@click.option('-i', '--internal', is_flag=True, help="Use internal SiMa services, authorized SiMa employees only")
@click.option('-y', '--yes', is_flag=True, help="Assume yes for confirmation prompts.")
@click.version_option(version=f"{__version__}", message="SiMa CLI version: %(version)s")
@click.pass_context
def main(ctx, internal, yes):
    """
    sima-cli – SiMa Developer Portal CLI Tool

    Global Options:
      --internal  Use internal SiMa services (can also be set via env variable SIMA_CLI_INTERNAL=1)
    """
    internal = internal or os.getenv("SIMA_CLI_INTERNAL", "0") in ("1", "true", "yes")
    if internal:
        Console(stderr=True).print(Panel(
            Text("Pre-release software may be unstable. Use at your own risk.", style="yellow"),
            title="Pre-release software", border_style="yellow", width=72,
        ))
    # CloudEx selects Developer Portal or internal NeatOps authentication itself;
    # its internal Vulcan flow does not require Artifactory setup.
    if ctx.meta.get('update_inspect') or ctx.invoked_subcommand == 'cloudex':
        _configure_stdio()
        ctx.ensure_object(dict)
        ctx.obj.update(internal=internal, yes=yes)
        return
    # Model Registry and peripherals JSON must remain parseable on stdout. Route root-level
    # update and environment diagnostics to stderr for these command groups.
    output_context = (
        redirect_stdout(sys.stderr)
        if ctx.invoked_subcommand in QUIET_STDOUT_SUBCOMMANDS
        else nullcontext()
    )
    with output_context:
        _initialize_main_context(ctx, internal, yes)


# ----------------------
# SDK Command
# ----------------------
register_sdk_commands(main)
register_playbook_commands(main)
register_vulcan_commands(main)
register_models_commands(main)
register_peripherals_commands(main)
register_cloudex_commands(main)
register_media_commands(main)
register_tls_info_commands(main)


# ----------------------
# Authentication Command
# ----------------------
@main.command()
@click.pass_context
def login(ctx):
    """Authenticate with the SiMa Developer Portal."""

    from sima_cli.auth import login as perform_login

    internal = ctx.obj.get("internal", False)
    perform_login.login("internal" if internal else "external")

# ----------------------
# Logout Command
# ----------------------
@main.command(name="logout")
@click.pass_context
def logout_cmd(ctx):
    """Log out by deleting cached credentials and config files."""
    sima_cli_dir = os.path.expanduser("~/.sima-cli")
    internal = ctx.obj.get("internal", False)

    if not os.path.isdir(sima_cli_dir):
        click.echo("⚠️ No ~/.sima-cli directory found.")
        return

    if internal:
        target_files = ["config.json"]
        docker_logout_from_registry()
    else:
        target_files = [".sima-cli-cookies.txt", ".sima-cli-csrf.json", ".tokens.json"]

    for filename in target_files:
        full_path = os.path.join(sima_cli_dir, filename)
        if os.path.exists(full_path):
            try:
                if filename == ".tokens.json":
                    remove_token_file(full_path)
                else:
                    os.remove(full_path)
            except Exception as e:
                click.echo(f"⚠️ Failed to delete {full_path}: {e}", err=True)

    # Remove sima-cli-specific Docker credential profile as part of logout.
    docker_cfg_dir = os.path.join(sima_cli_dir, "docker-config")
    if os.path.isdir(docker_cfg_dir):
        try:
            shutil.rmtree(docker_cfg_dir)
        except Exception as e:
            click.echo(f"⚠️ Failed to delete {docker_cfg_dir}: {e}", err=True)

    click.echo("✅ Logged out successfully.")

# ----------------------
# Download Command
# ----------------------
@main.command(name="download")
@click.argument('url')  # Accept both file and folder URLs
@click.option('-d', '--dest', type=click.Path(), default='.', help="Target download directory")
@click.pass_context
def download(ctx, url, dest):
    """Download a file or a whole folder from a given URL."""
    from sima_cli.download.downloader import download_file_from_url, download_folder_from_url

    internal = ctx.obj.get("internal", False)

    # First, try to download as a file
    try:
        click.echo("🔍 Checking if URL is a direct file...")
        path = download_file_from_url(url, dest, internal)
        click.echo(f"\n✅ File downloaded successfully to: {path}")
        return
    except Exception as e:
        click.echo(f"❌ Failed to download as file {e}")
        pass

    # If that fails, try to treat as a folder and download all files
    try:
        click.echo("🔍 Attempting folder download...")
        paths = download_folder_from_url(url, dest, internal)
        if not paths:
            raise RuntimeError("No files were downloaded.")
        click.echo(f"\n✅ Folder download completed. {len(paths)} files saved to: {dest}")
    except Exception as e:
        click.echo(f"\n❌ Failed to download as folder: {e}", err=True)

# ----------------------
# Update Command
# ----------------------
@main.command(name="update")
@click.argument("version_or_url", required=False)
@click.option(
    "-v", "--version",
    "version_option",
    help="Specify version string (e.g., '1.7.0', 'ga', 'beta', or a direct firmware URL). Default is GA if not specified"
         "Overrides positional argument if both are given."
)
@click.option("--ip", help="Target device IP address for remote firmware update.")
@click.option(
    "-y", "--yes",
    is_flag=True,
    help="Assume yes for update confirmation prompts and select the newest matching full-system build."
)
@click.option(
    "-p", "--passwd",
    default="edgeai",
    show_default=True,
    help="Password for remote board SSH or local ELXR sudo authentication."
)
@click.option(
    "--flavor",
    type=click.Choice(["headless", "full", "auto"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Firmware flavor: 'full' image supports NVMe and GUI on Modalix DevKit. This option is deprecated for 2.0 and above"
)
@click.option(
    "-f", "--force",
    is_flag=True,
    help=(
        "If the internal mirror is unreachable, fall back to the external pre-release mirror "
        "(eLxr only). eLxr 3.0+ still verifies signed full-system bundles. "
        "On eLxr 2.1, this disables repository signature verification and, without --internal, selects the mirror directly."
    )
)
@click.option(
    "-t", "--troot_only",
    is_flag=True,
    default=False,
    help="Update only tRoot for Yocto conversion or Modalix eLxr 3.0+ devices with --troot_file. Incompatible SPI firmware can prevent boot. OS rollback may not help and external recovery may be required."
)
@click.option(
    "--dryrun",
    is_flag=True,
    default=False,
    help="For eLxr, preview an update, slot swap, or overlay reset without making changes."
)
@click.option("--inspect", "inspect_state", is_flag=True, help="Show eLxr 3.0+ A/B slots and overlay customizations without updating (local or --ip).")
@click.option("--reset-overlay", is_flag=True, help="Discard local overlay software and settings without updating firmware; reboot to use the clean system (eLxr 3.0+).")
@click.option("--swap", is_flag=True, help="Select the available inactive eLxr 3.0+ slot for next boot; use --reboot to restart now.")
@click.option("--verbose", is_flag=True, help="Show detailed overlay file categories during eLxr 3.0+ inspection or update, or error details with --spi-flash.")
@click.option("--signing-cert", metavar="URL_OR_FILE", help="SWUpdate PEM verification certificate, the signer's issuing CA or a self-signed signer: HTTP(S) URL or local file. Defaults to the board's /etc/swupdate/swupdate.crt, else the certificate for the selected channel when configured (eLxr 3.0+).")
@click.option("--reboot", is_flag=True, help="Reboot after successful eLxr 3.0+ installation, slot selection, or overlay reset.")
@click.option("--accept-troot-risk", is_flag=True, help="With --yes and eLxr --troot_only, acknowledge possible boot failure and external SPI recovery.")
@click.option("--spi-flash", "spi_flash", is_flag=True, help="Program the Modalix tRoot SPI flash through a Total Phase Aardvark adapter from a Windows, macOS or Linux PC, instead of updating a running board.")
@click.option("--troot_file", "troot_file", metavar="PATH", help="Use a local troot_blob.be with --spi-flash or eLxr --troot_only. Use a trusted, compatible image. The CLI cannot check the blob signature.")
@click.option("--port", "spi_port", type=click.IntRange(min=0), metavar="N", help="With --spi-flash, the Aardvark port to use. Default: the only connected adapter.")
@click.option("--no-verify", "no_verify", is_flag=True, help="With --spi-flash, skip reading the flash back to verify it.")
@click.option("--retry", "spi_retry", type=click.IntRange(min=1), default=10, show_default=True, metavar="N", help="With --spi-flash, SPI transfer retries before restarting from chip erase.")
@click.pass_context
def update(ctx, version_or_url, version_option, ip, yes, passwd, flavor, force, troot_only, dryrun, inspect_state, verbose, reboot, signing_cert, swap, reset_overlay,
           spi_flash, troot_file, spi_port, no_verify, spi_retry, accept_troot_risk):
    """
    Update a SiMa DevKit, remote device, or Linux PCIe host.

    This command downloads and applies system software updates across
    different SiMa environments (Modalix, MLSoC/Davinci, headless images,
    or remote devices accessible over the network). Updates may be
    installed directly on the device or pushed from a development host.

    eLxr 3.0+ uses signed full-system SWU bundles. Use --inspect for A/B
    state, --ip for remote updates, and --reboot to reboot after installation.

    For a Modalix eLxr 3.0+ board, preview a standalone SPI update with
    sima-cli update --troot_only --troot_file ./troot_blob.be --dryrun.
    Stop applications and keep power connected through verification. If the
    outcome is uncertain, do not reboot or retry. Save logs and contact support.

    Use --reset-overlay to discard local software and settings without updating
    firmware or switching slots. Save needed files first; the saved inventory
    contains metadata only. Reboot promptly, or add --reboot. Use --dryrun to preview.

    Use --swap to select the valid inactive slot without downloading an update.
    The current and target versions are shown before confirmation; --yes skips
    confirmation. Reboot separately to apply, or add --reboot to restart now.
    Shared data and overlay customizations persist and can override files in
    the selected version. Blank, invalid, pending, and unknown states are refused.

    Examples: sima-cli update --swap; sima-cli update --ip 192.168.6.5 --swap --reboot

    Use --spi-flash on a Windows, macOS or Linux PC to program the Modalix tRoot SPI
    flash through a Total Phase Aardvark I2C/SPI Host Adapter. sima-cli takes
    troot_blob.be from the release's minimal netboot archive (GA by default,
    -v to choose, -i for internal builds) or from --troot_file, then erases,
    writes and verifies the flash. It installs the Aardvark library and, on
    Linux, the USB udev rule after asking; on Windows, install the Total Phase
    USB driver first; macOS needs no driver. See the tRoot SPI Flash
    Programming guide.

    The bundle is verified against the board's /etc/swupdate/swupdate.crt, else the certificate
    downloaded for the selected channel when configured; --signing-cert URL_OR_FILE overrides both.
    For official eLxr 3.0+ releases, specify -v 3.0.0 (or -v 3.0) to
    download the SWU from docs.sima.ai using your developer-portal login.

    Internal mode warns that pre-release software may be unstable and is used
    at your own risk. On eLxr 3.0+, unavailable Artifactory access falls back
    to the public daily platform mirror, including missing login, HTTP 401/403,
    connection failures, timeouts, and server errors. Exact build names select
    directly; partial matches show builds newest first by build number.

    Mirror downloads verify the indexed size and SHA-256 before signed
    installation. A missing build or failed download stops before installation.
    A connection loss after installation starts requires inspecting the board
    before retrying. Devices running eLxr 2.1.3 retain the APT update flow.
    To move one to 3.0, follow the conversion guide:

    \b
    https://developer.sima.ai/hardware/reference/tech-notes/convert-2-1-3-to-3-0-0

    How Version Resolution Works:

      • If a version string is provided (e.g., ``1.7.0``), sima-cli automatically resolves it to the correct downloadable firmware asset based on channel, flavor, and board type.

      • If a URL or local bundle path is provided, sima-cli will use the specified file directly.

      • The ``--version`` option overrides the positional argument (``VERSION_OR_URL``).

    Requirements:
    
      • A valid SiMa Developer Portal account

      • You must run ``sima-cli login`` before performing updates

      • Remote updates require an accessible IP address (``--ip``)

      • PCIe host updates require Linux and ``-i/--internal``; omit the
        version to choose from the available daily platform builds

    Typical Use Cases:

      • Updating a SiMa DevKit to the latest GA release

      • Pushing a test build to a remote Modalix device

      • Applying a specific firmware version during bring-up

      • Running updates from both the device itself or a host PC

      • Installing a daily PCIe host package on a Linux development host

    \b
    Examples:

        # Update the device you're currently logged into

        sima-cli update

        # Update a remote device by IP address

        sima-cli update --ip 192.168.6.5

        # Update to a specific version

        sima-cli update -v 1.7.0

        # Update using a direct firmware bundle URL

        sima-cli update https://example.com/fw/sima-1.8.0.tar.gz

        # Silent/auto-confirm mode

        sima-cli update -v 1.7.0 -y

        # Update legacy eLxr (<3.0) to the latest official release without prompts

        sima-cli update -y

        # Update ELXR from the internal mirror without prompts

        sima-cli -i update -y

        # Select and install a PCIe host package from the daily build catalog (Linux only)

        sima-cli -i update

        # Or install a specific indexed daily platform build

        sima-cli -i update -v 3.0.0_daily_develop_B1774

        # Update legacy eLxr (<3.0) from the public pre-release mirror without prompts

        sima-cli -y update -f -y

        # Validate the eLxr update path without installing

        sima-cli update --dryrun

        # Provide root password for remote updates

        sima-cli update --ip 192.168.6.5 --passwd root

        # Program the tRoot SPI flash through an Aardvark from the GA release

        sima-cli update --spi-flash

        # Program a specific release, or your own signed blob

        sima-cli update --spi-flash -v 3.0.0

        sima-cli update --spi-flash --troot_file ./troot_blob.be

    """
    if accept_troot_risk and (not troot_only or spi_flash or not (yes or ctx.obj.get("yes"))):
        raise click.UsageError("--accept-troot-risk requires --troot_only and --yes on eLxr.")
    if troot_only and not spi_flash:
        if version_or_url and version_or_url.endswith(".be") and troot_file is None:
            troot_file, version_or_url = version_or_url, None
        if troot_file is not None and (version_option is not None or version_or_url is not None or not troot_file):
            raise click.UsageError("Supply one tRoot file without a release selector.")
    # Prioritize explicit --version option over positional argument
    if spi_flash:
        _run_update_spi_flash(
            ctx, version_option=version_option, version_positional=version_or_url,
            ip=ip, yes=yes, passwd=passwd, flavor=flavor, force=force,
            troot_only=troot_only, dryrun=dryrun, inspect_state=inspect_state,
            verbose=verbose, reboot=reboot, signing_cert=signing_cert, swap=swap,
            reset_overlay=reset_overlay, troot_file=troot_file, spi_port=spi_port,
            no_verify=no_verify, spi_retry=spi_retry,
        )
        return
    spi_only = [
        name for name, used in (
            ("--troot_file", troot_file is not None and not troot_only),
            ("--port", spi_port is not None),
            ("--no-verify", no_verify),
            ("--retry", ctx.get_parameter_source("spi_retry") != click.core.ParameterSource.DEFAULT),
        ) if used
    ]
    if spi_only:
        raise click.UsageError(f"{', '.join(spi_only)} requires --spi-flash.")
    version_or_url = version_option or version_or_url
    env_type, env_subtype = get_environment_type()
    internal = ctx.obj.get("internal", False)
    auto_confirm = yes or ctx.obj.get("yes", False)

    device_update_options = (
        dryrun
        or troot_only
        or inspect_state
        or swap
        or reset_overlay
        or verbose
        or reboot
        or force
        or signing_cert is not None
        or flavor != "auto"
    )
    # A plain update with no remote target means installing the PCIe host
    # package. Device-specific operations continue to the existing dispatcher.
    if env_type == "host" and not ip and not device_update_options:
        if env_subtype != "linux":
            raise click.UsageError("PCIe host updates are only supported on Linux hosts.")
        if not internal:
            raise click.UsageError("Linux PCIe host updates require -i/--internal.")
        install_host_package(version_or_url, auto_confirm=auto_confirm)
        return

    is_elxr = is_devkit_running_elxr()
    if reset_overlay and (inspect_state or swap or version_or_url or force or troot_only or signing_cert is not None or flavor != "auto"):
        raise click.UsageError("--reset-overlay cannot be combined with --inspect, --swap, or installation options.")
    if swap and (inspect_state or version_or_url or force or troot_only or signing_cert is not None or flavor != "auto"):
        raise click.UsageError("--swap cannot be combined with --inspect or installation options.")
    if inspect_state and (version_or_url or dryrun or force or troot_only or reboot or signing_cert is not None or flavor != 'auto'):
        raise click.UsageError("--inspect cannot be combined with installation options.")
    try:
        if handle_update(version_or_url, ip=ip, passwd=passwd,
                         internal=ctx.obj.get("internal", False),
                         auto_confirm=yes or ctx.obj.get("yes", False), dryrun=dryrun,
                         signing_cert=signing_cert, reboot=reboot, inspect=inspect_state, force=force,
                         troot_only=troot_only, troot_file=troot_file, accept_troot_risk=accept_troot_risk,
                         flavor=flavor, local_elxr=is_elxr, verbose=verbose, swap=swap, reset_overlay=reset_overlay):
            return
    except (click.ClickException, click.Abort):
        raise
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    # Legacy updates retain their original access/--force policy after dispatch.
    if ctx.obj.get("internal", False):
        if not internal_resource_exists():
            raise click.ClickException("Internal resources are not configured on this machine.")
        if not ctx.obj.get("internal_reachable", True) and not force:
            raise click.ClickException(
                "Artifactory is unreachable. Connect to VPN or the corporate network. "
                "Automatic daily SWU fallback requires a device already running eLxr 3.0+."
            )

    if dryrun and not is_elxr:
        raise click.ClickException("--dryrun is only supported when running update on an ELXR devkit.")

    # Resolve the version or tag (GA/Beta/Alpha) if not on eLxr
    # On eLxr always use latest (no version) or explicit version string

    if not is_elxr:
        version_or_url = resolve_version(version_or_url)
    
    if is_elxr and troot_only:
        click.secho("⚠️  Running update on eLxr with troot_only flag is not supported, this setting is ignored..", fg='yellow')

    click.echo(f"➡️  Updating with {version_or_url}")

    # Extract context and run update logic
    internal = ctx.obj.get("internal", False)
    auto_confirm = yes or ctx.obj.get("yes", False)
    force_external_fallback = force and (
        not internal or not ctx.obj.get("internal_reachable", True)
    )
    perform_update(
        version_or_url,
        ip,
        internal,
        passwd=passwd,
        auto_confirm=auto_confirm,
        flavor=flavor,
        troot_only=troot_only,
        dryrun=dryrun,
        force_external_fallback=force_external_fallback,
    )

def _run_update_spi_flash(ctx, *, version_option, version_positional, ip, yes, passwd, flavor,
                          force, troot_only, dryrun, inspect_state, verbose, reboot,
                          signing_cert, swap, reset_overlay, troot_file, spi_port,
                          no_verify, spi_retry):
    """Validate ``update --spi-flash`` options, then program the tRoot SPI flash."""
    conflicts = [
        name for name, used in (
            ("--ip", ip is not None),
            ("--troot_only", troot_only),
            ("--swap", swap),
            ("--reset-overlay", reset_overlay),
            ("--inspect", inspect_state),
            ("--dryrun", dryrun),
            ("--reboot", reboot),
            ("--signing-cert", signing_cert is not None),
            ("--flavor", flavor != "auto"),
            ("--passwd", ctx.get_parameter_source("passwd") != click.core.ParameterSource.DEFAULT),
        ) if used
    ]
    if conflicts:
        raise click.UsageError(f"--spi-flash cannot be combined with {', '.join(conflicts)}.")
    version_or_url = version_option or version_positional
    if troot_file is not None and version_or_url:
        raise click.UsageError("--troot_file cannot be combined with -v/--version or a version argument.")

    from sima_cli.update.spi_flash import run_spi_flash

    env_type, _ = get_environment_type()
    run_spi_flash(
        version_or_url=version_or_url,
        troot_file=troot_file,
        internal=ctx.obj.get("internal", False),
        auto_confirm=yes or ctx.obj.get("yes", False),
        port=spi_port,
        verify=not no_verify,
        retries=spi_retry,
        allow_daily_fallback=force,
        verbose=verbose,
        env_type=env_type,
    )


# ----------------------
# Model Zoo Subcommands
# ----------------------
@main.group()
@click.option(
    "-v", "--ver", "--version",
    "ver",
    required=False,
    help="SDK version (e.g. 1.7.0, 2.0.0). If not provided, the current GA version will be used.",
)
@click.option(
    "--boardtype",
    type=click.Choice(["mlsoc", "modalix"], case_sensitive=False),
    default='modalix',
    required=False,
    help="Target board type (mlsoc or modalix).",
)
@click.pass_context
def modelzoo(ctx, ver, boardtype):
    """Access models from the Model Zoo."""
    ctx.ensure_object(dict)
    ctx.obj['ver'] = resolve_version(ver)
    ctx.obj["boardtype"] = boardtype

    pass

@modelzoo.command("list")
@click.pass_context
def list_models_cmd(ctx):
    """List available models."""
    internal = ctx.obj.get("internal", False)
    version = ctx.obj.get("ver")
    boardtype = ctx.obj.get('boardtype')
    click.echo(f"Listing models for version: {version}")
    list_models(internal, version, boardtype)

@modelzoo.command("get")
@click.argument('model_name') 
@click.pass_context
def get_model(ctx, model_name):
    """Download a specific model."""
    ver = ctx.obj.get("ver")
    internal = ctx.obj.get("internal", False)
    boardtype = ctx.obj.get('boardtype')
    click.echo(f"Getting model '{model_name}' for version: {ver}")
    download_model(internal, ver, boardtype, model_name)

@modelzoo.command("describe")
@click.argument('model_name') 
@click.pass_context
def get_model(ctx, model_name):
    """Provide information about a specific model."""
    ver = ctx.obj.get("ver")
    internal = ctx.obj.get("internal", False)
    boardtype = ctx.obj.get('boardtype')
    click.echo(f"Getting model '{model_name}' for version: {ver}")
    describe_model(internal, ver, boardtype, model_name)

# ----------------------
# App Zoo Subcommands
# ----------------------
register_appzoo_commands(main)

# ----------------------
# MLA Command
# ----------------------
@main.group()
@click.pass_context
def mla(ctx):
    """Machine Learning Accelerator Utilities."""
    env_type, _ = get_environment_type()
    if env_type != 'board':
        click.echo("❌ This command can only be executed on the SiMa board.")
        raise click.Abort()
    pass

@mla.command("meminfo")
@click.pass_context
def show_mla_memory_usage(ctx):
    """Show MLA Memory usage overtime."""
    try:
        monitor_simaai_mem_chart()
    except MemoryTelemetryError as exc:
        raise click.ClickException(str(exc)) from exc


# ----------------------
# bootimg Command
# ----------------------
@main.command(name="bootimg")
@click.option("-v", "--version", required=False, help="Firmware version to download and write (e.g., 1.6.0)")
@click.option("-b", "--boardtype", type=click.Choice(["modalix",  "mlsoc"], case_sensitive=False), default="modalix", show_default=True, help="Target board type.")
@click.option("-t", "--fwtype", type=click.Choice(["yocto",  "elxr"], case_sensitive=False), default="elxr", show_default=True, help="Target firmware type.")
@click.option("-n", "--netboot", is_flag=True, default=False, show_default=True, help="Prepare image for network boot and launch TFTP server.")
@click.option(
    "--images",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, readable=True, path_type=Path),
    help="Directory containing local netboot source images.",
)
@click.option("--delete-cache", is_flag=True, help="Delete the managed netboot cache after the session exits.")
@click.option("-f", "--force", is_flag=True, help="Allow daily mirror fallback if Artifactory is unavailable (internal Modalix eLxr netboot only).")
@click.option("--recovery", is_flag=True, help="Write eLxr Modalix recovery media for automatic eMMC recovery.")
@click.option("--devkit", "--devkit-ip", "devkit_ip", required=False, help="DevKit IP for remote netboot; discover and select a DevKit when omitted.")
@click.option("-r", "--rootfs", required=False, help="Custom root fs folders (internal use only)")
@click.option("-a", "--autoflash", is_flag=True, default=False, show_default=True, help="Network boot the selected DevKit, then automatically flash its internal storage once SSH is ready.")
@click.option(
    "-y", "--yes", is_flag=True,
    help="Skip NetBoot setup confirmation with an explicit --devkit IP and --autoflash, "
         "and skip reboot confirmation after a manual NetBoot flash.",
)
@click.option("--skip-troot", is_flag=True, help="Flash only eMMC during netboot; requires acceptance of a warning.")
@click.pass_context
def bootimg_cmd(ctx, version, boardtype, netboot, images, delete_cache, devkit_ip,
                autoflash, fwtype, rootfs, recovery=False, force=False, yes=False, skip_troot=False):
    """
    Prepare a bootable image for the SiMa DevKit.

    This command downloads the specified firmware version and prepares a
    removable boot medium (SD card or USB) or configures a TFTP-based
    network boot environment. It supports both MLSoC- and Modalix-based
    DevKits, as well as Yocto and eLxr firmware types.

    Matching internal builds appear in aligned Version and Build time (UTC)
    columns, newest first. Build time uses the newest Artifactory archive
    creation timestamp for each version. Unknown timestamps appear last.

    Operations Performed:

      • Download the correct firmware bundle for the selected version
    
      • Build a bootable disk image (SD/USB) OR configure TFTP netboot

      • (Optional) Boot the DevKit over the network and flash internal eMMC storage (use `f` command)

      • Support for internal/testing rootfs overrides (`--rootfs`)

    Typical Use Cases:

        • Flashing a new firmware version to an SD card

        • Setting up a fast development loop using TFTP netboot

        • Preparing an eLxr-based bring-up image for Modalix DevKits

        • Automating eMMC flashing over the network

    Local Images and Cache:

      • Use ``--images DIRECTORY`` to recursively discover local netboot
        artifacts. eLxr requires a minimal TFTP archive and an eMMC
        ``.img.gz``; Yocto requires a release archive.

      • The supplied directory remains read-only. Prepared content is cached
        under the platform temporary directory in ``sima-cli/netboot`` and is
        reused by default. ``--delete-cache`` removes only the managed cache
        entry after the session exits.

    With ``--skip-troot``, both manual (``f``) and automatic flashing write
    only eMMC. You must accept a warning once at startup, even with ``--yes``.
    Existing tRoot firmware stays unchanged and may be incompatible with the OS.

    \b
    Examples:

        # Write an SD card image for an MLSoC DevKit

        sima-cli bootimg -v 1.6.0 --boardtype mlsoc --fwtype yocto

        # Set up netboot for a Modalix DevKit

        sima-cli bootimg -v 3.0.0 --netboot

        # Select a DevKit for confirmed remote U-Boot setup and reboot

        sima-cli bootimg -v 3.0.0 --netboot --devkit-ip 192.168.1.20

        # Allow daily mirror fallback for internal eLxr 3.0+ netboot

        sima-cli -i bootimg -v 1247 --netboot -f

        # Prepare an eLxr netboot image for Modalix

        sima-cli bootimg -v 2.0.0 --netboot

        # Prepare netboot from images already downloaded to a local directory

        sima-cli bootimg --netboot --boardtype modalix --fwtype elxr --images /path/to/images

        # Prepare USB/SD recovery media that automatically recovers eMMC

        sima-cli bootimg -v 3.0.0 --recovery

    """

    uses_netboot = netboot or autoflash
    if skip_troot and not uses_netboot:
        raise click.UsageError("--skip-troot requires --netboot or --autoflash.")
    if uses_netboot and sys.platform == "win32":
        raise click.ClickException(
            "NetBoot requires WSL 2 on Windows. Open a WSL 2 distro, install "
            "sima-cli inside it, and rerun the command there. Use mirrored "
            "networking so the DevKit can reach the TFTP server."
        )
    if images and not uses_netboot:
        raise click.UsageError("--images requires --netboot or --autoflash.")
    if delete_cache and not uses_netboot:
        raise click.UsageError("--delete-cache requires --netboot or --autoflash.")
    if images and version:
        raise click.UsageError("--images and --version cannot be used together.")
    if images and rootfs:
        raise click.UsageError("--images and --rootfs cannot be used together.")
    if not version and not images:
        raise click.UsageError("Provide --version, or use --images for netboot.")

    if recovery:
        if netboot or autoflash or rootfs or devkit_ip:
            raise click.UsageError("--recovery cannot be combined with --netboot, --autoflash, --rootfs, or --devkit-ip.")
        if ctx.get_parameter_source("boardtype") == click.core.ParameterSource.DEFAULT:
            boardtype = "modalix"
        if ctx.get_parameter_source("fwtype") == click.core.ParameterSource.DEFAULT:
            fwtype = "elxr"
        if boardtype != "modalix" or fwtype != "elxr":
            raise click.UsageError("--recovery requires --boardtype modalix and --fwtype elxr.")

    from sima_cli.update.bootimg import write_image
    internal = ctx.obj.get("internal", False)
    if internal and ctx.meta.get('daily_netboot') and (boardtype != 'modalix' or fwtype != 'elxr'):
        if not internal_resource_exists() or not ctx.obj.get('internal_reachable', True):
            raise click.ClickException('Artifactory is unavailable. Daily netboot fallback requires Modalix eLxr.')

    click.echo(f"📦 Preparing boot image:")
    click.echo(f"   🔹 Version   : {version}")
    click.echo(f"   🔹 Board Type: {boardtype}")
    click.echo(f"   🔹 F/W Type  : {fwtype}")
    click.echo(f"   🔹 F/W Flavor: headless")
    click.echo(f"   🔹 Custom RootFS: {rootfs}")
    click.echo(f"   🔹 Local Images: {images}")
    click.echo(f"   🔹 DevKit IP : {devkit_ip}")
    
    try:
        boardtype = boardtype if boardtype != 'mlsoc' else 'davinci'
        if uses_netboot:
            from sima_cli.update.netboot import setup_netboot

            netboot_options = {}
            if skip_troot:
                netboot_options["skip_troot"] = True
            if images:
                netboot_options["images"] = str(images)
            if delete_cache:
                netboot_options["delete_cache"] = True
            setup_netboot(
                version, boardtype, internal, autoflash, flavor='headless',
                rootfs=rootfs, swtype=fwtype, allow_daily_fallback=force,
                devkit=devkit_ip, auto_confirm_reboot=yes or ctx.obj.get("yes", False),
                **netboot_options,
            )
            click.echo("✅ Netboot session ended and the TFTP server is stopped.")
        else:
            write_image(version, boardtype, fwtype, internal, flavor='headless', recovery=recovery)
            click.echo("✅ Boot image successfully written.")
    except click.ClickException:
        raise
    except Exception as e:
        click.echo(f"❌ Failed to write boot image: {e}", err=True)
        ctx.exit(1)

# ----------------------
# install Command
# ----------------------
SDK_DEPENDENT_COMPONENTS = {"palette", "hostdriver"}
SDK_INDEPENDENT_COMPONENTS = {"optiview"}
ALL_COMPONENTS = SDK_DEPENDENT_COMPONENTS | SDK_INDEPENDENT_COMPONENTS
NEAT_INSTALL_REPOSITORIES = {
    "apps",
    "core",
    "edgematic-studio",
    "insight",
    "internals",
    "llima",
    "models",
    "sdk",
    "sentinel",
    "sima-cli",
}


def _is_neat_install_target(component: str) -> bool:
    repository = component.lower().split("/", 1)[0].split("@", 1)[0].split(":", 1)[0]
    return repository in NEAT_INSTALL_REPOSITORIES


def _show_neat_install_fallback(component: str) -> None:
    Console().print(
        Panel(
            Text.from_markup(
                "The standard install source returned HTTP 403 for this Neat component.\n\n"
                f"Switching to [bold]sima-cli neat install {component}[/bold].\n\n"
                "For Neat organization components, use [bold]sima-cli neat install[/bold] in the future."
            ),
            title="Switching to Neat Install",
            border_style="yellow",
            expand=False,
        )
    )

@main.command(name="install")
@click.argument("component", required=False)
@click.option("-v", "--version", help="SDK version (required for SDK-dependent components unless --metadata is provided)")
@click.option("-m", "--mirror", help="URL to a metadata.json file for generic installation")
@click.option("-t", "--tag", help="Tag of the package. With --neat, metadata variant type such as minimum.")
@click.option("--neat", "--palette", "use_neat", is_flag=True, help="Install from Palette (Neat) artifacts using the shared package resolver.")
@click.option(
    "--vulcan",
    "use_vulcan",
    is_flag=True,
    help="Install from Neat/Vulcan artifacts. Compatibility alias for --neat.",
)
@_environment_shortcut_options
@click.option(
    "--env",
    "vulcan_environment",
    metavar=ENV_METAVAR,
    callback=_normalize_environment_option,
    default=None,
    help="Artifact environment. Used with --palette, --neat, or --vulcan. Defaults to production.",
)
@click.option(
    "--base-url",
    "vulcan_base_url",
    default=None,
    envvar="SIMA_NEAT_BASE_URL",
    help="Override the artifact base URL. Used with --palette, --neat, or --vulcan.",
)
@click.option(
    "-d",
    "--install-dir",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False, dir_okay=True, path_type=str),
    help="Directory where package resources are downloaded and installed.",
)
@click.option("--json", "json_output", is_flag=True, help="With --palette, --neat, or --vulcan, print resolved metadata URL and exit.")
@click.option(
    "-f",
    "--force",
    is_flag=True,
    default=False,
    help="Force installation even if compatibility checks fail.",
)
@click.pass_context
def install_cmd(
    ctx,
    component,
    version,
    mirror,
    tag,
    use_neat,
    use_vulcan,
    vulcan_environment,
    environment_flag,
    vulcan_base_url,
    install_dir,
    json_output,
    force,
):
    """
    Install SiMa packages.

    This command is the unified installer for all SiMa-defined packages—
    regardless of package type, platform, or deployment location. Packages
    follow the standard metadata specification (metadata.json), with optional
    extended formats such as metadata-v2.json.

    Key Features:

      • Automatically resolves the package URL, allowing simplified command syntax.

      • Handles all supported asset retrieval flows: Developer Portal authenticated downloads, Hugging Face artifacts, GitHub releases/assets, Docker Hub images, and raw file URLs.

      • Performs prerequisite checks (e.g., OS compatibility, disk space, platform model).

      • Supports interactive multi-selection when a package defines optional components.

      • Automatically prompts for authentication when required.

      • Works uniformly across all SiMa package types—including SDK releases, OptiView, LLiMa demos, 16-channel vision demos, and internal tools.

    \b
    Examples:
        sima-cli install hostdriver -v 1.6.0

        sima-cli install optiview

        sima-cli install -m https://custom-server/packages/foo/metadata.json

        sima-cli install samples/llima -v 1.7.0
    """
    internal = ctx.obj.get("internal", False)

    use_neat_resolver = use_neat or use_vulcan
    if use_neat_resolver:
        if use_neat and use_vulcan:
            raise click.ClickException("Use only one of --neat or --vulcan.")
        if mirror:
            raise click.ClickException("--mirror cannot be used with --neat.")
        if not component:
            raise click.ClickException("You must specify a Neat target when using --neat.")
        install_vulcan_package(
            target=component,
            environment=_resolve_environment(vulcan_environment, environment_flag),
            base_url=vulcan_base_url or os.getenv("SIMA_VULCAN_BASE_URL"),
            package_type=tag,
            install_dir=install_dir,
            force=force,
            json_output=json_output,
            command_name="sima-cli install",
        )
        return None

    # Metadata-based installation path
    if mirror:
        if component:
            click.echo(f"⚠️ Component '{component}' is ignored when using --metadata. Proceeding with metadata-based installation.")
        click.echo(f"🔧 Installing generic component from metadata URL: {mirror}")
        install_from_metadata(
            metadata_url=mirror,
            internal=internal,
            install_dir=install_dir,
            force=force,
            command_name="sima-cli install",
        )
        return None

    # No component and no metadata: error
    if not component:
        click.echo("❌ You must specify either a component name or provide --metadata.")
        ctx.exit(1)

    # if user specified gh: as component, treat it the same as -m
    if component.startswith("gh:"):
        install_from_metadata(
            metadata_url=component,
            internal=False,
            install_dir=install_dir,
            force=force,
            command_name="sima-cli install",
        )
        return None
    
    # if the user specified cr: or ghcr: as component, install from container registry
    if component.startswith("cr:") or component.startswith("ghcr:"):
        install_from_cr(resource_spec=component, internal=internal)
        return None

    version = resolve_version(version)

    # Validate version requirement
    if component in SDK_DEPENDENT_COMPONENTS and not version:
        click.echo(f"❌ The component '{component}' requires a specific SDK version. Please provide one using -v.")
        ctx.exit(1)

    component = component.lower()

    if component in SDK_INDEPENDENT_COMPONENTS and version:
        click.echo(f"ℹ️  The component '{component}' does not require an SDK version. Ignoring -v {version}.")

    # Hardcoded component installation
    if component == "palette":
        click.echo(f"🔧 Installing SDK component 'palette' for version {version} is not implemented yet...")
    elif component == "hostdriver":
        click.echo(f"🔧 Installing SDK component 'hostdriver' for version {version}...")
        install_hostdriver(version=version, internal=internal)
    elif component == "optiview":
        click.echo("🔧 Installing tool 'optiview'...")
        install_optiview()
    else:
        # Case 4: Try to resolve metadata URL from version + tag
        try:
            metadata_url = metadata_resolver(component, version, tag)
            click.echo(f"🔧 Installing '{component}' from resolved metadata: {metadata_url}")
            if install_from_metadata(
                metadata_url=metadata_url,
                internal=internal,
                install_dir=install_dir,
                force=force,
                command_name="sima-cli install",
            ):
                click.echo("✅ Installation complete.")
        except MetadataAccessForbidden:
            if not _is_neat_install_target(component):
                raise
            _show_neat_install_fallback(component)
            install_vulcan_package(
                target=component,
                environment="production",
                package_type=tag,
                install_dir=install_dir,
                force=force,
                json_output=json_output,
                command_name="sima-cli neat install",
            )
            return None
        except click.ClickException:
            raise
        except Exception as e:
            click.echo(f"❌ Failed to resolve metadata for component '{component}': {e}")
            ctx.exit(1)

    click.echo("✅ Installation complete.")
    return None


# ----------------------
# Serial Subcommands
# ----------------------
@main.command(name="serial")
@click.option("-b", "--baud", default=115200, show_default=True, help="Baud rate for the serial connection")
@click.pass_context
def serial_cmd(ctx, baud):
    """
    Connect to the UART serial console of the DevKit.

    Automatically detects the serial port and launches a terminal emulator:

    - macOS: uses 'picocom'
    
    - Linux: uses 'picocom'
    
    - Windows: shows PuTTY/Tera Term setup instructions
    """
    connect_serial(ctx, baud)

# ----------------------
# Network Subcommands
# ----------------------
@main.command(name="network")
@click.pass_context
def network_cmd(ctx):
    """
    Setup Network IP address on the DevKit

    This command only works on the DevKit. Select an interface, then choose DHCP,
    Default Static IP, or Custom Static IP.

    Custom Static IP prompts for an IPv4 address, such as 192.168.1.50, or an
    address with a subnet prefix, such as 192.168.1.50/24. A bare address uses
    the default static profile's prefix. Invalid addresses are rejected;
    leave the prompt blank to cancel.

    Custom addresses are activated without changing the existing boot
    configuration. The default static settings are copied into a temporary
    custom profile with autoconnect disabled on NetworkManager, or a runtime
    configuration on systemd-networkd. After reboot, the board uses its
    existing startup configuration. Selecting DHCP or
    Default Static IP disables the custom configuration.
    DNS and other default static settings are inherited. If an inherited IPv4
    gateway is incompatible with the new address, enter a replacement gateway
    or leave it blank for no gateway. The default profile is not modified.

    Network changes must be made from the DevKit serial console. SSH sessions,
    including commands launched through sudo, are rejected before configuration
    changes. A replacement custom profile is activated before the old one is
    removed.

    """
    network_menu()

# ----------------------
# NVME Subcommands
# ----------------------
NVME_OPERATIONS = ("format", "remount")
@main.command(name="nvme")
@click.argument("operation", type=click.Choice(NVME_OPERATIONS, case_sensitive=False))
@click.pass_context
def nvme_cmd(ctx, operation):
    """
    Perform NVMe operations on Modalix SoM and DVT DevKits with NVMe storage.

    Available operations:

      format   - Format the NVMe drive and mount it to /media/nvme

      remount  - Remount the existing NVMe partition to /media/nvme

    Example:
      sima-cli nvme format

      sima-cli nvme remount
    """
    # Abort when not on nvme to avoid the risk of accidentally formatting
    if not is_modalix_devkit():
        raise click.ClickException("❌ This command can only be executed on the Modalix DevKit.")

    operation = operation.lower()

    if operation == "format":
        nvme_format()

    elif operation == "remount":
        try:
            nvme_remount()
        except Exception as e:
            click.echo(f"❌ Failed to remount NVMe drive: {e}")
            ctx.exit(1)

    else:
        click.echo(f"❌ Unsupported NVMe operation: {operation}")
        ctx.exit(1)

# ----------------------
# NVME Subcommands
# ----------------------
SDCARD_OPERATIONS = ("format",)
@main.command(name="sdcard")
@click.argument("operation", type=click.Choice(SDCARD_OPERATIONS, case_sensitive=False))
@click.pass_context
def sdcard_cmd(ctx, operation):
    """
    Prepare the SD Card as a data storage device for MLSoc DevKit or Modalix Early Access Unit

    Available operations:

      format   - Format the SD Card

    Example:
      sima-cli sdcard format
    """
    operation = operation.lower()

    if operation == "format":
        sdcard_format()


# ------------------------------
# Deploy-only mode subcommands
# ------------------------------
register_device_commands(main)
register_mpk_commands(main)

# ------------------------------
# packages commands
# ------------------------------
register_packages_commands(main)

# ------------------------------
# selfupdate commands
# ------------------------------
register_selfupdate_command(main)

# ----------------------
# App Zoo Subcommands
# ----------------------
# @main.group()
# @click.pass_context
# def app_zoo(ctx):
#     """Access apps from the App Zoo."""
#     pass

# @app_zoo.command("list")
# @click.option('--ver', help="SDK version")
# @click.pass_context
# def list_apps(ctx, ver):
#     """List available apps."""
#     # Placeholder: Call API to list apps
#     click.echo(f"Listing apps for version: {ver or 'latest'}")

# @app_zoo.command("get")
# @click.argument('app_name')  # Required: app name
# @click.option('--ver', help="SDK version")
# @click.pass_context
# def get_app(ctx, app_name, ver):
#     """Download a specific app."""
#     # Placeholder: Download and validate app
#     click.echo(f"Getting app '{app_name}' for version: {ver or 'latest'}")

# ----------------------
# Entry point for direct execution
# ----------------------
if __name__ == "__main__":
    main()
