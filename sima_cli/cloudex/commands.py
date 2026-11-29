"""Hidden, experimental CloudEx command group."""

import base64
import json
import os
import uuid
import stat
import sys
import time
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

import click
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table
from rich.text import Text

from .client import (
    CloudExError,
    SessionStore,
    authorize_admin,
    connect,
    decode_key,
    disconnect_requires_admin,
    disconnect_session,
    find_forwarder,
    inspect_session,
    run_benchmark,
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
    table.add_column("Device", style="bold")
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
        state = "[green]● connected[/green]" if status["connected"] else "[red]● {}[/red]".format(status["status"])
        path = status["path"]
        if path == "direct":
            path = "[green]direct[/green]"
        elif path == "relay":
            path = "[yellow]relayed[/yellow]"
        else:
            path = "[dim]{}[/dim]".format(path)
        values = [
            state,
            session.get("device", "DevKit " + _short(session.get("allocation_id"))),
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


def _require_vulcan():
    if not _internal_cloudex():
        raise click.ClickException(
            "CloudEx is not available on Arthas yet. Use sima-cli -i cloudex for Vulcan."
        )


def _vulcan_only(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        _require_vulcan()
        return function(*args, **kwargs)
    return wrapped


@click.group(name="cloudex", hidden=True)
@click.option("-i", "--internal", is_flag=True, help="Use internal Vulcan CloudEx and NeatOps authentication.")
@click.pass_context
def cloudex_group(ctx, internal):
    """Manage CloudEx devices; use -i for internal Vulcan access."""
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
@click.option("--allocation", help="Connect to your NeatOps allocation ID without copying a key.")
@click.option("--environment", type=click.Choice(["production", "staging"]), default="production", show_default=True, help="Vulcan environment (requires -i).")
@click.option("--transport", type=click.Choice(["auto", "p2p", "turn"]), default="auto", hidden=True)
@click.option("--attempts", type=click.IntRange(1, 5), hidden=True)
@click.option(
    "--verbose",
    is_flag=True,
    help="Print each sanitized connection stage for troubleshooting.",
)
@_vulcan_only
def connect_command(key_file, key_stdin, allocation, environment, transport, attempts, verbose):
    """Connect to an allocated DevKit using a securely supplied key."""
    if sum(bool(value) for value in (key_file, key_stdin, allocation)) > 1:
        raise click.UsageError("Use either --key-file or --key-stdin, not both; --allocation must be used alone.")
    try:
        if allocation:
            api = _neatops_api(environment)
            profile = _allocation_profile(api, _allocation_id(allocation))
            _connect_profile(profile, verbose=verbose, attempts=attempts, transport=transport, diagnostics_api=api)
            return
        if key_file:
            key = _read_key_file(key_file)
        elif key_stdin:
            key = sys.stdin.readline().strip()
            if not key:
                raise CloudExError("standard input did not contain a CloudEx allocation key")
        else:
            key = click.prompt("CloudEx allocation key", hide_input=True).strip()
        profile = decode_key(key)
        _connect_profile(profile, verbose=verbose, attempts=attempts, transport=transport)
    except CloudExError as exc:
        raise click.ClickException(str(exc)) from exc


@cloudex_group.command("update")
@click.option(
    "--branch",
    default=DEFAULT_BRANCH,
    show_default=True,
    help="Kerrigan branch whose latest forwarder should be installed.",
)
@_vulcan_only
def update_command(branch):
    """Install or update the native CloudEx forwarder."""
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
    choices = []
    for session in sessions:
        device = session.get("device", "DevKit " + _short(session.get("allocation_id")))
        session_label = _short(session.get("session_id"))
        target = session.get("target", "unknown endpoint")
        expiry = _expiry_text(session.get("expires_at")).replace("\n", " · ")
        choices.append({
            "name": "{} · {} · {} · {}".format(device, session_label, target, expiry),
            "value": session["session_id"],
        })
    selected = _select_checkboxes(
        choices,
        message="Select CloudEx connections to disconnect:",
        instruction="Space to select, Enter to disconnect selected connections",
    )
    return [session for session in sessions if session["session_id"] in selected]


@cloudex_group.command("disconnect")
@click.option("--session", "session_id", help="Session ID or unique prefix to disconnect.")
@click.option("--all", "disconnect_all", is_flag=True, help="Disconnect every recorded CloudEx session.")
@_vulcan_only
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
    elif session_id:
        selected = [_resolve_session(sessions, session_id)]
    elif len(sessions) == 1:
        selected = sessions
    elif not _interactive_session_selection_available():
        raise click.ClickException("Multiple sessions are recorded; use --session ID or --all.")
    else:
        selected = _choose_sessions(sessions)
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


@cloudex_group.command("list")
@click.option("--benchmark", is_flag=True, help="Stress-test RTT and maximum bidirectional throughput for each connection.")
@click.option("--duration", type=click.IntRange(1, 60), default=10, show_default=True,
              help="Throughput measurement window in seconds.")
@_vulcan_only
def list_command(benchmark, duration):
    """List locally recorded CloudEx connections."""
    store = _store()
    sessions = store.list()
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
    console.print(_session_table(rows, show_benchmark=benchmark))
    if benchmark:
        console.print("[bold cyan]Allocation expiry[/bold cyan]")
        for session in sessions:
            label = session.get("device", "DevKit " + _short(session.get("allocation_id")))
            console.print("  {}: {}".format(label, _expiry_text(session.get("expires_at")).replace("\n", " · ")))
    if benchmark and any(row[2].get("error") for row in rows):
        console.print("[yellow]Some benchmarks were unavailable; verify the DevKit is running a forwarder with parallel bidirectional benchmark support. Existing tunnels were left connected.[/yellow]")


def register_cloudex_commands(main):
    main.add_command(cloudex_group)


def _connect_profile(profile, verbose=False, attempts=None, transport="auto", *, diagnostics_api=None):
    console.print("[cyan]→[/cyan] Authorizing encrypted tunnel access")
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
            if not allocation or allocation.get("status") in {"released", "releasing", "expired", "failed"}:
                raise CloudExError("Allocation is unavailable; check sima-cli -i cloudex devices")
            if allocation.get("status") in {"ready", "active"}:
                profile = api.call("POST", "/devkits/allocations/" + allocation_id + "/profile", {})
                # Reuse the same strict profile validation as manually supplied keys.
                profile = decode_key(base64.b64encode(json.dumps(profile).encode()).decode())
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
@click.option("--environment", type=click.Choice(["production", "staging"]), default="production", show_default=True, help="Vulcan environment (requires -i).")
def login_command(environment):
    """Sign in to the Developer Portal, or NeatOps with -i."""
    if not _internal_cloudex():
        if environment != "production":
            raise click.UsageError("--environment selects a Vulcan environment and requires -i.")
        from sima_cli.auth.devportal import login_external
        if not login_external(loginDocker=False):
            raise click.ClickException("Developer Portal sign-in was not completed.")
        console.print("Signed in to the Developer Portal. CloudEx is not available on Arthas yet.")
        return
    try:
        _neatops_login(NeatOps(environment))
    except CloudExError as exc:
        raise click.ClickException(str(exc)) from exc


@cloudex_group.command("logout")
@click.option("--environment", type=click.Choice(["production", "staging"]), default="production", show_default=True, help="Vulcan environment (requires -i).")
def logout_command(environment):
    """Sign out of the Developer Portal, or NeatOps with -i; keep leases."""
    if not _internal_cloudex():
        if environment != "production":
            raise click.UsageError("--environment selects a Vulcan environment and requires -i.")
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


@cloudex_group.command("devices")
@click.option("--environment", type=click.Choice(["production", "staging"]), default="production", show_default=True, help="Vulcan environment (requires -i).")
@_vulcan_only
def devices_command(environment):
    """Show NeatOps device availability and your allocation IDs."""
    try:
        inventory = _neatops_api(environment).call("GET", "/devkits")
        styles = _device_category_styles(inventory.get("devices", []))
        table = Table("Device type", "Firmware version", "ID", "Allocation ID", "State")
        allocations = {(a["cluster_id"], a["target_id"]): a for a in inventory.get("allocations", [])}
        visible_devices = set()
        for d in inventory.get("devices", []):
            device_key = (d["cluster_id"], d["id"])
            visible_devices.add(device_key)
            a = d.get("allocation") or allocations.get(device_key, {})
            table.add_row(*_device_category_cells(d, styles), d["id"],
                          a.get("session_id") or "—", "Available" if d["available"] else "Not available")
        # Allocations can survive an appliance disappearing from inventory.
        for a in inventory.get("allocations", []):
            if (a["cluster_id"], a["target_id"]) not in visible_devices:
                table.add_row(*_device_category_cells({}, styles), a["target_id"], a["session_id"], "Not available")
        console.print(table)
    except CloudExError as exc:
        raise click.ClickException(str(exc)) from exc


@cloudex_group.command("request")
@click.option("--device", help="Device ID or exact name; otherwise choose interactively.")
@click.option("--cluster", help="Appliance ID, to disambiguate devices.")
@click.option("--duration", type=click.Choice(list(DURATIONS)), default="1h", show_default=True)
@click.option("--environment", type=click.Choice(["production", "staging"]), default="production", show_default=True, help="Vulcan environment (requires -i).")
@click.option("--verbose", is_flag=True, help="Print sanitized connection stages.")
@_vulcan_only
def request_command(device, cluster, duration, environment, verbose):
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
            table = Table("#", "Device type", "Software version", "ID")
            for index, d in enumerate(candidates, 1):
                table.add_row(str(index), *_device_category_cells(d, styles), d["id"])
            console.print(table)
            choice = click.prompt("Choose a device", type=click.IntRange(1, len(candidates)))
            selected = candidates[choice - 1]
        else:
            selected = candidates[0]
        # Get local administrator authorization before reserving scarce hardware.
        _authorize_supported_host()
        allocation_id = uuid.uuid4().hex
        console.print("Allocation {} · {} · {}".format(allocation_id, selected["name"], duration), markup=False)
        api.call("POST", "/devkits/allocations", {"request_id": allocation_id,
                 "cluster_id": selected["cluster_id"], "target_id": selected["id"], "duration_seconds": DURATIONS[duration]})
        profile = _allocation_profile(api, allocation_id)
        _connect_profile(profile, verbose=verbose, diagnostics_api=api)
    except CloudExError as exc:
        if allocation_id:
            console.print("Inspect: sima-cli -i cloudex devices --environment {}\nResume: sima-cli -i cloudex connect --allocation {} --environment {}\nRelease: sima-cli -i cloudex release {} --environment {}".format(environment, allocation_id, environment, allocation_id, environment), markup=False, soft_wrap=True)
        raise click.ClickException(str(exc)) from exc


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


def _release_allocation(allocation_id, store, get_api):
    failures = []
    local_cleanup_blocked = False
    for session in store.list():
        if session.get("allocation_id") == allocation_id:
            try:
                # Rich redirects terminal output during progress rendering.
                # Ask for sudo before starting the spinner, as disconnect does.
                _authorize_tunnel_cleanup(session)
                with StageProgress("Disconnecting CloudEx") as progress:
                    disconnect_session(session, store, progress, authorize=False)
            except CloudExError as exc:
                failures.append("Tunnel cleanup failed: {}. Local retry state retained; retry sima-cli -i cloudex disconnect.".format(exc))
                local_cleanup_blocked |= disconnect_requires_admin(session)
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
@click.argument("allocation_id", required=False)
@click.option("--environment", type=click.Choice(["production", "staging"]), default="production", show_default=True, help="Vulcan environment (requires -i).")
@_vulcan_only
def release_command(allocation_id, environment):
    """Disconnect local CloudEx sessions and release their NeatOps allocations.

    Omit ALLOCATION_ID in an interactive terminal to select allocations.
    """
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
