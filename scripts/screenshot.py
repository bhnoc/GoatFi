"""Regenerate the README screenshots from the mock venue (no radio, no root).

    .venv/bin/python scripts/screenshot.py [out_dir] [count] [interval_s]

Starts a walk in mock mode and saves an SVG of the screen every interval_s seconds (default 2) as
goatfi-NN.svg. Pick the best frame(s) and copy them to docs/img/.
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from goatfi.backend.mock import MockBackend  # noqa: E402
from goatfi.config import load_config  # noqa: E402
from goatfi.tui.app import GoatFiApp  # noqa: E402


async def main(out: Path, count: int, interval: float) -> None:
    out.mkdir(parents=True, exist_ok=True)
    cfg = load_config(str(ROOT / "goatfi.example.yaml"))
    cfg.output_dir = tempfile.mkdtemp(prefix="goatfi-shot-")
    cfg.location = "Hall B"
    app = GoatFiApp(cfg, MockBackend(cfg, seed=1), mock=True)
    async with app.run_test(size=(170, 48)) as pilot:
        while not app.ready.is_set():
            await pilot.pause(0.1)
        await pilot.press("s")
        while not app.scan_results or app.scanning:
            await pilot.pause(0.1)
        await pilot.press("a")
        for i in range(count):
            await pilot.pause(interval)
            path = out / f"goatfi-{i:02d}.svg"
            app.save_screenshot(filename=path.name, path=str(path.parent))
            print(path)


if __name__ == "__main__":
    os.environ.setdefault("GOATFI_MOCK_FAST", "0")
    asyncio.run(main(Path(sys.argv[1] if len(sys.argv) > 1 else "shots"),
                     int(sys.argv[2]) if len(sys.argv) > 2 else 20,
                     float(sys.argv[3]) if len(sys.argv) > 3 else 2.0))
