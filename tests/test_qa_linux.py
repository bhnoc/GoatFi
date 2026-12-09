"""QA regressions for LinuxBackend (linux-01/02/03/05/09/11). Every subprocess is recorded, never run."""
import asyncio
import signal

import pytest

from goatfi.backend import linux as L
from goatfi.backend.base import Lease, ProbeOutcome, TakeoverStep
from goatfi.config import Config
from goatfi.models import Band, Credential, ScanResult, Security


class Recorder:
    """Stands in for run_cmd (async) and subprocess.run (sync); answers the read-only queries."""

    def __init__(self, default_dev="enp7s0", resolvectl=""):
        self.calls: list[list[str]] = []
        self.default_dev = default_dev
        self.resolvectl = resolvectl
        self.ss = ""                       # established inbound SSH sessions

    def _out(self, cmd):
        if cmd[:2] == ["ip", "route"] and "default" in cmd:
            return f"default via 192.0.2.1 dev {self.default_dev} proto dhcp metric 100\n"
        if cmd[:2] == ["nmcli", "-t"]:
            return "enp7s0:connected\nwlan0:connected\n"
        if cmd[:2] == ["resolvectl", "dns"]:
            return self.resolvectl
        if cmd[0] == "ss":
            return self.ss
        if cmd[:3] == ["ip", "-4", "-j"] and cmd[3:] == ["addr"]:
            return ('[{"ifname":"enp7s0","addr_info":[{"family":"inet","local":"192.0.2.21"}]},'
                    '{"ifname":"wlan0","addr_info":[{"family":"inet","local":"192.168.7.20"}]}]')
        if cmd[:3] == ["ip", "-6", "-j"] and cmd[3:] == ["addr"]:
            return '[{"ifname":"wlan0","addr_info":[{"family":"inet6","local":"fe80::1"}]}]'
        return ""

    async def __call__(self, cmd, timeout, *, out_file=None):
        self.calls.append(list(cmd))
        return L.CmdResult(0, self._out(cmd), "")

    def sync(self, cmd, **kw):
        self.calls.append(list(cmd))

        class P:
            returncode = 0
        return P()

    def touching(self, iface):
        """Commands that change iface (anything but the read-only queries)."""
        ro = (["ip", "route", "show"], ["ip", "-6", "route"], ["nmcli", "-t"], ["iw", "dev"], ["ss"],
              ["ip", "-4", "-j"], ["ip", "-6", "-j"])
        return [c for c in self.calls if iface in c and not any(c[:len(p)] == p for p in ro)]


@pytest.fixture
def rec(monkeypatch, tmp_path):
    r = Recorder()
    monkeypatch.setattr(L, "run_cmd", r)
    monkeypatch.setattr(L.subprocess, "run", r.sync)
    monkeypatch.setattr(L.atexit, "register", lambda f: None)
    real = asyncio.sleep
    monkeypatch.setattr(L.asyncio, "sleep", lambda s, *a: real(0))
    monkeypatch.setattr(L, "_list_procs", lambda: [(100, "NetworkManager", "/usr/sbin/NetworkManager")])
    monkeypatch.setattr(L.shutil, "which", lambda t: f"/usr/bin/{t}")
    # fake sysfs: enp7s0 is wired, wlan0 is Wi-Fi
    (tmp_path / "enp7s0").mkdir()
    (tmp_path / "wlan0" / "phy80211").mkdir(parents=True)
    monkeypatch.setattr(L, "SYS_NET", tmp_path)
    r.tmp = tmp_path
    return r


# ── linux-11: never take over / flush a non-wireless or internet-carrying iface ─────
def test_take_over_refuses_wired_iface_and_then_touches_nothing(rec):
    b = L.LinuxBackend(Config(iface="enp7s0"))
    lines = asyncio.run(b.take_over("enp7s0"))
    assert any("not a wireless interface" in ln for ln in lines)
    issues = asyncio.run(b.preflight())
    assert issues and issues[0].severity == "error" and "not a wireless" in issues[0].message
    asyncio.run(b.teardown())
    asyncio.run(b.close())
    asyncio.run(b.release())
    b.release_sync()
    assert rec.touching("enp7s0") == []
    assert not any(c[:1] == ["nmcli"] and "set" in c for c in rec.calls)


def test_headless_iface_enp7s0_never_flushes_or_unmanages_it(rec, monkeypatch):
    from goatfi.__main__ import run_headless
    monkeypatch.setattr(L.os, "geteuid", lambda: 0)

    async def arp(self):
        return "iputils"
    monkeypatch.setattr(L.LinuxBackend, "_arping_detect", arp)
    cfg = Config(iface="enp7s0")
    rc = asyncio.run(run_headless(cfg, L.LinuxBackend(cfg), False, wizard=False, pick_iface=False))
    assert rc == 2
    bad = [c for c in rec.touching("enp7s0")]
    assert bad == [], bad
    assert not any("flush" in c for c in rec.calls)


SSH_ON_WLAN0 = ("0 0 192.168.7.20:22 192.168.7.5:51234\n"
                "0 0 [::ffff:192.0.2.21]:22 [::ffff:192.0.2.5]:40000\n")


def test_wifi_with_default_route_is_taken_with_warning(rec):
    rec.default_dev = "wlan0"                       # NM puts a default route on every connected Wi-Fi
    rec.ss = "0 0 192.0.2.21:22 192.0.2.5:51234\n"     # SSH runs over enp7s0, not wlan0
    b = L.LinuxBackend(Config())
    lines = asyncio.run(b.take_over("wlan0"))
    assert any(ln.startswith("⚠ wlan0 carries a default route") for ln in lines)
    assert ["nmcli", "dev", "set", "wlan0", "managed", "no"] in rec.calls
    assert b._refused is None


def test_wifi_carrying_ssh_session_is_refused_and_untouched(rec):
    rec.default_dev = "wlan0"
    rec.ss = SSH_ON_WLAN0
    b = L.LinuxBackend(Config())
    lines = asyncio.run(b.take_over("wlan0"))
    assert any("SSH session from 192.168.7.5:51234" in ln for ln in lines)
    asyncio.run(b.close())
    b.release_sync()
    assert rec.touching("wlan0") == []
    assert asyncio.run(b.preflight())[0].severity == "error"


def test_ssh_iface_allowed_explicitly(rec):
    rec.ss = SSH_ON_WLAN0
    b = L.LinuxBackend(Config())
    b.allow_ssh_iface = True
    asyncio.run(b.take_over("wlan0"))
    assert ["nmcli", "dev", "set", "wlan0", "managed", "no"] in rec.calls
    assert b.allow_default_route_iface is True                      # old name still works


def test_parse_ss_and_addrs():
    assert L.parse_ss_ssh_sessions(SSH_ON_WLAN0) == [("192.168.7.20", "192.168.7.5:51234"),
                                                     ("192.0.2.21", "[::ffff:192.0.2.5]:40000")]
    assert L.parse_ss_ssh_sessions("0 0 [fe80::1%wlan0]:22 [fe80::9]:5\n") == [("fe80::1", "[fe80::9]:5")]
    assert L.parse_ss_ssh_sessions("") == []
    assert L.parse_ip_addrs_by_iface('[{"ifname":"wlan0","addr_info":[{"local":"1.2.3.4"}]}]') == \
        {"1.2.3.4": "wlan0"}
    assert L.parse_ip_addrs_by_iface("garbage") == {}


def _run_main(rec, monkeypatch, argv):
    import goatfi.__main__ as M
    monkeypatch.setattr(L.os, "geteuid", lambda: 0)

    async def arp(self):
        return "iputils"
    monkeypatch.setattr(L.LinuxBackend, "_arping_detect", arp)
    monkeypatch.setattr(M, "_install_release_handlers", lambda b: None)
    monkeypatch.setattr(M.sys, "platform", "linux")
    made = []
    real = M.make_backend
    monkeypatch.setattr(M, "make_backend", lambda *a: made.append(real(*a)) or made[-1])
    conf = rec.tmp / "g.yaml"
    conf.write_text('networks:\n  - ssid: "X"\n    psk: "correct-horse"\n'
                    f'output_dir: {rec.tmp / "out"}\n')
    rc = M.main(["-c", str(conf)] + argv)
    return rc, made[0]


def test_cli_force_iface_overrides_ssh_refusal(rec, monkeypatch):
    rec.ss = SSH_ON_WLAN0
    rc, b = _run_main(rec, monkeypatch, ["--headless", "--iface", "wlan0", "--force-iface"])
    assert rc == 2 and b.allow_ssh_iface is True       # stops at preflight (no real /sys on the test box)
    assert ["nmcli", "dev", "set", "wlan0", "managed", "no"] in rec.calls


def test_cli_without_force_refuses_ssh_iface(rec, monkeypatch):
    rec.ss = SSH_ON_WLAN0
    rc, b = _run_main(rec, monkeypatch, ["--headless", "--iface", "wlan0"])
    assert rc == 2 and rec.touching("wlan0") == []
    assert ["ss", "-Htn", "state", "established", "( sport = :22 )"] in rec.calls     # got to take_over


def test_cli_force_iface_never_takes_wired(rec, monkeypatch, capsys):
    rc, b = _run_main(rec, monkeypatch, ["--headless", "--iface", "enp7s0", "--force-iface"])
    assert rc == 2 and b.allow_ssh_iface is True
    assert "enp7s0 is not a wireless interface" in capsys.readouterr().out.replace("\n", " ")
    assert rec.touching("enp7s0") == []
    assert not any("flush" in c for c in rec.calls)


def test_take_over_with_confirmed_plan_may_take_default_route_wifi(rec):
    rec.default_dev = "wlan0"
    b = L.LinuxBackend(Config())
    plan = [TakeoverStep("carries internet"),
            TakeoverStep("nm", ["nmcli", "dev", "set", "wlan0", "managed", "no"],
                         undo=["nmcli", "dev", "set", "wlan0", "managed", "yes"])]
    asyncio.run(b.take_over("wlan0", plan=plan))
    assert ["nmcli", "dev", "set", "wlan0", "managed", "no"] in rec.calls


def test_refused_iface_associate_and_dhcp_do_nothing(rec):
    b = L.LinuxBackend(Config())
    asyncio.run(b.take_over("enp7s0"))
    t = ScanResult(bssid="aa:bb:cc:dd:ee:ff", ssid="x", freq_mhz=2412, channel=1, band=Band.GHZ_2_4,
                   signal_dbm=-50, security=Security.WPA2_PSK)
    o = asyncio.run(b.associate(t, Credential("x", "pw"), 5))
    assert not o.ok
    o, lease = asyncio.run(b.dhcp(5))
    assert not o.ok and lease is None
    assert rec.touching("enp7s0") == []


# ── linux-01: signal/atexit path stops our daemons and policy routing ─────────
def test_release_sync_stops_wpa_dhcp_and_policy_routing(rec, monkeypatch):
    killed = []
    monkeypatch.setattr(L.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(L, "_proc_cmdline",
                        lambda pid: "wpa_supplicant -B -i wlan0 -c /run/goatfi/wpa.conf" if pid == 4321 else "")
    b = L.LinuxBackend(Config(iface="wlan0"))
    asyncio.run(b.take_over("wlan0", plan=[TakeoverStep(
        "nm", ["nmcli", "dev", "set", "wlan0", "managed", "no"],
        undo=["nmcli", "dev", "set", "wlan0", "managed", "yes"])]))
    rec.calls.clear()
    b._wpa_pid = 4321
    b._dhcp_client = "dhclient"
    b._dhcp_active = True
    b._lease = Lease(ip="10.0.0.5", prefix=24, gateway="10.0.0.1", dns_servers=[])
    b._policy_ip = "10.0.0.5"
    b.release_sync()
    assert (4321, signal.SIGTERM) in killed
    flat = [" ".join(c) for c in rec.calls]
    assert any(c.startswith("pkill -f") and "[d]hclient" in c and "wlan0" in c for c in flat)
    assert "ip -4 rule del priority 4242" in flat
    assert "ip -4 route flush table 4242" in flat
    assert "ip addr flush dev wlan0" in flat
    assert flat[-1] == "nmcli dev set wlan0 managed yes"          # cleanup before handing back to NM
    rec.calls.clear()
    killed.clear()
    b.release_sync()                                                 # idempotent
    assert rec.calls == [] and killed == []


def test_atexit_registered_even_without_undo_steps(rec, monkeypatch):
    reg = []
    monkeypatch.setattr(L.atexit, "register", reg.append)
    b = L.LinuxBackend(Config())
    asyncio.run(b.take_over("wlan0", plan=[TakeoverStep("up", ["ip", "link", "set", "wlan0", "up"])]))
    assert reg == [b.release_sync]


# ── linux-02: MAC restored ─────────────────────────────────────────────
def test_randomized_mac_restored_on_close_and_release_sync(rec, monkeypatch):
    b = L.LinuxBackend(Config(iface="wlan0"))
    asyncio.run(b.take_over("wlan0", plan=[]))

    async def mac():
        return "00:c0:ca:12:34:56"
    monkeypatch.setattr(b, "client_mac", mac)
    asyncio.run(b._randomize_mac())
    asyncio.run(b._randomize_mac())                      # second change keeps the original
    rec.calls.clear()
    asyncio.run(b.close())
    assert ["ip", "link", "set", "wlan0", "address", "00:c0:ca:12:34:56"] in rec.calls

    b2 = L.LinuxBackend(Config(iface="wlan0"))
    asyncio.run(b2.take_over("wlan0", plan=[]))
    monkeypatch.setattr(b2, "client_mac", mac)
    asyncio.run(b2._randomize_mac())
    rec.calls.clear()
    b2.release_sync()
    assert ["ip", "link", "set", "wlan0", "address", "00:c0:ca:12:34:56"] in rec.calls
    rec.calls.clear()
    b2.release_sync()
    assert not any("address" in c for c in rec.calls)


# ── linux-09: one quick retry on transient association failures ─────────
def _target():
    return ScanResult(bssid="aa:bb:cc:dd:ee:ff", ssid="x", freq_mhz=5180, channel=36, band=Band.GHZ_5,
                      signal_dbm=-50, security=Security.WPA2_PSK)


@pytest.mark.parametrize("first,second,calls,ok,prefix", [
    ("ASSOC_REJECT(17) 0.3s 5180MHz", "connected 1.0s 5180MHz", 2, True, "connected"),
    ("TIMEOUT 10s 5180MHz", None, 1, False, "TIMEOUT"),
    ("ASSOC_REJECT(1) timeout 0.3s 5180MHz", "ASSOC_REJECT(17) 0.3s 5180MHz", 2, False, "ASSOC_REJECT(17)"),
    ("WRONG_KEY 2.0s 5180MHz", None, 1, False, "WRONG_KEY"),
    ("ASSOC_REJECT(12) 0.3s 5180MHz", None, 1, False, "ASSOC_REJECT(12)"),
])
def test_associate_retries_transient_failures_once(rec, monkeypatch, first, second, calls, ok, prefix):
    b = L.LinuxBackend(Config(iface="wlan0"))
    asyncio.run(b.take_over("wlan0", plan=[]))
    seq = [ProbeOutcome(first.startswith("connected"), first)]
    if second:
        seq.append(ProbeOutcome(second.startswith("connected"), second))
    got = []

    async def once(target, cred, timeout_s):
        got.append(timeout_s)
        return seq[len(got) - 1]
    monkeypatch.setattr(b, "_associate_once", once)
    o = asyncio.run(b.associate(_target(), Credential("x", "pw"), 10))
    assert len(got) == calls and o.ok == ok and o.detail.startswith(prefix)
    assert ("after retry" in o.detail) == (calls == 2)


# ── linux-05: curl ignores proxies and ~/.curlrc ──────────────────────────
def test_curl_ignores_proxy_and_curlrc(rec):
    b = L.LinuxBackend(Config(iface="wlan0"))
    asyncio.run(b.http_get("http://www.example.com/", 3))
    asyncio.run(b.portal_probe(3))
    curls = [c for c in rec.calls if c[0] == "curl"]
    assert len(curls) == 2
    for c in curls:
        assert c[1] == "-q"
        assert c[c.index("--noproxy") + 1] == "*"
        assert c[-2] == "--url"


# ── linux-03: no silent use of the systemd-resolved stub ─────────────────────
def test_parse_resolvectl_dns():
    assert L.parse_resolvectl_dns("Link 3 (wlan0): 10.9.8.7 fe80::1 8.8.8.8\n") == ["10.9.8.7", "8.8.8.8"]
    assert L.parse_resolvectl_dns("Link 3 (wlan0):\n") == []
    assert L.parse_resolvectl_dns("") == []


@pytest.mark.parametrize("resolvectl,want", [("Link 3 (wlan0): 10.9.8.7\n", ["10.9.8.7"]),
                                             ("Link 3 (wlan0):\n", [])])
def test_read_lease_stub_resolver_uses_link_dns_or_nothing(rec, monkeypatch, tmp_path, resolvectl, want):
    rc = tmp_path / "resolv.conf"
    rc.write_text("nameserver 127.0.0.53\noptions edns0 trust-ad\n")
    monkeypatch.setattr(L, "RESOLV_CONF", rc)
    monkeypatch.setattr(L, "LEASE_ENV", tmp_path / "lease.env")
    rec.resolvectl = resolvectl

    async def run(cmd, timeout, *, out_file=None):
        rec.calls.append(list(cmd))
        if "addr" in cmd and "-j" in cmd:
            return L.CmdResult(0, '[{"addr_info":[{"family":"inet","local":"10.0.0.5","prefixlen":24}]}]', "")
        return L.CmdResult(0, rec._out(cmd), "")
    monkeypatch.setattr(L, "run_cmd", run)
    b = L.LinuxBackend(Config(iface="wlan0"))
    lease = asyncio.run(b._read_lease("dhclient"))
    assert lease is not None and lease.dns_servers == want
    assert ["resolvectl", "dns", "wlan0"] in rec.calls
