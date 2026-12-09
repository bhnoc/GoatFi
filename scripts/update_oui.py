#!/usr/bin/env python3
"""Regenerate goatfi/data/oui.csv from the IEEE MA-L registry.

    python scripts/update_oui.py                 # download from IEEE
    python scripts/update_oui.py --src oui.csv   # use an already-downloaded IEEE CSV
    python scripts/update_oui.py --wifi-only     # keep only known Wi-Fi infra / consumer vendors

Output: a compact CSV with header ``prefix,vendor`` where prefix is 6 upper-case hex
digits (e.g. ``000B86``) and vendor is a normalized short name (``Cisco``, ``Aruba (HPE)``...).
GoatFi reads this file at runtime and never touches the network itself.
Stdlib only.
"""
from __future__ import annotations

import argparse
import csv
import io
import re
import sys
import urllib.request
from pathlib import Path

IEEE_URL = "https://standards-oui.ieee.org/oui/oui.csv"
DEFAULT_OUT = Path(__file__).resolve().parent.parent / "goatfi" / "data" / "oui.csv"

# (regex on IEEE "Organization Name", normalized name). First match wins, so the more
# specific patterns (Meraki before Cisco, Mist before Juniper) come first.
VENDOR_RULES: list[tuple[str, str]] = [
    (r"\bmeraki\b", "Cisco Meraki"),
    (r"cisco-linksys|linksys", "Linksys"),
    (r"\bcisco\b", "Cisco"),
    (r"\baruba\b", "Aruba (HPE)"),
    (r"hewlett packard enterprise", "Aruba (HPE)"),   # IEEE re-registered Aruba OUIs to HPE
    (r"^hewlett[- ]packard\b|^hp inc", "HP"),
    (r"\bruckus\b", "Ruckus"),
    (r"\bubiquiti\b", "Ubiquiti"),
    (r"\bmist systems\b", "Juniper Mist"),
    (r"\bjuniper\b", "Juniper"),
    (r"\baerohive\b", "Aerohive"),
    (r"\bextreme networks\b", "Extreme"),
    (r"\bmeru networks\b", "Fortinet"),
    (r"\bfortinet\b", "Fortinet"),
    (r"\bcambium\b", "Cambium"),
    (r"\bxirrus\b", "Cambium"),
    (r"\bnetgear\b", "Netgear"),
    (r"\btp-link\b|\btplink\b", "TP-Link"),
    (r"\bmercusys\b", "Mercusys"),
    (r"\bhuawei\b", "Huawei"),
    (r"\bruijie\b", "Ruijie"),
    (r"\bmojo networks\b|\bairtight networks\b|\barista\b", "Arista"),
    (r"\bzebra technologies\b|\bsymbol technologies\b", "Zebra"),
    (r"\bmotorola solutions\b", "Motorola Solutions"),
    (r"\bmotorola mobility\b", "Motorola"),
    (r"\bengenius\b|\bsenao\b", "EnGenius"),
    (r"^routerboard|mikrotik", "MikroTik"),
    (r"^eero\b", "eero"),
    (r"\bbelkin\b", "Belkin"),
    (r"\basustek\b|^asus", "ASUS"),
    (r"\bd-link\b", "D-Link"),
    (r"\bzyxel\b", "Zyxel"),
    (r"\bsophos\b", "Sophos"),
    (r"\bsonicwall\b", "SonicWall"),
    (r"\bwatchguard\b", "WatchGuard"),
    (r"\bgrandstream\b", "Grandstream"),
    (r"alcatel-lucent enterprise|\bale international\b", "Alcatel-Lucent Enterprise"),
    (r"\bh3c\b", "H3C"),
    (r"\bzte\b", "ZTE"),
    (r"\bavm\b", "AVM"),
    (r"\bdraytek\b", "DrayTek"),
    (r"\bpeplink\b|\bpismo labs\b", "Peplink"),
    (r"\bcradlepoint\b", "Cradlepoint"),
    (r"\bedge-?core\b|\baccton\b", "Edgecore"),
    (r"\bplume design\b", "Plume"),
    (r"\bopen mesh\b|\bdatto\b", "Datto"),
    (r"\bcommscope\b|\barris\b", "CommScope"),
    (r"\bsagemcom\b", "Sagemcom"),
    (r"\btechnicolor\b|\bvantiva\b", "Vantiva"),
    (r"\bsercomm\b", "Sercomm"),
    (r"\bactiontec\b", "Actiontec"),
    (r"\bhitron\b", "Hitron"),
    (r"\bcalix\b", "Calix"),
    (r"\badtran\b", "Adtran"),
    (r"\bteltonika\b", "Teltonika"),
    (r"\btenda\b", "Tenda"),
    (r"\bnetis\b", "Netis"),
    (r"\blancom\b", "LANCOM"),
    (r"\ballied tele", "Allied Telesis"),
    (r"\bproxim\b", "Proxim"),
    (r"\binseego\b|\bnovatel wireless\b", "Inseego"),
    (r"\bsierra wireless\b", "Sierra Wireless"),
    (r"^apple\b", "Apple"),
    (r"^samsung\b", "Samsung"),
    (r"^google\b", "Google"),
    (r"^amazon\b", "Amazon"),
    (r"xiaomi", "Xiaomi"),
    (r"^intel corporat", "Intel"),
    (r"^microsoft\b", "Microsoft"),
    (r"^espressif\b", "Espressif"),
    (r"^raspberry pi\b", "Raspberry Pi"),
    (r"^nokia\b", "Nokia"),
    (r"^ericsson\b", "Ericsson"),
    (r"^sony\b", "Sony"),
    (r"^lg electronics", "LG"),
    (r"^hon hai|foxconn", "Foxconn"),
    (r"^dell\b", "Dell"),
    (r"^lenovo\b", "Lenovo"),
    (r"^broadcom\b", "Broadcom"),
    (r"^qualcomm\b|^atheros\b", "Qualcomm"),
    (r"^realtek\b", "Realtek"),
    (r"^mediatek\b|^ralink\b", "MediaTek"),
    (r"^vmware\b", "VMware"),
]
_COMPILED = [(re.compile(p, re.I), n) for p, n in VENDOR_RULES]

# Normalized names kept by --wifi-only.
WIFI_VENDORS = {n for _, n in VENDOR_RULES} - {"VMware", "Dell", "Lenovo", "Sony", "LG", "Foxconn"}

SKIP_VENDORS = {"IEEE Registration Authority", "Private"}

_SUFFIX = re.compile(
    r"[\s,.]*\b(incorporated|inc|corporation|corporate|corp|co|company|ltd|limited|llc|l\.l\.c|"
    r"gmbh|ag|sa|s\.a|sas|srl|bv|b\.v|nv|oy|ab|plc|pte|pvt|kg|kk|k\.k|ulc|spa|s\.p\.a)\b\.?$",
    re.I,
)


def normalize_vendor(org: str) -> str:
    org = " ".join(org.replace('"', "").split())
    for rx, name in _COMPILED:
        if rx.search(org):
            return name
    # Generic cleanup: drop legal suffixes, tame SHOUTING.
    name = org
    for _ in range(4):
        new = _SUFFIX.sub("", name).strip(" ,.&")
        if new == name:
            break
        name = new
    if not name:
        name = org
    if name.isupper() and len(name) > 5:
        name = " ".join(w if len(w) <= 3 else w.capitalize() for w in name.split())
    return name[:40]


def convert(src_text: str, wifi_only: bool = False) -> list[tuple[str, str]]:
    rows: dict[str, str] = {}
    reader = csv.reader(io.StringIO(src_text))
    header = next(reader, None)
    if not header or "Assignment" not in header:
        raise ValueError("not an IEEE oui.csv (missing header)")
    ai, oi = header.index("Assignment"), header.index("Organization Name")
    for r in reader:
        if len(r) <= max(ai, oi):
            continue
        prefix = r[ai].strip().upper()
        if not re.fullmatch(r"[0-9A-F]{6}", prefix):
            continue
        vendor = normalize_vendor(r[oi])
        if vendor in SKIP_VENDORS:   # MA-M/MA-S parent blocks, private: no useful vendor
            continue
        if wifi_only and vendor not in WIFI_VENDORS:
            continue
        rows[prefix] = vendor
    return sorted(rows.items())


def write_csv(rows: list[tuple[str, str]], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["prefix", "vendor"])
        w.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src", help="local IEEE oui.csv instead of downloading")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--wifi-only", action="store_true")
    a = ap.parse_args(argv)
    if a.src:
        text = Path(a.src).read_text(encoding="utf-8", errors="replace")
    else:
        req = urllib.request.Request(IEEE_URL, headers={"User-Agent": "goatfi-update-oui"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            text = resp.read().decode("utf-8", errors="replace")
    rows = convert(text, wifi_only=a.wifi_only)
    write_csv(rows, Path(a.out))
    print(f"wrote {len(rows)} prefixes to {a.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
