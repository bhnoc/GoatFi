"""QA regression gates: wizard-01..07,10 and oracle-05."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

os.environ["GOATFI_MOCK_FAST"] = "1"

import yaml  # noqa: E402

from goatfi.__main__ import build_config, build_parser, main, run_headless  # noqa: E402
from goatfi.backend.mock import MockBackend  # noqa: E402
from goatfi.config import Config, load_config  # noqa: E402
from goatfi.models import Credential  # noqa: E402
from goatfi.tui.wizard import WizardResult, apply_result, save_config  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def test_wizard01_goatfi_sh_relative_paths(tmp_path):
    (tmp_path / "rel.csv").write_text("ConfCenter,abc12345\n")
    env = dict(os.environ, GOATFI_MOCK_FAST="1", PATH=f"{Path(sys.executable).parent}:{os.environ['PATH']}")
    # fake venv entry so the launcher doesn't try to install: use a copy of the script in a stub repo
    repo = tmp_path / "repo"
    (repo / ".venv/bin").mkdir(parents=True)
    (repo / "goatfi.sh").write_text((ROOT / "goatfi.sh").read_text())
    stub = repo / ".venv/bin/goatfi"
    stub.write_text('#!/bin/sh\nfor a in "$@"; do echo "ARG:$a"; done\n')
    stub.chmod(0o755)
    run = lambda *a: subprocess.run(["bash", str(repo / "goatfi.sh"), *a], cwd=tmp_path, env=env,
                                    capture_output=True, text=True)
    out = run("--mock", "--csv", "rel.csv", "-c", "c.yaml").stdout
    assert f"ARG:{tmp_path}/rel.csv" in out and f"ARG:{tmp_path}/c.yaml" in out
    out = run("--mock", "--iface", "wlan1", "rel.csv").stdout        # .csv not first
    assert "ARG:--csv" in out and f"ARG:{tmp_path}/rel.csv" in out
    r = run("--mock", "nothere.csv")
    assert r.returncode == 2 and "file not found" in r.stderr


def test_wizard02_save_keeps_unlisted_settings(tmp_path):
    cfg = Config(networks=[Credential("X", "12345678")], http_url="http://captive.example/",
                 test_http=False, ping_count=5, ping_interval_s=0.25, ping_wait_s=2.0,
                 dhcp_dns_fail_is_warn=True)
    p = save_config(cfg, str(tmp_path / "goatfi.yaml"), include_psk=True)
    back = load_config(str(p))
    assert (back.http_url, back.test_http, back.ping_count, back.ping_interval_s, back.ping_wait_s,
            back.dhcp_dns_fail_is_warn) == ("http://captive.example/", False, 5, 0.25, 2.0, True)


def test_wizard02_overwrite_writes_bak(tmp_path):
    p = tmp_path / "goatfi.yaml"
    p.write_text("# my comment\nssh_extra: 1\n")
    save_config(Config(), str(p), include_psk=False)
    assert (tmp_path / "goatfi.yaml.bak").read_text() == "# my comment\nssh_extra: 1\n"


def test_wizard03_manual_pick_replaces_csv(tmp_path):
    csvf = tmp_path / "c.csv"
    csvf.write_text("Old,12345678\n")
    cfg = Config(creds_csv=str(csvf), mode="nearest", networks=[Credential("Old", "12345678")])
    apply_result(cfg, WizardResult(networks=[Credential("X", "12345678")], vendors=[], ouis=[], location="",
                                   scan=[], save_path=None, include_psk=True))
    assert cfg.creds_csv is None and cfg.mode == "survey"
    p = save_config(cfg, str(tmp_path / "g.yaml"), include_psk=True)
    back = load_config(str(p))
    assert [c.ssid for c in back.networks] == ["X"] and back.mode == "survey"


def test_wizard04_csv_error_handled(tmp_path, monkeypatch):
    import csv
    from goatfi.tui import wizard
    monkeypatch.setattr(wizard, "load_creds_csv", lambda p: (_ for _ in ()).throw(csv.Error("field too big")))
    notes = []
    w = wizard.WizardScreen.__new__(wizard.WizardScreen)
    w.notify = lambda m, **k: notes.append(m)
    assert w._load_csv(str(tmp_path / "x.csv")) is False
    assert notes and "Can't read" in notes[0]


def test_wizard04_main_csv_error(tmp_path, capsys):
    p = tmp_path / "c.yaml"
    p.write_text("networks:\n  - ssid: X\n    psk: 12345678\n")
    big = tmp_path / "big.csv"
    big.write_text("X," + "a" * 200000 + "\n")
    rc = main(["--mock", "--headless", "-c", str(p), "--csv", str(big)])
    assert rc == 2 and "config error" in capsys.readouterr().err


def test_wizard05_csv_short_psk_warns(tmp_path):
    from goatfi.tui import wizard
    csvf = tmp_path / "s.csv"
    csvf.write_text("ConfCenter,abc\nGood,12345678\n")
    notes = []
    w = wizard.WizardScreen.__new__(wizard.WizardScreen)
    w.notify = lambda m, **k: notes.append(m)
    w.scanning = False
    w.summaries = []
    w.query_one = lambda *a, **k: type("E", (), {"remove_class": lambda s, c: None})()
    w._show_step = lambda n: None
    assert w._load_csv(str(csvf)) is True
    assert any("ConfCenter" in n and "invalid" in n for n in notes)
    assert not any("Good" in n and "invalid" in n for n in notes)


def test_wizard06_friendly_config_errors(tmp_path, capsys):
    cases = {"bad.yaml": "networks: [1\n", "nossid.yaml": "networks:\n - psk: x\n",
             "str.yaml": "networks:\n - just-a-string\n"}
    for name, text in cases.items():
        p = tmp_path / name
        p.write_text(text)
        assert main(["--mock", "--headless", "-c", str(p)]) == 2
        assert "config error" in capsys.readouterr().err


def test_wizard06_int_psk_coerced(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("networks:\n - ssid: X\n   psk: 12345678\n - ssid: Open\n")
    cfg = build_config(build_parser().parse_args(["-c", str(p)]))
    assert cfg.networks[0].psk == "12345678" and cfg.networks[1].psk is None


def test_wizard07_no_tty_tui_refused(capsys, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    assert main(["--mock", "--csv", str(ROOT / "tests" / "nonexistent-ok.csv")]) == 2  # config error first is fine
    rc = main(["--mock"])
    assert rc == 2 and "needs a terminal" in capsys.readouterr().err


def test_wizard10_headless_wizard_fails_before_takeover(capsys, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    cfg = Config()
    be = MockBackend(cfg, seed=1)
    calls = []
    orig = be.take_over

    async def spy(name):
        calls.append(name)
        return await orig(name)
    be.take_over = spy
    rc = asyncio.run(run_headless(cfg, be, mock=True, wizard=True, pick_iface=True))
    assert rc == 2 and calls == []


def test_oracle05_headless_table_has_ssid_column(capsys, tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("networks:\n - ssid: ConfCenter\n   psk: 12345678\noutput_dir: %s\n" % tmp_path)
    rc = main(["--mock", "--headless", "--iface", "wlan0", "-c", str(p), "--seed", "1", "--mode", "survey"])
    out = capsys.readouterr().out
    hdr = next(l for l in out.splitlines() if "Location" in l and "AP" in l)
    assert "SSID" in hdr
