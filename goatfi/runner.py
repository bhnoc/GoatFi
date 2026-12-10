"""TestRunner: walks the target list and runs STEP_ORDER against each BSSID.

Emits RunnerEvents through a plain callback (the TUI marshals them onto its own loop).
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional

from goatfi.backend.base import Backend, Lease, ProbeOutcome
from goatfi.config import Config
from goatfi.portal import check_portal
from goatfi.models import (
    STEP_LABELS, STEP_ORDER, APTestResult, ScanResult, Security, StepId, StepResult, StepStatus,
    Verdict,
)


class RunnerEvent:
    pass


@dataclass
class TargetStarted(RunnerEvent):
    result: APTestResult
    index: int
    total: int


@dataclass
class StepUpdate(RunnerEvent):
    result: APTestResult
    step: StepResult        # snapshot at emit time; result.steps holds the live object


@dataclass
class TargetFinished(RunnerEvent):
    result: APTestResult


@dataclass
class RunFinished(RunnerEvent):
    results: list[APTestResult]
    cancelled: bool


@dataclass
class LogLine(RunnerEvent):
    level: str
    message: str


# A FAIL here stops the target: every remaining step is SKIP.
# (DNS_DHCP / DNS / HTTP FAILs count against the verdict but never stop each other: the user
# should see whether only the venue DNS is broken.)
HARD_FAIL = {StepId.ASSOC, StepId.DHCP, StepId.ARP_GW, StepId.PING_INET}
# Failure here is informational -> WARN (a portal we can't get past is WARN or FAIL per config).
SOFT_FAIL = {StepId.PORTAL}
# ASSOC failures that retrying cannot fix.
_NO_RETRY_PREFIXES = ("WRONG_KEY", "ASSOC_REJECT", "AUTH_REJECT", "TEMP_DISABLED")

ARP_COUNT = 2
ARP_DEADLINE_S = 2.0      # iputils arping sends 1/s: 2 probes, give up after 2 s
TEARDOWN_TIMEOUT_S = 20.0


class _Interrupted(Exception):
    """Raised inside a target when the user skipped it or cancelled the run."""


class TestRunner:
    __test__ = False      # not a pytest class

    def __init__(self, backend: Backend, cfg: Config, on_event: Callable[[RunnerEvent], None]):
        self.backend = backend
        self.cfg = cfg
        self.on_event = on_event
        self._cancel = False
        self._skip = False
        self._step_task: Optional[asyncio.Task] = None
        self.running = False
        self._portal_accepted: set[str] = set()     # SSIDs whose portal we clicked through

    # ---------------------------------------------------------------- control
    def cancel(self) -> None:
        """Abort the current step, tear down, stop the run."""
        self._cancel = True
        self._interrupt()

    def skip_current(self) -> None:
        """Abort the current target (verdict SKIPPED) and move on to the next one."""
        self._skip = True
        self._interrupt()

    def _interrupt(self) -> None:
        t = self._step_task
        if t is not None and not t.done():
            t.cancel()

    # ---------------------------------------------------------------- events
    def _emit(self, ev: RunnerEvent) -> None:
        try:
            self.on_event(ev)
        except Exception as e:      # a broken UI handler must not kill the run
            if not isinstance(ev, LogLine):
                try:
                    self.on_event(LogLine("error", f"event handler failed: {e!r}"))
                except Exception:
                    pass

    def _log(self, level: str, msg: str) -> None:
        self._emit(LogLine(level, msg))

    # ---------------------------------------------------------------- run
    def update_visible(self, scan: list[ScanResult]) -> None:
        """Replace the scan used by the Visible check (walk mode: call after each rescan)."""
        self._visible = {s.bssid.lower(): s for s in scan}

    async def run(self, targets: list[ScanResult],
                  last_scan: Optional[list[ScanResult]] = None,
                  between_targets: Optional[Callable[[int], Awaitable[None]]] = None,
                  ) -> list[APTestResult]:
        """Test every target in order. last_scan (optional) is used for the Visible check.

        Walk mode: targets may grow while running (iterated by index until exhausted), and
        between_targets(done_count) is awaited after every finished target (also the last,
        before checking for more) unless the run was cancelled; the TUI rescans / appends there.
        """
        self.running = True
        self._cancel = False
        results: list[APTestResult] = []
        self._visible = {s.bssid.lower(): s for s in last_scan} if last_scan is not None else None
        try:
            i = 0
            while i < len(targets) and not self._cancel:
                self._skip = False
                try:
                    res = await self._run_target(targets[i], i, len(targets), self._visible)
                except asyncio.CancelledError:
                    raise
                except Exception as e:      # one broken target must not lose the rest of the survey
                    self._log("error", f"target {targets[i].label} crashed: {e!r}")
                    res = self._crashed(targets[i], e)
                results.append(res)
                i += 1
                if between_targets is not None and not self._cancel:
                    try:
                        await between_targets(len(results))
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        self._log("error", f"between-targets hook failed: {e!r}")
        finally:
            self.running = False
            self._step_task = None
        self._emit(RunFinished(results, self._cancel))
        return results

    def _crashed(self, t: ScanResult, e: Exception) -> APTestResult:
        res = APTestResult(target=t, location=self.cfg.location, mode=self.cfg.mode)
        res.steps = {sid: StepResult(sid, StepStatus.SKIP, "not run") for sid in STEP_ORDER}
        res.verdict = Verdict.BAD
        res.failure_reason = f"internal error: {type(e).__name__}: {e}"[:200]
        res.finished = datetime.now(timezone.utc)
        self._emit(TargetFinished(res))
        return res

    async def _run_target(self, t: ScanResult, index: int, total: int,
                          visible: Optional[dict[str, ScanResult]]) -> APTestResult:
        res = APTestResult(target=t, location=self.cfg.location, mode=self.cfg.mode)
        res.steps = {sid: StepResult(sid) for sid in STEP_ORDER}
        self._emit(TargetStarted(res, index, total))
        self._log("info", f"[{index + 1}/{total}] {t.label} {t.ssid} {t.band.value}GHz ch{t.channel}")

        cred = self.cfg.psk_for(t.ssid)
        skip_reason = None
        if t.security == Security.ENTERPRISE:
            skip_reason = "802.1X network (needs EAP credentials)"
        elif cred is None:
            skip_reason = f"no credential configured for SSID '{t.ssid}'"
        if skip_reason:
            for s in res.steps.values():
                s.status = StepStatus.SKIP
                s.detail = "skipped"
            return self._finish(res, Verdict.SKIPPED, f"Skipped: {skip_reason}")

        touched_radio = False
        try:
            # SCAN: target still visible
            sr = res.steps[StepId.SCAN]
            if visible is None or t.bssid.lower() in visible:
                seen = visible[t.bssid.lower()] if visible else t
                self._set(res, sr, StepStatus.PASS, f"{seen.signal_dbm:.0f} dBm ch{seen.channel}", 0.0, 1)
            else:
                self._set(res, sr, StepStatus.FAIL, "not in last scan", 0.0, 1)
                return self._done(res)

            touched_radio = True
            # ASSOC
            out = await self._step(res, StepId.ASSOC,
                                   lambda: self.backend.associate(t, cred, self.cfg.timeouts.assoc_s),
                                   retry_if=lambda o: not o.detail.startswith(_NO_RETRY_PREFIXES))
            if out.ok:
                try:
                    res.client_mac = await self.backend.client_mac()
                except Exception:
                    pass
            if self._hard_failed(res, StepId.ASSOC):
                return self._done(res)

            # DHCP
            lease_box: list[Optional[Lease]] = [None]

            async def do_dhcp() -> ProbeOutcome:
                o, lease = await self.backend.dhcp(self.cfg.timeouts.dhcp_s)
                lease_box[0] = lease
                return o
            await self._step(res, StepId.DHCP, do_dhcp)
            lease = lease_box[0]
            if lease is not None:
                res.ip, res.gateway, res.dns_servers = lease.ip, lease.gateway, list(lease.dns_servers)
            if lease is None and res.steps[StepId.DHCP].status != StepStatus.FAIL:
                d = res.steps[StepId.DHCP]      # backend said ok but gave no lease
                self._set(res, d, StepStatus.FAIL, "DHCP ok but no lease", d.duration_ms, d.attempts)
            if self._hard_failed(res, StepId.DHCP) or lease is None:
                return self._done(res)

            to = self.cfg.timeouts
            # ARP_GW
            if not lease.gateway:
                self._set(res, res.steps[StepId.ARP_GW], StepStatus.FAIL, "no gateway in DHCP lease", 0.0, 0)
            else:
                gw = lease.gateway
                await self._step(res, StepId.ARP_GW,
                                 lambda: self.backend.arping(gw, ARP_COUNT, min(to.arp_s, ARP_DEADLINE_S)),
                                 **self._quick_retry())
            if self._hard_failed(res, StepId.ARP_GW):
                return self._done(res)
            gw = lease.gateway
            assert gw is not None

            # PING_GW (failure -> WARN when configured, never stops the run)
            await self._step(res, StepId.PING_GW, lambda: self._ping(gw),
                             fail_status=StepStatus.WARN if self.cfg.gateway_ping_fail_is_warn
                             else StepStatus.FAIL, **self._quick_retry())

            # PORTAL: before the internet checks, so a click-through portal is out of the way first
            if not self.cfg.test_portal:
                self._set(res, res.steps[StepId.PORTAL], StepStatus.SKIP, "disabled", None, 0)
            else:
                p_out = await self._step(res, StepId.PORTAL, lambda: self._portal(t, to.portal_s),
                                         fail_status=StepStatus.WARN, retry_if=lambda o: o.error)
                if p_out.blocked:
                    if not self.cfg.portal_login_is_warn:
                        ps = res.steps[StepId.PORTAL]
                        self._set(res, ps, StepStatus.FAIL, ps.detail, ps.duration_ms, ps.attempts)
                    for sid in (StepId.PING_INET, StepId.DNS_DHCP, StepId.DNS, StepId.HTTP):
                        self._set(res, res.steps[sid], StepStatus.SKIP, "behind captive portal", None, 0)
                    return self._done(res)

            # PING_INET
            await self._step(res, StepId.PING_INET, lambda: self._ping(self.cfg.internet_ping_target),
                             **self._quick_retry())
            if self._hard_failed(res, StepId.PING_INET):
                return self._done(res)

            # DNS_DHCP (venue DNS) first; its failure does not stop DNS 1.1.1.1 / HTTP
            dns_dhcp_fail = StepStatus.WARN if self.cfg.dhcp_dns_fail_is_warn else StepStatus.FAIL
            dns_dhcp_ok = False     # WARN also marks a *failed* venue-DNS check, so track ok separately
            if not self.cfg.test_dhcp_dns:
                self._set(res, res.steps[StepId.DNS_DHCP], StepStatus.SKIP, "disabled", None, 0)
            elif not lease.dns_servers:
                dns_dhcp_ok = False
                self._set(res, res.steps[StepId.DNS_DHCP], dns_dhcp_fail, "no DNS from DHCP", None, 0)
            else:
                srv = lease.dns_servers[0]
                d_out = await self._step(res, StepId.DNS_DHCP,
                                         lambda: self.backend.dns_query(self.cfg.dns_name, srv, to.dns_s),
                                         fail_status=dns_dhcp_fail)
                dns_dhcp_ok = d_out.ok

            # DNS @cfg.dns_server
            await self._step(res, StepId.DNS,
                             lambda: self.backend.dns_query(self.cfg.dns_name, self.cfg.dns_server, to.dns_s))

            dns_ok = res.steps[StepId.DNS].status == StepStatus.PASS or dns_dhcp_ok
            # HTTP
            if not self.cfg.test_http:
                self._set(res, res.steps[StepId.HTTP], StepStatus.SKIP, "disabled", None, 0)
            elif not dns_ok:
                self._set(res, res.steps[StepId.HTTP], StepStatus.SKIP, "no working DNS", None, 0)
            else:
                await self._step(res, StepId.HTTP,
                                 lambda: self.backend.http_get(self.cfg.http_url, to.portal_s),
                                 retry_if=lambda o: o.error)

            return self._done(res)

        except _Interrupted:
            why = "Cancelled" if self._cancel else "Skipped by user"
            for s in res.steps.values():
                if s.status in (StepStatus.PENDING, StepStatus.RUNNING):
                    s.status = StepStatus.SKIP
                    s.detail = why.lower()
                    self._emit(StepUpdate(res, replace(s)))
            failed = next((res.steps[sid] for sid in STEP_ORDER if res.steps[sid].status == StepStatus.FAIL), None)
            if failed is not None:      # keep a failure already recorded; the interrupt is only a note
                return self._finish(res, Verdict.BAD,
                                    f"{STEP_LABELS[failed.step]}: {failed.detail} (then {why.lower()})")
            return self._finish(res, Verdict.SKIPPED, why)
        finally:
            if touched_radio:
                await self._teardown()

    async def _portal(self, t: ScanResult, timeout_s: float) -> ProbeOutcome:
        """Captive portal check (and click-through) for the AP we're on."""
        be = self.backend
        if getattr(be, "supports_http_fetch", False):
            out = await check_portal(be.http_fetch, auto_accept=self.cfg.portal_auto_accept,
                                     timeout_s=timeout_s)
        else:       # backend can only probe: a portal is reported, never clicked
            out = await be.portal_probe(timeout_s)
            if not out.ok and out.detail.startswith("captive portal"):
                out.blocked = True
        key = t.ssid
        if out.ok and out.detail.startswith("accepted"):
            self._portal_accepted.add(key)
        elif out.ok and key in self._portal_accepted and not self.cfg.randomize_mac:
            # portals usually let a MAC through venue-wide once accepted
            out.detail += " (MAC already accepted on an earlier AP)"
        return out

    def ping_deadline(self) -> float:
        """count*interval + wait + 0.5 s (2.5 s by default), capped by timeouts.ping_s."""
        c = self.cfg
        d = max(1, int(c.ping_count)) * float(c.ping_interval_s) + float(c.ping_wait_s) + 0.5
        cap = float(c.timeouts.ping_s or 0)
        if cap > 0:
            d = min(d, max(cap, float(c.ping_wait_s) + 0.5))
        return d

    def _ping(self, ip: str) -> Awaitable[ProbeOutcome]:
        c = self.cfg
        deadline = self.ping_deadline()
        return self.backend.ping(ip, max(1, int(c.ping_count)), deadline,
                                 interval_s=float(c.ping_interval_s), wait_s=float(c.ping_wait_s))

    @staticmethod
    def _quick_retry() -> dict:
        """Ping/ARP: lost packets are an answer (no retry); only a broken probe gets one retry."""
        return {"retry_if": lambda o: o.error or o.detail.startswith("error:"), "max_attempts": 2}

    async def _teardown(self) -> None:
        try:
            await asyncio.wait_for(self.backend.teardown(), TEARDOWN_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._log("warn", f"teardown failed: {e!r}")

    # ---------------------------------------------------------------- step machinery
    def _set(self, res: APTestResult, s: StepResult, status: StepStatus, detail: str,
             ms: Optional[float], attempts: int) -> None:
        s.status, s.detail, s.duration_ms, s.attempts = status, detail, ms, attempts
        self._emit(StepUpdate(res, replace(s)))

    async def _step(self, res: APTestResult, sid: StepId, make: Callable[[], Awaitable[ProbeOutcome]],
                    fail_status: StepStatus = StepStatus.FAIL,
                    retry_if: Callable[[ProbeOutcome], bool] = lambda o: True,
                    max_attempts: Optional[int] = None) -> ProbeOutcome:
        s = res.steps[sid]
        s.status, s.detail = StepStatus.RUNNING, ""
        self._emit(StepUpdate(res, replace(s)))
        t0 = time.monotonic()
        attempts_max = 1 + max(0, int(self.cfg.retries))
        if max_attempts is not None:
            attempts_max = max_attempts     # quick retry of a broken probe is independent of cfg.retries
        out = ProbeOutcome(False, "not run")
        for attempt in range(1, attempts_max + 1):
            s.attempts = attempt
            out = await self._guarded(make)
            if out.ok or not retry_if(out):
                break
            if attempt < attempts_max:
                self._log("info", f"{STEP_LABELS[sid]} attempt {attempt} failed: {out.detail}; retrying")
        s.duration_ms = (time.monotonic() - t0) * 1000
        s.detail = out.detail
        if out.ok:
            s.status = StepStatus.WARN if out.warn else StepStatus.PASS
        else:
            s.status = fail_status
        self._emit(StepUpdate(res, replace(s)))
        return out

    async def _guarded(self, make: Callable[[], Awaitable[ProbeOutcome]]) -> ProbeOutcome:
        """Run one backend call as a cancellable task; map user interruption to _Interrupted."""
        if self._cancel or self._skip:
            raise _Interrupted()
        task = asyncio.ensure_future(make())
        self._step_task = task
        try:
            return await task
        except asyncio.CancelledError:
            cur = asyncio.current_task()
            outer_cancelled = bool(cur and hasattr(cur, "cancelling") and cur.cancelling())
            if (self._cancel or self._skip) and not outer_cancelled:
                raise _Interrupted()
            task.cancel()
            raise                      # our own caller was cancelled: propagate
        except Exception as e:
            return ProbeOutcome(False, f"error: {type(e).__name__}: {e}"[:200], error=True)
        finally:
            self._step_task = None

    def _hard_failed(self, res: APTestResult, sid: StepId) -> bool:
        return sid in HARD_FAIL and res.steps[sid].status == StepStatus.FAIL

    def _done(self, res: APTestResult) -> APTestResult:
        for s in res.steps.values():
            if s.status in (StepStatus.PENDING, StepStatus.RUNNING):
                s.status = StepStatus.SKIP
                self._emit(StepUpdate(res, replace(s)))
        reason = None
        for sid in STEP_ORDER:
            s = res.steps[sid]
            if s.status == StepStatus.FAIL:
                reason = f"{STEP_LABELS[sid]}: {s.detail}"
                break
        verdict = res.compute_verdict()
        if reason is None and verdict == Verdict.WARN:      # GOOD*: say which step warned
            for sid in [StepId.PORTAL] + STEP_ORDER:        # a portal in the way matters most
                s = res.steps[sid]
                if s.status == StepStatus.WARN:
                    reason = f"{STEP_LABELS[sid]}: {s.detail}"
                    break
        return self._finish(res, verdict, reason)

    def _finish(self, res: APTestResult, verdict: Verdict, reason: Optional[str]) -> APTestResult:
        res.verdict = verdict
        res.failure_reason = reason
        res.finished = datetime.now(timezone.utc)
        self._log("info" if verdict != Verdict.BAD else "warn",
                  f"{res.target.label} {res.target.band.value}GHz → {verdict.value}"
                  + (f" ({reason})" if reason else ""))
        self._emit(TargetFinished(res))
        return res
