"""QA sweep 2 regressions for the TUI app."""
from __future__ import annotations

import asyncio
import os

os.environ.setdefault("GOATFI_MOCK_FAST", "1")

import pytest  # noqa: E402

from tests.test_qa_app import _app, _scan, _wait  # noqa: E402

pytestmark = pytest.mark.asyncio


# ── s2-app-01: x watchdog / quit grace never cancel the runner's own teardown ──
async def _slow_teardown_app(tmp_path):
    app, backend = _app(tmp_path)
    log = []
    orig_td = backend.teardown

    async def teardown():
        log.append("td-start")
        try:
            await asyncio.sleep(6)
            await orig_td()
        except asyncio.CancelledError:
            log.append("td-CANCELLED")
            raise
        log.append("td-done")
    backend.teardown = teardown
    return app, log


async def test_s2_app01_x_watchdog_lets_teardown_finish(tmp_path):
    app, log = await _slow_teardown_app(tmp_path)
    async with app.run_test(size=(200, 60)) as pilot:
        await _scan(app, pilot)
        await pilot.press("a")
        await _wait(lambda: app.testing is not None, pilot, timeout=30)
        await pilot.press("x")
        await _wait(lambda: not app.running, pilot, timeout=30)
        assert "td-CANCELLED" not in log, log
        assert log and log[-1] == "td-done", log
        await pilot.press("q")


async def test_s2_app01_quit_after_x_does_not_cancel_teardown_twice(tmp_path):
    app, log = await _slow_teardown_app(tmp_path)
    async with app.run_test(size=(200, 60)) as pilot:
        await _scan(app, pilot)
        await pilot.press("a")
        await _wait(lambda: app.testing is not None, pilot, timeout=30)
        await pilot.press("x")
        await _wait(lambda: "td-start" in log, pilot, timeout=10)
        await asyncio.sleep(1)
        await pilot.press("q")
        await pilot.press("y")
        await _wait(lambda: app.return_code is not None, pilot, timeout=40)
    assert "td-CANCELLED" not in log, log
    assert "td-done" in log, log
