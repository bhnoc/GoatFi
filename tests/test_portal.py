"""Captive portal: finding the one accept button, the click-through loop, and the Linux fetch."""
import asyncio
from urllib.parse import parse_qsl, urlsplit

import pytest

from goatfi import portal as P
from goatfi.backend import linux as L
from goatfi.backend.base import HttpResponse, Lease
from goatfi.backend.linux import CmdResult
from goatfi.config import Config

PAGE = "http://portal.example/splash"


def accept(html, url=PAGE):
    return P.find_accept(html, url)


# ---------------------------------------------------------------- find_accept
def test_single_accept_form_posts_hidden_fields():
    a, why = accept("""<form method=post action="/login">
        <input type=hidden name=redirect value="http://x/"><input type=hidden name=mac value="aa:bb">
        <button type=submit>Accept</button></form>""")
    assert why == "" and a.method == "POST" and a.url == "http://portal.example/login"
    assert a.data == [("redirect", "http://x/"), ("mac", "aa:bb")] and a.label == "Accept"


def test_terms_checkbox_ticked_marketing_left_alone():
    a, _ = accept("""<form method=post action=accept>
        <label><input type=checkbox name=tos value=yes required> I agree to the terms</label>
        <label><input type=checkbox name=offers value=yes> Send me offers</label>
        <input type=submit value="Connect"></form>""")
    assert ("tos", "yes") in a.data and not any(k == "offers" for k, _ in a.data)


def test_lone_checkbox_found_by_label_for():
    a, _ = accept("""<form method=post action=/go><input type=checkbox id=c1 name=c1>
        <label for=c1>I have read the rules</label><button>Continue</button></form>""")
    assert ("c1", "on") in a.data


@pytest.mark.parametrize("html, why", [
    ("""<form method=post><input type=email name=email><input type=password name=pw>
        <button>Sign in</button></form>""", "asks for an email address"),
    ("""<form method=post><label>Room number <input name=room></label><input name=lastname>
        <button>Connect</button></form>""", "asks for a room number"),
    ("""<form method=post><input name=username><input type=password name=pw><button>Log in</button></form>""",
     "asks for a username"),
    ("""<form method=post><input name=voucher_code><button>Connect</button></form>""", "asks for an access code"),
    ("""<div id=app></div><script src="/app.js"></script>""", "page needs JavaScript"),
    ("""<form action="javascript:go()"><button>Accept</button></form>""", "form is submitted by JavaScript"),
])
def test_needs_a_human(html, why):
    a, got = accept(html)
    assert a is None and got == why


def test_decline_form_is_ignored():
    a, _ = accept("""<form method=post action=/yes><button>I Agree</button></form>
        <form method=post action=/no><button>Decline</button></form>""")
    assert a.url == "http://portal.example/yes"


def test_two_plausible_buttons_are_not_guessed():
    a, why = accept("""<form method=post action=/a><button>Connect</button></form>
        <form method=post action=/b><button>Connect</button></form>""")
    assert a is None and "not guessing" in why


def test_paid_option_is_never_a_way_in():
    a, _ = accept("""<form method=post action=/free><button>Connect (free)</button></form>
        <form method=post action=/pay><button>Buy premium</button></form>""")
    assert a.url == "http://portal.example/free"


def test_single_accept_link():
    a, _ = accept("""<a href="/terms">Terms</a> <a class=btn href="/ok?x=1">Accept &amp; Continue</a>
        <a href="/privacy">Privacy policy</a>""")
    assert (a.method, a.url, a.label) == ("GET", "http://portal.example/ok?x=1", "Accept & Continue")


def test_social_logins_are_not_clicked():
    a, why = accept("""<a href="https://facebook.example/oauth">Continue with Facebook</a>
        <a href="https://accounts.google.example/">Connect with Google</a>""")
    assert a is None and why == "no accept button found"


def test_get_form_builds_query_and_skips_unnamed_button():
    a, _ = accept("""<form action="/auth?old=1"><input type=hidden name=x value=1>
        <select name=lang><option value=de>DE</option><option value=en selected>EN</option></select>
        <input type=submit value="Connect"></form>""")
    assert a.method == "GET" and a.url == "http://portal.example/auth?x=1&lang=en" and a.data == []


def test_onclick_button_and_base_href():
    a, _ = accept("""<base href="https://portal.example/guest/"><button onclick="location.href='go'">Get online</button>""")
    assert (a.method, a.url) == ("GET", "https://portal.example/guest/go")


def test_named_image_submit_and_german_label():
    a, _ = accept("""<form method=post action=/x><input type=image name=btn alt="Akzeptieren" src=a.png></form>""")
    assert ("btn.x", "1") in a.data and a.label == "Akzeptieren"


def test_meta_refresh_and_js_redirect():
    assert P.find_redirect('<meta http-equiv="refresh" content="0; URL=\'/portal/start\'">', PAGE) == \
        "http://portal.example/portal/start"
    assert P.find_redirect('<script>window.location.href = "https://p.example/w";</script>', PAGE) == \
        "https://p.example/w"
    assert P.find_redirect("<p>hi</p>", PAGE) is None


def test_garbage_html_does_not_crash():
    for junk in ["", "<<<>>>", "<form><input name=", "\x00\xff<form method=post><button>OK", "<a href=>x"]:
        P.find_accept(junk, PAGE)
        P.find_redirect(junk, PAGE)


# ---------------------------------------------------------------- the click-through loop
class FakeWeb:
    """A portal that lets you out after POST /accept (optionally only after `lag` more probes)."""

    def __init__(self, accept_html=None, lag=0, sticky=False):
        self.ok = False
        self.lag = lag
        self.sticky = sticky          # accepting does nothing
        self.calls = []
        self.accept_html = accept_html or """<form method=post action="/accept">
            <input type=hidden name=t value=1><button>I agree</button></form>"""

    async def fetch(self, method, url, data, timeout_s):
        self.calls.append((method, url, data))
        u = urlsplit(url)
        if self.ok:
            if self.lag and u.path.endswith("generate_204"):
                self.lag -= 1           # the portal takes a couple of probes to let us out
            else:
                return HttpResponse(204, url) if u.path.endswith("generate_204") else HttpResponse(200, url, body="ok")
        if u.hostname != "portal.example":
            return HttpResponse(302, url, location="http://portal.example/start?orig=1")
        if u.path == "/start":
            return HttpResponse(302, url, location="/page")          # relative Location
        if u.path == "/page":
            return HttpResponse(200, url, body=self.accept_html, content_type="text/html")
        if u.path == "/accept":
            assert method == "POST" and dict(data) == {"t": "1"}
            if not self.sticky:
                self.ok = True
            return HttpResponse(303, url, location="http://www.example.com/")
        return HttpResponse(404, url)


async def _nosleep(_):
    return None


def run(coro):
    return asyncio.run(coro)


def test_no_portal():
    async def fetch(m, u, d, t):
        return HttpResponse(204, u, elapsed_ms=12)
    o = run(P.check_portal(fetch))
    assert o.ok and not o.blocked and o.detail == "no portal (204 12ms)"


def test_empty_200_counts_as_no_portal():
    async def fetch(m, u, d, t):
        return HttpResponse(200, u, body="  ")
    assert run(P.check_portal(fetch)).ok


def test_no_response_is_not_a_portal():
    async def fetch(m, u, d, t):
        return HttpResponse(0, u, error="timeout")
    o = run(P.check_portal(fetch))
    assert not o.ok and not o.blocked and o.detail == "no HTTP response (timeout)" and not o.error


def test_clicks_through_and_follows_redirects():
    w = FakeWeb()
    o = run(P.check_portal(w.fetch, sleep=_nosleep))
    assert o.ok and o.detail.startswith("accepted 'I agree' at portal.example")
    # the redirect after the POST was followed as a GET
    assert ("GET", "http://www.example.com/", None) in w.calls


def test_waits_for_a_slow_portal_to_let_go():
    w = FakeWeb(lag=2)
    slept = []

    async def sleep(s):
        slept.append(s)
    o = run(P.check_portal(w.fetch, sleep=sleep))
    assert o.ok and slept == [1.0, 2.0]


def test_accept_that_does_nothing_is_reported():
    o = run(P.check_portal(FakeWeb(sticky=True).fetch, sleep=_nosleep))
    assert not o.ok and o.blocked and "clicking 'I agree' didn't get past it" in o.detail


def test_login_portal_is_blocked_not_guessed():
    w = FakeWeb(accept_html="<form method=post action=/accept><input type=email name=e><button>Go</button></form>")
    o = run(P.check_portal(w.fetch, sleep=_nosleep))
    assert o.blocked and o.detail == "captive portal at portal.example: asks for an email address"
    assert not any(m == "POST" for m, _, _ in w.calls)


def test_auto_accept_off():
    w = FakeWeb()
    o = run(P.check_portal(w.fetch, auto_accept=False))
    assert o.blocked and "auto-accept is off" in o.detail and not w.ok


# ---------------------------------------------------------------- LinuxBackend.http_fetch
class CurlRec:
    def __init__(self, status=302, headers="Location: /next\r\n", body=b"", rc=0):
        self.calls = []
        self.status, self.headers, self.body, self.rc = status, headers, body, rc

    async def __call__(self, cmd, timeout, **kw):
        self.calls.append(cmd)
        if cmd[0] == "dig":
            return CmdResult(0, "10.0.0.9\n", "")
        if cmd[0] == "curl":
            if self.rc:
                return CmdResult(self.rc, "000", "")
            hdr = cmd[cmd.index("-D") + 1]
            out = cmd[cmd.index("-o") + 1]
            with open(hdr, "w") as f:
                f.write(f"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 {self.status} X\r\n{self.headers}"
                        "Content-Type: text/html; charset=iso-8859-1\r\n\r\n")
            with open(out, "wb") as f:
                f.write(self.body)
            return CmdResult(0, str(self.status), "")
        return CmdResult(0, "", "")


def _linux(monkeypatch, rec):
    monkeypatch.setattr(L, "run_cmd", rec)
    b = L.LinuxBackend(Config(iface="wlan0"))
    b._lease = Lease(ip="10.0.0.5", prefix=24, gateway="10.0.0.1", dns_servers=["10.0.0.53"])
    return b


def test_linux_fetch_post(monkeypatch):
    rec = CurlRec(status=200, headers="", body="<p>caf\xe9</p>".encode("latin-1"))
    b = _linux(monkeypatch, rec)
    r = asyncio.run(b.http_fetch("POST", "https://portal.example/accept", [("tos", "yes"), ("a", "b c")], 4))
    assert (r.status, r.body) == (200, "<p>café</p>")
    c = next(c for c in rec.calls if c[0] == "curl")
    assert c[1] == "-q" and c[c.index("--interface") + 1] == "wlan0" and "-k" in c
    assert c[c.index("--resolve") + 1] == "portal.example:443:10.0.0.9"     # resolved via venue DNS
    assert parse_qsl(c[c.index("--data-raw") + 1]) == [("tos", "yes"), ("a", "b c")]
    assert c[-2:] == ["--url", "https://portal.example/accept"]
    jar = c[c.index("-b") + 1]
    assert c[c.index("-c") + 1] == jar
    asyncio.run(b.teardown())
    assert b._portal_tmp is None                # cookies don't follow us to the next AP


def test_linux_fetch_redirect_and_errors(monkeypatch):
    b = _linux(monkeypatch, CurlRec())
    r = asyncio.run(b.http_fetch("GET", "http://x.example/", None, 4))
    assert (r.status, r.location) == (302, "/next")
    b = _linux(monkeypatch, CurlRec(rc=28))
    r = asyncio.run(b.http_fetch("GET", "http://x.example/", None, 4))
    assert r.status == 0 and r.error == "timeout"
    r = asyncio.run(b.http_fetch("GET", "file:///etc/shadow", None, 4))
    assert r.status == 0 and "won't fetch" in r.error
    b._drop_portal_dir()


def test_parse_http_headers_last_block():
    st, h = L.parse_http_headers("HTTP/1.1 100 Continue\r\n\r\nHTTP/2 302\r\nlocation: /a\r\nX-Y: z\r\n\r\n")
    assert st == 302 and h == {"location": "/a", "x-y": "z"}
    assert L.parse_http_headers("") == (0, {})


# ---------------------------------------------------------------- the runner, on the mock venue
import os  # noqa: E402

from goatfi.backend import mock as M  # noqa: E402
from goatfi.backend.mock import MockBackend  # noqa: E402
from goatfi.config import Timeouts  # noqa: E402
from goatfi.models import Credential, Security, StepId, StepStatus, Verdict, STEP_ORDER  # noqa: E402
from goatfi.runner import TestRunner  # noqa: E402


@pytest.fixture(autouse=False)
def fast(monkeypatch):
    monkeypatch.setenv("GOATFI_MOCK_FAST", "1")


def _guest_run(n=2, **kw):
    cfg = Config(networks=[Credential("ConfCenter", "pw"), Credential("Guest", None)],
                 timeouts=Timeouts(assoc_s=4, dhcp_s=4, arp_s=2, ping_s=2, dns_s=2, portal_s=2), **kw)
    be = MockBackend(cfg, seed=3)
    scan = run(be.scan())
    ok_aps = {b for b, m in be.failure_modes.items() if m == M.OK}
    t = sorted([x for x in scan if x.ssid == "Guest" and x.bssid in ok_aps], key=lambda x: -x.signal_dbm)[:n]
    assert all(x.security == Security.OPEN for x in t)
    return run(TestRunner(be, cfg, lambda e: None).run(t, last_scan=scan))


def test_portal_runs_between_gateway_and_internet_checks():
    i = STEP_ORDER.index
    assert i(StepId.PING_GW) < i(StepId.PORTAL) < i(StepId.PING_INET)


def test_open_network_click_through_then_internet_tests(fast):
    first, second = _guest_run()
    p = first.steps[StepId.PORTAL]
    assert first.verdict == Verdict.GOOD and p.status == StepStatus.PASS
    assert p.detail.startswith("accepted 'Get online' → 'Accept and connect'")
    assert first.steps[StepId.HTTP].status == StepStatus.PASS
    # the portal remembers our MAC venue-wide, and the result says so
    assert second.steps[StepId.PORTAL].detail.endswith("(MAC already accepted on an earlier AP)")


def test_random_mac_sees_every_portal(fast):
    for r in _guest_run(randomize_mac=True):
        assert r.steps[StepId.PORTAL].detail.startswith("accepted")


def test_unpassable_portal_can_be_bad(fast):
    r = _guest_run(n=1, portal_auto_accept=False, portal_login_is_warn=False)[0]
    assert r.verdict == Verdict.BAD and r.failure_reason.startswith("Portal: captive portal at")
    assert r.steps[StepId.HTTP].detail == "behind captive portal"


def test_backend_without_fetch_only_reports(fast, monkeypatch):
    monkeypatch.setattr(MockBackend, "supports_http_fetch", False)
    r = _guest_run(n=1)[0]
    assert r.verdict == Verdict.WARN and r.steps[StepId.PORTAL].detail.startswith("captive portal →")
