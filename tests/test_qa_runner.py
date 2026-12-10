"""Regression tests for QA runner findings (runner-01/02/04/08/10/11)."""
import asyncio
import csv
import os
import stat
from datetime import datetime, timezone

import pytest

from goatfi.backend.base import Backend, Lease, ProbeOutcome
from goatfi.config import Config, Timeouts
from goatfi.export import SessionExporter
from goatfi.models import (
    STEP_ORDER, APTestResult, Band, Credential, ScanResult, Security, StepId, StepResult, StepStatus, Verdict,
)
from goatfi.runner import RunFinished, TestRunner

OK = ProbeOutcome(True, "ok")


class Fake(Backend):
    def __init__(self, **over):
        self.calls = []
        self.over = over
        self.lease = Lease("10.0.0.5", 24, "10.0.0.1", ["9.9.9.9"])

    def _r(self, key, default=OK):
        self.calls.append(key)
        v = self.over.get(key, default)
        if callable(v):
            v = v()
        return v

    async def preflight(self):
        return []

    async def scan(self):
        return []

    async def associate(self, target, cred, timeout_s):
        return self._r("assoc")

    async def dhcp(self, timeout_s):
        o = self._r("dhcp")
        return o, self.over.get("lease", self.lease)

    async def arping(self, ip, count, timeout_s):
        return self._r("arp")

    async def ping(self, ip, count, timeout_s, **kw):
        return self._r("ping:" + ip)

    async def dns_query(self, name, server, timeout_s):
        return self._r("dns:" + server)

    async def portal_probe(self, timeout_s):
        return self._r("portal")

    async def http_get(self, url, timeout_s):
        return self._r("http")

    async def teardown(self):
        pass

    async def client_mac(self):
        return "aa:bb:cc:dd:ee:ff"


def cfg(**kw):
    c = Config(networks=[Credential("Net", "pskpskpsk")], retries=0,
               timeouts=Timeouts(assoc_s=2, dhcp_s=2, arp_s=1, ping_s=1, dns_s=1, portal_s=1))
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def target(n=1):
    return ScanResult(bssid=f"aa:bb:cc:00:00:0{n}", ssid="Net", freq_mhz=5180, channel=36, band=Band.GHZ_5,
                      signal_dbm=-50.0, security=Security.WPA2_PSK)


def go(be, c, targets=None, runner_hook=None):
    evs = []
    r = TestRunner(be, c, evs.append)
    if runner_hook:
        runner_hook(r)
    res = asyncio.run(r.run(targets or [target()]))
    return res, evs, r


def test_runner01_dhcp_ok_without_lease_is_fail_not_crash():
    be = Fake(lease=None)
    res, evs, _ = go(be, cfg(), [target(1), target(2)])
    assert len(res) == 2                       # survey continued
    assert res[0].verdict == Verdict.BAD
    assert res[0].steps[StepId.DHCP].status == StepStatus.FAIL
    assert any(isinstance(e, RunFinished) for e in evs)


def test_runner01_unexpected_exception_in_target_does_not_kill_run():
    be = Fake()
    n = {"i": 0}

    def hook(r):
        orig = r._set

        def boom(res, s, status, detail, ms, attempts):
            if s.step == StepId.SCAN and n["i"] == 0:
                n["i"] += 1
                raise RuntimeError("kaboom")
            return orig(res, s, status, detail, ms, attempts)
        r._set = boom
    res, evs, _ = go(be, cfg(), [target(1), target(2)], hook)
    assert len(res) == 2
    assert res[0].verdict == Verdict.BAD and "kaboom" in (res[0].failure_reason or "")
    assert any(isinstance(e, RunFinished) for e in evs)


def test_runner02_both_dns_failed_with_warn_config_skips_http():
    be = Fake(**{"dns:9.9.9.9": ProbeOutcome(False, "timeout"), "dns:1.1.1.1": ProbeOutcome(False, "timeout")})
    res, _, _ = go(be, cfg(dhcp_dns_fail_is_warn=True))
    r = res[0]
    assert r.steps[StepId.HTTP].status == StepStatus.SKIP
    assert r.steps[StepId.PORTAL].status == StepStatus.PASS     # the portal check runs before DNS now
    assert "http" not in be.calls


def test_runner02_dhcp_dns_ok_dns_fail_still_runs_http():
    be = Fake(**{"dns:1.1.1.1": ProbeOutcome(False, "timeout")})
    go(be, cfg(dhcp_dns_fail_is_warn=True))
    assert "http" in be.calls


def test_runner04_skip_after_fail_keeps_bad():
    be = Fake(**{"dns:9.9.9.9": ProbeOutcome(False, "timeout")})

    def hook(r):
        be.over["http"] = lambda: (r.skip_current(), OK)[1]
        # the skip interrupts the HTTP step itself (the last step)
    res, _, _ = go(be, cfg(), runner_hook=hook)
    r = res[0]
    assert r.steps[StepId.DNS_DHCP].status == StepStatus.FAIL
    assert r.verdict == Verdict.BAD
    assert "DNS (DHCP)" in (r.failure_reason or "")


def test_runner04_skip_without_fail_stays_skipped():
    be = Fake()

    def hook(r):
        be.over["http"] = lambda: (r.skip_current(), OK)[1]
    res, _, _ = go(be, cfg(), runner_hook=hook)
    assert res[0].verdict == Verdict.SKIPPED


def test_runner08_errored_ping_retried_even_with_retries_zero():
    seq = iter([ProbeOutcome(False, "error: x", error=True), OK])
    be = Fake(**{"ping:10.0.0.1": lambda: next(seq)})
    res, _, _ = go(be, cfg(retries=0))
    assert be.calls.count("ping:10.0.0.1") == 2
    assert res[0].steps[StepId.PING_GW].status == StepStatus.PASS


def test_runner08_lost_packets_not_retried():
    be = Fake(**{"ping:10.0.0.1": ProbeOutcome(False, "100% loss")})
    go(be, cfg(retries=3))
    assert be.calls.count("ping:10.0.0.1") == 1


# ---------------------------------------------------------------- export
def _res(**kw):
    t = ScanResult(bssid="f8:4f:57:11:3c:50", ssid="Net", freq_mhz=5180, channel=36, band=Band.GHZ_5,
                   signal_dbm=-51.0, security=Security.WPA2_PSK, vendor=kw.get("vendor", "Cisco"),
                   ap_name=kw.get("ap_name", "AP"))
    r = APTestResult(target=t, location="Hall", verdict=Verdict.GOOD, finished=datetime.now(timezone.utc))
    r.steps = {s: StepResult(s, StepStatus.PASS, "ok", 1.0, 1) for s in STEP_ORDER}
    return r


def test_runner11_csv_formula_prefix_jsonl_raw(tmp_path):
    import json
    evil = '=HYPERLINK("http://x")'
    with SessionExporter(tmp_path, session_name="s") as ex:
        ex.write(_res(ap_name=evil, vendor="@SUM(1)"))
    row = next(csv.DictReader((tmp_path / "s.csv").open()))
    assert row["ap_name"] == "'" + evil and row["vendor"] == "'@SUM(1)"
    j = json.loads((tmp_path / "s.jsonl").read_text().splitlines()[0])
    assert j["ap_name"] == evil


def test_runner10_files_private_mode(tmp_path):
    out = tmp_path / "o"
    with SessionExporter(out, session_name="s") as ex:
        ex.write(_res())
    for p in (out / "s.csv", out / "s.jsonl"):
        assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_runner10_chowns_to_sudo_user(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda p, u, g: calls.append((str(p), u, g)))
    monkeypatch.setenv("SUDO_UID", "1000")
    monkeypatch.setenv("SUDO_GID", "1001")
    with SessionExporter(tmp_path / "o", session_name="s"):
        pass
    paths = {os.path.basename(c[0]) for c in calls}
    assert {"o", "s.csv", "s.jsonl"} <= paths and all(c[1:] == (1000, 1001) for c in calls)


def test_oracle03_good_star_has_warn_reason():
    be = Fake(**{"ping:10.0.0.1": ProbeOutcome(False, "0/2 replies")})
    res, _, _ = go(be, cfg(gateway_ping_fail_is_warn=True))
    r = res[0]
    assert r.verdict == Verdict.WARN
    assert "0/2 replies" in (r.failure_reason or "")


def test_oracle03_good_has_no_reason():
    res, _, _ = go(Fake(), cfg())
    assert res[0].verdict == Verdict.GOOD and not res[0].failure_reason
