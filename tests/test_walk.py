"""Walk mode, CSV / nearest mode, retest / try-others keys and tab focus (Textual pilot, mock)."""
from __future__ import annotations

import asyncio
import dataclasses
import io
import os
import time

os.environ["GOATFI_MOCK_FAST"] = "1"

from goatfi.__main__ import build_config, build_parser, run_headless  # noqa: E402
from goatfi.backend.mock import MockBackend  # noqa: E402
from goatfi.backend.select import select_targets  # noqa: E402
from goatfi.config import Config, load_config  # noqa: E402
from goatfi.models import STEP_ORDER, StepId, Verdict  # noqa: E402

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "goatfi.example.yaml")
NEW_BSSID = "02:aa:bb:cc:dd:01"


async def _wait(cond, pilot, timeout=60.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        await pilot.pause(0.05)


def _idle(app) -> bool:
    """Walk is waiting for new APs: nothing queued, nothing under test."""
    return app.running and app._wait_until is not None and not app._queue() and app.testing is None


def _hook_scan(backend, mutate):
    """Wrap MockBackend.scan: mutate(scan, n) -> scan, n = 1 for the first scan."""
    orig = backend.scan
    calls = [0]

    async def scan():
        out = await orig()
        calls[0] += 1
        return mutate(out, calls[0])
    backend.scan = scan
    return calls


def _status(app, key) -> str:
    from textual.widgets import DataTable
    tt = app.query_one("#targets", DataTable)
    return str(tt.get_cell(key, "status"))


# ── walk mode ─────────────────────────────────────────────────────────────
async def test_walk_rescans_keeps_tested_and_queues_only_new(tmp_path):
    from goatfi.tui.app import GoatFiApp

    cfg = load_config(EXAMPLE)
    cfg.output_dir = str(tmp_path)
    cfg.rescan_every = 3
    backend = MockBackend(cfg, seed=1)

    def add_new_ap(scan, n):
        if n >= 3:          # a new AP shows up while walking (manual scan = 1, first rescan = 2)
            base = next(r for r in scan if r.ssid == "ConfCenter")
            scan.append(dataclasses.replace(base, bssid=NEW_BSSID, base_mac="02:aa:bb:cc:dd:00",
                                            ap_name="NEW-AP-99", signal_dbm=-41.0))
        return scan
    calls = _hook_scan(backend, add_new_ap)

    app = GoatFiApp(cfg, backend, mock=True)
    app.walk_idle_s = 0.3
    async with app.run_test(size=(200, 60)) as pilot:
        await _wait(app.ready.is_set, pilot)
        await pilot.press("s")
        await _wait(lambda: bool(app.scan_results) and not app.scanning, pilot)
        first = set(app.rows)
        assert first and NEW_BSSID not in first and app.checked == first

        await pilot.press("a")
        await _wait(lambda: app.running, pilot, timeout=10)
        assert "rescan in" in app.progress_text()
        await _wait(lambda: _idle(app), pilot, timeout=120)

        # rescanned along the way (every 3 targets), picked up the new AP and tested it
        assert calls[0] >= 1 + len(first) // 3
        assert NEW_BSSID in app.rows and NEW_BSSID in app.tested
        # earlier targets are still there, still ticked, with their verdict; nothing tested twice
        assert first <= set(app.rows) and first <= app.checked
        assert set(app.tested) == first | {NEW_BSSID}
        assert len(app.results) == len(first) + 1
        for b, r in app.tested.items():
            assert r.verdict.value in _status(app, b) or (r.verdict == Verdict.SKIPPED and "SKIP" in _status(app, b))
        assert f"tested {len(first) + 1}" in app.progress_text() and "queued 0" in app.progress_text()

        # a few idle rescans later nothing got re-queued
        n = calls[0]
        await _wait(lambda: calls[0] >= n + 2, pilot, timeout=30)
        assert len(app.results) == len(first) + 1

        # t: retest the highlighted target, T: every BAD one
        from textual.widgets import DataTable
        tt = app.query_one("#targets", DataTable)
        tt.move_cursor(row=tt.get_row_index(NEW_BSSID))
        await pilot.press("t")
        await _wait(lambda: len(app.results) == len(first) + 2, pilot, timeout=30)
        assert app.results[-1].target.bssid == NEW_BSSID
        bad = [b for b, r in app.tested.items() if r.verdict == Verdict.BAD]
        assert bad
        await _wait(lambda: _idle(app), pilot, timeout=30)
        await pilot.press("T")
        await _wait(lambda: len(app.results) == len(first) + 2 + len(bad), pilot, timeout=60)
        assert {r.target.bssid for r in app.results[-len(bad):]} == set(bad)

        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=30)
        assert len(app.rows) == len(first) + 1         # stopping keeps everything
        await pilot.press("q")


async def test_single_pass_r_does_not_rescan(tmp_path):
    from goatfi.tui.app import GoatFiApp

    cfg = load_config(EXAMPLE)
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=2)
    calls = _hook_scan(backend, lambda s, n: s)
    app = GoatFiApp(cfg, backend, mock=True)
    async with app.run_test(size=(160, 45)) as pilot:
        await _wait(app.ready.is_set, pilot)
        await pilot.press("s")
        await _wait(lambda: bool(app.scan_results) and not app.scanning, pilot)
        # untick the highlighted target: it is not tested
        from textual.widgets import DataTable
        tt = app.query_one("#targets", DataTable)
        skip = tt.coordinate_to_cell_key(tt.cursor_coordinate).row_key.value
        await pilot.press("space")
        assert skip not in app.checked
        await pilot.press("r")
        await _wait(lambda: app.running, pilot, timeout=10)
        await _wait(lambda: not app.running, pilot, timeout=120)
        assert calls[0] == 1
        assert skip not in app.tested and len(app.tested) == len(app.rows) - 1
        await pilot.press("q")


# ── CSV / nearest mode ────────────────────────────────────────────────────
def _write_csv(tmp_path) -> str:
    p = tmp_path / "creds.csv"
    p.write_text("ssid,psk\nConfCenter,correct-horse-battery\nNowhere,whatever-pass\n")
    return str(p)


async def test_csv_nearest_missing_row_and_try_others(tmp_path):
    from textual.widgets import DataTable

    from goatfi.tui.app import MISSING, GoatFiApp

    a = build_parser().parse_args(["--mock", "--csv", _write_csv(tmp_path), "--rescan-every", "2"])
    cfg = build_config(a)
    assert cfg.mode == "nearest" and cfg.rescan_every == 2
    assert [c.ssid for c in cfg.networks] == ["ConfCenter", "Nowhere"]
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=1)
    # the mock venue broadcasts every configured SSID: hide "Nowhere"
    _hook_scan(backend, lambda scan, n: [r for r in scan if r.ssid != "Nowhere"])

    app = GoatFiApp(cfg, backend, mock=True)
    app.walk_idle_s = 0.3
    async with app.run_test(size=(200, 60)) as pilot:
        await _wait(app.ready.is_set, pilot)
        await pilot.press("a")
        await _wait(lambda: _idle(app), pilot, timeout=60)
        # only the nearest AP of ConfCenter was tested, once
        assert len(app.results) == 1
        tested = app.results[0].target
        assert tested.ssid == "ConfCenter"
        confs = [r for r in app.scan_results if r.ssid == "ConfCenter" and r.security.value != "802.1X"]
        assert tested.signal_dbm >= max(r.signal_dbm for r in confs) - 8     # strongest (± scan jitter)
        # the CSV SSID that isn't on the air has a "not visible" row
        tt = app.query_one("#targets", DataTable)
        assert app.missing == ["Nowhere"]
        assert "not visible" in str(tt.get_cell(MISSING + "Nowhere", "status"))
        assert "not visible 1" in app.progress_text()
        # rows are grouped by SSID (CSV order): ConfCenter first, Nowhere last
        keys = [tt.coordinate_to_cell_key((i, 0)).row_key.value for i in range(tt.row_count)]
        assert keys[-1] == MISSING + "Nowhere" and keys[0] == tested.bssid

        # o on the ConfCenter row: the next strongest AP gets tested too
        tt.move_cursor(row=tt.get_row_index(tested.bssid))
        await pilot.press("o")
        await _wait(lambda: len(app.results) == 2 and _idle(app), pilot, timeout=30)
        other = app.results[1].target
        assert other.ssid == "ConfCenter" and other.bssid != tested.bssid
        assert {tested.bssid, other.bssid} <= set(app.rows)
        # GOOD/tested SSIDs are not re-queued by later rescans
        await pilot.pause(1.0)
        assert len(app.results) == 2
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=30)
        await pilot.press("q")


async def test_csv_try_others_flag_and_ssid_appearing(tmp_path):
    from goatfi.tui.app import GoatFiApp

    cfg = build_config(build_parser().parse_args(["--mock", "--csv", _write_csv(tmp_path)]))
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=3)
    # "Nowhere" comes on the air from the 3rd scan on: the walk picks it up
    _hook_scan(backend, lambda scan, n: scan if n >= 3 else [r for r in scan if r.ssid != "Nowhere"])
    app = GoatFiApp(cfg, backend, mock=True, try_others=1)
    app.walk_idle_s = 0.3
    async with app.run_test(size=(200, 60)) as pilot:
        await _wait(app.ready.is_set, pilot)
        await pilot.press("a")
        await _wait(lambda: _idle(app) and not app.missing and len(app.results) >= 4, pilot, timeout=60)
        per_ssid = {}
        for r in app.results:
            per_ssid.setdefault(r.target.ssid, set()).add(r.target.bssid)
        assert {k: len(v) for k, v in per_ssid.items()} == {"ConfCenter": 2, "Nowhere": 2}
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=30)
        await pilot.press("q")


def test_cli_modes(tmp_path):
    csv = _write_csv(tmp_path)
    p = build_parser()
    cfg = build_config(p.parse_args(["--csv", csv, "--mode", "survey"]))
    assert cfg.mode == "survey" and len(cfg.networks) == 2
    cfg = build_config(p.parse_args(["-c", EXAMPLE]))
    assert cfg.mode == "survey" and cfg.rescan_every == 3
    cfg = build_config(p.parse_args(["-c", EXAMPLE, "--rescan-every", "0", "--try-others", "2"]))
    assert cfg.rescan_every == 0
    assert p.parse_args(["--try-others", "2"]).try_others == 2


def test_headless_csv_per_ssid_table(tmp_path, capsys):
    cfg = build_config(build_parser().parse_args(["--mock", "--csv", _write_csv(tmp_path)]))
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=1)
    _hook_scan(backend, lambda scan, n: [r for r in scan if r.ssid != "Nowhere"])
    rc = asyncio.run(run_headless(cfg, backend, mock=True))
    out = capsys.readouterr().out
    assert "nearest AP per SSID" in out
    assert "Nowhere" in out and "not visible" in out
    assert out.count("[1/1]") == 1                  # one target: the nearest ConfCenter AP
    assert rc in (0, 1)


# ── steps: HTTP + DNS (DHCP) before DNS 1.1.1.1 in the Results table ──────
async def test_results_columns_follow_step_order(tmp_path):
    from textual.widgets import DataTable

    from goatfi.tui.app import GoatFiApp
    from goatfi.tui.widgets import step_short

    cfg = load_config(EXAMPLE)
    cfg.output_dir = str(tmp_path)
    app = GoatFiApp(cfg, MockBackend(cfg, seed=1), mock=True)
    async with app.run_test(size=(100, 30)) as pilot:
        await _wait(app.ready.is_set, pilot)
        rt = app.query_one("#results", DataTable)
        labels = [str(c.label) for c in rt.columns.values()]
        steps = [step_short(s) for s in STEP_ORDER]
        idx = [labels.index(s) for s in steps]
        assert idx == sorted(idx) and "HTTP" in labels
        assert labels.index(step_short(StepId.DNS_DHCP)) < labels.index(step_short(StepId.DNS))
        assert StepId.HTTP in app._enabled_steps()
        await pilot.press("q")


# ── tab focus ─────────────────────────────────────────────────────────────
async def _focus_cycle(app, pilot, key, n):
    seen = []
    for _ in range(n):
        await pilot.press(key)
        await pilot.pause(0.02)
        f = app.focused
        seen.append(f.id if f is not None and f.id else type(f).__name__)
    return seen


async def test_tab_cycles_psk_screen(tmp_path):
    from textual.widgets import Input

    from goatfi.tui.app import GoatFiApp
    from goatfi.tui.wizard import WizardScreen

    cfg = Config()
    cfg.output_dir = str(tmp_path)
    app = GoatFiApp(cfg, MockBackend(cfg, seed=1), mock=True, wizard=True,
                    wizard_save_path=str(tmp_path / "g.yaml"))
    async with app.run_test(size=(170, 46)) as pilot:
        await _wait(lambda: isinstance(app.screen, WizardScreen), pilot)
        wiz = app.screen
        await _wait(lambda: bool(wiz.summaries) and not wiz.scanning, pilot)
        # step 0: tab reaches the SSID table, the Load CSV button and Next
        seen = await _focus_cycle(app, pilot, "tab", 4)
        assert {"wiz-ssids", "wiz-csv", "wiz-next"} <= set(seen)
        wiz.query_one("#wiz-ssids").focus()
        # pick two SSIDs (two PSK inputs)
        ssids = [s.ssid for s in wiz.summaries if not s.enterprise and not s.open][:2]
        wiz.picked_ssids = ssids
        await pilot.press("enter")
        await _wait(lambda: wiz.step == 1, pilot)
        seen = await _focus_cycle(app, pilot, "tab", 4)
        assert {"wiz-ouis", "wiz-back", "wiz-next"} <= set(seen)
        wiz.query_one("#wiz-ouis").focus()
        await pilot.press("enter")
        await _wait(lambda: wiz.step == 2, pilot)
        await pilot.pause(0.1)
        psk1, psk2 = (wiz._psk_inputs[s] for s in ssids)
        assert app.focused is psk1
        order = [psk2, wiz.query_one("#wiz-location", Input), wiz.query_one("#wiz-back"),
                 wiz.query_one("#wiz-next"), psk1]
        for w in order:
            await pilot.press("tab")
            assert app.focused is w, (app.focused, w)
        for w in reversed(order[:-1]):
            await pilot.press("shift+tab")
            await pilot.press("shift+tab")
            await pilot.press("tab")
            assert app.focused is w, (app.focused, w)
        # typing still goes to the focused input (tab didn't break the field)
        psk2.focus()
        await pilot.press(*"abc")
        assert psk2.value.endswith("abc")


async def test_tab_cycles_main_screen_and_location_modal(tmp_path):
    from goatfi.tui.app import GoatFiApp
    from goatfi.tui.screens import LocationScreen

    cfg = load_config(EXAMPLE)
    cfg.output_dir = str(tmp_path)
    app = GoatFiApp(cfg, MockBackend(cfg, seed=1), mock=True)
    async with app.run_test(size=(160, 45)) as pilot:
        await _wait(app.ready.is_set, pilot)
        assert app.focused is not None and app.focused.id == "targets"
        seen = await _focus_cycle(app, pilot, "tab", 3)
        assert set(seen) == {"ContentTabs", "targets"}        # tab strip <-> visible pane
        back = await _focus_cycle(app, pilot, "shift+tab", 3)
        assert "targets" in back
        # every main-screen tab: its widget can take focus
        for tab, wid in (("tab-results", "results"), ("tab-vendors", "vendors"), ("tab-log", "log")):
            app.query_one("#tabs").active = tab
            await pilot.pause(0.05)
            w = app.query_one(f"#{wid}")
            assert w.can_focus
            w.focus()
            await pilot.pause(0.02)
            assert app.focused is w
        app.query_one("#tabs").active = "tab-vendors"
        await pilot.pause(0.05)
        seen = await _focus_cycle(app, pilot, "tab", 5)
        assert {"vendors-all", "vendors-none"} <= set(seen)
        # location modal: tab keeps focus inside, input still works
        await pilot.press("l")
        await _wait(lambda: isinstance(app.screen, LocationScreen), pilot)
        await pilot.press("tab")
        assert app.focused is not None and app.focused.screen is app.screen
        await pilot.press("escape")
        await pilot.press("q")


# ── user-01: x / q must always get out of a walk, however much was requeued ─────
def _slow_scans(backend, delay_s, start_after=1):
    """From scan #start_after+1 on, every scan takes delay_s longer (live `iw scan` is slow)."""
    orig = backend.scan
    calls = [0]

    async def scan():
        calls[0] += 1
        out = await orig()
        if calls[0] > start_after:
            await asyncio.sleep(delay_s)
        return out
    backend.scan = scan
    return calls


def _spy(backend):
    """Record awaited backend.close() / backend.release()."""
    seen = []
    for name in ("close", "release"):
        orig = getattr(backend, name)

        async def wrapped(_orig=orig, _name=name):
            out = await _orig()
            seen.append(_name)
            return out
        setattr(backend, name, wrapped)
    return seen


def _table_rows(app):
    from textual.widgets import DataTable
    tt = app.query_one("#targets", DataTable)
    return [(tt.coordinate_to_cell_key((i, 0)).row_key.value, str(tt.get_cell_at((i, 1))))
            for i in range(tt.row_count)]


async def _assert_stops_and_stays_idle(app, pilot, results_before=None):
    t0 = time.monotonic()
    await _wait(lambda: not app.running, pilot, timeout=3)
    assert time.monotonic() - t0 < 3.0, "x took too long"
    n = len(app.results)
    end = time.monotonic() + 15
    while time.monotonic() < end:
        assert not app.running and not app.scanning, "walk restarted after x"
        await pilot.pause(0.25)
    assert len(app.results) == n, "targets were tested after x"
    assert app.forced == [] and app.testing is None
    statuses = [s for _, s in _table_rows(app)]
    assert not any(("queued" in s or "retest" in s or "testing" in s) for s in statuses), statuses
    assert "queued 0" in app.progress_text()
    # x again while idle: harmless
    await pilot.press("x")
    await pilot.pause(0.3)
    assert not app.running


async def test_x_stops_walk_after_requeues_during_slow_rescan(tmp_path):
    from textual.widgets import DataTable

    from goatfi.tui.app import GoatFiApp

    cfg = load_config(EXAMPLE)
    cfg.output_dir = str(tmp_path)
    cfg.rescan_every = 2
    backend = MockBackend(cfg, seed=1)
    _slow_scans(backend, 6.0, start_after=1)      # every walk rescan takes > 6 s, like a live box
    app = GoatFiApp(cfg, backend, mock=True)
    app.walk_idle_s = 0.3
    async with app.run_test(size=(200, 60)) as pilot:
        await _wait(app.ready.is_set, pilot)
        await pilot.press("s")
        await _wait(lambda: bool(app.scan_results) and not app.scanning, pilot)
        await pilot.press("a")
        await _wait(lambda: len(app.results) >= 1, pilot, timeout=30)
        tt = app.query_one("#targets", DataTable)
        tt.focus()
        tt.move_cursor(row=tt.get_row_index(app.results[0].target.bssid))
        await pilot.press("t")
        await pilot.press("T")
        assert app.running
        # stop while a between-targets rescan is in flight
        await _wait(lambda: app.scanning, pilot, timeout=30)
        await pilot.press("x")
        await _assert_stops_and_stays_idle(app, pilot)
        await pilot.press("q")


async def test_x_stops_nearest_walk_after_try_others(tmp_path):
    from textual.widgets import DataTable

    from goatfi.tui.app import GoatFiApp

    cfg = build_config(build_parser().parse_args(["--mock", "--csv", _write_csv(tmp_path)]))
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=1)
    app = GoatFiApp(cfg, backend, mock=True)
    app.walk_idle_s = 0.3
    async with app.run_test(size=(200, 60)) as pilot:
        await _wait(app.ready.is_set, pilot)
        await pilot.press("a")
        await _wait(lambda: len(app.results) >= 1, pilot, timeout=30)
        tt = app.query_one("#targets", DataTable)
        tt.focus()
        tt.move_cursor(row=tt.get_row_index(app.results[0].target.bssid))
        await pilot.press("o")
        await pilot.press("t")
        await pilot.press("T")
        _slow_scans(backend, 6.0, start_after=0)  # rescans from now on are slow
        await _wait(lambda: app.scanning, pilot, timeout=30)
        await pilot.press("x")
        await _assert_stops_and_stays_idle(app, pilot)
        await pilot.press("q")


async def _quit_flow(tmp_path, keys):
    from textual.widgets import DataTable

    from goatfi.tui.app import GoatFiApp
    from goatfi.tui.screens import ConfirmScreen

    cfg = load_config(EXAMPLE)
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=1)
    seen = _spy(backend)
    app = GoatFiApp(cfg, backend, mock=True)
    app.walk_idle_s = 0.3

    async def body():
        async with app.run_test(size=(200, 60)) as pilot:
            await _wait(app.ready.is_set, pilot)
            await pilot.press("a")
            await _wait(lambda: len(app.results) >= 1, pilot, timeout=30)
            tt = app.query_one("#targets", DataTable)
            tt.focus()
            tt.move_cursor(row=tt.get_row_index(app.results[0].target.bssid))
            await pilot.press("t")
            await pilot.press("T")
            _slow_scans(backend, 6.0, start_after=0)
            await _wait(lambda: app.scanning, pilot, timeout=30)
            await pilot.press(keys)
            await _wait(lambda: isinstance(app.screen, ConfirmScreen), pilot, timeout=3)
            await pilot.press("y")
            end = time.monotonic() + 10
            while app.return_code is None and time.monotonic() < end:
                await asyncio.sleep(0.05)
            assert app.return_code is not None, "app did not exit"
    await asyncio.wait_for(body(), timeout=90)
    assert "close" in seen and "release" in seen
    assert not app.running


async def test_q_quits_walk_after_requeues(tmp_path):
    await _quit_flow(tmp_path, "q")


async def test_ctrl_c_quits_walk_after_requeues(tmp_path):
    await _quit_flow(tmp_path, "ctrl+c")


# ── user-02: Targets rows are chronological: tested, testing, queued, rest ─────
async def test_targets_chronological_order(tmp_path):
    from textual.widgets import DataTable

    from goatfi.tui.app import GoatFiApp

    cfg = load_config(EXAMPLE)
    cfg.output_dir = str(tmp_path)
    cfg.rescan_every = 0
    backend = MockBackend(cfg, seed=1)
    app = GoatFiApp(cfg, backend, mock=True)
    app.walk_idle_s = 0.3
    snaps = []
    async with app.run_test(size=(200, 60)) as pilot:
        await _wait(app.ready.is_set, pilot)
        await pilot.press("s")
        await _wait(lambda: bool(app.scan_results) and not app.scanning, pilot)
        await pilot.press("a")

        def snap():
            if len(app.results) >= 3 and app.testing is not None and app._queue():
                app._populate_targets()
                snaps.append((list(_table_rows(app)), [r.target.bssid for r in app.results],
                              app.testing, [r.bssid for r in app._queue()]))
                return True
            return False
        await _wait(snap, pilot, timeout=60)
        rows, done, testing, queue = snaps[-1]
        keys = [k for k, _ in rows]
        # tested rows in the order they were tested (last test counts)
        chrono = list(dict.fromkeys(reversed(done)))[::-1]
        chrono = [b for b in chrono if b != testing and b not in queue]
        n = len(chrono)
        assert keys[:n] == chrono, (keys, chrono)
        assert keys[n] == testing and "testing" in rows[n][1]
        assert keys[n + 1:n + 1 + len(queue)] == queue, (keys, queue)
        # the testing row is followed by the cursor (it was never moved by the user)
        tt = app.query_one("#targets", DataTable)
        assert tt.coordinate_to_cell_key(tt.cursor_coordinate).row_key.value == testing
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=10)
        await pilot.press("q")


async def test_targets_cursor_not_stolen_while_navigating(tmp_path):
    from textual.widgets import DataTable

    from goatfi.tui.app import GoatFiApp

    cfg = load_config(EXAMPLE)
    cfg.output_dir = str(tmp_path)
    cfg.rescan_every = 2
    backend = MockBackend(cfg, seed=1)
    app = GoatFiApp(cfg, backend, mock=True)
    app.walk_idle_s = 0.3
    async with app.run_test(size=(200, 60)) as pilot:
        await _wait(app.ready.is_set, pilot)
        await pilot.press("s")
        await _wait(lambda: bool(app.scan_results) and not app.scanning, pilot)
        await pilot.press("a")
        await _wait(lambda: len(app.results) >= 1 and app.testing is not None, pilot, timeout=30)
        tt = app.query_one("#targets", DataTable)
        tt.focus()
        # the user parks the cursor on a queued, not-yet-tested row
        q = app._queue()
        assert q
        mine = q[-1].bssid
        tt.move_cursor(row=tt.get_row_index(mine))
        n = len(app.results)
        await _wait(lambda: len(app.results) >= n + 2, pilot, timeout=60)   # re-sorts + a rescan
        await pilot.pause(0.2)
        assert tt.coordinate_to_cell_key(tt.cursor_coordinate).row_key.value == mine
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=10)
        await pilot.press("q")
