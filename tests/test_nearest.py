"""nearest_per_ssid / others_for_ssid / missing_ssids and the creds CSV loader."""
from goatfi.backend.select import missing_ssids, nearest_per_ssid, others_for_ssid, select_targets
from goatfi.config import Config, apply_creds_csv, load_config, load_creds_csv
from goatfi.models import Band, Credential, ScanResult, Security


def sr(bssid, ssid, sig, band=Band.GHZ_5, sec=Security.WPA2_PSK, base=None, vendor="Cisco"):
    return ScanResult(bssid=bssid, ssid=ssid, freq_mhz=5180 if band == Band.GHZ_5 else 2412,
                      channel=36 if band == Band.GHZ_5 else 1, band=band, signal_dbm=sig, security=sec,
                      vendor=vendor, base_mac=base or bssid[:-2] + "00")


SCAN = [
    sr("aa:00:00:00:01:01", "Conf", -60, base="aa:00:00:00:01:00"),
    sr("aa:00:00:00:01:02", "Conf", -55, Band.GHZ_2_4, base="aa:00:00:00:01:00"),
    sr("aa:00:00:00:01:03", "Conf", -58, Band.GHZ_2_4, base="aa:00:00:00:01:00"),  # same AP/band, weaker
    sr("aa:00:00:00:02:01", "Conf", -48, base="aa:00:00:00:02:00", vendor="Aruba"),
    sr("aa:00:00:00:03:01", "Conf", -90, base="aa:00:00:00:03:00"),                # too weak
    sr("aa:00:00:00:04:01", "Staff", -70, base="aa:00:00:00:04:00"),
    sr("aa:00:00:00:04:02", "Staff", -40, sec=Security.ENTERPRISE, base="aa:00:00:00:04:00"),
    sr("aa:00:00:00:05:01", "Corp", -40, sec=Security.ENTERPRISE, base="aa:00:00:00:05:00"),
    sr("aa:00:00:00:06:01", "Other", -30, base="aa:00:00:00:06:00"),
]


def cfg(**kw):
    c = Config(networks=[Credential("Staff", "x"), Credential("Conf", "y"), Credential("Corp", "z"),
                         Credential("Gone", "w")], min_signal_dbm=-75)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def test_nearest_per_ssid():
    got = nearest_per_ssid(SCAN, cfg())
    assert [(r.ssid, r.bssid) for r in got] == [("Staff", "aa:00:00:00:04:01"), ("Conf", "aa:00:00:00:02:01")]
    # vendor + band filters apply
    got = nearest_per_ssid(SCAN, cfg(vendors=["Cisco"], bands=["2.4"]))
    assert [(r.ssid, r.bssid) for r in got] == [("Conf", "aa:00:00:00:01:02")]


def test_select_targets_nearest_mode():
    assert select_targets(SCAN, cfg(mode="nearest")) == nearest_per_ssid(SCAN, cfg())
    assert len(select_targets(SCAN, cfg())) == 4      # survey: Staff + 3 Conf AP/bands


def test_others_for_ssid():
    got = others_for_ssid(SCAN, cfg(), "Conf", exclude_bssids=["AA:00:00:00:02:01"])
    assert [r.bssid for r in got] == ["aa:00:00:00:01:02", "aa:00:00:00:01:01"]
    # excluding the strongest of an AP/band lets the next BSSID of it through
    got = others_for_ssid(SCAN, cfg(), "Conf", exclude_bssids=["aa:00:00:00:02:01", "aa:00:00:00:01:02"])
    assert [r.bssid for r in got] == ["aa:00:00:00:01:03", "aa:00:00:00:01:01"]
    assert others_for_ssid(SCAN, cfg(), "Corp") == []


def test_missing_ssids():
    assert missing_ssids(SCAN, cfg()) == ["Gone"]
    assert missing_ssids([], cfg()) == ["Staff", "Conf", "Corp", "Gone"]


def test_creds_csv_variants(tmp_path):
    p = tmp_path / "c.csv"
    p.write_bytes("﻿ssid,psk\n# comment\nConf,secret1\n\nGuest,\n  Spaced , pw2 \nOnlySsid\n".encode())
    got = load_creds_csv(str(p))
    assert [(c.ssid, c.psk) for c in got] == [("Conf", "secret1"), ("Guest", None), ("Spaced", "pw2"),
                                              ("OnlySsid", None)]
    p.write_text("Conf,secret1\nStaff,s2\n")          # no header
    assert [(c.ssid, c.psk) for c in load_creds_csv(str(p))] == [("Conf", "secret1"), ("Staff", "s2")]
    p.write_text('SSID,Password\n"Comma, Inc","p,w"\n')  # header variant, quoted commas
    assert [(c.ssid, c.psk) for c in load_creds_csv(str(p))] == [("Comma, Inc", "p,w")]


def test_apply_creds_csv_and_yaml(tmp_path):
    (tmp_path / "creds.csv").write_text("ssid,psk\nA,1\nB,2\nA,3\n")
    c = apply_creds_csv(Config(networks=[Credential("old", "x")]), str(tmp_path / "creds.csv"))
    assert [(n.ssid, n.psk) for n in c.networks] == [("A", "3"), ("B", "2")]
    y = tmp_path / "g.yaml"
    y.write_text("creds_csv: creds.csv\nmode: nearest\nnetworks:\n  - ssid: old\n    psk: x\n")
    c = load_config(str(y))
    assert c.mode == "nearest" and [n.ssid for n in c.networks] == ["A", "B"]
    assert c.creds_csv == str(tmp_path / "creds.csv")


def test_example_files_load():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    c = load_config(str(root / "goatfi.example.yaml"))
    assert c.ping_count == 2 and c.test_http and c.mode == "survey"
    creds = load_creds_csv(str(root / "examples" / "creds.example.csv"))
    assert [x.ssid for x in creds] == ["ConfCenter", "ConfCenter-Staff", "ConfCenter-Guest"]
    assert creds[2].psk is None
