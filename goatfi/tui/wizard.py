"""Setup wizard: shown when GoatFi starts without networks configured (or with --wizard).

1. SSID picker      scan, aggregate visible SSIDs, pick one (or several)
2. Vendor / OUI     per vendor + per OUI selection, live target counter
3. PSK + location   masked inputs with validation, ctrl+t show/hide
4. Summary          start the run, optionally save goatfi.yaml (0600, PSK opt-in)

The pure helpers at the top are shared with the plain-terminal flow (`prompt_wizard`)
used by --headless.
"""
from __future__ import annotations

import csv
import dataclasses
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml
from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import (
    Button, Checkbox, ContentSwitcher, DataTable, Footer, Input, Label, Static,
)

from goatfi.backend.select import (
    SSIDSummary, group_aps, missing_ssids, nearest_per_ssid, oui_of, ouis_present, select_targets,
    ssids_present,
)
from goatfi.config import Config, load_creds_csv
from goatfi.models import Credential, ScanResult
from goatfi.tui.goat import GoatWidget, app_theme, brand_style, creature, retitle
from goatfi.tui.widgets import band_text, signal_bars

STEPS = ["SSID", "Vendors / OUIs", "PSK", "Start"]
DEFAULT_SAVE_PATH = "goatfi.yaml"


# ── pure helpers ───────────────────────────────────────────────────────────
@dataclass
class WizardResult:
    networks: list[Credential]
    vendors: list[str]
    ouis: list[str]
    location: str
    scan: list[ScanResult] = field(default_factory=list)
    save_path: Optional[str] = None
    include_psk: bool = False
    mode: Optional[str] = None           # "nearest" when the networks came from a CSV
    creds_csv: Optional[str] = None


def _is_hex64(s: str) -> bool:
    return len(s) == 64 and all(c in "0123456789abcdefABCDEF" for c in s)


def psk_error(psk: str, summary: Optional[SSIDSummary]) -> Optional[str]:
    """None if the PSK is acceptable for this SSID, else a short reason."""
    if summary is not None and summary.open:
        return None
    if not psk:
        return "PSK required"
    if summary is not None and summary.sae_only:
        return None                      # SAE passwords may be any length
    if _is_hex64(psk):
        return None
    if len(psk) < 8:
        return f"WPA2 PSK needs 8–63 characters (got {len(psk)})"
    if len(psk) > 63:
        return f"WPA2 PSK needs 8–63 characters or 64 hex digits (got {len(psk)})"
    if any(not (32 <= ord(c) <= 126) for c in psk):
        return "WPA2 PSK must be printable ASCII"
    return None


def all_pairs(oui_map: dict[str, list[tuple[str, int, bool]]]) -> set[tuple[str, str]]:
    return {(v, o) for v, lst in oui_map.items() for o, _, _ in lst}


def filter_from_selection(oui_map: dict[str, list[tuple[str, int, bool]]],
                          selected: set[tuple[str, str]]) -> tuple[list[str], list[str]]:
    """(cfg.vendors, cfg.ouis) that reproduce `selected` exactly.

    Fully selected vendors are kept by name (readable YAML, catches new OUIs of that vendor)
    unless the name would also substring-match a vendor that is not fully selected
    ("Cisco" vs "Cisco Meraki"); then its OUIs are listed instead.
    """
    everything = all_pairs(oui_map)
    if not selected or selected >= everything:
        return [], []
    full = {v for v, lst in oui_map.items() if all((v, o) in selected for o, _, _ in lst)}
    vendors, ouis = [], []
    for v, lst in oui_map.items():
        mine = [o for o, _, _ in lst if (v, o) in selected]
        if not mine:
            continue
        clash = any(v.lower() in w.lower() and w not in full for w in oui_map if w != v)
        if v in full and not clash:
            vendors.append(v)
        else:
            ouis.extend(mine)
    return vendors, sorted(set(ouis))


def preselect(oui_map: dict[str, list[tuple[str, int, bool]]], cfg: Config) -> set[tuple[str, str]]:
    """Initial selection: everything, or what cfg.vendors/cfg.ouis already pick."""
    pairs = all_pairs(oui_map)
    if not cfg.vendors and not cfg.ouis:
        return pairs
    ouis = {o.lower() for o in cfg.ouis}
    return {(v, o) for v, o in pairs if (cfg.vendors and _vendor_ok_name(v, cfg.vendors)) or o in ouis}


def _vendor_ok_name(vendor: str, wanted: list[str]) -> bool:
    v = vendor.lower()
    return any(w.strip().lower() in v for w in wanted if w.strip())


def preview_cfg(cfg: Config, ssids: list[str], vendors: list[str], ouis: list[str]) -> Config:
    nets = [Credential(s, "x") for s in ssids]
    return dataclasses.replace(cfg, networks=nets, vendors=vendors, ouis=ouis)


def count_targets(scan: list[ScanResult], cfg: Config, ssids: list[str],
                  selected: set[tuple[str, str]], oui_map) -> int:
    if not selected or not ssids:
        return 0
    vendors, ouis = filter_from_selection(oui_map, selected)
    return len(select_targets(scan, preview_cfg(cfg, ssids, vendors, ouis)))


def apply_result(cfg: Config, res: WizardResult) -> None:
    cfg.networks = list(res.networks)
    cfg.vendors = list(res.vendors)
    cfg.ouis = list(res.ouis)
    cfg.location = res.location
    if res.mode:
        cfg.mode = res.mode
    if res.creds_csv:
        cfg.creds_csv = res.creds_csv
    elif cfg.creds_csv:
        # manual pick on a config that had a CSV: the picked networks win, not the old CSV
        cfg.creds_csv = None
        if not res.mode:
            cfg.mode = "survey"


def csv_cfg(cfg: Config, creds: list[Credential]) -> Config:
    """Config as nearest mode will see it: networks from the CSV."""
    return dataclasses.replace(cfg, networks=list(creds), mode="nearest")


def config_yaml(cfg: Config, include_psk: bool) -> str:
    nets = []
    csv_path = getattr(cfg, "creds_csv", None)
    for c in ([] if csv_path else cfg.networks):      # CSV mode: the PSKs live in the CSV
        if c.psk is None:
            nets.append({"ssid": c.ssid, "psk": None})          # open network
        elif include_psk:
            nets.append({"ssid": c.ssid, "psk": c.psk})
        else:
            nets.append({"ssid": c.ssid})                       # GoatFi asks at startup
    data = {
        "iface": cfg.iface,
        "networks": nets,
        "vendors": list(cfg.vendors),
        "ouis": list(cfg.ouis),
        "bands": [str(b) for b in cfg.bands],
        "min_signal_dbm": cfg.min_signal_dbm,
        "one_per_ap_band": cfg.one_per_ap_band,
        "gateway_ping_fail_is_warn": cfg.gateway_ping_fail_is_warn,
        "internet_ping_target": cfg.internet_ping_target,
        "dns_server": cfg.dns_server,
        "dns_name": cfg.dns_name,
        "test_dhcp_dns": cfg.test_dhcp_dns,
        "dhcp_dns_fail_is_warn": cfg.dhcp_dns_fail_is_warn,
        "http_url": cfg.http_url,
        "test_http": cfg.test_http,
        "ping_count": cfg.ping_count,
        "ping_interval_s": cfg.ping_interval_s,
        "ping_wait_s": cfg.ping_wait_s,
        "test_portal": cfg.test_portal,
        "portal_auto_accept": cfg.portal_auto_accept,
        "portal_login_is_warn": cfg.portal_login_is_warn,
        "retries": cfg.retries,
        "randomize_mac": cfg.randomize_mac,
        "location": cfg.location,
        "mode": getattr(cfg, "mode", "survey"),
        "rescan_every": getattr(cfg, "rescan_every", 3),
        "output_dir": cfg.output_dir,
        "dhcp_client": cfg.dhcp_client,
        "timeouts": dataclasses.asdict(cfg.timeouts),
    }
    if csv_path:
        data["creds_csv"] = str(Path(csv_path).expanduser().resolve())
    head = ("# GoatFi config written by the setup wizard.\n"
            "# Run: sudo goatfi -c goatfi.yaml   (add --wizard to change it interactively)\n")
    if not include_psk and not csv_path and any(c.psk is not None for c in cfg.networks):
        head += "# PSKs were not saved: networks without a 'psk' key are asked for at startup.\n"
    return head + yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


_WIZARD_HEADER = b"# GoatFi config written by the setup wizard."


def _fchown_to_invoker(fd: int) -> None:
    sudo_uid, sudo_gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if sudo_uid and hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            os.fchown(fd, int(sudo_uid), int(sudo_gid or -1))
        except (OSError, ValueError):
            pass


def save_config(cfg: Config, path: str, include_psk: bool) -> Path:
    """Write the config with 0600 perms (chowned back to the sudo user when run via sudo)."""
    p = Path(path).expanduser()
    text = config_yaml(cfg, include_psk)
    if p.is_file():                      # keep the hand-written file (comments, unknown keys) as .bak
        bak = p.with_name(p.name + ".bak")
        try:
            prev = p.read_bytes()
            if not prev.startswith(_WIZARD_HEADER):   # don't clobber the original with our own output
                bfd = os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                try:
                    os.fchmod(bfd, 0o600)
                    _fchown_to_invoker(bfd)
                    os.write(bfd, prev)
                finally:
                    os.close(bfd)
        except OSError:
            pass
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        _fchown_to_invoker(fd)
        os.write(fd, text.encode())
    finally:
        os.close(fd)
    return p


def security_text(s: SSIDSummary) -> Text:
    if s.enterprise:
        return Text("802.1X  (needs EAP creds: not testable)", style="#757575")
    col = {"OPEN": "#ff5252", "WPA3-SAE": "#69f0ae", "WPA2/WPA3": "#b2ff59"}
    t = Text()
    for i, sec in enumerate(s.securities):
        if i:
            t.append("/", style="#616161")
        t.append(sec.value, style=col.get(sec.value, "#ffab40"))
    return t


# ── the Textual screen ─────────────────────────────────────────────────────
class StepScroll(VerticalScroll):
    """A wizard step that scrolls but is not itself a tab stop (its fields are)."""

    can_focus = False


class WizardScreen(Screen[Optional[WizardResult]]):
    """Four-step setup. Dismisses with a WizardResult (start run) or None (quit)."""

    AUTO_FOCUS = "#wiz-ssids"

    BINDINGS = [
        Binding("r", "rescan", "Rescan"),
        Binding("c", "load_csv", "Load CSV…"),
        Binding("space", "toggle", "Toggle", show=True),
        Binding("a", "select_all", "All"),
        Binding("n", "select_none", "None"),
        Binding("ctrl+t", "toggle_psk", "Show/hide PSK", priority=True),
        Binding("escape", "back", "Back"),
        Binding("ctrl+n", "next", "Next", show=False),
    ]

    def __init__(self, cfg: Config, backend, save_path: str = DEFAULT_SAVE_PATH) -> None:
        super().__init__()
        self.cfg = cfg
        self.backend = backend
        self.save_path = save_path
        self.step = 0
        self.scan: list[ScanResult] = []
        self.summaries: list[SSIDSummary] = []
        self.picked_ssids: list[str] = [c.ssid for c in cfg.networks]
        self.oui_map: dict[str, list[tuple[str, int, bool]]] = {}
        self.selected: set[tuple[str, str]] = set()
        self._oui_ssids: Optional[tuple[str, ...]] = None
        self.scanning = False
        self._ssid_prompt = False         # the SSID step shows its prompt (re-worded on D / S / G)
        self.psk_visible = False
        self._psk_inputs: dict[str, Input] = {}
        self._psk_errs: dict[str, Static] = {}
        self._psk_built_for: Optional[tuple[str, ...]] = None
        self.csv_path: Optional[str] = getattr(cfg, "creds_csv", None)
        self.csv_creds: Optional[list[Credential]] = None     # set: nearest mode, skip steps 2+3

    # layout
    def compose(self) -> ComposeResult:
        yield Static(id="wiz-topbar")
        with Horizontal(id="wiz-body"):
            with Vertical(id="wiz-main"):
                with ContentSwitcher(initial="wiz-step-0", id="wiz-steps"):
                    with Vertical(id="wiz-step-0", classes="wiz-step"):
                        yield Static(id="wiz-ssid-help", classes="wiz-help")
                        with Horizontal(id="wiz-csv-row"):
                            yield Input(value=self.csv_path or "", id="wiz-csv-path",
                                        placeholder="creds.csv  (two columns: ssid,psk)")
                            yield Button("Load", id="wiz-csv-load", variant="primary")
                        yield DataTable(id="wiz-ssids", cursor_type="row", zebra_stripes=True)
                    with Vertical(id="wiz-step-1", classes="wiz-step"):
                        yield Static(id="wiz-oui-help", classes="wiz-help")
                        yield DataTable(id="wiz-ouis", cursor_type="row", zebra_stripes=True)
                    with StepScroll(id="wiz-step-2", classes="wiz-step"):
                        yield Static("Enter the pre-shared key for each network. "
                                     "[b]ctrl+t[/b] shows/hides what you type.", classes="wiz-help")
                        yield Vertical(id="wiz-psk-list")
                        yield Label("📍 Location (recorded with each result, can change later with l)",
                                    classes="wiz-field-label")
                        yield Input(value=self.cfg.location, placeholder="e.g. Hall B / Floor 2",
                                    id="wiz-location")
                    with StepScroll(id="wiz-step-3", classes="wiz-step"):
                        yield Static(id="wiz-summary")
                        yield Input(value=self.cfg.location, placeholder="📍 location, e.g. Hall B / Floor 2",
                                    id="wiz-sum-location")
                        yield Checkbox(self._save_label(), value=False, id="wiz-save")
                        yield Checkbox("include PSK in file (otherwise GoatFi asks for it at startup)",
                                       value=False, id="wiz-save-psk", disabled=True)
                with Horizontal(id="wiz-buttons"):
                    yield Button("‹ Back", id="wiz-back")
                    yield Button("Load CSV…", id="wiz-csv")
                    yield Static(id="wiz-counter")
                    yield Button("Next ›", id="wiz-next", variant="primary")
            with Vertical(id="wiz-side"):
                yield GoatWidget(id="wiz-goat")
                yield Static(id="wiz-steplist")
        yield Footer()

    def on_mount(self) -> None:
        goat = self.query_one("#wiz-goat", GoatWidget)
        goat.quip_bucket = "setup"
        goat.border_title = retitle("🐐 setup", app_theme(self))
        self.query_one("#wiz-main").border_title = "setup wizard"
        st = self.query_one("#wiz-ssids", DataTable)
        for label, key in (("✓", "chk"), ("SSID", "ssid"), ("APs", "aps"), ("BSSIDs", "bssids"),
                           ("Bands", "bands"), ("Best signal", "sig"), ("Security", "sec"),
                           ("Vendors", "vendors")):
            st.add_column(label, key=key)
        ot = self.query_one("#wiz-ouis", DataTable)
        for label, key in (("✓", "chk"), ("Vendor / OUI", "name"), ("APs", "aps"),
                           ("BSSIDs", "bssids"), ("", "note")):
            ot.add_column(label, key=key)
        self._show_step(0)
        self.action_rescan()

    # chrome
    def _save_label(self) -> str:
        p = Path(self.save_path)
        return f"Save as {p}" + ("  (overwrites the existing file)" if p.exists() else "")

    def _update_chrome(self) -> None:
        t = Text()
        theme = app_theme(self)
        t.append(f" {creature(theme).emoji} GoatFi setup ", style=brand_style(theme))
        t.append(f"  step {self.step + 1}/{len(STEPS)}  ", style="#9e9e9e")
        t.append(STEPS[self.step], style="bold #40c4ff")
        t.append(f"   iface {self.backend.iface}", style="#757575")
        self.query_one("#wiz-topbar", Static).update(t)
        sl = Text()
        for i, name in enumerate(STEPS):
            if self.csv_creds is not None and i in (1, 2):
                sl.append(f" – {name} (from CSV)\n", style="#616161")
            elif i < self.step:
                sl.append(f" ✓ {name}\n", style="#00e676")
            elif i == self.step:
                sl.append(f" ▶ {name}\n", style="bold #ffd54f")
            else:
                sl.append(f" · {name}\n", style="#616161")
        sl.append("\n space toggle · enter next\n tab next field · c load CSV\n esc back · q quit",
                  style="#757575")
        self.query_one("#wiz-steplist", Static).update(sl)
        self.query_one("#wiz-back", Button).disabled = self.step == 0
        self.query_one("#wiz-csv", Button).display = self.step == 0
        nxt = self.query_one("#wiz-next", Button)
        nxt.label = "Start run ▶" if self.step == 3 else "Next ›"
        nxt.variant = "success" if self.step == 3 else "primary"
        self._update_counter()

    def _update_counter(self) -> None:
        c = self.query_one("#wiz-counter", Static)
        if self.csv_creds is not None and self.step == 3:
            n = len(self._csv_targets())
            c.update(Text.assemble((f" {n} ", "bold #000000 on #00e676" if n else "bold #ffffff on #d50000"),
                                   (" APs will be tested (nearest per SSID)", "#e0e0e0")))
            return
        if self.step == 0:
            n = len(self.picked_ssids)
            c.update(Text(f"{n} SSID{'s' if n != 1 else ''} selected" if n else
                          "enter picks the highlighted SSID", style="#9e9e9e"))
            return
        n = count_targets(self.scan, self.cfg, self.picked_ssids, self.selected, self.oui_map)
        what = "one per AP per band" if self.cfg.one_per_ap_band else "every BSSID"
        c.update(Text.assemble((f" {n} ", "bold #000000 on #00e676" if n else "bold #ffffff on #d50000"),
                               (f" radios will be tested ({what})", "#e0e0e0")))

    def _show_step(self, step: int) -> None:
        self.step = step
        self.query_one("#wiz-steps", ContentSwitcher).current = f"wiz-step-{step}"
        if step == 0:
            self.query_one("#wiz-ssids").focus()
        elif step == 1:
            self._build_ouis()
            self.query_one("#wiz-ouis").focus()
        elif step == 2:
            self._build_psks()
        elif step == 3:
            self._build_summary()
            if self.csv_creds is not None:
                self.query_one("#wiz-sum-location").focus()
            else:
                self.query_one("#wiz-next").focus()
        if not self.scanning:
            msg = ["pick a network", "pick the herd", "password time", "ready to graze?"][step]
            if step == 0 and self.summaries:
                msg = f"found {len(self.summaries)} SSIDs"
            self.query_one("#wiz-goat", GoatWidget).set_state("idle", message=msg)
        self._update_chrome()

    # ── step 1: SSIDs ───────────────────────────────────────────────────
    def action_rescan(self) -> None:
        if self.step != 0 or self.scanning:
            return
        self._do_scan()

    @work(exclusive=True, group="wizard-scan")
    async def _do_scan(self) -> None:
        table = self.query_one("#wiz-ssids", DataTable)
        goat = self.query_one("#wiz-goat", GoatWidget)
        help_ = self.query_one("#wiz-ssid-help", Static)
        self.scanning = True
        self._ssid_prompt = False
        table.loading = True
        goat.set_state("scanning")
        help_.update(Text("⠿ scanning the airwaves… (a full scan takes a few seconds)", style="#40c4ff"))
        try:
            scan = await self.backend.scan()
        except Exception as e:  # noqa: BLE001
            help_.update(Text(f"✗ scan failed: {e}   — press r to retry", style="bold #ff5252"))
            goat.set_state("idle", message="scan failed")
            return
        finally:
            self.scanning = False
            table.loading = False
        self.scan = scan
        self.summaries = ssids_present(scan)
        visible = {s.ssid for s in self.summaries}
        self.picked_ssids = [s for s in self.picked_ssids if s in visible]
        self._fill_ssids()
        self._show_ssid_prompt()
        goat.set_state("idle", message=f"found {len(self.summaries)} SSIDs")
        self._update_counter()

    def _show_ssid_prompt(self) -> None:
        self._ssid_prompt = True
        self.query_one("#wiz-ssid-help", Static).update(Text.assemble(
            (f"Which network should the {creature(app_theme(self)).name} test? ", "bold"),
            ("space", "bold #ffd54f"), " toggles (several are fine), ",
            ("enter", "bold #ffd54f"), " continues, ", ("r", "bold #ffd54f"), " rescans, ",
            ("c", "bold #ffd54f"), " loads an ssid,psk CSV (nearest AP per SSID).  ",
            (f"{len(self.scan)} BSSIDs, {len(self.summaries)} SSIDs; hidden SSIDs are not listed.", "#757575")))

    def apply_creature(self, theme: str) -> None:
        """D / S / G pressed: re-word the chrome (the GoatWidget swaps itself)."""
        self._update_chrome()
        if self._ssid_prompt:
            self._show_ssid_prompt()

    def _fill_ssids(self) -> None:
        table = self.query_one("#wiz-ssids", DataTable)
        table.clear()
        for s in self.summaries:
            dim = s.enterprise
            chk = Text("☑", style="bold #00e676") if s.ssid in self.picked_ssids else \
                Text("☐", style="#424242" if dim else "#9e9e9e")
            bands = Text()
            for i, b in enumerate(s.bands):
                if i:
                    bands.append(" ")
                bands.append_text(band_text(b) if not dim else Text(f"{b}G", style="#616161"))
            vendors = ", ".join(s.vendors[:4]) + (f" +{len(s.vendors) - 4}" if len(s.vendors) > 4 else "")
            table.add_row(
                chk,
                Text(s.ssid, style="#616161" if dim else "bold #ffffff"),
                Text(str(s.n_aps), justify="right", style="#616161" if dim else "bold #69f0ae"),
                Text(str(s.n_bssids), justify="right", style="#616161" if dim else ""),
                bands,
                signal_bars(s.best_signal_dbm) if not dim else Text(f"{s.best_signal_dbm:.0f}", style="#616161"),
                security_text(s),
                Text(vendors, style="#616161" if dim else "#ff80ab"),
                key=s.ssid,
            )

    def _summary(self, ssid: str) -> Optional[SSIDSummary]:
        return next((s for s in self.summaries if s.ssid == ssid), None)

    def _toggle_ssid(self) -> None:
        table = self.query_one("#wiz-ssids", DataTable)
        if not table.row_count:
            return
        ssid = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        s = self._summary(ssid)
        if s is None:
            return
        if s.enterprise:
            self.notify(f"'{ssid}' is 802.1X (WPA-Enterprise): it needs EAP credentials, "
                        "so GoatFi can't test it with a PSK.", severity="warning")
            return
        if ssid in self.picked_ssids:
            self.picked_ssids.remove(ssid)
        else:
            self.picked_ssids.append(ssid)
        self._fill_ssids()
        table.move_cursor(row=table.get_row_index(ssid))
        self._update_counter()

    @on(DataTable.RowHighlighted, "#wiz-ssids")
    def _ssid_highlighted(self, ev: DataTable.RowHighlighted) -> None:
        ssid = ev.row_key.value if ev.row_key else None
        radios = [r for r in self.scan if r.ssid == ssid]
        if radios:
            self.query_one("#wiz-goat", GoatWidget).set_target(max(radios, key=lambda r: r.signal_dbm))

    @on(DataTable.RowSelected, "#wiz-ssids")
    def _ssid_enter(self, ev: DataTable.RowSelected) -> None:
        self.action_next()

    def _leave_ssids(self) -> bool:
        if self.scanning:
            self.notify("Still scanning…", severity="warning")
            return False
        if not self.picked_ssids:
            table = self.query_one("#wiz-ssids", DataTable)
            if not table.row_count:
                self.notify("Nothing found yet. Press r to rescan.", severity="warning")
                return False
            ssid = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
            s = self._summary(ssid)
            if s is None or s.enterprise:
                self.notify("Pick a PSK or open network (802.1X can't be tested).", severity="warning")
                return False
            self.picked_ssids = [ssid]
            self._fill_ssids()
        return True

    # ── step 2: vendors / OUIs ──────────────────────────────────────────
    def _build_ouis(self) -> None:
        key = tuple(sorted(self.picked_ssids))
        if key != self._oui_ssids:
            self.oui_map = ouis_present(self.scan, self.picked_ssids)
            self.selected = preselect(self.oui_map, self.cfg) or all_pairs(self.oui_map)
            self._oui_ssids = key
        self.query_one("#wiz-oui-help", Static).update(Text.assemble(
            ("Which APs? ", "bold"), "Pick whole vendors or single OUIs (base-MAC prefixes) for ",
            (", ".join(self.picked_ssids), "bold #69f0ae"), ".  ",
            ("space", "bold #ffd54f"), " toggles, ", ("a", "bold #ffd54f"), " all, ",
            ("n", "bold #ffd54f"), " none, ", ("enter", "bold #ffd54f"), " continues."))
        self._fill_ouis()

    def _fill_ouis(self, keep_cursor: Optional[str] = None) -> None:
        table = self.query_one("#wiz-ouis", DataTable)
        table.clear()
        radios = [r for r in self.scan if r.ssid in self.picked_ssids]
        groups = group_aps(radios)
        aps_by_vendor: dict[str, int] = {}
        aps_by_oui: dict[tuple[str, str], int] = {}
        for g in groups:
            v = g.vendor or "Unknown"
            aps_by_vendor[v] = aps_by_vendor.get(v, 0) + 1
            o = oui_of(g.radios[0])
            aps_by_oui[(v, o)] = aps_by_oui.get((v, o), 0) + 1
        for v, lst in self.oui_map.items():
            n_sel = sum((v, o) in self.selected for o, _, _ in lst)
            if n_sel == len(lst):
                chk = Text("☑", style="bold #00e676")
            elif n_sel:
                chk = Text("◩", style="bold #ffd600")
            else:
                chk = Text("☐", style="#9e9e9e")
            table.add_row(chk, Text(v, style="bold #ff80ab" if v != "Unknown" else "bold #b0bec5"),
                          Text(str(aps_by_vendor.get(v, 0)), justify="right", style="bold"),
                          Text(str(sum(n for _, n, _ in lst)), justify="right"),
                          Text(f"{len(lst)} OUI{'s' if len(lst) != 1 else ''}", style="#757575"),
                          key=f"v|{v}")
            for i, (o, n, la) in enumerate(lst):
                on_ = (v, o) in self.selected
                branch = "└─" if i == len(lst) - 1 else "├─"
                name = Text(f"  {branch} ", style="#424242")
                name.append(o, style="#e0e0e0" if on_ else "#757575")
                note = Text("(LA) locally administered BSSIDs", style="#b388ff") if la else Text("")
                table.add_row(Text("  ☑", style="#00e676") if on_ else Text("  ☐", style="#616161"),
                              name, Text(str(aps_by_oui.get((v, o), 0)), justify="right", style="#9e9e9e"),
                              Text(str(n), justify="right", style="#9e9e9e"), note, key=f"o|{v}|{o}")
        if keep_cursor:
            try:
                table.move_cursor(row=table.get_row_index(keep_cursor))
            except Exception:  # noqa: BLE001
                pass
        self._update_counter()

    def _toggle_oui_row(self) -> None:
        table = self.query_one("#wiz-ouis", DataTable)
        if not table.row_count:
            return
        key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        parts = key.split("|")
        if parts[0] == "v":
            v = parts[1]
            mine = {(v, o) for o, _, _ in self.oui_map.get(v, [])}
            if mine <= self.selected:
                self.selected -= mine
            else:
                self.selected |= mine
        else:
            pair = (parts[1], parts[2])
            self.selected ^= {pair}
        self._fill_ouis(keep_cursor=key)

    @on(DataTable.RowSelected, "#wiz-ouis")
    def _oui_enter(self, ev: DataTable.RowSelected) -> None:
        self.action_next()

    def action_select_all(self) -> None:
        if self.step == 1:
            self.selected = all_pairs(self.oui_map)
            self._fill_ouis(keep_cursor=self._cursor_key("#wiz-ouis"))

    def action_select_none(self) -> None:
        if self.step == 1:
            self.selected = set()
            self._fill_ouis(keep_cursor=self._cursor_key("#wiz-ouis"))

    def _cursor_key(self, sel: str) -> Optional[str]:
        table = self.query_one(sel, DataTable)
        if not table.row_count:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    # ── step 3: PSKs ────────────────────────────────────────────────────
    def _build_psks(self) -> None:
        if self._psk_built_for == tuple(self.picked_ssids):
            self.call_after_refresh(self._focus_first_psk)
            return
        old = {ssid: inp.value for ssid, inp in self._psk_inputs.items()}
        box = self.query_one("#wiz-psk-list", Vertical)
        box.remove_children()
        self._psk_inputs, self._psk_errs = {}, {}
        widgets = []
        for ssid in self.picked_ssids:
            s = self._summary(ssid)
            head = Text()
            head.append(f"🔑 {ssid}  ", style="bold #ffffff")
            if s is not None:
                head.append_text(security_text(s))
                if s.sae_only:
                    head.append("   (WPA3-SAE only: any length)", style="#757575")
                elif not s.open:
                    head.append("   (8–63 characters, or 64 hex digits)", style="#757575")
            widgets.append(Label(head, classes="wiz-field-label"))
            if s is not None and s.open:
                widgets.append(Static(Text("open network: no PSK needed", style="#ff8a80"),
                                      classes="wiz-open"))
                continue
            cred = self.cfg.psk_for(ssid)
            value = old.get(ssid, (cred.psk or "") if cred else "")
            inp = Input(value=value, password=not self.psk_visible, placeholder="pre-shared key",
                        classes="wiz-psk")
            err = Static("", classes="wiz-err")
            self._psk_inputs[ssid], self._psk_errs[ssid] = inp, err
            widgets += [inp, err]
        box.mount_all(widgets)
        self._psk_built_for = tuple(self.picked_ssids)
        self.call_after_refresh(self._focus_first_psk)

    def _focus_first_psk(self) -> None:
        inputs = list(self._psk_inputs.values())
        (inputs[0] if inputs else self.query_one("#wiz-location", Input)).focus()

    def _ssid_of_input(self, inp: Input) -> Optional[str]:
        return next((s for s, w in self._psk_inputs.items() if w is inp), None)

    def action_toggle_psk(self) -> None:
        self.psk_visible = not self.psk_visible
        for inp in self._psk_inputs.values():
            inp.password = not self.psk_visible
        self.notify("PSK visible" if self.psk_visible else "PSK hidden", timeout=1.5)

    @on(Input.Changed, ".wiz-psk")
    def _psk_changed(self, ev: Input.Changed) -> None:
        ssid = self._ssid_of_input(ev.input)
        if ssid is None:
            return
        err = psk_error(ev.value, self._summary(ssid))
        msg = self._psk_errs[ssid]
        msg.update(Text(f"✗ {err}", style="#ff5252") if err and ev.value else
                   Text("✓ looks good", style="#00e676") if not err else "")
        ev.input.set_class(bool(err and ev.value), "-bad")

    @on(Input.Submitted)
    def _input_submitted(self, ev: Input.Submitted) -> None:
        if ev.input.id == "wiz-csv-path":
            self._load_csv(ev.value)
            return
        if ev.input.id == "wiz-sum-location":
            self.action_next()
            return
        inputs = list(self._psk_inputs.values()) + [self.query_one("#wiz-location", Input)]
        idx = inputs.index(ev.input) if ev.input in inputs else -1
        if 0 <= idx < len(inputs) - 1:
            inputs[idx + 1].focus()
        else:
            self.action_next()

    def _collect_networks(self) -> Optional[list[Credential]]:
        nets: list[Credential] = []
        first_bad = None
        for ssid in self.picked_ssids:
            s = self._summary(ssid)
            if s is not None and s.open:
                nets.append(Credential(ssid, None))
                continue
            inp = self._psk_inputs.get(ssid)
            value = inp.value if inp is not None else ""
            err = psk_error(value, s)
            if err:
                if inp is not None:
                    self._psk_errs[ssid].update(Text(f"✗ {err}", style="#ff5252"))
                    inp.add_class("-bad")
                    first_bad = first_bad or inp
                else:
                    first_bad = first_bad or True
            nets.append(Credential(ssid, value))
        if first_bad is not None:
            if isinstance(first_bad, Input):
                first_bad.focus()
            return None
        return nets

    # ── step 4: summary ─────────────────────────────────────────────────
    def _csv_targets(self) -> list[ScanResult]:
        return nearest_per_ssid(self.scan, csv_cfg(self.cfg, self.csv_creds or []))

    def _build_csv_summary(self) -> None:
        creds = self.csv_creds or []
        ccfg = csv_cfg(self.cfg, creds)
        nearest = {r.ssid: r for r in nearest_per_ssid(self.scan, ccfg)}
        missing = set(missing_ssids(self.scan, ccfg))
        tbl = Table(header_style="bold #ffd54f", border_style="#30363d", box=None, padding=(0, 1))
        for col in ("SSID", "PSK", "Nearest AP", "Band", "Signal"):
            tbl.add_column(col, no_wrap=True)
        for c in creds:
            r = nearest.get(c.ssid)
            psk = Text("open", style="#ff8a80") if c.psk is None else Text("•" * min(len(c.psk), 8), style="#757575")
            if r is not None:
                tbl.add_row(Text(c.ssid, style="bold"), psk, Text(r.label, style="#69f0ae"),
                            band_text(r.band), signal_bars(r.signal_dbm))
            else:
                why = "not visible" if c.ssid in missing else "filtered (band / signal / vendor)"
                tbl.add_row(Text(c.ssid, style="bold"), psk, Text(why, style="italic #ff8a80"), "", "")
        head = Text("Nearest-AP mode. ", style="bold #ffd54f")
        head.append(f"{len(creds)} SSIDs from {self.csv_path}: for each one only the strongest AP is "
                    "tested; the walk keeps rescanning and picks up SSIDs that appear.\n", style="#9e9e9e")
        self.query_one("#wiz-summary", Static).update(Group(head, tbl, Text("")))
        self.query_one("#wiz-save", Checkbox).label = self._save_label()

    def _build_summary(self) -> None:
        self.query_one("#wiz-sum-location", Input).display = self.csv_creds is not None
        self.query_one("#wiz-save-psk", Checkbox).display = self.csv_creds is None
        if self.csv_creds is not None:
            self._build_csv_summary()
            return
        vendors, ouis = filter_from_selection(self.oui_map, self.selected)
        n = count_targets(self.scan, self.cfg, self.picked_ssids, self.selected, self.oui_map)
        loc = self.query_one("#wiz-location", Input).value.strip()
        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(style="#9e9e9e", justify="right")
        tbl.add_column()
        ss = Text()
        for i, ssid in enumerate(self.picked_ssids):
            if i:
                ss.append(", ")
            s = self._summary(ssid)
            ss.append(ssid, style="bold #ffffff")
            if s:
                ss.append(f" ({s.n_aps} APs, {s.security_label}", style="#757575")
                ss.append(", open)" if s.open else ", PSK set)", style="#757575")
        tbl.add_row("SSID", ss)
        if not vendors and not ouis:
            filt = Text("all vendors", style="bold #69f0ae")
        else:
            filt = Text()
            if vendors:
                filt.append("vendors ", style="#757575")
                filt.append(", ".join(vendors), style="bold #ff80ab")
            if ouis:
                filt.append("  OUIs " if vendors else "OUIs ", style="#757575")
                filt.append(", ".join(ouis), style="bold #e0e0e0")
        tbl.add_row("Filter", filt)
        tbl.add_row("Targets", Text.assemble((f" {n} ", "bold #000000 on #00e676"),
                                             (" radios (one per AP per band)" if self.cfg.one_per_ap_band
                                              else " radios (every BSSID)", "#e0e0e0")))
        bands = Text()
        for i, b in enumerate(self.cfg.bands):
            if i:
                bands.append(" ")
            bands.append_text(band_text(b))
        tbl.add_row("Bands", bands)
        tbl.add_row("Min signal", Text(f"{self.cfg.min_signal_dbm:.0f} dBm", style="#ffd600"))
        tbl.add_row("Location", Text(loc or "(none)", style="bold #69f0ae" if loc else "#757575"))
        tbl.add_row("Interface", Text(self.backend.iface, style="#80d8ff"))
        head = Text("Ready to go. ", style="bold #ffd54f")
        head.append("Start walks: tests every target, rescans as you move; results are saved as CSV + JSONL.\n",
                    style="#9e9e9e")
        self.query_one("#wiz-summary", Static).update(Group(head, tbl, Text("")))
        self.query_one("#wiz-save", Checkbox).label = self._save_label()

    @on(Checkbox.Changed, "#wiz-save")
    def _save_toggled(self, ev: Checkbox.Changed) -> None:
        psk = self.query_one("#wiz-save-psk", Checkbox)
        psk.disabled = not ev.value
        if not ev.value:
            psk.value = False

    # ── navigation ──────────────────────────────────────────────────────
    def action_toggle(self) -> None:
        if self.step == 0:
            self._toggle_ssid()
        elif self.step == 1:
            self._toggle_oui_row()

    def action_back(self) -> None:
        if self.step == 3 and self.csv_creds is not None:
            self.csv_creds = None                 # back to picking SSIDs by hand
            self.picked_ssids = []
            self._fill_ssids()
            self._show_step(0)
        elif self.step > 0:
            self._show_step(self.step - 1)

    # ── CSV (nearest mode) ──────────────────────────────────────────────
    def action_load_csv(self) -> None:
        row = self.query_one("#wiz-csv-row")
        row.add_class("-open")
        self.query_one("#wiz-csv-path", Input).focus()

    @on(Button.Pressed, "#wiz-csv")
    def _csv_pressed(self) -> None:
        self.action_load_csv()

    @on(Button.Pressed, "#wiz-csv-load")
    def _csv_load_pressed(self) -> None:
        self._load_csv(self.query_one("#wiz-csv-path", Input).value)

    def _load_csv(self, path: str) -> bool:
        path = path.strip()
        if not path:
            self.notify("Enter the path of a CSV with two columns: ssid,psk", severity="warning")
            return False
        try:
            creds = list({c.ssid: c for c in load_creds_csv(str(Path(path).expanduser()))}.values())
        except (OSError, UnicodeDecodeError, ValueError, csv.Error) as e:
            self.notify(f"Can't read {path}: {e}", severity="error")
            return False
        if not creds:
            self.notify(f"{path}: no ssid,psk rows found.", severity="warning")
            return False
        if self.scanning:
            self.notify("Still scanning…", severity="warning")
            return False
        self.csv_path = path
        self.csv_creds = creds
        self.picked_ssids = list(dict.fromkeys(c.ssid for c in creds))
        self.query_one("#wiz-csv-row").remove_class("-open")
        self.notify(f"Loaded {len(creds)} SSIDs from {path}", timeout=3)
        bad = [c.ssid for c in creds if c.psk is not None and psk_error(c.psk, self._summary(c.ssid))]
        if bad:
            self.notify(f"{len(bad)} PSK(s) in the CSV look invalid (WPA2 needs 8-63 chars): "
                        + ", ".join(bad[:5]) + ("…" if len(bad) > 5 else ""),
                        severity="warning", timeout=8)
        self._show_step(3)
        return True

    def action_next(self) -> None:
        if self.step == 0:
            if self._leave_ssids():
                self._show_step(1)
        elif self.step == 1:
            if not self.selected:
                self.notify("Select at least one vendor or OUI (a = all).", severity="warning")
                return
            if count_targets(self.scan, self.cfg, self.picked_ssids, self.selected, self.oui_map) == 0:
                self.notify("That selection matches no radios (check min signal / bands).",
                            severity="warning")
                return
            self._show_step(2)
        elif self.step == 2:
            if self._collect_networks() is not None:
                self._show_step(3)
        else:
            self._finish()

    def _finish(self) -> None:
        if self.csv_creds is not None:
            save = self.query_one("#wiz-save", Checkbox).value
            self.dismiss(WizardResult(
                networks=list(self.csv_creds), vendors=list(self.cfg.vendors), ouis=list(self.cfg.ouis),
                location=self.query_one("#wiz-sum-location", Input).value.strip(),
                scan=list(self.scan), save_path=self.save_path if save else None,
                include_psk=False, mode="nearest", creds_csv=self.csv_path,
            ))
            return
        nets = self._collect_networks()
        if nets is None:
            self._show_step(2)
            return
        vendors, ouis = filter_from_selection(self.oui_map, self.selected)
        save = self.query_one("#wiz-save", Checkbox).value
        self.dismiss(WizardResult(
            networks=nets, vendors=vendors, ouis=ouis,
            location=self.query_one("#wiz-location", Input).value.strip(),
            scan=list(self.scan),
            save_path=self.save_path if save else None,
            include_psk=save and self.query_one("#wiz-save-psk", Checkbox).value,
        ))

    @on(Button.Pressed, "#wiz-next")
    def _next_pressed(self) -> None:
        self.action_next()

    @on(Button.Pressed, "#wiz-back")
    def _back_pressed(self) -> None:
        self.action_back()

    def check_action(self, action: str, parameters: tuple) -> Optional[bool]:
        if action in ("rescan", "load_csv"):
            return self.step == 0
        if action in ("select_all", "select_none"):
            return self.step == 1
        if action == "toggle":
            return self.step in (0, 1)
        if action == "toggle_psk":
            return self.step == 2
        return True


# ── plain-terminal flow (--headless) ───────────────────────────────────────
def _parse_numbers(text: str, n: int) -> Optional[list[int]]:
    out = []
    for part in text.replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            if not (a.isdigit() and b.isdigit()):
                return None
            out += list(range(int(a), int(b) + 1))
        elif part.isdigit():
            out.append(int(part))
        else:
            return None
    if not out or any(not 1 <= x <= n for x in out):
        return None
    return list(dict.fromkeys(out))


def prompt_wizard(cfg: Config, scan: list[ScanResult], console, ask=None, ask_secret=None,
                  confirm=None, save_path: str = DEFAULT_SAVE_PATH) -> Optional[WizardResult]:
    """Numbered-list setup in a plain terminal. ask/ask_secret/confirm are injectable for tests."""
    from rich.prompt import Confirm, Prompt
    ask = ask or (lambda q, default=None: Prompt.ask(q, default=default, console=console))
    ask_secret = ask_secret or (lambda q: Prompt.ask(q, password=True, console=console))
    confirm = confirm or (lambda q, default=False: Confirm.ask(q, default=default, console=console))

    console.print("\n[bold black on #ffd54f] 🐐 GoatFi setup [/]  no networks configured, let's pick one.\n")
    summaries = ssids_present(scan)
    if not summaries:
        console.print("[red]No visible SSIDs in the scan.[/]")
        return None
    t = Table(header_style="bold #ffd54f", border_style="#30363d")
    for col in ("#", "SSID", "APs", "BSSIDs", "Bands", "Best", "Security", "Vendors"):
        t.add_column(col)
    for i, s in enumerate(summaries, 1):
        dim = "dim" if s.enterprise else ""
        t.add_row(str(i), Text(s.ssid, style=dim or "bold"), str(s.n_aps), str(s.n_bssids),
                  " ".join(f"{b}G" for b in s.bands), signal_bars(s.best_signal_dbm),
                  security_text(s), ", ".join(s.vendors[:4]), style=dim)
    console.print(t)
    default_idx = next((i for i, s in enumerate(summaries, 1) if not s.enterprise), None)
    if default_idx is None:
        console.print("[red]Only 802.1X networks are visible; GoatFi needs a PSK or open network.[/]")
        return None
    prefill = [str(i) for i, s in enumerate(summaries, 1) if cfg.psk_for(s.ssid)] or [str(default_idx)]
    while True:
        nums = _parse_numbers(ask("SSID number(s), comma separated", default=",".join(prefill)) or "",
                              len(summaries))
        if nums is None:
            console.print("[red]Enter numbers from the list, e.g. 1 or 1,3[/]")
            continue
        bad = [summaries[n - 1].ssid for n in nums if summaries[n - 1].enterprise]
        if bad:
            console.print(f"[red]{', '.join(bad)}: 802.1X needs EAP credentials, can't be tested.[/]")
            continue
        break
    ssids = [summaries[n - 1].ssid for n in nums]

    # vendors / OUIs
    oui_map = ouis_present(scan, ssids)
    rows: list[tuple[str, Optional[str]]] = []
    vt = Table(header_style="bold #ffd54f", border_style="#30363d", title="Vendors / OUIs")
    for col in ("#", "Vendor / OUI", "BSSIDs", ""):
        vt.add_column(col)
    for v, lst in oui_map.items():
        rows.append((v, None))
        vt.add_row(str(len(rows)), Text(v, style="bold #ff80ab"), str(sum(n for _, n, _ in lst)), "")
        for o, n, la in lst:
            rows.append((v, o))
            vt.add_row(str(len(rows)), f"   └ {o}", str(n), "(LA)" if la else "")
    console.print(vt)
    while True:
        ans = (ask("Vendors/OUIs to test: numbers (vendor row = whole vendor) or 'all'",
                   default="all") or "").strip().lower()
        if ans in ("all", "a", "*"):
            selected = all_pairs(oui_map)
        else:
            nums = _parse_numbers(ans, len(rows))
            if nums is None:
                console.print("[red]Enter numbers from the list or 'all'.[/]")
                continue
            selected = set()
            for n in nums:
                v, o = rows[n - 1]
                selected |= {(v, x) for x, _, _ in oui_map[v]} if o is None else {(v, o)}
        n_t = count_targets(scan, cfg, ssids, selected, oui_map)
        if n_t == 0:
            console.print("[red]That matches no radios; pick again.[/]")
            continue
        console.print(f"[bold green]{n_t}[/] radios will be tested "
                      f"({'one per AP per band' if cfg.one_per_ap_band else 'every BSSID'}).")
        break
    vendors, ouis = filter_from_selection(oui_map, selected)

    # PSKs
    nets: list[Credential] = []
    for ssid in ssids:
        s = next(x for x in summaries if x.ssid == ssid)
        if s.open:
            console.print(f"[yellow]{ssid} is open: no PSK needed.[/]")
            nets.append(Credential(ssid, None))
            continue
        while True:
            psk = ask_secret(f"PSK for {ssid}")
            err = psk_error(psk or "", s)
            if err:
                console.print(f"[red]{err}[/]")
                continue
            break
        nets.append(Credential(ssid, psk))
    location = (ask("Location", default=cfg.location or "") or "").strip()

    console.print(f"\n[bold]SSID[/] {', '.join(ssids)}   [bold]filter[/] "
                  + (", ".join(vendors + ouis) or "all vendors")
                  + f"   [bold]targets[/] {count_targets(scan, cfg, ssids, selected, oui_map)}"
                  + f"   [bold]bands[/] {', '.join(cfg.bands)}   [bold]min[/] {cfg.min_signal_dbm:.0f} dBm")
    save = confirm(f"Save as {save_path}?", default=False)
    include_psk = save and confirm("Include the PSK in the file?", default=False)
    if not confirm("Start run?", default=True):
        return None
    return WizardResult(networks=nets, vendors=vendors, ouis=ouis, location=location, scan=list(scan),
                        save_path=save_path if save else None, include_psk=include_psk)
