from pathlib import Path

from goatfi.backend.identify import identify
from goatfi.backend.scanparse import parse_iw_scan
from goatfi.backend.select import group_aps, select_targets, vendors_present
from goatfi.config import Config
from goatfi.models import Credential, Security

FX = Path(__file__).parent / "fixtures"


def venue():
    out = []
    for f in sorted(FX.glob("iw_*.txt")):
        out += parse_iw_scan(f.read_text())
    return identify(out)


def cfg(**kw) -> Config:
    c = Config()
    c.min_signal_dbm = -100
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def test_group_aps():
    groups = {g.group_id: g for g in group_aps(venue())}
    lobby = groups["70:f3:5a:12:34:40"]
    assert lobby.ap_name == "LOBBY-AP01" and lobby.vendor == "Cisco" and len(lobby.radios) == 4
    assert [r.band.value for r in lobby.radios] == ["2.4", "2.4", "5", "5"]
    assert len(groups["e0:55:3d:7a:12:40"].radios) == 4
    assert len(groups["78:45:58:11:22:30"].radios) == 3


def test_select_configured_ssids_one_per_ap_band():
    t = select_targets(venue(), cfg(networks=[Credential("CorpNet", "secret")]))
    assert all(r.ssid == "CorpNet" for r in t)
    keys = [(r.base_mac, r.band) for r in t]
    assert len(keys) == len(set(keys))
    meraki5 = [r for r in t if r.vendor == "Cisco Meraki" and r.band.value == "5"]
    assert [r.bssid for r in meraki5] == ["e2:55:3d:7a:12:41"]   # strongest of e2 (-57) / ea (-80)
    # sorted by vendor
    vendors = [r.vendor or "Unknown" for r in t]
    assert vendors == sorted(vendors, key=str.lower)


def test_select_all_bssids_when_not_one_per_ap():
    t = select_targets(venue(), cfg(networks=[Credential("CorpNet", "x")], one_per_ap_band=False))
    assert "ea:55:3d:7a:12:41" in {r.bssid for r in t}


def test_select_excludes_enterprise_and_hidden_when_no_networks():
    t = select_targets(venue(), cfg())
    assert t
    assert all(r.security != Security.ENTERPRISE for r in t)
    assert all(r.ssid for r in t)
    assert "Café Guest" in {r.ssid for r in t}


def test_select_bands_signal_vendor_filters():
    v = venue()
    t = select_targets(v, cfg(bands=["6"]))
    assert t and all(r.band.value == "6" for r in t)
    t = select_targets(v, cfg(min_signal_dbm=-56))
    assert t and all(r.signal_dbm >= -56 for r in t)
    t = select_targets(v, cfg(vendors=["aruba", "MERAKI"]))
    assert {r.vendor for r in t} == {"Aruba (HPE)", "Cisco Meraki"}
    t = select_targets(v, cfg(vendors=["cisco"]))
    assert {r.vendor for r in t} == {"Cisco", "Cisco Meraki"}
    t = select_targets(v, cfg(vendors=["Unknown"]))     # hidden SSID is the only unknown -> dropped
    assert t == []


def test_vendor_filter_unknown_matches_unidentified():
    v = venue()
    hidden = next(r for r in v if r.vendor is None)
    hidden.ssid = "Mystery"
    t = select_targets(v, cfg(vendors=["unknown"]))
    assert [r.ssid for r in t] == ["Mystery"]


def test_vendors_present_counts_physical_aps():
    vp = dict(vendors_present(venue()))
    assert vp["Cisco"] == 2
    assert vp["Cisco Meraki"] == 1
    assert vp["Aruba (HPE)"] == 2
    assert vp["Unknown"] == 1
    counts = [c for _, c in vendors_present(venue())]
    assert counts == sorted(counts, reverse=True)
