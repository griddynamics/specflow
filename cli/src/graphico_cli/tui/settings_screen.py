"""Screen 7: settings. All of ``.env.local``, grouped: Required first, the optional groups folded."""

from __future__ import annotations

from typing import ClassVar, Final, cast

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.widgets import Footer, Tree
from textual.widgets.tree import TreeNode

from graphico_cli import envfile, gateway
from graphico_cli.tui import theme
from graphico_cli.tui.base import Answer, AppScreen, ConfirmScreen, EditValueScreen, live
from graphico_cli.tui.services import RECOVERABLE

LABELS: Final = {
    "LLM_GATEWAY_URL": "LLM gateway URL",
    "LLM_GATEWAY_API_KEY": "API key",
    "GRAPH_LLM_MODEL": "Model",
    "GRAPH_SMALL_MODEL": "Small model",
    "GRAPH_EMBEDDING_MODEL": "Embedding model",
    "GRAPH_EMBEDDING_DIM": "Embedding dimension",
}
# (title, keys); the first group is Required and stays open. Keys not listed anywhere go to Advanced.
GROUPS: Final = (
    ("Required", (*envfile.LLM_KEYS, "GRAPH_EMBEDDING_DIM")),
    ("Jira sync", ("ATLASSIAN_SITE_URL", "ATLASSIAN_EMAIL", "ATLASSIAN_API_TOKEN")),
    ("Langfuse", ("LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")),
    (
        "OAuth apps",
        tuple(
            f"{app}_{what}"
            for app in ("ATLASSIAN", "GITHUB_APP", "LINEAR", "BOX", "DROPBOX", "NOTION")
            for what in ("OAUTH_CLIENT_ID", "OAUTH_CLIENT_SECRET", "CLIENT_ID", "CLIENT_SECRET")
        ),
    ),
)
# What the engine refuses at start-up when only part of it is set (backend/src/settings.py): all or none of these.
ALL_OR_NONE: Final = (("Jira sync", ("ATLASSIAN_SITE_URL", "ATLASSIAN_EMAIL", "ATLASSIAN_API_TOKEN")),)
# An OAuth app's client ID turns it on and then needs its secret.
NEEDS: Final = tuple(
    (f"{app}_{kind}_ID", f"{app}_{kind}_SECRET")
    for app, kind in (
        ("ATLASSIAN", "OAUTH_CLIENT"),
        ("GITHUB_APP", "CLIENT"),
        ("LINEAR", "OAUTH_CLIENT"),
        ("BOX", "OAUTH_CLIENT"),
        ("DROPBOX", "OAUTH_CLIENT"),
        ("NOTION", "OAUTH_CLIENT"),
    )
)
ADVANCED: Final = "Advanced"
ALWAYS_SHOWN: Final = frozenset({"Required", "Jira sync", "Langfuse"})  # the other groups appear when the file has them
KEY_WIDTH: Final = 28


def problems(values: dict[str, str]) -> list[str]:
    """What would stop the stack from starting with ``values`` (BUG-15: a partly filled group made the api exit
    with no reason shown), plus an embedding dimension that is not a whole number."""

    found: list[str] = []
    for title, keys in ALL_OR_NONE:
        missing = [key for key in keys if not values.get(key, "").strip()]
        if missing and len(missing) < len(keys):
            found.append(f"{title} needs all of its values or none: set {', '.join(missing)}, or clear the others")
    found.extend(
        f"{need} is needed when {key} is set"
        for key, need in NEEDS
        if values.get(key, "").strip() and not values.get(need, "").strip()
    )
    dimension = values.get("GRAPH_EMBEDDING_DIM", "")
    if dimension.strip() and gateway.parse_dimension(dimension) is None:
        found.append("Embedding dimension must be a whole number, for example 1536 or 3072")
    return found


def grouped(values: dict[str, str]) -> list[tuple[str, list[str]]]:
    """``(title, keys present or required)`` per group; Advanced holds every other key of the file."""

    used = {key for _, keys in GROUPS for key in keys}
    result: list[tuple[str, list[str]]] = []
    for title, keys in GROUPS:
        shown = list(keys) if title in ALWAYS_SHOWN else [k for k in keys if k in values]
        if shown:
            result.append((title, shown))
    rest = sorted(k for k in values if k not in used)
    result.append((ADVANCED, rest))
    return result


class SettingsTree(Tree[str]):
    """``enter`` edits a value (or folds a group); the tree's own select would only fold."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("enter", "edit", "edit")]

    def action_edit(self) -> None:
        cast("SettingsScreen", self.screen).action_edit()


class SettingsScreen(AppScreen):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("e", "editor", "open in $EDITOR"),
        Binding("ctrl+s", "save", "save"),
        *AppScreen.BINDINGS,
    ]

    def __init__(self) -> None:
        super().__init__()
        self.values: dict[str, str] = {}
        self.pending: dict[str, str] = {}
        self.leaves: dict[str, TreeNode[str]] = {}

    def compose(self) -> ComposeResult:
        with Vertical(id="frame", classes="panel"):
            yield SettingsTree("settings", id="tree")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#frame").border_title = "settings"
        tree = self.query_one("#tree", Tree)
        tree.show_root = False
        tree.focus()
        self.load()

    @work(thread=True, exclusive=True, group="settings-load")
    def load(self) -> None:
        try:
            values = self.gapp.services.read_env()
        except RECOVERABLE:
            values = {}
        self.app.call_from_thread(self.build, values)

    @live
    def build(self, values: dict[str, str]) -> None:
        self.values = values
        tree = self.query_one("#tree", Tree)
        opened = {str(n.data) for n in tree.root.children if n.is_expanded}
        tree.clear()
        self.leaves = {}
        for number, (title, keys) in enumerate(grouped(values)):
            group = tree.root.add(self.group_label(title, keys), data=f"group:{title}")
            for key in keys:
                self.leaves[key] = group.add_leaf(self.leaf_label(key), data=key)
            if number == 0 or f"group:{title}" in opened:
                group.expand()

    def current(self, key: str) -> str:
        return self.pending.get(key, self.values.get(key, ""))

    def group_label(self, title: str, keys: list[str]) -> Text:
        if title == "Required":
            return Text(title, style=f"bold {theme.INK}")
        if title == ADVANCED:
            return Text.assemble((f"{title:<{KEY_WIDTH}}", theme.INK), (f"{len(keys)} keys", theme.MUTED))
        on = any(self.current(k) for k in keys)
        return Text.assemble((f"{title:<{KEY_WIDTH}}", theme.INK), ("on" if on else "off", theme.MUTED))

    def leaf_label(self, key: str) -> Text:
        label = LABELS.get(key, key)
        shown = envfile.mask(key, self.current(key))
        mark = "*" if key in self.pending else " "
        return Text.assemble(
            (f"{label:<{KEY_WIDTH}}", theme.MUTED),
            (shown, theme.INK),
            (f" {mark}" if mark != " " else "", theme.WORKING),
        )

    # Actions
    def action_edit(self) -> None:
        node = self.query_one("#tree", Tree).cursor_node
        if node is not None:
            self.edit_node(node)

    def edit_node(self, node: TreeNode[str]) -> None:
        """A value opens its editor; a group is left to the tree, which folds it."""

        if node.data is None:
            return
        if str(node.data).startswith("group:"):
            node.toggle()
            return
        key = str(node.data)
        secret = envfile.mask(key, "x") != "x"
        screen = EditValueScreen(LABELS.get(key, key), secret=secret, current=self.current(key))
        self.app.push_screen(screen, lambda value: self.stage(key, value))

    def stage(self, key: str, value: str | None) -> None:
        """Queue a change; ``""`` removes the key from the file when saved."""

        if value is None:
            return
        if value == self.values.get(key, ""):
            self.pending.pop(key, None)
        else:
            self.pending[key] = value
        node = self.leaves[key]
        node.set_label(self.leaf_label(key))

    def action_save(self) -> None:
        if not self.pending:
            self.notify("nothing to save", timeout=2)
            return
        found = problems({**self.values, **self.pending})
        if found:
            self.notify("not saved: " + "; ".join(found), severity="error", timeout=8)
            return
        self.write(dict(self.pending))

    @work(thread=True, exclusive=True, group="settings-save")
    def write(self, updates: dict[str, str]) -> None:
        try:
            dimension = self.gapp.services.write_env(updates)
        except (*RECOVERABLE, KeyError) as error:
            self.app.call_from_thread(self.notify, str(error), severity="error")
            return
        self.app.call_from_thread(self.saved, dimension)

    @live
    def saved(self, dimension: int | None = None) -> None:
        self.pending.clear()
        extra = f" · GRAPH_EMBEDDING_DIM set to {dimension} for the new model" if dimension else ""
        # BUG-04: the running containers keep their old environment until they are recreated
        self.notify(f"saved{extra} · restart the stack (r on the Stack screen) to apply", timeout=6)
        self.load()

    def action_editor(self) -> None:
        if self.pending:
            self.notify("save first (ctrl+s)", severity="warning", timeout=3)
            return
        try:
            path = self.gapp.services.env_path()
        except RECOVERABLE as error:
            self.notify(str(error), severity="error")
            return
        with self.app.suspend():
            self.gapp.services.edit_file(path)
        self.load()

    def action_back(self) -> None:
        if self.pending:
            self.app.push_screen(ConfirmScreen("Discard unsaved changes?"), self._leave)
        else:
            self.app.pop_screen()

    def _leave(self, answer: Answer | None) -> None:
        if answer is Answer.YES:
            self.app.pop_screen()
