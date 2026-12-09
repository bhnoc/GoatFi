# Contributing to GoatFi 🐐

Thanks for stopping by! GoatFi started as a one-conference tool. It gets better every time someone points it at
a new venue, a new vendor's APs, or a new distro. Issues, pull requests, venue war stories and goat art are all
welcome.

## Good first contributions

- **Vendor fingerprints.** Does GoatFi show your APs as "Unknown", or miss their hostnames? Capture a scan
  (`sudo iw dev wlan0 scan -u > my_vendor.txt`), remove anything private, add it under `tests/fixtures/`, and
  teach `goatfi/backend/identify.py` to recognize it.
- **More quips.** `goatfi/tui/quips.py`. Keep them friendly.
- **Distro support.** Fedora, Arch, Raspberry Pi OS: package names for `goatfi.sh`, DHCP client quirks,
  iwd/systemd-networkd handover.
- **New test steps.** IPv6, a TCP port check, throughput, roaming. Add a `StepId`, implement it in the runner
  and both backends, and add tests.
- **Goat art.** `goatfi/tui/goat.py`. More frames, more feelings. Then refresh the README screenshots with `.venv/bin/python scripts/screenshot.py shots 200 0.5` and copy the best frames into `docs/img/`.

## Dev setup

No radio or root needed. Everything below runs on macOS or Linux:

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q                 # the whole suite runs offline, no root
.venv/bin/goatfi --mock             # fake venue with planted failures
GOATFI_MOCK_FAST=1 .venv/bin/goatfi --mock --headless -c goatfi.example.yaml   # quick end-to-end table
```

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) explains how it fits together. In short: `scanparse` →
`identify` → `select` choose the targets. `runner` walks each target through the steps using a `Backend`
(`linux` for real, `mock` for practice). The Textual app in `goatfi/tui/` draws it all.

## Ground rules

- **Tests first for bug fixes.** Write a test that fails, then fix it. Tests never need root or network.
- **Keep the Linux backend honest.** Use native tools, not NetworkManager, while testing. Never touch an interface
  GoatFi didn't take over, and always clean up: processes, routes, rules, and NetworkManager management state.
- **Never log or export PSKs.**
- **Keep it friendly.** Be kind in issues and reviews. The goat is watching.

## Pull requests

1. Fork, branch, make your change, run `pytest -q`.
2. Describe what you changed and how you tested it. If you ran it on real hardware, say what hardware.
3. Small PRs get merged faster.

By contributing, you agree your work is released under the project's [MIT License](LICENSE).
