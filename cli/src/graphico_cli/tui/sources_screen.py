"""Screen 5: sources. One tree of the current folder; a file's colour is its state in the project."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, Final, cast

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.timer import Timer
from textual.widgets import Footer, Label, Tree
from textual.widgets.tree import TreeNode

from graphico_cli import formats, manifest, sources
from graphico_cli.sources import FileState, State
from graphico_cli.tui import theme
from graphico_cli.tui.base import Answer, AppScreen, ConfirmScreen, live
from graphico_cli.tui.services import RECOVERABLE

POLL_SECONDS: Final = 3.0
KIB: Final = 1024
COLORS: Final = {
    State.ADDABLE: theme.INK,
    State.PARSED: theme.OK,
    State.WORKING: theme.WORKING,
    State.FAILED: theme.FAILED,
    State.DUPLICATE: theme.MUTED,
    State.UNAVAILABLE: theme.MUTED,
}


@dataclass(frozen=True, slots=True)
class Entry:
    """A tree node's data: a path relative to the folder."""

    path: Path
    is_dir: bool


@dataclass(slots=True)
class Folder:
    dirs: dict[str, Folder] = field(default_factory=dict)
    files: list[Path] = field(default_factory=list)


def nest(paths: list[Path]) -> Folder:
    root = Folder()
    for path in sorted(paths, key=lambda p: [part.lower() for part in p.parts]):
        folder = root
        for part in path.parts[:-1]:
            folder = folder.dirs.setdefault(part, Folder())
        folder.files.append(path)
    return root


def summary(states: dict[Path, FileState]) -> str:
    """``2 parsed · 1 failed · 3 to add``; zero parts are left out."""

    count = {s: sum(1 for v in states.values() if v.state is s) for s in State}
    parts = (
        (count[State.PARSED], "parsed"),
        (count[State.WORKING], "parsing"),
        (count[State.FAILED], "failed"),
        (count[State.DUPLICATE], "duplicate"),
        (count[State.ADDABLE], "to add"),
    )
    return " · ".join(f"{n} {word}" for n, word in parts if n)


def size_text(size: int) -> str:
    if size < KIB:
        return f"{size} B"
    return f"{size / KIB:.0f} KB" if size < formats.MIB else f"{size / formats.MIB:.1f} MB"


class FileTree(Tree[Entry]):
    """``space`` selects instead of folding; ``enter`` folds a folder or shows a file's details."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("space", "pick", "select"),
        Binding("enter", "details", "details"),
    ]

    def action_pick(self) -> None:
        cast("SourcesScreen", self.screen).action_pick()

    def action_details(self) -> None:
        node = self.cursor_node
        if node is None or node.data is None:
            return
        if node.data.is_dir:
            node.toggle()
        else:
            cast("SourcesScreen", self.screen).show_details(node.data.path)


class SourcesScreen(AppScreen):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("a", "add", "add"),
        Binding("d", "remove", "remove"),
        Binding("r", "refresh", "refresh"),
        *AppScreen.BINDINGS,
    ]

    def __init__(self) -> None:
        super().__init__()
        self.local: dict[Path, str | None] | None = None
        self.states: dict[Path, FileState] = {}
        self.selected: set[Path] = set()
        self.no_project = False
        self._timer: Timer | None = None

    def compose(self) -> ComposeResult:
        folder = self.gapp.services.folder
        with Vertical(id="frame", classes="panel"):
            yield FileTree(f"{folder.name}/", id="tree")
            yield Label(id="detail", classes="sources-line")
            yield Label(id="summary", classes="sources-line")
        yield Footer()

    def on_mount(self) -> None:
        frame = self.query_one("#frame")
        frame.border_title = "sources"
        tree = self.query_one("#tree", Tree)
        tree.show_root = False
        tree.root.expand()
        tree.focus()

    def on_screen_resume(self) -> None:
        self.load(rescan=self.local is None)
        if self._timer is None:
            self._timer = self.set_interval(POLL_SECONDS, self.poll)

    def on_screen_suspend(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def poll(self) -> None:
        if any(s.state is State.WORKING for s in self.states.values()):
            self.load(rescan=False)

    def action_refresh(self) -> None:
        self.load(rescan=True)

    # Loading
    @work(thread=True, exclusive=True, group="sources-load")
    def load(self, *, rescan: bool) -> None:
        services = self.gapp.services
        try:
            local = sources.scan(services.folder) if rescan or self.local is None else self.local
            bound = services.binding() is not None
            found = services.project_files() if bound else []
            uploaded = services.uploaded() if bound else {}
        except RECOVERABLE as error:
            self.app.call_from_thread(self.notify, str(error), severity="error")
            return
        self.app.call_from_thread(self.show, local, found, uploaded, bound=bound)

    @live
    def show(
        self,
        local: dict[Path, str | None],
        found: list[sources.ProjectFile],
        uploaded: dict[Path, manifest.Entry],
        *,
        bound: bool,
    ) -> None:
        rebuild = local is not self.local
        self.local, self.no_project = local, not bound
        self.states = sources.merge(local, found, uploaded)
        self.selected &= set(sources.addable_under(self.states, Path()))
        if rebuild:
            self.build()
        else:
            self.repaint()
        self.query_one("#summary", Label).update(
            Text("no project in this folder" if self.no_project else summary(self.states), style=theme.MUTED)
        )

    def build(self) -> None:
        tree = self.query_one("#tree", Tree)
        first = not tree.root.children
        opened = {n.data.path for n in self.nodes() if n.data and n.data.is_dir and n.is_expanded}
        cursor = tree.cursor_node.data.path if tree.cursor_node and tree.cursor_node.data else None
        tree.clear()
        tree.root.expand()
        found: dict[Path, TreeNode[Entry]] = {}

        def add(node: TreeNode[Entry], folder: Folder, prefix: Path) -> bool:
            """Fill ``node``; True when anything under it is a supported file (it starts open)."""

            useful = False
            for name, sub in sorted(folder.dirs.items(), key=lambda kv: kv[0].lower()):
                path = prefix / name
                child = node.add(self.folder_label(path), data=Entry(path, is_dir=True))
                found[path] = child
                inner = add(child, sub, path)
                if (inner and first) or path in opened:
                    child.expand()
                useful = useful or inner
            for path in folder.files:
                state = self.states[path]
                child = node.add_leaf(self.file_label(path), data=Entry(path, is_dir=False))
                found[path] = child
                useful = useful or state.state is not State.UNAVAILABLE
            return useful

        add(tree.root, nest(list(self.states)), Path())
        if cursor in found:
            tree.call_after_refresh(tree.move_cursor, found[cursor])
        elif tree.root.children:
            # BUG-16: a fresh tree has no cursor node, so space (select) did nothing until an arrow key was pressed
            tree.call_after_refresh(tree.move_cursor, tree.root.children[0])

    # Labels
    def nodes(self) -> Iterator[TreeNode[Entry]]:
        stack = list(self.query_one("#tree", Tree).root.children)
        while stack:
            node = stack.pop()
            yield node
            stack.extend(node.children)

    def file_label(self, path: Path) -> Text:
        state = self.states[path]
        box = ("☑ " if path in self.selected else "☐ ") if state.state is State.ADDABLE else "  "
        return Text(box + path.name, style=COLORS[state.state])

    def folder_label(self, path: Path) -> Text:
        label = Text(path.name + "/")
        count = len(sources.addable_under(self.states, path))
        if count:
            label.append(f"  {count}", style=theme.MUTED)
        return label

    def repaint(self) -> None:
        for node in self.nodes():
            if node.data is None:
                continue
            path = node.data.path
            node.set_label(self.folder_label(path) if node.data.is_dir else self.file_label(path))

    # Selecting
    def action_pick(self) -> None:
        node = self.query_one("#tree", Tree).cursor_node
        if node is None or node.data is None:
            return
        path = node.data.path
        if node.data.is_dir:
            found = set(sources.addable_under(self.states, path))
            self.selected = self.selected - found if found <= self.selected else self.selected | found
        elif self.states[path].state is State.ADDABLE:
            self.selected ^= {path}
        else:
            return
        self.repaint()

    # Details
    def show_details(self, path: Path) -> None:
        state = self.states[path]
        line = Text(path.name, style=COLORS[state.state])
        if state.state is State.FAILED:
            line.append("  " + (state.reason or "parsing failed"), style=theme.FAILED)
        elif state.state is State.DUPLICATE:
            line.append("  duplicate · " + state.reason, style=theme.MUTED)
        elif state.state is not State.ADDABLE:
            if state.state is State.UNAVAILABLE:
                line.append("  " + state.reason, style=theme.MUTED)
            else:
                try:
                    size = size_text((self.gapp.services.folder / path).stat().st_size)
                except OSError:
                    size = ""
                word = "parsed" if state.state is State.PARSED else "parsing"
                bits = [b for b in (size, word, f"in {state.source_name}" if state.source_name else "") if b]
                line.append("  " + " · ".join(bits), style=theme.MUTED)
        self.query_one("#detail", Label).update(line)

    # Actions
    def action_add(self) -> None:
        if self.no_project:
            self.notify("no project in this folder: palette, Switch project", severity="warning", timeout=4)
        elif not self.selected:
            self.notify("select files first (space)", timeout=3)
        else:
            folder = self.gapp.services.folder
            self.add([folder / p for p in sorted(self.selected)])

    @work(thread=True, exclusive=True, group="sources-add")
    def add(self, files: list[Path]) -> None:
        total, done = len(files), 0
        frame = self.query_one("#frame")

        def on_file(_path: Path, _outcome: str) -> None:
            nonlocal done
            done += 1
            self.app.call_from_thread(setattr, frame, "border_subtitle", f"adding {done}/{total}")

        try:
            result = self.gapp.services.add_files(files, on_file)
        except RECOVERABLE as error:
            self.app.call_from_thread(self.notify, str(error), severity="error")
            self.app.call_from_thread(setattr, frame, "border_subtitle", "")
            return
        text = f"added {result.added}, already there {result.already}, failed {len(result.failed)}"
        self.app.call_from_thread(self.added, text)

    @live
    def added(self, text: str) -> None:
        self.query_one("#frame").border_subtitle = ""
        self.selected.clear()
        self.notify(text, timeout=4)
        self.load(rescan=False)

    def action_remove(self) -> None:
        node = self.query_one("#tree", Tree).cursor_node
        if node is None or node.data is None or node.data.is_dir:
            return
        state = self.states[node.data.path]
        if not state.source_id:
            return
        count = sum(1 for s in self.states.values() if s.source_id == state.source_id)
        self.app.push_screen(
            ConfirmScreen(
                f"Remove the whole upload batch '{state.source_name}' ({count} files here), not just this file?"
            ),
            lambda answer: self.remove_confirmed(answer, state.source_id),
        )

    def remove_confirmed(self, answer: Answer | None, source_id: str) -> None:
        if answer is Answer.YES:
            self.delete_source(source_id)

    @work(thread=True, exclusive=True, group="sources-remove")
    def delete_source(self, source_id: str) -> None:
        try:
            self.gapp.services.remove_source(source_id)
        except RECOVERABLE as error:
            self.app.call_from_thread(self.notify, str(error), severity="error")
            return
        self.app.call_from_thread(self.load, rescan=False)
