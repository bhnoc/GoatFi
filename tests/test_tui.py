"""TUI tests: pilot run in mock mode + goat rendering + quips."""
from __future__ import annotations

import asyncio
import os
import time

import pytest

os.environ["GOATFI_MOCK_FAST"] = "1"

from goatfi.backend.mock import MockBackend  # noqa: E402
from goatfi.config import load_config  # noqa: E402
from goatfi.models import Band, ScanResult, Security, Verdict  # noqa: E402
from goatfi.tui import quips  # noqa: E402
from goatfi.tui.goat import STATES, GoatWidget, Scene, render_frame  # noqa: E402
from goatfi.tui.quips import QuipPicker  # noqa: E402

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "goatfi.example.yaml")


async def _wait_for(cond, timeout: float = 60.0, pilot=None) -> None:
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out waiting for condition")
        if pilot is not None:
            await pilot.pause(0.05)
        else:
            await asyncio.sleep(0.05)


async def test_pilot_scan_and_run_all(tmp_path):
    from goatfi.tui.app import GoatFiApp
    from goatfi.tui.widgets import StatTile
    from textual.widgets import DataTable

    cfg = load_config(EXAMPLE)
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=1)
    app = GoatFiApp(cfg, backend, mock=True)
    async with app.run_test(size=(200, 60)) as pilot:
        await _wait_for(app.ready.is_set, pilot=pilot)
        await pilot.press("s")
        await _wait_for(lambda: bool(app.scan_results) and not app.scanning, pilot=pilot)
        targets = app.query_one("#targets", DataTable)
        expected = len(app._candidates())
        assert expected > 0
        # Targets lists only the selection (configured SSIDs etc.), not every BSSID heard
        assert targets.row_count == expected < len(app.scan_results)
        assert {r.ssid for r in app._candidates()} <= {n.ssid for n in cfg.networks}

        await pilot.press("r")                       # single pass: no rescans, ends by itself
        await _wait_for(lambda: app.running, timeout=10, pilot=pilot)
        await _wait_for(lambda: not app.running, timeout=120, pilot=pilot)
        await pilot.pause(0.2)

        results = app.query_one("#results", DataTable)
        assert results.row_count == expected == app.session_done == len(app.results)
        # tested targets stay in the table, ticked, with their verdict
        assert targets.row_count == expected and app.checked >= set(app.tested)
        assert "tested %d" % expected in app.progress_text()
        tiles = sum(app.query_one(f"#tile-{k}", StatTile).count for k in ("good", "warn", "bad", "skip"))
        assert tiles == results.row_count
        assert app.query_one("#tile-bad", StatTile).count == sum(r.verdict == Verdict.BAD for r in app.results)

        # results were exported as they arrived
        csvs = list(tmp_path.glob("*.csv"))
        assert len(csvs) == 1
        assert len(csvs[0].read_text().strip().splitlines()) == expected + 1

        goat = app.query_one(GoatWidget)
        goat.flush()
        assert goat.scene.state == "done"
        assert goat.scene.dumpster == app.query_one("#tile-bad", StatTile).count

        await pilot.press("q")
    assert app.closed


def _scene(state: str, t: int = 0, **kw) -> Scene:
    return Scene(state=state, state_t=t, label="AP-LOBBY-02", vendor="Aruba",
                 band_info="5G ch36 80MHz", step_label="DHCP", quip="Yummy Wifi!", **kw)


@pytest.mark.parametrize("state", STATES)
def test_goat_renders_each_state(state):
    for t in (0, 3, 9, 15, 30, 60):
        c = render_frame(70, 18, t, _scene(state, t))
        text = c.plain()
        assert text.strip()
        assert "AP-LOBBY-02" in text            # AP ID always visible
        assert c.to_text().plain.count("\n") == 17
    # small sizes don't crash
    assert render_frame(10, 5, 0, _scene(state)).plain().strip()


def test_goat_thinking_has_arcs_and_hoof():
    frames = [render_frame(70, 18, f, _scene("thinking", f)).plain() for f in range(20)]
    assert any("((•))" in f for f in frames)
    assert all("▄" in f or "▀▄" in f for f in frames)


def test_goat_fail_drops_ap_into_dumpster():
    puck = "╭────┸────╮"
    frames = [render_frame(70, 18, t, _scene("fail", t, dumpster=1)).plain() for t in range(0, 40)]
    assert puck in frames[0]                     # still hanging, wobbling
    assert all("DUMPSTER" in f for f in frames)
    assert any("X _ X" in f or "X_X" in f for f in frames[8:14])   # falling
    assert puck not in frames[-1]                # gone into the bin
    assert "x1" in frames[-1]
    assert any("SLAM!" in f for f in frames)
    assert any("BAAAAA" in f for f in frames)


def test_goat_pass_chomp():
    frames = [render_frame(70, 18, t, _scene("pass", t)).plain() for t in range(0, 30)]
    assert any("CHOMP!" in f for f in frames[:14])
    assert any("(((" in f for f in frames[:14])
    assert any("♥" in f for f in frames[14:])


def test_goat_widget_queue_and_dumpster():
    g = GoatWidget(seed=3)
    target = ScanResult(bssid="aa:bb:cc:dd:ee:01", ssid="X", freq_mhz=5180, channel=36,
                        band=Band.GHZ_5, signal_dbm=-50, security=Security.WPA2_PSK,
                        vendor="Cisco", ap_name="HALL-A-AP01", chan_width_mhz=80)
    g.set_target(target)
    g.set_state("thinking", step_label="Assoc/PSK")
    g.set_state("fail", fail_step="assoc", detail="WRONG_KEY")
    g.set_state("thinking", step_label="DHCP")      # queued: fail animation holds
    assert g.scene.state == "fail"
    assert "BAAAAA" in g.scene.quip
    g.flush()
    assert g.scene.state == "thinking"
    assert g.scene.ap_gone                       # mount empty until next target
    g.set_target(target)
    assert not g.scene.ap_gone and g.scene.arrive_t == 0
    assert g.scene.dumpster == 1
    assert g.scene.label == "HALL-A-AP01"
    assert g.scene.band_info == "5G ch36 80MHz"


def test_quip_pools():
    for name, pool in quips.BUCKETS.items():
        assert len(pool) >= 40, name
        assert len(set(pool)) == len(pool), name
    assert "Yummy Wifi!" in quips.PASS
    assert "Signals go Brrrrrrrr!" in quips.THINKING
    assert all("BAAAAA" in q or "BAAAa" in q for q in quips.FAIL)
    assert all("BAAAAAaaaad" in q for qs in quips.FAIL_BY_STEP.values() for q in qs)
    assert "Wrong PSK? BAAAAAaaaad!" in quips.FAIL_BY_STEP["WRONG_KEY"]


def test_quip_picker_never_repeats():
    qp = QuipPicker(seed=42)
    prev = None
    for i in range(2000):
        bucket = list(quips.BUCKETS)[i % 3 if i % 50 else 0]
        q = qp.pick(bucket)
        assert q and q != prev
        prev = q
    for _ in range(300):
        q = qp.fail("dhcp", "timeout")
        assert q != prev and "BAAA" in q
        prev = q
