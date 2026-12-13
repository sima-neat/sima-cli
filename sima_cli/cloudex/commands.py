"""CloudEx command group: ask for, connect to and give back the developer's DevKits.

Without -i every command works against Arthas through the Developer Portal
sign-in; with -i the same commands work against the internal Vulcan service and
its NeatOps leases, as they always have. --environment selects the deployment
on either side.
"""

import base64
import contextlib
import json
import os
import re
import uuid
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import click
from rich.console import Console
from rich.markup import escape
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table
from rich.text import Text

from . import power
from .client import (
    APIError,
    CloudExAPI,
    CloudExError,
    LEASE_EXPIRED,
    SessionStore,
    _remote_session_id,
    authorize_admin,
    connect,
    decode_key,
    device_metadata,
    disconnect_requires_admin,
    disconnect_session,
    find_forwarder,
    inspect_session,
    run_benchmark,
    session_expired,
    stop_local_forwarder,
)
from .arthas import (
    CONNECTABLE_STATES,
    RELEASABLE_STATES,
    WAITING_STATE,
    Arthas,
    reported_value,
)
from .installer import DEFAULT_BRANCH, install_forwarder
from .neatops import NeatOps


console = Console()


def _authorize_supported_host():
    """Prompt only where the native forwarder package can run."""
    if os.name != "nt":
        authorize_admin()


def _authorize_tunnel_cleanup(session):
    if disconnect_requires_admin(session):
        console.print("[cyan]→[/cyan] Authorizing local tunnel cleanup")
        _authorize_supported_host()


class StageProgress:
    """A compact spinner for terminals and readable milestones for logs."""

    def __init__(self, label, verbose=False):
        self.label = label
        self.verbose = verbose
        self._progress = None
        self._task = None
        self._last = None
        self._finished = False

    def __enter__(self):
        if console.is_interactive and not self.verbose:
            self._progress = Progress(
                SpinnerColumn(style="bold cyan"),
                TextColumn("[cyan]{task.description}[/cyan]"),
                TimeElapsedColumn(),
                console=console,
                transient=True,
                refresh_per_second=8,
            )
            self._progress.start()
            self._task = self._progress.add_task(self.label, total=None)
        else:
            console.print("[cyan]→[/cyan] " + self.label)
            self._last = self.label
        return self

    def update(self, label):
        if label == self._last:
            return
        self._last = label
        if self._progress:
            self._progress.update(self._task, description=label)
        else:
            console.print("[cyan]→[/cyan] " + label)

    def success(self, label):
        self._finish()
        self._finished = True
        console.print("[bold green]✓[/bold green] " + label)

    def failure(self, label):
        self._finish()
        self._finished = True
        console.print("[bold red]✗[/bold red] " + label, style="red")

    def warning(self, label):
        self._finish()
        self._finished = True
        console.print("[bold yellow]![/bold yellow] " + label)

    def _finish(self):
        if self._progress:
            self._progress.stop()
            self._progress = None

    def __exit__(self, exc_type, exc, traceback):
        self._finish()
        if exc_type is not None and not self._finished:
            console.print("[bold red]✗[/bold red] Operation failed", style="red")


def _store():
    return SessionStore()


def _short(value):
    return value[:8] if isinstance(value, str) else "—"


def _expiry_text(value, now=None):
    """Render the allocation deadline as both relative and unambiguous UTC time."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "—"
    current = time.time() if now is None else now
    remaining = int(value - current)
    elapsed = remaining < 0
    duration = abs(remaining)
    if duration < 60:
        relative = "{}s".format(duration)
    elif duration < 3600:
        relative = "{}m".format(duration // 60)
    elif duration < 86400:
        relative = "{}h {}m".format(duration // 3600, duration % 3600 // 60)
    else:
        relative = "{}d {}h".format(duration // 86400, duration % 86400 // 3600)
    label = "expired {} ago".format(relative) if elapsed else "in {}".format(relative)
    absolute = datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return label + "\n" + absolute


def _read_key_file(path):
    """Read a protected regular file without following a replaced symlink."""
    descriptor = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(str(path), flags)
        mode = os.fstat(descriptor).st_mode
        if not stat.S_ISREG(mode):
            raise CloudExError("allocation key path must be a regular file")
        if os.name != "nt" and mode & 0o077:
            raise CloudExError("allocation key file must have mode 0600 (chmod 600)")
        stream = os.fdopen(descriptor, "r", encoding="utf-8")
        descriptor = None
        with stream:
            return stream.read().strip()
    except CloudExError:
        raise
    except OSError as exc:
        raise CloudExError("allocation key file could not be read securely") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _read_allocation_profile(key_file=None, key_stdin=False):
    """Decode a key from a protected file, stdin, or a hidden prompt; never argv."""
    if key_file:
        key = _read_key_file(key_file)
    elif key_stdin and not sys.stdin.isatty():
        key = sys.stdin.readline().strip()
        if not key:
            raise CloudExError("standard input did not contain a CloudEx allocation key")
    else:
        # --key-stdin at a terminal lands here too: a plain read would echo the pasted key.
        key = click.prompt("CloudEx allocation key", hide_input=True).strip()
    return decode_key(key)


# The DevKits a developer already holds, with no key to copy out of a browser.
#
# On Arthas these are grants an operator approved and named a board for: the
# developer asked for a profile and a number of days, so this is a choice among
# what they hold, never a search for a free board and never a request for one.
# On Vulcan the equivalent is their own live allocations. Either way the key is
# fetched into memory, decoded, and handed to the connection; nothing about this
# path writes to disk.
NO_DEVKITS_ALLOCATED = "You have no DevKits allocated."
ASK_IN_PORTAL = (
    "Ask for one with sima-cli cloudex request or in the SiMa Developer Portal: an operator "
    "approves it and names the board, and then sima-cli cloudex connect connects to it."
)
NO_VULCAN_DEVKITS = NO_DEVKITS_ALLOCATED + " Request one with sima-cli -i cloudex request."
CHOOSE_WITHOUT_TERMINAL = (
    "Several DevKits are allocated to you and there is no terminal to choose in. "
    "Run this in a terminal, or pass a key with sima-cli cloudex connect --key-file FILE."
)
# A Vulcan allocation in one of these is over: it is left out of the choice, and
# waiting for one to become ready would never end.
TERMINAL_ALLOCATION_STATES = {"released", "releasing", "expired", "failed"}


def _instant(value):
    """Parse a service timestamp into epoch seconds, or None where it is unreadable.

    Arthas renders instants as ISO 8601, UTC with a Z suffix, which
    datetime.fromisoformat does not accept before Python 3.11. An unreadable
    instant renders as an unknown expiry rather than failing a connection.
    """
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    for candidate in (text, re.sub(r"\.\d+", "", text, count=1)):
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _cell(value, missing="—"):
    """Render a value a service chose as text, never as Rich markup.

    A profile or a board type is named by an operator, so a name holding square
    brackets is ordinary rather than hostile -- and an unescaped one either
    disappears into a style or raises MarkupError out of the command. Anything
    that is not a string is rendered as its text for the same reason: the row
    says what the service sent, or says nothing, and never crashes the listing.
    """
    if value is None or value == "":
        return missing
    return escape(value if isinstance(value, str) else str(value))


def _devkit_table(rows):
    """One row per granted DevKit.

    `hardware_type` and `firmware_version` tell two grants of one profile
    apart, and both are omitted -- not null -- wherever no board has been named
    or a board has reported nothing, including on a service that predates them.
    The short request ID distinguishes grants; the board ID and location are
    shown separately when the service supplies them.
    """
    table = Table("#", "DevKit", "Device ID", "Location", "Hardware", "Software", "State", "Expires", "Request",
                  title="DevKits allocated to you", header_style="bold cyan",
                  border_style="bright_black")
    for index, row in enumerate(rows, 1):
        table.add_row(
            str(index),
            _cell(row.get("profile_name"), "Unknown"),
            _cell(device_metadata(row).get("device_id")),
            _cell(device_metadata(row).get("location")),
            _cell(row.get("hardware_type")),
            _cell(reported_value(row.get("firmware_version"))),
            _cell(row.get("state"), "unknown"),
            _expiry_text(_instant(row.get("ends_at"))),
            _short(row.get("id")),
        )
    return table


def _vulcan_table(rows):
    table = Table("#", "DevKit", "Device ID", "Allocation", "State", title="DevKits allocated to you",
                  header_style="bold cyan", border_style="bright_black")
    for index, (allocation, name) in enumerate(rows, 1):
        table.add_row(str(index), _cell(name or allocation.get("target_id"), "Unknown"),
                      _cell(allocation.get("target_id")), _short(allocation.get("session_id")),
                      _cell(allocation.get("status"), "unknown"))
    return table


def _select_devkit(rows, table):
    """Choose one of the allocated DevKits, or take the only one there is."""
    console.print(table)
    if len(rows) == 1:
        return rows[0]
    if not _interactive_session_selection_available():
        raise CloudExError(CHOOSE_WITHOUT_TERMINAL)
    return rows[click.prompt("Choose a DevKit", type=click.IntRange(1, len(rows))) - 1]


def _report_no_devkits(waiting):
    """Say plainly that there is nothing to connect to. Not an error."""
    if waiting:
        console.print(
            "No DevKit of yours is ready to connect to yet. {} request{} waiting for an "
            "operator to approve it; you will be emailed when one is ready.".format(
                waiting, " is" if waiting == 1 else "s are"),
            markup=False, soft_wrap=True)
        return
    console.print(NO_DEVKITS_ALLOCATED + " " + ASK_IN_PORTAL, markup=False, soft_wrap=True)


def _developer_portal_login(force=False):
    """Sign in to the Developer Portal: the one flow every external path uses.

    `force` skips the two short-circuits that exist for a caller who only wants
    to be signed in *somehow*: `login_external` returns early when the cached
    session still validates, and `get_or_refresh_tokens` returns the stored
    tokens while the access token is inside its lifetime. Neither looks at the
    refresh token, so neither replaces a dead one.
    """
    from sima_cli.auth.devportal import login_external

    if not login_external(force=force, loginDocker=False):
        raise CloudExError("Developer Portal sign-in was not completed.")


def _arthas_login(_api):
    """Sign in on Arthas's behalf, as the NeatOps callback does for Vulcan.

    The portal sign-in belongs to this installation rather than to one service,
    so unlike the NeatOps callback this ignores the client that asked for it.

    **Forced, because this is only ever reached when the stored sign-in cannot
    authorize anything.** The audience exchange asks for a token with the
    refresh token and nothing else, so it reports `invalid_grant` while the
    cached access token may still be valid for hours -- after a revocation, or
    after a rotated token this process failed to persist. An unforced sign-in
    would see that live access token, declare the developer signed in, change
    nothing, and leave the exchange to fail a second time on the same dead
    credential: the automatic sign-in this command promises would never happen.
    """
    _developer_portal_login(force=True)
    console.print("Signed in to the Developer Portal.")


def _arthas_warning(message):
    console.print("[yellow]{}[/yellow]".format(escape(message)), soft_wrap=True)


def _arthas_api():
    return Arthas(on_login_required=_arthas_login, on_warning=_arthas_warning)


def _connect_allocated_devkit(verbose=False, attempts=None, transport="auto"):
    """Bare connect against Arthas: sign in if needed, list, pick, connect."""
    api = _arthas_api()
    # Sign-in prints a URL and waits for a browser, so it happens before any
    # progress display, which would swallow it.
    api.authenticate()
    rows, waiting, complete = api.connectable()
    if not complete:
        # Said before the empty case, which would otherwise claim the developer
        # holds nothing when the listing simply did not reach far enough.
        console.print("[yellow]Showing your most recent DevKits only; older ones were not "
                      "read. Connect to one of those with --key-file.[/yellow]", soft_wrap=True)
    if not rows:
        _report_no_devkits(waiting)
        return
    chosen = _select_devkit(rows, _devkit_table(rows))
    # The key is decoded straight into a connection profile and never stored.
    profile = dict(decode_key(api.key(chosen.get("id"))))
    profile.update(device_metadata(chosen))
    _connect_profile(profile, verbose=verbose, attempts=attempts, transport=transport)


def _vulcan_grants(api):
    """The caller's own Vulcan allocations that can still be connected to."""
    inventory = api.call("GET", "/devkits")
    names = {(device.get("cluster_id"), device.get("id")): device.get("name")
             for device in inventory.get("devices", [])}
    return [
        (allocation, names.get((allocation.get("cluster_id"), allocation.get("target_id"))))
        for allocation in inventory.get("allocations", [])
        if allocation.get("status") not in TERMINAL_ALLOCATION_STATES
    ]


def _connect_allocated_vulcan_devkit(environment, verbose=False, attempts=None, transport="auto"):
    """Bare connect against Vulcan: choose among the caller's live allocations.

    The same choice as on Arthas, over NeatOps leases. Requesting a device that
    nobody has leased yet stays sima-cli -i cloudex request.
    """
    api = _neatops_api(environment)
    rows = _vulcan_grants(api)
    if not rows:
        console.print(NO_VULCAN_DEVKITS, markup=False, soft_wrap=True)
        return
    allocation, _name = _select_devkit(rows, _vulcan_table(rows))
    profile = _allocation_profile(api, _allocation_id(allocation.get("session_id") or ""))
    _connect_profile(profile, verbose=verbose, attempts=attempts, transport=transport,
                     diagnostics_api=api)


def _with_inventory_metadata(sessions):
    """Fill older internal records from inventory without opening a sign-in flow."""
    if not _internal_cloudex():
        return sessions
    inventories = {}
    enriched = []
    for session in sessions:
        environment = session.get("environment")
        if (environment not in {"vulcan-production", "vulcan-staging"}
                or (session.get("device_id") and session.get("location"))):
            enriched.append(session)
            continue
        if environment not in inventories:
            try:
                inventories[environment] = NeatOps(environment[len("vulcan-"):]).call("GET", "/devkits")
            except CloudExError:
                inventories[environment] = {}
        inventory = inventories[environment]
        allocation = next((a for a in inventory.get("allocations", [])
                           if a.get("session_id") == session.get("allocation_id")), {})
        board = next((d for d in inventory.get("devices", [])
                      if allocation.get("target_id") and
                      (d.get("cluster_id"), d.get("id")) ==
                      (allocation.get("cluster_id"), allocation.get("target_id"))), {})
        metadata = device_metadata(allocation)
        metadata.update({k: v for k, v in device_metadata(board).items() if k == "location"})
        enriched.append(dict(session, **{k: v for k, v in metadata.items() if not session.get(k)}))
    return enriched


def _session_table(rows, show_benchmark=False):
    stream_counts = {
        measurement.get("parallel_streams") for _session, _status, measurement in rows
        if measurement.get("parallel_streams")
    }
    title = "CloudEx connections"
    if show_benchmark and len(stream_counts) == 1:
        title += " · {} parallel streams/direction".format(next(iter(stream_counts)))
    table = Table(title=title, header_style="bold cyan", border_style="bright_black")
    table.add_column("State")
    table.add_column("Device ID", style="bold", overflow="fold")
    table.add_column("Location")
    if not show_benchmark:
        table.add_column("Session")
    table.add_column("Path")
    table.add_column("Endpoint")
    if not show_benchmark:
        table.add_column("Expires")
    if show_benchmark:
        table.add_column("RTT", justify="right")
        table.add_column("H→D", justify="right")
        table.add_column("D→H", justify="right")
    for session, status, _measurement in rows:
        color = "yellow" if status["status"] in {"link unverified", "reconnecting"} else "red"
        display_status = "running (status unknown)" if status["status"] == "link unverified" else status["status"]
        state = "[green]● connected[/green]" if status["connected"] else "[{0}]● {1}[/{0}]".format(color, display_status)
        reason = status.get("reason")
        if status["status"] == "link unverified":
            reason = "Tunnel process is running; CloudEx service status check failed. Try again in a minute."
        if reason:
            state += "\n[dim]{}[/dim]".format(escape(reason))
        path = status["path"]
        if path == "direct":
            path = "[green]direct[/green]"
        elif path == "relay":
            path = "[yellow]relayed[/yellow]"
        else:
            path = "[dim]{}[/dim]".format(path)
        values = [
            state,
            _cell(device_metadata(session).get("device_id")),
            _cell(device_metadata(session).get("location")),
        ]
        if not show_benchmark:
            values.append(_short(session.get("session_id")))
        values.extend([path, session.get("target", "—")])
        if not show_benchmark:
            values.append(_expiry_text(session.get("expires_at")))
        if show_benchmark:
            if not status["connected"]:
                values.extend(["—", "—", "—"])
            elif _measurement.get("error"):
                values.extend(["[yellow]n/a[/yellow]", "—", "—"])
            else:
                values.extend([
                    "{:.1f} ms".format(_measurement["latency_ms"]),
                    "{:.1f} Mbps".format(_measurement["host_to_device_throughput_mbps"]),
                    "{:.1f} Mbps".format(_measurement["device_to_host_throughput_mbps"]),
                ])
        table.add_row(*values)
    return table


def _internal_cloudex():
    ctx = click.get_current_context(silent=True)
    return bool(ctx and isinstance(ctx.obj, dict) and ctx.obj.get("internal"))


def _require_vulcan(feature=None):
    """Refuse the NeatOps lease operations that only the internal service serves."""
    if _internal_cloudex():
        return
    ctx = click.get_current_context(silent=True)
    if feature is None:
        feature = "sima-cli cloudex " + ctx.info_name if ctx is not None else "This command"
    raise click.ClickException(
        "{} is internal and requires -i. Ask for a DevKit with sima-cli cloudex request, "
        "then connect to it with sima-cli cloudex connect.".format(feature)
    )


ENVIRONMENTS = ("production", "staging")
STAGING_VARIABLE = "USE_STAGING_DEV_PORTAL"


def _environment_option(function):
    """--environment, shared by every command that reaches a service.

    No default of its own, so an environment variable that already chose one can
    be told apart from an option that says the opposite.
    """
    return click.option(
        "--environment", type=click.Choice(ENVIRONMENTS), default=None,
        help="Deployment to use: production (default) or staging. Selects the Developer Portal "
             "and Arthas, or Vulcan with -i.",
    )(function)


def _staging_variable_set():
    return os.getenv(STAGING_VARIABLE, "false").lower() in ("1", "true", "yes")


def _restore_staging_variable(previous):
    """Put USE_STAGING_DEV_PORTAL, and the portal endpoints it selects, back as they were."""
    if previous is None:
        os.environ.pop(STAGING_VARIABLE, None)
    else:
        os.environ[STAGING_VARIABLE] = previous
    from sima_cli.auth.devportal import configure_portal_environment
    configure_portal_environment()


def _select_environment(environment):
    """Settle the deployment this invocation uses, and return its name.

    With -i it is the Vulcan environment, production unless asked otherwise.
    Without -i it is the Developer Portal and Arthas pair: --environment, or
    USE_STAGING_DEV_PORTAL as an alias for staging. The two move together --
    a token from one Auth0 tenant is refused by the other deployment -- so the
    option sets the variable for this command and points the portal sign-in at
    the same side, and both are put back when the command ends so nothing else
    in the process is left on staging. Where the variable already says staging
    and the option says production, nothing is guessed: the command stops
    before it signs in.
    """
    if _internal_cloudex():
        return environment or "production"
    staging = _staging_variable_set()
    if environment == "production" and staging:
        raise click.UsageError(
            "--environment production contradicts {}={}; unset the variable or use "
            "--environment staging.".format(STAGING_VARIABLE, os.getenv(STAGING_VARIABLE)))
    if environment == "staging" and not staging:
        from sima_cli.auth.devportal import configure_portal_environment
        previous = os.environ.get(STAGING_VARIABLE)
        os.environ[STAGING_VARIABLE] = "true"
        configure_portal_environment()
        ctx = click.get_current_context(silent=True)
        if ctx is not None:
            ctx.call_on_close(lambda: _restore_staging_variable(previous))
        staging = True
    return "staging" if staging else "production"


def _environment_suffix(environment):
    """What to append to a suggested command so it reaches the same deployment."""
    return " --environment staging" if environment == "staging" else ""


@click.group(name="cloudex")
@click.option("-i", "--internal", is_flag=True, help="Use the internal SiMa CloudEx service, authorized SiMa employees only.")
@click.pass_context
def cloudex_group(ctx, internal):
    """Ask for a DevKit and connect to it over an encrypted tunnel."""
    ctx.ensure_object(dict)
    ctx.obj["internal"] = internal or ctx.obj.get("internal", False) or os.getenv("SIMA_CLI_INTERNAL", "0") in ("1", "true", "yes")


@cloudex_group.command("connect")
@click.option(
    "--key-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Read the allocation key from a mode-0600 file.",
)
@click.option(
    "--key-stdin",
    is_flag=True,
    help="Read the allocation key from standard input for automation.",
)
@click.option(
    "--key-prompt",
    is_flag=True,
    help="Ask for an allocation key at a hidden prompt instead of listing your DevKits.",
)
@click.option("--allocation", help="Connect to an internal allocation ID without copying a key (requires -i).")
@_environment_option
@click.option(
    "--transport",
    type=click.Choice(["auto", "p2p", "turn"]),
    default="auto",
    hidden=True,
    help="Troubleshooting only: force a connection path instead of trying direct first, then the relay.",
)
@click.option(
    "--attempts",
    type=click.IntRange(1, 5),
    hidden=True,
    help="Troubleshooting only: the most direct attempts to make before the relay attempt.",
)
@click.option(
    "--verbose",
    is_flag=True,
    help="Print each sanitized connection stage for troubleshooting.",
)
def connect_command(key_file, key_stdin, key_prompt, allocation, environment, transport, attempts, verbose):
    """Connect to a DevKit allocated to you; with no options, choose from your own.

    With no key and no allocation, this signs in to the SiMa Developer Portal if
    needed, lists the DevKits already allocated to you, and connects to the one
    you pick. Its key is held in memory only. With -i the same choice is made
    over your internal Vulcan allocations.
    """
    if sum(bool(value) for value in (key_file, key_stdin, key_prompt, allocation)) > 1:
        raise click.UsageError("Use only one of --key-file, --key-stdin and --key-prompt; "
                               "--allocation must be used alone.")
    environment = _select_environment(environment)
    try:
        if allocation:
            _require_vulcan("sima-cli cloudex connect --allocation")
            api = _neatops_api(environment)
            profile = _allocation_profile(api, _allocation_id(allocation))
            _connect_profile(profile, verbose=verbose, attempts=attempts, transport=transport, diagnostics_api=api)
            return
        if key_file or key_stdin or key_prompt:
            profile = _read_allocation_profile(key_file, key_stdin)
            _connect_profile(profile, verbose=verbose, attempts=attempts, transport=transport)
            return
        if _internal_cloudex():
            _connect_allocated_vulcan_devkit(environment, verbose=verbose, attempts=attempts,
                                             transport=transport)
            return
        _connect_allocated_devkit(verbose=verbose, attempts=attempts, transport=transport)
    except CloudExError as exc:
        raise click.ClickException(str(exc)) from exc


@cloudex_group.command("update")
@click.option(
    "--branch",
    default=DEFAULT_BRANCH,
    show_default=True,
    hidden=True,
    help="Internal: install the forwarder from this source branch (requires -i).",
)
def update_command(branch):
    """Install or update the native CloudEx forwarder."""
    # The branch selects which build runs as root during installation, so leave
    # that choice to internal callers and install the released branch otherwise.
    if branch != DEFAULT_BRANCH:
        _require_vulcan("sima-cli cloudex update --branch")
    try:
        console.print("[cyan]→[/cyan] Authorizing CloudEx forwarder installation")
        _authorize_supported_host()
        with StageProgress("Updating CloudEx forwarder from {}".format(branch)) as progress:
            result = install_forwarder(branch, progress=progress)
            progress.success("CloudEx forwarder updated from {}".format(result["branch"]))
        console.print("  [dim]Version[/dim]  {}".format(result["version"]))
        console.print("  [dim]Path[/dim]     {}".format(result["path"]))
    except CloudExError as exc:
        raise click.ClickException(str(exc)) from exc


def _resolve_session(sessions, selector):
    matches = [
        session for session in sessions
        if session["session_id"] == selector or session["session_id"].startswith(selector)
    ]
    if not matches:
        raise click.ClickException("No CloudEx session matches '{}'".format(selector))
    if len(matches) > 1:
        raise click.ClickException("Session prefix '{}' is ambiguous".format(selector))
    return matches[0]


def _interactive_session_selection_available():
    return sys.stdin.isatty()


def _select_checkboxes(choices, *, message, instruction, mandatory=True):
    from InquirerPy import inquirer

    return set(inquirer.checkbox(
        message=message,
        choices=choices,
        instruction=instruction,
        mandatory=mandatory,
        enabled_symbol="[x]",
        disabled_symbol="[ ]",
        pointer="❯",
        transformer=lambda selected: (
            "{} selected".format(len(selected)) if selected else "None selected"
        ),
    ).execute() or [])


def _choose_sessions(sessions):
    """Select one or more local connection records without probing them."""
    choices = [{"name": _session_choice_label(s), "value": s["session_id"]} for s in sessions]
    selected = _select_checkboxes(
        choices,
        message="Select CloudEx connections to disconnect:",
        instruction="Space to select, Enter to disconnect selected connections",
    )
    return [session for session in sessions if session["session_id"] in selected]


def _session_choice_label(session):
    expiry = _expiry_text(session.get("expires_at")).replace("\n", " · ")
    metadata = device_metadata(session)
    return "Device ID: {} · Location: {} · Session: {} · {} · {}".format(
        metadata.get("device_id", "—"), metadata.get("location", "—"),
        _short(session.get("session_id")), session.get("target", "unknown endpoint"), expiry
    )


def _choose_session(sessions):
    """Pick exactly one recorded connection."""
    from InquirerPy import inquirer

    selected = inquirer.select(
        message="Select the CloudEx DevKit to power-cycle:",
        choices=[{"name": _session_choice_label(s), "value": s["session_id"]} for s in sessions],
        pointer="❯",
    ).execute()
    return [session for session in sessions if session["session_id"] == selected]


def _select_recorded_sessions(sessions, selector, choose, multiple_hint):
    """Shared by disconnect and power-cycle: explicit, only, picker, or fail closed."""
    if selector:
        return [_resolve_session(sessions, selector)]
    if len(sessions) == 1:
        return list(sessions)
    if not _interactive_session_selection_available():
        raise click.ClickException(multiple_hint)
    return choose(sessions)


@cloudex_group.command("disconnect")
@click.option("--session", "session_id", help="Session ID or unique prefix to disconnect.")
@click.option("--all", "disconnect_all", is_flag=True, help="Disconnect every recorded CloudEx session.")
def disconnect_command(session_id, disconnect_all):
    """Disconnect one or all CloudEx sessions."""
    if session_id and disconnect_all:
        raise click.UsageError("Use either --session or --all, not both.")
    store = _store()
    sessions = store.list()
    if not sessions:
        console.print("[dim]No CloudEx connections are recorded.[/dim]")
        return
    if disconnect_all:
        selected = sessions
    else:
        selected = _select_recorded_sessions(
            sessions, session_id, _choose_sessions,
            "Multiple sessions are recorded; use --session ID or --all.",
        )
    if not selected:
        console.print("[dim]No CloudEx connections selected.[/dim]")
        return
    failures = []
    for session in selected:
        label = session.get("device", "DevKit " + _short(session.get("allocation_id")))
        try:
            _authorize_tunnel_cleanup(session)
            with StageProgress("Disconnecting {}".format(label)) as progress:
                result = disconnect_session(session, store, progress, authorize=False)
                if result == "stale":
                    progress.success("Removed stale record for {}; newer connection retained".format(label))
                elif result == "expired":
                    progress.success("Removed expired local record for {}".format(label))
                else:
                    progress.success("Disconnected {}".format(label))
        except CloudExError as exc:
            failures.append("{}: {}".format(label, exc))
    if failures:
        raise click.ClickException("; ".join(failures))


POWER_INTERRUPTION = "Power will be interrupted for 5 seconds."
RESUME_COMMAND = "sima-cli cloudex power-cycle"
POWER_RESUME_HINT = "Rerun {} to resume.".format(RESUME_COMMAND)


def _session_profile(session):
    """Rebuild the allocation credential already held in a mode-0600 session record."""
    return {
        "environment": session.get("environment", ""),
        "api_url": session["api_url"],
        "requester": session["requester"],
        "allocation_id": session["allocation_id"],
        "allocation_secret": session["api_secret"],
        **device_metadata(session),
    }


def _device_name(session=None, operation=None, allocation_id=None):
    for source in (session, operation):
        if source and isinstance(source.get("device"), str) and source["device"]:
            return source["device"]
    return "DevKit " + _short(allocation_id)


def _pending_operation(pending, sessions, selector, key_profile):
    if selector:
        allocation_id = _resolve_session(sessions, selector)["allocation_id"]
    elif key_profile:
        allocation_id = key_profile["allocation_id"]
    elif len(pending) > 1:
        names = ", ".join(_device_name(operation=o, allocation_id=o["allocation_id"]) for o in pending)
        raise click.ClickException(
            "Several power cycles are pending ({}); choose one with --session ID or --key-file.".format(names)
        )
    else:
        return pending[0] if pending else None
    return next((o for o in pending if o["allocation_id"] == allocation_id), None)


def _allocation_session(sessions, allocation_id, preferred=None):
    matches = [s for s in sessions if s.get("allocation_id") == allocation_id]
    return next((s for s in matches if s["session_id"] == preferred), matches[0] if matches else None)


def _require_key(key_profile, can_prompt, missing):
    if key_profile:
        return key_profile
    if not can_prompt:
        raise click.UsageError(missing + " Supply the allocation key with --key-file or --key-stdin.")
    console.print(missing, markup=False, soft_wrap=True)
    return _read_allocation_profile()


def _saved_cycle_key_help(operation):
    device = _device_name(operation=operation, allocation_id=operation["allocation_id"])
    return (
        "An unfinished power-cycle request is saved for {}.\n"
        "Allocation: {}\n"
        "CloudEx resumes saved requests before starting another power cycle. "
        "This request's local connection record is missing, so the CLI no longer has "
        "the allocation credential needed to resume it.\n"
        "Enter the key for this allocation to resume, or press Ctrl+C to cancel.\n"
        "To discard only the saved request, run: sima-cli cloudex power-cycle --abandon\n"
        "Discarding the saved request sends nothing to the DevKit.\n"
        "To select a current connection instead, run sima-cli cloudex list, then "
        "sima-cli cloudex power-cycle --session SESSION_ID."
    ).format(device, operation["allocation_id"])


def _confirm_power_cycle(device, yes, can_prompt):
    if yes:
        return True
    if not can_prompt:
        raise click.UsageError("--yes is required when standard input is not interactive.")
    return click.confirm("Power-cycle {}? {}".format(device, POWER_INTERRUPTION), default=False)


def _retain_credential(store, session):
    """Keep the stale record (and its credential) until a new connection replaces it.

    connect() removes records it reconciles; restoring this one after a failed
    attempt lets a later rerun resume without asking for the key again.
    """
    if session and not any(s.get("allocation_id") == session["allocation_id"] for s in store.list()):
        # Restore only the credential-bearing record, never the stopped
        # forwarder's PID or a connected status that is no longer true.
        retained = dict(session, status="disconnected")
        retained.pop("forwarder_pid", None)
        store.write(retained)


def _stop_obsolete_forwarders(store, allocation_id, cycle_completed_at, by_attempt=False):
    """Stop tunnels that predate the relay cycle; a newer connection is kept."""
    obsolete = [
        s for s in store.list()
        if s.get("allocation_id") == allocation_id and _created_before(s, cycle_completed_at, by_attempt)
    ]
    for session in obsolete:
        _authorize_tunnel_cleanup(session)
        remote_session_id = _remote_session_id(session, store)
        stop_local_forwarder(session)
        # Older records kept the server ID only in the report we are retiring.
        session["remote_session_id"] = remote_session_id
        session.pop("forwarder_pid", None)
        session["status"] = "disconnected"
        store.write(session)
        # A dead pre-cycle forwarder may have left a terminal recovery report.
        store.runtime_paths(session["session_id"])[2].unlink(missing_ok=True)


def _created_before(session, moment, by_attempt=False):
    # Against a cutoff observed during the cycle, a tunnel is as new as its
    # connection: a connect() that started before may have come up after it.
    # Against the submission (by_attempt), its attempt start decides: the
    # service refuses new peers from submission until the cycle is final, and
    # disconnects the one it found, so an attempt begun before is dead.
    for key in (("created_at",) if by_attempt else ("connected_at", "created_at")):
        value = session.get(key)
        if not isinstance(value, bool) and isinstance(value, (int, float)):
            return value <= moment
    return True  # Older records lack both times; treat them as obsolete.


def _has_newer_connection(store, allocation_id, cycle_completed_at):
    return any(
        s.get("allocation_id") == allocation_id and not _created_before(s, cycle_completed_at)
        for s in store.list()
    )


def _still_unreadable(operations, path):
    allocation_id = os.path.basename(path)[:-len(".json")]
    try:
        if power.valid_allocation_id(allocation_id):
            operations.load(allocation_id)
        else:
            operations.list()
    except power.UnreadableOperation as exc:
        return exc.path == path
    return False


def _reconnect_after_cycle(profile, store, session, device):
    _authorize_supported_host()
    api = CloudExAPI.from_profile(profile)
    deadline = time.monotonic() + power.DEVICE_RETURN_TIMEOUT_SECONDS
    with StageProgress("Reconnecting CloudEx") as progress:
        while True:
            try:
                connected = connect(profile, store, progress)
            except CloudExError as exc:
                if power.device_not_ready(exc) and time.monotonic() < deadline:
                    progress.update("Waiting for {} to return".format(device))
                    power.sleep(power.DEVICE_RETURN_POLL_SECONDS)
                    # The failed attempt's ICE session holds the allocation until the
                    # appliance confirms its cleanup; a new one is refused before then.
                    remaining = deadline - time.monotonic()
                    try:
                        cleared = remaining > 0 and power.wait_for_peer_cleanup(api, progress, timeout=remaining)
                    except CloudExError as probe:
                        if power.allocation_ended(probe):
                            raise  # the caller drops the ended allocation's saved cycle
                        cleared = False  # report the reconnect failure, not the status probe
                    if cleared:
                        continue
                if power.allocation_ended(exc):
                    raise  # nothing left to resume; the caller reports it
                progress.warning("{} did not reconnect yet".format(device))
                reason = power.api_error_message(exc) if isinstance(exc, APIError) else str(exc)
                raise power.PowerCyclePending(power.PARTIAL_SUCCESS + "\nLast error: " + reason) from exc
            finally:
                _retain_credential(store, session)
            _drop_stopped_siblings(store, connected)
            progress.success("{} power-cycled and CloudEx reconnected".format(device))
            return connected


def _drop_stopped_siblings(store, connected):
    """Forget the allocation's stopped pre-cycle records once a tunnel is up again.

    connect() reuses a tunnel opened after the cycle without reconciling older
    records, so the one retained for resuming would otherwise stay listed and
    make the next run ask which session to use.
    """
    for recorded in store.list():
        if (recorded.get("allocation_id") == connected.get("allocation_id")
                and recorded.get("session_id") != connected.get("session_id")
                and recorded.get("status") == "disconnected" and "forwarder_pid" not in recorded):
            store.delete(recorded["session_id"])


ALLOCATION_ENDED = (
    "The relay power cycle of {} completed, but its CloudEx allocation has ended, so it cannot be "
    "reconnected. The saved power-cycle state was removed; request a new DevKit in the SiMa "
    "Developer Portal, or in NeatOps with -i."
)
ALLOCATION_ENDED_TUNNEL_KEPT = (
    " The ended connection's local tunnel could not be stopped; remove it with "
    "sima-cli cloudex disconnect --session {}."
)


def _drop_ended_allocation(store, operations, allocation_id, device):
    """Forget an ended allocation's saved cycle so it never hijacks a later run."""
    kept = []
    for recorded in store.list():
        if recorded.get("allocation_id") != allocation_id:
            continue
        try:
            _authorize_tunnel_cleanup(recorded)
            stop_local_forwarder(recorded)
        except CloudExError:
            kept.append(recorded["session_id"])  # its forwarder may still run
            continue
        store.delete(recorded["session_id"])
    operations.delete(allocation_id)
    message = ALLOCATION_ENDED.format(device)
    if kept:
        message += ALLOCATION_ENDED_TUNNEL_KEPT.format(kept[0][:8])
    raise power.AllocationEnded(message)


LOCK_UNSUPPORTED_WARNING = (
    "Warning: this filesystem does not support file locking, so concurrent sima-cli power-cycle "
    "runs for this DevKit are not serialized. Avoid running more than one at a time; a second "
    "power cycle is still never sent for a saved request."
)


def _lock_allocation(held, operations, allocation_id):
    if not held.enter_context(operations.lock(allocation_id)):
        console.print(LOCK_UNSUPPORTED_WARNING, style="yellow", markup=False, soft_wrap=True)


def _run_power_cycle(session_id, key_file, key_stdin, yes, no_reconnect, abandon):
    can_prompt = _interactive_session_selection_available() and not key_stdin
    store = _store()
    operations = power.OperationStore(store.root)
    sessions = store.list()
    key_profile = _read_allocation_profile(key_file, key_stdin) if (key_file or key_stdin) else None
    target = (_resolve_session(sessions, session_id)["allocation_id"] if session_id
              else key_profile["allocation_id"] if key_profile else None)
    try:
        if target:
            # Records are per allocation: a damaged one for another DevKit must
            # not block the DevKit the user selected.
            selected = operations.load(target)
            pending = [selected] if selected else []
        else:
            pending = operations.list()
    except power.UnreadableOperation as exc:
        if not abandon:
            raise
        # A targeted request reads only its own record, so it can never discard
        # another DevKit's unconfirmed cycle (whose next run could cycle again).
        if not yes:
            if not can_prompt:
                raise click.UsageError("--yes is required when standard input is not interactive.")
            if not click.confirm("Discard the unreadable power-cycle state {}? Nothing is sent to the DevKit.".format(exc.path), default=False):
                return
        with contextlib.ExitStack() as held:
            allocation_id = os.path.basename(exc.path)[:-len(".json")]
            if power.valid_allocation_id(allocation_id):
                _lock_allocation(held, operations, allocation_id)
            if not _still_unreadable(operations, exc.path):
                console.print("The power-cycle state {} changed in another sima-cli run; nothing was "
                              "discarded.".format(exc.path), markup=False, soft_wrap=True)
                return
            operations.discard(exc.path)
        console.print("Discarded unreadable power-cycle state {}.".format(exc.path), markup=False, soft_wrap=True)
        return
    operation = _pending_operation(pending, sessions, session_id, key_profile)

    # One run at a time per allocation drives the state machine; a concurrent
    # resume would otherwise advance a stale copy and redo cleanup.
    with contextlib.ExitStack() as held:
        if abandon:
            if operation is None:
                console.print("[dim]No pending CloudEx power cycle.[/dim]")
                return
            device = _device_name(operation=operation, allocation_id=operation["allocation_id"])
            if not yes:
                if not can_prompt:
                    raise click.UsageError("--yes is required when standard input is not interactive.")
                if not click.confirm("Discard the saved power-cycle state for {}? Nothing is sent to the DevKit.".format(device), default=False):
                    return
            _lock_allocation(held, operations, operation["allocation_id"])
            # Confirmation can take a while: delete only the request the user confirmed,
            # never a newer one another run recorded meanwhile.
            current = operations.load(operation["allocation_id"])
            if current is None or current["request_id"] != operation["request_id"]:
                console.print("The saved power-cycle state for {} changed in another sima-cli run; "
                              "nothing was discarded.".format(device), markup=False)
                return
            operations.delete(operation["allocation_id"])
            console.print("Discarded the saved power-cycle state for {}.".format(device), markup=False)
            return

        if operation is None:
            if key_profile:
                profile = key_profile
                session = _allocation_session(sessions, profile["allocation_id"])
            elif sessions or session_id:
                eligible = _with_inventory_metadata([s for s in sessions if not session_expired(s)])
                if not eligible and not session_id:
                    console.print("[dim]No unexpired CloudEx connections are recorded.[/dim]")
                    return
                session = _select_recorded_sessions(
                    eligible, session_id, _choose_session,
                    "Multiple sessions are recorded; use --session ID.",
                )
                if not session:
                    console.print("[dim]No CloudEx DevKit selected.[/dim]")
                    return
                session = session[0]
                profile = _session_profile(session)
            else:
                profile = _require_key(None, can_prompt, "No CloudEx connection is recorded.")
                session = None
            allocation_id = profile["allocation_id"]
            device = _device_name(session=session, allocation_id=allocation_id)
            if not _confirm_power_cycle(device, yes, can_prompt):
                console.print("Power cycle cancelled.")
                return
            _lock_allocation(held, operations, allocation_id)
            operation = power.new_operation(allocation_id, session and session["session_id"], device)
            try:
                operations.create(operation)
            except power.OperationExists:
                raise click.ClickException(
                    "A power cycle for {} is already pending or in progress in another sima-cli run. "
                    "Rerun sima-cli cloudex power-cycle to resume it; no new cycle was sent.".format(device)
                ) from None
        else:
            allocation_id = operation["allocation_id"]
            _lock_allocation(held, operations, allocation_id)
            # Re-read under the lock: another run may have advanced or finished it.
            operation = operations.load(allocation_id)
            if operation is None:
                console.print("The saved power cycle was already finished by another sima-cli run.")
                return
            session = _allocation_session(sessions, allocation_id, operation.get("session_id"))
            if session and not key_profile:
                profile = _session_profile(session)
            else:
                profile = _require_key(key_profile, can_prompt,
                                       _saved_cycle_key_help(operation))
            if profile["allocation_id"] != allocation_id:
                raise click.UsageError("That allocation key belongs to a different DevKit than the saved power cycle.")
            device = _device_name(session, operation, allocation_id)
            if operation["phase"] == power.PREPARED:
                # The request may never have left this host: confirm again, but reuse its ID.
                console.print("Resuming the saved power-cycle request for {}.".format(device), markup=False)
                if not _confirm_power_cycle(device, yes, can_prompt):
                    console.print("Power cycle cancelled; the saved request is kept.")
                    return
            else:
                console.print("Resuming the power cycle of {} (no new cycle will be sent).".format(device), markup=False)

        api = CloudExAPI.from_profile(profile)
        phase = operation["phase"]
        if phase in (power.PREPARED, power.CYCLE_SUBMITTED):
            with StageProgress("Requesting power cycle" if phase == power.PREPARED else "Checking power cycle status") as progress:
                try:
                    if phase == power.PREPARED:
                        power.submit_cycle(api, operations, operation)
                        progress.update("Power cycle in progress")
                    power.wait_for_cycle(api, operations, operation, progress)
                except power.PowerCycleRejected:
                    progress.failure("Power cycle did not complete")
                    raise
                except power.PowerCyclePending:
                    progress.warning("Power cycle status is not confirmed yet")
                    raise
                progress.success("Relay cycle completed")
            phase = operation["phase"]

        if no_reconnect:
            operations.delete(allocation_id)
            console.print("Relay power returned; {} may still be booting. CloudEx reconnection was skipped; "
                          "the previous tunnel may be stale. Reconnect with sima-cli cloudex connect "
                          "or remove it with sima-cli cloudex disconnect.".format(device), markup=False)
            return

        if phase != power.COMPLETED and session and session_expired(session):
            _drop_ended_allocation(store, operations, allocation_id, device)
        try:
            if phase == power.CYCLE_COMPLETED:
                console.print("[cyan]→[/cyan] Cleaning up the previous CloudEx connection")
                _stop_obsolete_forwarders(store, allocation_id, power.cycle_completed_at(operation),
                                          by_attempt=operation.get("completion_observed") is not True)
                power.advance(operations, operation, power.WAITING_FOR_DEVICE)
                phase = operation["phase"]
            if phase == power.WAITING_FOR_DEVICE:
                with StageProgress("Waiting for {} to return".format(device)) as progress:
                    if (operation.get("completion_observed") is True
                            and _has_newer_connection(store, allocation_id, power.cycle_completed_at(operation))):
                        # The allocation's live ICE session belongs to a tunnel opened
                        # after the cycle; it will never close, and connect() reuses it.
                        # Only a completion watched live gives a cutoff precise enough to
                        # tell such a tunnel from one the power cut itself killed.
                        progress.success("A CloudEx connection made after the power cycle is kept")
                    elif power.wait_for_peer_cleanup(api, progress):
                        progress.success("Previous CloudEx connection closed")
                    else:
                        progress.warning("Previous CloudEx connection is still closing; reconnect will reconcile it")
                power.advance(operations, operation, power.RECONNECTING)
                phase = operation["phase"]
            if phase == power.RECONNECTING:
                connected = _reconnect_after_cycle(profile, store, session, device)
                power.advance(operations, operation, power.COMPLETED)
                console.print("  [dim]SSH[/dim]      [bold]ssh sima@{}[/bold]".format(connected["target"]))
        except power.PowerCyclePending:
            raise
        except CloudExError as exc:
            if power.allocation_ended(exc):
                _drop_ended_allocation(store, operations, allocation_id, device)
            raise power.PowerCyclePending(power.PARTIAL_SUCCESS + "\nLast error: " + str(exc)) from exc
        if operation["phase"] == power.COMPLETED:
            operations.delete(allocation_id)


@cloudex_group.command("power-cycle")
@click.option("--session", "session_id", help="Session ID or unique prefix of the DevKit to power-cycle.")
@click.option(
    "--key-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Read the allocation key from a mode-0600 file.",
)
@click.option("--key-stdin", is_flag=True, help="Read the allocation key from standard input (requires --yes).")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation; required without an interactive terminal.")
@click.option("--no-reconnect", is_flag=True, help="Stop after the relay power event instead of reconnecting CloudEx.")
@click.option("--abandon", is_flag=True, help="Discard a pending power-cycle record without sending anything.")
def power_cycle_command(session_id, key_file, key_stdin, yes, no_reconnect, abandon):
    """Power-cycle your allocated DevKit and reconnect CloudEx.

    A rerun resumes an interrupted power cycle without cycling again.
    """
    if key_file and key_stdin:
        raise click.UsageError("Use either --key-file or --key-stdin, not both.")
    if session_id and (key_file or key_stdin):
        raise click.UsageError("--session uses the recorded credential; do not combine it with a key option.")
    if key_stdin and not yes:
        raise click.UsageError("--key-stdin requires --yes because standard input cannot confirm.")
    try:
        _run_power_cycle(session_id, key_file, key_stdin, yes, no_reconnect, abandon)
    except power.PowerCycleRejected as exc:
        raise click.ClickException(str(exc)) from exc
    except power.PowerCyclePending as exc:
        message = str(exc)
        if not message.startswith(power.PARTIAL_SUCCESS):
            # The agreed partial-success sentence (vulcan#238) already names the
            # command to rerun, and it is the one that works now that CloudEx
            # needs no -i. Every other pending state still needs it spelled out.
            message += ". The power-cycle state is saved. " + POWER_RESUME_HINT
        console.print(message, style="yellow", markup=False, soft_wrap=True)
        raise click.exceptions.Exit(1)
    except KeyboardInterrupt:
        console.print("Interrupted. Any saved power-cycle state is kept; " + POWER_RESUME_HINT,
                      style="yellow", markup=False, soft_wrap=True)
        raise click.exceptions.Exit(130)
    except CloudExError as exc:
        raise click.ClickException(str(exc)) from exc


@cloudex_group.command("list")
@click.option("--benchmark", is_flag=True, help="Stress-test RTT and maximum bidirectional throughput for each connection.")
@click.option("--duration", type=click.IntRange(1, 60), default=10, show_default=True,
              help="Throughput measurement window in seconds.")
def list_command(benchmark, duration):
    """List locally recorded CloudEx connections."""
    store = _store()
    sessions = _with_inventory_metadata([s for s in store.list() if not session_expired(s)])
    if not sessions:
        console.print("[dim]No CloudEx connections are recorded.[/dim]")
        return
    forwarder = None
    if benchmark:
        try:
            forwarder = find_forwarder()
        except CloudExError:
            try:
                with StageProgress(
                    "CloudEx forwarder is missing; installing from {}".format(DEFAULT_BRANCH)
                ) as progress:
                    result = install_forwarder(DEFAULT_BRANCH, progress=progress)
                    forwarder = result["path"]
                    progress.success("CloudEx forwarder installed")
            except CloudExError as exc:
                raise click.ClickException(str(exc)) from exc
    rows = []
    for session in sessions:
        status = inspect_session(session, store)
        if status.get("reason") == LEASE_EXPIRED:
            continue
        measurement = {}
        if benchmark and status["connected"]:
            device = session.get("device", _short(session["session_id"]))
            with StageProgress("Benchmarking {}".format(device)) as progress:
                try:
                    measurement = run_benchmark(forwarder, session["target"], duration)
                    progress.success("Benchmark complete")
                except CloudExError as exc:
                    measurement = {"error": str(exc)}
                    progress.warning("Benchmark unavailable for {}".format(device))
        rows.append((session, status, measurement))
    if not rows:
        console.print("[dim]No CloudEx connections are recorded.[/dim]")
        return
    console.print(_session_table(rows, show_benchmark=benchmark))
    if benchmark:
        console.print("[bold cyan]Allocation expiry[/bold cyan]")
        for session, _status, _measurement in rows:
            label = session.get("device", "DevKit " + _short(session.get("allocation_id")))
            console.print("  {}: {}".format(label, _expiry_text(session.get("expires_at")).replace("\n", " · ")))
    if benchmark and any(row[2].get("error") for row in rows):
        console.print("[yellow]Some benchmarks were unavailable; verify the DevKit is running a forwarder with parallel bidirectional benchmark support. Existing tunnels were left connected.[/yellow]")


def register_cloudex_commands(main):
    main.add_command(cloudex_group)


def _connect_profile(profile, verbose=False, attempts=None, transport="auto", *, diagnostics_api=None,
                     announce_authorization=True):
    if announce_authorization:
        console.print("[cyan]→[/cyan] Authorizing encrypted tunnel access")
    # When the caller already authorized, this only renews sudo's cached credentials.
    _authorize_supported_host()
    with StageProgress("Preparing CloudEx connection", verbose=verbose) as progress:
        options = {"report_diagnostics": diagnostics_api.report_cloudex_diagnostics} if diagnostics_api else {}
        session = connect(profile, _store(), progress, attempts=attempts, transport=transport, **options)
        progress.success("Connected to {}".format(session["device"]))
    path = session.get("ice_path", "unknown")
    path_text = "direct" if path == "direct" else "relayed" if path == "relay" else path
    console.print("  [dim]Session[/dim]  {}".format(_short(session["session_id"])))
    console.print("  [dim]Path[/dim]     {}".format(path_text))
    console.print("  [dim]SSH[/dim]      [bold]ssh sima@{}[/bold]".format(session["target"]))


DURATIONS = {"1h": 3600, "4h": 14400, "8h": 28800, "1d": 86400, "7d": 604800, "4w": 2419200}


def _allocation_id(value):
    if len(value) != 32 or any(c not in "0123456789abcdef" for c in value):
        raise CloudExError("Use the full 32-character allocation ID from sima-cli -i cloudex devices")
    return value


def _allocation_profile(api, allocation_id, timeout=180):
    deadline = time.monotonic() + timeout
    with StageProgress("Waiting for device preparation") as progress:
        while True:
            inventory = api.call("GET", "/devkits")
            allocation = next((a for a in inventory.get("allocations", []) if a["session_id"] == allocation_id), None)
            if not allocation or allocation.get("status") in TERMINAL_ALLOCATION_STATES:
                raise CloudExError("Allocation is unavailable; check sima-cli -i cloudex devices")
            if allocation.get("status") in {"ready", "active"}:
                profile = api.call("POST", "/devkits/allocations/" + allocation_id + "/profile", {})
                # Reuse the same strict profile validation as manually supplied keys.
                profile = decode_key(base64.b64encode(json.dumps(profile).encode()).decode())
                profile.update(device_metadata(allocation))
                board = next((d for d in inventory.get("devices", [])
                              if (d.get("cluster_id"), d.get("id")) ==
                              (allocation.get("cluster_id"), allocation.get("target_id"))), {})
                profile.update({k: v for k, v in device_metadata(board).items() if k == "location"})
                progress.success("Device is ready")
                return profile
            if time.monotonic() >= deadline:
                raise CloudExError("Device preparation timed out. Allocation {} is retained; retry with sima-cli -i cloudex connect --allocation {} or release it".format(allocation_id, allocation_id))
            time.sleep(2)


def _neatops_login(api):
    api.login(lambda url: console.print("Open this URL in a browser on this computer:\n" + url, markup=False, soft_wrap=True))
    console.print("[green]Signed in to NeatOps ({})[/green]".format(api.environment))


def _neatops_api(environment):
    _require_vulcan()
    return NeatOps(environment, on_login_required=_neatops_login)


@cloudex_group.command("login")
@_environment_option
def login_command(environment):
    """Sign in to the Developer Portal, or the internal service with -i."""
    environment = _select_environment(environment)
    if not _internal_cloudex():
        try:
            _developer_portal_login()
        except CloudExError as exc:
            raise click.ClickException(str(exc)) from exc
        console.print("Signed in to the Developer Portal. "
                      "Connect to a DevKit allocated to you with sima-cli cloudex connect.")
        return
    try:
        _neatops_login(NeatOps(environment))
    except CloudExError as exc:
        raise click.ClickException(str(exc)) from exc


@cloudex_group.command("logout")
@_environment_option
def logout_command(environment):
    """Sign out of the Developer Portal, or the internal service with -i; keep leases."""
    environment = _select_environment(environment)
    if not _internal_cloudex():
        from sima_cli.auth.auth0 import clear_external_login_state
        clear_external_login_state()
        console.print("Signed out of the Developer Portal.")
        return
    try:
        NeatOps(environment).logout()
        console.print("Signed out of NeatOps. Existing device leases are unchanged.")
    except CloudExError as exc:
        raise click.ClickException(str(exc)) from exc


def _device_category_styles(devices):
    """Use the full inventory so request filtering preserves the list's colors."""
    palette = ("cyan", "magenta", "yellow", "green", "blue", "bright_red")
    styles = {}
    for field in ("type", "firmware"):
        values = sorted({d[field] for d in devices if d.get(field) and d[field] != "Unknown"})
        styles[field] = {
            value: palette[index % len(palette)] + (" bold" if index // len(palette) % 2 else "")
            for index, value in enumerate(values)
        }
    return styles


def _device_category_cells(device, styles):
    # Text keeps inventory values literal, including brackets that resemble markup.
    return tuple(
        Text(device.get(field) or "Unknown", style=styles[field].get(device.get(field), "dim"))
        for field in ("type", "firmware")
    )


def _device_inventory_rows(inventory):
    """Keep table and JSON inventory consistent, including orphaned allocations."""
    allocations = {(a["cluster_id"], a["target_id"]): a for a in inventory.get("allocations", [])}
    rows, visible = [], set()
    for device in inventory.get("devices", []):
        key = (device["cluster_id"], device["id"])
        visible.add(key)
        allocation = device.get("allocation") or allocations.get(key, {})
        rows.append({
            "id": device["id"], "cluster_id": device["cluster_id"],
            "name": device.get("name"), "type": device.get("type"),
            "firmware": device.get("firmware"), "location": device.get("geo") or None,
            "allocation_id": allocation.get("session_id") or None,
            "available": bool(device.get("available")),
        })
    for allocation in inventory.get("allocations", []):
        if (allocation["cluster_id"], allocation["target_id"]) not in visible:
            rows.append({
                "id": allocation["target_id"], "cluster_id": allocation["cluster_id"],
                "name": None, "type": None, "firmware": None, "location": None,
                "allocation_id": allocation["session_id"], "available": False,
            })
    return rows


@cloudex_group.command("devices")
@_environment_option
@click.option("--json", "json_output", is_flag=True,
              help="Print a JSON document with a devices array; missing values are null (requires -i).")
@click.option("--available-only", is_flag=True,
              help="List only devices that are available, in table or JSON output (requires -i).")
def devices_command(environment, json_output, available_only):
    """Show your DevKit requests and their state; with -i, NeatOps availability."""
    environment = _select_environment(environment)
    if _internal_cloudex():
        _show_vulcan_devices(environment, json_output, available_only)
        return
    if json_output or available_only:
        raise click.UsageError("--json and --available-only list the NeatOps inventory and require -i.")
    try:
        _show_arthas_requests(environment)
    except CloudExError as exc:
        raise click.ClickException(str(exc)) from exc


def _show_vulcan_devices(environment, json_output, available_only):
    """Show NeatOps device availability, locations, and your allocation IDs."""
    try:
        # Automatic browser login must leave stdout parseable for automation.
        with contextlib.redirect_stdout(sys.stderr) if json_output else contextlib.nullcontext():
            inventory = _neatops_api(environment).call("GET", "/devkits")
        rows = _device_inventory_rows(inventory)
        if available_only:
            rows = [row for row in rows if row["available"]]
        if json_output:
            click.echo(json.dumps({"devices": rows}, indent=2))
            return
        styles = _device_category_styles(inventory.get("devices", []))
        table = Table("Device type", "Firmware version", "ID", "Location", "Allocation ID", "State")
        for row in rows:
            table.add_row(*_device_category_cells(row, styles), Text(row["id"]),
                          Text(row["location"] or "Unknown"), row["allocation_id"] or "—",
                          "Available" if row["available"] else "Not available")
        console.print(table)
    except CloudExError as exc:
        raise click.ClickException(str(exc)) from exc


# The words for why a request is over, beside `ended`; anything Arthas adds
# later is shown as it sends it.
END_REASONS = {
    "withdrawn": "withdrawn",
    "expired": "expired unanswered",
    "term": "term over",
    "released_by_you": "released by you",
    "released_by_operator": "released by an operator",
    "interrupted": "interrupted",
}


def _request_state_text(row):
    state = row.get("state")
    reason = row.get("end_reason")
    if not isinstance(state, str) or not state:
        return "unknown"
    if isinstance(reason, str) and reason:
        return "{} ({})".format(state, END_REASONS.get(reason, reason.replace("_", " ")))
    return state


def _utc_text(value):
    instant = _instant(value)
    if instant is None:
        return "—"
    return datetime.fromtimestamp(instant, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _request_days(row):
    days = row.get("approved_period_days")
    if isinstance(days, bool) or not isinstance(days, int):
        days = row.get("period_days")
    return days if isinstance(days, int) and not isinstance(days, bool) else None


def _request_end_text(row):
    """When a grant ends, or when a request that is over ended.

    `ends_at` is the end of the term a grant was approved for, and stays that
    after the DevKit is given back early, so for a request that is over the
    moment it entered that state is shown instead of a term still to come.
    """
    state = row.get("state")
    if state in CONNECTABLE_STATES and row.get("ends_at"):
        return _expiry_text(_instant(row.get("ends_at")))
    if state in ("ended", "declined"):
        return "{}\n{}".format(state, _utc_text(row.get("state_since")))
    return "—"


def _requests_table(rows):
    """One row per DevKit request: waiting, granted and over alike, newest first."""
    table = Table("Request", "DevKit", "State", "Days", "Requested", "Ends", "Note",
                  title="Your DevKit requests", header_style="bold cyan",
                  border_style="bright_black")
    for row in rows:
        table.add_row(
            _short(row.get("id")),
            _cell(row.get("profile_name"), "Unknown"),
            _cell(_request_state_text(row)),
            _cell(_request_days(row)),
            _utc_text(row.get("requested_at")),
            _request_end_text(row),
            _cell(row.get("decline_note")),
        )
    return table


PARTIAL_LISTING = ("[yellow]Showing your most recent DevKit requests only; older ones were "
                   "not read.[/yellow]")


def _show_arthas_requests(environment):
    api = _arthas_api()
    api.authenticate()
    rows, complete = api.devkits()
    if not complete:
        console.print(PARTIAL_LISTING, soft_wrap=True)
    if not rows:
        console.print("You have not asked for a DevKit yet. Ask for one with sima-cli cloudex "
                      "request{}.".format(_environment_suffix(environment)),
                      markup=False, soft_wrap=True)
        return
    console.print(_requests_table(rows))
    if not complete:
        # Release takes only a full ID here, and a 36-character column would
        # squeeze the table unreadable, so the full IDs follow it one per line.
        console.print("Full request IDs, for sima-cli cloudex release:", markup=False)
        for row in rows:
            if isinstance(row.get("id"), str):
                console.print("  {}  {}".format(row["id"], row.get("profile_name") or "Unknown"),
                              markup=False, soft_wrap=True)
    if any(row.get("state") in CONNECTABLE_STATES for row in rows):
        console.print("Connect with sima-cli cloudex connect{}.".format(
            _environment_suffix(environment)), markup=False, soft_wrap=True)


@cloudex_group.command("request")
@click.option("--profile", help="Profile name or ID to ask for; otherwise choose among those offered.")
@click.option("--days", type=click.IntRange(min=1),
              help="Days to ask for, up to your account's maximum; otherwise asked, or 3.")
@click.option("--device", help="Device ID or exact name; otherwise choose interactively (requires -i).")
@click.option("--cluster", help="Appliance ID, to disambiguate devices (requires -i).")
@click.option("--duration", type=click.Choice(list(DURATIONS)),
              help="Lease duration, 1h unless given (requires -i).")
@_environment_option
@click.option("--verbose", is_flag=True, help="Print sanitized connection stages (requires -i).")
def request_command(profile, days, device, cluster, duration, environment, verbose):
    """Ask for a DevKit; with -i, lease a NeatOps device and connect to it.

    Without -i this asks Arthas for a DevKit of one of the profiles offered to
    you, for a number of days. An operator approves the request and names the
    board; follow it with sima-cli cloudex devices and connect with sima-cli
    cloudex connect once it is ready.
    """
    environment = _select_environment(environment)
    if _internal_cloudex():
        if profile or days is not None:
            raise click.UsageError("--profile and --days ask Arthas for a DevKit and cannot be used with -i.")
        _request_vulcan_devkit(device, cluster, duration or "1h", environment, verbose)
        return
    if device or cluster or duration or verbose:
        raise click.UsageError("--device, --cluster, --duration and --verbose lease a NeatOps device "
                               "and require -i.")
    try:
        _request_arthas_devkit(profile, days, environment)
    except CloudExError as exc:
        raise click.ClickException(str(exc)) from exc


def _request_vulcan_devkit(device, cluster, duration, environment, verbose):
    """Request a NeatOps device, wait for preparation, and connect automatically."""
    allocation_id = None
    try:
        api = _neatops_api(environment)
        entitlement = api.call("GET", "/users/me/entitlement")["entitlement"]
        if DURATIONS[duration] > entitlement["max_lease_duration_seconds"]:
            raise CloudExError("Requested duration exceeds your NeatOps lease limit; choose a shorter duration")
        inventory = api.call("GET", "/devkits")
        if len(inventory.get("allocations", [])) >= entitlement["max_active_leases"]:
            raise CloudExError("Your device lease limit is reached; connect to an existing allocation or release one")
        candidates = [d for d in inventory.get("devices", []) if d.get("available")
                      and (not cluster or d["cluster_id"] == cluster)
                      and (not device or device in {d["id"], d["name"]})]
        if not candidates:
            raise CloudExError("No matching devices are available; check sima-cli -i cloudex devices")
        if device and len(candidates) > 1:
            raise CloudExError("Device name or ID is ambiguous; specify --cluster")
        if not device:
            styles = _device_category_styles(inventory.get("devices", []))
            table = Table("#", "Device type", "Software version", "ID", "Location")
            for index, d in enumerate(candidates, 1):
                table.add_row(str(index), *_device_category_cells(d, styles), d["id"],
                              Text(d.get("geo") or "Unknown"))
            console.print(table)
            choice = click.prompt("Choose a device", type=click.IntRange(1, len(candidates)))
            selected = candidates[choice - 1]
        else:
            selected = candidates[0]
        # Get local administrator authorization before reserving scarce hardware.
        console.print("[cyan]→[/cyan] Authorizing encrypted tunnel access")
        _authorize_supported_host()
        allocation_id = uuid.uuid4().hex
        console.print("Allocation {} · {} · {} · {}".format(
            allocation_id, selected["name"], selected.get("geo") or "Unknown", duration), markup=False)
        api.call("POST", "/devkits/allocations", {"request_id": allocation_id,
                 "cluster_id": selected["cluster_id"], "target_id": selected["id"], "duration_seconds": DURATIONS[duration]})
        profile = _allocation_profile(api, allocation_id)
        _connect_profile(profile, verbose=verbose, diagnostics_api=api, announce_authorization=False)
    except CloudExError as exc:
        if allocation_id:
            console.print("Inspect: sima-cli -i cloudex devices --environment {}\nResume: sima-cli -i cloudex connect --allocation {} --environment {}\nRelease: sima-cli -i cloudex release {} --environment {}".format(environment, allocation_id, environment, allocation_id, environment), markup=False, soft_wrap=True)
        raise click.ClickException(str(exc)) from exc


# Arthas's own default where a request names no period.
DEFAULT_PERIOD_DAYS = 3
CHOOSE_PROFILE_WITHOUT_TERMINAL = (
    "Several profiles are offered to you and there is no terminal to choose in. "
    "Pass --profile NAME."
)


def _offered_profiles(allowance):
    profiles = allowance.get("permitted_profiles")
    if not isinstance(profiles, list):
        return []
    return [profile for profile in profiles
            if isinstance(profile, dict) and isinstance(profile.get("id"), str) and profile["id"]]


def _refuse_unrequestable(allowance, profiles):
    """Say why nothing can be asked for, before asking the developer to choose anything.

    Worded as Arthas words the same refusals, which a request would get anyway:
    these only spare a choice that could not succeed.
    """
    # Only an explicit False refuses here; a field Arthas leaves out is its to decide.
    if allowance.get("entitled") is False:
        raise CloudExError("Your account can't request a DevKit yet. Ask your SiMa contact to "
                           "set up access.")
    if allowance.get("device_access") is False:
        raise CloudExError("Your account doesn't include DevKit access, so a DevKit can't be "
                           "requested. Ask your SiMa contact if you need one.")
    if not profiles:
        raise CloudExError("No DevKit profile is offered to your account right now, so a DevKit "
                           "can't be requested. Ask your SiMa contact.")
    held, limit = allowance.get("counted"), allowance.get("max_at_once")
    if (isinstance(held, int) and isinstance(limit, int)
            and not isinstance(held, bool) and not isinstance(limit, bool) and held >= limit):
        raise CloudExError(
            "You already have {} of the {} DevKits your account allows at once, counting "
            "requests still waiting. Release one with sima-cli cloudex release before asking "
            "for another.".format(held, limit))


def _profile_table(profiles):
    table = Table("#", "Profile", "Hardware", "ID", title="DevKit profiles offered to you",
                  header_style="bold cyan", border_style="bright_black")
    for index, profile in enumerate(profiles, 1):
        table.add_row(str(index), _cell(profile.get("name"), "Unknown"),
                      _cell(profile.get("hardware_type")), _cell(profile.get("id")))
    return table


def _choose_profile(profiles, selector):
    """The profile named by --profile, the only one offered, or the developer's choice."""
    if selector:
        wanted = selector.strip().lower()
        matches = [profile for profile in profiles
                   if profile["id"].lower() == wanted
                   or str(profile.get("name") or "").strip().lower() == wanted]
        if not matches:
            raise CloudExError("No profile offered to you is called {}. Offered: {}.".format(
                selector, ", ".join(str(profile.get("name") or profile["id"])
                                    for profile in profiles)))
        if len(matches) > 1:
            raise CloudExError("Several profiles offered to you are called {}; pass its ID "
                               "with --profile instead.".format(selector))
        return matches[0]
    if len(profiles) == 1:
        return profiles[0]
    console.print(_profile_table(profiles))
    if not _interactive_session_selection_available():
        raise CloudExError(CHOOSE_PROFILE_WITHOUT_TERMINAL)
    return profiles[click.prompt("Choose a profile", type=click.IntRange(1, len(profiles))) - 1]


def _choose_days(days, max_days):
    """--days, checked against the account's maximum; otherwise asked, or the default."""
    if isinstance(max_days, bool) or not isinstance(max_days, int) or max_days < 1:
        # Arthas did not say; it decides, and words any refusal itself.
        return days if days is not None else DEFAULT_PERIOD_DAYS
    if days is not None:
        if days > max_days:
            raise CloudExError("You asked for {} days; your account allows at most {}. Ask for "
                               "{} days or fewer.".format(days, max_days, max_days))
        return days
    default = min(DEFAULT_PERIOD_DAYS, max_days)
    if not _interactive_session_selection_available():
        return default
    return click.prompt("Days (1-{})".format(max_days), type=click.IntRange(1, max_days),
                        default=default)


def _request_arthas_devkit(selector, days, environment):
    api = _arthas_api()
    # Sign-in prints a URL and waits for a browser, so it comes before anything else.
    api.authenticate()
    allowance = api.allowance()
    profiles = _offered_profiles(allowance)
    _refuse_unrequestable(allowance, profiles)
    profile = _choose_profile(profiles, selector)
    days = _choose_days(days, allowance.get("max_days"))
    created = api.request_devkit(profile["id"], days)
    _report_request(created, profile, days, environment)


def _report_request(created, profile, days, environment):
    """Say what Arthas says the request now is, and nothing it does not.

    A request that was sent is not a DevKit that is ready: only a `ready` state
    from Arthas says that, and only then is connecting suggested.
    """
    suffix = _environment_suffix(environment)
    name = created.get("profile_name") or profile.get("name") or profile["id"]
    state = created.get("state")
    # The period Arthas recorded, which may differ from the one asked for.
    recorded = _request_days(created)
    days = recorded if recorded is not None else days
    summary = "{} for {} day{} (request {})".format(
        name, days, "" if days == 1 else "s", _short(created.get("id")))
    if state in CONNECTABLE_STATES:
        console.print("[bold green]✓[/bold green] DevKit ready: " + escape(summary))
        console.print("Connect to it with sima-cli cloudex connect{}.".format(suffix),
                      markup=False, soft_wrap=True)
        return
    if state == WAITING_STATE:
        console.print("[bold green]✓[/bold green] Request sent: " + escape(summary))
        console.print(
            "It is waiting for an operator to approve it; you will be emailed when the DevKit is "
            "ready. Follow it with sima-cli cloudex devices{0}, then connect with sima-cli "
            "cloudex connect{0}.".format(suffix), markup=False, soft_wrap=True)
        return
    console.print("Request sent: {}. Arthas reads it as {}; check sima-cli cloudex devices{}.".format(
        summary, _request_state_text(created), suffix), markup=False, soft_wrap=True)


def _choose_allocations_to_release(api):
    inventory = api.call("GET", "/devkits")
    allocations = inventory.get("allocations", [])
    if not allocations:
        console.print("You have no CloudEx allocations to release.")
        return []

    devices = {(d["cluster_id"], d["id"]): d.get("name") for d in inventory.get("devices", [])}
    choices = []
    for allocation in allocations:
        target = allocation["target_id"]
        name = devices.get((allocation["cluster_id"], target)) or target
        choices.append({
            "name": "{} · {} · {}".format(name, _short(allocation["session_id"]), allocation["status"]),
            "value": allocation["session_id"],
        })
    selected = _select_checkboxes(
        choices,
        message="Select CloudEx allocations to release:",
        instruction="Space to select, Enter to release selected allocations",
        mandatory=False,
    )
    if not selected:
        console.print("[dim]No CloudEx allocations selected.[/dim]")
    return [allocation["session_id"] for allocation in allocations if allocation["session_id"] in selected]


def _disconnect_allocation_sessions(allocation_id, store):
    """Stop every local tunnel to one allocation; the failures, and whether one still runs."""
    failures = []
    blocked = False
    for session in store.list():
        if session.get("allocation_id") == allocation_id:
            try:
                # Rich redirects terminal output during progress rendering.
                # Ask for sudo before starting the spinner, as disconnect does.
                _authorize_tunnel_cleanup(session)
                with StageProgress("Disconnecting CloudEx") as progress:
                    disconnect_session(session, store, progress, authorize=False)
            except CloudExError as exc:
                failures.append("Tunnel cleanup failed: {}. Local retry state retained; retry sima-cli cloudex disconnect.".format(exc))
                blocked |= disconnect_requires_admin(session)
    return failures, blocked


def _release_allocation(allocation_id, store, get_api):
    failures, local_cleanup_blocked = _disconnect_allocation_sessions(allocation_id, store)
    if local_cleanup_blocked:
        failures.append("Lease release skipped because its local CloudEx tunnel is still running.")
        return failures
    try:
        get_api().call("DELETE", "/devkits/allocations/" + allocation_id)
    except CloudExError as exc:
        failures.append("Lease release failed: {}".format(exc))
    else:
        console.print("Lease released; device availability returns after cleanup is confirmed.")
    return failures


@cloudex_group.command("release")
@click.argument("request_id", metavar="[ID]", required=False)
@_environment_option
def release_command(request_id, environment):
    """Give back a DevKit or withdraw a request; with -i, release NeatOps allocations.

    ID is a request ID, or a unique prefix of one, from sima-cli cloudex
    devices; with -i it is an allocation ID. Omit it in an interactive terminal
    to choose. Local CloudEx tunnels to the DevKit are disconnected first.
    """
    environment = _select_environment(environment)
    if not _internal_cloudex():
        try:
            _release_arthas(request_id, environment)
        except CloudExError as exc:
            raise click.ClickException(str(exc)) from exc
        return
    _release_vulcan(request_id, environment)


def _match_request(rows, selector, complete):
    """The request an ID or a unique prefix of one names among the developer's own."""
    wanted = selector.strip().lower()
    if not wanted:
        # An empty prefix would match every request and release whichever one
        # happens to be alone in the listing.
        raise CloudExError("The request ID is blank; see sima-cli cloudex devices for it.")
    matches = [row for row in rows
               if isinstance(row.get("id"), str) and row["id"].lower().startswith(wanted)]
    exact = [row for row in matches if row["id"].lower() == wanted]
    if exact:
        return exact[0]
    if len(matches) > 1:
        raise CloudExError("Request prefix '{}' is ambiguous; use more of its ID.".format(selector))
    if not complete:
        if re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", wanted):
            # Older than the listing reached: Arthas decides whether it is theirs.
            return {"id": wanted}
        # A prefix that matches one request read may also match one that was
        # not, so it cannot be trusted to name a single DevKit.
        raise CloudExError("Only your most recent DevKit requests were read, so a prefix could "
                           "match one that was not; use the full request ID from sima-cli "
                           "cloudex devices.")
    if matches:
        return matches[0]
    raise CloudExError("No DevKit request of yours matches '{}'; see sima-cli cloudex "
                       "devices.".format(selector))


def _request_choice_label(row):
    if row.get("state") == WAITING_STATE:
        term = "waiting"
    elif row.get("ends_at"):
        term = _expiry_text(_instant(row.get("ends_at"))).replace("\n", " · ")
    else:
        term = "—"
    return "{} · {} · {} · request {}".format(
        row.get("profile_name") or "Unknown", _request_state_text(row), term,
        _short(row.get("id")))


def _choose_requests_to_release(rows):
    choices = [{"name": _request_choice_label(row), "value": row["id"]} for row in rows]
    selected = _select_checkboxes(
        choices,
        message="Select DevKits to give back:",
        instruction="Space to select, Enter to give back the selected DevKits",
        mandatory=False,
    )
    return [row for row in rows if row["id"] in selected]


def _local_allocation(api, row):
    """The allocation a granted DevKit's key names, which local tunnels are recorded under.

    Read from the key rather than the request: the two identifiers differ, and
    a tunnel connected with --key-file is found the same way as one connected
    from the listing. None where the request has no key and so no tunnel -- one
    never granted, or a grant that can no longer be connected to. A request the
    listing did not reach has no state yet, so it is read before deciding.

    Raises CloudExError where a key should be there and could not be read: that
    is not knowing which tunnel is this DevKit's, which is not the same as there
    being none, and the caller must not release on it.
    """
    state = row.get("state")
    if state is not None and state not in CONNECTABLE_STATES:
        return None
    current = api.devkit(row["id"])
    if current.get("state") not in CONNECTABLE_STATES:
        return None
    key = current.get("key")
    if not isinstance(key, str) or not key:
        raise CloudExError("Arthas served no connection key for it")
    return decode_key(key)["allocation_id"]


def _release_arthas_request(api, row, store):
    try:
        allocation_id = _local_allocation(api, row)
    except CloudExError as exc:
        if store.list():
            # Fail closed, as the Vulcan release does: giving the board back
            # while a tunnel to it may still run leaves a forwarder pointed at
            # hardware that is no longer the developer's.
            return ["Release skipped: could not tell which local CloudEx tunnel is this DevKit's "
                    "({}). Retry, or disconnect it first with sima-cli cloudex disconnect.".format(exc)]
        allocation_id = None  # No tunnel is recorded at all, so none can be this one's.
    failures = []
    if allocation_id:
        failures, blocked = _disconnect_allocation_sessions(allocation_id, store)
        if blocked:
            failures.append("Release skipped because its local CloudEx tunnel is still running.")
            return failures
    try:
        released = api.release(row["id"])
    except CloudExError as exc:
        failures.append("Release failed: {}".format(exc))
        return failures
    label = released.get("profile_name") or row.get("profile_name") or "DevKit"
    console.print("{} (request {}): Arthas now reads it as {}.".format(
        label, _short(released.get("id") or row["id"]), _request_state_text(released)),
        markup=False, soft_wrap=True)
    return failures


def _release_arthas(selector, environment):
    api = _arthas_api()
    api.authenticate()
    rows, complete = api.devkits()
    if selector:
        chosen = [_match_request(rows, selector, complete)]
    else:
        releasable = [row for row in rows if row.get("state") in RELEASABLE_STATES
                      and isinstance(row.get("id"), str)]
        if not releasable:
            console.print("You have no DevKit or waiting request to give back.")
            return
        if not _interactive_session_selection_available():
            raise click.UsageError("Provide a request ID when running without an interactive "
                                   "terminal. Use sima-cli cloudex devices{} to find it.".format(
                                       _environment_suffix(environment)))
        chosen = _choose_requests_to_release(releasable)
        if not chosen:
            console.print("[dim]No DevKits selected.[/dim]")
            return
    store = _store()
    failures = []
    batch = len(chosen) > 1
    for row in chosen:
        errors = _release_arthas_request(api, row, store)
        failures.extend("{}: {}".format(_short(row["id"]), error) if batch else error
                        for error in errors)
    if failures:
        raise CloudExError("; ".join(failures))


def _release_vulcan(allocation_id, environment):
    """Disconnect local CloudEx sessions and release their NeatOps allocations."""
    try:
        api = None
        if allocation_id is None:
            if not _interactive_session_selection_available():
                raise click.UsageError("Provide an allocation ID when running without an interactive terminal. "
                                       "Use sima-cli -i cloudex devices to find your allocation IDs.")
            api = _neatops_api(environment)
            allocation_ids = _choose_allocations_to_release(api)
            if not allocation_ids:
                return
        else:
            allocation_ids = [allocation_id]
        allocation_ids = [_allocation_id(value) for value in allocation_ids]
        store = _store()
        failures = []
        batch = len(allocation_ids) > 1
        for allocation_id in allocation_ids:
            if batch:
                console.print("Releasing allocation {}".format(allocation_id))
            errors = _release_allocation(allocation_id, store, lambda: api or _neatops_api(environment))
            failures.extend("{}: {}".format(allocation_id, error) if batch else error for error in errors)
        if failures:
            raise CloudExError("; ".join(failures))
    except CloudExError as exc:
        raise click.ClickException(str(exc)) from exc
