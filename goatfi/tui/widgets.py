"""Small display widgets for the GoatFi TUI."""
from __future__ import annotations

import unicodedata
from typing import Optional

from rich.cells import cell_len
from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual.reactive import reactive
from textual.widgets import Static

from goatfi.models import (
    STEP_LABELS, STEP_ORDER, APTestResult, ScanResult, StepId, StepResult, StepStatus, Verdict,
)

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

STATUS_ICON = {
    StepStatus.PENDING: ("·", "#616161"),
    StepStatus.RUNNING: ("⟳", "#40c4ff"),
    StepStatus.PASS: ("✓", "#00e676"),
    StepStatus.WARN: ("⚠", "#ffd600"),
    StepStatus.FAIL: ("✗", "#ff1744"),
    StepStatus.SKIP: ("–", "#757575"),
}

VERDICT_STYLE = {
    Verdict.GOOD: "bold #000000 on #00e676",
    Verdict.WARN: "bold #000000 on #ffd600",
    Verdict.BAD: "bold #ffffff on #d50000",
    Verdict.SKIPPED: "bold #ffffff on #616161",
    Verdict.RUNNING: "bold #ffffff on #2962ff",
}

STEP_SHORT = {
    StepId.SCAN: "Vis",
    StepId.ASSOC: "Assoc",
    StepId.DHCP: "DHCP",
    StepId.ARP_GW: "ARP",
    StepId.PING_GW: "GW",
    StepId.PING_INET: "Inet",
    StepId.DNS_DHCP: "DNSd",
    StepId.DNS: "DNS",
    StepId.HTTP: "HTTP",
    StepId.PORTAL: "Portal",
}


def clean_text(s: Optional[str]) -> str:
    """Beacon / user strings for one table cell: control characters and newlines become spaces."""
    if not s:
        return ""
    return "".join(" " if (unicodedata.category(c).startswith("C")) else c for c in s).strip()


def cell_safe(s: Optional[str], max_cells: int = 40) -> str:
    """clean_text() plus one terminal cell per character (wide / zero-width chars become '?'),
    truncated to max_cells: for canvases that measure text with len()."""
    out = []
    for c in clean_text(s):
        out.append(c if cell_len(c) == 1 else "?")
        if len(out) >= max_cells:
            break
    return "".join(out)


def step_short(sid: StepId) -> str:
    """Short column header for a step (falls back to its id for steps added later)."""
    return STEP_SHORT.get(sid) or sid.value[:6]


def signal_color(dbm: float) -> str:
    if dbm >= -55:
        return "#00e676"
    if dbm >= -67:
        return "#c6ff00"
    if dbm >= -75:
        return "#ffd600"
    return "#ff5252"


def signal_bars(dbm: Optional[float], with_value: bool = True) -> Text:
    if dbm is None:
        return Text("—", style="#757575")
    levels = [-85, -75, -67, -60, -52]
    bars = "▁▂▄▆█"
    n = sum(1 for l in levels if dbm >= l)
    col = signal_color(dbm)
    t = Text()
    t.append(bars[:n], style=f"bold {col}")
    t.append(bars[n:].replace("▂", "▁").replace("▄", "▁").replace("▆", "▁").replace("█", "▁"), style="#424242")
    if with_value:
        t.append(f" {dbm:.0f}", style=col)
    return t


def status_icon(status: Optional[StepStatus]) -> Text:
    if status is None:
        return Text("·", style="#616161")
    ch, col = STATUS_ICON[status]
    return Text(ch, style=f"bold {col}")


def verdict_badge(v: Verdict) -> Text:
    return Text(f" {v.value} ", style=VERDICT_STYLE.get(v, "bold"))


def band_text(band) -> Text:
    col = {"2.4": "#ff9100", "5": "#40c4ff", "6": "#e040fb"}.get(getattr(band, "value", str(band)), "white")
    return Text(f"{getattr(band, 'value', band)}G", style=f"bold {col}")


class StepPipeline(Static):
    """Horizontal chain of step pills: ✓ Visible 12ms ─ ⟳ Assoc/PSK ─ · DHCP ..."""

    frame = reactive(0)

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.steps: dict[StepId, StepResult] = {}
        self.enabled: list[StepId] = list(STEP_ORDER)

    def on_mount(self) -> None:
        self.set_interval(0.1, self._spin)

    def _spin(self) -> None:
        if any(s.status == StepStatus.RUNNING for s in self.steps.values()):
            self.frame += 1

    def reset(self, enabled: Optional[list[StepId]] = None) -> None:
        self.steps = {}
        if enabled is not None:
            self.enabled = enabled
        self.refresh(layout=True)

    def update_step(self, step: StepResult) -> None:
        self.steps[step.step] = step
        self.refresh(layout=True)        # height is auto: a pill may wrap onto a new line

    def watch_frame(self, _old: int, _new: int) -> None:
        self.refresh()

    MAX_PILL_LINES = 3

    def _pills(self, width: int, short: bool, durations: bool, sep_s: str) -> tuple[Text, int]:
        t = Text(no_wrap=False)
        line_len, lines = 0, 1
        for i, sid in enumerate(self.enabled):
            s = self.steps.get(sid)
            status = s.status if s else StepStatus.PENDING
            ch, col = STATUS_ICON[status]
            if status == StepStatus.RUNNING:
                ch = SPINNER[self.frame % len(SPINNER)]
            dur = ""
            if durations and s and s.duration_ms is not None and status not in (StepStatus.RUNNING, StepStatus.PENDING):
                dur = f" {s.duration_ms / 1000:.1f}s" if s.duration_ms >= 1000 else f" {s.duration_ms:.0f}ms"
            pill = f" {ch} {step_short(sid) if short else STEP_LABELS[sid]}{dur} "
            sep = sep_s if i else ""
            if line_len + len(sep) + len(pill) > width and line_len:
                t.append("\n")
                lines += 1
                line_len = 0
                sep = ""
            if sep:
                t.append(sep, style="#424242")
            if status == StepStatus.PENDING:
                style = "#9e9e9e on #212121"
            elif status == StepStatus.SKIP:
                style = "#757575 on #1a1a1a"
            else:
                style = f"bold #000000 on {col}"
            t.append(pill, style=style)
            line_len += len(sep) + len(pill)
        return t, lines

    def render(self) -> Text:
        width = max(self.size.width, 20)
        # every step must stay visible: fall back to shorter pills when the panel is narrow
        for short, durations, sep in ((False, True, " ─ "), (False, False, " ─ "), (True, True, " "),
                                      (True, False, " ")):
            t, lines = self._pills(width, short, durations, sep)
            if lines <= self.MAX_PILL_LINES:
                break
        # details of the last finished/failed step
        failed = [s for s in self.steps.values() if s.status in (StepStatus.FAIL, StepStatus.WARN) and s.detail]
        if failed:
            f = failed[-1]
            col = STATUS_ICON[f.status][1]
            t.append(f"\n{STATUS_ICON[f.status][0]} {STEP_LABELS[f.step]}: {f.detail}", style=col)
        return t


class TargetCard(Static):
    """Details of the current target."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.target: Optional[ScanResult] = None
        self.result: Optional[APTestResult] = None
        self.counter = ""

    def show(self, target: Optional[ScanResult], result: Optional[APTestResult] = None, counter: str = "") -> None:
        self.target, self.result, self.counter = target, result, counter
        self.refresh()

    def render(self):
        tg = self.target
        if tg is None:
            return Text.from_markup("[#757575]No target yet. Press [b]s[/b] to scan, [b]a[/b] to run all.[/]")
        tbl = Table.grid(padding=(0, 1))
        tbl.add_column(style="#9e9e9e", justify="right", no_wrap=True)
        tbl.add_column(no_wrap=True, overflow="ellipsis")
        tbl.add_column(style="#9e9e9e", justify="right", no_wrap=True)
        tbl.add_column(no_wrap=True, overflow="ellipsis")
        vend = Text(clean_text(tg.vendor) or "unknown", style="bold #ff80ab")
        if tg.vendor_source:
            vend.append(f" ({tg.vendor_source})", style="#757575")
        radio = Text()
        radio.append_text(band_text(tg.band))
        radio.append(f" ch{tg.channel}", style="bold")
        if tg.chan_width_mhz:
            radio.append(f" {tg.chan_width_mhz}MHz", style="#b0bec5")
        if tg.wifi_gen:
            radio.append(f" {tg.wifi_gen}", style="#b388ff")
        r = self.result
        ip = Text(r.ip or "—", style="bold #80d8ff") if r else Text("—")
        gw = Text(r.gateway or "—", style="#80d8ff") if r else Text("—")
        tbl.add_row("SSID", Text(clean_text(tg.ssid) or "<hidden>", style="bold #ffffff"),
                    "Sec", Text(tg.security.value + (" PMF" if tg.pmf_required else ""), style="#ffab40"))
        tbl.add_row("BSSID", Text(tg.bssid, style="#e0e0e0"), "Signal", signal_bars(tg.signal_dbm))
        tbl.add_row("AP", Text(clean_text(tg.ap_name) or "—", style="bold #69f0ae"), "Radio", radio)
        tbl.add_row("Vendor", vend, "IP", ip)
        tbl.add_row("Base", Text(tg.base_mac or "—", style="#757575"), "GW", gw)
        parts = [tbl]
        if r is not None and r.verdict != Verdict.RUNNING:
            line = Text("Verdict ", style="#9e9e9e")
            line.append_text(verdict_badge(r.verdict))
            if r.failure_reason:
                line.append(f"  {clean_text(r.failure_reason)}", style="#ff8a80")
            parts.append(line)
        return Group(*parts)


class StatTile(Static):
    """Big number tile: GOOD / GOOD* / BAD / SKIPPED."""

    count = reactive(0)

    def __init__(self, title: str, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.title = title

    def watch_count(self, _old: int, _new: int) -> None:
        self.refresh()

    def render(self) -> Text:
        t = Text(justify="center")
        t.append(f"{self.count}\n", style="bold")
        t.append(self.title, style="dim")
        return t
