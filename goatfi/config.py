"""Config contract (loaded from YAML). See goatfi.example.yaml."""
from __future__ import annotations

import csv
import re
import warnings
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Optional

import yaml

from goatfi.models import Credential


@dataclass
class Timeouts:
    assoc_s: float = 15.0
    dhcp_s: float = 15.0
    arp_s: float = 4.0
    ping_s: float = 3.0
    dns_s: float = 4.0
    portal_s: float = 6.0


@dataclass
class Config:
    iface: str = "wlan0"
    networks: list[Credential] = field(default_factory=list)  # SSID->PSK pairs to test
    # Target selection
    vendors: list[str] = field(default_factory=list)   # empty = all vendors; case-insensitive match on vendor
    ouis: list[str] = field(default_factory=list)      # "aa:bb:cc" of base MAC (or BSSID); empty = no OUI filter
    bands: list[str] = field(default_factory=lambda: ["2.4", "5", "6"])
    min_signal_dbm: float = -75.0
    one_per_ap_band: bool = True     # True: one BSSID per (physical AP, band, ssid). False: every BSSID
    # Tests
    gateway_ping_fail_is_warn: bool = True
    internet_ping_target: str = "8.8.8.8"
    dns_server: str = "1.1.1.1"
    dns_name: str = "google.com"
    test_dhcp_dns: bool = True       # DNS via DHCP-provided server; runs before the 1.1.1.1 test
    dhcp_dns_fail_is_warn: bool = False
    http_url: str = "http://www.google.com/"   # HTTP step: expect 200 OK
    test_http: bool = True
    ping_count: int = 2              # pings per ping step; fail after this many lost in a row
    ping_interval_s: float = 0.5
    ping_wait_s: float = 1.0         # per-reply wait
    test_portal: bool = True         # check for a captive portal (after Ping GW, before the internet tests)
    portal_auto_accept: bool = True  # click through a portal with a single accept/continue button
    portal_login_is_warn: bool = True  # portal we can't get past: True = GOOD*, False = BAD
    retries: int = 1                 # extra attempts per network probe step
    randomize_mac: bool = False
    # Modes
    mode: str = "survey"             # survey: every AP (one per AP/band) | nearest: strongest AP per SSID
    creds_csv: Optional[str] = None  # ssid,psk CSV; implies networks from the file
    rescan_every: int = 3            # walk mode: rescan after this many targets; 0 = never
    timeouts: Timeouts = field(default_factory=Timeouts)
    # Output
    output_dir: str = "./goatfi-results"
    location: str = ""
    dhcp_client: str = "auto"        # auto | dhcpcd | dhclient | udhcpc

    def psk_for(self, ssid: str) -> Optional[Credential]:
        for c in self.networks:
            if c.ssid == ssid:
                return c
        return None


def _split_csv_line(line: str) -> list[str]:
    """Split one CSV line. Unquoted fields are stripped; a "double quoted" field keeps its spaces."""
    out: list[str] = []
    i, n = 0, len(line)
    while True:
        while i < n and line[i] in " \t":
            i += 1
        if i < n and line[i] == '"':
            i += 1
            buf = []
            while i < n:
                if line[i] == '"':
                    if i + 1 < n and line[i + 1] == '"':
                        buf.append('"')
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(line[i])
                i += 1
            while i < n and line[i] != ",":   # junk after the closing quote
                i += 1
            out.append("".join(buf))
        else:
            j = line.find(",", i)
            j = n if j < 0 else j
            out.append(line[i:j].strip())
            i = j
        if i >= n:
            return out
        i += 1  # skip the comma


def load_creds_csv(path: str) -> list[Credential]:
    """Two columns: ssid,psk. Header row optional; blank psk = open network; '#' lines skipped.
    Unquoted fields are trimmed ("MySSID, pass" -> "pass"); wrap a field in double quotes to keep
    leading/trailing spaces. Standard CSV: column 1 = SSID, column 2 = PSK, further columns are ignored (notes, trailing
    empties from spreadsheet exports); a PSK containing a comma must be double-quoted."""
    out: list[Credential] = []
    with open(path, encoding="utf-8-sig") as fh:
        lines = re.split(r"\r\n|\n|\r", fh.read())   # not str.splitlines(): U+2028/U+0085 are legal in SSIDs
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if len(line) > 131072:   # same cap the csv module enforced
            raise csv.Error("field larger than field limit (131072)")
        row = _split_csv_line(line)
        ssid = row[0]
        if not ssid.strip():
            continue
        psk = row[1] if len(row) > 1 else ""
        if not out and ssid.strip().lower() in ("ssid", "network", "name") and \
                psk.strip().lower() in ("psk", "password", "pass", "key", "passphrase"):
            continue
        out.append(Credential(ssid=ssid, psk=psk if psk.strip() else None))
    return out


def apply_creds_csv(cfg: Config, path: str) -> Config:
    """Replace cfg.networks with the SSIDs/PSKs from an ssid,psk CSV (last row wins on duplicates)."""
    creds: dict[str, Credential] = {}
    for c in load_creds_csv(path):
        old = creds.get(c.ssid)
        if old is not None:
            warnings.warn(f"duplicate SSID {c.ssid!r} in {path}: later row replaces the earlier one"
                          + ("" if old.psk == c.psk else " (PSKs differ)"), stacklevel=2)
        creds[c.ssid] = c
    cfg.networks = list(creds.values())
    cfg.creds_csv = path
    return cfg


def load_config(path: Optional[str]) -> Config:
    cfg = Config()
    if not path:
        return cfg
    data = yaml.safe_load(Path(path).read_text()) or {}
    to = data.pop("timeouts", {}) or {}
    nets = data.pop("networks", []) or []
    known = {f.name: f for f in fields(Config)}
    for k, v in data.items():
        if k not in known:
            raise ValueError(f"unknown config key: {k}")
        setattr(cfg, k, _coerce(k, v, getattr(cfg, k)))
    if not isinstance(to, dict):
        raise ValueError(f"config key timeouts: expected a mapping, got {to!r}")
    bad = [k for k in to if k not in {f.name for f in fields(Timeouts)}]
    if bad:
        raise ValueError(f"unknown timeouts key: {', '.join(map(str, bad))}")
    cfg.timeouts = Timeouts(**{k: _num(f"timeouts.{k}", v) for k, v in to.items()})
    cfg.networks = [Credential(ssid=n["ssid"], psk=n.get("psk")) for n in nets]
    if cfg.creds_csv:
        if cfg.networks:
            warnings.warn("both networks: and creds_csv: are set; creds_csv replaces the networks: list")
        csv_path = Path(cfg.creds_csv).expanduser()
        if not csv_path.is_absolute():
            csv_path = Path(path).parent / csv_path
        apply_creds_csv(cfg, str(csv_path))
    cfg.bands = [str(b) for b in cfg.bands]
    cfg.ouis = [normalize_oui(o) for o in (cfg.ouis or [])]
    return cfg


def _num(key: str, v: object) -> float:
    if isinstance(v, bool):
        raise ValueError(f"config key {key}: expected a number, got {v!r}")
    try:
        return float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(f"config key {key}: expected a number, got {v!r}") from None


def _coerce(key: str, v: object, default: object) -> object:
    """Validate/coerce one YAML value against the type of the Config default."""
    if key in ("timeouts", "networks"):
        return v
    if isinstance(default, list):
        if v is None:
            return []
        if isinstance(v, (list, tuple)):
            return list(v)
        if isinstance(v, (str, int, float)) and not isinstance(v, bool):
            return [v]
        raise ValueError(f"config key {key}: expected a list, got {v!r}")
    if isinstance(default, bool):
        if isinstance(v, bool):
            return v
        raise ValueError(f"config key {key}: expected true/false, got {v!r}")
    if isinstance(default, int):
        n = _num(key, v)
        if n in (float("inf"), float("-inf")) or n != n:
            raise ValueError(f"config key {key}: expected an integer, got {v!r}")
        if n != int(n):
            raise ValueError(f"config key {key}: expected an integer, got {v!r}")
        return int(n)
    if isinstance(default, float):
        return _num(key, v)
    if isinstance(default, str):
        if v is None:
            return default
        if isinstance(v, (list, dict)):
            raise ValueError(f"config key {key}: expected a string, got {v!r}")
        return str(v)
    return v  # Optional[str] (creds_csv)


def normalize_oui(s: str) -> str:
    """'00-3A-98', '003a98', '00:3a:98:11:22:33' -> '00:3a:98'."""
    h = "".join(ch for ch in str(s).lower() if ch in "0123456789abcdef")
    if len(h) < 6:
        raise ValueError(f"not an OUI: {s!r}")
    return ":".join(h[i:i + 2] for i in (0, 2, 4))
