"""Modal screens: preflight issues, location input, confirm."""
from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Static

from goatfi.backend.base import PreflightIssue
from goatfi.tui.goat import THEME_BINDINGS, app_theme, creature


class PreflightScreen(ModalScreen[bool]):
    """Lists preflight issues. Dismisses True = continue, False = quit."""

    BINDINGS = [Binding("escape,q", "quit_app", "Quit"), *THEME_BINDINGS]

    def __init__(self, issues: list[PreflightIssue], allow_continue: bool) -> None:
        super().__init__()
        self.issues = issues
        self.allow_continue = allow_continue

    def compose(self) -> ComposeResult:
        with Vertical(id="preflight-box", classes="modal-box"):
            yield Label(self._title(app_theme(self)), id="preflight-title", classes="modal-title")
            with VerticalScroll(id="preflight-list"):
                for iss in self.issues:
                    t = Text()
                    if iss.severity == "error":
                        t.append(" ERROR ", style="bold #ffffff on #d50000")
                    else:
                        t.append(" WARN  ", style="bold #000000 on #ffd600")
                    t.append(f" {iss.message}", style="bold")
                    if iss.fix_hint:
                        t.append(f"\n        ↳ {iss.fix_hint}", style="#80d8ff")
                    yield Static(t, classes="issue")
            hint = ("Mock mode: you can continue anyway." if self.allow_continue
                    else "Fix the errors above (or run with --mock) and start again.")
            yield Static(hint, classes="modal-hint")
            with Horizontal(classes="modal-buttons"):
                if self.allow_continue:
                    yield Button("Continue anyway", id="continue", variant="warning")
                yield Button("Quit", id="quit", variant="error")

    @staticmethod
    def _title(theme: str) -> str:
        return f"{creature(theme).emoji}  Preflight found problems"

    def apply_creature(self, theme: str) -> None:
        self.query_one("#preflight-title", Label).update(self._title(theme))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "continue")

    def action_quit_app(self) -> None:
        self.dismiss(False)


class LocationScreen(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel"), *THEME_BINDINGS]

    def __init__(self, current: str) -> None:
        super().__init__()
        self.current = current

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box", id="location-box"):
            yield Label(self._title(app_theme(self)), id="location-title", classes="modal-title")
            yield Input(value=self.current, placeholder="e.g. Hall B / Floor 2 / Room 214", id="location-input")
            yield Static("Enter to save · Esc to cancel", classes="modal-hint")

    @staticmethod
    def _title(theme: str) -> str:
        return f"📍  Where is the {creature(theme).name} standing?"

    def apply_creature(self, theme: str) -> None:
        self.query_one("#location-title", Label).update(self._title(theme))

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [Binding("escape,n", "no", "No"), Binding("y", "yes", "Yes"), *THEME_BINDINGS]

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box", id="confirm-box"):
            yield Label(self.question, classes="modal-title")
            with Horizontal(classes="modal-buttons"):
                yield Button("Yes (y)", id="yes", variant="error")
                yield Button("No (n)", id="no", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)
