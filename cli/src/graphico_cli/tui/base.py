"""Shared screen parts: ``esc`` = back everywhere, a yes/no dialog, a one-value editor, clipboard."""

from __future__ import annotations

import functools
from collections.abc import Callable
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar, Concatenate, cast

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.css.query import NoMatches
from textual.dom import NoScreen
from textual.screen import ModalScreen, Screen
from textual.widget import Widget
from textual.widgets import Input, Label

if TYPE_CHECKING:
    from graphico_cli.tui.app import GraphicoApp


class Answer(StrEnum):
    YES = "yes"
    NO = "no"


BACK = Binding("escape", "back", "back", key_display="esc")


def is_live(node: Widget) -> bool:
    """The node is in the DOM and its screen is still on the screen stack (a closed screen leaves the stack at
    once, while its widgets are removed a moment later)."""

    try:
        return node.is_attached and node.screen in node.app.screen_stack
    except (NoScreen, RuntimeError):  # no screen, or no app any more (NoActiveAppError): not live
        return False


def live[W: Widget, **P](method: Callable[Concatenate[W, P], None]) -> Callable[Concatenate[W, P], None]:
    """For a method a worker thread calls through ``app.call_from_thread``: skipped when its screen was closed while
    the worker ran (BUG-13: ``query_one`` on a screen being removed raised ``NoMatches`` and ended the app). A
    ``NoMatches`` raised while the screen is being closed is dropped too; any other stays an error."""

    @functools.wraps(method)
    def guarded(self: W, /, *args: P.args, **kwargs: P.kwargs) -> None:
        if not is_live(self):
            return
        try:
            method(self, *args, **kwargs)
        except NoMatches:
            if is_live(self):
                raise

    return guarded


class AppScreen(Screen[None]):
    """A screen of the app: typed access to the app, ``esc`` back, copy."""

    BINDINGS: ClassVar[list[BindingType]] = [BACK]

    @property
    def gapp(self) -> GraphicoApp:
        return cast("GraphicoApp", self.app)

    def action_back(self) -> None:
        self.app.pop_screen()

    def copy(self, text: str, what: str = "copied") -> None:
        self.app.copy_to_clipboard(text)
        self.notify(what, timeout=2)


class ConfirmScreen(ModalScreen[Answer]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("y", "yes", "yes"),
        Binding("enter", "yes", "yes", show=False),
        Binding("n", "no", "no"),
        Binding("escape", "no", "back", key_display="esc"),
    ]

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.question)
            yield Label(Text("y yes   n no", style="#939393"))

    def action_yes(self) -> None:
        self.dismiss(Answer.YES)

    def action_no(self) -> None:
        self.dismiss(Answer.NO)


class EditValueScreen(ModalScreen[str | None]):
    """One value: ``None`` back keeps the stored one, ``""`` clears it. A secret is never shown, so blank keeps it
    and ctrl+d clears it; a plain value is shown, so emptying the field clears it."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", "back", key_display="esc"),
        # priority: the focused Input binds ctrl+d itself (delete right), which would swallow it
        Binding("ctrl+d", "clear", "clear value", priority=True),
    ]

    def __init__(self, label: str, *, secret: bool, current: str) -> None:
        super().__init__()
        self.label = label
        self.secret = secret
        self.current = current

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.label)
            yield Input(
                value="" if self.secret else self.current,
                password=self.secret,
                placeholder="blank keeps the value · ctrl+d clears it" if self.secret else "empty clears the value",
                id="value",
            )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if self.secret and not text:
            self.dismiss(None)
        else:
            self.dismiss(None if text == self.current else text)

    def action_clear(self) -> None:
        self.dismiss("" if self.current else None)

    def action_cancel(self) -> None:
        self.dismiss(None)
