"""Shared screen parts: ``esc`` = back everywhere, a yes/no dialog, a one-value editor, clipboard."""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar, cast

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Input, Label

if TYPE_CHECKING:
    from graphico_cli.tui.app import GraphicoApp


class Answer(StrEnum):
    YES = "yes"
    NO = "no"


BACK = Binding("escape", "back", "back", key_display="esc")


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
    """One value. Blank keeps the stored one (``None`` back)."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "cancel", "back", key_display="esc")]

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
                placeholder="blank keeps the value" if self.secret else "",
                id="value",
            )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        self.dismiss(text or None)

    def action_cancel(self) -> None:
        self.dismiss(None)
