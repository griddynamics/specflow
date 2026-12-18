"""The Sources screen: one tree, a file's colour is its state in the project."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from rich.text import Text
from textual.widgets import Label, Tree
from textual.widgets.tree import TreeNode

from graphico_cli import sources
from graphico_cli.sources import FileState, ProjectFile, State
from graphico_cli.tui import theme
from graphico_cli.tui.app import GraphicoApp
from graphico_cli.tui.sources_screen import Entry, SourcesScreen, summary
from tui_fakes import FakeServices

SIZE = (120, 40)


def pf(name: str, word: str, source: str = "s1", reason: str = "") -> ProjectFile:
    return ProjectFile(name, word, source, f"batch-{source}", reason)


# Pure merge
def test_merge_states() -> None:
    local: dict[Path, str | None] = {
        Path("a.pdf"): None,
        Path("b.md"): None,
        Path("c.md"): None,
        Path("d.md"): None,
        Path("new.md"): None,
        Path("logo.svg"): "unsupported",
    }
    project = [
        pf("a.pdf", "PARSED"),
        pf("b.md", "PARSING"),
        pf("c.md", "FAILED", reason="encrypted pdf"),
        pf("d.md", "QUEUED"),
    ]
    merged = sources.merge(local, project)
    assert merged[Path("a.pdf")].state is State.PARSED
    assert merged[Path("b.md")].state is State.WORKING
    assert merged[Path("d.md")].state is State.WORKING
    assert merged[Path("c.md")] == FileState(State.FAILED, "encrypted pdf", "s1", "batch-s1")
    assert merged[Path("new.md")].state is State.ADDABLE
    assert merged[Path("logo.svg")] == FileState(State.UNAVAILABLE, "unsupported")


def test_merge_matches_a_unique_name_in_any_folder_and_keeps_the_best_state() -> None:
    local: dict[Path, str | None] = {Path("other/spec.pdf"): None}
    merged = sources.merge(local, [pf("spec.pdf", "FAILED", "s1"), pf("spec.pdf", "PARSED", "s2")])
    assert merged[Path("other/spec.pdf")].state is State.PARSED
    assert merged[Path("other/spec.pdf")].source_id == "s2"


def test_merge_never_marks_two_same_named_files_uploaded_without_a_record() -> None:
    # BUG-03: without the upload manifest the name alone cannot tell which of the two was uploaded.
    local: dict[Path, str | None] = {Path("a/README.md"): None, Path("b/README.md"): None}
    merged = sources.merge(local, [pf("README.md", "PARSED", "s1")])
    assert {s.state for s in merged.values()} == {State.ADDABLE}


def test_merge_ignores_unknown_words_and_duplicates() -> None:
    merged = sources.merge({Path("a.md"): None}, [pf("a.md", "DUPLICATE"), pf("a.md", "UNKNOWN")])
    assert merged[Path("a.md")].state is State.ADDABLE


def test_addable_under_is_recursive_and_skips_the_rest() -> None:
    states = sources.merge(
        {
            Path("materials/a.md"): None,
            Path("materials/deep/b.md"): None,
            Path("materials/c.md"): None,
            Path("materials/x.svg"): "unsupported",
            Path("src/d.md"): None,
        },
        [pf("c.md", "PARSED")],
    )
    assert sources.addable_under(states, Path("materials")) == [Path("materials/a.md"), Path("materials/deep/b.md")]
    assert len(sources.addable_under(states, Path())) == 3


def test_scan_skips_the_launcher_folders_and_marks_unavailable(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("x")
    (tmp_path / "empty.md").write_text("")
    (tmp_path / "logo.svg").write_text("<svg/>")
    (tmp_path / "old.doc").write_text("x")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "p.md").write_text("x")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "q.md").write_text("x")
    assert sources.scan(tmp_path) == {
        Path("a.md"): None,
        Path("empty.md"): "empty",
        Path("logo.svg"): "unsupported",
        Path("old.doc"): "legacy format",
    }


def test_summary_leaves_out_zero_parts() -> None:
    states = {
        Path("a"): FileState(State.PARSED),
        Path("b"): FileState(State.PARSED),
        Path("c"): FileState(State.FAILED),
        Path("d"): FileState(State.ADDABLE),
        Path("e"): FileState(State.ADDABLE),
        Path("f"): FileState(State.ADDABLE),
        Path("g"): FileState(State.UNAVAILABLE),
    }
    assert summary(states) == "2 parsed · 1 failed · 3 to add"
    assert summary({Path("g"): FileState(State.UNAVAILABLE)}) == ""


# Pilot
def make_folder(root: Path) -> None:
    (root / "materials").mkdir()
    (root / "materials" / "flow.drawio").write_text("x")
    (root / "materials" / "notes.md").write_text("x")
    (root / "materials" / "deep").mkdir()
    (root / "materials" / "deep" / "more.md").write_text("x")
    (root / "spec.pdf").write_text("x")
    (root / "broken.pdf").write_text("x")
    (root / "busy.md").write_text("x")
    (root / "logo.svg").write_text("<svg/>")


def files() -> list[ProjectFile]:
    return [
        pf("spec.pdf", "PARSED"),
        pf("broken.pdf", "FAILED", reason="scanned pages, no text layer"),
        pf("busy.md", "PARSING"),
    ]


async def settle(pilot: Any) -> None:
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


def nodes(tree: Tree[Entry]) -> dict[str, TreeNode[Entry]]:
    found: dict[str, TreeNode[Entry]] = {}
    stack = list(tree.root.children)
    while stack:
        node = stack.pop()
        if node.data:
            found[node.data.path.as_posix()] = node
        stack.extend(node.children)
    return found


def style_of(node: TreeNode[Entry]) -> str:
    label = node.label
    assert isinstance(label, Text)
    return str(label.style)


async def open_sources(tmp_path: Path, pilot: Any, app: GraphicoApp) -> tuple[SourcesScreen, Tree[Entry]]:
    await settle(pilot)
    await pilot.press("f")
    await settle(pilot)
    screen = app.screen
    assert isinstance(screen, SourcesScreen)
    return screen, screen.query_one("#tree", Tree)


@pytest.mark.asyncio
async def test_tree_shows_state_colours_and_folder_counts(tmp_path: Path) -> None:
    make_folder(tmp_path)
    fake = FakeServices(tmp_path, files=files())
    app = GraphicoApp(fake, splash=False)
    async with app.run_test(size=SIZE) as pilot:
        screen, tree = await open_sources(tmp_path, pilot, app)
        found = nodes(tree)
        assert style_of(found["spec.pdf"]) == theme.OK
        assert style_of(found["broken.pdf"]) == theme.FAILED
        assert style_of(found["busy.md"]) == theme.WORKING
        assert style_of(found["logo.svg"]) == theme.MUTED
        assert style_of(found["materials/notes.md"]) == theme.INK
        assert str(found["materials/notes.md"].label).startswith("☐ ")
        assert not str(found["spec.pdf"].label).startswith(("☐", "☑"))  # no box on a file already in the project
        assert not str(found["logo.svg"].label).startswith(("☐", "☑"))
        assert str(found["materials"].label) == "materials/  3"
        assert str(found["materials/deep"].label) == "deep/  1"
        assert found["materials"].is_expanded
        assert found["materials/deep"].is_expanded
        assert str(screen.query_one("#summary", Label).content) == "1 parsed · 1 parsing · 1 failed · 3 to add"


@pytest.mark.asyncio
async def test_space_on_a_folder_selects_every_addable_file_and_again_clears_it(tmp_path: Path) -> None:
    make_folder(tmp_path)
    app = GraphicoApp(FakeServices(tmp_path, files=files()), splash=False)
    async with app.run_test(size=SIZE) as pilot:
        screen, tree = await open_sources(tmp_path, pilot, app)
        found = nodes(tree)
        tree.move_cursor(found["materials"])
        await pilot.press("space")
        everything = {Path("materials/flow.drawio"), Path("materials/notes.md"), Path("materials/deep/more.md")}
        assert screen.selected == everything
        assert str(found["materials/notes.md"].label).startswith("☑ ")
        await pilot.press("space")
        assert not screen.selected
        tree.move_cursor(found["spec.pdf"])
        await pilot.press("space")  # parsed: not selectable
        tree.move_cursor(found["logo.svg"])
        await pilot.press("space")
        assert not screen.selected
        tree.move_cursor(found["materials/notes.md"])
        await pilot.press("space")
        assert screen.selected == {Path("materials/notes.md")}


@pytest.mark.asyncio
async def test_a_uploads_exactly_the_selected_files_and_refreshes(tmp_path: Path) -> None:
    make_folder(tmp_path)
    fake = FakeServices(tmp_path, files=files())
    app = GraphicoApp(fake, splash=False)
    async with app.run_test(size=SIZE) as pilot:
        screen, tree = await open_sources(tmp_path, pilot, app)
        tree.move_cursor(nodes(tree)["materials"])
        await pilot.press("space")
        fake.files = [*files(), pf("flow.drawio", "QUEUED", "s2"), pf("notes.md", "QUEUED", "s2")]
        await pilot.press("a")
        await settle(pilot)
        added = next(v for name, v in fake.calls if name == "add")
        assert sorted(p.relative_to(tmp_path).as_posix() for p in added) == [
            "materials/deep/more.md",
            "materials/flow.drawio",
            "materials/notes.md",
        ]
        assert not screen.selected
        found = nodes(tree)
        assert style_of(found["materials/notes.md"]) == theme.WORKING
        assert style_of(found["materials/deep/more.md"]) == theme.INK
        assert str(found["materials"].label) == "materials/  1"


@pytest.mark.asyncio
async def test_enter_shows_the_parse_error_of_a_failed_file_and_details_of_a_parsed_one(tmp_path: Path) -> None:
    make_folder(tmp_path)
    app = GraphicoApp(FakeServices(tmp_path, files=files()), splash=False)
    async with app.run_test(size=SIZE) as pilot:
        screen, tree = await open_sources(tmp_path, pilot, app)
        found = nodes(tree)
        detail = screen.query_one("#detail", Label)
        tree.move_cursor(found["broken.pdf"])
        await pilot.press("enter")
        assert "scanned pages, no text layer" in str(detail.content)
        tree.move_cursor(found["spec.pdf"])
        await pilot.press("enter")
        assert "parsed" in str(detail.content)
        assert "1 B" in str(detail.content)


@pytest.mark.asyncio
async def test_d_confirms_the_whole_batch_and_removes_it(tmp_path: Path) -> None:
    make_folder(tmp_path)
    fake = FakeServices(tmp_path, files=files())
    app = GraphicoApp(fake, splash=False)
    async with app.run_test(size=SIZE) as pilot:
        _, tree = await open_sources(tmp_path, pilot, app)
        tree.move_cursor(nodes(tree)["spec.pdf"])
        await pilot.press("d")
        await pilot.pause()
        assert "whole upload batch" in str(app.screen.query_one(Label).content)
        await pilot.press("y")
        await settle(pilot)
        assert ("remove_source", "s1") in fake.calls


@pytest.mark.asyncio
async def test_poll_reloads_only_while_files_are_working(tmp_path: Path) -> None:
    make_folder(tmp_path)
    fake = FakeServices(tmp_path, files=files())
    loads = 0
    original = fake.project_files

    def counted() -> list[ProjectFile]:
        nonlocal loads
        loads += 1
        return original()

    fake.project_files = counted  # type: ignore[method-assign]
    app = GraphicoApp(fake, splash=False)
    async with app.run_test(size=SIZE) as pilot:
        screen, tree = await open_sources(tmp_path, pilot, app)
        before = loads
        screen.poll()
        await settle(pilot)
        assert loads == before + 1  # busy.md is still parsing
        fake.files = [pf("spec.pdf", "PARSED"), pf("busy.md", "PARSED"), pf("broken.pdf", "FAILED")]
        screen.poll()
        await settle(pilot)
        assert style_of(nodes(tree)["busy.md"]) == theme.OK
        before = loads
        screen.poll()
        await settle(pilot)
        assert loads == before  # nothing is working any more
