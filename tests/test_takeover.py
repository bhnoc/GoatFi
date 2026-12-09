"""Interface listing + takeover/release: parsers, planner, command sequencing, TUI step 0."""
from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

os.environ["GOATFI_MOCK_FAST"] = "1"

from goatfi.backend import linux  # noqa: E402
from goatfi.backend.base import TakeoverStep, WifiIface  # noqa: E402
from goatfi.backend.linux import (  # noqa: E402
    CmdResult, LinuxBackend, iwd_manages, managed_by, parse_default_route_devs, parse_iw_dev,
    parse_iw_link, parse_nmcli_devices, parse_phy_bands, parse_sae_support, plan_takeover_steps,
    sysfs_iface_info, systemd_unit_of, wpa_ifaces,
)
from goatfi.backend.mock import MockBackend  # noqa: E402
from goatfi.config import Config  # noqa: E402


@pytest.fixture(autouse=True)
def _wifi_iface_no_ssh(monkeypatch):
    """No /sys/class/net or ss on the test box: every iface named here is Wi-Fi, no SSH runs over it."""
    monkeypatch.setattr(linux, "is_wireless_iface", lambda name, root=None: True)

    async def no_ssh(self, iface):
        return None
    monkeypatch.setattr(LinuxBackend, "_ssh_peer_over", no_ssh)

IW_DEV = """\
phy#1
\tInterface wlx00c0ca123456
\t\tifindex 5
\t\twdev 0x100000001
\t\taddr 00:c0:ca:12:34:56
\t\ttype managed
\t\ttxpower 20.00 dBm
phy#0
\tUnnamed/non-netdev interface
\t\twdev 0x2
\t\taddr f6:26:79:3a:10:01
\t\ttype P2P-device
\tInterface wlp2s0
\t\tifindex 3
\t\twdev 0x1
\t\taddr F4:26:79:3A:10:01
\t\tssid HomeWiFi
\t\ttype managed
\t\tchannel 36 (5180 MHz), width: 80 MHz, center1: 5210 MHz
"""

IW_PHY = """\
Wiphy phy0
\twiphy index: 0
\tBand 1:
\t\tFrequencies:
\t\t\t* 2412.0 MHz [1] (22.0 dBm)
\t\t\t* 2484.0 MHz [14] (disabled)
\tBand 2:
\t\tFrequencies:
\t\t\t* 5180.0 MHz [36] (22.0 dBm)
\t\t\t* 5825 MHz [165] (22.0 dBm)
\tBand 4:
\t\tFrequencies:
\t\t\t* 5955.0 MHz [1] (no IR)
\t\t\t* 7115.0 MHz [233] (disabled)
\tSupported commands:
\t\t * new_interface
\t\t * authenticate
\t\t * associate
"""

IW_PHY_24 = """\
Wiphy phy2
\tBand 1:
\t\tFrequencies:
\t\t\t* 2412 MHz [1] (20.0 dBm)
\t\t\t* 2462 MHz [11] (20.0 dBm)
\tSupported commands:
\t\t * connect
\t\t * disconnect
"""

NMCLI = "wlp2s0:connected\nwlx00c0ca123456:disconnected\np2p-dev-wlp2s0:disconnected\nlo:unmanaged\nwlan1:unmanaged\n"


# ── parsers ───────────────────────────────────────────────────────────────
def test_parse_iw_dev():
    devs = parse_iw_dev(IW_DEV)
    assert [d["name"] for d in devs] == ["wlx00c0ca123456", "wlp2s0"]      # P2P device skipped
    usb, internal = devs
    assert usb == {"name": "wlx00c0ca123456", "phy": "phy1", "mac": "00:c0:ca:12:34:56",
                   "type": "managed", "ssid": None}
    assert internal["phy"] == "phy0" and internal["ssid"] == "HomeWiFi"
    assert internal["mac"] == "f4:26:79:3a:10:01"
    assert parse_iw_dev("") == []


def test_parse_iw_link():
    assert parse_iw_link("Connected to 3c:84:6a:11:22:33 (on wlp2s0)\n\tSSID: Home WiFi 5G\n"
                         "\tfreq: 5180\n") == "Home WiFi 5G"
    assert parse_iw_link("Not connected.\n") is None


def test_parse_phy_bands_and_sae():
    assert parse_phy_bands(IW_PHY) == (["2.4", "5", "6"], True)
    assert parse_phy_bands(IW_PHY_24) == (["2.4"], False)
    assert parse_phy_bands("") == ([], False)
    assert parse_sae_support(IW_PHY) is True
    assert parse_sae_support(IW_PHY_24) is False


def test_parse_nmcli_and_default_route():
    st = parse_nmcli_devices(NMCLI)
    assert st["wlp2s0"] == "connected" and st["wlan1"] == "unmanaged"
    text = ("default via 192.168.1.1 dev wlp2s0 proto dhcp src 192.168.1.20 metric 600\n"
            "default via 10.0.0.1 dev enp0s31f6 proto dhcp metric 100\n"
            "10.0.0.0/24 dev enp0s31f6 proto kernel scope link\n"
            "default via fe80::1 dev wlp2s0 proto ra metric 600 pref medium\n")
    assert parse_default_route_devs(text) == ["wlp2s0", "enp0s31f6"]
    assert parse_default_route_devs("") == []


def test_wpa_iwd_cgroup_helpers():
    assert wpa_ifaces("/sbin/wpa_supplicant -u -s -O /run/wpa_supplicant") == []
    assert wpa_ifaces("wpa_supplicant -B -c /etc/wpa.conf -i wlan1") == ["wlan1"]
    assert wpa_ifaces("wpa_supplicant -iwlan0 -c a.conf -N -i wlan1 -c b.conf") == ["wlan0", "wlan1"]
    assert iwd_manages("/usr/libexec/iwd", "wlan0")
    assert not iwd_manages("/usr/libexec/iwd -i wlp2s0", "wlan1")
    assert iwd_manages("/usr/libexec/iwd --interfaces=wlx*", "wlx00c0ca123456")
    assert not iwd_manages("/usr/libexec/iwd -I wlx00c0ca123456", "wlx00c0ca123456")
    assert systemd_unit_of("0::/system.slice/wpa_supplicant@wlan1.service\n") == "wpa_supplicant@wlan1.service"
    assert systemd_unit_of("12:pids:/user.slice\n1:name=systemd:/system.slice/wpa_supplicant.service\n") \
        == "wpa_supplicant.service"
    assert systemd_unit_of("0::/user.slice/user-1000.slice/session-2.scope\n") is None


def test_managed_by():
    procs = [(1, "NetworkManager", "/usr/sbin/NetworkManager --no-daemon")]
    nm = parse_nmcli_devices(NMCLI)
    assert managed_by("wlp2s0", procs, nm, {}) == "NetworkManager"
    assert managed_by("wlan1", procs, nm, {}) is None
    assert managed_by("wlan1", [(2, "iwd", "/usr/libexec/iwd")], {}, {}) == "iwd"
    assert managed_by("wlan1", [(3, "wpa_supplicant", "wpa_supplicant -i wlan1 -c x")], {}, {}) == "wpa_supplicant"
    assert managed_by("wlan1", [(3, "wpa_supplicant", "wpa_supplicant -i wlan1 -C /run/goatfi/wpa")], {}, {}) is None
    assert managed_by("wlan1", [(4, "systemd-networkd", "")], {}, {"wlan1": "configured"}) == "systemd-networkd"


def test_sysfs_iface_info(tmp_path):
    root = tmp_path / "class" / "net"
    usbdev = tmp_path / "devices" / "pci0000:00" / "0000:00:14.0" / "usb2" / "2-1"
    (usbdev / "2-1:1.0").mkdir(parents=True)
    (usbdev / "manufacturer").write_text("ALFA\n")
    (usbdev / "product").write_text("AWUS036AXML\n")
    drv = tmp_path / "bus" / "usb" / "drivers" / "mt7921u"
    drv.mkdir(parents=True)
    (usbdev / "2-1:1.0" / "driver").symlink_to(drv)
    ifdir = root / "wlx00c0ca123456"
    (ifdir / "phy80211").mkdir(parents=True)
    (ifdir / "device").symlink_to(usbdev / "2-1:1.0")
    (ifdir / "phy80211" / "name").write_text("phy1\n")
    (ifdir / "address").write_text("00:C0:CA:12:34:56\n")
    (ifdir / "flags").write_text("0x1003\n")
    info = sysfs_iface_info("wlx00c0ca123456", root)
    assert info["driver"] == "mt7921u" and info["is_usb"] and info["up"]
    assert info["chipset"] == "ALFA AWUS036AXML" and info["phy"] == "phy1"
    assert info["mac"] == "00:c0:ca:12:34:56"
    assert sysfs_iface_info("nope", root)["driver"] == ""


# ── planner ───────────────────────────────────────────────────────────────
ALL_TOOLS = ("rfkill", "nmcli", "systemctl")


def _cmds(steps):
    return [" ".join(s.cmd) for s in steps if s.cmd]


def test_plan_nm_managed_internet_iface():
    procs = [(1, "NetworkManager", "/usr/sbin/NetworkManager --no-daemon"),
             (2, "wpa_supplicant", "/sbin/wpa_supplicant -u -s -O /run/wpa_supplicant")]   # NM's: left alone
    steps = plan_takeover_steps("wlp2s0", procs, parse_nmcli_devices(NMCLI), {}, ALL_TOOLS,
                                default_devs=["wlp2s0"])
    assert "drop" in steps[0].description and not steps[0].cmd
    assert _cmds(steps) == ["rfkill unblock wifi", "nmcli dev set wlp2s0 managed no", "ip link set wlp2s0 up"]
    nm = next(s for s in steps if s.cmd[:2] == ["nmcli", "dev"])
    assert nm.undo == ["nmcli", "dev", "set", "wlp2s0", "managed", "yes"]


def test_plan_unmanaged_iface_changes_nothing_but_link():
    procs = [(1, "NetworkManager", "NetworkManager")]
    steps = plan_takeover_steps("wlan1", procs, parse_nmcli_devices(NMCLI), {}, ALL_TOOLS)
    assert _cmds(steps) == ["rfkill unblock wifi", "ip link set wlan1 up"]
    assert not any(s.undo for s in steps)


def test_plan_iwd_and_foreign_wpa_supplicants():
    procs = [(10, "iwd", "/usr/libexec/iwd"),
             (11, "wpa_supplicant", "wpa_supplicant -B -i wlan1 -c /etc/wpa_supplicant/wpa_supplicant-wlan1.conf"),
             (12, "wpa_supplicant", "wpa_supplicant -i wlan1 -c /home/u/x.conf"),
             (13, "wpa_supplicant", "wpa_supplicant -i wlan0 -c a -N -i wlan1 -c b"),
             (14, "wpa_supplicant", "wpa_supplicant -B -i wlan1 -C /run/goatfi/wpa")]      # ours: ignored
    cg = {11: "0::/system.slice/wpa_supplicant@wlan1.service\n", 12: "0::/user.slice/session-3.scope\n"}
    steps = plan_takeover_steps("wlan1", procs, {}, {}, ALL_TOOLS, cg)
    assert _cmds(steps) == ["rfkill unblock wifi", "systemctl stop iwd",
                            "systemctl stop wpa_supplicant@wlan1.service", "kill 12", "ip link set wlan1 up"]
    undo = {" ".join(s.cmd): s.undo for s in steps if s.cmd}
    assert undo["systemctl stop iwd"] == ["systemctl", "start", "iwd"]
    assert undo["systemctl stop wpa_supplicant@wlan1.service"] == ["systemctl", "start", "wpa_supplicant@wlan1.service"]
    assert undo["kill 12"] is None
    assert any("pid 13" in s.description and not s.cmd for s in steps)     # multi-iface: warned, untouched


def test_plan_iwd_not_on_iface_is_left_alone():
    steps = plan_takeover_steps("wlan1", [(10, "iwd", "/usr/libexec/iwd -i wlp2s0")], {}, {}, ALL_TOOLS)
    assert "systemctl stop iwd" not in _cmds(steps)
    assert any("left alone" in s.description for s in steps)


# ── take_over / release command sequence (subprocess mocked) ─────────────
class FakeRun:
    def __init__(self, fail=()):
        self.calls: list[str] = []
        self.fail = set(fail)

    async def __call__(self, cmd, timeout, **kw):
        line = " ".join(cmd)
        if line.endswith("route show default"):       # read-only default-route lookup
            return CmdResult(0, "", "")
        self.calls.append(line)
        if line in self.fail:
            return CmdResult(1, "", "Error: permission denied")
        return CmdResult(0, "", "")


def _plan():
    return [
        TakeoverStep("drop warning"),
        TakeoverStep("rf", ["rfkill", "unblock", "wifi"]),
        TakeoverStep("nm", ["nmcli", "dev", "set", "wlan1", "managed", "no"],
                     undo=["nmcli", "dev", "set", "wlan1", "managed", "yes"], undo_description="nm back"),
        TakeoverStep("iwd", ["systemctl", "stop", "iwd"], undo=["systemctl", "start", "iwd"],
                     undo_description="iwd back"),
        TakeoverStep("up", ["ip", "link", "set", "wlan1", "up"]),
    ]


@pytest.fixture
def fast_sleep(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(linux.asyncio, "sleep", lambda s, *a: real(0))


def test_take_over_then_release_undoes_everything_in_reverse(monkeypatch, fast_sleep):
    fake = FakeRun()
    monkeypatch.setattr(linux, "run_cmd", fake)
    monkeypatch.setattr(linux.atexit, "register", lambda f: None)
    b = LinuxBackend(Config())
    lines = asyncio.run(b.take_over("wlan1", plan=_plan()))
    assert b.iface == "wlan1" and b.cfg.iface == "wlan1"
    assert fake.calls == ["rfkill unblock wifi", "nmcli dev set wlan1 managed no",
                          "systemctl stop iwd", "ip link set wlan1 up"]
    assert lines[0].startswith("note:") and all(l.startswith("✓") for l in lines[1:])
    fake.calls.clear()
    asyncio.run(b.release())
    assert fake.calls == ["systemctl start iwd", "nmcli dev set wlan1 managed yes"]
    fake.calls.clear()
    assert asyncio.run(b.release()) == [] and fake.calls == []            # idempotent


def test_release_only_restores_what_succeeded(monkeypatch, fast_sleep):
    fake = FakeRun(fail={"nmcli dev set wlan1 managed no"})
    monkeypatch.setattr(linux, "run_cmd", fake)
    monkeypatch.setattr(linux.atexit, "register", lambda f: None)
    b = LinuxBackend(Config())
    lines = asyncio.run(b.take_over("wlan1", plan=_plan()))
    assert any(l.startswith("✗ nm") and "permission denied" in l for l in lines)
    fake.calls.clear()
    asyncio.run(b.release())
    assert fake.calls == ["systemctl start iwd"]


def test_release_sync_for_exit_handlers(monkeypatch, fast_sleep):
    monkeypatch.setattr(linux, "run_cmd", FakeRun())
    registered = []
    monkeypatch.setattr(linux.atexit, "register", registered.append)
    b = LinuxBackend(Config())
    asyncio.run(b.take_over("wlan1", plan=_plan()))
    assert registered == [b.release_sync]
    ran = []

    class P:
        returncode = 0
    monkeypatch.setattr(linux.subprocess, "run", lambda cmd, **kw: ran.append(" ".join(cmd)) or P())
    b.release_sync()
    b.release_sync()
    assert ran == ["systemctl start iwd", "nmcli dev set wlan1 managed yes"]
    assert asyncio.run(b.release()) == []


def test_plan_takeover_reads_system_state(monkeypatch):
    async def fake(cmd, timeout, **kw):
        line = " ".join(cmd)
        if line.startswith("nmcli -t"):
            return CmdResult(0, NMCLI, "")
        if line == "ip route show default":
            return CmdResult(0, "default via 192.168.1.1 dev wlp2s0 proto dhcp metric 600\n", "")
        return CmdResult(0, "", "")
    monkeypatch.setattr(linux, "run_cmd", fake)
    monkeypatch.setattr(linux, "_list_procs", lambda: [(1, "NetworkManager", "NetworkManager")])
    monkeypatch.setattr(linux.shutil, "which", lambda t: f"/usr/bin/{t}")
    steps = asyncio.run(LinuxBackend(Config()).plan_takeover("wlp2s0"))
    assert _cmds(steps) == ["rfkill unblock wifi", "nmcli dev set wlp2s0 managed no", "ip link set wlp2s0 up"]
    assert "drop" in steps[0].description


def test_list_interfaces_assembles_everything(monkeypatch):
    async def fake(cmd, timeout, **kw):
        line = " ".join(cmd)
        out = {"iw dev": IW_DEV, "iw phy phy0 info": IW_PHY, "iw phy phy1 info": IW_PHY_24,
               "nmcli -t -f DEVICE,STATE device": NMCLI,
               "ip route show default": "default via 192.168.1.1 dev wlp2s0 metric 600\n",
               "iw dev wlx00c0ca123456 link": "Not connected.\n"}.get(line, "")
        return CmdResult(0, out, "")
    monkeypatch.setattr(linux, "run_cmd", fake)
    monkeypatch.setattr(linux, "_list_procs", lambda: [(1, "NetworkManager", "NetworkManager")])
    monkeypatch.setattr(linux.shutil, "which", lambda t: None if t == "lspci" else f"/usr/bin/{t}")
    sysfs = {"wlx00c0ca123456": dict(driver="mt7921u", is_usb=True, chipset="ALFA AWUS036AXML", up=True,
                                     phy="phy1", mac="00:c0:ca:12:34:56", pci_slot=""),
             "wlp2s0": dict(driver="iwlwifi", is_usb=False, chipset="", up=True, phy="phy0",
                            mac="f4:26:79:3a:10:01", pci_slot="0000:02:00.0")}
    monkeypatch.setattr(linux, "sysfs_iface_info", lambda n: sysfs[n])
    got = {w.name: w for w in asyncio.run(LinuxBackend(Config()).list_interfaces())}
    usb, internal = got["wlx00c0ca123456"], got["wlp2s0"]
    assert (usb.is_usb, usb.driver, usb.bands, usb.supports_sae, usb.supports_6ghz) == \
        (True, "mt7921u", ["2.4"], False, False)
    assert usb.managed_by == "NetworkManager" and usb.connected_ssid is None and not usb.default_route
    assert (internal.bands, internal.supports_sae, internal.supports_6ghz) == (["2.4", "5", "6"], True, True)
    assert internal.connected_ssid == "HomeWiFi" and internal.default_route


# ── mock backend + headless prompt ───────────────────────────────────────
def test_mock_interfaces_and_takeover_log():
    b = MockBackend(Config(), seed=1)
    ifs = asyncio.run(b.list_interfaces())
    assert [w.name for w in ifs] == ["wlp2s0", "wlx00c0ca123456", "wlan1"]
    assert ifs[0].default_route and ifs[0].managed_by == "NetworkManager" and ifs[0].connected_ssid == "HomeWiFi"
    assert ifs[1].is_usb and ifs[1].supports_sae and "6" in ifs[1].bands
    assert not ifs[2].up
    asyncio.run(b.take_over("wlx00c0ca123456"))
    assert b.iface == "wlx00c0ca123456"
    asyncio.run(b.release())
    assert b.takeover_log == ["rfkill unblock wifi", "nmcli dev set wlx00c0ca123456 managed no",
                              "ip link set wlx00c0ca123456 up", "nmcli dev set wlx00c0ca123456 managed yes"]


def test_prompt_iface_headless():
    from rich.console import Console

    from goatfi.tui.ifaces import preferred_index, prompt_iface
    ifs = asyncio.run(MockBackend(Config()).list_interfaces())
    assert ifs[preferred_index(ifs)].name == "wlx00c0ca123456"       # USB, not the internet one
    con = Console(file=open(os.devnull, "w"))
    answers = iter(["9", "x", "3"])
    assert prompt_iface(ifs, con, ask=lambda q, default=None: next(answers)).name == "wlan1"
    assert prompt_iface(ifs, con, ask=lambda q, default=None: default).name == "wlx00c0ca123456"
    assert prompt_iface(ifs, con, ask=lambda q, default=None: "wlp2s0").name == "wlp2s0"
    assert prompt_iface([], con) is None


# ── Textual pilot ─────────────────────────────────────────────────────────
async def _wait(cond, pilot, timeout=60.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        await pilot.pause(0.05)


async def test_pilot_iface_step_then_wizard_then_run(tmp_path):
    from textual.widgets import DataTable, Static

    from goatfi.tui.app import GoatFiApp
    from goatfi.tui.ifaces import IfaceScreen, TakeoverConfirmScreen
    from goatfi.tui.wizard import WizardScreen

    cfg = Config()
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=1)
    app = GoatFiApp(cfg, backend, mock=True, wizard=True, pick_iface=True,
                    wizard_save_path=str(tmp_path / "goatfi.yaml"))
    async with app.run_test(size=(170, 46)) as pilot:
        await _wait(lambda: isinstance(app.screen, IfaceScreen), pilot)
        scr = app.screen
        await _wait(lambda: bool(scr.ifaces) and not scr.loading_ifaces, pilot)
        table = scr.query_one("#if-table", DataTable)
        assert table.row_count == 3
        assert scr._current().name == "wlx00c0ca123456"         # USB adapter preselected
        await pilot.press("s")                                   # main-screen keys inert here
        assert not app.scanning
        await pilot.press("enter")
        await _wait(lambda: isinstance(app.screen, TakeoverConfirmScreen), pilot)
        assert backend.takeover_log == []                        # nothing done before confirming
        await pilot.press("y")
        await _wait(lambda: isinstance(app.screen, WizardScreen), pilot)
        assert backend.iface == cfg.iface == "wlx00c0ca123456"
        assert backend.takeover_log == ["rfkill unblock wifi", "nmcli dev set wlx00c0ca123456 managed no",
                                        "ip link set wlx00c0ca123456 up"]
        wiz = app.screen
        await _wait(lambda: bool(wiz.summaries) and not wiz.scanning, pilot)
        await pilot.press("enter")                               # first SSID
        await _wait(lambda: wiz.step == 1, pilot)
        await pilot.press("enter")                               # all vendors
        await _wait(lambda: wiz.step == 2, pilot)
        await pilot.pause(0.1)
        await pilot.press(*"correct-horse-battery", "enter", "enter")
        await _wait(lambda: wiz.step == 3, pilot)
        await pilot.press("enter")                               # Start (a walk session)
        await _wait(lambda: app.running, pilot, timeout=10)
        await _wait(lambda: bool(app.results), pilot, timeout=120)
        await pilot.press("x")                                   # walks only end on x
        await _wait(lambda: not app.running, pilot, timeout=60)
        assert app.results
        top = app.query_one("#topbar", Static)
        assert "wlx00c0ca123456" in str(top.render())
        assert backend.release_calls == 0
        await pilot.press("q")
    assert backend.release_calls >= 1
    assert backend.takeover_log[-1] == "nmcli dev set wlx00c0ca123456 managed yes"


async def test_pilot_quit_on_iface_screen_touches_nothing(tmp_path):
    from goatfi.tui.app import GoatFiApp
    from goatfi.tui.ifaces import IfaceScreen

    cfg = Config()
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=1)
    closed = []

    async def fake_close():
        closed.append(True)
    backend.close = fake_close
    app = GoatFiApp(cfg, backend, mock=True, wizard=True, pick_iface=True)
    async with app.run_test(size=(170, 46)) as pilot:
        await _wait(lambda: isinstance(app.screen, IfaceScreen), pilot)
        await _wait(lambda: bool(app.screen.ifaces), pilot)
        await pilot.press("q")
        await _wait(lambda: app.closed, pilot)
    assert closed == []                       # never flushed an interface we didn't take
    assert backend.takeover_log == []
    assert backend.release_calls == 1


async def test_pilot_cli_iface_skips_picker_but_takes_over(tmp_path):
    from goatfi.tui.app import GoatFiApp
    from goatfi.tui.ifaces import IfaceScreen
    from goatfi.tui.wizard import WizardScreen

    cfg = Config(iface="wlp2s0")
    cfg.output_dir = str(tmp_path)
    backend = MockBackend(cfg, seed=1)
    app = GoatFiApp(cfg, backend, mock=True, wizard=True, pick_iface=False)
    async with app.run_test(size=(170, 46)) as pilot:
        await _wait(lambda: isinstance(app.screen, WizardScreen), pilot)
        assert not any(isinstance(s, IfaceScreen) for s in app.screen_stack)
        assert "nmcli dev set wlp2s0 managed no" in backend.takeover_log
        await app.run_action("quit_app")          # q on the wizard screen
        await _wait(lambda: app.closed, pilot)
    assert backend.takeover_log[-1] == "nmcli dev set wlp2s0 managed yes"
