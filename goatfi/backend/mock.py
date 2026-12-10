"""MockBackend: a fake conference venue. Runs anywhere (macOS too), no root, no radio.

~14 physical APs across Cisco, Aruba, Ubiquiti, Ruckus, Cisco Meraki and Juniper Mist with
2.4 + 5 GHz radios (some 6 GHz) for each configured SSID, plus neighbour SSIDs and an 802.1X
SSID. A few APs carry seeded failure modes so every verdict shows up in a rehearsal.

GOATFI_MOCK_FAST=1 divides every delay by 20 (tests).
"""
from __future__ import annotations

import asyncio
import os
import random
from dataclasses import dataclass, replace
from typing import Optional

import copy

from urllib.parse import parse_qsl, urlsplit

from goatfi.backend.base import (
    Backend, HttpResponse, Lease, PreflightIssue, ProbeOutcome, TakeoverStep, WifiIface,
)
from goatfi.config import Config
from goatfi.models import Band, Credential, ScanResult, Security

# failure modes
OK = "OK"
WRONG_KEY = "WRONG_KEY"
ASSOC_REJECT = "ASSOC_REJECT"
DHCP_TIMEOUT = "DHCP_TIMEOUT"
ARP_FAIL = "ARP_FAIL"
GW_ICMP_DROP = "GW_ICMP_DROP"
NO_INTERNET = "NO_INTERNET"
DNS_FAIL = "DNS_FAIL"            # venue (DHCP-provided) DNS broken; 1.1.1.1 still works
CAPTIVE_PORTAL = "CAPTIVE_PORTAL"   # login portal (email + password): GoatFi must not get past it

PORTAL_HOST = "portal.confcenter.example"

# real vendor IE OUIs (what identify() looks for in vendor-specific IEs)
_IE = {
    "Cisco": ["00:40:96", "00:50:f2"],
    "Aruba": ["00:0b:86", "00:50:f2"],
    "Ubiquiti": ["00:27:22", "00:15:6d", "00:50:f2"],
    "Ruckus": ["00:13:92", "00:50:f2"],
    "Cisco Meraki": ["00:18:0a", "00:50:f2"],
    "Juniper Mist": ["5c:5b:35", "00:50:f2"],
    "TP-Link": ["00:50:f2"],
    "Netgear": ["00:50:f2"],
}


@dataclass
class _AP:
    vendor: str
    oui: str                 # real OUI of the vendor
    name: Optional[str]
    ch24: int
    ch5: int
    ch6: Optional[int]       # 6 GHz channel or None
    base_signal: float
    mode: str = OK
    la_bssids: bool = False  # Meraki-style locally administered BSSIDs
    gen: str = "Wi-Fi 6"
    ssids: Optional[list[str]] = None   # override (neighbours)


_VENUE = [
    _AP("Cisco", "f8:4f:57", "HALL-A-AP01", 1, 36, None, -48),
    _AP("Cisco", "00:3a:98", "HALL-A-AP02", 6, 44, None, -55, mode=WRONG_KEY),
    _AP("Cisco", "70:10:5c", "HALL-B-AP03", 11, 149, 37, -61, gen="Wi-Fi 6E"),
    _AP("Aruba", "24:de:c6", "LOBBY-AP-315-01", 1, 52, None, -57, mode=ASSOC_REJECT),
    _AP("Aruba", "94:b4:0f", "LOBBY-AP-315-02", 6, 100, None, -64),
    _AP("Aruba", "20:4c:03", "BALLROOM-AP-635", 11, 157, 5, -59, mode=DHCP_TIMEOUT, gen="Wi-Fi 6E"),
    _AP("Ubiquiti", "78:8a:20", None, 1, 40, None, -66, mode=ARP_FAIL, gen="Wi-Fi 5"),
    _AP("Ubiquiti", "24:a4:3c", None, 6, 161, 21, -52, gen="Wi-Fi 7"),
    _AP("Ruckus", "c4:01:7c", "R750-MEZZ-1", 11, 48, None, -63, mode=GW_ICMP_DROP),
    _AP("Ruckus", "ec:58:ea", "R650-MEZZ-2", 1, 108, None, -69, mode=NO_INTERNET),
    _AP("Cisco Meraki", "88:15:44", None, 6, 116, None, -54, la_bssids=True),
    _AP("Cisco Meraki", "e0:55:3d", None, 11, 132, 53, -60, mode=DNS_FAIL, la_bssids=True, gen="Wi-Fi 6E"),
    _AP("Juniper Mist", "5c:5b:35", "EXEC-LOUNGE-AP43", 1, 140, None, -58, mode=CAPTIVE_PORTAL),
    _AP("Juniper Mist", "d4:20:b0", "BOARDROOM-AP45", 6, 64, 69, -50, gen="Wi-Fi 6E"),
    # neighbouring venue
    _AP("TP-Link", "50:c7:bf", None, 6, 36, None, -78, ssids=["HotelLobby-Guest"], gen="Wi-Fi 5"),
    _AP("Netgear", "a0:40:a0", None, 11, 157, None, -81, ssids=["HotelLobby-Guest", "BizCenter"],
        gen="Wi-Fi 5"),
]

ENTERPRISE_SSID = "ConfCenter-Secure"

_FAST = 20.0


def _ch_freq(band: Band, ch: int) -> int:
    if band == Band.GHZ_2_4:
        return 2407 + 5 * ch
    if band == Band.GHZ_5:
        return 5000 + 5 * ch
    return 5950 + 5 * ch


def _mac(octets: list[int]) -> str:
    return ":".join(f"{o & 0xff:02x}" for o in octets)


# fake machine: the laptop's internal card (online via NetworkManager), a USB adapter, one down
MOCK_IFACES = [
    WifiIface("wlp2s0", phy="phy0", mac="f4:26:79:3a:10:01", driver="iwlwifi",
              chipset="Intel Wi-Fi 6E AX210", is_usb=False, up=True, connected_ssid="HomeWiFi",
              managed_by="NetworkManager", supports_sae=True, supports_6ghz=True,
              bands=["2.4", "5", "6"], default_route=True),
    WifiIface("wlx00c0ca123456", phy="phy1", mac="00:c0:ca:12:34:56", driver="mt7921u",
              chipset="ALFA AWUS036AXML (MediaTek MT7921AU)", is_usb=True, up=True,
              managed_by="NetworkManager", supports_sae=True, supports_6ghz=True,
              bands=["2.4", "5", "6"]),
    WifiIface("wlan1", phy="phy2", mac="00:13:ef:aa:bb:cc", driver="rtl8xxxu",
              chipset="Realtek RTL8188EUS", is_usb=True, up=False, supports_sae=False,
              bands=["2.4"]),
]


class MockBackend(Backend):
    def __init__(self, cfg: Config, seed: Optional[int] = None):
        self.cfg = cfg
        self.iface = cfg.iface
        self.rng = random.Random(seed)
        self._ssids = [c.ssid for c in cfg.networks] or ["ConfCenter"]
        self._open_ssids = {c.ssid for c in cfg.networks if not c.psk}   # blank PSK = open guest network
        self._authorized: set[tuple[str, str]] = set()   # (ssid, client MAC) let through a portal
        self._radios: list[tuple[ScanResult, _AP]] = []
        self._by_bssid: dict[str, tuple[ScanResult, _AP]] = {}
        self._assoc: Optional[tuple[ScanResult, _AP]] = None
        self._lease: Optional[Lease] = None
        self._mac = "dc:a6:32:6f:47:01"   # a Raspberry Pi
        self.ifaces = copy.deepcopy(MOCK_IFACES)
        self._undo: list[TakeoverStep] = []
        self.takeover_log: list[str] = []      # every command "run" (tests / rehearsal)
        self.release_calls = 0
        self._build()

    # ---------------------------------------------------------------- venue
    def _build(self) -> None:
        for i, ap in enumerate(_VENUE):
            o = [int(x, 16) for x in ap.oui.split(":")]
            base = o + [0x10 + i, (0x3c * (i + 1)) & 0xff, 0x40]
            ssids = list(ap.ssids or self._ssids)
            if ap.ssids is None and ap.vendor in ("Cisco", "Aruba"):
                ssids.append(ENTERPRISE_SSID)
            bands = [(Band.GHZ_2_4, ap.ch24, 20), (Band.GHZ_5, ap.ch5, 80)]
            if ap.ch6:
                bands.append((Band.GHZ_6, ap.ch6, 160))
            for r, (band, ch, width) in enumerate(bands):
                for w, ssid in enumerate(ssids):
                    if ssid in self._open_ssids and band == Band.GHZ_6:
                        continue                    # 6 GHz has no open networks (OWE only)
                    b = list(base)
                    b[5] = base[5] + r * 0x10 + w
                    if ap.la_bssids:
                        b[0] |= 0x02
                    if ssid == ENTERPRISE_SSID:
                        sec = Security.ENTERPRISE
                    elif ssid in self._open_ssids:
                        sec = Security.OPEN
                    elif band == Band.GHZ_6:
                        sec = Security.WPA3_SAE
                    elif i % 4 == 2:
                        sec = Security.WPA2_WPA3
                    else:
                        sec = Security.WPA2_PSK
                    sig = ap.base_signal + {Band.GHZ_2_4: 4, Band.GHZ_5: 0, Band.GHZ_6: -6}[band]
                    sr = ScanResult(
                        bssid=_mac(b), ssid=ssid, freq_mhz=_ch_freq(band, ch), channel=ch,
                        band=band, signal_dbm=float(sig), security=sec,
                        pmf_required=sec == Security.WPA3_SAE,
                        vendor=ap.vendor, vendor_source="oui+ie", ap_name=ap.name,
                        wifi_gen=ap.gen, chan_width_mhz=width,
                        spatial_streams=2 if band == Band.GHZ_2_4 else 4,
                        vendor_ie_ouis=list(_IE.get(ap.vendor, [])),
                        base_mac=_mac(base),
                    )
                    self._radios.append((sr, ap))
                    self._by_bssid[sr.bssid] = (sr, ap)

    def failure_for(self, bssid: str) -> str:
        """Seeded failure mode of the AP that owns bssid (OK if none)."""
        hit = self._by_bssid.get(bssid.lower())
        return hit[1].mode if hit else OK

    @property
    def failure_modes(self) -> dict[str, str]:
        return {b: ap.mode for b, (_, ap) in self._by_bssid.items()}

    # ---------------------------------------------------------------- timing
    async def _delay(self, lo: float, hi: float) -> float:
        d = self.rng.uniform(lo, hi)
        if os.environ.get("GOATFI_MOCK_FAST") == "1":
            d /= _FAST
        await asyncio.sleep(d)
        return d

    async def _wait(self, seconds: float) -> None:
        if os.environ.get("GOATFI_MOCK_FAST") == "1":
            seconds /= _FAST
        await asyncio.sleep(seconds)

    # ---------------------------------------------------------------- Backend API
    # ---------------------------------------------------------------- interfaces / takeover
    async def list_interfaces(self) -> list[WifiIface]:
        await self._delay(0.2, 0.5)
        return copy.deepcopy(self.ifaces)

    async def plan_takeover(self, iface: str) -> list[TakeoverStep]:
        w = next((i for i in self.ifaces if i.name == iface), None)
        steps: list[TakeoverStep] = []
        if w is not None and w.default_route:
            steps.append(TakeoverStep(f"{iface} carries this machine's internet right now: "
                                      "taking it over will drop that connection"))
        steps.append(TakeoverStep("unblock Wi-Fi radios", ["rfkill", "unblock", "wifi"]))
        if w is not None and w.managed_by == "NetworkManager":
            steps.append(TakeoverStep(
                f"tell NetworkManager to leave {iface} alone",
                ["nmcli", "dev", "set", iface, "managed", "no"],
                undo=["nmcli", "dev", "set", iface, "managed", "yes"],
                undo_description=f"hand {iface} back to NetworkManager"))
        steps.append(TakeoverStep(f"bring {iface} up", ["ip", "link", "set", iface, "up"]))
        return steps

    async def take_over(self, iface: str, plan=None) -> list[str]:
        self.iface = iface
        self.cfg.iface = iface
        steps = plan if plan is not None else await self.plan_takeover(iface)
        lines = []
        for st in steps:
            if not st.cmd:
                lines.append(f"note: {st.description}")
                continue
            self.takeover_log.append(" ".join(st.cmd))
            lines.append(f"✓ {st.description}  [{' '.join(st.cmd)}] (mock)")
            if st.undo:
                self._undo.append(st)
        for w in self.ifaces:
            if w.name == iface:
                w.managed_by, w.up, w.connected_ssid, w.default_route = None, True, None, False
        return lines

    def release_sync(self) -> list[str]:
        self.release_calls += 1
        lines = []
        while self._undo:
            st = self._undo.pop()
            self.takeover_log.append(" ".join(st.undo))
            lines.append(f"✓ {st.undo_description}  [{' '.join(st.undo)}] (mock)")
        return lines

    async def release(self) -> list[str]:
        return self.release_sync()

    async def preflight(self) -> list[PreflightIssue]:
        await self._delay(0.2, 0.5)
        return []

    async def scan(self) -> list[ScanResult]:
        await self._delay(1.5, 3.0)
        fresh = []
        for sr, _ in self._radios:
            jitter = self.rng.gauss(0, 2.0)
            fresh.append(replace(sr, signal_dbm=round(sr.signal_dbm + jitter, 1),
                                 vendor_ie_ouis=list(sr.vendor_ie_ouis)))
        try:
            from goatfi.backend.identify import identify
        except ImportError:
            return fresh
        preset = {r.bssid: r for r in fresh}
        try:
            out = identify(fresh)
        except Exception:
            return fresh
        # identify() works from raw IEs the mock doesn't have: keep our values where it found none
        for r in out:
            p = preset.get(r.bssid)
            if p is None:
                continue
            for f in ("vendor", "vendor_source", "ap_name", "wifi_gen", "chan_width_mhz",
                      "spatial_streams", "base_mac"):
                if getattr(r, f) is None:
                    setattr(r, f, getattr(p, f))
        return out

    async def associate(self, target: ScanResult, cred: Credential, timeout_s: float) -> ProbeOutcome:
        self._assoc = None
        hit = self._by_bssid.get(target.bssid.lower())
        if hit is None:
            await self._wait(min(timeout_s, 4.0))
            return ProbeOutcome(False, f"NOT_FOUND {target.freq_mhz}MHz")
        sr, ap = hit
        if self.cfg.randomize_mac:
            b = [self.rng.randrange(256) for _ in range(6)]
            b[0] = (b[0] & 0xFC) | 0x02
            self._mac = _mac(b)
        d = await self._delay(0.8, 3.0)
        if sr.security not in (Security.OPEN,) and not cred.psk:
            return ProbeOutcome(False, f"WRONG_KEY (no PSK) {d:.1f}s {sr.freq_mhz}MHz")
        if ap.mode == WRONG_KEY:
            return ProbeOutcome(False, f"WRONG_KEY (4-way handshake failed) {d:.1f}s {sr.freq_mhz}MHz")
        if ap.mode == ASSOC_REJECT:
            return ProbeOutcome(False, f"ASSOC_REJECT(17) {d:.1f}s {sr.freq_mhz}MHz")
        self._assoc = hit
        km = {Security.WPA3_SAE: "SAE", Security.WPA2_WPA3: "SAE", Security.OPEN: "NONE"}.get(
            sr.security, "WPA2-PSK")
        return ProbeOutcome(True, f"connected {d:.1f}s {sr.freq_mhz}MHz {km}", rtt_ms=d * 1000)

    def _net(self) -> int:
        return 20 + (_VENUE.index(self._assoc[1]) % 8) if self._assoc else 20

    async def dhcp(self, timeout_s: float) -> tuple[ProbeOutcome, Optional[Lease]]:
        if self._assoc is None:
            await self._wait(min(timeout_s, 2.0))
            return ProbeOutcome(False, "not associated"), None
        if self._assoc[1].mode == DHCP_TIMEOUT:
            await self._wait(timeout_s)
            return ProbeOutcome(False, f"timeout (mock, {timeout_s:.1f}s)"), None
        d = await self._delay(0.5, 4.0)
        n = self._net()
        lease = Lease(ip=f"10.{n}.{self.rng.randrange(0, 4)}.{self.rng.randrange(10, 250)}",
                      prefix=22, gateway=f"10.{n}.0.1", dns_servers=[f"10.{n}.0.53", f"10.{n}.0.54"])
        self._lease = lease
        return ProbeOutcome(True, f"{lease.ip}/{lease.prefix} gw {lease.gateway} {d:.1f}s",
                            rtt_ms=d * 1000), lease

    def _mode(self) -> str:
        return self._assoc[1].mode if self._assoc else OK

    async def arping(self, ip: str, count: int, timeout_s: float) -> ProbeOutcome:
        if self._lease is None or self._mode() == ARP_FAIL:
            await self._wait(timeout_s)
            return ProbeOutcome(False, f"no ARP reply from {ip} (0/{count})")
        await self._delay(0.05, min(1.0, timeout_s))
        rtt = self.rng.uniform(0.8, 6.0)
        gw_mac = "00:00:5e:00:01:" + ip.split(".")[1][-2:].zfill(2)
        return ProbeOutcome(True, f"{count}/{count} {gw_mac} {rtt:.1f}ms", rtt_ms=rtt)

    async def ping(self, ip: str, count: int, timeout_s: float, *,
                   interval_s: float = 0.5, wait_s: float = 1.0) -> ProbeOutcome:
        if self._lease is None:
            return ProbeOutcome(False, "network unreachable", error=True)
        mode = self._mode()
        is_gw = ip == self._lease.gateway
        if (is_gw and mode == GW_ICMP_DROP) or (not is_gw and (mode == NO_INTERNET or self._captive())):
            # like `ping -c N -i I -W W`: last request after (N-1)*I, then wait W for it
            await self._wait(min(timeout_s, max(0, count - 1) * interval_s + wait_s))
            return ProbeOutcome(False, f"0/{count} replies (100% loss)")
        await self._delay(max(0, count - 1) * interval_s, max(0, count - 1) * interval_s + 0.1)
        rtt = self.rng.uniform(1.0, 8.0) if is_gw else self.rng.uniform(9.0, 45.0)
        return ProbeOutcome(True, f"{count}/{count} avg {rtt:.1f}ms", rtt_ms=rtt)

    async def dns_query(self, name: str, server: str, timeout_s: float) -> ProbeOutcome:
        mode = self._mode()
        venue_dns = self._lease is not None and server in self._lease.dns_servers
        if self._lease is None or mode == NO_INTERNET or (mode == DNS_FAIL and venue_dns) or \
                (self._captive() and not venue_dns):
            await self._wait(timeout_s)
            return ProbeOutcome(False, f"@{server}: timeout")
        d = await self._delay(0.1, 1.5)
        ip = f"142.250.{self.rng.randrange(64, 200)}.{self.rng.randrange(1, 254)}"
        return ProbeOutcome(True, f"{name} → {ip} @{server} {d * 1000:.0f}ms", rtt_ms=d * 1000)

    async def http_get(self, url: str, timeout_s: float) -> ProbeOutcome:
        mode = self._mode()
        if self._lease is None or mode == NO_INTERNET:
            await self._wait(timeout_s)
            return ProbeOutcome(False, "no HTTP response (curl rc 28)")
        d = await self._delay(0.05, 0.6)
        if self._captive():
            return ProbeOutcome(False, f"302 redirect → {self._portal_entry()} {d * 1000:.0f}ms")
        return ProbeOutcome(True, f"200 {d * 1000:.0f}ms", rtt_ms=d * 1000)

    async def portal_probe(self, timeout_s: float) -> ProbeOutcome:
        mode = self._mode()
        if self._lease is None or mode == NO_INTERNET:
            await self._wait(timeout_s)
            return ProbeOutcome(False, "no HTTP response (curl rc 28)")
        d = await self._delay(0.1, 1.5)
        if self._captive():
            return ProbeOutcome(False, f"captive portal → {self._portal_entry()}")
        return ProbeOutcome(True, f"204 {d * 1000:.0f}ms", rtt_ms=d * 1000)

    # ---------------------------------------------------------------- captive portals
    def _portal_kind(self) -> Optional[str]:
        """login: needs email+password (EXEC-LOUNGE). click: guest splash + terms (open SSIDs)."""
        if self._assoc is None:
            return None
        sr, ap = self._assoc
        if ap.mode == CAPTIVE_PORTAL:
            return "login"
        if sr.security == Security.OPEN and ap.mode not in (NO_INTERNET,):
            return "click"
        return None

    def _captive(self) -> bool:
        kind = self._portal_kind()
        return kind is not None and (self._assoc[0].ssid, self._mac) not in self._authorized

    def _portal_entry(self) -> str:
        ap = self._assoc[1] if self._assoc else None
        tag = (ap.name or "ap") if ap else "ap"
        if self._portal_kind() == "login":
            return f"https://{PORTAL_HOST}/login?ap={tag}"
        return f"http://{PORTAL_HOST}/splash?ap={tag}"

    supports_http_fetch = True

    async def http_fetch(self, method: str, url: str, data, timeout_s: float) -> HttpResponse:
        """A tiny fake web: the connectivity check, a guest portal and a login portal."""
        if self._lease is None or self._mode() == NO_INTERNET:
            await self._wait(timeout_s)
            return HttpResponse(0, url, error="timeout")
        d = await self._delay(0.05, 0.3)
        ms = d * 1000
        u = urlsplit(url)
        html = "text/html; charset=utf-8"
        if not self._captive():
            if u.path.endswith("generate_204"):
                return HttpResponse(204, url, elapsed_ms=ms)
            return HttpResponse(200, url, content_type=html, body="<html><body>You're online.</body></html>",
                                elapsed_ms=ms)
        if u.hostname != PORTAL_HOST:
            return HttpResponse(302, url, location=self._portal_entry(), elapsed_ms=ms)
        ssid = self._assoc[0].ssid
        if u.path == "/login":
            return HttpResponse(200, url, content_type=html, elapsed_ms=ms, body=_LOGIN_PAGE)
        if u.path == "/splash":
            return HttpResponse(200, url, content_type=html, elapsed_ms=ms,
                                body=_SPLASH_PAGE.replace("{ssid}", ssid))
        if u.path == "/terms":
            return HttpResponse(200, url, content_type=html, elapsed_ms=ms, body=_TERMS_PAGE)
        if u.path == "/accept" and method.upper() == "POST":
            form = dict(data or [])
            if form.get("tos") == "yes" and form.get("token") == "c0ffee":
                self._authorized.add((ssid, self._mac))
                return HttpResponse(302, url, location="http://www.confcenter.example/welcome", elapsed_ms=ms)
            return HttpResponse(200, url, content_type=html, elapsed_ms=ms,
                                body=_TERMS_PAGE.replace("<h1>", "<p class=err>Please accept the terms.</p><h1>"))
        return HttpResponse(404, url, content_type=html, body="<html>not found</html>", elapsed_ms=ms)

    async def teardown(self) -> None:
        self._assoc = None
        self._lease = None
        await self._delay(0.05, 0.2)

    async def client_mac(self) -> Optional[str]:
        return self._mac


_SPLASH_PAGE = """<!doctype html><html><head><title>Welcome</title></head><body>
<h1>Welcome to {ssid}</h1><p>Free Wi-Fi for conference guests.</p>
<a class="btn" href="/terms">Get online</a>
<footer><a href="/privacy">Privacy policy</a> | <a href="/help">Help</a></footer></body></html>"""

_TERMS_PAGE = """<!doctype html><html><head><title>Terms of use</title></head><body>
<h1>Terms of use</h1><div class="tos">Be nice. Don't run a torrent tracker. ...</div>
<form method="post" action="/accept">
  <input type="hidden" name="token" value="c0ffee">
  <label><input type="checkbox" name="tos" value="yes" required> I agree to the terms of use</label>
  <label><input type="checkbox" name="offers" value="yes"> Send me offers from our partners</label>
  <button type="submit">Accept and connect</button>
</form>
<a href="/splash">Decline</a></body></html>"""

_LOGIN_PAGE = """<!doctype html><html><head><title>Executive Lounge</title></head><body>
<h1>Executive Lounge Wi-Fi</h1>
<form method="post" action="/auth">
  <label>Email <input type="email" name="email" required></label>
  <label>Password <input type="password" name="password" required></label>
  <button type="submit">Sign in</button>
</form></body></html>"""
