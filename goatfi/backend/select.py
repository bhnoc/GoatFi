"""Target selection: group BSSIDs into physical APs and pick what to test.

All functions are pure; they expect ScanResults that went through identify() (base_mac
filled) but fall back to the BSSID when base_mac is missing.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

from goatfi.config import Config, normalize_oui
from goatfi.models import APGroup, Band, ScanResult, Security

UNKNOWN_VENDOR = "Unknown"
_BAND_ORDER = {Band.GHZ_2_4: 0, Band.GHZ_5: 1, Band.GHZ_6: 2}


def _vendor(r: ScanResult) -> str:
    return r.vendor or UNKNOWN_VENDOR


def _group_key(r: ScanResult) -> str:
    return r.base_mac or r.bssid


def _norm_band(b: object) -> str:
    s = str(getattr(b, "value", b)).lower().replace("ghz", "").replace(" ", "").strip()
    return {"2": "2.4", "24": "2.4", "2.4": "2.4", "5": "5", "6": "6"}.get(s, s)


def _sort_key(r: ScanResult) -> tuple:
    return (_vendor(r).lower(), (r.ap_name or _group_key(r)).lower(), _group_key(r),
            _BAND_ORDER.get(r.band, 9), r.ssid, r.bssid)


def group_aps(scan: list[ScanResult]) -> list[APGroup]:
    groups: dict[str, APGroup] = {}
    for r in scan:
        gid = _group_key(r)
        g = groups.get(gid)
        if g is None:
            g = groups[gid] = APGroup(group_id=gid, vendor=r.vendor, ap_name=r.ap_name)
        g.vendor = g.vendor or r.vendor
        g.ap_name = g.ap_name or r.ap_name
        g.radios.append(r)
    for g in groups.values():
        g.radios.sort(key=lambda r: (_BAND_ORDER.get(r.band, 9), r.ssid, r.bssid))
    return sorted(groups.values(), key=lambda g: (
        (g.vendor or UNKNOWN_VENDOR).lower(), (g.ap_name or g.group_id).lower(), g.group_id))


def _vendor_ok(r: ScanResult, wanted: list[str]) -> bool:
    if not wanted:
        return True
    v = _vendor(r).lower()
    return any(w.strip().lower() in v for w in wanted if w.strip())


def oui_of(r: ScanResult) -> str:
    """OUI ("aa:bb:cc") of the physical AP: base MAC if known, else the BSSID."""
    return _group_key(r).lower()[:8]


def is_locally_administered(mac: str) -> bool:
    try:
        return bool(int(mac[:2], 16) & 0x02)
    except ValueError:
        return False


def _vendor_stage_ok(r: ScanResult, cfg: Config) -> bool:
    ouis = getattr(cfg, "ouis", None) or []
    if not cfg.vendors and not ouis:
        return True
    if cfg.vendors and _vendor_ok(r, cfg.vendors):
        return True
    if ouis:
        wanted = set()
        for o in ouis:
            try:
                wanted.add(normalize_oui(o))
            except ValueError:
                continue
        return oui_of(r) in wanted
    return False


def _candidates(scan: list[ScanResult], cfg: Config) -> list[ScanResult]:
    """Configured SSIDs (any non-hidden one if none), bands, min signal, vendors/OUIs; no 802.1X."""
    ssids = {c.ssid for c in cfg.networks}
    bands = {_norm_band(b) for b in cfg.bands}
    keep: list[ScanResult] = []
    for r in scan:
        if ssids:
            if r.ssid not in ssids:
                continue
        elif not r.ssid:
            continue
        if r.security in (Security.ENTERPRISE, Security.OTHER):  # OTHER (WEP/OWE/unknown) can't be tried as WPA-PSK
            continue
        if bands and r.band.value not in bands:
            continue
        if r.signal_dbm < cfg.min_signal_dbm:
            continue
        if not _vendor_stage_ok(r, cfg):
            continue
        keep.append(r)
    return keep


def _one_per_ap_band(rs: list[ScanResult]) -> list[ScanResult]:
    best: dict[tuple, ScanResult] = {}
    for r in rs:
        k = (_group_key(r), r.band, r.ssid)
        cur = best.get(k)
        if cur is None or r.signal_dbm > cur.signal_dbm:
            best[k] = r
    return list(best.values())


def select_targets(scan: list[ScanResult], cfg: Config) -> list[ScanResult]:
    """Filter by configured SSIDs, bands, min signal and vendors/OUIs; drop 802.1X.

    Vendor stage: passes if no vendors and no OUIs are configured, or the vendor matches
    cfg.vendors, or the OUI of the base MAC (fallback BSSID) is in cfg.ouis.

    With cfg.one_per_ap_band, keep only the strongest BSSID per (physical AP, band, SSID).
    With cfg.mode == "nearest", return nearest_per_ssid() instead.
    """
    if getattr(cfg, "mode", "survey") == "nearest":
        return nearest_per_ssid(scan, cfg)
    keep = _candidates(scan, cfg)
    if cfg.one_per_ap_band:
        keep = _one_per_ap_band(keep)
    return sorted(keep, key=_sort_key)


def _strongest_first(r: ScanResult) -> tuple:
    return (-r.signal_dbm, _BAND_ORDER.get(r.band, 9), r.bssid)


def nearest_per_ssid(scan: list[ScanResult], cfg: Config) -> list[ScanResult]:
    """Strongest visible BSSID for each SSID in cfg.networks (same filters as select_targets,
    802.1X skipped), in cfg.networks order. SSIDs with no candidate are left out (see missing_ssids)."""
    by: dict[str, ScanResult] = {}
    for r in _candidates(scan, cfg):
        cur = by.get(r.ssid)
        if cur is None or _strongest_first(r) < _strongest_first(cur):
            by[r.ssid] = r
    order = [c.ssid for c in cfg.networks] or sorted(by, key=str.lower)
    return [by[s] for s in dict.fromkeys(order) if s in by]


def others_for_ssid(scan: list[ScanResult], cfg: Config, ssid: str,
                    exclude_bssids: Iterable[str] = ()) -> list[ScanResult]:
    """Remaining candidates for one SSID (one BSSID per (physical AP, band) if cfg.one_per_ap_band), strongest first.

    exclude_bssids (e.g. already tested) are dropped before picking, so another BSSID of the
    same AP/band can still show up."""
    ex = {b.lower() for b in exclude_bssids}
    rs = [r for r in _candidates(scan, cfg) if r.ssid == ssid and r.bssid.lower() not in ex]
    if cfg.one_per_ap_band:
        rs = _one_per_ap_band(rs)
    return sorted(rs, key=_strongest_first)


def missing_ssids(scan: list[ScanResult], cfg: Config) -> list[str]:
    """cfg.networks SSIDs that no BSSID in the scan broadcasts (TUI: "not visible")."""
    seen = {r.ssid for r in scan}
    return [s for s in dict.fromkeys(c.ssid for c in cfg.networks) if s not in seen]


def filtered_ssids(scan: list[ScanResult], cfg: Config) -> list[str]:
    """cfg.networks SSIDs that are visible but have no candidate (band / signal / vendor / 802.1X /
    unsupported security filtered them all out). Complements missing_ssids()."""
    seen = {r.ssid for r in scan}
    have = {r.ssid for r in _candidates(scan, cfg)}
    return [s for s in dict.fromkeys(c.ssid for c in cfg.networks) if s in seen and s not in have]


def vendors_present(scan: list[ScanResult]) -> list[tuple[str, int]]:
    """(vendor, number of physical APs) for the filter UI, most common first.

    Unidentified APs are reported as "Unknown" (which is also a valid cfg.vendors entry).
    """
    aps: dict[str, set[str]] = {}
    for r in scan:
        aps.setdefault(_vendor(r), set()).add(_group_key(r))
    return sorted(((v, len(s)) for v, s in aps.items()), key=lambda x: (-x[1], x[0].lower()))


@dataclass
class SSIDSummary:
    """One visible SSID, aggregated over all BSSIDs that broadcast it (setup wizard)."""
    ssid: str
    n_bssids: int
    n_aps: int                       # physical APs (base MAC groups)
    bands: list[str]                 # ["2.4", "5", "6"] seen
    best_signal_dbm: float
    securities: list[Security]       # distinct, most common first
    vendors: list[str]               # distinct, most APs first

    @property
    def enterprise(self) -> bool:
        """802.1X only: can't be tested with a PSK."""
        return all(s == Security.ENTERPRISE for s in self.securities)

    @property
    def open(self) -> bool:
        return all(s == Security.OPEN for s in self.securities)

    @property
    def sae_only(self) -> bool:
        return all(s == Security.WPA3_SAE for s in self.securities)

    @property
    def security_label(self) -> str:
        return "/".join(s.value for s in self.securities) or "?"


def ssids_present(scan: list[ScanResult]) -> list[SSIDSummary]:
    """Visible (non-hidden) SSIDs, most physical APs first."""
    by: dict[str, list[ScanResult]] = {}
    for r in scan:
        if r.ssid:
            by.setdefault(r.ssid, []).append(r)
    out = []
    for ssid, rs in by.items():
        sec_n: dict[Security, int] = {}
        for r in rs:
            sec_n[r.security] = sec_n.get(r.security, 0) + 1
        ven_aps: dict[str, set[str]] = {}
        for r in rs:
            ven_aps.setdefault(_vendor(r), set()).add(_group_key(r))
        bands = sorted({r.band for r in rs}, key=lambda b: _BAND_ORDER.get(b, 9))
        out.append(SSIDSummary(
            ssid=ssid,
            n_bssids=len(rs),
            n_aps=len({_group_key(r) for r in rs}),
            bands=[b.value for b in bands],
            best_signal_dbm=max(r.signal_dbm for r in rs),
            securities=sorted(sec_n, key=lambda s: (-sec_n[s], s.value)),
            vendors=sorted(ven_aps, key=lambda v: (-len(ven_aps[v]), v.lower())),
        ))
    return sorted(out, key=lambda s: (-s.n_aps, -s.n_bssids, s.ssid.lower()))


def ouis_present(scan: list[ScanResult], ssids: Optional[Iterable[str]] = None
                 ) -> dict[str, list[tuple[str, int, bool]]]:
    """{vendor: [(oui, n_bssids, is_la)]} for BSSIDs of the given SSIDs (all when None).

    The OUI is the base MAC's (fallback BSSID); is_la is True when any of those BSSIDs is
    locally administered (e.g. Meraki/Ubiquiti virtual BSSIDs derived from the base MAC).
    Vendors are ordered by number of physical APs, OUIs by BSSID count.
    """
    wanted = set(ssids) if ssids is not None else None
    counts: dict[str, dict[str, list]] = {}
    aps: dict[str, set[str]] = {}
    for r in scan:
        if wanted is not None and r.ssid not in wanted:
            continue
        v = _vendor(r)
        entry = counts.setdefault(v, {}).setdefault(oui_of(r), [0, False])
        entry[0] += 1
        entry[1] = entry[1] or is_locally_administered(r.bssid)
        aps.setdefault(v, set()).add(_group_key(r))
    order = sorted(counts, key=lambda v: (-len(aps[v]), v.lower()))
    return {v: sorted(((o, n, la) for o, (n, la) in counts[v].items()), key=lambda x: (-x[1], x[0]))
            for v in order}
