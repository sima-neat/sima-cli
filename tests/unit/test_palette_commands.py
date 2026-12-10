"""Compatibility coverage for the Palette spelling of the Neat commands."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from sima_cli.cli import main
from sima_cli.vulcan.artifacts import VulcanArtifactError


@pytest.fixture
def runner():
    with patch("sima_cli.cli.check_for_update", return_value=False):
        yield CliRunner()


@pytest.mark.parametrize("command", [[], ["install"], ["download"], ["artifacts"], ["sdk"]])
def test_alias_help_and_command_tree_match(runner, command):
    assert main.commands["palette"] is main.commands["neat"]
    neat = runner.invoke(main, ["neat", *command, "--help"])
    palette = runner.invoke(main, ["palette", *command, "--help"])
    assert neat.exit_code == palette.exit_code == 0
    assert palette.output.replace("main palette", "main neat") == neat.output


def test_palette_is_visible(runner):
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    assert "palette" in result.output
    assert "neat" in result.output


@pytest.mark.parametrize("target", [
    "core", "core/runtime", "core@main", "core/runtime@feature/example:abcdef0",
    "core@latest", "core@abcdef012345", "sdk/pib@main",
])
@pytest.mark.parametrize("options", [
    [],
    ["--env", "stg", "--base-url", "https://example.invalid", "-d", "downloads",
     "-t", "minimum", "--force"],
    ["--dev", "--download-only"],
    ["--prod", "--json"],
])
def test_install_forwards_identical_arguments(runner, target, options):
    calls = []
    for name in ("neat", "palette"):
        with patch("sima_cli.vulcan.commands.install_vulcan_package") as install:
            result = runner.invoke(main, [name, "install", target, *options])
        assert result.exit_code == 0, result.output
        kwargs = install.call_args.kwargs.copy()
        assert kwargs.pop("command_name") == f"sima-cli {name} install"
        calls.append(kwargs)
    assert calls[0] == calls[1]


@pytest.mark.parametrize("command", ["install", "download"])
def test_parent_environment_and_existing_base_url_variable(runner, command):
    for name in ("neat", "palette"):
        with patch("sima_cli.vulcan.commands.install_vulcan_package") as install:
            result = runner.invoke(
                main, [name, "--stg", command, "core", "--dev"],
                env={"SIMA_NEAT_BASE_URL": "https://example.invalid"},
            )
        assert result.exit_code == 0, result.output
        assert install.call_args.kwargs["environment"] == "dev"
        assert install.call_args.kwargs["base_url"] == "https://example.invalid"
        assert install.call_args.kwargs["download_only"] == (command == "download")


@pytest.mark.parametrize("args", [
    ["install"], ["install", "core", "--env", "unknown"],
    ["install", "core", "--env", "dev", "--stg"],
    ["install", "core", "--unknown"],
])
def test_argument_errors_match(runner, args):
    results = [runner.invoke(main, [name, *args]) for name in ("neat", "palette")]
    assert results[0].exit_code == results[1].exit_code != 0
    assert results[1].output.replace("main palette", "main neat") == results[0].output


@pytest.mark.parametrize("json_output", [False, True])
def test_shared_resolver_and_installer(runner, json_output):
    resolved = SimpleNamespace(
        environment="production", base_url="https://example.invalid", repository="core",
        package_path="runtime", ref="main", ref_key="main", requested_spec="latest",
        resolved_spec="abcdef0", metadata_url="https://example.invalid/metadata.json",
    )
    outputs = []
    for name in ("neat", "palette"):
        with patch("sima_cli.vulcan.commands.resolve_install_metadata_url", return_value=resolved) as resolve, patch(
            "sima_cli.vulcan.commands.install_from_metadata"
        ) as install:
            result = runner.invoke(main, [name, "install", "core/runtime", *(["--json"] if json_output else [])])
        assert result.exit_code == 0, result.output
        resolve.assert_called_once_with(
            environment="production", target="core/runtime", base_url=None, package_type=None,
        )
        if json_output:
            install.assert_not_called()
        else:
            install.assert_called_once_with(
                metadata_url=resolved.metadata_url, internal=False, install_dir=".", force=False,
                command_name=f"sima-cli {name} install",
                retry_command="sima-cli neat install core/runtime@main:abcdef0",
            )
        outputs.append(result.output)
    assert outputs[0] == outputs[1]


def test_resolver_failures_match(runner):
    with patch("sima_cli.vulcan.commands.resolve_install_metadata_url", side_effect=VulcanArtifactError("missing package")):
        results = [runner.invoke(main, [name, "install", "core"]) for name in ("neat", "palette")]
    assert results[0].exit_code == results[1].exit_code == 1
    assert results[0].output == results[1].output


def test_palette_sdk_keeps_existing_container_identity(runner):
    with patch("sima_cli.sdk.commands.check_and_start_docker") as preflight, \
            patch("sima_cli.sdk.commands.launch_sdk_tool") as launch:
        result = runner.invoke(main, ["palette", "sdk", "python", "--version"])
    assert result.exit_code == 0, result.output
    preflight.assert_called_once_with()
    assert launch.call_args.args[:2] == ("neat", ("python", "--version"))


@pytest.mark.parametrize("flag", ["--neat", "--palette"])
def test_top_level_install_flag_alias(runner, flag):
    with patch("sima_cli.cli.install_vulcan_package") as install:
        result = runner.invoke(main, ["install", flag, "core", "--stg", "-t", "minimum", "-f"])
    assert result.exit_code == 0, result.output
    install.assert_called_once_with(
        target="core", environment="staging", base_url=None, package_type="minimum",
        install_dir=".", force=True, json_output=False, command_name="sima-cli install",
    )
