from __future__ import annotations

from pathlib import Path

from graphico_cli import skills
from graphico_cli.integrations import TOOLS


def test_install_writes_both_agent_folders(tmp_path: Path) -> None:
    written = skills.install(tmp_path)
    for base in (".claude/skills", ".agents/skills"):
        top = tmp_path / base
        assert (top / "graphico" / "SKILL.md").is_file()
        assert (top / "graphico-import" / "SKILL.md").is_file()
        assert (top / "graphico-export-plan" / "references" / "linear.md").is_file()
        for key in skills.IMPORT_REFS:
            assert (top / "graphico-import" / "references" / f"{key}.md").is_file()
    assert len(written) == 2 * (3 + len(skills.IMPORT_REFS) + len(skills.EXPORT_REFS))


def test_front_matter_is_valid_and_content_is_idempotent(tmp_path: Path) -> None:
    skills.install(tmp_path)
    first = (tmp_path / ".claude/skills/graphico/SKILL.md").read_text()
    skills.install(tmp_path)
    assert (tmp_path / ".claude/skills/graphico/SKILL.md").read_text() == first
    for name in ("graphico", "graphico-import", "graphico-export-plan"):
        text = (tmp_path / f".claude/skills/{name}/SKILL.md").read_text()
        head = text.split("---")[1]
        assert f"name: {name}" in head
        assert "description:" in head


def test_references_cover_the_tool_table() -> None:
    assert set(skills.IMPORT_REFS) == skills.known_tool_keys() - {"confluence_x"}
    assert {t.key for t in TOOLS} == set(skills.IMPORT_REFS)


def test_export_skill_names_the_idempotency_tag_and_mcp_tools() -> None:
    text = skills.skill_files()["graphico-export-plan/SKILL.md"]
    assert "graphico:<task id>" in text
    assert "list_tasks" in text
    assert "get_task_brief" in text
