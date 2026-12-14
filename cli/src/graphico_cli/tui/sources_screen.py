"""Screen 5: sources. Left, the files already in the project; right, the current folder to add more from."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar, Final, cast

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.timer import Timer
from textual.widgets import Footer, Label, OptionList, Tree
from textual.widgets.option_list import Option
from textual.widgets.tree import TreeNode

from graphico_cli import sources
from graphico_cli.tui import theme
from graphico_cli.tui.base import Answer, AppScreen, ConfirmScreen
from graphico_cli.tui.services import RECOVERABLE

NAME_WIDTH: Final = 28
SETTLED: Final = frozenset({"PARSED", "FAILED", "SKIPPED", "DUPLICATE", "UNKNOWN"})
POLL_SECONDS: Final = 3.0


def listing(folder: Path) -> list[Path]:
    """One folder level: directories first, no dotfiles, none of the launcher's skipped folders."""

    try:
        items = sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError:
        return []
    return [p for p in items if not p.name.startswith(".") and p.name not in sources.SKIP_DIRS]


class FileTree(Tree[Path]):
    """The folder tree; ``space`` selects a file instead of folding a folder (``enter`` still folds)."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("space", "pick", "select")]

    def action_pick(self) -> None:
        cast("SourcesScreen", self.screen).action_pick()


class SourcesScreen(AppScreen):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("a", "add", "add selected"),
        Binding("tab", "switch_pane", "switch pane"),
        Binding("d", "remove", "remove"),
        *AppScreen.BINDINGS,
    ]

    def __init__(self) -> None:
        super().__init__()
        self.files: list[sources.ProjectFile] = []
        self.selected: set[Path] = set()
        self._timer: Timer | None = None
        self.no_project = False

    def compose(self) -> ComposeResult:
        with Vertical(id="frame", classes="panel"), Horizontal(id="sources-body"):
            with Vertical(id="pane-left", classes="pane"):
                yield Label("In project", classes="pane-title")
                yield OptionList(id="files")
            with Vertical(id="pane-right", classes="pane"):
                yield Label(id="folder-title", classes="pane-title")
                yield FileTree(self.gapp.services.folder.name, data=self.gapp.services.folder, id="tree")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#frame").border_title = "sources"
        folder = self.gapp.services.folder
        self.query_one("#folder-title", Label).update(str(folder))
        tree = self.query_one("#tree", Tree)
        tree.show_root = False
        tree.root.expand()
        self.fill(tree.root, folder)
        tree.focus()

    def on_screen_resume(self) -> None:
        self.load_files()
        if self._timer is None:
            self._timer = self.set_interval(POLL_SECONDS, self.poll)

    def on_screen_suspend(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def poll(self) -> None:
        if any(f.word not in SETTLED for f in self.files):
            self.load_files()

    # Left pane
    @work(thread=True, exclusive=True, group="sources-load")
    def load_files(self) -> None:
        services = self.gapp.services
        try:
            found = services.project_files()
            bound = services.binding() is not None
        except RECOVERABLE:
            return
        self.app.call_from_thread(self.show_files, found, bound=bound)

    def show_files(self, found: list[sources.ProjectFile], *, bound: bool) -> None:
        self.files = found
        self.no_project = not bound
        options = self.query_one("#files", OptionList)
        index = options.highlighted or 0
        options.clear_options()
        if not bound:
            options.add_option(Option(Text("no project in this folder", style=theme.MUTED), disabled=True))
            return
        for number, item in enumerate(found):
            line = Text(item.name[:NAME_WIDTH].ljust(NAME_WIDTH))
            line.append_text(theme.state_text(item.word))
            options.add_option(Option(line, id=str(number)))
        options.highlighted = min(index, max(0, len(found) - 1)) if found else None

    # Right pane
    def fill(self, node: TreeNode[Path], folder: Path) -> None:
        node.remove_children()
        for path in listing(folder):
            if path.is_dir():
                node.add(path.name + "/", data=path)
            else:
                node.add_leaf(self.label(path), data=path)

    def label(self, path: Path) -> Text:
        if not sources.is_supported(path):
            return Text.assemble(("· " + path.name, theme.RULE), ("   unsupported", theme.RULE))
        return Text(("☑ " if path in self.selected else "☐ ") + path.name)

    def on_tree_node_expanded(self, event: Tree.NodeExpanded[Path]) -> None:
        node = event.node
        if node.data is not None and not node.children:
            self.fill(node, node.data)

    def repaint(self, node: TreeNode[Path]) -> None:
        for child in node.children:
            if child.data is not None and not child.data.is_dir():
                child.set_label(self.label(child.data))
            self.repaint(child)

    def action_pick(self) -> None:
        tree = self.query_one("#tree", Tree)
        if not tree.has_focus or tree.cursor_node is None or tree.cursor_node.data is None:
            return
        path = tree.cursor_node.data
        if path.is_dir():
            found = set(sources.collect([path]).files)
            if found <= self.selected:
                self.selected -= found
            else:
                self.selected |= found
        elif not sources.is_supported(path):
            self.notify("unsupported file", timeout=2)
            return
        else:
            self.selected ^= {path}
        self.repaint(tree.root)

    def action_switch_pane(self) -> None:
        files, tree = self.query_one("#files", OptionList), self.query_one("#tree", Tree)
        (files if tree.has_focus else tree).focus()

    # Actions
    def action_add(self) -> None:
        if self.no_project:
            self.notify("no project in this folder: palette, Switch project", severity="warning", timeout=4)
        elif not self.selected:
            self.notify("select files first (space)", timeout=3)
        else:
            self.add(sorted(self.selected))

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
        summary = f"added {result.added}, already there {result.already}, failed {len(result.failed)}"
        self.app.call_from_thread(self.added, summary)

    def added(self, summary: str) -> None:
        self.query_one("#frame").border_subtitle = ""
        self.selected.clear()
        self.repaint(self.query_one("#tree", Tree).root)
        self.notify(summary, timeout=4)
        self.load_files()

    def action_remove(self) -> None:
        options = self.query_one("#files", OptionList)
        if not options.has_focus or options.highlighted is None or not self.files:
            return
        item = self.files[options.highlighted]
        self.app.push_screen(
            ConfirmScreen(f"Remove the source '{item.source_name}' (the whole upload batch)?"),
            lambda answer: self.remove_confirmed(answer, item.source_id),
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
        self.app.call_from_thread(self.load_files)
