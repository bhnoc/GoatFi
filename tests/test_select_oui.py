"""OUI filter + ssids_present / ouis_present (setup wizard helpers)."""
from pathlib import Path

import pytest

from goatfi.backend.identify import identify
from goatfi.backend.scanparse import parse_iw_scan
from goatfi.backend.select import oui_of, ouis_present, select_targets, ssids_present
from goatfi.config import Config, load_config, normalize_oui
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


@pytest.mark.parametrize("raw", ["00:3A:98", "00-3a-98", "003a98", "00:3a:98:11:22:33", " 00.3a.98 "])
def test_normalize_oui(raw):
    assert normalize_oui(raw) == "00:3a:98"


def test_normalize_oui_rejects_garbage():
    with pytest.raises(ValueError):
        normalize_oui("zz")


def test_load_config_normalizes_ouis(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("ouis: ['70-F3-5A', 'E0553D']\n")
    assert load_config(str(p)).ouis == ["70:f3:5a", "e0:55:3d"]


def test_oui_uses_base_mac_then_bssid():
    v = venue()
    la = next(r for r in v if r.bssid.startswith("e2:55:3d"))     # Meraki LA BSSID
    assert la.base_mac and oui_of(la) == la.base_mac[:8] == "e0:55:3d"


def test_oui_filter_alone():
    v = venue()
    t = select_targets(v, cfg(networks=[Credential("CorpNet", "x")], ouis=["70:f3:5a"]))
    assert t and {oui_of(r) for r in t} == {"70:f3:5a"}


def test_oui_filter_is_or_with_vendors():
    v = venue()
    base = cfg(networks=[Credential("CorpNet", "x")])
    aruba = select_targets(v, cfg(networks=base.networks, vendors=["aruba"]))
    lobby = select_targets(v, cfg(networks=base.networks, ouis=["70:f3:5a"]))
    both = select_targets(v, cfg(networks=base.networks, vendors=["aruba"], ouis=["70:f3:5a"]))
    assert {r.bssid for r in both} == {r.bssid for r in aruba} | {r.bssid for r in lobby}
    # no vendors + no ouis = everything
    assert len(select_targets(v, base)) >= len(both)


def test_oui_filter_accepts_unnormalized_values():
    v = venue()
    a = select_targets(v, cfg(ouis=["70-F3-5A"]))
    b = select_targets(v, cfg(ouis=["70:f3:5a"]))
    assert a == b and a


def test_ssids_present():
    s = {x.ssid: x for x in ssids_present(venue())}
    assert "" not in s                                    # hidden excluded
    corp = s["CorpNet"]
    assert corp.n_aps >= 2 and corp.n_bssids >= corp.n_aps
    assert corp.bands == sorted(corp.bands, key=["2.4", "5", "6"].index)
    assert corp.best_signal_dbm == max(r.signal_dbm for r in venue() if r.ssid == "CorpNet")
    ent = [x for x in s.values() if Security.ENTERPRISE in x.securities]
    assert all(x.enterprise == all(sec == Security.ENTERPRISE for sec in x.securities) for x in ent)
    order = ssids_present(venue())
    assert [x.n_aps for x in order] == sorted((x.n_aps for x in order), reverse=True)


def test_ouis_present_scoped_to_ssids_and_flags_la():
    v = venue()
    m = ouis_present(v, ["CorpNet"])
    assert m
    corp = [r for r in v if r.ssid == "CorpNet"]
    assert sum(n for lst in m.values() for _, n, _ in lst) == len(corp)
    meraki = m.get("Cisco Meraki")
    assert meraki and any(la for _, _, la in meraki)          # e2:/ea: BSSIDs are LA
    assert ("e0:55:3d" in {o for o, _, _ in meraki})
    every = ouis_present(v)
    assert sum(n for lst in every.values() for _, n, _ in lst) == len(v)
    assert "Unknown" in every                                  # unidentified kept, pickable
