from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import click

from scripts import generate_cli_markdown_docs as docs_generator


def _command_docs():
    root = click.Group(help="Root command.")
    child = click.Command("child", help="Child command.")
    root.add_command(child)
    root_doc = docs_generator.CommandDoc(["sima-cli"], root, None)
    child_doc = docs_generator.CommandDoc(["sima-cli", "child"], child, ["sima-cli"])
    return [root_doc, child_doc]


def test_write_docs_preserves_manual_guides_and_links_them_from_index():
    with TemporaryDirectory() as tmpdir:
        output_dir = Path(tmpdir) / "docs" / "sima-cli"
        manual_dir = output_dir / "sdk-networking"
        manual_dir.mkdir(parents=True)
        manual_page = manual_dir / "index.md"
        manual_page.write_text(
            "# Neat SDK Networking Setup\n\n"
            "Understand SDK, Docker, Insight, and DevKit networking.\n",
            encoding="utf-8",
        )

        with patch.object(docs_generator, "collect_commands", return_value=_command_docs()), patch.object(
            docs_generator,
            "read_readme_section",
            return_value="## Installation\n\nInstall sima-cli.",
        ):
            docs_generator.write_docs(output_dir)

        assert manual_page.exists()
        index_text = (output_dir / "index.md").read_text(encoding="utf-8")
        assert "## Guides" in index_text
        assert "[Neat SDK Networking Setup](sdk-networking/index.md)" in index_text
        assert "Understand SDK, Docker, Insight, and DevKit networking." in index_text


def test_write_docs_regenerates_guides_section_from_manual_pages():
    with TemporaryDirectory() as tmpdir:
        output_dir = Path(tmpdir) / "docs" / "sima-cli"
        output_dir.mkdir(parents=True)
        manual_dir = output_dir / "custom"
        manual_dir.mkdir()
        (manual_dir / "index.md").write_text(
            "# Custom Guide\n\nCurrent description from the guide.\n",
            encoding="utf-8",
        )
        (output_dir / "index.md").write_text(
            "# Existing\n\n"
            "## Installation\n\n"
            "Old install text.\n\n"
            "## Guides\n\nOld hand-written guide table.\n\n"
            "## Top-Level Commands\n\n"
            "Old generated content.\n",
            encoding="utf-8",
        )

        with patch.object(docs_generator, "collect_commands", return_value=_command_docs()), patch.object(
            docs_generator,
            "read_readme_section",
            return_value="## Installation\n\nInstall sima-cli.",
        ):
            docs_generator.write_docs(output_dir)

        index_text = (output_dir / "index.md").read_text(encoding="utf-8")
        assert "[Custom Guide](custom/index.md)" in index_text
        assert "Current description from the guide." in index_text
        assert "Old hand-written guide table." not in index_text


def test_compare_dirs_ignores_manual_extra_files():
    with TemporaryDirectory() as tmpdir:
        expected = Path(tmpdir) / "expected"
        actual = Path(tmpdir) / "actual"
        (expected / "commands").mkdir(parents=True)
        (actual / "commands").mkdir(parents=True)
        (actual / "sdk-networking").mkdir(parents=True)

        (expected / "index.md").write_text("generated index\n", encoding="utf-8")
        (expected / "commands" / "sima-cli.md").write_text("generated command\n", encoding="utf-8")
        (actual / "index.md").write_text("generated index\n", encoding="utf-8")
        (actual / "commands" / "sima-cli.md").write_text("generated command\n", encoding="utf-8")
        (actual / "sdk-networking" / "index.md").write_text("manual guide\n", encoding="utf-8")

        assert docs_generator.compare_dirs(expected, actual) == []


def test_models_reference_is_generated_without_exposing_hidden_commands(tmp_path):
    from sima_cli.cli import main

    with patch.dict(main.commands, {"internal-test": click.Command("internal-test", hidden=True)}):
        docs_generator.write_docs(tmp_path)
    for suffix in ("", "-branches", "-list", "-download"):
        assert (tmp_path / "commands" / f"sima-cli-models{suffix}.md").exists()
    assert not (tmp_path / "commands" / "sima-cli-internal-test.md").exists()
    assert "sima-cli-models.md" in (tmp_path / "index.md").read_text()
    page = (tmp_path / "commands" / "sima-cli-models.md").read_text()
    assert "https://models-registry.neat.sima.ai" in page
    assert "sima-cli models --stg branches --json" in page
    assert "\b" not in page
    assert main.commands["models"].hidden


def test_setup_reference_hides_studio_options_and_description():
    from sima_cli.sdk.commands import setup

    doc = docs_generator.CommandDoc(["sima-cli", "sdk", "setup"], setup, None)
    page = docs_generator.render_command_page(doc, {doc.full_name: doc})

    assert "--edgematic-studio" not in page
    assert "--studio" not in page
    assert "Edgematic Studio" not in page
    assert "--no-model-compiler" in page
