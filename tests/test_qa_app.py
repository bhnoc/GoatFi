"""QA regressions for goatfi/tui/app.py (findings app-01..10, oracle-01/02)."""
from __future__ import annotations

import asyncio
import dataclasses
import os
import time

os.environ["GOATFI_MOCK_FAST"] = "1"

from goatfi.__main__ import build_config, build_parser  # noqa: E402
from goatfi.backend.mock import MockBackend  # noqa: E402
from goatfi.config import load_config  # noqa: E402
from goatfi.models import StepStatus, Verdict  # noqa: E402

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "goatfi.example.yaml")


async def _wait(cond, pilot, timeout=60.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        await pilot.pause(0.05)


def _hook_scan(backend, mutate):
    orig = backend.scan
    calls = [0]

    async def scan():
        out = await orig()
        calls[0] += 1
        return mutate(out, calls[0])
    backend.scan = scan
    return calls


def _csv(tmp_path) -> str:
    p = tmp_path / "creds.csv"
    p.write_text("ssid,psk\nConfCenter,correct-horse-battery\nNowhere,whatever-pass\n")
    return str(p)


def _app(tmp_path, seed=1, cfg=None, **kw):
    from goatfi.tui.app import GoatFiApp
    if cfg is None:
        cfg = load_config(EXAMPLE)
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=seed)
    app = GoatFiApp(cfg, backend, mock=True, **kw)
    app.walk_idle_s = 0.3
    return app, backend


async def _scan(app, pilot):
    await _wait(app.ready.is_set, pilot)
    await pilot.press("s")
    await _wait(lambda: bool(app.scan_results) and not app.scanning, pilot)


# ── app-01: an AP interrupted by x is not recorded as tested ───────────────
async def test_app01_cancelled_ap_is_not_tested_and_runs_again(tmp_path):
    app, backend = _app(tmp_path)
    async with app.run_test(size=(200, 60)) as pilot:
        await _scan(app, pilot)
        await pilot.press("a")
        pipe = app.query_one("#pipeline")
        await _wait(lambda: app.testing is not None
                    and any(s.status == StepStatus.RUNNING for s in pipe.steps.values()), pilot, timeout=30)
        victim = app.testing
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=10)
        await pilot.pause(0.3)
        assert victim not in app.tested
        assert not any(r.target.bssid == victim for r in app.results)
        assert not app._queued_now()                     # the stopped walk did not requeue it
        await pilot.press("a")
        await _wait(lambda: victim in app.tested, pilot, timeout=60)
        assert app.tested[victim].failure_reason != "Cancelled"
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=10)
        await pilot.press("q")


async def test_app01_nearest_cancel_does_not_use_up_ssid(tmp_path):
    cfg = build_config(build_parser().parse_args(["--mock", "--csv", _csv(tmp_path)]))
    app, backend = _app(tmp_path, cfg=cfg)
    _hook_scan(backend, lambda s, n: [r for r in s if r.ssid != "Nowhere"])
    async with app.run_test(size=(200, 60)) as pilot:
        await _wait(app.ready.is_set, pilot)
        await pilot.press("a")
        await _wait(lambda: app.testing is not None, pilot, timeout=30)
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=10)
        await pilot.pause(0.3)
        assert not app.tested
        assert app._candidates()                         # ConfCenter still has its budget
        await pilot.press("a")
        await _wait(lambda: len(app.tested) == 1, pilot, timeout=60)
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=10)
        await pilot.press("q")


# ── app-02: shutdown is single, waits for the session, closes fully ────────
async def test_app02_double_quit_waits_for_full_close(tmp_path):
    app, backend = _app(tmp_path)
    log = []
    orig_close, orig_release, orig_td = backend.close, backend.release, backend.teardown

    async def close():
        log.append("close+")
        await asyncio.sleep(0.5)
        await orig_close()
        log.append("close-")

    async def release():
        log.append("release+")
        await asyncio.sleep(0.3)
        out = await orig_release()
        log.append("release-")
        return out

    async def teardown():
        log.append("td+")
        await asyncio.sleep(0.4)
        await orig_td()
        log.append("td-")
    backend.close, backend.release, backend.teardown = close, release, teardown

    async def body():
        async with app.run_test(size=(200, 60)) as pilot:
            await _scan(app, pilot)
            await pilot.press("a")
            await _wait(lambda: len(app.results) >= 1 and app.testing is not None, pilot, timeout=30)
            await pilot.press("q")
            await pilot.press("y")
            end = time.monotonic() + 10
            while app.running and time.monotonic() < end:
                await asyncio.sleep(0.02)
            if app.return_code is None:
                await pilot.press("q")                   # impatient second quit while closing
            end = time.monotonic() + 20
            while app.return_code is None and time.monotonic() < end:
                await asyncio.sleep(0.05)
    await asyncio.wait_for(body(), 90)
    assert app.closed
    assert "close-" in log and "release-" in log, log
    assert log.count("close+") == 1 and log.count("release+") == 1, log
    i = log.index("close+")
    assert log[:i].count("td+") == log[:i].count("td-"), log    # close never overlaps a teardown


# ── app-03: UI vendor selection is exact, not substring ───────────────────
async def test_app03_vendor_selection_exact(tmp_path):
    from textual.widgets import SelectionList
    app, _ = _app(tmp_path)
    async with app.run_test(size=(200, 60)) as pilot:
        await _scan(app, pilot)
        vendors = {r.vendor for r in app._candidates()}
        assert {"Cisco", "Cisco Meraki"} <= vendors
        sl = app.query_one("#vendors", SelectionList)
        sl.deselect("Cisco Meraki")
        await pilot.pause(0.2)
        vendors = {r.vendor for r in app._candidates()}
        assert "Cisco" in vendors and "Cisco Meraki" not in vendors
        assert not any(app.rows[b].vendor == "Cisco Meraki" for b in app.rows if b in app.checked)
        await pilot.press("q")


# ── app-04: nearest mode, a CSV SSID on the air but filtered out gets a row ─
async def test_app04_filtered_ssid_has_a_row(tmp_path):
    from textual.widgets import DataTable

    from goatfi.tui.app import FILTERED
    cfg = build_config(build_parser().parse_args(["--mock", "--csv", _csv(tmp_path)]))
    app, backend = _app(tmp_path, cfg=cfg)

    def weak(scan, n):
        return [dataclasses.replace(r, signal_dbm=-92.0) if r.ssid == "Nowhere" else r for r in scan]
    _hook_scan(backend, weak)
    async with app.run_test(size=(200, 60)) as pilot:
        await _scan(app, pilot)
        assert app.missing == [] and app.filtered == ["Nowhere"]
        tt = app.query_one("#targets", DataTable)
        assert "filtered" in str(tt.get_cell(FILTERED + "Nowhere", "status"))
        assert "filtered (signal/band/vendor)" in str(tt.get_cell(FILTERED + "Nowhere", "ap"))   # select-02
        assert "filtered 1" in app.progress_text()
        await pilot.press("q")


# ── app-05: vendors that show up later are ticked unless deselected ───────
async def test_app05_new_vendor_after_toggle_is_selected(tmp_path):
    from textual.widgets import SelectionList
    app, backend = _app(tmp_path)

    def add(scan, n):
        if n >= 2:
            base = next(r for r in scan if r.ssid == "ConfCenter")
            scan.append(dataclasses.replace(base, bssid="02:aa:bb:cc:dd:01", base_mac="02:aa:bb:cc:dd:00",
                                            vendor="Extreme", ap_name="EXT-1", signal_dbm=-40.0))
        return scan
    _hook_scan(backend, add)
    async with app.run_test(size=(200, 60)) as pilot:
        await _scan(app, pilot)
        sl = app.query_one("#vendors", SelectionList)
        sl.deselect("Ubiquiti")
        await pilot.pause(0.2)
        assert "Ubiquiti" not in {r.vendor for r in app._candidates()}
        app.run_worker(app._rescan("manual"), group="scan")
        await _wait(lambda: "02:aa:bb:cc:dd:01" in app.rows and not app.scanning, pilot, timeout=20)
        assert "02:aa:bb:cc:dd:01" in app.checked
        assert "Extreme" in sl.selected and "Ubiquiti" not in sl.selected
        assert "Ubiquiti" not in {r.vendor for r in app._candidates()}
        await pilot.press("q")


# ── app-06 / oracle-01: tiles count each AP once (latest result) ──────────
async def test_app06_tiles_latest_per_ap(tmp_path):
    from goatfi.tui.widgets import StatTile
    app, _ = _app(tmp_path)
    async with app.run_test(size=(200, 60)) as pilot:
        await _scan(app, pilot)
        await pilot.press("r")
        await _wait(lambda: app.running, pilot, timeout=10)
        await _wait(lambda: not app.running, pilot, timeout=120)
        n = len(app.tested)
        assert any(r.verdict == Verdict.BAD for r in app.tested.values())
        await pilot.press("T")
        await _wait(lambda: app.running, pilot, timeout=10)
        await _wait(lambda: not app.running, pilot, timeout=120)
        await pilot.pause(0.3)
        assert len(app.results) > n
        tiles = {k: app.query_one(f"#tile-{k}", StatTile).count for k in ("good", "warn", "bad", "skip")}
        assert sum(tiles.values()) == len(app.tested) == n
        assert tiles["bad"] == sum(r.verdict == Verdict.BAD for r in app.tested.values())
        await pilot.press("q")


# ── app-07: requeue that can't start leaves nothing behind ────────────────
async def test_app07_enqueue_refused_leaves_no_forced(tmp_path):
    from textual.widgets import DataTable
    app, backend = _app(tmp_path)
    async with app.run_test(size=(200, 60)) as pilot:
        await _scan(app, pilot)
        tt = app.query_one("#targets", DataTable)
        # busy scanning: t is refused and nothing lingers
        app.run_worker(app._rescan("manual"), group="scan")
        await _wait(lambda: app.scanning, pilot, timeout=5)
        await pilot.press("t")
        assert app.forced == [] and not app.running
        await _wait(lambda: not app.scanning, pilot, timeout=20)
        # an AP that is not on the air: refused, not kept for later
        b = tt.coordinate_to_cell_key(tt.cursor_coordinate).row_key.value
        app.on_air.discard(b)
        await pilot.press("t")
        await pilot.pause(0.2)
        assert app.forced == [] and not app.running
        await pilot.press("q")


# ── app-08: nearest walk idling with every SSID tested says so ────────────
async def test_app08_nearest_idle_hint(tmp_path):
    cfg = build_config(build_parser().parse_args(["--mock", "--csv", _csv(tmp_path)]))
    app, _ = _app(tmp_path, cfg=cfg)
    async with app.run_test(size=(200, 60)) as pilot:
        await _wait(app.ready.is_set, pilot)
        await pilot.press("a")
        await _wait(lambda: len(app.tested) == 2 and app._wait_until is not None, pilot, timeout=60)
        assert "every SSID tested" in app.progress_text()
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=10)
        await pilot.press("q")


# ── app-10: beacon strings can't break the goat panel ─────────────────────
async def test_app10_ap_name_sanitized_for_goat(tmp_path):
    from rich.cells import cell_len

    from goatfi.tui.goat import GoatWidget, render_frame
    app, backend = _app(tmp_path)
    evil = "AP\nINJECT\x1b[2J日本語日本語日本語ABC"
    _hook_scan(backend, lambda scan, n: [dataclasses.replace(r, ap_name=evil) for r in scan])
    async with app.run_test(size=(200, 60)) as pilot:
        await _scan(app, pilot)
        await pilot.press("a")
        await _wait(lambda: app.testing is not None, pilot, timeout=30)
        await pilot.pause(0.2)
        goat = app.query_one(GoatWidget)
        goat.flush()
        assert goat.scene.label and "\n" not in goat.scene.label and "\x1b" not in goat.scene.label
        lines = render_frame(60, 20, 3, goat.scene).to_text().plain.split("\n")
        assert len(lines) == 20
        assert all(cell_len(ln) == 60 for ln in lines), [cell_len(ln) for ln in lines]
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=10)
        await pilot.press("q")


# ── oracle-02: Results verdict is visible without horizontal scrolling ────
async def test_oracle02_results_verdict_column_early(tmp_path):
    from textual.widgets import DataTable
    app, _ = _app(tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await _wait(app.ready.is_set, pilot)
        rt = app.query_one("#results", DataTable)
        keys = [str(k.value) for k in rt.columns]
        assert keys.index("verdict") <= 2 and keys.index("ap") <= 4, keys
        await pilot.press("q")
