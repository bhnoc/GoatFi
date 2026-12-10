"""LinuxBackend: drives the radio with native tools only (no NetworkManager / nmcli for testing).

Interface takeover (take_over/release) may run `nmcli dev set IF managed no|yes` and
`systemctl stop|start iwd` once, to borrow the interface from the desktop and give it back.

Tools: iw, wpa_supplicant (our own instance, talked to over its AF_UNIX ctrl socket), ip,
dhcpcd | dhclient | udhcpc, arping, ping, dig, curl.

Everything that parses command output is a small pure function at module level so it can be
unit-tested without root, a radio or a network (see tests/test_linux_parsers.py).
"""
from __future__ import annotations

import asyncio
import atexit
import ipaddress
import itertools
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlencode, urlsplit

from goatfi.backend.base import (
    Backend, HttpResponse, Lease, PreflightIssue, ProbeOutcome, TakeoverStep, WifiIface,
)
from goatfi.config import Config
from goatfi.models import Credential, ScanResult, Security

RUN_DIR = Path("/run/goatfi")
WPA_CTRL_DIR = RUN_DIR / "wpa"
LEASE_ENV = RUN_DIR / "lease.env"
PORTAL_URL = "http://connectivitycheck.gstatic.com/generate_204"
PORTAL_HOST = "connectivitycheck.gstatic.com"
PORTAL_UA = "Mozilla/5.0 (X11; Linux x86_64) GoatFi"   # some portals only serve browsers
PORTAL_MAX_BYTES = 1_000_000
POLICY_TABLE = "4242"
POLICY_PRIO = "4242"
DHCP_ORDER = ("dhcpcd", "dhclient", "udhcpc")
RESOLV_CONF = Path("/etc/resolv.conf")
ASSOC_RETRY_DELAY_S = 1.0
# 802.11 status codes worth one more try: 16 auth timeout, 17 AP full, 30 rejected temporarily,
# 33/34 insufficient bandwidth / poor channel conditions
TRANSIENT_ASSOC_STATUS = {"16", "17", "30", "33", "34"}

_IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")
_MAC_RE = re.compile(r"([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})")


# --------------------------------------------------------------------------- subprocess helper

@dataclass
class CmdResult:
    rc: int
    out: str
    err: str
    timed_out: bool = False
    elapsed_ms: float = 0.0

    @property
    def text(self) -> str:
        return (self.out + "\n" + self.err).strip()


def _env() -> dict:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


async def run_cmd(cmd: list[str], timeout: float, *, out_file: Optional[Path] = None) -> CmdResult:
    """Run cmd with a hard timeout. Never hangs: kills on timeout and on task cancellation.

    out_file: send stdout+stderr to a file instead of pipes. Needed for commands that daemonize
    (dhcpcd, dhclient): a forked child inheriting our pipe would keep communicate() waiting forever.
    """
    t0 = time.monotonic()
    fh = None
    try:
        if out_file is not None:
            fh = open(out_file, "wb")
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=fh, stderr=fh, env=_env(),
                start_new_session=True)
        else:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=_env(), start_new_session=True)
    except FileNotFoundError:
        if fh:
            fh.close()
        return CmdResult(127, "", f"{cmd[0]}: not found", elapsed_ms=0.0)
    except PermissionError as e:
        if fh:
            fh.close()
        return CmdResult(126, "", f"{cmd[0]}: {e}", elapsed_ms=0.0)

    timed_out = False
    out_b, err_b = b"", b""
    try:
        if out_file is not None:
            await asyncio.wait_for(proc.wait(), timeout)
        else:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        timed_out = True
        _kill(proc)
        try:
            if out_file is None:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), 2)
            else:
                await asyncio.wait_for(proc.wait(), 2)
        except (asyncio.TimeoutError, Exception):
            pass
    except asyncio.CancelledError:
        _kill(proc)
        raise
    finally:
        if fh:
            fh.close()
    if out_file is not None:
        try:
            out_b = out_file.read_bytes()
        except OSError:
            out_b = b""
    rc = proc.returncode if proc.returncode is not None else -9
    return CmdResult(rc, out_b.decode(errors="replace"), err_b.decode(errors="replace"),
                     timed_out, (time.monotonic() - t0) * 1000)


def _kill(proc) -> None:
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    except Exception:
        pass


def _tail(text: str, n: int = 160) -> str:
    text = " ".join(text.split())
    return text[-n:]


# --------------------------------------------------------------------------- pure parsers

def parse_ping(text: str) -> tuple[int, int, float, Optional[float]]:
    """iputils / busybox ping output -> (transmitted, received, loss_pct, avg_rtt_ms)."""
    tx = rx = 0
    loss = 100.0
    avg = None
    m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received", text)
    if m:
        tx, rx = int(m.group(1)), int(m.group(2))
    m = re.search(r"([\d.]+)% packet loss", text)
    if m:
        loss = float(m.group(1))
    elif tx:
        loss = 100.0 * (tx - rx) / tx
    m = re.search(r"(?:rtt|round-trip) min/avg/max(?:/mdev)? = [\d.]+/([\d.]+)/", text)
    if m:
        avg = float(m.group(1))
    return tx, rx, loss, avg


def detect_arping_flavor(version_text: str, realpath: str = "") -> str:
    """'iputils' | 'habets' | 'busybox' from `arping -V` output (+ resolved binary path)."""
    t = version_text.lower()
    if "busybox" in t or "busybox" in realpath.lower():
        return "busybox"
    if "habets" in t or re.search(r"^arping \d", t, re.M):
        return "habets"
    return "iputils"


def arping_cmd(flavor: str, iface: str, ip: str, count: int, timeout_s: float) -> list[str]:
    w = str(max(1, int(round(timeout_s))))
    if flavor == "habets":
        # Thomas Habets arping: -i iface; deadline semantics of -w differ between versions,
        # so we rely on -c plus our own subprocess timeout.
        return ["arping", "-i", iface, "-c", str(count), ip]
    # iputils and busybox share -I/-c/-w
    return ["arping", "-I", iface, "-c", str(count), "-w", w, ip]


def parse_arping(text: str) -> tuple[int, list[float], list[str]]:
    """Any arping flavour -> (replies, rtts_ms, distinct replying MACs)."""
    rtts: list[float] = []
    macs: list[str] = []
    replies = 0
    for line in text.splitlines():
        low = line.lower()
        # iputils / busybox: "Unicast reply from 10.0.0.1 [AA:BB:CC:DD:EE:FF]  1.234ms"
        # habets: "60 bytes from aa:bb:cc:dd:ee:ff (10.0.0.1): index=0 time=1.234 msec"
        if "reply from" in low or ("bytes from" in low and "time=" in low):
            replies += 1
            mm = _MAC_RE.search(line)
            if mm:
                mac = mm.group(1).lower()
                if mac not in macs:
                    macs.append(mac)
            mt = re.search(r"time=([\d.]+)\s*(usec|msec|ms|sec)?", line) or \
                re.search(r"([\d.]+)\s*(ms|usec|msec)\b", line)
            if mt:
                v = float(mt.group(1))
                unit = (mt.group(2) or "ms").lower()
                if unit == "usec":
                    v /= 1000.0
                elif unit == "sec":
                    v *= 1000.0
                rtts.append(v)
    if replies == 0:
        m = re.search(r"Received (\d+) (?:response|reply|replies)", text)
        if m:
            replies = int(m.group(1))
    return replies, rtts, macs


def parse_dig_short(text: str) -> list[str]:
    """`dig +short` output -> A records (CNAME lines and errors ignored)."""
    return [ln.strip() for ln in text.splitlines() if _IPV4_RE.match(ln.strip())]


def parse_curl_probe(text: str) -> tuple[int, str]:
    """`-w '%{http_code} %{redirect_url}'` -> (code, redirect_url)."""
    parts = text.strip().split(None, 1)
    if not parts:
        return 0, ""
    try:
        code = int(parts[0])
    except ValueError:
        return 0, ""
    return code, parts[1].strip() if len(parts) > 1 else ""


def classify_portal(code: int, url: str) -> ProbeOutcome:
    if code == 204:
        return ProbeOutcome(True, "204 no portal")
    if 300 <= code < 400:
        return ProbeOutcome(False, f"captive portal → {url or 'redirect ' + str(code)}")
    if code == 200:
        return ProbeOutcome(False, "captive portal (HTTP 200 instead of 204)")
    if code == 0:
        return ProbeOutcome(False, "no HTTP response")
    return ProbeOutcome(False, f"unexpected HTTP {code}")


def ping_cmd(iface: str, ip: str, count: int, interval_s: float, wait_s: float) -> list[str]:
    """Exactly `count` echo requests, interval_s apart, wait_s for each reply.

    No -w deadline on purpose: with -w, iputils keeps sending past -c until a reply arrives
    (measured: `-c 2 -w 3` to a dead host sent 6). Without it a dead host costs
    (count-1)*interval + wait (1.5 s for 2 / 0.5 / 1).
    """
    iv = f"{max(0.2, interval_s):g}"           # < 0.2 s needs root on iputils
    w = f"{max(0.1, wait_s):g}"
    return ["ping", "-n", "-I", iface, "-c", str(max(1, count)), "-i", iv, "-W", w, ip]


def classify_ping(text: str, err: str, rc: int, count: int) -> ProbeOutcome:
    """ping output -> outcome: 0 replies FAIL, some lost PASS+warn, rc>1 with no stats = error."""
    tx, rx, loss, avg = parse_ping(text)
    if rx == 0:
        if not tx and (err.strip() or rc not in (0, 1)):
            # tool/route error (e.g. "Network is unreachable", bad iface): no packets went out
            return ProbeOutcome(False, _tail(err, 60) or f"ping rc {rc}", error=True)
        return ProbeOutcome(False, f"0/{tx or count} replies (100% loss)")
    det = f"{rx}/{tx} avg {avg:.1f}ms" if avg is not None else f"{rx}/{tx}"
    if rx < tx:
        return ProbeOutcome(True, f"{det} ({loss:.0f}% loss)", warn=True, rtt_ms=avg)
    return ProbeOutcome(True, det, rtt_ms=avg)


def parse_curl_http(text: str) -> tuple[int, str, Optional[float]]:
    """`-w '%{http_code} %{redirect_url} %{time_total}'` -> (code, redirect_url, seconds).

    redirect_url is empty when there is no Location, which leaves two spaces: "200  0.092213".
    """
    parts = text.strip().split()
    if not parts:
        return 0, "", None
    try:
        code = int(parts[0])
    except ValueError:
        return 0, "", None
    t: Optional[float] = None
    rest = parts[1:]
    if rest:
        try:
            t = float(rest[-1])
            rest = rest[:-1]
        except ValueError:
            pass
    return code, " ".join(rest), t


def classify_http(code: int, redirect: str, seconds: Optional[float], rc: int = 0) -> ProbeOutcome:
    """PASS only on 200. 30x => FAIL "redirect → url". No response => FAIL with curl rc."""
    ms = seconds * 1000 if seconds is not None else None
    tm = f" {ms:.0f}ms" if ms is not None else ""
    if code == 200:
        return ProbeOutcome(True, f"200{tm}", rtt_ms=ms)
    if code == 0:
        why = {6: "could not resolve host", 7: "connection refused/failed", 28: "timeout"}.get(rc, "")
        return ProbeOutcome(False, f"no HTTP response (curl rc {rc}{': ' + why if why else ''})",
                            error=rc in (2, 3, 4, 126, 127))
    if 300 <= code < 400:
        return ProbeOutcome(False, f"{code} redirect → {redirect or '?'}{tm}", rtt_ms=ms)
    return ProbeOutcome(False, f"HTTP {code}{tm}", rtt_ms=ms)


def parse_http_headers(text: str) -> tuple[int, dict[str, str]]:
    """A curl -D dump -> (status, lower-cased headers) of the last response (skips 100 Continue)."""
    blocks = [b for b in re.split(r"\r?\n\r?\n", text or "") if b.strip()]
    status, headers = 0, {}
    for blk in blocks:
        lines = blk.splitlines()
        m = re.match(r"HTTP/[\d.]+\s+(\d{3})", lines[0].strip()) if lines else None
        if not m:
            continue
        status, headers = int(m.group(1)), {}
        for ln in lines[1:]:
            k, sep, v = ln.partition(":")
            if sep:
                headers[k.strip().lower()] = v.strip()
    return status, headers


def decode_body(raw: bytes, content_type: str) -> str:
    m = re.search(r"charset=([\w.-]+)", content_type or "", re.I)
    enc = m.group(1) if m else "utf-8"
    try:
        return raw.decode(enc, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def parse_ip_addr_json(text: str) -> Optional[tuple[str, int]]:
    """`ip -4 -j addr show IF` -> (ip, prefix) of the first global inet address."""
    try:
        data = json.loads(text or "[]")
    except json.JSONDecodeError:
        return None
    for link in data:
        for a in link.get("addr_info", []):
            if a.get("family") == "inet" and a.get("scope", "global") != "host":
                if str(a.get("local", "")).startswith("169.254."):
                    continue
                return a["local"], int(a.get("prefixlen", 32))
    return None


def parse_ip_route_json(text: str) -> Optional[str]:
    """`ip -4 -j route show dev IF default` -> gateway of the lowest-metric default route."""
    try:
        data = json.loads(text or "[]")
    except json.JSONDecodeError:
        return None
    best = None
    for r in data:
        if r.get("dst", "default") == "default" and r.get("gateway"):
            m = int(r.get("metric", 0))
            if best is None or m < best[0]:
                best = (m, r["gateway"])
    return best[1] if best else None


def parse_resolv_conf(text: str) -> list[str]:
    out = []
    for ln in text.splitlines():
        p = ln.split()
        if len(p) >= 2 and p[0] == "nameserver" and _IPV4_RE.match(p[1]):
            out.append(p[1])
    return out


def parse_resolvectl_dns(text: str) -> list[str]:
    """`resolvectl dns IF` ("Link 3 (wlan0): 10.0.0.1 fe80::1") -> IPv4 servers of that link."""
    out: list[str] = []
    for ln in text.splitlines():
        m = re.match(r"\s*Link \d+ \([^)]*\):(.*)$", ln)
        if m:
            out += [t for t in m.group(1).split() if _IPV4_RE.match(t)]
    return out


def parse_ss_ssh_sessions(text: str) -> list[tuple[str, str]]:
    """`ss -Htn state established '( sport = :22 )'` -> [(local_ip, peer "ip:port")]."""
    out: list[tuple[str, str]] = []
    for ln in text.splitlines():
        t = ln.split()
        if len(t) < 4:
            continue
        local, peer = t[2], t[3]
        if ":" not in local:
            continue
        ip = local.rsplit(":", 1)[0].strip("[]").split("%", 1)[0]
        if ip.lower().startswith("::ffff:") and _IPV4_RE.match(ip[7:]):
            ip = ip[7:]
        out.append((ip, peer))
    return out


def parse_ip_addrs_by_iface(text: str) -> dict[str, str]:
    """`ip -j addr` -> {address: ifname}."""
    try:
        data = json.loads(text or "[]")
    except json.JSONDecodeError:
        return {}
    out: dict[str, str] = {}
    for link in data if isinstance(data, list) else []:
        for a in link.get("addr_info", []):
            if a.get("local") and link.get("ifname"):
                out[str(a["local"])] = link["ifname"]
    return out


def is_transient_assoc_failure(detail: str) -> bool:
    """Association rejects worth one quick retry (busy AP, AP full). Never WRONG_KEY. A plain TIMEOUT is
    left to the runner's cfg.retries so the two retry layers don't multiply."""
    m = re.match(r"ASSOC_REJECT\((\w+|\?)\)( timeout)?", detail)
    return bool(m) and (bool(m.group(2)) or m.group(1) in TRANSIENT_ASSOC_STATUS)


def parse_dhcpcd_dump(text: str) -> dict[str, str]:
    """`dhcpcd -4 -U IF` -> variables (quotes stripped)."""
    out = {}
    for ln in text.splitlines():
        m = re.match(r"^\s*([a-z_0-9]+)=(.*)$", ln)
        if m:
            out[m.group(1)] = m.group(2).strip().strip("'\"")
    return out


def parse_lease_env(text: str) -> dict[str, str]:
    """Our dhclient/udhcpc hook script writes key=value lines."""
    out = {}
    for ln in text.splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def parse_dhclient_leases(text: str) -> Optional[dict[str, str]]:
    """Last `lease { ... }` block of an ISC dhclient lease file -> ip/mask/router/dns."""
    blocks = re.findall(r"lease\s*\{(.*?)\}", text, re.S)
    if not blocks:
        return None
    b = blocks[-1]
    out: dict[str, str] = {}
    m = re.search(r"fixed-address\s+([\d.]+);", b)
    if m:
        out["ip"] = m.group(1)
    for key, opt in (("mask", "subnet-mask"), ("router", "routers"), ("dns", "domain-name-servers")):
        m = re.search(rf"option\s+{opt}\s+([^;]+);", b)
        if m:
            out[key] = " ".join(x.strip() for x in m.group(1).split(","))
    return out or None


def mask_to_prefix(mask: str) -> int:
    if mask.isdigit():
        return int(mask)
    return ipaddress.IPv4Network(f"0.0.0.0/{mask}").prefixlen


def parse_sae_support(phy_info: str) -> bool:
    """`iw phy PHY info` -> True if the driver can do SAE (host SME auth or SAE offload)."""
    if re.search(r"\[\s*SAE_OFFLOAD\s*\]", phy_info):
        return True
    in_cmds = False
    for ln in phy_info.splitlines():
        s = ln.strip()
        if s.startswith("Supported commands"):
            in_cmds = True
            continue
        if in_cmds:
            if not s.startswith("*"):
                in_cmds = False
                continue
            if s.lstrip("* ").strip() == "authenticate":
                return True
    return False


def is_busy_error(text: str) -> bool:
    return "busy" in text.lower() or "(-16)" in text


def parse_nmcli_devices(text: str) -> dict[str, str]:
    """`nmcli -t -f DEVICE,STATE device` -> {dev: state}."""
    out = {}
    for ln in text.splitlines():
        p = ln.split(":")
        if len(p) >= 2:
            out[p[0]] = p[1]
    return out


def parse_networkctl_list(text: str) -> dict[str, str]:
    """`networkctl list --no-legend --no-pager` -> {link: setup_state}."""
    out = {}
    for ln in text.splitlines():
        p = ln.split()
        if len(p) >= 5 and p[0].isdigit():
            out[p[1]] = p[4]
    return out


def find_conflicting_managers(procs: Iterable[tuple[int, str, str]], iface: str,
                              our_pids: Iterable[int] = ()) -> list[PreflightIssue]:
    """procs: (pid, comm, cmdline). Detect other daemons that would fight over iface.

    NetworkManager / systemd-networkd are refined by the caller with nmcli / networkctl.
    """
    ours = set(our_pids)
    issues: list[PreflightIssue] = []
    seen = set()
    for pid, comm, cmdline in procs:
        if pid in ours or "/run/goatfi" in cmdline:
            continue
        if comm == "iwd" and "iwd" not in seen:
            seen.add("iwd")
            issues.append(PreflightIssue(
                "error", "iwd is running and will grab the Wi-Fi interface",
                "sudo systemctl stop iwd"))
        elif comm == "wpa_supplicant":
            args = cmdline.split()
            on_iface = any(a == f"-i{iface}" for a in args) or any(
                a == "-i" and i + 1 < len(args) and args[i + 1] == iface for i, a in enumerate(args))
            if on_iface and "wpas" not in seen:
                seen.add("wpas")
                issues.append(PreflightIssue(
                    "error", f"another wpa_supplicant (pid {pid}) is managing {iface}",
                    f"sudo systemctl stop wpa_supplicant@{iface} wpa_supplicant  (or: sudo kill {pid})"))
        elif comm == "dhcpcd" and "dhcpcd" not in seen:
            seen.add("dhcpcd")
            issues.append(PreflightIssue(
                "warn", f"a system dhcpcd (pid {pid}) is running and may also configure {iface}",
                f"sudo systemctl stop dhcpcd  (or add 'denyinterfaces {iface}' to /etc/dhcpcd.conf)"))
    return issues


# --------------------------------------------------------------------------- interface listing

SYS_NET = Path("/sys/class/net")


def parse_iw_dev(text: str) -> list[dict]:
    """`iw dev` -> [{name, phy, mac, type, ssid}] (netdev interfaces only, in order)."""
    out: list[dict] = []
    phy = ""
    cur: Optional[dict] = None
    for ln in text.splitlines():
        s = ln.strip()
        m = re.match(r"phy#(\d+)", s)
        if m:
            phy, cur = f"phy{m.group(1)}", None
            continue
        if s.startswith("Interface "):
            cur = {"name": s.split(None, 1)[1].strip(), "phy": phy, "mac": "", "type": "", "ssid": None}
            out.append(cur)
            continue
        if s.startswith("Unnamed/non-netdev"):
            cur = None
            continue
        if cur is None:
            continue
        if s.startswith("addr "):
            cur["mac"] = s.split()[1].lower()
        elif s.startswith("type "):
            cur["type"] = s.split(None, 1)[1].strip()
        elif s.startswith("ssid "):
            cur["ssid"] = s[5:]
    return out


def parse_iw_link(text: str) -> Optional[str]:
    """`iw dev X link` -> connected SSID, or None ("Not connected.")."""
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("SSID:"):
            return s[5:].strip()
    return None


def parse_phy_bands(phy_info: str) -> tuple[list[str], bool]:
    """`iw phy PHY info` -> (bands ["2.4","5","6"], supports_6ghz) from the listed frequencies."""
    bands = set()
    for m in re.finditer(r"\*\s+(\d+)(?:\.\d+)?\s+MHz", phy_info):
        f = int(m.group(1))
        if 2400 <= f < 2500:
            bands.add("2.4")
        elif 4900 <= f < 5925:
            bands.add("5")
        elif 5925 <= f <= 7125:
            bands.add("6")
    order = ["2.4", "5", "6"]
    return [b for b in order if b in bands], "6" in bands


def parse_default_route_devs(text: str) -> list[str]:
    """`ip route show default` (v4 or v6) -> devices carrying a default route."""
    out = []
    for ln in text.splitlines():
        m = re.search(r"\bdev (\S+)", ln)
        if ln.strip().startswith("default") and m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def wpa_ifaces(cmdline: str) -> list[str]:
    """Interfaces a wpa_supplicant command line binds (-i IF / -iIF, several with -N)."""
    args = cmdline.split()
    out = []
    for i, a in enumerate(args):
        if a == "-i" and i + 1 < len(args):
            out.append(args[i + 1])
        elif a.startswith("-i") and len(a) > 2 and not a.startswith("--"):
            out.append(a[2:])
    return out


def iwd_manages(cmdline: str, iface: str) -> bool:
    """iwd claims every wireless netdev unless -i/--interfaces or -I/--nointerfaces say otherwise."""
    args = cmdline.split()
    def opt(short: str, long: str) -> Optional[list[str]]:
        for i, a in enumerate(args):
            if a in (short, long) and i + 1 < len(args):
                return args[i + 1].split(",")
            if a.startswith(long + "="):
                return a.split("=", 1)[1].split(",")
        return None
    only = opt("-i", "--interfaces")
    if only is not None:
        return any(p == iface or (p.endswith("*") and iface.startswith(p[:-1])) for p in only)
    skip = opt("-I", "--nointerfaces")
    if skip is not None:
        return not any(p == iface or (p.endswith("*") and iface.startswith(p[:-1])) for p in skip)
    return True


def systemd_unit_of(cgroup_text: str) -> Optional[str]:
    """/proc/PID/cgroup -> the .service unit owning the process, if any."""
    for ln in cgroup_text.splitlines():       # v2: "0::/system.slice/x.service"; v1: one per controller
        m = re.search(r"/([^/\s]+\.service)\s*$", ln)
        if m:
            return m.group(1)
    return None


def managed_by(iface: str, procs: Iterable[tuple[int, str, str]], nm_states: dict[str, str],
               networkd_states: dict[str, str]) -> Optional[str]:
    """Which daemon (other than GoatFi) currently drives iface."""
    procs = list(procs)
    names = {c for _, c, _ in procs}
    st = nm_states.get(iface)
    if "NetworkManager" in names and st is not None and st != "unmanaged":
        return "NetworkManager"
    if any(c == "iwd" and iwd_manages(cmd, iface) for _, c, cmd in procs):
        return "iwd"
    nd = networkd_states.get(iface)
    if "systemd-networkd" in names and nd and nd not in ("unmanaged", "linger"):
        return "systemd-networkd"
    if any(c == "wpa_supplicant" and "/run/goatfi" not in cmd and iface in wpa_ifaces(cmd)
           for _, c, cmd in procs):
        return "wpa_supplicant"
    return None


def plan_takeover_steps(iface: str, procs: Iterable[tuple[int, str, str]], nm_states: dict[str, str],
                        networkd_states: dict[str, str], have: Iterable[str],
                        cgroups: Optional[dict[int, str]] = None, default_devs: Iterable[str] = ()
                        ) -> list[TakeoverStep]:
    """Pure planner behind LinuxBackend.plan_takeover. `have` = tools found on PATH."""
    procs = list(procs)
    have = set(have)
    names = {c for _, c, _ in procs}
    cgroups = cgroups or {}
    steps: list[TakeoverStep] = []
    if iface in set(default_devs):
        steps.append(TakeoverStep(f"{iface} carries this machine's internet right now: "
                                  "taking it over will drop that connection"))
    if "rfkill" in have:
        steps.append(TakeoverStep("unblock Wi-Fi radios", ["rfkill", "unblock", "wifi"]))
    st = nm_states.get(iface)
    if "NetworkManager" in names and st is not None and st != "unmanaged":
        if "nmcli" in have:
            steps.append(TakeoverStep(
                f"tell NetworkManager to leave {iface} alone (it is '{st}')",
                ["nmcli", "dev", "set", iface, "managed", "no"],
                undo=["nmcli", "dev", "set", iface, "managed", "yes"],
                undo_description=f"hand {iface} back to NetworkManager"))
        else:
            steps.append(TakeoverStep(f"NetworkManager manages {iface} but nmcli is missing: "
                                      "it may fight GoatFi for the interface"))
    for pid, comm, cmd in procs:
        if comm != "iwd":
            continue
        if iwd_manages(cmd, iface):
            steps.append(TakeoverStep(
                f"stop iwd (pid {pid}), which manages {iface}",
                ["systemctl", "stop", "iwd"], undo=["systemctl", "start", "iwd"],
                undo_description="start iwd again"))
        else:
            steps.append(TakeoverStep(f"iwd (pid {pid}) is running but not on {iface}: left alone"))
        break
    for pid, comm, cmd in procs:
        if comm != "wpa_supplicant" or "/run/goatfi" in cmd:
            continue
        ifs = wpa_ifaces(cmd)
        if ifs == [iface]:
            unit = systemd_unit_of(cgroups.get(pid, ""))
            if unit and unit.startswith("wpa_supplicant"):
                steps.append(TakeoverStep(
                    f"stop {unit} (pid {pid}, bound to {iface})",
                    ["systemctl", "stop", unit], undo=["systemctl", "start", unit],
                    undo_description=f"start {unit} again"))
            else:
                steps.append(TakeoverStep(
                    f"stop wpa_supplicant pid {pid} bound to {iface} (not restarted on exit)",
                    ["kill", str(pid)]))
        elif iface in ifs:
            steps.append(TakeoverStep(f"wpa_supplicant pid {pid} serves {iface} and "
                                      f"{', '.join(i for i in ifs if i != iface)}: left alone"))
    nd = networkd_states.get(iface)
    if "systemd-networkd" in names and nd and nd not in ("unmanaged", "linger"):
        steps.append(TakeoverStep(f"systemd-networkd manages {iface} ({nd}): not changed, "
                                  "it may also configure addresses"))
    steps.append(TakeoverStep(f"bring {iface} up", ["ip", "link", "set", iface, "up"]))
    return steps


def _read(p: Path) -> str:
    try:
        return p.read_text().strip()
    except OSError:
        return ""


def is_wireless_iface(name: str, root: Optional[Path] = None) -> bool:
    """True only if sysfs says name is a Wi-Fi interface. Unknown/missing => False (refuse)."""
    d = (root or SYS_NET) / name
    return bool(name) and "/" not in name and ((d / "phy80211").exists() or (d / "wireless").exists())


def _proc_cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return ""


def sysfs_iface_info(name: str, root: Path = SYS_NET) -> dict:
    """driver / USB-ness / product name / up flag from sysfs (cheap, no subprocess)."""
    d = root / name
    info = {"driver": "", "is_usb": False, "chipset": "", "up": False, "phy": "", "mac": "", "pci_slot": ""}
    try:
        info["driver"] = os.path.basename(os.readlink(d / "device" / "driver"))
    except OSError:
        pass
    dev = os.path.realpath(d / "device")
    info["is_usb"] = "/usb" in dev
    if info["is_usb"]:
        usb = Path(dev).parent
        info["chipset"] = " ".join(x for x in (_read(usb / "manufacturer"), _read(usb / "product")) if x)
    elif "/pci" in dev:
        info["pci_slot"] = os.path.basename(dev)
    try:
        info["up"] = bool(int(_read(d / "flags") or "0", 16) & 0x1)
    except ValueError:
        pass
    info["phy"] = _read(d / "phy80211" / "name")
    info["mac"] = _read(d / "address").lower()
    return info


# --------------------------------------------------------------------------- wpa_supplicant config

def wpa_quote(s: str) -> str:
    return '"' + s + '"'


def ssid_hex(ssid: str) -> str:
    return ssid.encode("utf-8").hex()


def wpa_network_settings(target: ScanResult, cred: Credential) -> list[tuple[str, str]]:
    """(field, value) pairs for SET_NETWORK; values already in wpa_supplicant syntax."""
    s: list[tuple[str, str]] = [
        ("ssid", ssid_hex(target.ssid)),
        ("bssid", target.bssid.lower()),          # pin: no roaming to other BSSIDs
        ("scan_ssid", "1"),
        ("bgscan", '""'),                          # no background scan / roaming
        ("scan_freq", str(target.freq_mhz)),
        ("freq_list", str(target.freq_mhz)),
    ]
    psk = cred.psk or ""
    is_hex64 = len(psk) == 64 and all(c in "0123456789abcdefABCDEF" for c in psk)
    sec = target.security
    if sec == Security.OPEN:
        s += [("key_mgmt", "NONE")]
        return s
    if sec == Security.WPA3_SAE:
        s += [("key_mgmt", "SAE"), ("ieee80211w", "2"), ("sae_password", wpa_quote(psk))]
    elif sec == Security.WPA2_WPA3:
        s += [("key_mgmt", "WPA-PSK SAE"), ("ieee80211w", "1")]
        s += [("psk", psk if is_hex64 else wpa_quote(psk))]
        if not is_hex64:
            s += [("sae_password", wpa_quote(psk))]
    else:  # WPA2-PSK and OTHER (best effort)
        if target.pmf_required:
            s += [("key_mgmt", "WPA-PSK WPA-PSK-SHA256"), ("ieee80211w", "2")]
        else:
            s += [("key_mgmt", "WPA-PSK"), ("ieee80211w", "1")]
        s += [("psk", psk if is_hex64 else wpa_quote(psk))]
    return s


_SECRET_FIELDS = {"psk", "sae_password", "password"}

_REASON_RE = re.compile(r"reason=(\w+)")
_STATUS_RE = re.compile(r"status_code=(\d+)")


def classify_wpa_event(msg: str) -> Optional[tuple[str, str]]:
    """One ctrl-socket event -> ('ok'|'fail'|'note', detail) or None when irrelevant.

    'note' = remember for the timeout message but keep waiting.
    """
    msg = re.sub(r"^<\d+>", "", msg.strip())
    if msg.startswith("CTRL-EVENT-CONNECTED"):
        return ("ok", "connected")
    if "4-Way Handshake failed" in msg:
        return ("fail", "WRONG_KEY (4-way handshake failed)")
    if msg.startswith("CTRL-EVENT-SSID-TEMP-DISABLED"):
        m = _REASON_RE.search(msg)
        reason = m.group(1) if m else "?"
        if reason == "WRONG_KEY":
            return ("fail", "WRONG_KEY")
        return ("fail", f"TEMP_DISABLED({reason})")
    if msg.startswith("CTRL-EVENT-ASSOC-REJECT"):
        m = _STATUS_RE.search(msg)
        code = m.group(1) if m else "?"
        extra = " timeout" if " timeout" in msg else ""
        return ("fail", f"ASSOC_REJECT({code}){extra}")
    if msg.startswith("CTRL-EVENT-AUTH-REJECT"):
        m = _STATUS_RE.search(msg)
        return ("fail", f"AUTH_REJECT({m.group(1) if m else '?'})")
    if msg.startswith("CTRL-EVENT-NETWORK-NOT-FOUND"):
        return ("note", "NOT_FOUND")
    if msg.startswith("CTRL-EVENT-DISCONNECTED"):
        m = _REASON_RE.search(msg)
        reason = m.group(1) if m else "?"
        if reason == "15":
            return ("fail", "WRONG_KEY (reason 15)")
        return ("note", f"DISCONNECTED(reason {reason})")
    if re.match(r"Authentication with [0-9a-f:]+ timed out", msg):
        return ("fail", "AUTH_TIMEOUT")
    if msg.startswith("CTRL-EVENT-SAE-UNKNOWN-PASSWORD-IDENTIFIER"):
        return ("fail", "WRONG_KEY (SAE password identifier)")
    return None


def random_la_mac(rng: Optional[random.Random] = None) -> str:
    r = rng or random.SystemRandom()
    b = [r.randrange(256) for _ in range(6)]
    b[0] = (b[0] & 0xFC) | 0x02        # locally administered, unicast
    return ":".join(f"{x:02x}" for x in b)


DHCLIENT_SCRIPT = """#!/bin/sh
# GoatFi dhclient hook: configure address + low-priority default route, never touch resolv.conf
LEASE=/run/goatfi/lease.env
case "$reason" in
  PREINIT) ip link set dev "$interface" up ;;
  BOUND|RENEW|REBIND|REBOOT)
    if [ -n "$old_ip_address" ] && [ "$old_ip_address" != "$new_ip_address" ]; then ip -4 addr flush dev "$interface"; fi
    ip -4 addr replace "$new_ip_address/$new_subnet_mask" dev "$interface"
    for r in $new_routers; do ip -4 route replace default via "$r" dev "$interface" metric 3000; break; done
    printf 'ip=%s\\nmask=%s\\nrouter=%s\\ndns=%s\\n' "$new_ip_address" "$new_subnet_mask" "$new_routers" "$new_domain_name_servers" > "$LEASE.tmp" && mv "$LEASE.tmp" "$LEASE"
    ;;
  EXPIRE|FAIL|RELEASE|STOP) ip -4 addr flush dev "$interface"; rm -f "$LEASE" ;;
esac
exit 0
"""

UDHCPC_SCRIPT = """#!/bin/sh
# GoatFi udhcpc hook: configure address + low-priority default route, never touch resolv.conf
LEASE=/run/goatfi/lease.env
case "$1" in
  deconfig) ip -4 addr flush dev "$interface"; ip link set dev "$interface" up; rm -f "$LEASE" ;;
  bound|renew)
    ip -4 addr flush dev "$interface"
    ip -4 addr add "$ip/${mask:-$subnet}" dev "$interface"
    for r in $router; do ip -4 route replace default via "$r" dev "$interface" metric 3000; break; done
    printf 'ip=%s\\nmask=%s\\nrouter=%s\\ndns=%s\\n' "$ip" "${mask:-$subnet}" "$router" "$dns" > "$LEASE.tmp" && mv "$LEASE.tmp" "$LEASE"
    ;;
esac
exit 0
"""


# --------------------------------------------------------------------------- wpa ctrl socket

class WpaCtrlError(RuntimeError):
    pass


class WpaCtrl:
    """Minimal async client for wpa_supplicant's AF_UNIX datagram control interface."""

    _counter = itertools.count()

    def __init__(self, ctrl_path: Path, local_dir: Path = RUN_DIR):
        self.ctrl_path = ctrl_path
        self.local = local_dir / f"goatfi-ctrl-{os.getpid()}-{next(self._counter)}"
        self.sock: Optional[socket.socket] = None

    def open(self) -> None:
        try:
            self.local.unlink()
        except FileNotFoundError:
            pass
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            s.bind(str(self.local))
            s.connect(str(self.ctrl_path))
        except OSError:
            s.close()
            self._unlink()
            raise
        s.setblocking(False)
        self.sock = s

    def _unlink(self):
        try:
            self.local.unlink()
        except OSError:
            pass

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self._unlink()

    async def _recv(self, timeout: float) -> Optional[str]:
        assert self.sock
        loop = asyncio.get_running_loop()
        try:
            data = await asyncio.wait_for(loop.sock_recv(self.sock, 16384), timeout)
        except asyncio.TimeoutError:
            return None
        return data.decode(errors="replace")

    async def request(self, cmd: str, timeout: float = 5.0) -> str:
        if not self.sock:
            raise WpaCtrlError("ctrl socket not open")
        self.sock.send(cmd.encode())
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise WpaCtrlError(f"no reply to {_mask_cmd(cmd)}")
            r = await self._recv(left)
            if r is None:
                raise WpaCtrlError(f"no reply to {_mask_cmd(cmd)}")
            if r.startswith("<"):       # unsolicited event on an attached socket
                continue
            return r

    async def ok(self, cmd: str) -> str:
        r = await self.request(cmd)
        if r.strip().startswith("FAIL"):
            raise WpaCtrlError(f"{_mask_cmd(cmd)} -> {r.strip()}")
        return r

    async def event(self, timeout: float) -> Optional[str]:
        return await self._recv(timeout)

    def drain(self) -> None:
        assert self.sock
        while True:
            try:
                self.sock.recv(16384)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return


def _mask_cmd(cmd: str) -> str:
    p = cmd.split(" ", 3)
    if len(p) >= 4 and p[0] == "SET_NETWORK" and p[2] in _SECRET_FIELDS:
        return " ".join(p[:3]) + " ***"
    return cmd


def parse_status(text: str) -> dict[str, str]:
    out = {}
    for ln in text.splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            out[k] = v
    return out


# --------------------------------------------------------------------------- the backend

class LinuxBackend(Backend):
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.iface = cfg.iface
        self._wpa_pid: Optional[int] = None
        self._ctrl: Optional[WpaCtrl] = None
        self._dhcp_client: Optional[str] = None
        self._dhcp_proc = None           # udhcpc runs as our child
        self._lease: Optional[Lease] = None
        self._arping_flavor: Optional[str] = None
        self._policy_ip: Optional[str] = None
        self._mac_randomized = False
        self._portal_tmp: Optional[Path] = None   # cookie jar etc. for the portal click-through
        self._orig_mac: Optional[str] = None      # address before _randomize_mac, restored on exit
        self._dhcp_active = False                  # a DHCP client of ours may be running
        self._undo: list[TakeoverStep] = []        # what take_over changed, for release()
        self._exit_hook = False
        # take_over() refuses a Wi-Fi iface that an inbound SSH session runs over unless this is
        # set (CLI --force-iface). Safe default: refuse. Non-wireless ifaces are always refused.
        self.allow_ssh_iface = False
        self._refused: Optional[tuple[str, str]] = None   # (why, hint): iface is not ours, touch nothing

    # ---------------------------------------------------------------- helpers
    @property
    def _ctrl_path(self) -> Path:
        return WPA_CTRL_DIR / self.iface

    def _ensure_run_dir(self) -> None:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(RUN_DIR, 0o700)

    async def _ip(self, *args: str, timeout: float = 5) -> CmdResult:
        return await run_cmd(["ip", *args], timeout)

    def _pick_dhcp_client(self) -> Optional[str]:
        want = (self.cfg.dhcp_client or "auto").lower()
        if want != "auto":
            return want if shutil.which(want) else None
        for c in DHCP_ORDER:
            if shutil.which(c):
                return c
        return None

    async def _arping_detect(self) -> str:
        if self._arping_flavor:
            return self._arping_flavor
        path = shutil.which("arping") or ""
        real = os.path.realpath(path) if path else ""
        r = await run_cmd(["arping", "-V"], 3)
        self._arping_flavor = detect_arping_flavor(r.text, real)
        return self._arping_flavor

    # ---------------------------------------------------------------- interfaces / takeover
    async def _manager_states(self, procs) -> tuple[dict[str, str], dict[str, str]]:
        names = {c for _, c, _ in procs}
        nm: dict[str, str] = {}
        nd: dict[str, str] = {}
        if "NetworkManager" in names and shutil.which("nmcli"):
            nm = parse_nmcli_devices((await run_cmd(["nmcli", "-t", "-f", "DEVICE,STATE", "device"], 5)).out)
        if "systemd-networkd" in names and shutil.which("networkctl"):
            nd = parse_networkctl_list((await run_cmd(["networkctl", "list", "--no-legend", "--no-pager"], 5)).out)
        return nm, nd

    async def _default_devs(self) -> list[str]:
        r4 = await run_cmd(["ip", "route", "show", "default"], 3)
        r6 = await run_cmd(["ip", "-6", "route", "show", "default"], 3)
        return parse_default_route_devs(r4.out + "\n" + r6.out)

    async def list_interfaces(self) -> list[WifiIface]:
        devs = parse_iw_dev((await run_cmd(["iw", "dev"], 5)).out)
        if not devs:   # no iw / odd output: fall back to sysfs
            devs = [{"name": p.parent.name, "phy": "", "mac": "", "type": "", "ssid": None}
                    for p in sorted(SYS_NET.glob("*/phy80211"))]
        procs = _list_procs()
        nm, nd = await self._manager_states(procs)
        default_devs = await self._default_devs()
        phy_cache: dict[str, str] = {}
        out: list[WifiIface] = []
        for d in devs:
            name = d["name"]
            info = sysfs_iface_info(name)
            phy = info["phy"] or d["phy"]
            if phy and phy not in phy_cache:
                phy_cache[phy] = (await run_cmd(["iw", "phy", phy, "info"], 5)).out
            pinfo = phy_cache.get(phy, "")
            bands, six = parse_phy_bands(pinfo)
            chipset = info["chipset"]
            if not chipset and info["pci_slot"] and shutil.which("lspci"):
                r = await run_cmd(["lspci", "-s", info["pci_slot"]], 2)
                if r.rc == 0 and ": " in r.out:
                    chipset = r.out.split(": ", 1)[1].strip().splitlines()[0]
            ssid = d["ssid"]
            if ssid is None:
                ssid = parse_iw_link((await run_cmd(["iw", "dev", name, "link"], 3)).out)
            out.append(WifiIface(
                name=name, phy=phy, mac=info["mac"] or d["mac"], driver=info["driver"], chipset=chipset,
                is_usb=info["is_usb"], up=info["up"], iftype=d["type"] or "managed",
                connected_ssid=ssid, managed_by=managed_by(name, procs, nm, nd),
                supports_sae=parse_sae_support(pinfo), supports_6ghz=six, bands=bands,
                default_route=name in default_devs))
        return out

    async def plan_takeover(self, iface: str) -> list[TakeoverStep]:
        procs = _list_procs()
        nm, nd = await self._manager_states(procs)
        cgroups = {pid: _read(Path(f"/proc/{pid}/cgroup")) for pid, c, _ in procs if c == "wpa_supplicant"}
        have = [t for t in ("rfkill", "nmcli", "systemctl") if shutil.which(t)]
        return plan_takeover_steps(iface, procs, nm, nd, have, cgroups, await self._default_devs())

    @property
    def allow_default_route_iface(self) -> bool:      # old name, kept as an alias
        return self.allow_ssh_iface

    @allow_default_route_iface.setter
    def allow_default_route_iface(self, v: bool) -> None:
        self.allow_ssh_iface = v

    async def _ssh_peer_over(self, iface: str) -> Optional[str]:
        """Peer of an established inbound SSH session whose local address is on iface, else None.
        Missing/failed ss => None (cannot tell; the default-route warning still shows)."""
        if not shutil.which("ss"):
            return None
        r = await run_cmd(["ss", "-Htn", "state", "established", "( sport = :22 )"], 3)
        sessions = parse_ss_ssh_sessions(r.out) if r.rc == 0 else []
        if not sessions:
            return None
        addrs: dict[str, str] = {}
        for fam in ("-4", "-6"):
            addrs.update(parse_ip_addrs_by_iface((await self._ip(fam, "-j", "addr", timeout=3)).out))
        for local, peer in sessions:
            if addrs.get(local) == iface:
                return peer
        return None

    async def _takeover_refusal(self, iface: str) -> Optional[tuple[str, str]]:
        if not is_wireless_iface(iface):
            return (f"{iface} is not a wireless interface: refusing to take it over (nothing was changed)",
                    "pass --iface with a Wi-Fi interface (see `iw dev`), or use the interface picker")
        if not self.allow_ssh_iface:
            peer = await self._ssh_peer_over(iface)
            if peer:
                return (f"{iface} carries your SSH session from {peer}: refusing to take it over "
                        "(nothing was changed)",
                        "SSH in over another interface, or pass --force-iface to drop it anyway")
        return None

    async def take_over(self, iface: str, plan: Optional[list[TakeoverStep]] = None) -> list[str]:
        self.iface = iface
        self.cfg.iface = iface
        self._refused = await self._takeover_refusal(iface)
        if self._refused:
            return [f"✗ {self._refused[0]}"]
        steps = plan if plan is not None else await self.plan_takeover(iface)
        lines: list[str] = []
        if iface in await self._default_devs():
            lines.append(f"⚠ {iface} carries a default route; this machine's internet via it will drop "
                         "during tests")
        for st in steps:
            if not st.cmd:
                lines.append(f"note: {st.description}")
                continue
            r = await run_cmd(st.cmd, 20)
            if r.rc == 0:
                lines.append(f"✓ {st.description}  [{' '.join(st.cmd)}]")
                if st.undo:
                    self._undo.append(st)
                if st.cmd[0] == "kill" or st.cmd[:2] == ["systemctl", "stop"]:
                    await asyncio.sleep(0.5)          # let it let go of the interface
            else:
                lines.append(f"✗ {st.description}  [{' '.join(st.cmd)}]: {_tail(r.text)}")
        if not self._exit_hook:
            atexit.register(self.release_sync)       # crash / unexpected exit safety net
            self._exit_hook = True
        return lines

    async def release(self) -> list[str]:
        lines: list[str] = []
        while self._undo:
            st = self._undo.pop()
            r = await run_cmd(st.undo, 20)
            ok = r.rc == 0
            lines.append(f"{'✓' if ok else '✗'} {st.undo_description or 'undo'}  [{' '.join(st.undo)}]"
                         + ("" if ok else f": {_tail(r.text)}"))
        return lines

    def _run_sync(self, cmd: list[str], timeout: float = 3) -> bool:
        try:
            return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                                  timeout=timeout, env=_env()).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _cleanup_sync(self) -> list[str]:
        """Blocking, bounded, idempotent: stop our wpa_supplicant + DHCP client, drop our policy
        routing, address and random MAC. For signal/atexit paths where close() cannot run."""
        if self._refused:
            return []
        lines: list[str] = []
        iface = self.iface
        self._drop_portal_dir()
        if self._ctrl is not None:
            self._ctrl.close()
            self._ctrl = None
        pid, self._wpa_pid = self._wpa_pid, None
        if pid:
            cmd = _proc_cmdline(pid)
            if "wpa_supplicant" in cmd and "/run/goatfi" in cmd:
                try:
                    os.kill(pid, signal.SIGTERM)
                    lines.append(f"✓ stopped our wpa_supplicant (pid {pid})")
                except OSError:
                    pass
        touched = bool(self._dhcp_active or self._lease or self._policy_ip)
        if self._dhcp_active:
            if self._dhcp_client == "dhcpcd":
                self._run_sync(["dhcpcd", "-4", "-k", iface], 4)
            elif self._dhcp_client == "dhclient":
                self._run_sync(["pkill", "-f", f"[d]hclient .*goatfi.* {iface}$"])
            proc, self._dhcp_proc = self._dhcp_proc, None
            if proc is not None and proc.returncode is None:
                try:
                    os.kill(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
            self._dhcp_active = False
            lines.append(f"✓ stopped our DHCP client ({self._dhcp_client})")
        if touched:
            for _ in range(4):
                if not self._run_sync(["ip", "-4", "rule", "del", "priority", POLICY_PRIO]):
                    break
            self._run_sync(["ip", "-4", "route", "flush", "table", POLICY_TABLE])
            self._run_sync(["ip", "addr", "flush", "dev", iface])
            self._policy_ip = None
            self._lease = None
            lines.append(f"✓ removed GoatFi routes/addresses from {iface}")
        if self._mac_randomized and self._orig_mac:
            self._run_sync(["ip", "link", "set", iface, "down"])
            ok = self._run_sync(["ip", "link", "set", iface, "address", self._orig_mac])
            self._run_sync(["ip", "link", "set", iface, "up"])
            lines.append(f"{'✓' if ok else '✗'} restored MAC {self._orig_mac} on {iface}")
        self._mac_randomized = False
        return lines

    def release_sync(self) -> list[str]:
        lines = self._cleanup_sync()       # before handing the iface back to NM / iwd
        while self._undo:
            st = self._undo.pop()
            try:
                p = subprocess.run(st.undo, stdin=subprocess.DEVNULL, capture_output=True,
                                   timeout=20, env=_env())
                ok = p.returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok = False
            lines.append(f"{'✓' if ok else '✗'} {st.undo_description or 'undo'}  [{' '.join(st.undo)}]")
        return lines

    # ---------------------------------------------------------------- preflight
    async def preflight(self) -> list[PreflightIssue]:
        if self._refused:
            return [PreflightIssue("error", *self._refused)]
        issues: list[PreflightIssue] = []
        if os.geteuid() != 0:
            issues.append(PreflightIssue("error", "GoatFi must run as root to drive the radio",
                                         "sudo goatfi -c goatfi.yaml   (or try: goatfi --mock)"))
        hints = {
            "iw": "sudo apt install iw", "wpa_supplicant": "sudo apt install wpasupplicant",
            "ip": "sudo apt install iproute2", "ping": "sudo apt install iputils-ping",
            "arping": "sudo apt install iputils-arping", "dig": "sudo apt install bind9-dnsutils",
            "curl": "sudo apt install curl",
        }
        for tool, hint in hints.items():
            if not shutil.which(tool):
                issues.append(PreflightIssue("error", f"required tool '{tool}' not found", hint))
        if not shutil.which("wpa_cli"):
            issues.append(PreflightIssue("warn", "wpa_cli not found (not required: GoatFi talks to "
                                         "the wpa_supplicant ctrl socket directly)",
                                         "sudo apt install wpasupplicant"))
        client = self._pick_dhcp_client()
        if not client:
            want = self.cfg.dhcp_client
            issues.append(PreflightIssue(
                "error", f"no DHCP client found (dhcp_client: {want})",
                "sudo apt install dhcpcd  (or isc-dhcp-client, or busybox udhcpc)"))
        else:
            self._dhcp_client = client
        if shutil.which("arping"):
            flavor = await self._arping_detect()
            if flavor == "habets":
                issues.append(PreflightIssue(
                    "warn", "Thomas Habets arping detected (using -i); iputils arping is preferred",
                    "sudo apt install iputils-arping"))

        sysif = Path("/sys/class/net") / self.iface
        if not sysif.exists():
            wl = sorted(p.parent.name for p in Path("/sys/class/net").glob("*/phy80211"))
            issues.append(PreflightIssue("error", f"interface {self.iface} does not exist",
                                         f"set iface: in config (wireless interfaces: {', '.join(wl) or 'none'})"))
            return issues
        if not (sysif / "phy80211").exists() and not (sysif / "wireless").exists():
            issues.append(PreflightIssue("error", f"{self.iface} is not a wireless interface",
                                         "set iface: to a Wi-Fi interface (see `iw dev`)"))
            return issues

        # rfkill
        for rk in (sysif / "phy80211").glob("rfkill*"):
            try:
                if (rk / "hard").read_text().strip() == "1":
                    issues.append(PreflightIssue("error", f"{self.iface} is hard-blocked (rfkill)",
                                                 "flip the hardware Wi-Fi switch / BIOS setting"))
                if (rk / "soft").read_text().strip() == "1":
                    issues.append(PreflightIssue("error", f"{self.iface} is soft-blocked (rfkill)",
                                                 "sudo rfkill unblock wifi"))
            except OSError:
                pass

        # other network managers
        procs = _list_procs()
        names = {c for _, c, _ in procs}
        if "NetworkManager" in names:
            managed = True
            if shutil.which("nmcli"):
                r = await run_cmd(["nmcli", "-t", "-f", "DEVICE,STATE", "device"], 5)
                st = parse_nmcli_devices(r.out).get(self.iface)
                managed = st is not None and st != "unmanaged"
            if managed:
                issues.append(PreflightIssue(
                    "error", f"NetworkManager is managing {self.iface}",
                    f"sudo nmcli dev set {self.iface} managed no   (or: sudo systemctl stop NetworkManager)"))
        if "systemd-networkd" in names and shutil.which("networkctl"):
            r = await run_cmd(["networkctl", "list", "--no-legend", "--no-pager"], 5)
            st = parse_networkctl_list(r.out).get(self.iface)
            if st and st not in ("unmanaged", "linger"):
                issues.append(PreflightIssue(
                    "error", f"systemd-networkd is managing {self.iface} ({st})",
                    "remove the matching .network file in /etc/systemd/network or "
                    "sudo systemctl stop systemd-networkd"))
        our = [self._wpa_pid] if self._wpa_pid else []
        issues += find_conflicting_managers(procs, self.iface, our)
        if Path("/run/wpa_supplicant", self.iface).exists() and not any(
                i.message.startswith("another wpa_supplicant") for i in issues):
            issues.append(PreflightIssue(
                "warn", f"/run/wpa_supplicant/{self.iface} exists: another wpa_supplicant may own {self.iface}",
                f"sudo systemctl stop wpa_supplicant@{self.iface} wpa_supplicant"))

        # SAE capability + mode
        if shutil.which("iw"):
            try:
                phy = (sysif / "phy80211" / "name").read_text().strip()
            except OSError:
                phy = ""
            if phy:
                r = await run_cmd(["iw", "phy", phy, "info"], 5)
                if r.rc == 0 and not parse_sae_support(r.out):
                    issues.append(PreflightIssue(
                        "warn", f"{phy} does not report SAE support: WPA3-only BSSIDs will likely fail",
                        "use a USB adapter with mac80211 SAE support (e.g. mt76 / ath9k_htc)"))
            r = await run_cmd(["iw", "dev", self.iface, "info"], 5)
            m = re.search(r"type (\S+)", r.out)
            if m and m.group(1) != "managed":
                issues.append(PreflightIssue(
                    "warn", f"{self.iface} is in {m.group(1)} mode, needs managed",
                    f"sudo ip link set {self.iface} down; sudo iw dev {self.iface} set type managed"))
        return issues

    # ---------------------------------------------------------------- scan
    async def scan(self) -> list[ScanResult]:
        if self._refused:
            raise RuntimeError(self._refused[0])
        await self._ip("link", "set", self.iface, "up")
        args = ["iw", "dev", self.iface, "scan", "-u"]
        last = None
        for attempt in range(6):
            r = await run_cmd(args, 30)
            last = r
            if r.rc == 0:
                break
            if "-u" in args and ("invalid" in r.err.lower() or "usage" in r.err.lower()):
                args = ["iw", "dev", self.iface, "scan"]
                continue
            if is_busy_error(r.text) or r.timed_out:
                await asyncio.sleep(1.0 + attempt * 0.5)
                continue
            break
        assert last is not None
        if last.rc != 0:
            raise RuntimeError(f"iw scan failed (rc {last.rc}): {_tail(last.text)}")
        from goatfi.backend.scanparse import parse_iw_scan
        results = parse_iw_scan(last.out)
        try:
            from goatfi.backend.identify import identify
            results = identify(results)
        except ImportError:
            pass
        return results

    # ---------------------------------------------------------------- wpa_supplicant lifecycle
    def _wpa_alive(self) -> bool:
        if not self._wpa_pid:
            return False
        try:
            os.kill(self._wpa_pid, 0)
            return True
        except OSError:
            return False

    async def _kill_stale_wpa(self) -> None:
        pidf = RUN_DIR / "wpa.pid"
        try:
            pid = int(pidf.read_text().strip())
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
            if "wpa_supplicant" in cmd and "/run/goatfi" in cmd:
                os.kill(pid, signal.SIGTERM)
                for _ in range(20):
                    await asyncio.sleep(0.1)
                    os.kill(pid, 0)
        except (OSError, ValueError):
            pass
        try:
            self._ctrl_path.unlink()
        except OSError:
            pass

    async def _start_wpa(self) -> None:
        if self._wpa_alive() and self._ctrl is not None:
            return
        if self._ctrl is not None:
            self._ctrl.close()
            self._ctrl = None
        self._ensure_run_dir()
        await self._kill_stale_wpa()
        WPA_CTRL_DIR.mkdir(parents=True, exist_ok=True)
        conf = RUN_DIR / "wpa.conf"
        base = f"ctrl_interface=DIR={WPA_CTRL_DIR}\nupdate_config=0\nap_scan=1\n"
        for extra in ("sae_pwe=2\n", ""):
            conf.write_text(base + extra)
            r = await run_cmd(["wpa_supplicant", "-B", "-i", self.iface, "-D", "nl80211,wext",
                               "-c", str(conf), "-C", str(WPA_CTRL_DIR),
                               "-P", str(RUN_DIR / "wpa.pid")], 10)
            if r.rc == 0:
                break
            if extra and "sae_pwe" in r.text:
                continue          # old wpa_supplicant without H2E: retry without sae_pwe
            raise RuntimeError(f"wpa_supplicant failed to start: {_tail(r.text, 240)}")
        for _ in range(50):
            if self._ctrl_path.exists():
                break
            await asyncio.sleep(0.1)
        try:
            self._wpa_pid = int((RUN_DIR / "wpa.pid").read_text().strip())
        except (OSError, ValueError):
            self._wpa_pid = None
        ctrl = WpaCtrl(self._ctrl_path)
        ctrl.open()
        self._ctrl = ctrl
        if (await ctrl.request("PING")).strip() != "PONG":
            raise RuntimeError("wpa_supplicant ctrl socket did not answer PING")

    async def _stop_wpa(self) -> None:
        if self._ctrl:
            try:
                await self._ctrl.request("TERMINATE", timeout=2)
            except Exception:
                pass
            self._ctrl.close()
            self._ctrl = None
        if self._wpa_pid:
            for _ in range(20):
                try:
                    os.kill(self._wpa_pid, 0)
                except OSError:
                    break
                await asyncio.sleep(0.1)
            else:
                try:
                    os.kill(self._wpa_pid, signal.SIGKILL)
                except OSError:
                    pass
            self._wpa_pid = None
        try:
            self._ctrl_path.unlink()
        except OSError:
            pass

    async def _randomize_mac(self) -> None:
        if self._orig_mac is None:
            self._orig_mac = await self.client_mac()
        mac = random_la_mac()
        await self._stop_wpa()        # wpa_supplicant caches own address; restart around the change
        await self._ip("link", "set", self.iface, "down")
        r = await self._ip("link", "set", self.iface, "address", mac)
        await self._ip("link", "set", self.iface, "up")
        if r.rc != 0:
            raise RuntimeError(f"MAC randomization failed: {_tail(r.text)}")
        self._mac_randomized = True

    # ---------------------------------------------------------------- associate
    async def associate(self, target: ScanResult, cred: Credential, timeout_s: float) -> ProbeOutcome:
        """One quick automatic retry on transient ASSOC_REJECT failures (timeout/AP full...); TIMEOUT is the runner's retry;
        WRONG_KEY and real rejects are reported at once."""
        if self._refused:
            return ProbeOutcome(False, self._refused[0], error=True)
        out = await self._associate_once(target, cred, timeout_s)
        if out.ok or not is_transient_assoc_failure(out.detail):
            return out
        await asyncio.sleep(ASSOC_RETRY_DELAY_S)
        out = await self._associate_once(target, cred, timeout_s)
        out.detail += " after retry"
        return out

    async def _associate_once(self, target: ScanResult, cred: Credential, timeout_s: float) -> ProbeOutcome:
        t0 = time.monotonic()
        try:
            if self.cfg.randomize_mac:
                await self._randomize_mac()
            await self._start_wpa()
            ctrl = self._ctrl
            assert ctrl is not None
            await ctrl.request("DISCONNECT")
            await ctrl.ok("REMOVE_NETWORK all")
            nid = (await ctrl.ok("ADD_NETWORK")).strip()
            for k, v in wpa_network_settings(target, cred):
                await ctrl.ok(f"SET_NETWORK {nid} {k} {v}")
        except (WpaCtrlError, OSError, RuntimeError) as e:
            return ProbeOutcome(False, f"wpa_supplicant error: {e}")

        mon = WpaCtrl(self._ctrl_path)
        try:
            mon.open()
            if (await mon.request("ATTACH")).strip() != "OK":
                return ProbeOutcome(False, "wpa_supplicant ATTACH failed")
            mon.drain()
            await ctrl.ok(f"SELECT_NETWORK {nid}")
            sae_only = target.security == Security.WPA3_SAE
            notes: list[str] = []
            not_found = 0
            deadline = t0 + timeout_s
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                ev = await mon.event(min(left, 1.0))
                if ev is None:
                    continue
                c = classify_wpa_event(ev)
                if c is None:
                    continue
                kind, det = c
                el = time.monotonic() - t0
                if kind == "ok":
                    freq = target.freq_mhz
                    try:
                        st = parse_status(await ctrl.request("STATUS"))
                        freq = int(st.get("freq", freq))
                        km = st.get("key_mgmt", "")
                    except (WpaCtrlError, ValueError):
                        km = ""
                    return ProbeOutcome(True, f"connected {el:.1f}s {freq}MHz{' ' + km if km else ''}",
                                        rtt_ms=el * 1000)
                if kind == "fail":
                    if det == "AUTH_TIMEOUT" and sae_only:
                        det = "AUTH_TIMEOUT (SAE: wrong password?)"
                    await self._quiet_disconnect()
                    return ProbeOutcome(False, f"{det} {el:.1f}s {target.freq_mhz}MHz")
                if det == "NOT_FOUND":
                    not_found += 1
                    if not_found >= 2:
                        await self._quiet_disconnect()
                        return ProbeOutcome(False, f"NOT_FOUND {el:.1f}s {target.freq_mhz}MHz")
                if det not in notes:
                    notes.append(det)
            await self._quiet_disconnect()
            extra = f" (last: {notes[-1]})" if notes else ""
            return ProbeOutcome(False, f"TIMEOUT{extra} {timeout_s:.0f}s {target.freq_mhz}MHz")
        except (WpaCtrlError, OSError) as e:
            return ProbeOutcome(False, f"wpa_supplicant error: {e}")
        finally:
            try:
                if mon.sock:
                    mon.sock.send(b"DETACH")
            except OSError:
                pass
            mon.close()

    async def _quiet_disconnect(self) -> None:
        if self._ctrl:
            try:
                await self._ctrl.request("DISCONNECT", timeout=2)
            except (WpaCtrlError, OSError):
                pass

    # ---------------------------------------------------------------- dhcp
    async def dhcp(self, timeout_s: float) -> tuple[ProbeOutcome, Optional[Lease]]:
        if self._refused:
            return ProbeOutcome(False, self._refused[0], error=True), None
        client = self._dhcp_client or self._pick_dhcp_client()
        if not client:
            return ProbeOutcome(False, "no DHCP client installed"), None
        self._dhcp_client = client
        self._ensure_run_dir()
        await self._release_dhcp()
        await self._ip("-4", "addr", "flush", "dev", self.iface)
        try:
            LEASE_ENV.unlink()
        except FileNotFoundError:
            pass
        t0 = time.monotonic()
        self._dhcp_active = True
        log = RUN_DIR / f"{client}.log"
        if client == "dhcpcd":
            ok, why = await self._dhcpcd(timeout_s, log)
        elif client == "dhclient":
            ok, why = await self._dhclient(timeout_s, log)
        elif client == "udhcpc":
            ok, why = await self._udhcpc(timeout_s, log)
        else:
            return ProbeOutcome(False, f"unsupported dhcp_client {client}"), None
        el = time.monotonic() - t0
        if not ok:
            return ProbeOutcome(False, f"{why} ({client}, {el:.1f}s)"), None
        lease = await self._read_lease(client)
        if lease is None:
            return ProbeOutcome(False, f"no IPv4 address after DHCP ({client}, {el:.1f}s)"), None
        self._lease = lease
        await self._add_policy_routing(lease)
        gw = lease.gateway or "no gw"
        return ProbeOutcome(True, f"{lease.ip}/{lease.prefix} gw {gw} {el:.1f}s",
                            rtt_ms=el * 1000), lease

    async def _dhcpcd(self, timeout_s: float, log: Path) -> tuple[bool, str]:
        t = str(max(1, int(round(timeout_s))))
        cmd = ["dhcpcd", "-4", "-t", t, "-L", "--nohook", "resolv.conf",
               "--nohook", "wpa_supplicant", self.iface]
        r = await run_cmd(cmd, timeout_s + 3, out_file=log)
        if r.rc == 0 and not r.timed_out:
            return True, ""
        if r.timed_out:
            return False, "timeout"
        return False, ("timeout" if "timed out" in r.text else f"failed: {_tail(r.text, 100)}")

    # Ubuntu's AppArmor profile for dhclient only allows /run/dhclient*.pid|lease*,
    # /var/lib/dhcp/dhclient*, /etc/dhcp/** and running /bin/true or the stock script.
    # So: AppArmor-friendly paths, script=/bin/true (dhclient only negotiates), and we
    # apply the lease ourselves with `ip`.
    def _dhclient_paths(self) -> dict[str, str]:
        return {
            "pf": f"/run/dhclient-goatfi-{self.iface}.pid",
            "lf": f"/run/dhclient-goatfi-{self.iface}.leases",
            "cf": "/var/lib/dhcp/dhclient-goatfi.conf",
            "sf": "/usr/bin/true" if Path("/usr/bin/true").exists() else "/bin/true",
        }

    async def _dhclient(self, timeout_s: float, log: Path) -> tuple[bool, str]:
        p = self._dhclient_paths()
        t = max(2, int(round(timeout_s)))
        try:
            Path(p["cf"]).parent.mkdir(parents=True, exist_ok=True)
            Path(p["cf"]).write_text(
                f"timeout {t};\nretry 1;\ninitial-interval 1;\nbackoff-cutoff 2;\n"
                "request subnet-mask, broadcast-address, routers, domain-name-servers;\n")
        except OSError as e:
            return False, f"cannot write {p['cf']}: {e}"
        try:
            Path(p["lf"]).unlink()
        except OSError:
            pass
        cmd = ["dhclient", "-4", "-1", "-v", "-cf", p["cf"], "-sf", p["sf"],
               "-pf", p["pf"], "-lf", p["lf"], self.iface]
        r = await run_cmd(cmd, timeout_s + 3, out_file=log)
        lease = None
        try:
            lease = parse_dhclient_leases(Path(p["lf"]).read_text())
        except OSError:
            pass
        if r.rc == 0 and not r.timed_out and lease and lease.get("ip"):
            await self._apply_lease(lease)
            return True, ""
        if r.timed_out or "No DHCPOFFERS" in r.text or "No working leases" in r.text:
            return False, "timeout"
        return False, f"failed: {_tail(r.text, 100)}"

    async def _apply_lease(self, lease: dict[str, str]) -> None:
        """Do what the dhclient hook would: address + low-priority default route, write LEASE_ENV."""
        ip, mask = lease["ip"], lease.get("mask") or "32"
        try:
            prefix = mask_to_prefix(mask)
        except ValueError:
            prefix = 32
        await self._ip("-4", "addr", "replace", f"{ip}/{prefix}", "dev", self.iface)
        gw = (lease.get("router") or "").split()
        if gw:
            await self._ip("-4", "route", "replace", "default", "via", gw[0], "dev", self.iface,
                           "metric", "3000")
        tmp = LEASE_ENV.with_suffix(".tmp")
        tmp.write_text(f"ip={ip}\nmask={mask}\nrouter={lease.get('router', '')}\n"
                       f"dns={lease.get('dns', '')}\n")
        tmp.replace(LEASE_ENV)

    async def _kill_stray_dhclients(self) -> None:
        """dhclient processes GoatFi started (old /run/goatfi paths or new goatfi paths) for this iface."""
        await run_cmd(["pkill", "-f", f"[d]hclient .*goatfi.* {self.iface}$"], 4)

    async def _udhcpc(self, timeout_s: float, log: Path) -> tuple[bool, str]:
        # /run is often mounted noexec, so the hook script lives under /var/lib.
        script_dir = Path("/var/lib/goatfi")
        script_dir.mkdir(parents=True, exist_ok=True)
        script = script_dir / "udhcpc.sh"
        script.write_text(UDHCPC_SCRIPT)
        script.chmod(0o700)
        tries = max(1, int(timeout_s // 3))
        cmd = ["udhcpc", "-i", self.iface, "-f", "-n", "-R", "-t", str(tries), "-T", "3",
               "-s", str(script)]
        fh = open(log, "wb")
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=fh, stderr=fh, env=_env(),
                start_new_session=True)
        except FileNotFoundError:
            fh.close()
            return False, "udhcpc not found"
        fh.close()
        self._dhcp_proc = proc
        deadline = time.monotonic() + timeout_s
        try:
            while time.monotonic() < deadline:
                if LEASE_ENV.exists():
                    return True, ""
                if proc.returncode is not None:
                    break
                try:
                    await asyncio.wait_for(proc.wait(), 0.2)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            _kill(proc)
            raise
        if LEASE_ENV.exists():
            return True, ""
        await self._release_dhcp()
        return False, "timeout"

    async def _read_lease(self, client: str) -> Optional[Lease]:
        r = await self._ip("-4", "-j", "addr", "show", "dev", self.iface)
        addr = parse_ip_addr_json(r.out)
        env = {}
        if LEASE_ENV.exists():
            env = parse_lease_env(LEASE_ENV.read_text())
        if addr is None and env.get("ip"):
            try:
                addr = (env["ip"], mask_to_prefix(env.get("mask", "32") or "32"))
            except ValueError:
                addr = (env["ip"], 32)
        if addr is None:
            return None
        r = await self._ip("-4", "-j", "route", "show", "dev", self.iface, "default")
        gw = parse_ip_route_json(r.out) or (env.get("router", "").split() or [None])[0]
        dns: list[str] = []
        if env.get("dns"):
            dns = [d for d in env["dns"].split() if _IPV4_RE.match(d)]
        elif client == "dhcpcd":
            d = await run_cmd(["dhcpcd", "-4", "-U", self.iface], 5)
            vars_ = parse_dhcpcd_dump(d.out)
            dns = [x for x in vars_.get("domain_name_servers", "").split() if _IPV4_RE.match(x)]
            if not gw and vars_.get("routers"):
                gw = vars_["routers"].split()[0]
        if not dns:
            dns = await self._fallback_dns()
        return Lease(ip=addr[0], prefix=addr[1], gateway=gw, dns_servers=dns)

    async def _fallback_dns(self) -> list[str]:
        """No DNS in the lease: this link's own DNS from resolvectl, else nothing (runner reports
        "no DNS from DHCP"). /etc/resolv.conf is not used: it may hold another interface's resolver."""
        dns: list[str] = []
        if shutil.which("resolvectl"):
            dns = parse_resolvectl_dns((await run_cmd(["resolvectl", "dns", self.iface], 3)).out)
        return dns

    async def _add_policy_routing(self, lease: Lease) -> None:
        """Make traffic sourced from our Wi-Fi IP leave via Wi-Fi even if eth0 has the main default."""
        await self._del_policy_routing()
        if not lease.gateway:
            return
        net = ipaddress.IPv4Interface(f"{lease.ip}/{lease.prefix}").network
        await self._ip("-4", "route", "replace", str(net), "dev", self.iface, "src", lease.ip,
                       "table", POLICY_TABLE)
        await self._ip("-4", "route", "replace", "default", "via", lease.gateway, "dev", self.iface,
                       "table", POLICY_TABLE)
        await self._ip("-4", "rule", "add", "from", f"{lease.ip}/32", "lookup", POLICY_TABLE,
                       "priority", POLICY_PRIO)
        self._policy_ip = lease.ip

    async def _del_policy_routing(self) -> None:
        for _ in range(4):
            r = await self._ip("-4", "rule", "del", "priority", POLICY_PRIO, timeout=3)
            if r.rc != 0:
                break
        await self._ip("-4", "route", "flush", "table", POLICY_TABLE, timeout=3)
        self._policy_ip = None

    async def _release_dhcp(self) -> None:
        client = self._dhcp_client
        if client == "dhcpcd" and shutil.which("dhcpcd"):
            await run_cmd(["dhcpcd", "-4", "-k", self.iface], 6, out_file=RUN_DIR / "dhcpcd-release.log")
        elif client == "dhclient":
            p = self._dhclient_paths()
            if Path(p["pf"]).exists():
                await run_cmd(["dhclient", "-4", "-r", "-cf", p["cf"], "-sf", p["sf"],
                               "-pf", p["pf"], "-lf", p["lf"], self.iface], 6,
                              out_file=RUN_DIR / "dhclient-release.log")
            for f in (p["pf"], p["lf"]):
                try:
                    Path(f).unlink()
                except OSError:
                    pass
            await self._kill_stray_dhclients()
        proc = self._dhcp_proc
        if proc is not None and proc.returncode is None:
            try:
                proc.send_signal(signal.SIGTERM)       # udhcpc -R: sends DHCPRELEASE on exit
                await asyncio.wait_for(proc.wait(), 2)
            except (asyncio.TimeoutError, ProcessLookupError):
                _kill(proc)
        self._dhcp_proc = None
        self._dhcp_active = False
        try:
            LEASE_ENV.unlink()
        except (FileNotFoundError, PermissionError):
            pass

    # ---------------------------------------------------------------- probes
    async def arping(self, ip: str, count: int, timeout_s: float) -> ProbeOutcome:
        flavor = await self._arping_detect()
        r = await run_cmd(arping_cmd(flavor, self.iface, ip, count, timeout_s), timeout_s + 0.5)
        if r.rc in (126, 127):
            return ProbeOutcome(False, _tail(r.err, 80), error=True)
        replies, rtts, macs = parse_arping(r.out + "\n" + r.err)
        if replies == 0:
            return ProbeOutcome(False, f"no ARP reply from {ip} (0/{count})")
        avg = sum(rtts) / len(rtts) if rtts else None
        det = f"{min(replies, count)}/{count} {macs[0] if macs else ''}".strip()
        if avg is not None:
            det += f" {avg:.1f}ms"
        if len(macs) > 1:
            return ProbeOutcome(True, f"{det} DUPLICATE IP: {' '.join(macs)}", warn=True, rtt_ms=avg)
        return ProbeOutcome(True, det, rtt_ms=avg)

    async def ping(self, ip: str, count: int, timeout_s: float, *,
                   interval_s: float = 0.5, wait_s: float = 1.0) -> ProbeOutcome:
        # ping itself ends after (count-1)*interval + wait; timeout_s is the hard backstop
        r = await run_cmd(ping_cmd(self.iface, ip, count, interval_s, wait_s), timeout_s)
        if r.rc in (126, 127):
            return ProbeOutcome(False, _tail(r.err, 80), error=True)
        # killed by our backstop = nobody answered in time, not a tool error
        out = classify_ping(r.out, r.err, 1 if r.timed_out else r.rc, count)
        if r.timed_out and not out.ok and not out.error:
            out.detail += f" (gave up after {timeout_s:.1f}s)"
        return out

    async def _dig(self, name: str, server: str, timeout_s: float) -> tuple[list[str], CmdResult]:
        t = str(max(1, int(round(timeout_s))))
        cmd = ["dig", f"+time={t}", "+tries=1", "+short"]
        if self._lease:
            cmd += ["-b", self._lease.ip]
        cmd += [f"@{server}", name, "A"]
        r = await run_cmd(cmd, timeout_s + 2)
        return parse_dig_short(r.out), r

    async def dns_query(self, name: str, server: str, timeout_s: float) -> ProbeOutcome:
        recs, r = await self._dig(name, server, timeout_s)
        if recs:
            return ProbeOutcome(True, f"{name} → {recs[0]} @{server} {r.elapsed_ms:.0f}ms",
                                rtt_ms=r.elapsed_ms)
        if r.rc in (126, 127):
            return ProbeOutcome(False, _tail(r.err, 80))
        why = "timeout" if (r.timed_out or "timed out" in r.text) else (_tail(r.text, 60) or "no A record")
        return ProbeOutcome(False, f"@{server}: {why}")

    async def portal_probe(self, timeout_s: float) -> ProbeOutcome:
        cmd = ["curl", "-q", "--noproxy", "*", "--interface", self.iface, "-s", "-o", "/dev/null",
               "-w", "%{http_code} %{redirect_url}", "-m", str(max(1, int(round(timeout_s))))]
        # Resolve via the Wi-Fi's own DNS so DNS-hijacking portals are seen (system resolver may use eth0)
        if self._lease and self._lease.dns_servers:
            recs, _ = await self._dig(PORTAL_HOST, self._lease.dns_servers[0], min(3.0, timeout_s))
            if recs:
                cmd += ["--resolve", f"{PORTAL_HOST}:80:{recs[0]}"]
        cmd += ["--url", PORTAL_URL]
        r = await run_cmd(cmd, timeout_s + 2)
        if r.rc in (126, 127):
            return ProbeOutcome(False, _tail(r.err, 80))
        code, url = parse_curl_probe(r.out)
        out = classify_portal(code, url)
        if code == 0:
            out.detail = f"no HTTP response (curl rc {r.rc})"
        elif out.ok:
            out.detail = f"204 {r.elapsed_ms:.0f}ms"
            out.rtt_ms = r.elapsed_ms
        return out

    async def _resolve_args(self, url: str, timeout_s: float) -> tuple[list[str], str]:
        """--resolve host:port:ip via the DHCP DNS (then cfg.dns_server), so curl uses the
        venue's resolver even when the system resolver goes out another interface."""
        u = urlsplit(url)
        host = u.hostname or ""
        try:
            port = u.port or (443 if u.scheme == "https" else 80)
        except ValueError:
            return [], ""
        if not host or _IPV4_RE.match(host) or not self._lease:
            return [], ""
        servers = list(self._lease.dns_servers) + [self.cfg.dns_server]
        for srv in dict.fromkeys(x for x in servers if x):
            recs, _ = await self._dig(host, srv, min(2.0, timeout_s))
            if recs:
                via = f" (resolved via {srv})" if srv not in self._lease.dns_servers else ""
                return ["--resolve", f"{host}:{port}:{recs[0]}"], via
        return [], ""

    supports_http_fetch = True

    def _portal_dir(self) -> Path:
        if self._portal_tmp is None or not self._portal_tmp.exists():
            self._portal_tmp = Path(tempfile.mkdtemp(prefix="goatfi-portal-"))
            (self._portal_tmp / "cookies.txt").touch()
        return self._portal_tmp

    def _drop_portal_dir(self) -> None:
        if self._portal_tmp is not None:
            shutil.rmtree(self._portal_tmp, ignore_errors=True)
            self._portal_tmp = None

    async def http_fetch(self, method: str, url: str, data: Optional[list[tuple[str, str]]],
                         timeout_s: float) -> HttpResponse:
        """One request for the captive-portal click-through: bound to the Wi-Fi, venue DNS,
        cookies kept per AP, no redirects followed, TLS not verified (portal pages often have
        self-signed or mismatched certs; nothing secret is sent)."""
        u = urlsplit(url)
        if u.scheme not in ("http", "https"):
            return HttpResponse(0, url, error=f"won't fetch {u.scheme or 'relative'} URL")
        d = self._portal_dir()
        hdr, body = d / "headers.txt", d / "body.bin"
        for f in (hdr, body):
            try:
                f.unlink()
            except FileNotFoundError:
                pass
        cmd = ["curl", "-q", "--noproxy", "*", "--interface", self.iface, "-s", "-k", "--compressed",
               "-A", PORTAL_UA, "-b", str(d / "cookies.txt"), "-c", str(d / "cookies.txt"),
               "-D", str(hdr), "-o", str(body), "--max-filesize", str(PORTAL_MAX_BYTES),
               "-w", "%{http_code}", "-m", f"{max(1.0, timeout_s):g}"]
        res_args, _ = await self._resolve_args(url, timeout_s)
        cmd += res_args
        if method.upper() == "POST":
            cmd += ["--data-raw", urlencode(data or [])]     # curl: POST, form-urlencoded
        cmd += ["--url", url]
        r = await run_cmd(cmd, timeout_s + 2)
        if r.rc in (126, 127):
            return HttpResponse(0, url, error=_tail(r.err, 80) or "curl missing", tool_error=True)
        try:
            code = int((r.out or "0").strip().split()[0])
        except (ValueError, IndexError):
            code = 0
        try:
            status, headers = parse_http_headers(hdr.read_text(errors="replace"))
        except OSError:
            status, headers = 0, {}
        code = code or status
        if code == 0:
            why = {6: "could not resolve host", 7: "connection failed", 28: "timeout",
                   35: "TLS handshake failed"}.get(r.rc, f"curl rc {r.rc}")
            return HttpResponse(0, url, error=why, elapsed_ms=r.elapsed_ms)
        try:
            raw = body.read_bytes()[:PORTAL_MAX_BYTES]
        except OSError:
            raw = b""
        ctype = headers.get("content-type", "")
        return HttpResponse(code, url, location=headers.get("location", ""), content_type=ctype,
                            body=decode_body(raw, ctype), elapsed_ms=r.elapsed_ms)

    async def http_get(self, url: str, timeout_s: float) -> ProbeOutcome:
        """curl bound to the Wi-Fi iface, no redirects followed; resolved via the DHCP DNS
        (falling back to cfg.dns_server) so the venue's resolver path is what gets tested."""
        u = urlsplit(url)
        host = u.hostname or ""
        port = u.port or (443 if u.scheme == "https" else 80)
        # -q (must be first): ignore ~/.curlrc; --noproxy: never go through an inherited *_proxy
        cmd = ["curl", "-q", "--noproxy", "*", "--interface", self.iface, "-s", "-o", "/dev/null",
               "-w", "%{http_code} %{redirect_url} %{time_total}",
               "-m", f"{max(1.0, timeout_s):g}"]
        via = ""
        if host and not _IPV4_RE.match(host) and self._lease:
            servers = list(self._lease.dns_servers) + [self.cfg.dns_server]
            for srv in dict.fromkeys(s for s in servers if s):
                recs, _ = await self._dig(host, srv, min(2.0, timeout_s))
                if recs:
                    cmd += ["--resolve", f"{host}:{port}:{recs[0]}"]
                    if srv not in self._lease.dns_servers:
                        via = f" (resolved via {srv})"
                    break
        cmd += ["--url", url]
        r = await run_cmd(cmd, timeout_s + 1)
        if r.rc in (126, 127):
            return ProbeOutcome(False, _tail(r.err, 80), error=True)
        code, redirect, secs = parse_curl_http(r.out)
        out = classify_http(code, redirect, secs, r.rc)
        out.detail += via
        return out

    # ---------------------------------------------------------------- teardown
    async def teardown(self) -> None:
        if self._refused:
            return                      # not our interface: never flush it
        try:
            await self._release_dhcp()
        except Exception:
            pass
        try:
            await self._del_policy_routing()
        except Exception:
            pass
        self._lease = None
        self._drop_portal_dir()
        if self._ctrl:
            try:
                await self._ctrl.request("DISCONNECT", timeout=2)
                await self._ctrl.request("REMOVE_NETWORK all", timeout=2)
            except (WpaCtrlError, OSError):
                pass
        await self._ip("-4", "addr", "flush", "dev", self.iface)

    async def close(self) -> None:
        if self._refused:
            return                      # not our interface: never flush it
        await self.teardown()
        await self._stop_wpa()
        if self._mac_randomized and self._orig_mac:
            await self._ip("link", "set", self.iface, "down")
            await self._ip("link", "set", self.iface, "address", self._orig_mac)
            self._mac_randomized = False
        await self._ip("addr", "flush", "dev", self.iface)
        await self._ip("link", "set", self.iface, "up")

    async def client_mac(self) -> Optional[str]:
        try:
            return (Path("/sys/class/net") / self.iface / "address").read_text().strip().lower()
        except OSError:
            return None


def _list_procs() -> list[tuple[int, str, str]]:
    out = []
    for p in Path("/proc").glob("[0-9]*"):
        try:
            comm = (p / "comm").read_text().strip()
            cmd = (p / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
            out.append((int(p.name), comm, cmd))
        except (OSError, ValueError):
            continue
    return out
