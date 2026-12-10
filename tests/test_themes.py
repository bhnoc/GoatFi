"""Themes: shift+D stegosaurus, shift+S sheep (name tag l34n), shift+G back to the goat."""
from __future__ import annotations

import os
import time

import pytest

os.environ["GOATFI_MOCK_FAST"] = "1"

from goatfi.backend.mock import MockBackend  # noqa: E402
from goatfi.config import Config, load_config  # noqa: E402
from goatfi.tui import quips  # noqa: E402
from goatfi.tui.goat import (  # noqa: E402
    D_HIT, SHEEP_TAG, STATES, THEMES, GoatWidget, Scene, _dino_tail_phase, render_frame, retitle,
)
from goatfi.tui.quips import QuipPicker  # noqa: E402

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "goatfi.example.yaml")
SIZES = [(44, 14), (50, 16), (58, 18), (70, 18), (100, 30), (10, 5)]
PUCK = "╭────┸────╮"


async def _wait(cond, pilot, timeout=60.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        await pilot.pause(0.05)


def _scene(theme: str, state: str, t: int = 0, **kw) -> Scene:
    return Scene(state=state, state_t=t, label="HALL-A-AP02", vendor="Cisco", band_info="5G ch44",
                 step_label="Assoc/PSK", quip="hello", theme=theme, **kw)


# ── rendering ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("state", STATES)
def test_every_theme_renders_every_phase_at_every_size(theme, state):
    for w, h in SIZES:
        for t in (0, 1, 3, 5, 8, 11, 13, 14, 15, 18, 22, 26, 30, 35, 39, 45, 60):
            c = render_frame(w, h, t, _scene(theme, state, t, dumpster=1 if state == "fail" else 0))
            text = c.plain()
            lines = c.to_text().plain.split("\n")
            assert text.strip()
            assert len(lines) == max(h, 14)
            assert all(len(ln) == max(w, 44) for ln in lines)     # never wider than the canvas
            if w >= 58:
                assert "HALL-A-AP02" in text


@pytest.mark.parametrize("state", STATES)
def test_every_sheep_frame_wears_the_l34n_tag(state):
    assert SHEEP_TAG == "l34n"
    for w, h in SIZES:
        for t in range(0, 60):
            text = render_frame(w, h, t, _scene("sheep", state, t, dumpster=1)).plain()
            assert "l34n" in text, (w, h, state, t)


def test_dino_slaps_the_ap_off_the_ceiling_before_the_dumpster():
    frames = [render_frame(70, 18, t, _scene("dino", "fail", t, dumpster=1)).plain() for t in range(0, 44)]
    hit = next(i for i, f in enumerate(frames) if "THWACK!" in f)
    binned = next(i for i, f in enumerate(frames) if "x1" in f)
    assert _dino_tail_phase(hit) == "hit" and hit == D_HIT
    assert any(_dino_tail_phase(t) in ("wind", "swing") for t in range(hit))      # the tail winds up first
    assert all(PUCK in f for f in frames[:hit])                                   # still on the ceiling
    assert hit < binned                                                            # slap, then the bin
    assert PUCK not in frames[-1]
    assert any("SLAM!" in f for f in frames[binned:])
    assert any("RAWR" in f or "RAAAW" in f for f in frames[binned:])


def test_dino_and_sheep_look_like_themselves():
    goat = render_frame(70, 18, 2, _scene("goat", "idle", 2)).plain()
    dino = render_frame(70, 18, 2, _scene("dino", "idle", 2)).plain()
    sheep = render_frame(70, 18, 2, _scene("sheep", "idle", 2)).plain()
    assert len({goat, dino, sheep}) == 3
    thinking = [render_frame(70, 18, f, _scene("dino", "thinking", f)).plain() for f in range(20)]
    assert any("((•))" in f for f in thinking)                    # beaming arcs
    chomp = [render_frame(70, 18, t, _scene("dino", "pass", t)).plain() for t in range(30)]
    assert any("CHOMP!" in f for f in chomp[:14])
    fail = [render_frame(70, 18, t, _scene("sheep", "fail", t, dumpster=1)).plain() for t in range(40)]
    assert any("BAAAAA" in f for f in fail) and any("SLAM!" in f for f in fail)


def test_goat_is_still_the_default():
    assert Scene().theme == "goat"
    plain = Scene(state="idle", label="X")
    assert render_frame(70, 18, 4, plain).plain() == render_frame(70, 18, 4, Scene(state="idle", label="X",
                                                                                  theme="goat")).plain()
    assert QuipPicker().theme == "goat"
    assert render_frame(70, 18, 4, Scene(state="idle", label="X", theme="nonsense")).plain() == \
        render_frame(70, 18, 4, plain).plain()


# ── quips ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("theme,yell", [("dino", "RAAAWR"), ("sheep", "BAAAAAaaaad")])
def test_themed_quips(theme, yell):
    buckets, fail, by_step = quips.THEME_QUIPS[theme]
    assert set(buckets) == set(quips.BUCKETS)
    for name, pool in buckets.items():
        assert len(pool) >= 15 and len(set(pool)) == len(pool), name
        assert all(len(q) <= 70 for q in pool)
    assert set(by_step) == set(quips.FAIL_BY_STEP)
    assert all(yell in q for q in fail)
    assert all(yell in q for pool in by_step.values() for q in pool)
    p = QuipPicker(seed=1, theme=theme)
    assert all(yell in p.fail("assoc", "WRONG_KEY (4-way handshake failed)") for _ in range(20))
    assert p.pick("pass") in buckets["pass"]
    assert p.pick("no-such-bucket")                               # falls back like the goat


def test_quip_puns():
    assert "Ewe got Wi-Fi!" in quips.SHEEP_PASS and "Shear brilliance!" in quips.SHEEP_PASS
    assert any("Extinction-level" in q for q in quips.DINO_FAIL)
    assert any("thagomizer" in q.lower() for q in quips.DINO_FAIL)


def test_goat_quips_unchanged_by_theme_support():
    a, b = QuipPicker(seed=7), QuipPicker(seed=7, theme="goat")
    seq = ["idle", "scanning", "thinking", "pass", "warn", "done", "setup"]
    assert [a.pick(s) for s in seq] == [b.pick(s) for s in seq]
    assert all(a.pick(s) in quips.BUCKETS[s] for s in seq)


def test_widget_set_theme_swaps_quip_title_and_hold():
    g = GoatWidget(seed=3)
    g.border_title = "🐐 the goat"
    g.set_state("fail", fail_step="assoc", detail="WRONG_KEY")
    assert "BAAAAA" in g.scene.quip
    g.set_theme("dino")
    assert g.scene.theme == g.quips.theme == "dino"
    assert "RAAAWR" in g.scene.quip                                # the yell re-picked in dino voice
    assert g.border_title == "🦕 the stegosaurus"
    g.set_theme("sheep")
    assert g.border_title == "🐑 the sheep" and "BAAAAAaaaad" in g.scene.quip
    g.set_theme("goat")
    assert g.border_title == "🐐 the goat"
    assert retitle("🐐 setup", "dino") == "🦕 setup"


# ── app: D / S / G ─────────────────────────────────────────────────────────
def _main_goat(app) -> GoatWidget:
    return app.default_screen.query_one("#goat", GoatWidget)


async def test_pilot_d_s_g_switch_themes(tmp_path):
    from textual.widgets import Static

    from goatfi.tui.app import GoatFiApp

    cfg = load_config(EXAMPLE)
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=1)
    scans = []
    real_scan = backend.scan

    async def counting_scan(*a, **kw):
        scans.append(1)
        return await real_scan(*a, **kw)
    backend.scan = counting_scan
    app = GoatFiApp(cfg, backend, mock=True)
    async with app.run_test(size=(200, 60)) as pilot:
        await _wait(lambda: app.iface_ready, pilot)
        await _wait(lambda: not app.scanning, pilot)
        goat = _main_goat(app)
        top = app.query_one("#topbar", Static)
        assert app.creature == goat.scene.theme == "goat"
        assert goat.border_title == "🐐 the goat"

        seen = []
        for key in "DDSSDSDSS":
            await pilot.press(key)
            seen.append(app.creature)
            assert goat.scene.theme == app.creature
        assert seen == ["dino", "goat", "sheep", "goat", "dino", "sheep", "dino", "sheep", "goat"]

        await pilot.press("D")
        assert goat.border_title == "🦕 the stegosaurus"
        assert app.has_class("-creature-dino") and not app.has_class("-creature-sheep")
        assert "🦕" in str(top.render()) and "DINO MODE" in str(top.render())
        await pilot.press("G")                                    # D -> G: goat
        assert app.creature == goat.scene.theme == "goat"
        assert goat.border_title == "🐐 the goat" and not app.has_class("-creature-dino")
        assert "DINO MODE" not in str(top.render())
        await pilot.press("S")
        assert goat.border_title == "🐑 the sheep" and app.has_class("-creature-sheep")
        await pilot.press("G")                                    # S -> G: goat
        assert app.creature == "goat"
        await pilot.press("G")                                    # G on the goat: still the goat
        assert app.creature == goat.scene.theme == "goat"

        # a modal: its title follows the theme, capitals typed into its Input stay there
        from textual.widgets import Input

        from goatfi.tui.screens import LocationScreen
        await pilot.press("D", "l")
        await _wait(lambda: isinstance(app.screen, LocationScreen), pilot)
        assert "stegosaurus standing?" in str(app.screen.query_one("#location-title").render())
        inp = app.screen.query_one(Input)
        await pilot.press("ctrl+a", *"Dock DSG")
        assert inp.value.endswith("Dock DSG") and app.creature == "dino"
        await pilot.press("escape")
        await _wait(lambda: not isinstance(app.screen, LocationScreen), pilot)
        await pilot.press("G")

        # the other keys still do their jobs
        keys = {b.key: b.action for b in app.BINDINGS}
        assert keys["T"] == "retest_bad" and keys["s"] == "scan" and keys["D"] == "app.creature('dino')"
        assert all(not b.priority for b in app.BINDINGS if b.key in ("D", "S", "G"))
        before = len(scans)
        await pilot.press("S")
        await pilot.press("s")                                    # lowercase s still scans
        await _wait(lambda: len(scans) > before, pilot, timeout=5)
        assert app.creature == "sheep"
        await _wait(lambda: not app.scanning, pilot)
        await pilot.press("q")


async def test_pilot_theme_on_wizard_carries_over_and_inputs_keep_capitals(tmp_path):
    from textual.widgets import Input, Static

    from goatfi.tui.app import GoatFiApp
    from goatfi.tui.wizard import WizardScreen

    cfg = Config()
    cfg.output_dir = str(tmp_path)
    app = GoatFiApp(cfg, MockBackend(cfg, seed=1), mock=True, wizard=True,
                    wizard_save_path=str(tmp_path / "goatfi.yaml"))
    async with app.run_test(size=(170, 46)) as pilot:
        await _wait(lambda: isinstance(app.screen, WizardScreen), pilot)
        wiz = app.screen
        await _wait(lambda: bool(wiz.summaries) and not wiz.scanning, pilot)
        wgoat = wiz.query_one("#wiz-goat", GoatWidget)
        await pilot.press("D")                                    # on the wizard (table focused)
        assert app.creature == wgoat.scene.theme == _main_goat(app).scene.theme == "dino"
        assert wgoat.border_title == "🦕 setup"
        assert "🦕" in str(wiz.query_one("#wiz-topbar", Static).render())
        assert "stegosaurus test?" in str(wiz.query_one("#wiz-ssid-help", Static).render())
        first = wiz.summaries[0].ssid
        await pilot.press("enter")
        await _wait(lambda: wiz.step == 1, pilot)
        await pilot.press("enter")
        await _wait(lambda: wiz.step == 2, pilot)
        await pilot.pause(0.1)
        psk = wiz._psk_inputs[first]
        assert isinstance(app.focused, Input) and app.focused is psk
        await pilot.press(*"pass-DSG-word")                       # capitals go into the PSK field
        assert psk.value == "pass-DSG-word"
        assert app.creature == "dino"
        await pilot.press("enter")                                # -> location input
        await pilot.pause(0.1)
        assert isinstance(app.focused, Input)
        await pilot.press(*"Stage GDS")
        assert wiz.query_one("#wiz-location", Input).value.endswith("Stage GDS")
        await pilot.press("enter")
        await _wait(lambda: wiz.step == 3, pilot)
        assert app.creature == "dino"
        app.walk_idle_s = 0.3
        await pilot.press("enter")                                # Start
        await _wait(lambda: not isinstance(app.screen, WizardScreen), pilot)
        goat = _main_goat(app)
        assert app.creature == goat.scene.theme == "dino"         # carried over to the main screen
        assert goat.border_title == "🦕 the stegosaurus"
        assert app.has_class("-creature-dino")
        assert cfg.networks[0].psk == "pass-DSG-word"
        await _wait(lambda: app.running, pilot, timeout=10)
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=60)
        await pilot.press("q")


async def test_pilot_theme_on_iface_picker(tmp_path):
    from textual.widgets import Static

    from goatfi.tui.app import GoatFiApp
    from goatfi.tui.ifaces import IfaceScreen, TakeoverConfirmScreen

    cfg = Config()
    cfg.output_dir = str(tmp_path)
    app = GoatFiApp(cfg, MockBackend(cfg, seed=1), mock=True, wizard=True, pick_iface=True,
                    creature="sheep")
    async with app.run_test(size=(170, 46)) as pilot:
        await _wait(lambda: isinstance(app.screen, IfaceScreen), pilot)
        scr = app.screen
        await _wait(lambda: bool(scr.ifaces) and not scr.loading_ifaces, pilot)
        igoat = scr.query_one("#if-goat", GoatWidget)
        assert igoat.scene.theme == "sheep" and igoat.border_title == "🐑 setup"
        assert "🐑" in str(scr.query_one("#if-topbar", Static).render())
        await pilot.press("S")                                    # S again: back to the goat
        assert app.creature == igoat.scene.theme == "goat" and igoat.border_title == "🐐 setup"
        await pilot.press("D")
        await pilot.press("enter")
        await _wait(lambda: isinstance(app.screen, TakeoverConfirmScreen), pilot)
        title = str(app.screen.query_one("#takeover-title").render())
        assert title.startswith("🦕") and "Take over" in title
        await pilot.press("G")                                    # works on the modal too
        assert str(app.screen.query_one("#takeover-title").render()).startswith("🐐")
        assert _main_goat(app).scene.theme == "goat"
        await pilot.press("n")
        await pilot.press("q")
