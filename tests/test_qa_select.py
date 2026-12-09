"""Regression tests for the select QA findings (select-01..11)."""
import warnings

import pytest

from goatfi.backend.select import filtered_ssids, missing_ssids, nearest_per_ssid, others_for_ssid, select_targets
from goatfi.config import Config, apply_creds_csv, load_config, load_creds_csv
from goatfi.models import Band, Credential, ScanResult, Security


def sr(bssid, ssid, sig=-50, sec=Security.WPA2_PSK, band=Band.GHZ_5, base=None):
    return ScanResult(bssid=bssid, ssid=ssid, freq_mhz=5180, channel=36, band=band, signal_dbm=sig,
                      security=sec, vendor="Cisco", base_mac=base or bssid[:-2] + "00")


def yaml_cfg(tmp_path, text):
    p = tmp_path / "c.yaml"
    p.write_text(text)
    return load_config(str(p))


def csv_file(tmp_path, text):
    p = tmp_path / "c.csv"
    p.write_text(text)
    return str(p)


def test_01_other_security_not_candidate():
    scan = [sr("aa:00:00:00:00:01", "OweNet", sec=Security.OTHER)]
    c = Config(networks=[Credential("OweNet", None)])
    assert nearest_per_ssid(scan, c) == []
    assert select_targets(scan, c) == []
    assert filtered_ssids(scan, c) == ["OweNet"]


def test_02_filtered_ssids_reported():
    scan = [sr("aa:00:00:00:00:01", "Weak", -80), sr("aa:00:00:00:01:01", "Ok", -50)]
    c = Config(networks=[Credential("Weak", "x"), Credential("Gone", "x"), Credential("Ok", "x")])
    assert missing_ssids(scan, c) == ["Gone"]
    assert filtered_ssids(scan, c) == ["Weak"]


def test_03_vendors_scalar_coerced(tmp_path):
    c = yaml_cfg(tmp_path, "vendors: Cisco\nouis: 00:3a:98\nbands: 5\n")
    assert c.vendors == ["Cisco"]
    assert c.ouis == ["00:3a:98"]
    assert c.bands == ["5"]


def test_04_numeric_types_checked(tmp_path):
    assert yaml_cfg(tmp_path, 'min_signal_dbm: "-70"\n').min_signal_dbm == -70.0
    assert yaml_cfg(tmp_path, "min_signal_dbm: -70\n").min_signal_dbm == -70.0
    assert isinstance(yaml_cfg(tmp_path, "min_signal_dbm: -70\n").min_signal_dbm, float)
    with pytest.raises(ValueError, match="min_signal_dbm"):
        yaml_cfg(tmp_path, "min_signal_dbm: loud\n")
    with pytest.raises(ValueError, match="one_per_ap_band"):
        yaml_cfg(tmp_path, "one_per_ap_band: [1]\n")
    with pytest.raises(ValueError, match="timeouts.assoc_s"):
        yaml_cfg(tmp_path, "timeouts:\n  assoc_s: soon\n")


def test_05_bands_scalar_clear_error(tmp_path):
    assert yaml_cfg(tmp_path, "bands: 5\n").bands == ["5"]
    with pytest.raises(ValueError, match="bands"):
        yaml_cfg(tmp_path, "bands: {a: 1}\n")


def test_06_unquoted_comma_in_psk(tmp_path):
    # superseded (s2-core-01): standard CSV; extra columns ignored, a comma PSK must be quoted
    out = load_creds_csv(csv_file(tmp_path, 'HomeNet,pa,ss,word\nQ,"pa,ss,word"\n'))
    assert [(c.ssid, c.psk) for c in out] == [("HomeNet", "pa"), ("Q", "pa,ss,word")]


def test_07_psk_spaces_kept(tmp_path):
    out = load_creds_csv(csv_file(tmp_path, 'Spaced,"  two words  "\nBlank,"   "\nOpen\n'))
    assert out[0].psk == "  two words  "
    assert out[1].psk is None and out[2].psk is None


def test_07b_unquoted_trimmed_quoted_kept(tmp_path):
    out = load_creds_csv(csv_file(tmp_path, 'MySSID, mypassword\nA,"  pass  "\n"  SSID ",pass\nHomeNet, pa,ss ,word\n'))
    assert [(c.ssid, c.psk) for c in out] == [("MySSID", "mypassword"), ("A", "  pass  "),
                                              ("  SSID ", "pass"), ("HomeNet", "pa")]


def test_08_ssid_edge_spaces_kept(tmp_path):
    out = load_creds_csv(csv_file(tmp_path, 'ssid,psk\n" Spaced Net ",pw123456\n'))
    assert [(c.ssid, c.psk) for c in out] == [(" Spaced Net ", "pw123456")]


def test_09_duplicate_ssid_warns(tmp_path):
    p = csv_file(tmp_path, "DupNet,first111\nDupNet,second22\n")
    with pytest.warns(UserWarning, match="DupNet"):
        cfg = apply_creds_csv(Config(), p)
    assert cfg.networks[0].psk == "second22"


def test_10_others_honors_one_per_ap_band():
    scan = [sr("aa:00:00:00:00:10", "N", -50, base="aa:00:00:00:00:00"),
            sr("aa:00:00:00:00:11", "N", -55, base="aa:00:00:00:00:00")]
    assert len(others_for_ssid(scan, Config(networks=[Credential("N", "x")]), "N")) == 1
    c = Config(networks=[Credential("N", "x")], one_per_ap_band=False)
    assert len(others_for_ssid(scan, c, "N")) == 2


def test_11_yaml_networks_plus_csv_warns(tmp_path):
    csvp = csv_file(tmp_path, "CsvNet,csvpsk1\n")
    (tmp_path / "c.yaml").write_text(f"networks:\n  - ssid: YamlNet\n    psk: abc12345\ncreds_csv: {csvp}\n")
    with pytest.warns(UserWarning, match="creds_csv"):
        cfg = load_config(str(tmp_path / "c.yaml"))
    assert [c.ssid for c in cfg.networks] == ["CsvNet"]
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        (tmp_path / "d.yaml").write_text(f"creds_csv: {csvp}\n")
        load_config(str(tmp_path / "d.yaml"))
