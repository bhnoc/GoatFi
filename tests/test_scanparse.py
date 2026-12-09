from pathlib import Path

import pytest

from goatfi.backend.scanparse import (
    RawScanResult, freq_to_band, freq_to_channel, parse_iw_scan, unescape_ssid,
)
from goatfi.models import Band, ScanResult, Security

FX = Path(__file__).parent / "fixtures"


def load(name: str) -> dict[str, ScanResult]:
    return {r.bssid: r for r in parse_iw_scan((FX / name).read_text())}


@pytest.mark.parametrize("freq,band,ch", [
    (2412, Band.GHZ_2_4, 1), (2437, Band.GHZ_2_4, 6), (2484, Band.GHZ_2_4, 14),
    (5180, Band.GHZ_5, 36), (5500, Band.GHZ_5, 100), (5825, Band.GHZ_5, 165), (5885, Band.GHZ_5, 177),
    (5935, Band.GHZ_6, 2), (5955, Band.GHZ_6, 1), (5975, Band.GHZ_6, 5), (6115, Band.GHZ_6, 33),
    (7115, Band.GHZ_6, 233), (5180.0, Band.GHZ_5, 36),
])
def test_freq_helpers(freq, band, ch):
    assert freq_to_band(freq) == band
    assert freq_to_channel(freq) == ch


def test_unescape_ssid():
    assert unescape_ssid("Caf\\xc3\\xa9 Guest") == "Café Guest"
    assert unescape_ssid("\\x20lead") == " lead"
    assert unescape_ssid("back\\x5cslash") == "back\\slash"
    assert unescape_ssid("\\x00\\x00\\x00") == ""
    assert unescape_ssid("") == ""


def test_cisco_basic_fields():
    rs = load("iw_cisco.txt")
    assert len(rs) == 5
    r = rs["70:f3:5a:12:34:40"]
    assert isinstance(r, RawScanResult) and isinstance(r, ScanResult)
    assert (r.ssid, r.freq_mhz, r.channel, r.band) == ("CorpNet", 2437, 6, Band.GHZ_2_4)
    assert r.signal_dbm == -54.0
    assert r.security == Security.WPA2_PSK and not r.pmf_required
    assert r.wifi_gen == "Wi-Fi 4" and r.chan_width_mhz == 20 and r.spatial_streams == 3
    assert r.vendor_ie_ouis == ["00:40:96"]
    eids = [e for e, _ in r.ies]
    assert 133 in eids and 221 in eids


def test_associated_header_and_float_freq():
    rs = load("iw_cisco.txt")
    r = rs["70:f3:5a:12:34:50"]          # "freq: 5180.0"
    assert r.freq_mhz == 5180 and r.channel == 36 and r.band == Band.GHZ_5
    assert r.wifi_gen == "Wi-Fi 5" and r.chan_width_mhz == 80 and r.spatial_streams == 4
    assert r.security == Security.WPA2_PSK           # PSK + FT/PSK


def test_open_and_enterprise():
    rs = load("iw_cisco.txt")
    assert rs["70:f3:5a:12:34:41"].security == Security.OPEN
    assert rs["70:f3:5a:12:34:52"].security == Security.ENTERPRISE


def test_transition_mode_and_escaped_ssid():
    rs = load("iw_aruba.txt")
    r = rs["24:de:c6:aa:bb:c0"]
    assert r.security == Security.WPA2_WPA3 and not r.pmf_required
    assert r.wifi_gen == "Wi-Fi 6" and r.spatial_streams == 2 and r.chan_width_mhz == 80
    assert rs["24:de:c6:aa:bb:c1"].ssid == "Café Guest"
    assert rs["24:de:c6:aa:bb:d0"].band == Band.GHZ_2_4


def test_sae_6ghz_he():
    rs = load("iw_mist_6ghz.txt")
    r = rs["5c:5b:35:a1:b2:c0"]
    assert r.band == Band.GHZ_6 and r.channel == 5
    assert r.security == Security.WPA3_SAE and r.pmf_required
    assert r.wifi_gen == "Wi-Fi 6E"
    assert r.chan_width_mhz == 80              # from "6 GHz Operation Information" width code 2
    assert (201, b"\x00\x00\x00") in r.ies     # unknown IE kept raw


def test_vht_160_and_hidden_ssid_and_wpa1():
    rs = load("iw_ubiquiti.txt")
    assert rs["7a:45:58:11:22:34"].chan_width_mhz == 160   # 80 + seg2 != 0
    assert rs["02:aa:bb:cc:dd:ee"].ssid == ""
    assert rs["78:45:58:11:22:33"].security == Security.WPA2_PSK   # WPA + RSN PSK
    assert rs["78:45:58:11:22:33"].vendor_ie_ouis == ["00:15:6d", "00:27:22"]


def test_old_iw_raw_extension_ies_eht():
    (r,) = parse_iw_scan((FX / "iw_oldiw_eht.txt").read_text())
    assert r.wifi_gen == "Wi-Fi 7"
    assert r.chan_width_mhz == 320
    assert r.spatial_streams == 2
    assert r.security == Security.WPA3_SAE and r.pmf_required


def test_last_seen_and_garbage_tolerance():
    text = (
        "garbage line before any BSS\n"
        "BSS 00:11:22:33:44:55(on wlan0)\n"
        "\tfreq: 2412\n"
        "\tsignal: -40.00 dBm\n"
        "\tlast seen: 2000 ms ago\n"
        "\tcapability: ESS Privacy (0x0011)\n"
        "\tSSID: wep\n"
        "\tUnknown IE (133):\n"
        "BSS 66:77:88:99:aa:bb(on wlan0)\n"      # no freq -> dropped
        "\tSSID: nofreq\n"
    )
    rs = parse_iw_scan(text)
    assert len(rs) == 1
    r = rs[0]
    assert r.security == Security.OTHER       # WEP-ish: privacy, no RSN/WPA
    assert r.wifi_gen is None and r.chan_width_mhz is None
    assert parse_iw_scan("") == []


def test_rsn_owe_and_suite_b():
    base = "BSS 00:11:22:33:44:55(on wlan0)\n\tfreq: 5180\n\tSSID: x\n\tcapability: ESS Privacy (0x0011)\n"
    owe = base + "\tRSN:\t * Version: 1\n\t\t * Authentication suites: OWE\n"
    sb = base + "\tRSN:\t * Version: 1\n\t\t * Authentication suites: IEEE 802.1X/SUITE-B-192\n"
    sae_ext = base + "\tRSN:\t * Version: 1\n\t\t * Authentication suites: SAE FT/SAE SAE-EXT-KEY\n"
    assert parse_iw_scan(owe)[0].security == Security.OTHER
    assert parse_iw_scan(sb)[0].security == Security.ENTERPRISE
    assert parse_iw_scan(sae_ext)[0].security == Security.WPA3_SAE
