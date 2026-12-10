"""Backend interface. LinuxBackend shells out to iw/wpa_supplicant/dhcp/arping/ping/dig.
MockBackend fakes everything (runs on macOS, used for dev + rehearsal).

All methods are async; implementations run subprocesses with asyncio and MUST honor timeouts.
Methods return (ok, detail, extra) style results via the small dataclasses below so the
runner (goatfi/runner.py) can turn them into StepResults uniformly.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Optional

from goatfi.models import Credential, ScanResult


@dataclass
class ProbeOutcome:
    ok: bool
    detail: str = ""                 # short reason / measurement, shown in table
    warn: bool = False               # ok-ish but should be flagged (e.g. partial loss)
    rtt_ms: Optional[float] = None
    error: bool = False              # the probe itself broke (tool error), as opposed to "no reply"
    blocked: bool = False            # Portal step: a captive portal is still in the way


@dataclass
class HttpResponse:
    """One HTTP exchange over the Wi-Fi interface (redirects are not followed)."""
    status: int                      # 0 = no response
    url: str                         # the URL that was requested
    location: str = ""               # Location header, as sent
    content_type: str = ""
    body: str = ""                   # decoded, capped
    error: str = ""                  # why there was no response
    tool_error: bool = False         # the HTTP tool itself is broken/missing
    elapsed_ms: float = 0.0


@dataclass
class Lease:
    ip: str
    prefix: int
    gateway: Optional[str]
    dns_servers: list[str] = field(default_factory=list)


@dataclass
class PreflightIssue:
    severity: str                    # "error" (blocks start) | "warn"
    message: str
    fix_hint: str = ""


@dataclass
class WifiIface:
    """A wireless interface GoatFi could use (interface picker)."""
    name: str
    phy: str = ""
    mac: str = ""
    driver: str = ""
    chipset: str = ""                # USB product / lspci name when cheap to get
    is_usb: bool = False
    up: bool = False
    iftype: str = "managed"
    connected_ssid: Optional[str] = None
    managed_by: Optional[str] = None  # "NetworkManager" | "iwd" | "systemd-networkd" | "wpa_supplicant" | None
    supports_sae: bool = False
    supports_6ghz: bool = False
    bands: list[str] = field(default_factory=list)   # ["2.4", "5", "6"]
    default_route: bool = False      # carries the machine's internet right now


@dataclass
class TakeoverStep:
    """One thing take_over() will do to claim an interface, and how release() undoes it."""
    description: str
    cmd: list[str] = field(default_factory=list)      # empty = informational warning only
    undo: Optional[list[str]] = None                  # run by release() if cmd succeeded
    undo_description: str = ""


class Backend(abc.ABC):
    iface: str

    @abc.abstractmethod
    async def preflight(self) -> list[PreflightIssue]:
        """Root? tools installed? NetworkManager/iwd/systemd-networkd managing iface? rfkill?"""

    @abc.abstractmethod
    async def scan(self) -> list[ScanResult]:
        """Active scan; returns identified ScanResults (vendor/ap_name/base_mac filled)."""

    @abc.abstractmethod
    async def associate(self, target: ScanResult, cred: Credential, timeout_s: float) -> ProbeOutcome:
        """Associate pinned to target.bssid (roaming disabled). detail on failure should
        distinguish: WRONG_KEY / ASSOC_REJECT(status) / AUTH_TIMEOUT / NOT_FOUND / TIMEOUT."""

    @abc.abstractmethod
    async def dhcp(self, timeout_s: float) -> tuple[ProbeOutcome, Optional[Lease]]:
        ...

    @abc.abstractmethod
    async def arping(self, ip: str, count: int, timeout_s: float) -> ProbeOutcome:
        ...

    @abc.abstractmethod
    async def ping(self, ip: str, count: int, timeout_s: float, *,
                   interval_s: float = 0.5, wait_s: float = 1.0) -> ProbeOutcome:
        """count echo requests interval_s apart, waiting wait_s for each reply; must return
        within timeout_s. 0 replies => ok=False; some lost => ok=True, warn=True."""

    @abc.abstractmethod
    async def dns_query(self, name: str, server: str, timeout_s: float) -> ProbeOutcome:
        ...

    @abc.abstractmethod
    async def portal_probe(self, timeout_s: float) -> ProbeOutcome:
        """GET http://connectivitycheck.gstatic.com/generate_204 bound to iface; 204 => ok."""

    async def http_get(self, url: str, timeout_s: float) -> ProbeOutcome:
        """GET url over the Wi-Fi iface without following redirects; ok only on HTTP 200.
        A 30x => ok=False, detail "redirect → <location>". Default: not supported."""
        return ProbeOutcome(False, "HTTP test not supported by this backend", error=True)

    supports_http_fetch = False

    async def http_fetch(self, method: str, url: str, data: Optional[list[tuple[str, str]]],
                         timeout_s: float) -> HttpResponse:
        """One GET/POST (form-encoded data) over the Wi-Fi iface, cookies kept for the current
        AP, redirects NOT followed. Used by the captive-portal click-through (goatfi.portal).
        Backends that implement it set supports_http_fetch = True."""
        return HttpResponse(0, url, error="not supported by this backend", tool_error=True)

    @abc.abstractmethod
    async def teardown(self) -> None:
        """Release DHCP lease, disconnect, flush addresses. Called after every AP test."""

    @abc.abstractmethod
    async def client_mac(self) -> Optional[str]:
        ...

    async def close(self) -> None:
        """Called once on app exit: kill our wpa_supplicant/dhcp client, restore iface."""
        await self.teardown()

    # ── interface selection / takeover (additive; defaults keep simple backends working) ──
    async def list_interfaces(self) -> list[WifiIface]:
        """Wireless interfaces on this machine. Must work before an iface is chosen."""
        return []

    async def plan_takeover(self, iface: str) -> list[TakeoverStep]:
        """What take_over(iface) would do, without doing it (shown in the confirm dialog)."""
        return []

    async def take_over(self, iface: str, plan: Optional[list[TakeoverStep]] = None) -> list[str]:
        """Make iface ours: switch self.iface, unmanage it from other daemons. Returns log lines.
        plan: the (confirmed) result of plan_takeover(iface); computed fresh when None."""
        self.iface = iface
        return []

    async def release(self) -> list[str]:
        """Undo exactly what take_over changed. Idempotent. Returns log lines."""
        return []

    def release_sync(self) -> list[str]:
        """Blocking release() for atexit / signal handlers (no event loop available)."""
        return []

