"""Parse `iw dev <if> scan -u` text into ScanResults.

Pure functions, no I/O. Best effort: anything we do not understand is ignored rather
than raising. Raw information elements that identification needs (vendor-specific IE
payloads, unknown IEs printed by ``-u``) are kept on ``RawScanResult.ies`` so that
``goatfi.backend.identify`` can extract AP names without re-parsing text.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from goatfi.backend.identify import wifi_generation
from goatfi.models import Band, ScanResult, Security

# Element IDs used in RawScanResult.ies
EID_VENDOR = 221
EID_EXTENSION = 255
EXT_HE_CAP, EXT_HE_OP, EXT_EHT_OP, EXT_EHT_CAP = 35, 36, 106, 108


@dataclass
class RawScanResult(ScanResult):
    """ScanResult plus the raw IEs we captured. Still a ScanResult for every consumer.

    ies: list of (element_id, payload). For vendor IEs (221) the payload starts with the
    3-byte OUI, exactly as on the air.
    """
    ies: list[tuple[int, bytes]] = field(default_factory=list)


_BSS_RE = re.compile(r"^BSS ((?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2})")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{2}\b")


# ---------------------------------------------------------------- frequency helpers

def freq_to_band(freq_mhz: float) -> Band:
    if freq_mhz < 2500:
        return Band.GHZ_2_4
    if freq_mhz < 5925:
        return Band.GHZ_5
    return Band.GHZ_6


def freq_to_channel(freq_mhz: float) -> int:
    f = int(round(freq_mhz))
    if f == 2484:
        return 14
    if 2407 < f < 2484:
        return (f - 2407) // 5
    if f == 5935:                    # 6 GHz channel 2
        return 2
    if 5950 < f <= 7125:
        return (f - 5950) // 5
    if 4910 <= f <= 4980:            # 4.9 GHz public safety / JP
        return (f - 4000) // 5
    if 5000 < f < 5950:
        return (f - 5000) // 5
    return 0


# ---------------------------------------------------------------- small decoders

def unescape_ssid(s: str) -> str:
    r"""iw escapes non-printables, leading/trailing spaces and backslash as \xNN."""
    out = bytearray()
    i = 0
    while i < len(s):
        if s[i] == "\\" and i + 4 <= len(s) and s[i + 1] == "x":
            try:
                out.append(int(s[i + 2:i + 4], 16))
                i += 4
                continue
            except ValueError:
                pass
        out.extend(s[i].encode("utf-8"))
        i += 1
    if not out or all(b == 0 for b in out):
        return ""
    return out.decode("utf-8", errors="replace")


def _hex_bytes(s: str) -> bytes:
    return bytes(int(h, 16) for h in _HEX_RE.findall(s))


_WIDTH_CODE_6G = {0: 20, 1: 40, 2: 80, 3: 160}
_WIDTH_CODE_EHT = {0: 20, 1: 40, 2: 80, 3: 160, 4: 320}


def _he_op_width(p: bytes) -> Optional[int]:
    """HE Operation (ext 36) payload *without* the extension id byte -> 6 GHz width."""
    if len(p) < 6:
        return None
    params = p[0] | (p[1] << 8) | (p[2] << 16)
    off = 6                                  # params(3) + bss color(1) + basic mcs(2)
    if params & (1 << 14):                   # VHT operation information present
        off += 3
    if params & (1 << 15):                   # co-hosted BSS
        off += 1
    if params & (1 << 17) and len(p) >= off + 2:   # 6 GHz operation information
        return _WIDTH_CODE_6G.get(p[off + 1] & 0x3)
    return None


def _eht_op_width(p: bytes) -> Optional[int]:
    """EHT Operation (ext 106) payload without ext id -> channel width."""
    if len(p) >= 6 and p[0] & 0x1:           # EHT operation information present
        return _WIDTH_CODE_EHT.get(p[5] & 0x7)
    return None


def _he_cap_streams(p: bytes) -> Optional[int]:
    """HE Capabilities (ext 35) payload w/o ext id: MAC(6) PHY(11) then RX MCS map <=80."""
    if len(p) < 19:
        return None
    mcs_map = p[17] | (p[18] << 8)
    n = 0
    for i in range(8):
        if (mcs_map >> (2 * i)) & 0x3 != 0x3:
            n = i + 1
    return n or None


# ---------------------------------------------------------------- per-BSS accumulator

class _Acc:
    def __init__(self, bssid: str):
        self.bssid = bssid.lower()
        self.freq: Optional[float] = None
        self.signal: Optional[float] = None
        self.ssid = ""
        self.last_seen_ms: Optional[int] = None
        self.privacy = False
        self.auth: list[str] = []            # AKM names from RSN and WPA blocks
        self.has_rsn = False
        self.has_wpa = False
        self.mfp_required = False
        self.ht = self.vht = self.he = self.eht = False
        self.widths: list[int] = []
        self.ht40 = False
        self.ht_streams: Optional[int] = None
        self.streams: list[int] = []
        self.vendor_ouis: list[str] = []
        self.ies: list[tuple[int, bytes]] = []
        self.vht_width_code: Optional[int] = None
        self.vht_seg2 = 0

    # security --------------------------------------------------------
    def security(self) -> Security:
        if not (self.has_rsn or self.has_wpa):
            return Security.OTHER if self.privacy else Security.OPEN
        a = " ".join(self.auth).upper()
        toks = set(re.split(r"\s+", a))
        sae = any("SAE" in t for t in toks)
        psk = any("PSK" in t for t in toks)
        dot1x = any(("802.1X" in t or "SUITE-B" in t or "FILS" in t) for t in toks) or "802.1X" in a
        if sae and psk:
            return Security.WPA2_WPA3
        if sae:
            return Security.WPA3_SAE
        if psk:
            return Security.WPA2_PSK
        if dot1x:
            return Security.ENTERPRISE
        return Security.OTHER                # OWE, unknown suites

    def finish(self) -> Optional[RawScanResult]:
        if self.freq is None:
            return None
        band = freq_to_band(self.freq)
        gen = wifi_generation(self.ht, self.vht, self.he, self.eht, band)
        widths = list(self.widths)
        if self.vht_width_code is not None:
            if self.vht_width_code == 1:
                widths.append(160 if self.vht_seg2 else 80)
            elif self.vht_width_code in (2, 3):
                widths.append(160)
        if self.ht:
            widths.append(40 if self.ht40 else 20)
        streams = max(self.streams) if self.streams else self.ht_streams
        last_seen = datetime.now(timezone.utc)
        if self.last_seen_ms is not None:
            last_seen -= timedelta(milliseconds=self.last_seen_ms)
        return RawScanResult(
            bssid=self.bssid,
            ssid=self.ssid,
            freq_mhz=int(round(self.freq)),
            channel=freq_to_channel(self.freq),
            band=band,
            signal_dbm=self.signal if self.signal is not None else -100.0,
            security=self.security(),
            pmf_required=self.mfp_required,
            wifi_gen=gen,
            chan_width_mhz=max(widths) if widths else None,
            spatial_streams=streams,
            vendor_ie_ouis=list(dict.fromkeys(self.vendor_ouis)),
            last_seen=last_seen,
            ies=self.ies,
        )


# ---------------------------------------------------------------- main parser

def _indent(line: str) -> int:
    return len(line) - len(line.lstrip("\t"))


def parse_iw_scan(text: str) -> list[ScanResult]:
    """Parse the full text of `iw dev <if> scan [-u]` (or `scan dump`)."""
    results: list[ScanResult] = []
    acc: Optional[_Acc] = None
    section = ""          # current top-level (one tab) element name, lower-case
    subsection = ""       # last line in the section that ends with ':' (e.g. "6 ghz operation information")

    def flush() -> None:
        if acc is not None:
            r = acc.finish()
            if r is not None:
                results.append(r)

    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        m = _BSS_RE.match(line)
        if m:
            flush()
            acc = _Acc(m.group(1))
            section = subsection = ""
            continue
        if acc is None:
            continue
        ind = _indent(line)
        s = line.strip()
        low = s.lower()

        if ind <= 1:
            # top-level attribute  "key: value"
            key, _, val = s.partition(":")
            key_l = key.strip().lower()
            val = val.strip()
            section, subsection = key_l, ""
            if key_l == "freq":
                try:
                    acc.freq = float(val.split()[0])
                except (ValueError, IndexError):
                    pass
            elif key_l == "signal":
                try:
                    acc.signal = float(val.split()[0])
                except (ValueError, IndexError):
                    pass
            elif key_l == "ssid":
                # value may legitimately start/end with escaped spaces; keep raw after ": "
                acc.ssid = unescape_ssid(s[len("SSID: "):] if s.startswith("SSID: ") else val)
            elif key_l == "last seen":
                mm = re.match(r"(\d+)\s*ms", val)
                if mm:
                    acc.last_seen_ms = int(mm.group(1))
            elif key_l == "capability":
                acc.privacy = bool(re.search(r"\bPrivacy\b", val))
            elif key_l == "rsn":
                acc.has_rsn = True
                _rsn_item(acc, val)
            elif key_l == "wpa":
                acc.has_wpa = True
                _rsn_item(acc, val)
            elif key_l == "ht capabilities":
                acc.ht = True
            elif key_l == "ht operation":
                acc.ht = True
            elif key_l == "vht capabilities" or key_l == "vht operation":
                acc.vht = True
            elif key_l.startswith("he capabilities") or key_l.startswith("he operation"):
                acc.he = True
            elif key_l.startswith("eht capabilities") or key_l.startswith("eht operation"):
                acc.eht = True
            elif key_l == "vendor specific":
                _vendor_ie(acc, val)
            elif key_l.startswith("unknown ie"):
                _unknown_ie(acc, s)
            continue

        # ---- nested lines (two+ tabs) -------------------------------------
        item = s.lstrip("* ").strip()
        item_l = item.lower()
        if item.endswith(":") or ":" not in item:
            subsection = item_l.rstrip(":")     # header-like line, e.g. "6 GHz Operation Information"

        if section in ("rsn", "wpa"):
            _rsn_item(acc, item)
        elif section == "ht capabilities":
            mm = re.search(r"HT (?:TX/)?RX MCS rate indexes supported:\s*(\d+)-(\d+)", item)
            if mm:
                acc.ht_streams = max(1, min(4, (int(mm.group(2)) + 1) // 8))
        elif section == "ht operation":
            if item_l.startswith("secondary channel offset:") and ("above" in item_l or "below" in item_l):
                acc.ht40 = True
            if item_l.startswith("sta channel width:") and "20" in item_l:
                acc.ht40 = False
        elif section == "vht operation":
            mm = re.match(r"channel width:\s*(\d+)", item_l)
            if mm:
                acc.vht_width_code = int(mm.group(1))
            mm = re.match(r"center freq segment 2:\s*(\d+)", item_l)
            if mm:
                acc.vht_seg2 = int(mm.group(1))
        elif section.startswith("he operation") or section.startswith("eht operation"):
            mm = re.match(r"channel width:\s*(\d+)\s*(mhz)?", item_l)
            if mm:
                v = int(mm.group(1))
                if mm.group(2):
                    acc.widths.append(v)
                elif "6 ghz" in subsection:
                    w = _WIDTH_CODE_6G.get(v)
                    if w:
                        acc.widths.append(w)
                elif section.startswith("eht"):
                    w = _WIDTH_CODE_EHT.get(v)
                    if w:
                        acc.widths.append(w)

        # streams: VHT/HE print "N streams: MCS 0-9"
        mm = re.match(r"(\d+) streams?: MCS", item)
        if mm:
            acc.streams.append(int(mm.group(1)))
        if section.startswith("eht"):
            mm = re.search(r"max nss.*?:\s*(\d+)", item_l)
            if mm and 0 < int(mm.group(1)) <= 16:
                acc.streams.append(int(mm.group(1)))

    flush()
    return results


def _rsn_item(acc: _Acc, item: str) -> None:
    item = item.lstrip("* ").strip()
    il = item.lower()
    if il.startswith("authentication suites:"):
        acc.auth.append(item.split(":", 1)[1].strip())
    elif il.startswith("capabilities:"):
        if "mfp-required" in il:
            acc.mfp_required = True


def _vendor_ie(acc: _Acc, val: str) -> None:
    # "OUI 00:0b:86, data: 01 03 00 41 50 ..."
    mm = re.match(r"OUI ((?:[0-9a-fA-F]{2}:){2}[0-9a-fA-F]{2})(?:,\s*data:(.*))?", val)
    if not mm:
        return
    oui = mm.group(1).lower()
    acc.vendor_ouis.append(oui)
    data = _hex_bytes(mm.group(2) or "")
    acc.ies.append((EID_VENDOR, bytes(int(x, 16) for x in oui.split(":")) + data))


def _unknown_ie(acc: _Acc, s: str) -> None:
    # "Unknown IE (133): 00 00 8f 00 ..."
    mm = re.match(r"Unknown IE \((\d+)\):?(.*)", s)
    if not mm:
        return
    eid = int(mm.group(1))
    data = _hex_bytes(mm.group(2))
    acc.ies.append((eid, data))
    if eid == EID_VENDOR and len(data) >= 3:
        acc.vendor_ouis.append(":".join(f"{b:02x}" for b in data[:3]))
    if eid == EID_EXTENSION and data:
        ext, p = data[0], data[1:]
        if ext == EXT_HE_CAP:
            acc.he = True
            n = _he_cap_streams(p)
            if n:
                acc.streams.append(n)
        elif ext == EXT_HE_OP:
            acc.he = True
            w = _he_op_width(p)
            if w:
                acc.widths.append(w)
        elif ext == EXT_EHT_CAP:
            acc.eht = True
        elif ext == EXT_EHT_OP:
            acc.eht = True
            w = _eht_op_width(p)
            if w:
                acc.widths.append(w)
    elif eid in (45, 61):
        acc.ht = True
    elif eid in (191, 192):
        acc.vht = True
