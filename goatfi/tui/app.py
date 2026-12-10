"""GoatFi Textual app.

Runs are *walk sessions* by default (`a`, or Start in the wizard): the goat tests the queued
targets and rescans every cfg.rescan_every targets (and whenever the queue empties), merging new
candidates into the Targets list. With nothing left it keeps rescanning every WALK_IDLE_S
seconds until stopped (`x`). Tested targets are never dropped: they keep their verdict and are
not re-queued unless asked (`t` retest highlighted, `T` retest all BAD, `o` try other APs of
that SSID). `r` is a single pass over the checked, untested targets, with no rescans.

cfg.mode == "nearest" (CSV of ssid,psk): only the strongest AP per SSID is a candidate (plus
`try_others` extra APs), rows are grouped by SSID, and CSV SSIDs that are not on the air show
as "not visible" rows.
"""
from __future__ import annotations

import asyncio
import dataclasses
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import (
    Button, DataTable, Footer, Label, ProgressBar, RichLog, SelectionList, Sparkline, Static,
    TabbedContent, TabPane,
)
from textual.widgets.selection_list import Selection
from textual.worker import active_worker

from goatfi.backend import select as sel
from goatfi.backend.base import Backend
from goatfi.backend.select import select_targets, vendors_present
from goatfi.config import Config
from goatfi.models import (
    STEP_LABELS, STEP_ORDER, APTestResult, ScanResult, StepId, StepStatus, Verdict,
)
from goatfi.runner import (
    LogLine, RunFinished, RunnerEvent, StepUpdate, TargetFinished, TargetStarted, TestRunner,
)
from goatfi.tui.goat import THEME_BINDINGS, THEMES, GoatWidget, brand_style, creature
from goatfi.tui.screens import ConfirmScreen, LocationScreen, PreflightScreen
from goatfi.tui.ifaces import IfaceScreen
from goatfi.tui.wizard import DEFAULT_SAVE_PATH, WizardScreen, apply_result, save_config
from goatfi.tui.widgets import (
    StatTile, StepPipeline, TargetCard, band_text, cell_safe, clean_text, signal_bars, status_icon,
    step_short, verdict_badge,
)

LOG_STYLE = {"debug": "#757575", "info": "#b0bec5", "warn": "#ffd600", "warning": "#ffd600", "error": "#ff5252"}
WALK_IDLE_S = 12.0          # walk mode, empty queue: rescan this often
STOP_GRACE_S = 4.0          # x / quit: cooperative stop window before the session worker is cancelled
MISSING = "missing|"        # row-key prefix of a CSV SSID that is not visible
FILTERED = "filtered|"      # row-key prefix of a CSV SSID on the air whose APs are all filtered out

THEME_BADGE = {"dino": " DINO MODE ", "sheep": " SHEEP MODE "}   # topbar, next to the name

# Actions of the main screen: inert while startup / interface picker / wizard are up.
MAIN_ACTIONS = {
    "scan", "run_all", "run_selected", "toggle_target", "retest", "retest_bad", "try_others",
    "vendors", "location", "skip", "cancel_run", "export_info",
}

VERDICT_STATUS = {
    Verdict.GOOD: ("✓ GOOD", "bold #00e676"),
    Verdict.WARN: ("⚠ GOOD*", "bold #ffd600"),
    Verdict.BAD: ("✗ BAD", "bold #ff1744"),
    Verdict.SKIPPED: ("– SKIPPED", "#9e9e9e"),
    Verdict.RUNNING: ("…", "#40c4ff"),
}


def _cancelled(r: APTestResult) -> bool:
    """The runner's result for an AP interrupted by a stop (x / quit), not a real verdict."""
    return r.verdict == Verdict.SKIPPED and r.failure_reason == "Cancelled"


def _goat_safe(t: ScanResult) -> ScanResult:
    """Beacon strings drawn into the goat canvas: one line, one cell per character."""
    return dataclasses.replace(t, ap_name=cell_safe(t.ap_name) if t.ap_name else t.ap_name,
                               vendor=cell_safe(t.vendor) if t.vendor else t.vendor)


class RunnerMsg(Message):
    """A runner event delivered to the app's message queue."""

    def __init__(self, event: RunnerEvent) -> None:
        super().__init__()
        self.event = event


def make_exporter(cfg: Config, output_dir: Optional[str] = None):
    """SessionExporter for this session (PSKs redacted); None if it can't be created."""
    try:
        from goatfi.export import SessionExporter
        return SessionExporter(output_dir or cfg.output_dir, redact=[n.psk for n in cfg.networks])
    except Exception:  # noqa: BLE001
        return None


def exporter_write(exp: Any, result: APTestResult) -> None:
    exp.write(result)


def exporter_paths(exp: Any) -> list[str]:
    return [str(p) for p in (getattr(exp, "csv_path", None), getattr(exp, "jsonl_path", None)) if p]


def nearest_candidates(scan: list[ScanResult], cfg: Config, tested: dict[str, APTestResult],
                       try_others: int = 0) -> list[ScanResult]:
    """Nearest mode: per SSID the strongest AP, plus up to try_others more; an SSID's budget
    (1 + try_others) is used up by the APs of that SSID already tested."""
    nearest = {r.ssid: r for r in sel.nearest_per_ssid(scan, cfg)}
    budget = 1 + max(0, try_others)
    out: list[ScanResult] = []
    for ssid in dict.fromkeys(c.ssid for c in cfg.networks):
        n_done = sum(1 for r in tested.values() if r.target.ssid == ssid)
        left = budget - n_done
        if left <= 0 or ssid not in nearest:
            continue
        picks: list[ScanResult] = []
        if n_done == 0:
            picks.append(nearest[ssid])
        excl = set(tested) | {p.bssid for p in picks}
        for r in sel.others_for_ssid(scan, cfg, ssid, exclude_bssids=excl):
            if len(picks) >= left:
                break
            picks.append(r)
        out += picks
    return out


class GoatFiApp(App):
    CSS_PATH = "goatfi.tcss"
    TITLE = "GoatFi"
    AUTO_FOCUS = "#targets"

    BINDINGS = [
        Binding("s", "scan", "Scan"),
        Binding("a", "run_all", "Walk"),
        Binding("r", "run_selected", "1 pass"),
        Binding("space", "toggle_target", "Toggle", show=False),
        Binding("t", "retest", "Retest"),
        Binding("T", "retest_bad", "Retest BAD", key_display="T"),
        Binding("o", "try_others", "Other APs"),
        Binding("v", "vendors", "Vendors", show=False),
        Binding("l", "location", "Location"),
        Binding("k", "skip", "Skip AP"),
        Binding("x", "cancel_run", "Stop"),
        Binding("e", "export_info", "Export", show=False),
        Binding("q", "quit_app", "Quit"),
        # themes (D / S / G) on every screen; not priority, so capitals typed into an Input stay there
        *THEME_BINDINGS,
        # ctrl+c / ctrl+q quit through the same path (stop, release the interface, exit)
        Binding("ctrl+c", "quit_app", "Quit", show=False, priority=True),
        Binding("ctrl+q", "quit_app", "Quit", show=False, priority=True),
    ]

    def __init__(self, cfg: Config, backend: Backend, mock: bool = False, auto_all: bool = False,
                 skip_preflight_modal: bool = False, wizard: bool = False,
                 wizard_save_path: str = DEFAULT_SAVE_PATH, pick_iface: bool = False,
                 try_others: int = 0, creature: str = "goat") -> None:
        super().__init__()
        self.creature = creature if creature in THEMES else "goat"   # goat | dino | sheep (D / S / G)
        self.pick_iface = pick_iface
        self.iface_ready = False
        self.wizard = wizard
        self.wizard_save_path = wizard_save_path
        self.cfg = cfg
        self.backend = backend
        self._tearing_down = 0
        self._cancelled_workers: set = set()
        self.mock = mock
        self.auto_all = auto_all
        self.skip_preflight_modal = skip_preflight_modal
        self.try_others = max(0, int(try_others or 0))
        self.walk_idle_s = WALK_IDLE_S
        self.scan_results: list[ScanResult] = []
        self.on_air: set[str] = set()           # bssids in the latest scan
        # Vendors tab: None = cfg's vendor/OUI filter; else the vendors the user unticked (exact
        # names). New vendors that show up in later scans are ticked unless all are blocked.
        self.vendor_blocked: Optional[set[str]] = None
        self.vendor_block_all = False
        self._vendor_expected: Optional[set[str]] = None
        # Targets table state (rows are never wiped: tested ones stay with their verdict)
        self.rows: dict[str, ScanResult] = {}    # bssid -> latest ScanResult
        self.checked: set[str] = set()
        self.unticked: set[str] = set()          # explicitly unticked by the user: stay unticked
        self.tested: dict[str, APTestResult] = {}   # bssid -> latest result
        self.forced: list[str] = []              # queued explicitly: retest / try others
        self.testing: Optional[str] = None
        self.missing: list[str] = []             # nearest mode: CSV SSIDs not on the air
        self.filtered: list[str] = []            # nearest mode: CSV SSIDs on the air, all APs filtered out
        self.results: list[APTestResult] = []
        # session
        self.runner: Optional[TestRunner] = None
        self.running = False                     # a session (walk or single pass) is active
        self.session: Optional[str] = None       # "walk" | "pass"
        self.scanning = False
        self.run_list: list[ScanResult] = []
        self.session_done = 0
        self._stop = False
        self._since_rescan = 0
        self._wait_until: Optional[float] = None
        self._scan_task: Optional[asyncio.Future] = None   # in-flight backend.scan()
        self._scan_abort = False
        self._session_worker = None
        self._session_gen = 0
        self._quitting = False
        self._taking_over = False
        self._close_task: Optional[asyncio.Future] = None
        self._stop_requested_gen = -1
        self._auto_cursor: Optional[str] = None   # Targets row the cursor was last put on by us
        self.exporter = None
        self.closed = False
        self.ready = asyncio.Event()

    @property
    def nearest(self) -> bool:
        return getattr(self.cfg, "mode", "survey") == "nearest"

    # ── layout ──────────────────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        yield Static(id="topbar")
        with Horizontal(id="main"):
            with Vertical(id="left"):
                yield GoatWidget(id="goat")
                yield StepPipeline(id="pipeline")
                yield TargetCard(id="card")
            with Vertical(id="right"):
                with TabbedContent(id="tabs", initial="tab-targets"):
                    with TabPane("Targets", id="tab-targets"):
                        yield DataTable(id="targets", cursor_type="row", zebra_stripes=True)
                    with TabPane("Results", id="tab-results"):
                        yield DataTable(id="results", cursor_type="row", zebra_stripes=True)
                    with TabPane("Vendors", id="tab-vendors"):
                        with Horizontal(id="vendor-buttons"):
                            yield Button("All", id="vendors-all", variant="success")
                            yield Button("None", id="vendors-none", variant="error")
                            yield Label("scan first", id="vendor-summary")
                        yield SelectionList[str](id="vendors")
                    with TabPane("Log", id="tab-log"):
                        yield RichLog(id="log", markup=False, wrap=True, highlight=False, max_lines=5000)
        with Horizontal(id="bottom"):
            with Vertical(id="progress-box"):
                yield Label("idle", id="progress-label")
                yield ProgressBar(id="progress", total=1, show_eta=False)
            yield StatTile("GOOD", id="tile-good", classes="tile")
            yield StatTile("GOOD*", id="tile-warn", classes="tile")
            yield StatTile("BAD", id="tile-bad", classes="tile")
            yield StatTile("SKIPPED", id="tile-skip", classes="tile")
            with Vertical(id="spark-box"):
                yield Label("signal (dBm) of tested APs", id="spark-label")
                yield Sparkline([], id="spark")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#goat").border_title = "🐐 the goat"
        self.set_creature(self.creature)
        self.query_one("#pipeline").border_title = "steps"
        self.query_one("#card").border_title = "current target"
        self.query_one("#tabs").border_title = "survey"
        self.query_one("#bottom").border_title = "progress"
        tt = self.query_one("#targets", DataTable)
        tt.add_column("✓", key="chk", width=2)
        tt.add_column("Status", key="status", width=11)
        tt.add_column("Vendor", key="vendor")
        tt.add_column("AP name", key="ap")
        tt.add_column("BSSID", key="bssid", width=17)
        tt.add_column("SSID", key="ssid")
        tt.add_column("Band", key="band", width=4)
        tt.add_column("Ch", key="ch", width=3)
        tt.add_column("Signal", key="sig", width=9)
        tt.add_column("Tested", key="when")
        rt = self.query_one("#results", DataTable)
        # what matters first: narrow terminals show Verdict / AP / steps without scrolling
        rt.add_column("Time", key="time")
        rt.add_column("Verdict", key="verdict")
        rt.add_column("SSID", key="ssid")
        rt.add_column("AP", key="ap")
        for sid in STEP_ORDER:
            rt.add_column(step_short(sid), key=f"s_{sid.value}")
        rt.add_column("Reason", key="reason")
        rt.add_column("Band", key="band")
        rt.add_column("Ch", key="ch")
        rt.add_column("dBm", key="dbm")
        rt.add_column("Vendor", key="vendor")
        rt.add_column("Location", key="loc")
        self.query_one("#pipeline", StepPipeline).reset(self._enabled_steps())
        self._update_topbar()
        self.set_interval(1.0, self._tick)
        if not self.wizard:      # wizard: created after setup, once the PSKs (to redact) are known
            self._open_exporter()
        self.log_line("info", f"GoatFi started ({'MOCK' if self.mock else 'LIVE'}) on {self.backend.iface}"
                      + ("  mode: nearest AP per SSID" if self.nearest else ""))
        self.startup()

    def _tick(self) -> None:
        self._update_topbar()
        self._update_progress()

    def _open_exporter(self) -> None:
        self.exporter = make_exporter(self.cfg)
        if self.exporter is not None:
            paths = exporter_paths(self.exporter)
            self.log_line("info", "session export → " + (", ".join(paths) if paths else self.cfg.output_dir))
        else:
            self.log_line("warn", "export module unavailable: results will NOT be saved")

    def _enabled_steps(self) -> list[StepId]:
        off = set()
        if not self.cfg.test_dhcp_dns:
            off.add(StepId.DNS_DHCP)
        if not getattr(self.cfg, "test_http", True):
            off.add(StepId.HTTP)
        if not self.cfg.test_portal:
            off.add(StepId.PORTAL)
        return [s for s in STEP_ORDER if s not in off]

    def _update_topbar(self) -> None:
        t = Text()
        t.append(f" {creature(self.creature).emoji} GoatFi ", style=brand_style(self.creature))
        if self.creature in THEME_BADGE:
            t.append(" ")
            t.append(THEME_BADGE[self.creature], style=brand_style(self.creature))
        t.append("  ")
        mode = ("MOCK", "bold #000000 on #b388ff") if self.mock else ("LIVE", "bold #ffffff on #d50000")
        t.append(f" {mode[0]} ", style=mode[1])
        if self.nearest:
            t.append(" ")
            t.append(" NEAREST ", style="bold #000000 on #80d8ff")
        t.append("  iface ", style="#757575")
        if self.iface_ready or not self.pick_iface:
            t.append(self.backend.iface or self.cfg.iface, style="bold #80d8ff")
        else:
            t.append("(choosing…)", style="#757575")
        t.append("  📍 ", style="#757575")
        t.append(self.cfg.location or "(no location — press l)", style="bold #69f0ae" if self.cfg.location else "#757575")
        present = {v for v, _ in vendors_present(self._ssid_scan())} if self.scan_results else set()
        if self.vendor_blocked is not None:
            blocked = present if self.vendor_block_all else (self.vendor_blocked & present)
            t.append("  vendors ", style="#757575")
            t.append("none" if self.vendor_block_all or (present and blocked >= present)
                     else "all but " + ",".join(sorted(blocked)) if blocked else "all", style="#ff80ab")
        elif self.cfg.vendors or self.cfg.ouis:
            t.append("  filter ", style="#757575")
            t.append(",".join(self.cfg.vendors + self.cfg.ouis), style="#ff80ab")
        if self.scanning:
            state = "SCANNING"
        elif self.running:
            state = "WALKING" if self.session == "walk" else "RUNNING"
        else:
            state = "ready"
        t.append(f"  {state}", style="bold #40c4ff" if state != "ready" else "#757575")
        t.append("   " + datetime.now().strftime("%H:%M:%S"), style="bold #e0e0e0")
        self.query_one("#topbar", Static).update(t)

    # ── startup / preflight ─────────────────────────────────────────────
    @work(exclusive=True, group="startup")
    async def startup(self) -> None:
        # step 0: which Wi-Fi card, then make it ours (skipped picker with --iface)
        plan = None
        name = self.backend.iface
        if self.pick_iface:
            picked = await self.push_screen_wait(IfaceScreen(self.backend))
            if picked is None:
                await self._shutdown()
                return
            name, plan = picked
        self.log_line("info", f"taking over {name}…")
        self._taking_over = True
        try:
            lines = await self.backend.take_over(name, plan=plan)
        except Exception as e:  # noqa: BLE001
            lines = [f"✗ take over failed: {e!r}"]
        finally:
            self._taking_over = False
        for ln in lines:
            self.log_line("error" if ln.startswith("✗") else "warn" if ln.startswith("note") else "info",
                          f"takeover: {ln}")
        self.iface_ready = True
        self._update_topbar()
        try:
            issues = await self.backend.preflight()
        except Exception as e:  # noqa: BLE001
            from goatfi.backend.base import PreflightIssue
            issues = [PreflightIssue("error", f"preflight crashed: {e!r}")]
        for iss in issues:
            self.log_line("error" if iss.severity == "error" else "warn",
                          f"preflight: {iss.message}" + (f" — {iss.fix_hint}" if iss.fix_hint else ""))
        errors = [i for i in issues if i.severity == "error"]
        if errors and not self.skip_preflight_modal:
            ok = await self.push_screen_wait(PreflightScreen(issues, allow_continue=self.mock))
            if not ok:
                await self._shutdown()
                return
        self.ready.set()
        self.query_one("#targets", DataTable).focus()
        if self.wizard:
            await self._run_wizard()
            return
        if self.auto_all:
            self.action_run_all()

    async def _run_wizard(self) -> None:
        res = await self.push_screen_wait(WizardScreen(self.cfg, self.backend, self.wizard_save_path))
        if res is None:
            await self._shutdown()
            return
        apply_result(self.cfg, res)
        self._open_exporter()
        self.log_line("info", "setup: " + ", ".join(c.ssid for c in self.cfg.networks)
                      + "  filter: " + (", ".join(self.cfg.vendors + self.cfg.ouis) or "all vendors")
                      + (f"  (nearest AP per SSID, from {self.cfg.creds_csv})" if self.nearest else ""))
        if res.save_path:
            try:
                p = save_config(self.cfg, res.save_path, res.include_psk)
                self.log_line("info", f"config saved to {p} (0600{', PSK included' if res.include_psk else ', no PSK'})")
                self.notify(f"Saved {p}", title="Config")
            except OSError as e:
                self.log_line("error", f"could not save config: {e}")
                self.notify(f"Could not save config: {e}", severity="error")
        self.vendor_blocked = None
        self.vendor_block_all = False
        self._merge_scan(res.scan)
        self._populate_vendors()
        self._populate_targets()
        self._update_topbar()
        self.query_one("#targets", DataTable).focus()
        self.action_run_all()

    def check_action(self, action: str, parameters: tuple) -> Optional[bool]:
        # Until startup is done (interface picker, takeover, preflight, wizard) the main screen's
        # own actions are inert. Everything else (tab focus cycling, quit, palette) always works.
        if action not in MAIN_ACTIONS:
            return True
        if not self.ready.is_set() or any(isinstance(sc, (WizardScreen, IfaceScreen)) for sc in self.screen_stack):
            return False
        return True

    # ── themes ──────────────────────────────────────────────────────────
    def action_creature(self, name: str) -> None:
        """D / S: dino / sheep mode, the same key again goes back to the goat. G: the goat."""
        self.set_creature("goat" if name == self.creature else name)

    def set_creature(self, name: str) -> None:
        self.creature = name if name in THEMES else "goat"
        for screen in self.screen_stack:          # main screen, interface picker, wizard, modals
            for w in screen.query(GoatWidget):
                w.set_theme(self.creature)
            hook = getattr(screen, "apply_creature", None)     # screens re-word their titles
            if callable(hook):
                hook(self.creature)
        for th in THEMES:
            self.set_class(th == self.creature and th != "goat", f"-creature-{th}")
        self._update_topbar()

    # ── logging ─────────────────────────────────────────────────────────
    def log_line(self, level: str, message: str) -> None:
        t = Text()
        t.append(datetime.now().strftime("%H:%M:%S "), style="#616161")
        t.append(f"{level.upper():5} ", style=f"bold {LOG_STYLE.get(level, '#b0bec5')}")
        t.append(message, style=LOG_STYLE.get(level, "#e0e0e0"))
        try:
            self.query_one("#log", RichLog).write(t)
        except Exception:
            pass

    # ── scanning ────────────────────────────────────────────────────────
    def action_scan(self) -> None:
        if self.running or self.scanning:
            self.notify("Busy — the walk rescans by itself (x stops it).", severity="warning")
            return
        self.run_worker(self._rescan("manual"), exclusive=True, group="scan")

    async def _rescan(self, why: str = "manual") -> int:
        """Scan, merge new candidates into the Targets list; returns the number of new rows."""
        goat = self.query_one(GoatWidget)
        self.scanning = True
        if self.testing is None:
            goat.set_state("scanning")
        self.log_line("info", "scanning…" if why == "manual" else f"rescan ({why})…")
        self._update_topbar()
        self._scan_abort = False
        task = self._scan_task = asyncio.ensure_future(self.backend.scan())
        try:
            scan = await task
        except asyncio.CancelledError:
            cur = asyncio.current_task()
            outer = bool(cur is not None and getattr(cur, "cancelling", lambda: 0)())
            if outer or not (self._stop or self._scan_abort):
                task.cancel()
                raise
            # x / quit aborted the scan (a live `iw scan` can take minutes when the radio is busy)
            self.log_line("warn", "scan aborted")
            goat.set_state("idle")
            return 0
        except Exception as e:  # noqa: BLE001
            self.log_line("error", f"scan failed: {e!r}")
            self.notify(f"Scan failed: {e}", severity="error")
            goat.set_state("idle")
            return 0
        finally:
            self._scan_task = None
            self.scanning = False
            self._since_rescan = 0
        new = self._merge_scan(scan)
        if self.runner is not None and hasattr(self.runner, "update_visible"):
            self.runner.update_visible(scan)
        self.log_line("info", f"scan: {len(scan)} BSSIDs, {len({r.base_mac or r.bssid for r in scan})} APs"
                      + f", {new} new target{'s' if new != 1 else ''}"
                      + (f", not visible: {', '.join(self.missing)}" if self.missing else "")
                      + (f", filtered out: {', '.join(self.filtered)}" if self.filtered else ""))
        self._populate_vendors()
        self._populate_targets()
        if self.testing is None:
            goat.set_state("idle", message=f"found {len(scan)} BSSIDs" if why == "manual"
                           else f"{new} new AP{'s' if new != 1 else ''}" if new else "walking… sniffing for APs")
        self._update_topbar()
        self._update_progress()
        return new

    def _ssid_scan(self) -> list[ScanResult]:
        """Scan results limited to the SSIDs being tested (all SSIDs if none configured)."""
        ssids = {n.ssid for n in self.cfg.networks}
        if not ssids:
            return self.scan_results
        return [r for r in self.scan_results if r.ssid in ssids]

    def _effective_cfg(self) -> Config:
        """cfg, minus its vendor/OUI filter once the Vendors tab took over (see _filtered_scan)."""
        if self.vendor_blocked is None:
            return self.cfg
        return dataclasses.replace(self.cfg, vendors=[], ouis=[])

    def _filtered_scan(self) -> list[ScanResult]:
        """The latest scan without the vendors unticked in the Vendors tab (exact vendor names,
        unlike cfg.vendors which matches substrings: unticking "Cisco Meraki" keeps "Cisco")."""
        if self.vendor_blocked is None:
            return self.scan_results
        if self.vendor_block_all:
            return []
        return [r for r in self.scan_results if sel._vendor(r) not in self.vendor_blocked]

    def _candidates(self) -> list[ScanResult]:
        """What the latest scan offers to test (filters applied; nearest mode: per-SSID budget)."""
        cfg = self._effective_cfg()
        scan = self._filtered_scan()
        if self.nearest:
            return nearest_candidates(scan, cfg, self.tested, self.try_others)
        return select_targets(scan, cfg)

    def _merge_scan(self, scan: list[ScanResult], prune: bool = False) -> int:
        """Adopt a scan: refresh signal of known rows, add new candidates (ticked).

        Tested rows are never removed. Untested rows that are no longer candidates are dropped
        in nearest mode (a nearer AP took over) or when prune (filter changed)."""
        self.scan_results = scan
        self.on_air = {r.bssid for r in scan}
        latest = {r.bssid: r for r in scan}
        for b in self.rows:
            if b in latest:
                self.rows[b] = latest[b]
        cands = self._candidates()
        keep = {r.bssid for r in cands}
        if prune or self.nearest:
            for b in list(self.rows):
                if b not in keep and b not in self.tested and b not in self.forced and b != self.testing:
                    del self.rows[b]
                    self.checked.discard(b)
        new = 0
        for r in cands:
            if r.bssid not in self.rows:
                self.rows[r.bssid] = r
                new += 1
                if r.bssid not in self.unticked:
                    self.checked.add(r.bssid)
        if self.nearest:
            self.missing = sel.missing_ssids(scan, self.cfg)
            have = {r.ssid for r in sel.nearest_per_ssid(self._filtered_scan(), self._effective_cfg())}
            self.filtered = [c for c in dict.fromkeys(n.ssid for n in self.cfg.networks)
                             if c not in self.missing and c not in have]
        else:
            self.missing, self.filtered = [], []
        return new

    def _queue(self) -> list[ScanResult]:
        """Targets waiting to be tested, strongest first."""
        out: dict[str, ScanResult] = {}
        for b in self.forced:
            r = self.rows.get(b)
            if r is not None and b != self.testing and b in self.on_air:
                out[b] = r
        for b, r in self.rows.items():
            if b in out or b == self.testing or b in self.tested or b not in self.checked:
                continue
            if b not in self.on_air:
                continue
            out[b] = r
        return sorted(out.values(), key=lambda r: -r.signal_dbm)

    def _next_target(self) -> Optional[ScanResult]:
        q = self._queue()
        if not q:
            return None
        r = q[0]
        if r.bssid in self.forced:
            self.forced.remove(r.bssid)
        self.testing = r.bssid
        return r

    # ── targets table ───────────────────────────────────────────────────
    def _queued_now(self) -> list[ScanResult]:
        """What is actually waiting to run: the queue while a session is active, else nothing."""
        return self._queue() if self.running and not self._stop else []

    def _row_state(self, b: str, queued: set[str]) -> tuple[int, Text]:
        """(section, status cell). Sections, top-down: 0 tested (chronological), 1 testing,
        2 queued (run order), 3 seen but not selected / not queued."""
        if b == self.testing:
            return 1, Text("⟳ testing", style="bold #40c4ff")
        if b in queued:
            return 2, Text("↻ retest" if b in self.tested else "queued", style="#80d8ff")
        res = self.tested.get(b)
        if res is not None:
            label, style = VERDICT_STATUS.get(res.verdict, (res.verdict.value, "bold"))
            return 0, Text(label, style=style)
        if b not in self.on_air:
            return 3, Text("not visible", style="italic #757575")
        if b not in self.checked:
            return 3, Text("—", style="#616161")
        return 3, Text("ready", style="#9e9e9e")

    def _populate_targets(self) -> None:
        """Rebuild the Targets table, chronological top-down: tested rows in the order they were
        tested, the one being tested, the queue in run order, then everything else (nearest
        mode: grouped by SSID), then CSV SSIDs not on the air.

        The cursor stays on its row across re-sorts. It follows the testing row only if it was
        last put somewhere by us (never moved by the user since); then it is scrolled into view."""
        tt = self.query_one("#targets", DataTable)
        cur = None
        if tt.row_count:
            try:
                cur = tt.coordinate_to_cell_key(tt.cursor_coordinate).row_key.value
            except Exception:  # noqa: BLE001
                cur = None
        follow = cur is None or cur == self._auto_cursor
        qlist = [r.bssid for r in self._queued_now()]
        qpos = {b: i for i, b in enumerate(qlist)}
        queued = set(qpos)
        ssid_order = {c.ssid: i for i, c in enumerate(self.cfg.networks)}
        entries = []
        for b, r in self.rows.items():
            sect, status = self._row_state(b, queued)
            res = self.tested.get(b)
            if sect == 0:
                sub: tuple = ((res.finished or res.started).timestamp(),)
            elif sect == 2:
                sub = (qpos[b],)
            elif sect == 3:
                group = (ssid_order.get(r.ssid, 999), r.ssid) if self.nearest else (0, "")
                sub = (group, -r.signal_dbm)
            else:
                sub = ()
            entries.append(((sect, sub, b), b, r, status))
        for ssid in self.missing:
            entries.append(((4, (ssid_order.get(ssid, 999), ssid), ssid), MISSING + ssid, None, None))
        for ssid in self.filtered:
            entries.append(((4, (ssid_order.get(ssid, 999), ssid), ssid), FILTERED + ssid, None, None))
        entries.sort(key=lambda e: e[0])
        tt.clear()
        last_tested = None
        for (sect, _, _), key, r, status in entries:
            if sect == 0:
                last_tested = key
            if r is None and key.startswith(FILTERED):
                ssid = key[len(FILTERED):]
                heard = [x.signal_dbm for x in self.scan_results if x.ssid == ssid]
                sig = Text(f"({max(heard):.0f})", style="#757575") if heard else Text("—", style="#757575")
                tt.add_row(Text(""), Text("filtered", style="italic #ffab40"), Text("—", style="#616161"),
                           Text("filtered (signal/band/vendor)", style="#ffab40"), Text("—", style="#616161"),
                           Text(clean_text(ssid), style="bold"), Text(""), Text(""), sig, Text(""), key=key)
            elif r is None:
                ssid = key[len(MISSING):]
                tt.add_row(Text(""), Text("not visible", style="italic #ff8a80"), Text("—", style="#616161"),
                           Text("—", style="#616161"), Text("—", style="#616161"), Text(clean_text(ssid), style="bold"),
                           Text(""), Text(""), Text("—", style="#757575"), Text(""), key=key)
            else:
                tt.add_row(*self._target_cells(r, status), key=key)
        target = cur
        if follow:
            if self.testing is not None and self.testing in self.rows:
                target = self.testing
            elif self.running and last_tested is not None:
                target = last_tested
        if target is not None:
            try:
                tt.move_cursor(row=tt.get_row_index(target), scroll=follow)
            except Exception:  # noqa: BLE001
                target = None
        if follow:
            if target is None and tt.row_count:
                target = tt.coordinate_to_cell_key(tt.cursor_coordinate).row_key.value
            self._auto_cursor = target
        self._targets_label()

    def _targets_label(self) -> None:
        n = len(self.rows)
        self.query_one(TabbedContent).get_tab("tab-targets").label = \
            f"Targets ({len(self.checked & set(self.rows))}/{n})"

    def _target_cells(self, r: ScanResult, status: Text) -> list:
        chk = Text("☑", style="bold #00e676") if r.bssid in self.checked else Text("☐", style="#616161")
        res = self.tested.get(r.bssid)
        if res is not None:
            when = Text((res.finished or res.started).astimezone().strftime("%H:%M:%S"), style="#9e9e9e")
            if res.location:
                when.append(f" {clean_text(res.location)}", style="#69f0ae")
        else:
            when = Text("—", style="#616161")
        seen = r.bssid in self.on_air
        return [
            chk,
            status,
            Text(clean_text(r.vendor) or "?", style="bold #ff80ab" if r.vendor else "#757575"),
            Text(clean_text(r.ap_name) or "—", style="#69f0ae" if r.ap_name else "#616161"),
            Text(r.bssid, style="#b0bec5"),
            Text(clean_text(r.ssid) or "<hidden>", style="bold" if r.ssid else "italic #616161"),
            band_text(r.band),
            Text(str(r.channel), justify="right"),
            signal_bars(r.signal_dbm) if seen else Text(f"({r.signal_dbm:.0f})", style="#616161"),
            when,
        ]

    def _highlighted_key(self) -> Optional[str]:
        tt = self.query_one("#targets", DataTable)
        if not tt.row_count:
            return None
        return tt.coordinate_to_cell_key(tt.cursor_coordinate).row_key.value

    def action_toggle_target(self) -> None:
        b = self._highlighted_key()
        if b is None or b not in self.rows:
            return
        if b in self.checked:
            self.checked.discard(b)
            self.unticked.add(b)
            if b in self.forced:
                self.forced.remove(b)
        else:
            self.checked.add(b)
            self.unticked.discard(b)
        self._populate_targets()
        self._update_progress()

    @on(DataTable.RowSelected, "#targets")
    def _target_enter(self, _event: DataTable.RowSelected) -> None:
        self.action_toggle_target()

    def _enqueue(self, bssids: list[str], what: str) -> None:
        """Queue bssids explicitly (retest / try others). Nothing is kept unless it will run:
        while a session runs, APs not in the last scan wait for a rescan to bring them back
        (the session's end drops them); otherwise a single pass starts over the visible ones."""
        if self._quitting or (self.running and self._stop):
            self.notify("Stopping — try again once it's idle.", severity="warning")
            return
        if not self.running and self.scanning:
            self.notify("Busy scanning — try again in a moment.", severity="warning")
            return
        visible = [b for b in bssids if b in self.on_air]
        hidden = len(bssids) - len(visible)
        if not self.running and not visible:
            self.notify("Not visible in the last scan: nothing to test (s rescans, a walks).",
                        severity="warning")
            return
        take = bssids if self.running else visible
        before_forced, before_checked, before_unticked = list(self.forced), set(self.checked), set(self.unticked)
        for b in take:
            if b not in self.forced:
                self.forced.append(b)
            self.checked.add(b)
            self.unticked.discard(b)
        if self.running:
            self.notify(f"{what}: queued {len(visible)}"
                        + (f", {hidden} not visible (tested if a rescan sees them)" if hidden else ""), timeout=3)
        else:
            if hidden:
                self.notify(f"{what}: {hidden} not visible, skipped", severity="warning", timeout=3)
            self._start_session(walk=False)
            if not self.running:          # refused: leave nothing behind
                self.forced, self.checked, self.unticked = before_forced, before_checked, before_unticked
        self._populate_targets()
        self._update_progress()

    def action_retest(self) -> None:
        b = self._highlighted_key()
        if b is None or b not in self.rows:
            self.notify("Highlight a target first.", severity="warning")
            return
        if b == self.testing:
            self.notify("That one is being tested right now.", severity="warning")
            return
        self._enqueue([b], "retest")

    def action_retest_bad(self) -> None:
        bad = [b for b, r in self.tested.items() if r.verdict == Verdict.BAD and b != self.testing]
        if not bad:
            self.notify("No BAD targets to retest.")
            return
        self._enqueue(bad, "retest BAD")

    def action_try_others(self) -> None:
        key = self._highlighted_key()
        if key is None:
            return
        ssid = (key[len(MISSING):] if key.startswith(MISSING) else key[len(FILTERED):] if key.startswith(FILTERED)
                else self.rows[key].ssid if key in self.rows else None)
        if ssid is None:
            return
        busy = set(self.tested) | {r.bssid for r in self._queue()} | ({self.testing} if self.testing else set())
        others = sel.others_for_ssid(self._filtered_scan(), self._effective_cfg(), ssid, exclude_bssids=busy)
        if not others:
            self.notify(f"No other APs of '{ssid}' in the last scan.", severity="warning")
            return
        r = others[0]
        self.rows[r.bssid] = r
        self.log_line("info", f"try others: {r.label} {r.band.value}G {r.signal_dbm:.0f} dBm for '{ssid}'")
        self._enqueue([r.bssid], f"other AP of {ssid}")

    # ── vendors ─────────────────────────────────────────────────────────
    def _populate_vendors(self) -> None:
        sl = self.query_one("#vendors", SelectionList)
        present = vendors_present(self._ssid_scan())
        filtered = bool(self.cfg.vendors or self.cfg.ouis)
        cfg_hits = {(r.vendor or "Unknown") for r in select_targets(self.scan_results, self.cfg)} if filtered else set()
        initial = set()
        opts = []
        for v, n in present:
            if self.vendor_blocked is not None:
                on_ = not self.vendor_block_all and v not in self.vendor_blocked
            else:
                on_ = not filtered or v in cfg_hits
            if on_:
                initial.add(v)
            opts.append(Selection(f"{v}  ({n} AP{'s' if n != 1 else ''})", v, on_))
        if self._vendor_expected == initial and [o.value for o in opts] == \
                [sl.get_option_at_index(i).value for i in range(sl.option_count)]:
            return
        self._vendor_expected = initial
        sl.clear_options()
        sl.add_options(opts)
        self._vendor_summary()

    def _vendor_summary(self) -> None:
        sl = self.query_one("#vendors", SelectionList)
        self.query_one("#vendor-summary", Label).update(
            f"{len(sl.selected)}/{sl.option_count} vendors selected")

    @on(SelectionList.SelectedChanged, "#vendors")
    def _vendors_changed(self, _ev) -> None:
        if not self.scan_results:
            return
        sl = self.query_one("#vendors", SelectionList)
        if set(sl.selected) == self._vendor_expected:
            return      # just (re)population, keep the current filter
        if self.vendor_blocked is None and (self.cfg.ouis or self.cfg.vendors):
            self.log_line("info", "vendor list changed: config vendor/OUI filter replaced by the vendor selection")
        present = {v for v, _ in vendors_present(self._ssid_scan())}
        selected = set(sl.selected)
        # vendors not in this scan keep their previous state; vendors first seen later are ticked
        prev = set() if self.vendor_blocked is None or self.vendor_block_all else self.vendor_blocked
        self.vendor_blocked = (prev - present) | (present - selected)
        self.vendor_block_all = bool(present) and not selected     # "None": block future vendors too
        self._vendor_expected = selected
        self._merge_scan(self.scan_results, prune=True)
        self._populate_targets()
        self._vendor_summary()
        self._update_topbar()

    @on(Button.Pressed, "#vendors-all")
    def _vendors_all(self) -> None:
        self.query_one("#vendors", SelectionList).select_all()

    @on(Button.Pressed, "#vendors-none")
    def _vendors_none(self) -> None:
        self.query_one("#vendors", SelectionList).deselect_all()

    def action_vendors(self) -> None:
        self.query_one(TabbedContent).active = "tab-vendors"
        self.query_one("#vendors").focus()

    # ── sessions ────────────────────────────────────────────────────────
    def action_run_all(self) -> None:
        """Walk: test, rescan every cfg.rescan_every targets, keep going until x."""
        self._start_session(walk=True)

    def action_run_selected(self) -> None:
        """Single pass over the checked, untested targets; no rescans."""
        if not self.scan_results:
            self.notify("Scan first (s), or press a to walk.", severity="warning")
            return
        self._start_session(walk=False)

    def _start_session(self, walk: bool) -> None:
        if self._quitting:
            return
        if self.running or self.scanning:
            self.notify("Already busy.", severity="warning")
            return
        if not walk and not self._queue():
            self.notify("Nothing queued (tick targets, check vendor filter / SSIDs / min signal).",
                        severity="warning")
            return
        self.running = True
        self.session = "walk" if walk else "pass"
        self._stop = False
        self._since_rescan = 0
        self.session_done = 0
        self._track_teardown()
        self.runner = TestRunner(self.backend, self.cfg, self._on_runner_event)
        self.log_line("info", "walk started: rescan every "
                      + (f"{self.cfg.rescan_every} targets" if self.cfg.rescan_every else "time the queue empties")
                      + " — x stops" if walk else f"single pass: {len(self._queue())} targets")
        self._update_topbar()
        self._update_progress()
        self._session_gen += 1
        self._session_worker = self.run_worker(self._session(walk), exclusive=True, group="run")

    async def _session(self, walk: bool) -> None:
        crashed = False
        try:
            if walk and not self.scan_results:
                await self._rescan("start")
            while not self._stop:
                nxt = self._next_target()
                if nxt is None:
                    if not walk or not await self._walk_wait():
                        break
                    continue
                self.run_list = [nxt]
                await self.runner.run(self.run_list, last_scan=self.scan_results,
                                      between_targets=self._between)
                self.testing = None
        except Exception as e:  # noqa: BLE001
            crashed = True
            self.log_line("error", f"run crashed: {e!r}")
        finally:
            self.testing = None
            self._wait_until = None
            self._session_finished(cancelled=self._stop or crashed)

    async def _between(self, done: int) -> None:
        """Runner hook after every target: walk rescans, then feed the next target."""
        if self._stop:
            return
        self._since_rescan += 1
        if self.session == "walk":
            every = int(self.cfg.rescan_every or 0)
            if (every and self._since_rescan >= every) or not self._queue():
                await self._rescan(f"after {self._since_rescan} target{'s' if self._since_rescan != 1 else ''}"
                                   if self._queue() else "queue empty")
        if self._stop:
            return
        nxt = self._next_target()
        if nxt is not None:
            self.run_list.append(nxt)

    async def _walk_wait(self) -> bool:
        """Queue empty: rescan every walk_idle_s until something is queued (True) or stop (False)."""
        goat = self.query_one(GoatWidget)
        while not self._stop:
            goat.set_state("idle", message="walking… waiting for new APs")
            self._wait_until = time.monotonic() + self.walk_idle_s
            self._update_progress()
            while time.monotonic() < self._wait_until:
                if self._stop:
                    return False
                if self._queue():
                    self._wait_until = None
                    return True
                await asyncio.sleep(0.2)
            self._wait_until = None
            await self._rescan("walking")
            if self._queue():
                return True
        return False

    def _on_runner_event(self, ev: RunnerEvent) -> None:
        # bookkeeping synchronously (the runner's between-targets hook relies on it) …
        if isinstance(ev, TargetStarted):
            self.testing = ev.result.target.bssid
        elif isinstance(ev, TargetFinished):
            b = ev.result.target.bssid
            if self.testing == b:
                self.testing = None
            if not _cancelled(ev.result):
                # an AP interrupted by x/quit is not "tested": it keeps its previous verdict (if
                # any), runs again in the next session and doesn't use up its SSID (nearest mode)
                self.tested[b] = ev.result
                self.rows.setdefault(b, ev.result.target)
                self.checked.add(b)
                self.session_done += 1
        # … the UI through the message queue
        self.post_message(RunnerMsg(ev))

    def on_runner_msg(self, msg: RunnerMsg) -> None:
        ev = msg.event
        goat = self.query_one(GoatWidget)
        pipe = self.query_one(StepPipeline)
        card = self.query_one(TargetCard)
        if isinstance(ev, TargetStarted):
            pipe.reset(self._enabled_steps())
            n = self.session_done + 1
            card.show(ev.result.target, ev.result, f"#{n}")
            goat.set_target(_goat_safe(ev.result.target))
            goat.set_state("thinking", step_label="warming up")
            self.query_one("#card").border_title = f"current target #{n}"
            self._populate_targets()
            self._update_progress()
        elif isinstance(ev, StepUpdate):
            pipe.update_step(ev.step)
            if ev.step.status == StepStatus.RUNNING:
                goat.set_state("thinking", step_label=STEP_LABELS[ev.step.step])
            card.show(ev.result.target, ev.result, card.counter)
        elif isinstance(ev, TargetFinished):
            self._target_finished(ev.result)
        elif isinstance(ev, RunFinished):
            pass            # the session (not one runner.run) decides when we're done
        elif isinstance(ev, LogLine):
            self.log_line(ev.level, ev.message)

    def _target_finished(self, r: APTestResult) -> None:
        goat = self.query_one(GoatWidget)
        pipe = self.query_one(StepPipeline)
        for s in r.steps.values():
            pipe.steps[s.step] = s
        pipe.refresh(layout=True)
        self.query_one(TargetCard).show(r.target, r)
        if _cancelled(r):
            self.log_line("warn", f"{clean_text(r.target.label)}: test cancelled (not recorded)")
            goat.set_state("idle", message="stopped")
            self._populate_targets()
            self._update_progress()
            return
        self.results.append(r)
        # export
        if self.exporter is not None:
            try:
                exporter_write(self.exporter, r)
            except Exception as e:  # noqa: BLE001
                self.log_line("error", f"export failed: {e!r}")
        # results table
        rt = self.query_one("#results", DataTable)
        t = r.target
        when = (r.finished or r.started).astimezone().strftime("%H:%M:%S")
        cells = [
            Text(when, style="#9e9e9e"),
            verdict_badge(r.verdict),
            Text(clean_text(t.ssid) or "<hidden>", style="#e0e0e0"),
            Text(clean_text(t.label), style="bold"),
        ]
        for sid in STEP_ORDER:
            s = r.steps.get(sid)
            cells.append(status_icon(s.status if s else None))
        cells += [
            Text(clean_text(r.failure_reason or ""), style="#ff8a80"),
            band_text(t.band),
            Text(str(t.channel), justify="right"),
            signal_bars(t.signal_dbm, with_value=True),
            Text(clean_text(t.vendor) or "?", style="#ff80ab"),
            Text(clean_text(r.location) or "—", style="#69f0ae" if r.location else "#616161"),
        ]
        rt.add_row(*cells, key=f"{len(self.results)}:{t.bssid}")
        rt.move_cursor(row=rt.row_count - 1)
        # stats + targets + progress + sparkline
        self._update_stats()
        self._populate_targets()
        self._update_progress()
        self.query_one("#spark", Sparkline).data = [max(0.0, 100 + x.target.signal_dbm) for x in self.results]
        self.query_one(TabbedContent).get_tab("tab-results").label = f"Results ({len(self.results)})"
        # the goat reacts
        if r.verdict == Verdict.GOOD:
            goat.set_state("pass")
        elif r.verdict == Verdict.WARN:
            goat.set_state("warn")
        elif r.verdict == Verdict.BAD:
            fail = next((s for sid, s in sorted(r.steps.items(), key=lambda kv: STEP_ORDER.index(kv[0]))
                         if s.status == StepStatus.FAIL), None)
            goat.set_state("fail", step_label=cell_safe(r.failure_reason or ""),
                           fail_step=fail.step.value if fail else None, detail=fail.detail if fail else "")
        else:
            goat.set_state("idle", message=f"skipped {cell_safe(t.label)}")

    def progress_text(self) -> str:
        """tested N · queued M · seen K · next rescan."""
        queued = len(self._queued_now())
        parts = [f"tested {len(self.tested)}", f"queued {queued}", f"seen {len(self.rows)}"]
        if not self.running:
            ready = len(self._queue())
            if ready:
                parts.insert(2, f"ready {ready}")
        if self.missing:
            parts.append(f"not visible {len(self.missing)}")
        if self.filtered:
            parts.append(f"filtered {len(self.filtered)}")
        if self.running and self._stop:
            parts.append("stopping…")
        elif self.running and self.session == "walk":
            if self.scanning:
                parts.append("rescanning…")
            elif self._wait_until is not None:
                parts.append(f"walking… rescan in {max(0, int(self._wait_until - time.monotonic() + 0.99))}s")
                if self.nearest and self._all_ssids_tested():
                    parts.append("every SSID tested (o: other APs, t: retest)")
            elif self.cfg.rescan_every:
                left = max(1, int(self.cfg.rescan_every) - self._since_rescan)
                parts.append(f"rescan in {left} target{'s' if left != 1 else ''}")
        elif self.running:
            parts.append("single pass")
        return " · ".join(parts)

    def _all_ssids_tested(self) -> bool:
        """Nearest mode: every CSV SSID on the air already has its test(s): one test per SSID is
        the contract, so the walk only waits for x (or o / t)."""
        ssids = set(dict.fromkeys(n.ssid for n in self.cfg.networks)) - set(self.missing) - set(self.filtered)
        done = {r.target.ssid for r in self.tested.values()}
        return bool(ssids) and ssids <= done and not self._candidates()

    def _update_progress(self) -> None:
        try:
            label = self.query_one("#progress-label", Label)
            pb = self.query_one("#progress", ProgressBar)
        except Exception:  # noqa: BLE001
            return
        label.update(self.progress_text())
        total = self.session_done + len(self._queued_now()) + (1 if self.testing else 0)
        pb.update(total=max(1, total), progress=self.session_done if total else 0)

    def _update_stats(self) -> None:
        counts = {v: 0 for v in Verdict}
        for r in self.tested.values():      # latest result per AP, like "tested N" and the summary
            counts[r.verdict] += 1
        self.query_one("#tile-good", StatTile).count = counts[Verdict.GOOD]
        self.query_one("#tile-warn", StatTile).count = counts[Verdict.WARN]
        self.query_one("#tile-bad", StatTile).count = counts[Verdict.BAD]
        self.query_one("#tile-skip", StatTile).count = counts[Verdict.SKIPPED]

    def _session_finished(self, cancelled: bool) -> None:
        was = self.session
        self.running = False
        self.session = None
        self.testing = None
        self._wait_until = None
        self.forced.clear()             # ended / stopped: requeued rows go back to their verdict
        good = sum(1 for r in self.tested.values() if r.verdict == Verdict.GOOD)
        warn = sum(1 for r in self.tested.values() if r.verdict == Verdict.WARN)
        bad = sum(1 for r in self.tested.values() if r.verdict == Verdict.BAD)
        summary = f"{good} GOOD · {warn} GOOD* · {bad} BAD" + (" (stopped)" if cancelled else "")
        self.log_line("info", f"{'walk' if was == 'walk' else 'run'} finished: {summary}")
        try:
            self.query_one(GoatWidget).set_state("done", message=summary)
            self.notify(summary, title="Walk stopped" if was == "walk" else "Run finished",
                        severity="warning" if bad else "information")
            self._populate_targets()
            self._update_progress()
            self._update_topbar()
        except Exception:  # noqa: BLE001  (app shutting down)
            pass

    def action_skip(self) -> None:
        if self.runner and self.testing:
            self.runner.skip_current()
            self.log_line("warn", "skipping current AP…")

    def _stop_session(self) -> bool:
        """Stop everything in flight: the current target (the runner tears down), the queue, the
        idle-rescan wait and any scan. True if a session was running."""
        was = self.running
        if was:
            self._stop = True
            if self.runner:
                self.runner.cancel()
            self.forced.clear()
            self._wait_until = None
        t = self._scan_task
        if t is not None and not t.done():
            self._scan_abort = True
            t.cancel()
        return was

    def action_cancel_run(self) -> None:
        if self._stop_session():
            if self._stop_requested_gen != self._session_gen:
                self._stop_requested_gen = self._session_gen
                self.log_line("warn", "stopping (aborting current step, then teardown)…")
                self.notify("Stopping…", severity="warning")
                gen = self._session_gen
                self.set_timer(STOP_GRACE_S, lambda: self._force_stop(gen))
            self._populate_targets()
            self._update_progress()
            self._update_topbar()

    def _track_teardown(self) -> None:
        """Count backend.teardown() calls in flight so the watchdog / quit grace never cancel the
        worker while the runner is mid-teardown (the cancel would abort it half way). The runner
        bounds teardown itself (TEARDOWN_TIMEOUT_S)."""
        orig = self.backend.teardown
        if getattr(orig, "_goatfi_tracked", False):
            return

        async def teardown(*a, **kw):
            self._tearing_down += 1
            try:
                return await orig(*a, **kw)
            finally:
                self._tearing_down -= 1
        teardown._goatfi_tracked = True     # type: ignore[attr-defined]
        self.backend.teardown = teardown    # type: ignore[method-assign]

    def _force_stop(self, gen: int) -> None:
        """Watchdog: the session ignored the cooperative stop (a backend call that doesn't honor
        cancellation): cancel its worker, but never while the runner is tearing down (re-check
        shortly instead) and never twice."""
        w = self._session_worker
        if gen == self._session_gen and self.running and w is not None and not w.is_finished:
            if self._tearing_down:
                self.set_timer(1.0, lambda: self._force_stop(gen))
                return
            if id(w) in self._cancelled_workers:
                return
            self._cancelled_workers.add(id(w))
            self.log_line("warn", "stop: forcing the session down")
            w.cancel()

    # ── misc actions ────────────────────────────────────────────────────
    def action_location(self) -> None:
        def done(value: Optional[str]) -> None:
            if value is None:
                return
            self.cfg.location = value
            self.log_line("info", f"location set: {value or '(none)'}")
            self._update_topbar()
        self.push_screen(LocationScreen(self.cfg.location), done)

    def action_export_info(self) -> None:
        paths = exporter_paths(self.exporter) if self.exporter is not None else []
        out = str(Path(self.cfg.output_dir).resolve())
        msg = "export: " + (", ".join(paths) if paths else out)
        self.log_line("info", msg)
        self.notify(msg, title="Export", timeout=8)

    async def action_quit_app(self) -> None:
        if self._quitting:
            return
        if self.running:
            if any(isinstance(sc, ConfirmScreen) for sc in self.screen_stack):
                return          # already asking
            def answer(yes: Optional[bool]) -> None:
                if yes:
                    self.run_worker(self._shutdown(), group="shutdown")
            self.push_screen(ConfirmScreen("A run is in progress. Stop it and quit?"), answer)
            return
        await self._shutdown()

    async def action_quit(self) -> None:       # Textual's own quit (command palette)
        await self.action_quit_app()

    async def action_help_quit(self) -> None:
        await self.action_quit_app()

    async def _shutdown(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._stop = True
        self._stop_session()
        # let the session tear the current target down, then force it: backend.close() must
        # never run concurrently with the runner's own teardown
        await self._finish_worker(self._session_worker, STOP_GRACE_S)
        # startup still running (interface picker / takeover / preflight / wizard): let a takeover
        # in progress finish so its undo steps are recorded, then cancel the rest
        me = active_worker.get(None)
        for w in list(self.workers):
            if w.group == "startup" and w is not me and not w.is_finished:
                end = time.monotonic() + 30
                while self._taking_over and not w.is_finished and time.monotonic() < end:
                    await asyncio.sleep(0.05)
                await self._finish_worker(w, 0)
        await self.close_backend()
        self.exit()

    async def _finish_worker(self, w, grace: float) -> None:
        """Wait up to grace s for worker w, then cancel it and wait (bounded) for it to unwind.
        A teardown in flight is waited out (bounded by the runner's TEARDOWN_TIMEOUT_S) rather
        than cancelled, and a worker the watchdog already cancelled is not cancelled again."""
        if w is None:
            return
        for g, cancel in ((grace, True), (5.0, False)):
            end = time.monotonic() + g
            hard = time.monotonic() + g + 30.0
            while not w.is_finished and (time.monotonic() < end
                                         or (cancel and self._tearing_down and time.monotonic() < hard)):
                await asyncio.sleep(0.05)
            if w.is_finished or not cancel:
                return
            if id(w) not in self._cancelled_workers:
                self._cancelled_workers.add(id(w))
                w.cancel()

    async def close_backend(self) -> None:
        """close() + release(), once. Concurrent callers wait for the same run; self.closed only
        turns True when it is complete (__main__ closes the backend itself otherwise)."""
        if self._close_task is None:
            self._close_task = asyncio.ensure_future(self._close_backend_once())
        await asyncio.shield(self._close_task)

    async def _close_backend_once(self) -> None:
        try:
            if self.iface_ready:     # never touch an interface we didn't take over
                await asyncio.wait_for(self.backend.close(), timeout=15)
        except Exception as e:  # noqa: BLE001
            self.log_line("error", f"backend close failed: {e!r}")
        try:      # give the interface back (NetworkManager / iwd) — always, even if close failed
            for ln in await asyncio.wait_for(self.backend.release(), timeout=30):
                self.log_line("info", f"release: {ln}")
        except Exception as e:  # noqa: BLE001
            self.log_line("error", f"release failed: {e!r}")
        exp = self.exporter
        if exp is not None and callable(getattr(exp, "close", None)):
            try:
                exp.close()
            except Exception:
                pass
        self.closed = True
