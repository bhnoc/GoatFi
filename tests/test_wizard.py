"""Setup wizard: pure helpers, plain-terminal flow, CLI trigger, and a Textual pilot run."""
from __future__ import annotations

import asyncio
import os
import stat
import time

import pytest
import yaml

os.environ["GOATFI_MOCK_FAST"] = "1"

from goatfi.__main__ import build_config, build_parser, wants_wizard  # noqa: E402
from goatfi.backend.mock import MockBackend  # noqa: E402
from goatfi.backend.select import ouis_present, select_targets, ssids_present  # noqa: E402
from goatfi.config import Config, load_config  # noqa: E402
from goatfi.models import Credential, Security, Verdict  # noqa: E402
from goatfi.tui.wizard import (  # noqa: E402
    WizardResult, WizardScreen, all_pairs, apply_result, config_yaml, count_targets,
    filter_from_selection, preselect, prompt_wizard, psk_error, save_config,
)

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "goatfi.example.yaml")


def mock_scan(seed: int = 1):
    cfg = Config()
    return cfg, asyncio.run(MockBackend(cfg, seed=seed).scan())


class _S:   # minimal SSIDSummary stand-in
    def __init__(self, secs):
        self.securities = secs

    open = property(lambda self: all(s == Security.OPEN for s in self.securities))
    sae_only = property(lambda self: all(s == Security.WPA3_SAE for s in self.securities))


# ── PSK validation ────────────────────────────────────────────────────────
@pytest.mark.parametrize("psk,secs,ok", [
    ("12345678", [Security.WPA2_PSK], True),
    ("1234567", [Security.WPA2_PSK], False),
    ("x" * 63, [Security.WPA2_PSK], True),
    ("x" * 64, [Security.WPA2_PSK], False),
    ("ab" * 32, [Security.WPA2_PSK], True),          # 64 hex = raw PSK
    ("short", [Security.WPA2_WPA3], False),          # transition mode follows WPA2 rules
    ("short", [Security.WPA3_SAE], True),            # SAE-only: any length
    ("", [Security.WPA3_SAE], False),
    ("", [Security.OPEN], True),
    ("pässwörd", [Security.WPA2_PSK], False),        # non-ASCII
])
def test_psk_error(psk, secs, ok):
    assert (psk_error(psk, _S(secs)) is None) == ok


# ── vendor / OUI selection ────────────────────────────────────────────────
def test_filter_from_selection_all_and_none():
    _, scan = mock_scan()
    m = ouis_present(scan, ["ConfCenter"])
    assert filter_from_selection(m, all_pairs(m)) == ([], [])
    assert filter_from_selection(m, set()) == ([], [])


def test_filter_from_selection_reproduces_selection_exactly():
    cfg, scan = mock_scan()
    m = ouis_present(scan, ["ConfCenter"])
    # drop all of Ruckus and one Cisco OUI; Cisco must become OUIs (else "Cisco" matches Meraki)
    cisco_drop = m["Cisco"][0][0]
    sel = {p for p in all_pairs(m) if p[0] != "Ruckus" and p != ("Cisco", cisco_drop)}
    vendors, ouis = filter_from_selection(m, sel)
    assert "Ruckus" not in vendors and "Cisco" not in vendors
    assert cisco_drop not in ouis
    got = select_targets(scan, Config(networks=[Credential("ConfCenter", "x")], vendors=vendors, ouis=ouis))
    want = [r for r in select_targets(scan, Config(networks=[Credential("ConfCenter", "x")]))
            if ((r.vendor or "Unknown"), (r.base_mac or r.bssid)[:8]) in sel]
    assert [r.bssid for r in got] == [r.bssid for r in want]
    assert count_targets(scan, cfg, ["ConfCenter"], sel, m) == len(want)


def test_filter_keeps_vendor_name_when_no_clash():
    _, scan = mock_scan()
    m = ouis_present(scan, ["ConfCenter"])
    sel = {p for p in all_pairs(m) if p[0] in ("Aruba", "Ruckus")}
    assert filter_from_selection(m, sel) == (["Aruba", "Ruckus"], [])
    # "Cisco" alone clashes with "Cisco Meraki" -> listed by OUI
    sel = {p for p in all_pairs(m) if p[0] == "Cisco"}
    vendors, ouis = filter_from_selection(m, sel)
    assert vendors == [] and set(ouis) == {o for o, _, _ in m["Cisco"]}


def test_preselect_from_config():
    _, scan = mock_scan()
    m = ouis_present(scan, ["ConfCenter"])
    assert preselect(m, Config()) == all_pairs(m)
    sel = preselect(m, Config(vendors=["aruba"], ouis=["d4:20:b0"]))
    assert {v for v, _ in sel} == {"Aruba", "Juniper Mist"}
    assert ("Juniper Mist", "5c:5b:35") not in sel


# ── saving the config ─────────────────────────────────────────────────────
def test_save_config_0600_without_psk(tmp_path):
    cfg = Config(networks=[Credential("ConfCenter", "s3cret-pass"), Credential("Lobby", None)],
                 vendors=["Aruba"], ouis=["00:3a:98"], location="Hall A")
    p = save_config(cfg, str(tmp_path / "goatfi.yaml"), include_psk=False)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    text = p.read_text()
    assert "s3cret-pass" not in text
    data = yaml.safe_load(text)
    assert data["networks"] == [{"ssid": "ConfCenter"}, {"ssid": "Lobby", "psk": None}]
    back = load_config(str(p))
    assert back.vendors == ["Aruba"] and back.ouis == ["00:3a:98"] and back.location == "Hall A"


def test_save_config_with_psk_overwrites_with_0600(tmp_path):
    target = tmp_path / "goatfi.yaml"
    target.write_text("old")
    target.chmod(0o644)
    cfg = Config(networks=[Credential("ConfCenter", "s3cret-pass")])
    save_config(cfg, str(target), include_psk=True)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert load_config(str(target)).networks == [Credential("ConfCenter", "s3cret-pass")]
    assert "PSKs were not saved" not in config_yaml(cfg, True)


# ── CLI trigger ───────────────────────────────────────────────────────────
def _args(*argv):
    a = build_parser().parse_args(list(argv))
    return a, build_config(a)


def test_wizard_trigger_rules(tmp_path):
    a, c = _args("--iface", "wlp2s0")                 # the planned `sudo goatfi --iface wlp2s0`
    assert wants_wizard(a, c) and c.iface == "wlp2s0"
    a, c = _args("--mock")                            # mock + no networks -> rehearse the wizard
    assert wants_wizard(a, c)
    a, c = _args("--mock", "-c", EXAMPLE)             # networks configured -> no wizard
    assert not wants_wizard(a, c)
    a, c = _args("--mock", "-c", EXAMPLE, "--wizard")
    assert wants_wizard(a, c)
    p = tmp_path / "g.yaml"
    save_config(Config(networks=[Credential("X", "12345678")]), str(p), include_psk=False)
    a, c = _args("--mock", "-c", str(p))              # PSK left out of the saved file -> ask
    assert wants_wizard(a, c)


def test_oui_cli_flag():
    _, c = _args("--oui", "00-3A-98,f8:4f:57", "--oui", "70105c")
    assert c.ouis == ["00:3a:98", "f8:4f:57", "70:10:5c"]


# ── plain-terminal flow ───────────────────────────────────────────────────
def test_prompt_wizard_headless_flow():
    from rich.console import Console
    cfg, scan = mock_scan()
    summaries = ssids_present(scan)
    first = next(i for i, s in enumerate(summaries, 1) if not s.enterprise)
    ent = next(i for i, s in enumerate(summaries, 1) if s.enterprise)
    m = ouis_present(scan, [summaries[first - 1].ssid])
    rows = []
    for v, lst in m.items():
        rows.append((v, None))
        rows += [(v, o) for o, _, _ in lst]
    keep = [str(i) for i, (v, o) in enumerate(rows, 1) if o is None and v != "Ruckus"]
    answers = iter([str(ent), str(first), "bogus", ",".join(keep), "Hall C"])
    secrets = iter(["short", "correct-horse-battery"])
    res = prompt_wizard(cfg, scan, Console(file=open(os.devnull, "w")),
                        ask=lambda q, default=None: next(answers),
                        ask_secret=lambda q: next(secrets),
                        confirm=lambda q, default=False: default)
    assert isinstance(res, WizardResult)
    assert res.networks == [Credential(summaries[first - 1].ssid, "correct-horse-battery")]
    assert res.location == "Hall C" and res.save_path is None
    apply_result(cfg, res)
    t = select_targets(scan, cfg)
    assert t and "Ruckus" not in {r.vendor for r in t}


# ── Textual pilot: the whole flow in mock mode ────────────────────────────
async def _wait(cond, pilot, timeout=60.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        await pilot.pause(0.05)


async def test_pilot_wizard_mock_no_networks(tmp_path):
    from textual.widgets import DataTable

    from goatfi.tui.app import GoatFiApp

    cfg = Config()
    cfg.output_dir = str(tmp_path)
    app = GoatFiApp(cfg, MockBackend(cfg, seed=1), mock=True, wizard=True,
                    wizard_save_path=str(tmp_path / "goatfi.yaml"))
    async with app.run_test(size=(170, 46)) as pilot:
        await _wait(lambda: isinstance(app.screen, WizardScreen), pilot)
        wiz = app.screen
        await _wait(lambda: bool(wiz.summaries) and not wiz.scanning, pilot)
        # step 1: enter takes the highlighted (first = most APs) SSID
        first = wiz.summaries[0].ssid
        await pilot.press("s")                              # main-screen keys are inert here
        assert not app.running and not app.scanning
        await pilot.press("enter")
        await _wait(lambda: wiz.step == 1, pilot)
        assert wiz.picked_ssids == [first]
        # step 2: deselect a whole vendor
        table = wiz.query_one("#wiz-ouis", DataTable)
        table.move_cursor(row=table.get_row_index("v|Ruckus"))
        before = count_targets(wiz.scan, cfg, wiz.picked_ssids, wiz.selected, wiz.oui_map)
        await pilot.press("space")
        after = count_targets(wiz.scan, cfg, wiz.picked_ssids, wiz.selected, wiz.oui_map)
        assert 0 < after < before
        await pilot.press("enter")
        await _wait(lambda: wiz.step == 2, pilot)
        # step 3: too-short PSK is refused, then a valid one
        await pilot.pause(0.1)
        await pilot.press(*"short", "enter", "enter")
        assert wiz.step == 2
        # refocused with the bad value selected: typing replaces it
        await pilot.press(*"correct-horse-battery", "enter")  # -> location input
        await pilot.press(*"Hall A", "enter")
        await _wait(lambda: wiz.step == 3, pilot)
        app.walk_idle_s = 0.3
        await pilot.press("enter")                          # Start: a walk session
        await _wait(lambda: app.running, pilot, timeout=10)
        # walk: everything queued gets tested, then it idles (rescanning) until x
        await _wait(lambda: app._wait_until is not None and not app._queue(), pilot, timeout=120)
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=30)
        await pilot.pause(0.2)

        assert cfg.networks == [Credential(first, "correct-horse-battery")]
        assert cfg.location == "Hall A"
        assert app.results and len(app.results) == after
        assert "Ruckus" not in {r.target.vendor for r in app.results}
        assert all(r.location == "Hall A" for r in app.results)
        assert all(r.verdict != Verdict.SKIPPED for r in app.results)   # PSK reached the runner
        assert not (tmp_path / "goatfi.yaml").exists()                # save defaults to off
        csv = next(tmp_path.glob("*.csv")).read_text()
        assert "horse-battery" not in csv                              # typed PSK is redacted
        await pilot.press("q")


async def test_pilot_wizard_load_csv_skips_to_summary(tmp_path):
    from textual.widgets import Input

    from goatfi.tui.app import GoatFiApp

    csv = tmp_path / "creds.csv"
    csv.write_text("ConfCenter,correct-horse-battery\nGhostNet,ghost-pass-123\n")
    cfg = Config()
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=1)          # broadcasts only ConfCenter: GhostNet is missing
    app = GoatFiApp(cfg, backend, mock=True, wizard=True, wizard_save_path=str(tmp_path / "g.yaml"))
    app.walk_idle_s = 0.3
    async with app.run_test(size=(170, 46)) as pilot:
        await _wait(lambda: isinstance(app.screen, WizardScreen), pilot)
        wiz = app.screen
        await _wait(lambda: bool(wiz.summaries) and not wiz.scanning, pilot)
        await pilot.press("c")
        path_in = wiz.query_one("#wiz-csv-path", Input)
        assert app.focused is path_in
        path_in.value = ""
        await pilot.press(*str(csv), "enter")
        await _wait(lambda: wiz.step == 3, pilot)          # vendor + PSK steps skipped
        assert wiz.csv_creds and [c.ssid for c in wiz.csv_creds] == ["ConfCenter", "GhostNet"]
        from rich.console import Console
        con = Console(width=160, record=True, file=open(os.devnull, "w"))
        con.print(wiz.query_one("#wiz-summary").content)
        summary = con.export_text()
        assert "not visible" in summary
        assert app.focused is wiz.query_one("#wiz-sum-location")
        await pilot.press(*"Hall Z", "enter")              # location, then Start
        await _wait(lambda: app.running, pilot, timeout=10)
        assert cfg.mode == "nearest" and cfg.creds_csv == str(csv) and cfg.location == "Hall Z"
        await _wait(lambda: app._wait_until is not None and not app._queue() and app.results, pilot, timeout=60)
        assert [r.target.ssid for r in app.results] == ["ConfCenter"]
        assert app.missing == ["GhostNet"]
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=30)
        await pilot.press("q")
