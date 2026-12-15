"""`graphico skills`: write the three agent skills into the bound folder (and Codex's skill folder)."""

from __future__ import annotations

from importlib import resources
from pathlib import Path
from typing import Final

from graphico_cli.integrations import TOOLS

TEMPLATES: Final = "skill_templates"
IMPORT_REFS: Final = ("notion", "confluence", "jira", "linear", "google-drive", "github", "box", "dropbox")
EXPORT_REFS: Final = ("jira", "linear")
TARGETS: Final = (".claude/skills", ".agents/skills")  # Claude Code; Codex reads .agents/skills


def _template(relative: str) -> str:
    return resources.files("graphico_cli").joinpath(TEMPLATES, *relative.split("/")).read_text(encoding="utf-8")


def skill_files() -> dict[str, str]:
    """Relative path (under a skills folder) to content."""

    files = {
        "graphico/SKILL.md": _template("graphico/SKILL.md"),
        "graphico-import/SKILL.md": _template("graphico-import/SKILL.md"),
        "graphico-export-plan/SKILL.md": _template("graphico-export-plan/SKILL.md"),
    }
    files.update(
        {f"graphico-import/references/{k}.md": _template(f"graphico-import/references/{k}.md") for k in IMPORT_REFS}
    )
    files.update(
        {
            f"graphico-export-plan/references/{k}.md": _template(f"graphico-export-plan/references/{k}.md")
            for k in EXPORT_REFS
        }
    )
    return files


def install(folder: Path) -> list[Path]:
    """Write every skill under ``folder`` for both agents; the files written."""

    written: list[Path] = []
    contents = skill_files()
    for target in TARGETS:
        for relative, text in contents.items():
            path = folder / target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            written.append(path)
    return written


def known_tool_keys() -> set[str]:
    return {tool.key for tool in TOOLS}


def installed(folder: Path) -> bool:
    """The main skill file is in the folder for both agents."""

    return all((folder / target / "graphico" / "SKILL.md").is_file() for target in TARGETS)
