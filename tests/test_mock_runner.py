import asyncio
import os

import pytest

os.environ["GOATFI_MOCK_FAST"] = "1"

from goatfi.backend import mock as M  # noqa: E402
from goatfi.backend.mock import MockBackend  # noqa: E402
from goatfi.config import Config, Timeouts  # noqa: E402
from goatfi.models import Band, Credential, Security, StepId, StepStatus, Verdict  # noqa: E402
from goatfi.runner import (  # noqa: E402
    LogLine, RunFinished, StepUpdate, TargetFinished, TargetStarted, TestRunner,
)


def make_cfg(**kw) -> Config:
    cfg = Config(networks=[Credential("ConfCenter", "correct-horse-battery")], retries=0,
                 timeouts=Timeouts(assoc_s=4, dhcp_s=4, arp_s=2, ping_s=2, dns_s=2, portal_s=2))
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def one_per_ap(scan, band=Band.GHZ_5, ssid="ConfCenter"):
    seen, out = set(), []
    for r in scan:
        if r.ssid == ssid and r.band == band and r.base_mac not in seen:
            seen.add(r.base_mac)
            out.append(r)
    return out


def run(coro):
    return asyncio.run(coro)


def test_venue_shape():
    be = MockBackend(make_cfg(), seed=1)
    scan = run(be.scan())
    vendors = {r.vendor for r in scan}
    assert {"Cisco", "Aruba", "Ubiquiti", "Ruckus"} <= vendors
    assert any("Meraki" in (v or "") for v in vendors)
    assert any("Mist" in (v or "") or "Juniper" in (v or "") for v in vendors)
    main = [r for r in scan if r.ssid == "ConfCenter"]
    assert {r.band for r in main} == {Band.GHZ_2_4, Band.GHZ_5, Band.GHZ_6}
    assert len({r.base_mac for r in main}) == 14
    assert any(r.security == Security.ENTERPRISE for r in scan)
    assert any(r.ssid == "HotelLobby-Guest" for r in scan)
    assert any((r.ap_name or "").startswith("HALL-A-AP01") for r in scan)
    # Meraki BSSIDs are locally administered
    meraki = [r for r in main if "Meraki" in (r.vendor or "")]
    assert meraki and all(int(r.bssid[:2], 16) & 0x02 for r in meraki)
    # signals jitter between scans
    scan2 = run(be.scan())
    a = {r.bssid: r.signal_dbm for r in scan}
    assert any(a[r.bssid] != r.signal_dbm for r in scan2)


EXPECT = {
    M.OK: (Verdict.GOOD, None),
    M.WRONG_KEY: (Verdict.BAD, "Assoc/PSK: WRONG_KEY"),
    M.ASSOC_REJECT: (Verdict.BAD, "Assoc/PSK: ASSOC_REJECT(17)"),
    M.DHCP_TIMEOUT: (Verdict.BAD, "DHCP: timeout"),
    M.ARP_FAIL: (Verdict.BAD, "ARP GW:"),
    M.GW_ICMP_DROP: (Verdict.WARN, "Ping GW:"),
    M.NO_INTERNET: (Verdict.BAD, "Ping 8.8.8.8:"),
    M.DNS_FAIL: (Verdict.BAD, "DNS (DHCP):"),
    M.CAPTIVE_PORTAL: (Verdict.WARN, "Portal: captive portal at portal.confcenter.example: asks for an email"),
}


def test_seeded_verdicts():
    cfg = make_cfg()
    be = MockBackend(cfg, seed=7)
    events = []
    scan = run(be.scan())
    targets = one_per_ap(scan)
    assert len(targets) == 14
    results = run(TestRunner(be, cfg, events.append).run(targets, last_scan=scan))
    assert len(results) == 14
    seen_modes = set()
    for r in results:
        mode = be.failure_for(r.target.bssid)
        seen_modes.add(mode)
        verdict, reason = EXPECT[mode]
        assert r.verdict == verdict, (mode, r.verdict, r.failure_reason)
        if reason:
            assert r.failure_reason and r.failure_reason.startswith(reason), (mode, r.failure_reason)
        else:
            assert r.failure_reason is None
        assert r.finished is not None
        assert all(s.status not in (StepStatus.PENDING, StepStatus.RUNNING) for s in r.steps.values())
        if mode == M.GW_ICMP_DROP:
            assert r.steps[StepId.ARP_GW].status == StepStatus.PASS
            assert r.steps[StepId.PING_GW].status == StepStatus.WARN
            assert r.steps[StepId.PING_INET].status == StepStatus.PASS
        if mode == M.DNS_FAIL:
            # venue DNS broken must not hide that 1.1.1.1 and HTTP work
            assert r.steps[StepId.DNS_DHCP].status == StepStatus.FAIL
            assert r.steps[StepId.DNS].status == StepStatus.PASS
            assert r.steps[StepId.HTTP].status == StepStatus.PASS
        if mode == M.CAPTIVE_PORTAL:
            # a login portal can't be clicked through: the internet checks are skipped, not failed
            assert r.steps[StepId.PORTAL].status == StepStatus.WARN
            assert "captive portal" in r.steps[StepId.PORTAL].detail
            for sid in (StepId.PING_INET, StepId.DNS_DHCP, StepId.DNS, StepId.HTTP):
                assert (r.steps[sid].status, r.steps[sid].detail) == (StepStatus.SKIP, "behind captive portal")
        if mode == M.WRONG_KEY:
            assert r.steps[StepId.DHCP].status == StepStatus.SKIP
        if mode == M.OK:
            assert r.ip and r.gateway and r.dns_servers and r.client_mac
            assert r.steps[StepId.DNS_DHCP].status == StepStatus.PASS
            assert r.steps[StepId.HTTP].status == StepStatus.PASS
            assert r.mode == "survey"
    assert seen_modes == set(EXPECT)

    # event contract
    assert isinstance(events[-1], RunFinished) and events[-1].cancelled is False
    assert isinstance(events[0], (TargetStarted, LogLine))
    started = [e for e in events if isinstance(e, TargetStarted)]
    assert [e.index for e in started] == list(range(14)) and started[0].total == 14
    assert len([e for e in events if isinstance(e, TargetFinished)]) == 14
    running = [e for e in events if isinstance(e, StepUpdate) and e.step.status == StepStatus.RUNNING]
    assert running and running[0].step.step == StepId.ASSOC


def test_skips_enterprise_and_unknown_ssid():
    cfg = make_cfg()
    be = MockBackend(cfg, seed=3)
    calls = []
    orig = be.associate

    async def spy(*a, **k):
        calls.append(a)
        return await orig(*a, **k)
    be.associate = spy
    scan = run(be.scan())
    ent = next(r for r in scan if r.security == Security.ENTERPRISE)
    other = next(r for r in scan if r.ssid == "HotelLobby-Guest")
    results = run(TestRunner(be, cfg, lambda e: None).run([ent, other]))
    assert [r.verdict for r in results] == [Verdict.SKIPPED, Verdict.SKIPPED]
    assert "802.1X" in results[0].failure_reason
    assert "no credential" in results[1].failure_reason
    assert calls == []


def test_location_and_toggles_and_teardown():
    cfg = make_cfg(test_portal=False, test_dhcp_dns=False, location="Hall A")
    be = MockBackend(cfg, seed=5)
    teardowns = []
    orig = be.teardown

    async def td():
        teardowns.append(1)
        await orig()
    be.teardown = td
    scan = run(be.scan())
    good = [r for r in one_per_ap(scan) if be.failure_for(r.bssid) == M.OK][:2]
    wrong = [r for r in one_per_ap(scan) if be.failure_for(r.bssid) == M.WRONG_KEY]
    results = run(TestRunner(be, cfg, lambda e: None).run(good + wrong))
    assert results[0].location == "Hall A"
    assert results[0].steps[StepId.PORTAL].status == StepStatus.SKIP
    assert results[0].steps[StepId.DNS_DHCP].status == StepStatus.SKIP
    assert results[0].verdict == Verdict.GOOD
    assert len(teardowns) == 3


def test_retries_counted():
    cfg = make_cfg(retries=2)
    be = MockBackend(cfg, seed=5)
    scan = run(be.scan())
    t = [r for r in one_per_ap(scan) if be.failure_for(r.bssid) == M.NO_INTERNET]
    res = run(TestRunner(be, cfg, lambda e: None).run(t))[0]
    # lost pings are an answer: cfg.retries never multiplies ping time
    assert res.steps[StepId.PING_INET].attempts == 1
    assert res.verdict == Verdict.BAD
    # DHCP timeouts are still retried per cfg.retries
    t = [r for r in one_per_ap(scan) if be.failure_for(r.bssid) == M.DHCP_TIMEOUT]
    cfg.timeouts.dhcp_s = 0.2
    res = run(TestRunner(be, cfg, lambda e: None).run(t))[0]
    assert res.steps[StepId.DHCP].attempts == 3
    # wrong key is not retried
    t = [r for r in one_per_ap(scan) if be.failure_for(r.bssid) == M.WRONG_KEY]
    res = run(TestRunner(be, cfg, lambda e: None).run(t))[0]
    assert res.steps[StepId.ASSOC].attempts == 1


def test_skip_current_mid_step():
    cfg = make_cfg()
    cfg.timeouts.dhcp_s = 200      # DHCP timeout AP would hang ~10s in fast mode
    be = MockBackend(cfg, seed=5)

    async def go():
        scan = await be.scan()
        tlist = one_per_ap(scan)
        slow = [r for r in tlist if be.failure_for(r.bssid) == M.DHCP_TIMEOUT]
        good = [r for r in tlist if be.failure_for(r.bssid) == M.OK][:1]
        runner = None

        def on(ev):
            if isinstance(ev, StepUpdate) and ev.step.step == StepId.DHCP and ev.step.status == StepStatus.RUNNING \
                    and ev.result.target.bssid == slow[0].bssid:
                asyncio.get_running_loop().call_later(0.05, runner.skip_current)
        runner = TestRunner(be, cfg, on)
        return await asyncio.wait_for(runner.run(slow + good), 8)
    results = run(go())
    assert results[0].verdict == Verdict.SKIPPED
    assert results[0].steps[StepId.DHCP].status == StepStatus.SKIP
    assert results[0].steps[StepId.ASSOC].status == StepStatus.PASS
    assert results[1].verdict == Verdict.GOOD


def test_cancel_mid_step():
    cfg = make_cfg()
    cfg.timeouts.dhcp_s = 200
    be = MockBackend(cfg, seed=5)
    events = []

    async def go():
        scan = await be.scan()
        tlist = one_per_ap(scan)
        slow = [r for r in tlist if be.failure_for(r.bssid) == M.DHCP_TIMEOUT]
        good = [r for r in tlist if be.failure_for(r.bssid) == M.OK][:2]
        runner = None

        def on(ev):
            events.append(ev)
            if isinstance(ev, StepUpdate) and ev.step.step == StepId.DHCP and ev.step.status == StepStatus.RUNNING:
                asyncio.get_running_loop().call_later(0.05, runner.cancel)
        runner = TestRunner(be, cfg, on)
        return await asyncio.wait_for(runner.run(slow + good), 8)
    results = run(go())
    assert len(results) == 1 and results[0].verdict == Verdict.SKIPPED
    assert results[0].failure_reason == "Cancelled"
    assert isinstance(events[-1], RunFinished) and events[-1].cancelled


def test_broken_event_handler_does_not_kill_run():
    cfg = make_cfg()
    be = MockBackend(cfg, seed=5)
    scan = run(be.scan())
    t = [r for r in one_per_ap(scan) if be.failure_for(r.bssid) == M.OK][:1]

    def bad(ev):
        raise RuntimeError("ui exploded")
    res = run(TestRunner(be, cfg, bad).run(t))
    assert res[0].verdict == Verdict.GOOD


def test_backend_exception_becomes_fail():
    cfg = make_cfg()
    be = MockBackend(cfg, seed=5)
    scan = run(be.scan())
    t = [r for r in one_per_ap(scan) if be.failure_for(r.bssid) == M.OK][:1]

    async def boom(*a, **k):
        raise OSError("radio on fire")
    be.dhcp = boom
    res = run(TestRunner(be, cfg, lambda e: None).run(t))[0]
    assert res.verdict == Verdict.BAD
    assert "radio on fire" in res.failure_reason


def test_not_visible_fails_scan_step():
    cfg = make_cfg()
    be = MockBackend(cfg, seed=5)
    scan = run(be.scan())
    t = one_per_ap(scan)[:1]
    res = run(TestRunner(be, cfg, lambda e: None).run(t, last_scan=[]))[0]
    assert res.verdict == Verdict.BAD
    assert res.failure_reason.startswith("Visible:")


@pytest.mark.parametrize("band", [Band.GHZ_2_4, Band.GHZ_6])
def test_other_bands_run(band):
    cfg = make_cfg()
    be = MockBackend(cfg, seed=11)
    scan = run(be.scan())
    t = [r for r in one_per_ap(scan, band=band) if be.failure_for(r.bssid) == M.OK][:1]
    assert t
    res = run(TestRunner(be, cfg, lambda e: None).run(t))[0]
    assert res.verdict == Verdict.GOOD


# ---------------------------------------------------------------- v2: fast pings, DNS order, HTTP, walk mode

def _targets(be, scan, mode, n=1):
    return [r for r in one_per_ap(scan) if be.failure_for(r.bssid) == mode][:n]


def test_ping_fast_fail_timing(monkeypatch):
    """0/2 replies -> FAIL after ~(count-1)*interval + wait (1.5 s real), never 10 s, no retries."""
    monkeypatch.delenv("GOATFI_MOCK_FAST", raising=False)   # real mock timing for the ping step
    cfg = make_cfg(retries=3, timeouts=Timeouts(assoc_s=4, dhcp_s=4, arp_s=2, ping_s=3, dns_s=2, portal_s=2))
    be = MockBackend(cfg, seed=5)
    import goatfi.backend.mock as mm
    calls = []
    orig = be.ping

    async def spy(ip, count, timeout_s, **kw):
        calls.append((count, timeout_s, kw))
        return await orig(ip, count, timeout_s, **kw)
    be.ping = spy
    be._assoc = next(x for x in be._radios if x[1].mode == mm.NO_INTERNET)
    from goatfi.backend.base import Lease
    be._lease = Lease("10.20.0.5", 22, "10.20.0.1", ["10.20.0.53"])
    runner = TestRunner(be, cfg, lambda e: None)
    from goatfi.models import APTestResult, StepResult, STEP_ORDER
    res = APTestResult(target=be._assoc[0])
    res.steps = {s: StepResult(s) for s in STEP_ORDER}
    import time as _t
    t0 = _t.monotonic()
    out = run(runner._step(res, StepId.PING_INET, lambda: runner._ping("8.8.8.8"),
                           **runner._quick_retry()))
    el = _t.monotonic() - t0
    assert not out.ok and res.steps[StepId.PING_INET].status == StepStatus.FAIL
    assert res.steps[StepId.PING_INET].attempts == 1
    assert 1.2 < el < 2.6, el
    assert calls == [(2, 2.5, {"interval_s": 0.5, "wait_s": 1.0})]
    assert runner.ping_deadline() == 2.5


def test_ping_partial_loss_warns_and_errors_retry_once():
    cfg = make_cfg(retries=5)
    be = MockBackend(cfg, seed=5)
    scan = run(be.scan())
    t = _targets(be, scan, M.OK)
    from goatfi.backend.base import ProbeOutcome
    n = {"inet": 0}

    async def ping(ip, count, timeout_s, **kw):
        if ip == cfg.internet_ping_target:
            n["inet"] += 1
            return ProbeOutcome(False, "connect: Network is unreachable", error=True)
        return ProbeOutcome(True, "1/2 avg 3.0ms (50% loss)", warn=True, rtt_ms=3.0)
    be.ping = ping
    res = run(TestRunner(be, cfg, lambda e: None).run(t))[0]
    assert res.steps[StepId.PING_GW].status == StepStatus.WARN
    assert n["inet"] == 2 and res.steps[StepId.PING_INET].attempts == 2   # one quick retry, not 6
    assert res.verdict == Verdict.BAD


def test_dns_dhcp_runs_first_and_does_not_skip_dns_http():
    cfg = make_cfg()
    be = MockBackend(cfg, seed=5)
    scan = run(be.scan())
    order = []
    orig_dns, orig_http = be.dns_query, be.http_get

    async def dns(name, server, timeout_s):
        order.append(("dns", server))
        if server != cfg.dns_server:
            from goatfi.backend.base import ProbeOutcome
            return ProbeOutcome(False, f"@{server}: timeout")
        return await orig_dns(name, server, timeout_s)

    async def http(url, timeout_s):
        order.append(("http", url))
        return await orig_http(url, timeout_s)
    be.dns_query, be.http_get = dns, http
    res = run(TestRunner(be, cfg, lambda e: None).run(_targets(be, scan, M.OK)))[0]
    assert order[0][0] == "dns" and order[0][1] != cfg.dns_server      # DHCP DNS first
    assert order[1] == ("dns", cfg.dns_server)
    assert order[2] == ("http", cfg.http_url)
    assert res.steps[StepId.DNS_DHCP].status == StepStatus.FAIL
    assert res.steps[StepId.DNS].status == StepStatus.PASS
    assert res.steps[StepId.HTTP].status == StepStatus.PASS
    assert res.verdict == Verdict.BAD and res.failure_reason.startswith("DNS (DHCP):")

    # configurable to WARN
    cfg.dhcp_dns_fail_is_warn = True
    res = run(TestRunner(be, cfg, lambda e: None).run(_targets(be, scan, M.OK)))[0]
    assert res.steps[StepId.DNS_DHCP].status == StepStatus.WARN
    assert res.verdict == Verdict.WARN


def test_no_dns_from_dhcp_fails():
    cfg = make_cfg()
    be = MockBackend(cfg, seed=5)
    scan = run(be.scan())
    orig = be.dhcp

    async def dhcp(timeout_s):
        o, lease = await orig(timeout_s)
        if lease:
            lease.dns_servers = []
        return o, lease
    be.dhcp = dhcp
    res = run(TestRunner(be, cfg, lambda e: None).run(_targets(be, scan, M.OK)))[0]
    assert res.steps[StepId.DNS_DHCP].status == StepStatus.FAIL
    assert res.steps[StepId.DNS_DHCP].detail == "no DNS from DHCP"
    assert res.steps[StepId.DNS].status == StepStatus.PASS
    assert res.steps[StepId.HTTP].status == StepStatus.PASS


def test_all_dns_broken_skips_http():
    cfg = make_cfg()
    be = MockBackend(cfg, seed=5)
    scan = run(be.scan())
    from goatfi.backend.base import ProbeOutcome

    async def dns(name, server, timeout_s):
        return ProbeOutcome(False, f"@{server}: timeout")
    be.dns_query = dns
    res = run(TestRunner(be, cfg, lambda e: None).run(_targets(be, scan, M.OK)))[0]
    assert res.steps[StepId.DNS].status == StepStatus.FAIL
    assert res.steps[StepId.HTTP].status == StepStatus.SKIP
    assert res.steps[StepId.PORTAL].status == StepStatus.PASS     # runs before DNS now


def test_http_toggle_and_default_backend_impl():
    cfg = make_cfg(test_http=False)
    be = MockBackend(cfg, seed=5)
    scan = run(be.scan())
    res = run(TestRunner(be, cfg, lambda e: None).run(_targets(be, scan, M.OK)))[0]
    assert res.steps[StepId.HTTP].status == StepStatus.SKIP and res.verdict == Verdict.GOOD
    from goatfi.backend.base import Backend
    out = run(Backend.http_get(be, "http://x/", 1))
    assert not out.ok and out.error


def test_growing_list_and_between_targets():
    cfg = make_cfg(mode="nearest")
    be = MockBackend(cfg, seed=5)
    scan = run(be.scan())
    goods = _targets(be, scan, M.OK, n=4)
    targets = goods[:1]
    calls = []
    events = []

    async def between(done):
        calls.append((done, len(targets)))
        if done < 3:
            targets.append(goods[done])      # TUI appends after its rescan
    runner = TestRunner(be, cfg, events.append)
    results = run(runner.run(targets, last_scan=scan, between_targets=between))
    assert len(results) == 3
    assert calls == [(1, 1), (2, 2), (3, 3)]
    started = [e for e in events if isinstance(e, TargetStarted)]
    assert [(e.index, e.total) for e in started] == [(0, 1), (1, 2), (2, 3)]
    assert all(r.mode == "nearest" for r in results)


def test_between_targets_errors_logged_and_cancel_stops():
    cfg = make_cfg()
    be = MockBackend(cfg, seed=5)
    scan = run(be.scan())
    goods = _targets(be, scan, M.OK, n=3)
    events = []
    runner = TestRunner(be, cfg, events.append)

    async def between(done):
        if done == 1:
            raise RuntimeError("rescan broke")
        runner.cancel()
    results = run(runner.run(list(goods), between_targets=between))
    assert len(results) == 2
    assert any(isinstance(e, LogLine) and "rescan broke" in e.message for e in events)
    assert events[-1].cancelled


def test_update_visible_used_for_scan_step():
    cfg = make_cfg()
    be = MockBackend(cfg, seed=5)
    scan = run(be.scan())
    goods = _targets(be, scan, M.OK, n=2)
    targets = [goods[0]]
    runner = TestRunner(be, cfg, lambda e: None)

    async def between(done):
        if done == 1:
            runner.update_visible([goods[0]])     # rescan no longer sees goods[1]
            targets.append(goods[1])
    results = run(runner.run(targets, last_scan=scan, between_targets=between))
    assert results[0].verdict == Verdict.GOOD
    assert results[1].failure_reason.startswith("Visible:")
