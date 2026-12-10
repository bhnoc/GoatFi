"""Step 0: pick the Wi-Fi interface, confirm what the takeover does, then hand back the name.

Shown before preflight and before the setup wizard (skipped when --iface is given).
`prompt_iface` is the plain-terminal version used by --headless.
"""
from __future__ import annotations

from typing import Optional

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, DataTable, Footer, Label, Static

from goatfi.backend.base import TakeoverStep, WifiIface
from goatfi.tui.goat import THEME_BINDINGS, GoatWidget, app_theme, brand_style, creature, retitle
from goatfi.tui.widgets import band_text


def preferred_index(ifaces: list[WifiIface]) -> int:
    """Best guess: a USB adapter not carrying the internet, then anything not carrying it."""
    for pred in (lambda w: w.is_usb and not w.default_route and w.supports_sae,
                 lambda w: w.is_usb and not w.default_route,
                 lambda w: not w.default_route):
        for i, w in enumerate(ifaces):
            if pred(w):
                return i
    return 0


def iface_warning(w: WifiIface, short: bool = False) -> str:
    if w.default_route:
        return "⚠ your internet" if short else \
            "⚠ carries your internet: this will drop your connection"
    if w.connected_ssid:
        return "⚠ will disconnect" if short else f"⚠ connected to {w.connected_ssid}: will be disconnected"
    return ""


def _short(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def bands_text(w: WifiIface) -> Text:
    t = Text()
    for i, b in enumerate(w.bands or []):
        if i:
            t.append(" ")
        t.append_text(band_text(b))
    return t if w.bands else Text("?", style="#757575")


class TakeoverConfirmScreen(ModalScreen[bool]):
    """Lists exactly what take_over will run, and what release will undo on exit."""

    BINDINGS = [Binding("escape,n", "no", "Back"), Binding("y", "yes", "Take over"), *THEME_BINDINGS]

    def __init__(self, iface: str, steps: list[TakeoverStep]) -> None:
        super().__init__()
        self.iface = iface
        self.steps = steps

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box", id="takeover-box"):
            yield Label(self._title(app_theme(self)), id="takeover-title", classes="modal-title")
            with VerticalScroll(id="takeover-list"):
                for st in self.steps:
                    t = Text()
                    if st.cmd:
                        t.append(" RUN  ", style="bold #000000 on #40c4ff")
                        t.append(f" {st.description}\n", style="bold")
                        t.append(f"       $ {' '.join(st.cmd)}", style="#80d8ff")
                        if st.undo:
                            t.append(f"\n       ↺ on exit: {' '.join(st.undo)}", style="#69f0ae")
                    else:
                        t.append(" NOTE ", style="bold #000000 on #ffd600")
                        t.append(f" {st.description}", style="#ffd600")
                    yield Static(t, classes="issue")
            yield Static("GoatFi then runs its own wpa_supplicant on this interface. "
                         "Everything marked ↺ is put back when you quit.", classes="modal-hint")
            with Horizontal(classes="modal-buttons"):
                yield Button("‹ Back (n)", id="no")
                yield Button("Take over (y)", id="yes", variant="warning")

    def _title(self, theme: str) -> str:
        return f"{creature(theme).emoji}  Take over {self.iface}?"

    def apply_creature(self, theme: str) -> None:
        self.query_one("#takeover-title", Label).update(self._title(theme))

    def on_mount(self) -> None:
        self.query_one("#yes", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class IfaceScreen(Screen[Optional[tuple[str, list[TakeoverStep]]]]):
    """Dismisses with (iface, confirmed takeover plan), or None to quit."""

    BINDINGS = [
        Binding("r", "refresh", "Refresh"),
        Binding("escape", "noop", show=False),
    ]

    def __init__(self, backend) -> None:
        super().__init__()
        self.backend = backend
        self.ifaces: list[WifiIface] = []
        self.loading_ifaces = False

    def compose(self) -> ComposeResult:
        yield Static(id="if-topbar")
        with Horizontal(id="if-body"):
            with Vertical(id="if-main"):
                yield Static(id="if-help", classes="wiz-help")
                yield DataTable(id="if-table", cursor_type="row", zebra_stripes=True)
                yield Static(id="if-detail")
                with Horizontal(id="if-buttons"):
                    yield Button("Quit", id="if-quit", variant="error")
                    yield Static(id="if-counter")
                    yield Button("Use this interface ›", id="if-use", variant="primary")
            with Vertical(id="if-side"):
                yield GoatWidget(id="if-goat")
                yield Static(id="if-steplist")
        yield Footer()

    def apply_creature(self, theme: str) -> None:
        t = Text()
        t.append(f" {creature(theme).emoji} GoatFi ", style=brand_style(theme))
        t.append("  step 0  ", style="#9e9e9e")
        t.append("Wi-Fi interface", style="bold #40c4ff")
        self.query_one("#if-topbar", Static).update(t)

    def on_mount(self) -> None:
        goat = self.query_one("#if-goat", GoatWidget)
        goat.quip_bucket = "setup"
        goat.border_title = retitle("🐐 setup", app_theme(self))
        self.query_one("#if-main").border_title = "pick your Wi-Fi interface"
        self.apply_creature(app_theme(self))
        sl = Text()
        sl.append(" ▶ Interface\n", style="bold #ffd54f")
        for name in ("Preflight", "SSID", "Vendors / OUIs", "PSK", "Run"):
            sl.append(f" · {name}\n", style="#616161")
        sl.append("\n enter use · r refresh\n q quit", style="#757575")
        self.query_one("#if-steplist", Static).update(sl)
        table = self.query_one("#if-table", DataTable)
        for label, key in (("Interface", "name"), ("Driver / chipset", "drv"), ("Bus", "bus"),
                           ("Bands", "bands"), ("WPA3", "sae"), ("State", "state"),
                           ("Connected", "ssid"), ("Managed", "mgr"), ("", "warn")):
            table.add_column(label, key=key)
        self.action_refresh()

    def action_noop(self) -> None:
        pass

    def action_refresh(self) -> None:
        if not self.loading_ifaces:
            self._load()

    @work(exclusive=True, group="ifaces")
    async def _load(self) -> None:
        table = self.query_one("#if-table", DataTable)
        goat = self.query_one("#if-goat", GoatWidget)
        self.loading_ifaces = True
        table.loading = True
        goat.set_state("scanning", message="looking for Wi-Fi cards")
        try:
            self.ifaces = await self.backend.list_interfaces()
        except Exception as e:  # noqa: BLE001
            self.ifaces = []
            self.query_one("#if-help", Static).update(Text(f"✗ could not list interfaces: {e}", style="#ff5252"))
        finally:
            self.loading_ifaces = False
            table.loading = False
        table.clear()
        for w in self.ifaces:
            dim = w.iftype not in ("managed", "")
            drv = Text(w.driver or "?", style="bold #ff80ab")
            if w.chipset:
                drv.append(f" {_short(w.chipset, 16)}", style="#9e9e9e")
            table.add_row(
                Text(w.name, style="bold #ffffff" if not dim else "#757575"),
                drv,
                Text("USB", style="bold #b388ff") if w.is_usb else Text("PCI", style="#80d8ff"),
                bands_text(w),
                Text("yes", style="bold #00e676") if w.supports_sae else Text("no", style="#ff5252"),
                Text("up", style="#00e676") if w.up else Text("down", style="#ffd600"),
                Text(_short(w.connected_ssid, 16) if w.connected_ssid else "—",
                     style="#69f0ae" if w.connected_ssid else "#616161"),
                Text({"NetworkManager": "NM"}.get(w.managed_by, w.managed_by) if w.managed_by else "—",
                     style="#ffab40" if w.managed_by else "#616161"),
                Text(iface_warning(w, short=True), style="bold #ff5252" if w.default_route else "#ffd600"),
                key=w.name,
            )
        n = len(self.ifaces)
        help_ = self.query_one("#if-help", Static)
        if n == 0:
            help_.update(Text.assemble(("No Wi-Fi interface found. ", "bold #ff5252"),
                                       "Plug in a USB adapter and press r.", style="#c9d1d9"))
            goat.set_state("idle", message="no Wi-Fi cards?")
        else:
            help_.update(Text.assemble(
                ("Which Wi-Fi card should GoatFi use? ", "bold"),
                "GoatFi takes it over for the test and gives it back when you quit. ",
                ("enter", "bold #ffd54f"), " uses the highlighted one, ", ("r", "bold #ffd54f"),
                " refreshes. A spare USB adapter keeps your laptop online.", style="#c9d1d9"))
            table.move_cursor(row=preferred_index(self.ifaces))
            goat.set_state("idle", message=f"found {n} Wi-Fi card{'s' if n != 1 else ''}")
        self.query_one("#if-counter", Static).update(
            Text(f"{n} interface{'s' if n != 1 else ''}", style="#9e9e9e"))
        table.focus()

    def _current(self) -> Optional[WifiIface]:
        table = self.query_one("#if-table", DataTable)
        if not table.row_count:
            return None
        name = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        return next((w for w in self.ifaces if w.name == name), None)

    @on(DataTable.RowHighlighted, "#if-table")
    def _highlighted(self, _ev) -> None:
        w = self._current()
        if w is None:
            return
        t = Text()
        t.append(f"{w.name}", style="bold #ffffff")
        t.append(f"  {w.phy or '?'}  {w.mac or ''}  mode {w.iftype}", style="#9e9e9e")
        if w.chipset:
            t.append(f"  {w.chipset}", style="#9e9e9e")
        if w.managed_by:
            t.append(f"\nmanaged by {w.managed_by}: GoatFi borrows it and hands it back on quit",
                     style="#ffab40")
        if not w.supports_sae:
            t.append("\nno SAE support: WPA3-only BSSIDs will likely fail on this card", style="#ffd600")
        if "6" not in w.bands:
            t.append("\nno 6 GHz: 6 GHz radios will be skipped", style="#757575")
        if w.default_route:
            t.append(f"\n⚠ {w.name} is how this machine reaches the internet right now. "
                     "Taking it over drops that connection until you quit GoatFi.", style="bold #ff5252")
        self.query_one("#if-detail", Static).update(t)

    @on(DataTable.RowSelected, "#if-table")
    def _selected(self, _ev) -> None:
        self._use()

    @on(Button.Pressed, "#if-use")
    def _use_pressed(self) -> None:
        self._use()

    @on(Button.Pressed, "#if-quit")
    def _quit_pressed(self) -> None:
        self.dismiss(None)

    @work(exclusive=True, group="iface-confirm")
    async def _use(self) -> None:
        w = self._current()
        if w is None:
            self.notify("No interface to use. Plug one in and press r.", severity="warning")
            return
        steps = await self.backend.plan_takeover(w.name)
        if await self.app.push_screen_wait(TakeoverConfirmScreen(w.name, steps)):
            self.dismiss((w.name, steps))


def prompt_iface(ifaces: list[WifiIface], console, ask=None) -> Optional[WifiIface]:
    """Numbered list for --headless. Returns the chosen interface or None."""
    from rich.prompt import Prompt
    from rich.table import Table
    ask = ask or (lambda q, default=None: Prompt.ask(q, default=default, console=console))
    if not ifaces:
        console.print("[bold red]No Wi-Fi interface found.[/]")
        return None
    t = Table(header_style="bold #ffd54f", border_style="#30363d", title="Wi-Fi interfaces")
    for col in ("#", "Interface", "Driver / chipset", "Bus", "Bands", "WPA3", "State", "Connected", "Managed by", ""):
        t.add_column(col)
    for i, w in enumerate(ifaces, 1):
        t.add_row(str(i), w.name, f"{w.driver} {w.chipset}".strip(), "USB" if w.is_usb else "internal",
                  bands_text(w), "yes" if w.supports_sae else "no", "up" if w.up else "down",
                  w.connected_ssid or "—", w.managed_by or "—",
                  Text(iface_warning(w), style="bold red" if w.default_route else "yellow"))
    console.print(t)
    default = str(preferred_index(ifaces) + 1)
    while True:
        ans = (ask("Interface number", default=default) or "").strip()
        if ans.isdigit() and 1 <= int(ans) <= len(ifaces):
            return ifaces[int(ans) - 1]
        match = next((w for w in ifaces if w.name == ans), None)
        if match:
            return match
        console.print("[red]Pick a number from the list.[/]")
