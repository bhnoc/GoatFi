"""Shared data contract for GoatFi. Every module builds against these types.

Do not change field names/semantics without coordinating: backend, runner and TUI all depend on them.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Optional


class Band(str, enum.Enum):
    GHZ_2_4 = "2.4"
    GHZ_5 = "5"
    GHZ_6 = "6"


class Security(str, enum.Enum):
    OPEN = "OPEN"
    WPA2_PSK = "WPA2-PSK"
    WPA3_SAE = "WPA3-SAE"
    WPA2_WPA3 = "WPA2/WPA3"   # transition mode
    ENTERPRISE = "802.1X"     # detected but not testable with a PSK -> skipped
    OTHER = "OTHER"


@dataclass
class ScanResult:
    """One BSSID (one radio/SSID) seen in a scan."""
    bssid: str                       # lower-case aa:bb:cc:dd:ee:ff
    ssid: str                        # "" for hidden
    freq_mhz: int
    channel: int
    band: Band
    signal_dbm: float
    security: Security
    pmf_required: bool = False
    # identification (filled by goatfi.backend.identify)
    vendor: Optional[str] = None             # normalized e.g. "Cisco", "Aruba", "Ubiquiti"
    vendor_source: Optional[str] = None      # "oui" | "ie" | "oui+ie"
    ap_name: Optional[str] = None            # hostname from Cisco/Aruba/etc. IE, if broadcast
    wifi_gen: Optional[str] = None           # "Wi-Fi 4/5/6/6E/7"
    chan_width_mhz: Optional[int] = None
    spatial_streams: Optional[int] = None
    vendor_ie_ouis: list[str] = field(default_factory=list)  # raw vendor IE OUIs seen
    base_mac: Optional[str] = None           # derived physical-AP base MAC (for grouping)
    last_seen: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def label(self) -> str:
        """What the goat shows: AP name if known, else BSSID."""
        return self.ap_name or self.bssid


@dataclass
class APGroup:
    """A physical AP: BSSIDs sharing a base MAC. We test one BSSID per (group, band)."""
    group_id: str                    # base_mac
    vendor: Optional[str]
    ap_name: Optional[str]
    radios: list[ScanResult] = field(default_factory=list)


@dataclass
class Credential:
    ssid: str
    psk: Optional[str]               # None for open networks


class StepId(str, enum.Enum):
    SCAN = "scan"            # target BSSID still visible
    ASSOC = "assoc"          # association + 4-way handshake (PSK validity)
    DHCP = "dhcp"            # lease obtained (ip, gateway, dns)
    ARP_GW = "arp_gw"        # L2: arping gateway
    PING_GW = "ping_gw"      # L3: ping gateway  (failure => WARN, not FAIL)
    PING_INET = "ping_inet"  # L3: ping 8.8.8.8
    DNS_DHCP = "dns_dhcp"    # resolve via DHCP-provided DNS (runs first)
    DNS = "dns"              # dig @1.1.1.1 google.com
    HTTP = "http"            # GET cfg.http_url, expect 200 OK
    PORTAL = "portal"        # captive portal check; clicks through a simple "Accept" page


STEP_ORDER: list[StepId] = [
    StepId.SCAN, StepId.ASSOC, StepId.DHCP, StepId.ARP_GW, StepId.PING_GW, StepId.PORTAL,
    StepId.PING_INET, StepId.DNS_DHCP, StepId.DNS, StepId.HTTP,
]

STEP_LABELS: dict[StepId, str] = {
    StepId.SCAN: "Visible",
    StepId.ASSOC: "Assoc/PSK",
    StepId.DHCP: "DHCP",
    StepId.ARP_GW: "ARP GW",
    StepId.PING_GW: "Ping GW",
    StepId.PING_INET: "Ping 8.8.8.8",
    StepId.DNS: "DNS 1.1.1.1",
    StepId.DNS_DHCP: "DNS (DHCP)",
    StepId.HTTP: "HTTP 200",
    StepId.PORTAL: "Portal",
}


class StepStatus(str, enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    PASS = "pass"
    WARN = "warn"            # e.g. gateway drops ICMP but ARP ok
    FAIL = "fail"
    SKIP = "skip"            # not run (earlier failure, or disabled)


@dataclass
class StepResult:
    step: StepId
    status: StepStatus = StepStatus.PENDING
    detail: str = ""                 # human readable, e.g. "WRONG_KEY (reason 15)", "rtt 3.2ms"
    duration_ms: Optional[float] = None
    attempts: int = 0


class Verdict(str, enum.Enum):
    GOOD = "GOOD"
    WARN = "GOOD*"           # passed with warnings
    BAD = "BAD"
    SKIPPED = "SKIPPED"      # e.g. 802.1X, below min RSSI
    RUNNING = "..."


@dataclass
class APTestResult:
    target: ScanResult
    location: str = ""
    started: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished: Optional[datetime] = None
    steps: dict[StepId, StepResult] = field(default_factory=dict)
    ip: Optional[str] = None
    gateway: Optional[str] = None
    dns_servers: list[str] = field(default_factory=list)
    client_mac: Optional[str] = None
    verdict: Verdict = Verdict.RUNNING
    failure_reason: Optional[str] = None
    mode: str = ""                   # cfg.mode when tested: survey | nearest

    def compute_verdict(self) -> Verdict:
        st = [s.status for s in self.steps.values()]
        if any(s == StepStatus.FAIL for s in st):
            return Verdict.BAD
        if any(s == StepStatus.WARN for s in st):
            return Verdict.WARN
        return Verdict.GOOD

    def to_flat_dict(self) -> dict:
        """Row for CSV/JSON export."""
        t = self.target
        row = {
            "started": self.started.isoformat(),
            "finished": self.finished.isoformat() if self.finished else "",
            "location": self.location,
            "mode": self.mode,
            "verdict": self.verdict.value,
            "failure_reason": self.failure_reason or "",
            "ssid": t.ssid, "bssid": t.bssid, "ap_name": t.ap_name or "",
            "vendor": t.vendor or "", "vendor_source": t.vendor_source or "",
            "band": t.band.value, "channel": t.channel, "freq_mhz": t.freq_mhz,
            "signal_dbm": t.signal_dbm, "security": t.security.value,
            "wifi_gen": t.wifi_gen or "", "chan_width_mhz": t.chan_width_mhz or "",
            "base_mac": t.base_mac or "",
            "ip": self.ip or "", "gateway": self.gateway or "",
            "dns_servers": " ".join(self.dns_servers), "client_mac": self.client_mac or "",
        }
        for sid in STEP_ORDER:
            s = self.steps.get(sid)
            row[f"{sid.value}_status"] = s.status.value if s else ""
            row[f"{sid.value}_ms"] = round(s.duration_ms, 1) if s and s.duration_ms is not None else ""
            row[f"{sid.value}_detail"] = s.detail if s else ""
        return row
