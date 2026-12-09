import asyncio
import sys

import pytest

from goatfi.backend import linux as L
from goatfi.models import Band, Credential, ScanResult, Security

PING_IPUTILS = """PING 10.0.0.1 (10.0.0.1) from 10.0.0.5 wlan0: 56(84) bytes of data.
64 bytes from 10.0.0.1: icmp_seq=1 ttl=64 time=2.01 ms
64 bytes from 10.0.0.1: icmp_seq=3 ttl=64 time=3.10 ms

--- 10.0.0.1 ping statistics ---
4 packets transmitted, 2 received, 50% packet loss, time 3004ms
rtt min/avg/max/mdev = 2.010/2.555/3.100/0.545 ms
"""
PING_LOSS = """--- 8.8.8.8 ping statistics ---
4 packets transmitted, 0 received, 100% packet loss, time 3060ms
"""
PING_BUSYBOX = """--- 10.0.0.1 ping statistics ---
3 packets transmitted, 3 packets received, 0% packet loss
round-trip min/avg/max = 1.234/1.500/1.800 ms
"""


def test_parse_ping():
    assert L.parse_ping(PING_IPUTILS) == (4, 2, 50.0, 2.555)
    assert L.parse_ping(PING_LOSS) == (4, 0, 100.0, None)
    assert L.parse_ping(PING_BUSYBOX) == (3, 3, 0.0, 1.5)
    assert L.parse_ping("") == (0, 0, 100.0, None)


ARP_IPUTILS = """ARPING 10.0.0.1 from 10.0.0.5 wlan0
Unicast reply from 10.0.0.1 [00:11:22:33:44:55]  1.234ms
Unicast reply from 10.0.0.1 [00:11:22:33:44:55]  2.766ms
Sent 3 probes (1 broadcast(s))
Received 2 response(s)
"""
ARP_DUP = """Unicast reply from 10.0.0.1 [00:11:22:33:44:55]  1.0ms
Unicast reply from 10.0.0.1 [66:77:88:99:AA:BB]  3.0ms
Received 2 response(s)
"""
ARP_NONE = """ARPING 10.0.0.1 from 10.0.0.5 wlan0
Sent 3 probes (3 broadcast(s))
Received 0 response(s)
"""
ARP_HABETS = """ARPING 10.0.0.1
60 bytes from 00:11:22:33:44:55 (10.0.0.1): index=0 time=1.500 msec
60 bytes from 00:11:22:33:44:55 (10.0.0.1): index=1 time=900.000 usec

--- 10.0.0.1 statistics ---
3 packets transmitted, 2 packets received,  33% unanswered (0 extra)
"""
ARP_BUSYBOX = """ARPING 10.0.0.1 from 10.0.0.5 wlan0
Unicast reply from 10.0.0.1 [00:11:22:33:44:55] 4.120ms
Sent 1 probe(s) (1 broadcast(s))
Received 1 response(s) (0 request(s), 0 broadcast(s))
"""


def test_parse_arping_flavours():
    n, rtts, macs = L.parse_arping(ARP_IPUTILS)
    assert n == 2 and rtts == [1.234, 2.766] and macs == ["00:11:22:33:44:55"]
    assert L.parse_arping(ARP_NONE) == (0, [], [])
    n, rtts, macs = L.parse_arping(ARP_HABETS)
    assert n == 2 and rtts == [1.5, 0.9] and macs == ["00:11:22:33:44:55"]
    n, rtts, macs = L.parse_arping(ARP_BUSYBOX)
    assert n == 1 and rtts == [4.12]
    assert L.parse_arping(ARP_DUP)[2] == ["00:11:22:33:44:55", "66:77:88:99:aa:bb"]


def test_arping_flavor_and_cmd():
    assert L.detect_arping_flavor("arping from iputils 20221126") == "iputils"
    assert L.detect_arping_flavor("arping utility, iputils-s20161105") == "iputils"
    assert L.detect_arping_flavor("ARPing 2.21, by Thomas Habets <thomas@habets.se>") == "habets"
    assert L.detect_arping_flavor("arping: invalid option -- 'V'\nBusyBox v1.36.1 multi-call") == "busybox"
    assert L.detect_arping_flavor("", "/usr/bin/busybox") == "busybox"
    assert L.arping_cmd("iputils", "wlan0", "10.0.0.1", 3, 4) == \
        ["arping", "-I", "wlan0", "-c", "3", "-w", "4", "10.0.0.1"]
    assert L.arping_cmd("habets", "wlan0", "10.0.0.1", 3, 4)[:3] == ["arping", "-i", "wlan0"]


def test_parse_dig_and_curl():
    assert L.parse_dig_short("www.google.com.\n142.250.1.2\n142.250.1.3\n") == ["142.250.1.2", "142.250.1.3"]
    assert L.parse_dig_short(";; connection timed out; no servers could be reached\n") == []
    assert L.parse_curl_probe("204 ") == (204, "")
    assert L.parse_curl_probe("302 https://portal.example/login") == (302, "https://portal.example/login")
    assert L.parse_curl_probe("000 ") == (0, "")
    assert L.parse_curl_probe("") == (0, "")
    assert L.classify_portal(204, "").ok
    o = L.classify_portal(302, "https://portal.example/login")
    assert not o.ok and o.detail == "captive portal → https://portal.example/login"
    assert "captive portal" in L.classify_portal(200, "").detail
    assert not L.classify_portal(0, "").ok


IP_ADDR_JSON = """[{"ifindex":3,"ifname":"wlan0","flags":["BROADCAST","MULTICAST","UP","LOWER_UP"],
"addr_info":[{"family":"inet","local":"169.254.3.4","prefixlen":16,"scope":"link"},
{"family":"inet","local":"10.20.1.77","prefixlen":22,"scope":"global","dynamic":true}]}]"""
IP_ROUTE_JSON = """[{"dst":"default","gateway":"10.20.0.254","dev":"wlan0","metric":3010},
{"dst":"default","gateway":"10.20.0.1","dev":"wlan0","protocol":"dhcp","metric":3003}]"""


def test_ip_json():
    assert L.parse_ip_addr_json(IP_ADDR_JSON) == ("10.20.1.77", 22)
    assert L.parse_ip_addr_json("[]") is None
    assert L.parse_ip_addr_json("garbage") is None
    assert L.parse_ip_route_json(IP_ROUTE_JSON) == "10.20.0.1"
    assert L.parse_ip_route_json("[]") is None


def test_lease_files():
    assert L.parse_resolv_conf("# x\nnameserver 10.0.0.53\nnameserver ::1\nsearch lan\n") == ["10.0.0.53"]
    d = L.parse_dhcpcd_dump("ip_address=10.0.0.5\ndomain_name_servers='10.0.0.53 10.0.0.54'\nrouters=10.0.0.1\n")
    assert d["domain_name_servers"] == "10.0.0.53 10.0.0.54" and d["routers"] == "10.0.0.1"
    e = L.parse_lease_env("ip=10.0.0.5\nmask=255.255.252.0\nrouter=10.0.0.1 10.0.0.2\ndns=1.1.1.1 8.8.8.8\n")
    assert e["router"] == "10.0.0.1 10.0.0.2" and e["dns"] == "1.1.1.1 8.8.8.8"
    assert L.mask_to_prefix("255.255.252.0") == 22
    assert L.mask_to_prefix("24") == 24


@pytest.mark.parametrize("ev,expect", [
    ("<3>CTRL-EVENT-CONNECTED - Connection to f8:4f:57:11:3c:50 completed [id=0 id_str=]", ("ok", "connected")),
    ("<3>WPA: 4-Way Handshake failed - pre-shared key may be incorrect", ("fail", "WRONG_KEY (4-way handshake failed)")),
    ('<3>CTRL-EVENT-SSID-TEMP-DISABLED id=0 ssid="ConfCenter" auth_failures=1 duration=10 reason=WRONG_KEY',
     ("fail", "WRONG_KEY")),
    ('<3>CTRL-EVENT-SSID-TEMP-DISABLED id=0 ssid="x" auth_failures=2 duration=20 reason=CONN_FAILED',
     ("fail", "TEMP_DISABLED(CONN_FAILED)")),
    ("<3>CTRL-EVENT-DISCONNECTED bssid=f8:4f:57:11:3c:50 reason=15", ("fail", "WRONG_KEY (reason 15)")),
    ("<3>CTRL-EVENT-DISCONNECTED bssid=f8:4f:57:11:3c:50 reason=3 locally_generated=1",
     ("note", "DISCONNECTED(reason 3)")),
    ("<3>CTRL-EVENT-ASSOC-REJECT bssid=24:de:c6:01:02:03 status_code=17", ("fail", "ASSOC_REJECT(17)")),
    ("<3>CTRL-EVENT-ASSOC-REJECT bssid=24:de:c6:01:02:03 status_code=1 timeout", ("fail", "ASSOC_REJECT(1) timeout")),
    ("<3>CTRL-EVENT-AUTH-REJECT 24:de:c6:01:02:03 auth_type=3 auth_transaction=2 status_code=15",
     ("fail", "AUTH_REJECT(15)")),
    ("<3>CTRL-EVENT-NETWORK-NOT-FOUND", ("note", "NOT_FOUND")),
    ("<3>Authentication with 24:de:c6:01:02:03 timed out.", ("fail", "AUTH_TIMEOUT")),
    ("<3>CTRL-EVENT-SCAN-STARTED ", None),
    ("<3>Trying to associate with f8:4f:57:11:3c:50", None),
])
def test_classify_wpa_event(ev, expect):
    assert L.classify_wpa_event(ev) == expect


def _sr(sec, pmf=False):
    return ScanResult(bssid="F8:4F:57:11:3C:50", ssid="Conf Center", freq_mhz=5180, channel=36,
                      band=Band.GHZ_5, signal_dbm=-50, security=sec, pmf_required=pmf)


def test_wpa_network_settings():
    c = Credential("Conf Center", "s3cret pass")
    d = dict(L.wpa_network_settings(_sr(Security.WPA2_PSK), c))
    assert d["ssid"] == "Conf Center".encode().hex()
    assert d["bssid"] == "f8:4f:57:11:3c:50"
    assert d["key_mgmt"] == "WPA-PSK" and d["psk"] == '"s3cret pass"' and d["bgscan"] == '""'
    assert d["scan_freq"] == "5180" and d["scan_ssid"] == "1"
    d = dict(L.wpa_network_settings(_sr(Security.WPA3_SAE, True), c))
    assert d["key_mgmt"] == "SAE" and d["ieee80211w"] == "2" and d["sae_password"] == '"s3cret pass"'
    assert "psk" not in d
    d = dict(L.wpa_network_settings(_sr(Security.WPA2_WPA3), c))
    assert d["key_mgmt"] == "WPA-PSK SAE" and d["ieee80211w"] == "1" and "sae_password" in d and "psk" in d
    d = dict(L.wpa_network_settings(_sr(Security.OPEN), Credential("Conf Center", None)))
    assert d["key_mgmt"] == "NONE" and "psk" not in d
    hexpsk = "a" * 64
    d = dict(L.wpa_network_settings(_sr(Security.WPA2_PSK, True), Credential("x", hexpsk)))
    assert d["psk"] == hexpsk and d["key_mgmt"] == "WPA-PSK WPA-PSK-SHA256" and d["ieee80211w"] == "2"


def test_mask_cmd_hides_secrets():
    assert L._mask_cmd('SET_NETWORK 0 psk "hunter22"') == "SET_NETWORK 0 psk ***"
    assert L._mask_cmd('SET_NETWORK 0 sae_password "hunter22"') == "SET_NETWORK 0 sae_password ***"
    assert L._mask_cmd("SET_NETWORK 0 key_mgmt SAE") == "SET_NETWORK 0 key_mgmt SAE"


IW_PHY_SAE = """Wiphy phy0
	Supported commands:
		 * new_interface
		 * set_interface
		 * authenticate
		 * associate
		 * connect
	Supported extended features:
		* [ VHT_IBSS ]: VHT-IBSS
"""
IW_PHY_FULLMAC = """Wiphy phy0
	Supported commands:
		 * new_interface
		 * connect
		 * disconnect
	Supported extended features:
		* [ 4WAY_HANDSHAKE_STA_PSK ]: 4-way handshake with PSK in station mode
"""
IW_PHY_OFFLOAD = IW_PHY_FULLMAC + "\t\t* [ SAE_OFFLOAD ]: SAE offload support\n"


def test_sae_support():
    assert L.parse_sae_support(IW_PHY_SAE)
    assert not L.parse_sae_support(IW_PHY_FULLMAC)
    assert L.parse_sae_support(IW_PHY_OFFLOAD)


def test_manager_detection():
    procs = [
        (1, "systemd", "/sbin/init"),
        (400, "wpa_supplicant", "/sbin/wpa_supplicant -u -s -O /run/wpa_supplicant"),
        (401, "wpa_supplicant", "wpa_supplicant -B -c /etc/wpa_supplicant/wpa_supplicant-wlan0.conf -iwlan0"),
        (402, "wpa_supplicant", "wpa_supplicant -B -i wlan0 -D nl80211,wext -c /run/goatfi/wpa.conf"),
        (500, "iwd", "/usr/libexec/iwd"),
        (600, "dhcpcd", "dhcpcd: [manager] [ip4] [ip6]"),
    ]
    issues = L.find_conflicting_managers(procs, "wlan0")
    msgs = " | ".join(i.message for i in issues)
    assert "iwd" in msgs and "pid 401" in msgs and "dhcpcd" in msgs
    assert "pid 400" not in msgs and "pid 402" not in msgs
    sev = {i.message.split()[0]: i.severity for i in issues}
    assert sev["iwd"] == "error"
    assert all(i.fix_hint for i in issues)
    assert L.find_conflicting_managers([(9, "wpa_supplicant", "wpa_supplicant -i wlan1")], "wlan0") == []


def test_nmcli_networkctl_parsers():
    assert L.parse_nmcli_devices("wlan0:unmanaged\neth0:connected\n") == {"wlan0": "unmanaged", "eth0": "connected"}
    out = L.parse_networkctl_list("  1 lo    loopback carrier  unmanaged\n  3 wlan0 wlan     routable configured\n")
    assert out == {"lo": "unmanaged", "wlan0": "configured"}


def test_misc():
    mac = L.random_la_mac()
    first = int(mac[:2], 16)
    assert first & 0x02 and not first & 0x01 and len(mac) == 17
    assert L.is_busy_error("command failed: Device or resource busy (-16)")
    assert not L.is_busy_error("command failed: Network is down (-100)")
    assert L.parse_status("wpa_state=COMPLETED\nfreq=5180\nkey_mgmt=SAE\n")["freq"] == "5180"


def test_run_cmd_timeout_and_missing():
    async def go():
        r = await L.run_cmd([sys.executable, "-c", "import time; print('hi', flush=True); time.sleep(30)"], 0.5)
        assert r.timed_out and r.elapsed_ms < 5000
        r = await L.run_cmd(["definitely-not-a-goatfi-tool"], 1)
        assert r.rc == 127
        r = await L.run_cmd([sys.executable, "-c", "print('204 ')"], 5)
        assert r.rc == 0 and L.parse_curl_probe(r.out) == (204, "")
    asyncio.run(go())


def test_run_cmd_cancel_kills():
    async def go():
        t = asyncio.ensure_future(L.run_cmd([sys.executable, "-c", "import time; time.sleep(30)"], 60))
        await asyncio.sleep(0.3)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    asyncio.run(asyncio.wait_for(go(), 5))


def test_parse_dhclient_leases_takes_last_block():
    from goatfi.backend.linux import parse_dhclient_leases
    text = """lease {
  interface "wlx0";
  fixed-address 10.0.0.5;
  option subnet-mask 255.255.255.0;
  option routers 10.0.0.1;
}
lease {
  interface "wlx0";
  fixed-address 198.51.100.77;
  option subnet-mask 255.255.240.0;
  option routers 192.168.128.1;
  option domain-name-servers 1.1.1.1,8.8.8.8;
  renew 2 2026/12/08 18:00:00;
}
"""
    assert parse_dhclient_leases(text) == {
        "ip": "198.51.100.77", "mask": "255.255.240.0",
        "router": "192.168.128.1", "dns": "1.1.1.1 8.8.8.8"}
    assert parse_dhclient_leases("") is None


# ---------------------------------------------------------------- v2: fast ping + HTTP
# real output, Ubuntu 24.04 iputils 20240117: `ping -c 2 -i 0.5 -W 1 192.0.2.1` (1.51 s wall)
PING_DEAD_2 = """PING 192.0.2.1 (192.0.2.1) 56(84) bytes of data.

--- 192.0.2.1 ping statistics ---
2 packets transmitted, 0 received, 100% packet loss, time 507ms

"""
PING_OK_2 = """PING 1.1.1.1 (1.1.1.1) 56(84) bytes of data.
64 bytes from 1.1.1.1: icmp_seq=1 ttl=54 time=6.65 ms
64 bytes from 1.1.1.1: icmp_seq=2 ttl=54 time=6.63 ms

--- 1.1.1.1 ping statistics ---
2 packets transmitted, 2 received, 0% packet loss, time 501ms
rtt min/avg/max/mdev = 6.634/6.639/6.645/0.005 ms
"""
PING_HALF = """--- 10.0.0.1 ping statistics ---
2 packets transmitted, 1 received, 50% packet loss, time 501ms
rtt min/avg/max/mdev = 2.000/2.000/2.000/0.000 ms
"""


def test_ping_cmd_has_no_deadline():
    cmd = L.ping_cmd("wlan0", "8.8.8.8", 2, 0.5, 1.0)
    assert cmd == ["ping", "-n", "-I", "wlan0", "-c", "2", "-i", "0.5", "-W", "1", "8.8.8.8"]
    assert "-w" not in cmd          # -w makes iputils keep sending past -c (6 sent for -c 2 -w 3)
    assert L.ping_cmd("w", "x", 2, 0.05, 1)[7] == "0.2"


def test_classify_ping():
    o = L.classify_ping(PING_DEAD_2, "", 1, 2)
    assert not o.ok and not o.error and o.detail == "0/2 replies (100% loss)"
    o = L.classify_ping(PING_OK_2, "", 0, 2)
    assert o.ok and not o.warn and o.detail == "2/2 avg 6.6ms"
    o = L.classify_ping(PING_HALF, "", 1, 2)
    assert o.ok and o.warn and "50% loss" in o.detail
    o = L.classify_ping("", "ping: connect: Network is unreachable\n", 2, 2)
    assert not o.ok and o.error and "unreachable" in o.detail
    o = L.classify_ping("", "", 1, 2)          # killed by our backstop
    assert not o.ok and not o.error


def test_parse_curl_http():
    # real `-w '%{http_code} %{redirect_url} %{time_total}'` outputs
    assert L.parse_curl_http("200  0.092213") == (200, "", 0.092213)
    assert L.parse_curl_http("301 http://www.google.com/ 0.076597") == (301, "http://www.google.com/", 0.076597)
    assert L.parse_curl_http("000  2.002640") == (0, "", 2.00264)
    assert L.parse_curl_http("") == (0, "", None)
    assert L.parse_curl_http("garbage") == (0, "", None)


def test_classify_http():
    o = L.classify_http(200, "", 0.0921)
    assert o.ok and o.detail == "200 92ms" and round(o.rtt_ms) == 92
    o = L.classify_http(302, "https://portal.example/login", 0.05)
    assert not o.ok and o.detail == "302 redirect → https://portal.example/login 50ms"
    o = L.classify_http(0, "", 2.0, 28)
    assert not o.ok and not o.error and "rc 28: timeout" in o.detail
    o = L.classify_http(0, "", None, 6)
    assert "could not resolve" in o.detail
    assert not L.classify_http(204, "", 0.01).ok
    assert L.classify_http(0, "", None, 2).error


def test_http_get_builds_curl(monkeypatch):
    from goatfi.backend.base import Lease
    from goatfi.config import Config
    be = L.LinuxBackend(Config(iface="wlan0"))
    be._lease = Lease("10.0.0.5", 24, "10.0.0.1", ["10.0.0.53"])
    seen = []

    async def fake_run(cmd, timeout, **kw):
        seen.append(cmd)
        if cmd[0] == "dig":
            if "@10.0.0.53" in cmd:
                return L.CmdResult(9, "", "", True, 2000.0)
            return L.CmdResult(0, "142.250.1.2\n", "", False, 10.0)
        return L.CmdResult(0, "200  0.120000", "", False, 130.0)
    monkeypatch.setattr(L, "run_cmd", fake_run)
    out = asyncio.run(be.http_get("http://www.google.com/", 4))
    assert out.ok and out.detail == "200 120ms (resolved via 1.1.1.1)"
    curl = seen[-1]
    assert curl[:6] == ["curl", "-q", "--noproxy", "*", "--interface", "wlan0"]
    assert curl[-2:] == ["--url", "http://www.google.com/"]
    assert "-L" not in curl and "--location" not in curl
    assert curl[curl.index("--resolve") + 1] == "www.google.com:80:142.250.1.2"
    assert curl[-1] == "http://www.google.com/"
