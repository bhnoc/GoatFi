"""QA sweep 2 (s2-core) regressions."""
import os
import pytest
from goatfi import config as cfgmod
from goatfi.config import load_config, load_creds_csv
from goatfi.tui import wizard


def rows(tmp_path, text):
    p = tmp_path / "c.csv"
    p.write_text(text, encoding="utf-8")
    return [(c.ssid, c.psk) for c in load_creds_csv(str(p))]


def test_01_trailing_empty_columns(tmp_path):
    assert rows(tmp_path, "foo,barbarbar,,,\r\n") == [("foo", "barbarbar")]


def test_01_header_with_extra_columns_skipped(tmp_path):
    assert rows(tmp_path, "ssid,psk,notes\nfoo,barbarbar,x\n") == [("foo", "barbarbar")]
    assert rows(tmp_path, "SSID,Password,,\r\nfoo,barbarbar,,\r\n") == [("foo", "barbarbar")]


def test_01_notes_column_ignored(tmp_path):
    assert rows(tmp_path, "foo,barbarbar,lobby AP\n") == [("foo", "barbarbar")]


def test_01_quoted_psk_with_commas(tmp_path):
    assert rows(tmp_path, 'foo,"pa,ss,word"\n') == [("foo", "pa,ss,word")]


def test_01_unquoted_trimmed(tmp_path):
    assert rows(tmp_path, "MySSID, mypassword\n") == [("MySSID", "mypassword")]


def test_05_unicode_line_separators_not_split(tmp_path):
    assert rows(tmp_path, "foo,pa ss\nbar,x\u0085y\n") == [("foo", "pa ss"), ("bar", "x\u0085y")]


def test_04_null_scalars_use_default(tmp_path):
    y = tmp_path / "g.yaml"
    y.write_text("location:\noutput_dir:\nmode:\n")
    c = load_config(str(y))
    d = cfgmod.Config()
    assert (c.location, c.output_dir, c.mode) == (d.location, d.output_dir, d.mode)


def test_04_bad_timeouts_and_inf(tmp_path):
    y = tmp_path / "g.yaml"
    for body in ("timeouts: [1]\n", "timeouts:\n  foo_s: 1\n", "retries: .inf\n"):
        y.write_text(body)
        with pytest.raises(ValueError, match="config key|timeouts"):
            load_config(str(y))


def _cfg():
    return cfgmod.Config()


def test_03_bak_keeps_original_across_saves(tmp_path):
    p = tmp_path / "goatfi.yaml"
    p.write_text("# my comments\niface: wlan1\nweird: 1\n")
    wizard.save_config(_cfg(), str(p), False)
    wizard.save_config(_cfg(), str(p), False)
    assert (tmp_path / "goatfi.yaml.bak").read_text().startswith("# my comments")


def test_02_bak_chowned_to_sudo_user(tmp_path, monkeypatch):
    p = tmp_path / "goatfi.yaml"
    p.write_text("# mine\n")
    calls = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "fchown", lambda fd, u, g: calls.append((u, g)))
    monkeypatch.setenv("SUDO_UID", "501")
    monkeypatch.setenv("SUDO_GID", "20")
    wizard.save_config(_cfg(), str(p), False)
    assert calls == [(501, 20), (501, 20)]   # .bak and config
