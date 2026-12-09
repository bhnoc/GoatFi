import dataclasses
from pathlib import Path

from goatfi.backend.identify import (
    aerohive_ie_name, aruba_ie_name, cisco_ie133_name, extract_ap_name, identify,
    is_locally_administered, load_oui_db, lookup_oui, nibble_base,
)
from goatfi.backend.scanparse import parse_iw_scan
from goatfi.models import Band, ScanResult, Security

FX = Path(__file__).parent / "fixtures"


def ident(name: str) -> dict[str, ScanResult]:
    return {r.bssid: r for r in identify(parse_iw_scan((FX / name).read_text()))}


def mk(bssid, ssid="CorpNet", band=Band.GHZ_5, sig=-50.0, ouis=()):
    return ScanResult(bssid=bssid, ssid=ssid, freq_mhz=5180, channel=36, band=band,
                      signal_dbm=sig, security=Security.WPA2_PSK, vendor_ie_ouis=list(ouis))


def test_oui_db_offline_and_normalized():
    db = load_oui_db()
    assert len(db) > 1000
    assert lookup_oui("00:0b:86:00:00:01", db) == "Aruba (HPE)"
    assert lookup_oui("70:F3:5A:00:00:00", db) == "Cisco"
    assert lookup_oui("e0:55:3d:00:00:00", db) == "Cisco Meraki"
    assert lookup_oui("78:45:58:00:00:00", db) == "Ubiquiti"
    assert lookup_oui("5c:5b:35:00:00:00", db) == "Juniper Mist"
    assert lookup_oui("00:13:92:00:00:00", db) == "Ruckus"
    assert lookup_oui("00:09:0f:00:00:00", db) == "Fortinet"


def test_mac_helpers():
    assert is_locally_administered("02:00:00:00:00:00")
    assert is_locally_administered("e2:55:3d:7a:12:41")
    assert not is_locally_administered("e0:55:3d:7a:12:41")
    assert nibble_base("70:f3:5a:12:34:4f") == "70:f3:5a:12:34:40"


def test_name_parsers():
    p = bytes.fromhex("00008f000f00ff035900") + b"LOBBY-AP01".ljust(16, b"\0") + b"\0\0\0\x2a"
    assert cisco_ie133_name(p) == "LOBBY-AP01"
    assert cisco_ie133_name(b"\0" * 5) is None
    assert cisco_ie133_name(bytes(10) + b"\0" * 16) is None
    assert aruba_ie_name(b"\x03\x00ap-1") == "ap-1"
    assert aruba_ie_name(b"\x01\x03\x00") is None
    assert aerohive_ie_name(b"\x00\x21\x05hive1") == "hive1"
    assert extract_ap_name([(221, b"\x00\x0b\x86\x03\x00ap-9")]) == "ap-9"
    assert extract_ap_name([(221, b"\x00\x50\xf2\x03\x00zz")]) is None


def test_cisco_ie133_names_and_grouping():
    rs = ident("iw_cisco.txt")
    lobby = [r for r in rs.values() if r.ap_name == "LOBBY-AP01"]
    assert len(lobby) == 4
    assert {r.base_mac for r in lobby} == {"70:f3:5a:12:34:40"}   # 2.4 and 5 GHz radios merged by name
    assert {r.vendor for r in rs.values()} == {"Cisco"}
    assert {r.vendor_source for r in rs.values()} == {"oui+ie"}
    assert rs["b4:e9:b0:aa:10:20"].ap_name == "WAREHOUSE-AP7"


def test_aruba_name_and_hpe_oui():
    rs = ident("iw_aruba.txt")
    assert all(r.ap_name == "aruba-2f-12" for r in rs.values())
    assert all(r.vendor == "Aruba (HPE)" and r.vendor_source == "oui+ie" for r in rs.values())
    assert len({r.base_mac for r in rs.values()}) == 1


def test_ubiquiti_la_grouped_with_ga():
    rs = ident("iw_ubiquiti.txt")
    assert rs["7a:45:58:11:22:33"].base_mac == rs["78:45:58:11:22:33"].base_mac == "78:45:58:11:22:30"
    assert rs["7a:45:58:11:22:34"].base_mac == "78:45:58:11:22:30"   # LA bit cleared
    assert rs["7a:45:58:11:22:33"].vendor == "Ubiquiti"
    unknown = rs["02:aa:bb:cc:dd:ee"]
    assert unknown.vendor is None and unknown.vendor_source is None
    assert unknown.base_mac == "00:aa:bb:cc:dd:e0"


def test_meraki_la_bssids_find_base():
    rs = ident("iw_meraki.txt")
    assert {r.base_mac for r in rs.values()} == {"e0:55:3d:7a:12:40"}
    assert all(r.vendor == "Cisco Meraki" for r in rs.values())
    assert all(r.vendor_source == "oui+ie" for r in rs.values())


def test_meraki_la_without_ie_still_resolved_by_infra_search():
    (r,) = identify([mk("e6:55:3d:7a:12:41")])
    assert r.vendor == "Cisco Meraki" and r.base_mac == "e0:55:3d:7a:12:40"


def test_ie_only_and_conflicts():
    # unknown OUI, strong IE -> ie
    (r,) = identify([mk("00:00:00:aa:bb:cc", ouis=["00:13:92"])])
    assert (r.vendor, r.vendor_source) == ("Ruckus", "ie")
    # Ubiquiti OUI but only the weak Cisco CCX IE -> keep OUI
    (r,) = identify([mk("78:45:58:aa:bb:cc", ouis=["00:40:96"])])
    assert (r.vendor, r.vendor_source) == ("Ubiquiti", "oui")
    # Extreme OUI + Aerohive IE -> more specific name, both sources
    (r,) = identify([mk("00:19:77:aa:bb:cc", ouis=["00:19:77"])])
    assert (r.vendor, r.vendor_source) == ("Extreme (Aerohive)", "oui+ie")
    # chipset/standards IEs never identify
    (r,) = identify([mk("02:00:00:aa:bb:cc", ouis=["00:50:f2", "00:10:18", "50:6f:9a"])])
    assert r.vendor is None


def test_identify_is_pure_and_keeps_preset_fields():
    src = parse_iw_scan((FX / "iw_cisco.txt").read_text())
    before = [dataclasses.asdict(r) for r in src]
    out = identify(src)
    assert [dataclasses.asdict(r) for r in src] == before
    assert out[0] is not src[0] and hasattr(out[0], "ies")
    preset = mk("70:f3:5a:00:00:01")
    preset.vendor, preset.vendor_source, preset.ap_name = "Mocked", "oui", "MOCK-1"
    (r,) = identify([preset])
    assert (r.vendor, r.ap_name) == ("Mocked", "MOCK-1")


def test_wifi_gen_6e_and_7():
    assert ident("iw_mist_6ghz.txt")["5c:5b:35:a1:b2:c0"].wifi_gen == "Wi-Fi 6E"
    assert ident("iw_oldiw_eht.txt")["94:b4:0f:01:02:03"].wifi_gen == "Wi-Fi 7"
