# Contributing to GoatFi

GoatFi was written for one conference on one kind of hardware (mostly Arista APs, Ubuntu 24.04, a couple of
Intel and MediaTek cards). It'll get better as more people run it at other venues. If something breaks, or it
doesn't know your gear, please open an issue. If you can fix it, even better.

## Where help is most useful

Vendor detection. If your APs show up as "Unknown", or without their names, grab a scan with
`sudo iw dev wlan0 scan -u > scan.txt`. Strip out networks that aren't yours and open an issue with it. To fix it
yourself, put the sample in `tests/fixtures/` and teach `goatfi/backend/identify.py` to recognize it.

Other distros. `goatfi.sh` assumes apt. Package names for Fedora, Arch or Raspberry Pi OS would help, and so would
reports on how the iwd or systemd-networkd handover behaves. I've only really tested NetworkManager.

New checks: IPv6, a TCP port check, throughput, something for roaming. A new check needs a `StepId`, an
implementation in the runner and in both backends, and tests.

The goat (and the stegosaurus and the sheep). Quips live in `goatfi/tui/quips.py` and the animation in
`goatfi/tui/goat.py`. A new creature is very welcome. If you change how it
looks, regenerate the README screenshots with `.venv/bin/python scripts/screenshot.py shots 200 0.5` and copy the
best frames into `docs/img/`.

## Setting up

You don't need a Wi-Fi card or root to work on GoatFi. This works on macOS and Linux:

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q            # runs offline, no root (takes a few minutes)
.venv/bin/goatfi --mock        # the pretend venue
GOATFI_MOCK_FAST=1 .venv/bin/goatfi --mock --headless -c goatfi.example.yaml
```

Roughly how it works: `scanparse`, `identify` and `select` turn an `iw` scan into a list of targets. `runner`
takes each target through the checks using a backend (`linux` for real hardware, `mock` for the fake venue). The
Textual app in `goatfi/tui/` draws everything. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) has more detail.

## A few rules

- If you're fixing a bug, add a test that fails without your fix.
- Tests can't need root or network access.
- On real hardware, GoatFi should only ever touch the interface it took over, and it has to put back everything
  it changed (processes, routes, rules, NetworkManager state) when it exits.
- PSKs don't get logged or exported.

## Pull requests

Fork it, branch, make the change, and run `pytest -q`. In the PR, say what you changed and how you tested it. If
you tried it on real hardware, mention the card and the APs. Small PRs are easier to review and get merged
faster.

Contributions are released under the [MIT License](LICENSE), same as the rest of the project.
