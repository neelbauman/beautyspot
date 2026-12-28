# tests/integration/cli/test_skill_cli.py
"""`beautyspot skill` コマンド: 同梱スキルのインストールと表示。"""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from beautyspot.cli import _skill_source, app

runner = CliRunner()


@pytest.fixture(autouse=True)
def _in_tmp_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _bundled(name: str) -> str:
    return (_skill_source() / name).read_text(encoding="utf-8")


def test_install_copies_the_bundled_skill_into_the_project(tmp_path):
    result = runner.invoke(app, ["skill", "install"])

    assert result.exit_code == 0, result.output
    dest = tmp_path / ".claude" / "skills" / "beautyspot"
    assert (dest / "SKILL.md").read_text(encoding="utf-8") == _bundled("SKILL.md")
    assert (dest / "reference.md").read_text(encoding="utf-8") == _bundled("reference.md")


def test_install_is_idempotent(tmp_path):
    assert runner.invoke(app, ["skill", "install"]).exit_code == 0
    result = runner.invoke(app, ["skill", "install"])

    assert result.exit_code == 0
    assert "up to date" in result.output


def test_install_does_not_overwrite_local_edits_without_force(tmp_path):
    runner.invoke(app, ["skill", "install"])
    edited = tmp_path / ".claude" / "skills" / "beautyspot" / "SKILL.md"
    edited.write_text("my local notes", encoding="utf-8")

    result = runner.invoke(app, ["skill", "install"])

    assert result.exit_code == 1
    assert "--force" in result.output
    assert edited.read_text(encoding="utf-8") == "my local notes"

    forced = runner.invoke(app, ["skill", "install", "--force"])
    assert forced.exit_code == 0
    assert edited.read_text(encoding="utf-8") == _bundled("SKILL.md")


def test_install_keeps_unrelated_files_in_the_destination(tmp_path):
    dest = tmp_path / ".claude" / "skills" / "beautyspot"
    dest.mkdir(parents=True)
    (dest / "team-notes.md").write_text("keep me", encoding="utf-8")

    assert runner.invoke(app, ["skill", "install", "--force"]).exit_code == 0
    assert (dest / "team-notes.md").read_text(encoding="utf-8") == "keep me"


def test_install_for_user_and_custom_target(tmp_path):
    assert runner.invoke(app, ["skill", "install", "--user"]).exit_code == 0
    assert (tmp_path / "home" / ".claude" / "skills" / "beautyspot" / "SKILL.md").is_file()

    result = runner.invoke(app, ["skill", "install", "--target", "agent/skills"])
    assert result.exit_code == 0
    assert (tmp_path / "agent" / "skills" / "beautyspot" / "SKILL.md").is_file()

    both = runner.invoke(app, ["skill", "install", "--user", "--target", "x"])
    assert both.exit_code == 2


def test_show_prints_one_markdown_document_without_frontmatter():
    result = runner.invoke(app, ["skill", "show"])

    assert result.exit_code == 0
    assert result.output.startswith("# beautyspot")
    assert "description:" not in result.output.split("\n", 5)[0]
    assert "# beautyspot reference" in result.output

    brief = runner.invoke(app, ["skill", "show", "--brief"])
    assert brief.exit_code == 0
    assert "# beautyspot reference" not in brief.output


def test_path_points_at_the_bundled_skill():
    result = runner.invoke(app, ["skill", "path"])

    assert result.exit_code == 0
    assert (Path(result.output.strip()) / "SKILL.md").is_file()
