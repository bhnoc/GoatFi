"""Captive portal detection and click-through.

The Portal step asks a connectivity-check URL for its 204. A captive portal answers with a
redirect or its own page instead. If that page has exactly one obvious way through (a single
"Accept" / "I agree" / "Connect" button or link, with no fields for an email, room number or
password), GoatFi clicks it, re-checks, and carries on with the internet tests. Anything that
needs a human (a login, a form to fill in, several plausible buttons, a JavaScript-only page)
is reported instead of guessed at.

Everything here is pure Python on top of one primitive the backend provides:
    fetch(method, url, data, timeout_s) -> HttpResponse   (one request, no redirects followed)
so the parsing and the click-through loop are tested without a radio.
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Awaitable, Callable, Optional
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

from goatfi.backend.base import HttpResponse, ProbeOutcome

PROBE_URL = "http://connectivitycheck.gstatic.com/generate_204"
MAX_REDIRECTS = 5
MAX_PAGES = 5            # portal pages we are willing to click through
BUDGET_S = 30.0          # whole Portal step, however many pages
SETTLE_S = (0.0, 1.0, 2.0)   # re-probe delays after a click: portals can take a moment to let you out

Fetch = Callable[[str, str, Optional[list[tuple[str, str]]], float], Awaitable[HttpResponse]]

# What a click-through button/link says. Several languages, because venues are everywhere.
ACCEPT_RE = re.compile(
    r"\b(accept|agree|i agree|continue|connect|get (?:online|connected|started)|go online|"
    r"start(?:\s+(?:browsing|surfing|now))?|proceed|let me in|enter|log ?in|login|sign ?in|"
    r"free wi-?fi|join|ok|okay|submit|confirm|"
    r"akzeptier\w*|zustimm\w*|weiter|verbinden|aceptar|acepto|conectar|continuar|"
    r"accepter|j'accepte|continuer|accetto|accetta|continua|connetti|aanvaarden|verbind\w*)\b",
    re.I)
# A button/link that says this is never the way through.
DECLINE_RE = re.compile(
    r"\b(decline|disagree|do not agree|don'?t agree|reject|cancel|no thanks|not now|log ?out|"
    r"sign ?out|ablehnen|rechazar|refuser|rifiuta)\b", re.I)
# Needs something from a human (or an account) even though it says "connect"/"sign in".
NEEDS_INFO_RE = re.compile(
    r"\b(facebook|google|twitter|linkedin|instagram|apple|microsoft|e-?mail|sms|text me|"
    r"phone|voucher|access code|room number|password|account|register|sign ?up|pay|purchase|"
    r"buy|credit card|premium)\b", re.I)
# A checkbox for the terms (ticked automatically) vs. one for marketing (left alone).
TERMS_RE = re.compile(r"(tos|terms|agree|accept|aup|policy|consent|condition|eula|rules)", re.I)
MARKETING_RE = re.compile(r"(offer|newsletter|marketing|promot|subscribe|news|updates|partner)", re.I)

_VOID = {"input", "img", "br", "hr", "meta", "link", "base", "area", "source", "wbr"}
_TEXT_TYPES = {"text", "email", "tel", "number", "password", "search", "url", "date", ""}
_SUBMIT_TYPES = {"submit", "image"}


# ---------------------------------------------------------------- HTML model
@dataclass
class _Input:
    tag: str                 # input | select | textarea
    type: str
    name: str
    value: str
    id: str = ""
    checked: bool = False
    required: bool = False
    hidden_style: bool = False
    label: str = ""
    options: list[tuple[str, bool]] = field(default_factory=list)   # select: (value, selected)


@dataclass
class _Control:
    """Something you click to submit a form."""
    tag: str                 # input | button
    type: str
    name: str
    value: str
    text: str


@dataclass
class _Form:
    action: str
    method: str
    inputs: list[_Input] = field(default_factory=list)
    controls: list[_Control] = field(default_factory=list)
    text: str = ""


@dataclass
class _Link:
    href: str
    text: str


@dataclass
class PortalAction:
    method: str                          # GET | POST
    url: str
    data: list[tuple[str, str]]
    label: str                           # what the button/link said, for the report


def _norm(s: str) -> str:
    return " ".join((s or "").split())


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.base: Optional[str] = None
        self.forms: list[_Form] = []
        self.loose_controls: list[_Control] = []    # buttons outside any form
        self.links: list[_Link] = []
        self.meta_refresh: Optional[str] = None
        self.scripts: list[str] = []
        self.title = ""
        self._form: Optional[_Form] = None
        self._button: Optional[tuple[_Control, list[str], Optional[_Form]]] = None
        self._link: Optional[tuple[str, list[str]]] = None
        self._onclick: list[tuple[str, str, list[str]]] = []  # (tag, target url, text parts)
        self._label: Optional[tuple[str, list[str], list[_Input]]] = None   # (for, text, inputs inside)
        self._labels_for: dict[str, str] = {}
        self._select: Optional[_Input] = None
        self._option_val: Optional[tuple[str, bool]] = None
        self._option_text: list[str] = []
        self._in_script = False
        self._in_title = False
        self._in_style = False
        self.onclick_links: list[_Link] = []

    # -- helpers
    def _text(self, data: str) -> None:
        if self._button:
            self._button[1].append(data)
        if self._link:
            self._link[1].append(data)
        for _, _, parts in self._onclick:
            parts.append(data)
        if self._label:
            self._label[1].append(data)
        if self._form is not None:
            self._form.text += " " + data
        if self._option_val is not None:
            self._option_text.append(data)

    def handle_starttag(self, tag: str, attrs_l: list[tuple[str, Optional[str]]]) -> None:
        a = {k.lower(): (v if v is not None else "") for k, v in attrs_l}
        style = a.get("style", "").replace(" ", "").lower()
        hidden_style = "display:none" in style or "visibility:hidden" in style or "hidden" in a
        if tag == "base" and a.get("href") and self.base is None:
            self.base = a["href"]
        elif tag == "meta" and a.get("http-equiv", "").lower() == "refresh":
            self.meta_refresh = a.get("content", "")
        elif tag == "script":
            self._in_script = True
            self.scripts.append("")
        elif tag == "style":
            self._in_style = True
        elif tag == "title":
            self._in_title = True
        elif tag == "form":
            self._form = _Form(action=a.get("action", ""), method=(a.get("method") or "get").upper())
            self.forms.append(self._form)
        elif tag == "label":
            self._label = (a.get("for", ""), [], [])
        elif tag == "input":
            typ = a.get("type", "text").lower()
            if typ in _SUBMIT_TYPES or typ == "button":
                c = _Control("input", typ, a.get("name", ""), a.get("value", ""),
                             _norm(a.get("value", "") or a.get("alt", "") or a.get("title", "")
                                   or a.get("aria-label", "")))
                self._add_control(c, a)
            else:
                inp = _Input("input", typ, a.get("name", ""), a.get("value", ""), id=a.get("id", ""),
                             checked="checked" in a, required="required" in a, hidden_style=hidden_style)
                if self._label:
                    self._label[2].append(inp)
                if self._form is not None:
                    self._form.inputs.append(inp)
        elif tag == "textarea":
            inp = _Input("textarea", "textarea", a.get("name", ""), "", id=a.get("id", ""),
                         required="required" in a, hidden_style=hidden_style)
            if self._form is not None:
                self._form.inputs.append(inp)
        elif tag == "select":
            self._select = _Input("select", "select", a.get("name", ""), "", id=a.get("id", ""),
                                  required="required" in a)
            if self._form is not None:
                self._form.inputs.append(self._select)
        elif tag == "option" and self._select is not None:
            self._option_val = (a.get("value"), "selected" in a)  # type: ignore[assignment]
            self._option_text = []
        elif tag == "button":
            typ = a.get("type", "submit").lower() or "submit"
            c = _Control("button", typ, a.get("name", ""), a.get("value", ""),
                         _norm(a.get("aria-label", "") or a.get("title", "")))
            self._button = (c, [], self._form)
            if a.get("onclick"):
                self._maybe_onclick("button", a, label_parts=self._button[1])
        elif tag == "a":
            href = a.get("href", "")
            self._link = (href, [a.get("title", ""), a.get("aria-label", "")])
            if a.get("onclick") and (not href.strip() or href.strip().startswith("#")
                                    or href.strip().lower().startswith("javascript:")):
                self._maybe_onclick("a", a)
        elif tag == "img":
            alt = a.get("alt", "")
            if alt:
                self._text(" " + alt + " ")
        elif a.get("onclick") and tag not in _VOID:
            self._maybe_onclick(tag, a)

    def _maybe_onclick(self, tag: str, a: dict[str, str], label_parts: Optional[list[str]] = None) -> None:
        m = _JS_LOC_RE.search(a.get("onclick", ""))
        if m:
            parts = label_parts if label_parts is not None else []
            parts.append(" " + (a.get("value", "") or a.get("title", "") or a.get("aria-label", "")) + " ")
            self._onclick.append((tag, _js_url(m), parts))

    def _add_control(self, c: _Control, a: dict[str, str]) -> None:
        if a.get("onclick"):
            m = _JS_LOC_RE.search(a.get("onclick", ""))
            if m:
                self.onclick_links.append(_Link(_js_url(m), c.text))
                return
        if self._form is not None:
            self._form.controls.append(c)
        else:
            self.loose_controls.append(c)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False
        elif tag == "style":
            self._in_style = False
        elif tag == "title":
            self._in_title = False
        elif tag == "form":
            self._form = None
        elif tag == "label" and self._label:
            for_id, parts, inner = self._label
            text = _norm(" ".join(parts))
            if for_id:
                self._labels_for[for_id] = text
            for inp in inner:
                inp.label = text
            self._label = None
        elif tag == "select":
            self._select = None
        elif tag == "option" and self._select is not None and self._option_val is not None:
            val, sel = self._option_val
            self._select.options.append((val if val is not None else _norm(" ".join(self._option_text)), sel))
            self._option_val = None
        elif tag == "button" and self._button:
            c, parts, form = self._button
            c.text = _norm(" ".join(parts)) or c.text or c.value
            self._button = None
            # a button that navigates by onclick is a link, not a submit
            if self._onclick and self._onclick[-1][2] is parts:
                _, url, p = self._onclick.pop()
                self.onclick_links.append(_Link(url, _norm(" ".join(p))))
                return
            if form is not None:
                form.controls.append(c)
            else:
                self.loose_controls.append(c)
        elif tag == "a" and self._link:
            href, parts = self._link
            self.links.append(_Link(href, _norm(" ".join(parts))))
            self._link = None
        if self._onclick and self._onclick[-1][0] == tag and tag != "button":
            _, url, parts = self._onclick.pop()
            self.onclick_links.append(_Link(url, _norm(" ".join(parts))))

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self.scripts[-1] += data
            return
        if self._in_style:
            return
        if self._in_title:
            self.title += data
        self._text(data)

    def close(self) -> None:
        super().close()
        for f in self.forms:
            f.text = _norm(f.text)
            for inp in f.inputs:
                if not inp.label and inp.id and inp.id in self._labels_for:
                    inp.label = self._labels_for[inp.id]


_JS_LOC_RE = re.compile(
    r"""(?:window\.|document\.|top\.|self\.)?location(?:\.href)?\s*=\s*['"](?P<url>[^'"]+)['"]"""
    r"""|location\.(?:replace|assign)\(\s*['"](?P<url2>[^'"]+)['"]""")


def _js_url(m: re.Match) -> str:
    return m.group("url") or m.group("url2")


def parse_page(html: str) -> _PageParser:
    p = _PageParser()
    try:
        p.feed(html or "")
        p.close()
    except Exception:       # malformed markup: keep whatever was parsed
        pass
    return p


# ---------------------------------------------------------------- decisions
def _says_accept(text: str) -> bool:
    return bool(ACCEPT_RE.search(text)) and not DECLINE_RE.search(text) and not NEEDS_INFO_RE.search(text)


def _form_needs_human(f: _Form) -> Optional[str]:
    """Why a person has to fill this form in, or None if it can be submitted as is."""
    for inp in f.inputs:
        if inp.tag == "input" and inp.type == "hidden":
            continue
        if inp.hidden_style:
            continue
        if inp.tag == "input" and inp.type == "password":
            return "asks for a password"
        if inp.tag == "textarea":
            if inp.required:
                return "has a text box to fill in"
            continue
        if inp.tag == "input" and inp.type in _TEXT_TYPES and not inp.value:
            what = {"email": "an email address", "tel": "a phone number", "number": "a number",
                    "date": "a date"}.get(inp.type)
            if what is None:
                hint = f"{inp.name} {inp.label} {inp.id}".lower()
                if re.search(r"mail", hint):
                    what = "an email address"
                elif re.search(r"room", hint):
                    what = "a room number"
                elif re.search(r"(code|voucher|pin)", hint):
                    what = "an access code"
                elif re.search(r"(user|login)", hint):
                    what = "a username"
                elif re.search(r"(name)", hint):
                    what = "a name"
                else:
                    what = f"'{inp.label or inp.name or 'a text field'}'"
            return f"asks for {what}"
        if inp.tag == "select" and inp.required and not any(sel for _, sel in inp.options) and \
                len(inp.options) > 1 and not inp.options[0][0]:
            return f"asks you to pick '{inp.label or inp.name}'"
    return None


def _form_data(f: _Form, control: Optional[_Control]) -> list[tuple[str, str]]:
    data: list[tuple[str, str]] = []
    checkboxes = [i for i in f.inputs if i.tag == "input" and i.type == "checkbox"]
    radio_done: set[str] = set()
    for inp in f.inputs:
        if not inp.name:
            continue
        if inp.tag == "select":
            opts = inp.options
            pick = next((v for v, sel in opts if sel), opts[0][0] if opts else "")
            data.append((inp.name, pick))
        elif inp.type == "checkbox":
            hint = f"{inp.name} {inp.id} {inp.value} {inp.label}"
            tick = inp.checked or inp.required or bool(TERMS_RE.search(hint)) or (
                len(checkboxes) == 1 and not MARKETING_RE.search(hint))
            if tick and not (MARKETING_RE.search(hint) and not inp.required and not inp.checked):
                data.append((inp.name, inp.value or "on"))
        elif inp.type == "radio":
            if inp.name in radio_done:
                continue
            group = [i for i in f.inputs if i.type == "radio" and i.name == inp.name]
            chosen = next((i for i in group if i.checked), group[0])
            data.append((inp.name, chosen.value or "on"))
            radio_done.add(inp.name)
        elif inp.tag == "input" and inp.type not in ("file", "reset"):
            data.append((inp.name, inp.value))
    if control is not None and control.name:
        if control.type == "image":
            data += [(f"{control.name}.x", "1"), (f"{control.name}.y", "1")]
        else:
            data.append((control.name, control.value))
    return data


def _pick_control(f: _Form) -> tuple[Optional[_Control], bool]:
    """(control, explicit): the accept-ish control of this form, or (None, False)."""
    usable = [c for c in f.controls if c.type in _SUBMIT_TYPES or c.type == "button" or c.tag == "button"]
    usable = [c for c in usable if c.type != "reset"]
    accept = [c for c in usable if _says_accept(c.text or c.value)]
    if len(accept) == 1:
        return accept[0], True
    if len(accept) > 1:
        return None, False
    # one plain submit control that isn't a "no"
    if len(usable) == 1 and not DECLINE_RE.search(usable[0].text or usable[0].value) \
            and not NEEDS_INFO_RE.search(usable[0].text or usable[0].value):
        return usable[0], False
    return None, False


def _resolve(base: str, href: str) -> str:
    u = urljoin(base, href.strip())
    s = urlsplit(u)
    return urlunsplit((s.scheme, s.netloc, s.path or "/", s.query, ""))


def find_accept(html: str, page_url: str) -> tuple[Optional[PortalAction], str]:
    """The single click that gets through this portal page, or (None, why not)."""
    p = parse_page(html)
    base = urljoin(page_url, p.base) if p.base else page_url

    candidates: list[tuple[PortalAction, bool]] = []      # (action, explicitly says accept)
    reasons: list[str] = []
    for f in p.forms:
        if f.action.strip().lower().startswith("javascript:"):
            reasons.append("form is submitted by JavaScript")
            continue
        why = _form_needs_human(f)
        if why:
            reasons.append(why)
            continue
        control, explicit = _pick_control(f)
        if control is None:
            if not f.controls and _says_accept(f.text) and len(f.text) < 200:
                explicit = False        # a form with no button whose text says "accept": implicit submit
            else:
                if f.controls:
                    reasons.append("several buttons, none clearly the way in")
                continue
        url = _resolve(base, f.action or page_url)
        data = _form_data(f, control)
        label = (control.text or control.value) if control else _norm(f.text)[:40]
        if f.method == "POST":
            candidates.append((PortalAction("POST", url, data, label or "submit"), explicit))
        else:
            s = urlsplit(url)
            url = urlunsplit((s.scheme, s.netloc, s.path, urlencode(data), ""))
            candidates.append((PortalAction("GET", url, [], label or "submit"), explicit))

    if candidates:
        if len(candidates) == 1:
            return candidates[0][0], ""
        explicit = [c for c, e in candidates if e]
        if len(explicit) == 1:
            return explicit[0], ""
        return None, f"{len(candidates)} possible buttons, not guessing"

    # no usable form: one link (or onclick navigation) that says accept/continue
    links: dict[str, str] = {}
    for ln in p.links + p.onclick_links:
        href = ln.href.strip()
        if not href or href.startswith("#") or href.lower().startswith(("javascript:", "mailto:", "tel:")):
            continue
        if _says_accept(ln.text):
            links.setdefault(_resolve(base, href), ln.text)
    if len(links) == 1:
        url, text = next(iter(links.items()))
        return PortalAction("GET", url, [], text), ""
    if len(links) > 1:
        return None, f"{len(links)} links look like the way in, not guessing"

    if reasons:
        return None, reasons[0]
    if p.scripts and not p.forms and not p.links:
        return None, "page needs JavaScript"
    return None, "no accept button found"


def find_redirect(html: str, page_url: str) -> Optional[str]:
    """A meta refresh or simple JavaScript redirect on a page with nothing to click."""
    p = parse_page(html)
    base = urljoin(page_url, p.base) if p.base else page_url
    if p.meta_refresh:
        m = re.search(r"url\s*=\s*['\"]?([^'\";]+)", p.meta_refresh, re.I)
        if m:
            return _resolve(base, m.group(1))
    for s in p.scripts:
        m = _JS_LOC_RE.search(s)
        if m:
            return _resolve(base, _js_url(m))
    return None


# ---------------------------------------------------------------- the step
def _host(url: str) -> str:
    return urlsplit(url).hostname or url


async def _follow(fetch: Fetch, method: str, url: str, data: Optional[list[tuple[str, str]]],
                  timeout_s: float, deadline: float) -> tuple[HttpResponse, int]:
    """One request plus up to MAX_REDIRECTS redirects (a 30x turns a POST into a GET)."""
    hops = 0
    while True:
        r = await fetch(method, url, data, min(timeout_s, max(1.0, deadline - time.monotonic())))
        if 300 <= r.status < 400 and r.location and hops < MAX_REDIRECTS and time.monotonic() < deadline:
            url = _resolve(r.url or url, r.location)
            method, data = "GET", None
            hops += 1
            continue
        return r, hops


async def check_portal(fetch: Fetch, *, auto_accept: bool = True, timeout_s: float = 6.0,
                       probe_url: str = PROBE_URL, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                       budget_s: float = BUDGET_S) -> ProbeOutcome:
    """Portal step. ok: no portal, or one we clicked through. blocked: a portal is still in the way."""
    t0 = time.monotonic()
    deadline = t0 + budget_s
    first = await fetch("GET", probe_url, None, timeout_s)
    if first.status == 0:
        return ProbeOutcome(False, f"no HTTP response ({first.error or 'no response'})", error=first.tool_error)
    if first.status == 204 or (first.status == 200 and not first.body.strip()):
        return ProbeOutcome(True, f"no portal (204 {first.elapsed_ms:.0f}ms)", rtt_ms=first.elapsed_ms)

    # anything but 204 is someone else answering: a portal
    page = first
    if 300 <= first.status < 400 and first.location:
        page, _ = await _follow(fetch, "GET", _resolve(probe_url, first.location), None, timeout_s, deadline)
    where = _host(page.url or first.location or probe_url)
    if not auto_accept:
        return ProbeOutcome(False, f"captive portal at {where} (auto-accept is off)", blocked=True)

    clicked: list[str] = []
    tried: set[tuple] = set()
    visited: set[str] = set()
    for _ in range(MAX_PAGES + 2):
        if time.monotonic() > deadline:
            break
        if page.status == 0:
            return ProbeOutcome(False, f"captive portal at {where}: page didn't load ({page.error or 'no response'})",
                                blocked=True)
        action, why = find_accept(page.body, page.url)
        if action is None:
            nxt = find_redirect(page.body, page.url)
            if nxt and nxt not in visited:
                visited.add(nxt)
                page, _ = await _follow(fetch, "GET", nxt, None, timeout_s, deadline)
                continue
            if clicked:
                return ProbeOutcome(False, f"captive portal at {where}: clicked "
                                           f"{_quoted(clicked)}, then it {why}", blocked=True)
            return ProbeOutcome(False, f"captive portal at {where}: {why}", blocked=True)
        key = (action.method, action.url, tuple(action.data))
        if key in tried or len(clicked) >= MAX_PAGES:
            return ProbeOutcome(False, f"captive portal at {where}: clicking {_quoted(clicked)} "
                                       f"didn't get past it", blocked=True)
        tried.add(key)
        clicked.append(action.label)
        after, _ = await _follow(fetch, action.method, action.url, action.data or None, timeout_s, deadline)
        # the click led to another page with its own way through (splash -> terms): keep going
        mid_flow = False
        if after.status == 200 and "<" in after.body:
            nxt_action = find_accept(after.body, after.url)[0]
            if nxt_action is not None:
                mid_flow = (nxt_action.method, nxt_action.url, tuple(nxt_action.data)) not in tried
            else:
                mid_flow = bool(find_redirect(after.body, after.url))
        for delay in ((0.0,) if mid_flow else SETTLE_S):
            if delay:
                await sleep(delay)
            p = await fetch("GET", probe_url, None, timeout_s)
            if p.status == 204:
                secs = time.monotonic() - t0
                return ProbeOutcome(True, f"accepted {_quoted(clicked)} at {where} ({secs:.1f}s)",
                                    rtt_ms=secs * 1000)
            if time.monotonic() > deadline:
                break
        # still captive: carry on from the page the click led to, else from wherever the probe goes now
        if after.status == 200 and after.body.strip() and "<" in after.body:
            page = after
        else:
            page, _ = await _follow(fetch, "GET", probe_url, None, timeout_s, deadline)
            if page.status == 204:
                secs = time.monotonic() - t0
                return ProbeOutcome(True, f"accepted {_quoted(clicked)} at {where} ({secs:.1f}s)",
                                    rtt_ms=secs * 1000)
    return ProbeOutcome(False, f"captive portal at {where}: gave up after {time.monotonic() - t0:.0f}s"
                               + (f" (clicked {_quoted(clicked)})" if clicked else ""), blocked=True)


def _quoted(labels: list[str]) -> str:
    return " → ".join(f"'{_norm(x)[:30]}'" for x in labels) or "nothing"
