"""The install command should direct users to its metadata URL option."""
from unittest.mock import patch

from click.testing import CliRunner

from sima_cli.cli import install_cmd


def test_install_help_names_mirror():
    result = CliRunner().invoke(install_cmd, ["--help"])
    assert result.exit_code == 0
    assert "unless --mirror is provided" in " ".join(result.output.split())
    assert "--metadata" not in result.output


def test_install_missing_component_suggests_mirror():
    result = CliRunner().invoke(install_cmd, [], obj={})
    assert result.exit_code == 1
    assert "provide --mirror" in result.output


def test_install_warns_when_mirror_overrides_component():
    url = "https://example.invalid/metadata.json"
    with patch("sima_cli.cli.install_from_metadata") as install:
        result = CliRunner().invoke(install_cmd, ["foo", "--mirror", url], obj={})
    assert result.exit_code == 0, result.output
    assert "Component 'foo' is ignored when using --mirror" in result.output
    install.assert_called_once()
    assert install.call_args.kwargs["metadata_url"] == url
