from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, NoReturn, Optional

import click

from .client import (
    ModelRegistryError,
    RegistryClient,
    artifact_filename,
    find_latest_run,
    resolve_base_url,
    safe_output_path,
    select_model_artifact,
)
from .rendering import (
    echo_json,
    model_card,
    render_branches,
    render_model_card,
    render_versions,
    select_branch,
    select_run,
)


def _staging_option(function):
    return click.option(
        "--stg",
        "--staging",
        "staging",
        is_flag=True,
        default=False,
        help="Use the staging Model Registry unless SIMA_MODELS_REGISTRY_BASE_URL is set.",
    )(function)


def _version_options(function):
    function = click.option(
        "--core-version",
        help="Neat Core version of the published catalog (default: the platform's default). "
             "Requires --platform-version.",
    )(function)
    return click.option(
        "--platform-version",
        help="Read the published catalog of this SiMa.ai Platform version instead of a branch.",
    )(function)


def _check_version_options(
    branch: Optional[str], pick_branch: bool, platform_version: Optional[str], core_version: Optional[str],
) -> None:
    if core_version is not None and platform_version is None:
        raise click.UsageError("--core-version requires --platform-version.")
    if platform_version is not None and (branch is not None or pick_branch):
        raise click.UsageError("--platform-version cannot be used with --branch or --select-branch.")


def _client(ctx: click.Context, staging: bool) -> RegistryClient:
    group_staging = bool((ctx.obj or {}).get("models_staging"))
    base_url = resolve_base_url(staging=staging or group_staging)
    return RegistryClient(base_url)


def _fail(exc: Exception, json_output: bool) -> NoReturn:
    """Report a failure as JSON on stdout with --json, else as a Click error."""
    if not isinstance(exc, ModelRegistryError):
        # Local filesystem failures (for example an unwritable --output) are not
        # registry errors, but --json callers still need a parseable result.
        exc = ModelRegistryError(str(exc), code="filesystem_error")
    if json_output:
        echo_json({"error": {"code": exc.code, "message": str(exc)}})
        raise click.exceptions.Exit(1)
    raise click.ClickException(str(exc)) from exc


def _catalog_filters(
    platform_version: Optional[str], core_version: Optional[str], compiler_version: Optional[str] = None,
) -> Dict[str, str]:
    """Name only the requested version filters, so a plain branch read passes none."""
    filters = {
        "platform_version": platform_version, "core_version": core_version, "compiler_version": compiler_version,
    }
    return {name: value for name, value in filters.items() if value is not None}


def _catalog_source(client: RegistryClient, branch: Optional[str]) -> Dict[str, Any]:
    """Name the catalog a list read: its branch, or the published version the registry selected."""
    if branch is not None:
        return {"branch": branch}
    selection = client.selection or {}
    return {
        "platform_version": selection.get("platform_version"),
        "neat_core_version": selection.get("neat_core_version"),
        "selection_id": selection.get("id"),
    }


def _list_source_label(
    branch: Optional[str],
    platform_version: Optional[str],
    core_version: Optional[str],
    compiler_version: Optional[str],
) -> str:
    parts = [f"branch {branch!r}" if branch else f"platform version {platform_version!r}"]
    if core_version is not None:
        parts.append(f"Neat Core version {core_version!r}")
    if compiler_version is not None:
        parts.append(f"compiler version {compiler_version!r}")
    return ", ".join(parts)


def _is_interactive() -> bool:
    return sys.stdin.isatty()


def _taxonomy(client: RegistryClient) -> Optional[Dict[str, Any]]:
    try:
        return client.taxonomy()
    except ModelRegistryError:
        return None


def _download_run(
    client: RegistryClient,
    run: Dict[str, Any],
    summary: Dict[str, Any],
    output: Path,
    force: bool,
) -> Dict[str, Any]:
    if run.get("downloadable") is not True:
        reason = run.get("download_block_reason") or "No download policy decision is available."
        raise ModelRegistryError(f"Model is not downloadable: {reason}", code="not_downloadable")
    run_id = str(run.get("id") or "")
    if not run_id:
        raise ModelRegistryError("The selected registry run has no ID.")
    artifacts = summary.get("artifacts") or []
    artifact = select_model_artifact(
        artifacts, run.get("artifact_name"),
        artifact_type="model-pack" if run.get("run_type") == "model_compile" else "model-package",
    )
    metadata = (summary.get("run") or run).get("metadata") or {}
    model_id = str(metadata.get("model_id") or "")
    variant_id = str(metadata.get("build_profile_id") or metadata.get("variant_id") or "")
    if artifact.get("media_type") == "application/json":
        model_name = str((run.get("metadata") or {}).get("display_name") or metadata.get("display_name") or model_id)
        destination = safe_output_path(output, model_name)
        result = client.download_directory(run_id, artifact, artifacts, destination, metadata, force=force)
        return {
            "run_id": run_id, "model_id": model_id, "variant_id": variant_id,
            "build_profile_id": variant_id, "artifact": artifact.get("name"),
            "manifest_sha256": artifact.get("sha256"), **result,
        }
    signed = client.artifact_download(run_id, str(artifact.get("name") or ""))
    filename = artifact_filename({**artifact, **signed})
    destination = safe_output_path(output, model_id, variant_id, filename)
    downloaded = client.download(
        run_id,
        artifact,
        destination,
        force=force,
        initial_download=signed,
    )
    return {
        "run_id": run_id,
        "model_id": model_id,
        "variant_id": variant_id,
        "build_profile_id": variant_id,
        "artifact": artifact.get("name"),
        "filename": filename,
        "path": str(downloaded),
        "size_bytes": artifact.get("size_bytes"),
        "sha256": artifact.get("sha256"),
    }


def _selected_model_detail(
    client: RegistryClient, selected: Dict[str, Any], selected_summary: Dict[str, Any],
) -> Dict[str, Any]:
    selected_metadata = selected.get("metadata") or {}
    fingerprints = selected.get("benchmark_fingerprints") or {}
    component_run_ids = selected_metadata.get("component_run_ids") or {}
    if isinstance(component_run_ids, dict) and component_run_ids:
        components = sorted(
            (
                (str(component), str(run_id))
                for component, run_id in component_run_ids.items()
                if str(component) and str(run_id)
            ),
            key=lambda item: (item[0] != "model", item[0]),
        )
        details = [(component, client.detail(run_id)) for component, run_id in components]
    else:
        details = [
            (
                str(selected_metadata.get("component_id") or "model"),
                client.detail(str(selected.get("id") or ""), summary=selected_summary),
            )
        ]

    primary = details[0][1]
    registry_run = ((primary.get("summary") or {}).get("run") or {})
    registry_metadata = registry_run.get("metadata") or {}
    summary = {
        **(primary.get("summary") or {}),
        "run": {
            **selected,
            **registry_run,
            "metadata": {
                **registry_metadata,
                **selected_metadata,
                "variant_id": (
                    selected_metadata.get("build_profile_id")
                    or selected_metadata.get("variant_id")
                ),
            },
            "model_categories": (
                selected.get("model_categories")
                or registry_run.get("model_categories")
                or {}
            ),
        },
        "artifacts": selected_summary.get("artifacts") or [],
    }

    def result(stage: str) -> Optional[Dict[str, Any]]:
        run_ids = selected.get("benchmark_component_run_ids")
        args = (run_ids,) if run_ids is not None else ()
        return client.whole_model_result(stage, fingerprints.get(stage), *args)

    return {
        "summary": summary,
        "provenance": primary.get("provenance") or {},
        "tests": {
            "test_results": [
                {**test, "component_id": test.get("component_id") or component}
                for component, detail in details
                for test in (detail.get("tests") or {}).get("test_results") or []
            ]
        },
        "metrics": {
            "measurements": [
                {**metric, "component_id": metric.get("component_id") or component}
                for component, detail in details
                for metric in (detail.get("metrics") or {}).get("measurements") or []
            ]
        },
        "benchmark": result("performance"),
        "accuracy": result("accuracy"),
    }


@click.group(name="models", hidden=True, help=(
    "Browse and download Model Registry artifacts from production by default.\n\n"
    "Uses https://models-registry.neat.sima.ai without AWS credentials. "
    "This preview command remains hidden from top-level help.\n\n"
    "SIMA_MODELS_REGISTRY_BASE_URL overrides all CLI endpoint selections, including --stg. "
    "Otherwise --stg/--staging selects https://models-registry.stg.neat.sima.ai; "
    "SIMA_MODELS_REGISTRY_PRODUCTION_URL overrides only the production default. "
    "The Python resolve_base_url helper's explicit override takes precedence over environment variables.\n\n"
    "Branch listings describe registered runs; listed branches may lack a published catalog. "
    "Unpublished catalogs report an error; published catalogs with no matching builds return "
    "an empty models array with --json or a message interactively. "
    "No fallback to another branch or environment is attempted.\n\n"
    "Examples (choose a currently published branch and model):\n\n\b\n"
    "  sima-cli models branches --json\n"
    "  sima-cli models list --branch BRANCH --json\n"
    "  sima-cli models download --branch BRANCH --id MODEL --variant VARIANT --output ./models --json\n"
    "  sima-cli models versions --json\n"
    "  sima-cli models list --platform-version VERSION --json\n"
    "  sima-cli models --stg branches --json\n"
    "  sima-cli models list --staging --branch develop --json"
))
@_staging_option
@click.pass_context
def models_group(ctx: click.Context, staging: bool) -> None:
    ctx.ensure_object(dict)
    ctx.obj["models_staging"] = staging


@models_group.command("branches")
@_staging_option
@click.option("--json", "json_output", is_flag=True, help="Print machine-readable JSON.")
@click.pass_context
def branches_command(ctx: click.Context, staging: bool, json_output: bool) -> None:
    """List branches containing registered models."""
    try:
        branches = _client(ctx, staging).branches()
    except (ModelRegistryError, OSError) as exc:
        _fail(exc, json_output)
    if json_output:
        echo_json({"branches": branches})
    else:
        render_branches(branches)


@models_group.command("versions")
@_staging_option
@click.option("--json", "json_output", is_flag=True, help="Print machine-readable JSON.")
@click.pass_context
def versions_command(ctx: click.Context, staging: bool, json_output: bool) -> None:
    """List published catalog versions by platform and Neat Core version."""
    try:
        versions = _client(ctx, staging).versions()
    except (ModelRegistryError, OSError) as exc:
        _fail(exc, json_output)
    if json_output:
        echo_json({"versions": versions})
    else:
        render_versions(versions)


@models_group.command("list")
@click.option(
    "-b",
    "--branch",
    help="Models repository branch (default: main).",
)
@click.option("--select-branch", "pick_branch", is_flag=True, help="Choose a branch interactively instead of using main.")
@_version_options
@click.option("--compiler-version", help="Show only variants built with this Model Compiler version.")
@click.option(
    "-q",
    "--query",
    help=(
        "Search model names, variants, categories, or branch. "
        "Multiple words must all match."
    ),
)
@_staging_option
@click.option("--json", "json_output", is_flag=True, help="Print machine-readable JSON without prompting.")
@click.option(
    "-o",
    "--output",
    type=click.Path(file_okay=False, dir_okay=True, path_type=Path),
    default=Path("models"),
    show_default=True,
    help="Root directory for an interactively downloaded artifact.",
)
@click.option("--force", is_flag=True, help="Replace an existing downloaded artifact.")
@click.pass_context
def list_command(
    ctx: click.Context,
    branch: Optional[str],
    pick_branch: bool,
    platform_version: Optional[str],
    core_version: Optional[str],
    compiler_version: Optional[str],
    query: Optional[str],
    staging: bool,
    json_output: bool,
    output: Path,
    force: bool,
) -> None:
    """Browse registered models, or list them with --json."""
    try:
        _check_version_options(branch, pick_branch, platform_version, core_version)
        client = _client(ctx, staging)
        if pick_branch:
            if branch is not None or json_output:
                raise click.UsageError("--select-branch cannot be used with --branch or --json.")
            if not _is_interactive():
                raise ModelRegistryError("--select-branch requires an interactive terminal.")
            branch = select_branch(client.branches())
        elif branch is None and platform_version is None:
            branch = "main"
        filters = _catalog_filters(platform_version, core_version, compiler_version)
        runs = client.catalog_models(branch, query=query, hydrate=json_output, **filters)
        if json_output:
            compiler = {"compiler_version": compiler_version} if compiler_version is not None else {}
            echo_json({**_catalog_source(client, branch), **compiler, "query": query, "models": runs})
            return
        if not runs:
            source = _list_source_label(branch, platform_version, core_version, compiler_version)
            click.echo(f"No completed model builds match {source} and the requested query.")
            return
        if not _is_interactive():
            raise ModelRegistryError(
                "Model selection requires an interactive terminal. Use --json to list models."
            )
        entry = select_run(runs)
        summary = client.run(entry["id"])
        selected = client.hydrate_catalog_model(entry, summary)
        detail = _selected_model_detail(client, selected, summary)
        card = model_card(detail, _taxonomy(client))
        render_model_card(card)
        if selected.get("downloadable") is False:
            click.echo(f"Model is not downloadable: {selected['download_block_reason']}")
            return
        auto_confirm = bool((ctx.find_root().obj or {}).get("yes"))
        if auto_confirm or click.confirm("Download this model artifact?", default=False):
            result = _download_run(client, selected, summary, output, force)
            click.secho(f"Downloaded to {result['path']}", fg="green")
    except (ModelRegistryError, OSError) as exc:
        _fail(exc, json_output)


@models_group.command("download")
@click.option(
    "-b",
    "--branch",
    help="Models repository branch (default: main).",
)
@_version_options
@click.option("--id", "model_id", required=True, help="Model ID.")
@click.option(
    "--variant",
    "variant_id",
    required=True,
    help="Model variant ID.",
)
@_staging_option
@click.option(
    "-o",
    "--output",
    type=click.Path(file_okay=False, dir_okay=True, path_type=Path),
    default=Path("models"),
    show_default=True,
    help="Root output directory.",
)
@click.option("--force", is_flag=True, help="Replace an existing downloaded artifact.")
@click.option("--json", "json_output", is_flag=True, help="Print a machine-readable result.")
@click.pass_context
def download_command(
    ctx: click.Context,
    branch: Optional[str],
    platform_version: Optional[str],
    core_version: Optional[str],
    model_id: str,
    variant_id: str,
    staging: bool,
    output: Path,
    force: bool,
    json_output: bool,
) -> None:
    """Download a model variant from a branch or published catalog."""
    try:
        _check_version_options(branch, False, platform_version, core_version)
        client = _client(ctx, staging)
        if branch is None and platform_version is None:
            branch = "main"
        runs = client.catalog_models(
            branch, model_id=model_id, variant_id=variant_id, for_download=True, hydrate=False,
            **_catalog_filters(platform_version, core_version),
        )
        entry = find_latest_run(runs, model_id, variant_id)
        summary = client.run(entry["id"])
        run = client.hydrate_catalog_model(entry, summary)
        result = _download_run(client, run, summary, output, force)
    except (ModelRegistryError, OSError) as exc:
        _fail(exc, json_output)
    if json_output:
        echo_json(result)
    else:
        click.secho(f"Downloaded to {result['path']}", fg="green")


def register_models_commands(parent: click.Group) -> None:
    parent.add_command(models_group)
