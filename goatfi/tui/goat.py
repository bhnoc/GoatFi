"""The goat: animated centerpiece of the GoatFi TUI.

A goat stands on the floor (left), a ceiling-mounted AP hangs on the right.
States (driven by runner events):

    idle      chewing, looking around
    scanning  chewing + radar sweep from the AP
    thinking  hoof to temple, sparkles, Wi-Fi arcs flying head -> AP
    pass      goat chomps the arcs coming back ("Yummy Wifi!"), then jumps, hearts
    warn      AP yellow, goat shrugs
    fail      AP wobbles, detaches, FALLS into the dumpster, lid slams, goat yells
    done      run summary in the bubble

`render_frame(width, height, frame, scene)` is a pure function so frames can be
eyeballed / tested without a running app; GoatWidget ticks frames, queues
updates so short states still get to finish their animation, and picks quips.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Optional

from rich.style import Style
from rich.text import Text
from textual.widget import Widget

from goatfi.tui.quips import QuipPicker

STATES = ("idle", "scanning", "thinking", "pass", "warn", "fail", "done")
TERMINAL = ("pass", "warn", "fail")

# ── palette ────────────────────────────────────────────────────────────────
C_CEIL = Style(color="#5c6370")
C_FLOOR = Style(color="#7a5c3a")
C_GRASS = Style(color="#4caf50")
C_GOAT = Style(color="#f2f2f2", bold=True)
C_HORN = Style(color="#d7b98e", bold=True)
C_EYE = Style(color="#00e5ff", bold=True)
C_HOOF = Style(color="#8d6e63", bold=True)
C_BEARD = Style(color="#c8c8c8")
C_SPARK = Style(color="#ffd54f", bold=True)
C_BUBBLE = Style(color="#b39ddb")
C_BUBBLE_TXT = Style(color="#ffffff", bold=True)
C_QUIP = Style(color="#ffd54f", italic=True)
C_AP = Style(color="#b0bec5", bold=True)
C_LABEL = Style(color="#e0e0e0", bold=True)
C_DIM = Style(color="#757575")
C_DUMP = Style(color="#2e7d32", bold=True)
C_DUMP_DARK = Style(color="#1b5e20")
C_STINK = Style(color="#9ccc65")
C_RED = Style(color="#ff1744", bold=True)
C_GREEN = Style(color="#00e676", bold=True)
C_YELLOW = Style(color="#ffd600", bold=True)
C_BLUE = Style(color="#40c4ff", bold=True)

STATE_COLOR = {
    "idle": "#9e9e9e",
    "scanning": "#40c4ff",
    "thinking": "#40c4ff",
    "pass": "#00e676",
    "warn": "#ffd600",
    "fail": "#ff1744",
    "done": "#b39ddb",
}

# ── goat art ───────────────────────────────────────────────────────────────
# Facing right. E = eye, M = mouth, # = hoof, V = beard, * = tail, H = raised hoof.
_GOAT_STAND = [
    r"             (\   /)  ",
    r"              \\_//   ",
    r"             ( E  E ) ",
    r"   _________/  \__/   ",
    r"  /             M  \  ",
    r" (*             \  /  ",
    r"  \_____________/ V   ",
    r"    ||  ||  ||  ||    ",
    r"    ##  ##  ##  ##    ",
]

_GOAT_THINK = [  # right front leg raised, hoof on the temple
    r"             (\   /)  ",
    r"           HH \\_//   ",
    r"          /  ( E  E ) ",
    r"   ______/  _/  \__/  ",
    r"  /        /     M  \ ",
    r" (*              \  / ",
    r"  \______________/ V  ",
    r"    ||  ||      ||    ",
    r"    ##  ##      ##    ",
]

_GOAT_JUMP = [  # airborne: legs tucked
    r"             (\   /)  ",
    r"              \\_//   ",
    r"             ( E  E ) ",
    r"   _________/  \__/   ",
    r"  /             M  \  ",
    r" (*             \  /  ",
    r"  \_____________/ V   ",
    r"    \\  //  \\  //    ",
    r"     #  #    #  #     ",
]

_GOAT_SHRUG = [
    r"             (\   /)  ",
    r"          \_  \\_//  _/",
    r"            \( E  E )/ ",
    r"   _________/  \__/   ",
    r"  /             M  \  ",
    r" (*             \  /  ",
    r"  \_____________/ V   ",
    r"    ||  ||      ||    ",
    r"    ##  ##      ##    ",
]

_GOAT_BUTT = [  # head lowered, charging right
    r"                      ",
    r"             (\   /)  ",
    r"              \\_//   ",
    r"   __________( E  E ) ",
    r"  /           \  M /  ",
    r" (*            \__/   ",
    r"  \_____________/V    ",
    r"   //  //   \\  \\    ",
    r"   ##  ##    ##  ##   ",
]

GOAT_H = len(_GOAT_STAND)
GOAT_W = 24
HEAD_X = 17   # between the horns
HEAD_Y = 1
MOUTH_X = 16
MOUTH_Y = 4

# AP puck shapes (11 wide x 3 high); L = led strip placeholder (9 chars)
_AP_PUCK = ["╭────┸────╮", "│LLLLLLLLL│", "╰─────────╯"]
_AP_TILT = ["  ╱▔▔▔▔▔╲  ", " ╱ X _ X ╱ ", " ╲▁▁▁▁▁╱   "]
_AP_FLIP = ["   ╭───╮   ", "   │X_X│   ", "   ╰───╯   "]

# fail sequence timing (frames @10 fps)
FAIL_WOBBLE = 6
FAIL_GRAVITY = 0.3


@dataclass
class Scene:
    state: str = "idle"
    state_t: int = 0         # frames since this state started
    arrive_t: int = 99       # frames since a new AP was mounted (slide-in animation)
    ap_gone: bool = False    # AP is in the dumpster, mount empty
    label: str = ""          # ap_name or bssid
    vendor: str = ""
    band_info: str = ""      # "5G ch36 80MHz"
    step_label: str = ""     # current step label while thinking
    quip: str = ""
    message: str = ""        # overrides bubble line 1 (e.g. run summary)
    dumpster: int = 0        # APs in the dumpster (including one currently falling)


class Canvas:
    def __init__(self, w: int, h: int) -> None:
        self.w, self.h = max(w, 1), max(h, 1)
        self.chars = [[" "] * self.w for _ in range(self.h)]
        self.styles: list[list[Optional[Style]]] = [[None] * self.w for _ in range(self.h)]

    def put(self, x: int, y: int, text: str, style: Optional[Style] = None, transparent: bool = False) -> None:
        if y < 0 or y >= self.h:
            return
        for i, ch in enumerate(text):
            cx = x + i
            if 0 <= cx < self.w:
                if transparent and ch == " ":
                    continue
                self.chars[y][cx] = ch
                self.styles[y][cx] = style

    def get(self, x: int, y: int) -> str:
        if 0 <= y < self.h and 0 <= x < self.w:
            return self.chars[y][x]
        return ""

    def to_text(self) -> Text:
        out = Text(no_wrap=True, overflow="crop", end="")
        for y in range(self.h):
            row = self.chars[y]
            sty = self.styles[y]
            run_start = 0
            for x in range(1, self.w + 1):
                if x == self.w or sty[x] != sty[run_start]:
                    out.append("".join(row[run_start:x]), sty[run_start] or Style())
                    run_start = x
            if y < self.h - 1:
                out.append("\n")
        return out

    def plain(self) -> str:
        return "\n".join("".join(r).rstrip() for r in self.chars)


def _truncate(s: str, n: int) -> str:
    if n <= 0:
        return ""
    return s if len(s) <= n else s[: max(n - 1, 0)] + "…"


def _wrap2(s: str, n: int) -> list[str]:
    """Wrap into at most two lines of width n."""
    if len(s) <= n:
        return [s]
    cut = s.rfind(" ", 0, n + 1)
    if cut <= 0:
        cut = n
    return [s[:cut].rstrip(), _truncate(s[cut:].strip(), n)]


# ── drawing helpers ────────────────────────────────────────────────────────
def _draw_goat(c: Canvas, gx: int, gy: int, art: list[str], eyes: str, mouth: str, body: Style) -> None:
    eye_i = 0
    for r, line in enumerate(art):
        for i, ch in enumerate(line):
            if ch == " ":
                continue
            st = body
            if ch == "E":
                ch, st = eyes[min(eye_i, len(eyes) - 1)], C_EYE
                eye_i += 1
            elif ch == "M":
                ch, st = mouth, (C_RED if mouth in "Oo" else C_GOAT)
            elif ch == "#":
                ch, st = "▀", C_HOOF
            elif ch == "H":
                ch, st = "▄", C_HOOF
            elif ch == "V":
                st = C_BEARD
            elif ch == "*":
                ch, st = "~", C_BEARD
            elif r <= 1 and ch in "()\\/" and line.strip().startswith(("(\\", "\\\\")):
                st = C_HORN
            c.put(gx + i, gy + r, ch, st)


def _led_strip(state: str, frame: int) -> tuple[str, Style]:
    blink = (frame // 4) % 2 == 0
    if state == "fail":
        return "  X _ X  ", C_RED
    if state == "pass":
        return "  ● ● ●  ", C_GREEN
    if state == "warn":
        return ("  ● ● ○  " if blink else "  ○ ● ●  "), C_YELLOW
    if state in ("thinking", "scanning"):
        dots = ["○", "○", "○"]
        dots[frame % 3] = "●"
        return "  " + " ".join(dots) + "  ", C_BLUE
    if state == "done":
        return "  ● ● ●  ", Style(color="#b39ddb", bold=True)
    return ("  ○ ○ ○  " if blink else "  ○ ● ○  "), C_DIM


def _draw_puck(c: Canvas, x: int, y: int, state: str, frame: int, shape=None) -> None:
    led, led_style = _led_strip(state, frame)
    border = Style(color=STATE_COLOR[state], bold=True) if state in TERMINAL else C_AP
    for r, row in enumerate(shape or _AP_PUCK):
        if "L" in row:
            pre, post = row.split("L", 1)[0], row.rsplit("L", 1)[1]
            c.put(x, y + r, pre, border)
            c.put(x + len(pre), y + r, led, led_style)
            c.put(x + len(pre) + len(led), y + r, post, border)
        else:
            c.put(x, y + r, row, border if r != 1 else C_RED, transparent=True)


def _dumpster_geom(c: Canvas, ax: int) -> tuple[int, int]:
    """Top-left of the dumpster lid (x, y). Dumpster sits on the floor below the AP."""
    return ax - 1, c.h - 5


def _draw_dumpster(c: Canvas, ax: int, count: int, lid_open: bool, slam: bool, frame: int, stink: bool) -> None:
    x, y = _dumpster_geom(c, ax)
    w = 13
    if lid_open:
        # lid propped up behind
        c.put(x + 1, y - 1, "▗▄▄▄▄▄▄▄▄▄▖", C_DUMP_DARK)
        c.put(x, y, "▕" + " " * (w - 2) + "▏", C_DUMP)
    else:
        jitter = 1 if slam and frame % 2 else 0
        c.put(x - jitter, y, "▄" * w, C_DUMP)
        if slam:
            c.put(x - 7, y - 1, "SLAM!", C_RED)
            c.put(x + w, y - 1, "✶", C_YELLOW)
    c.put(x, y + 1, "█▓ DUMPSTER▓█", C_DUMP)
    c.put(x, y + 2, "█▓▓▓▓▓▓▓▓▓▓▓█", C_DUMP_DARK)
    c.put(x + 3, y + 2, f" x{count} ", Style(color="#ffffff", bold=True, bgcolor="#1b5e20"))
    c.put(x, y + 3, "▀●▀▀▀▀▀▀▀▀▀●▀", C_DUMP)
    if stink and not lid_open:
        p = frame % 8
        c.put(x + 2 + (p % 3), y - 1 - (p // 4), "~", C_STINK)
        c.put(x + 7 + ((p + 1) % 3), y - 2 + (p // 4), "~", C_STINK)
        fly = "ᐧ" if frame % 2 else "°"
        c.put(x + 10 + (frame % 4 == 1), y - 2 - (frame % 3 == 0), fly, Style(color="#e0e0e0"))


def _line_points(x0: int, y0: int, x1: int, y1: int) -> list[tuple[int, int]]:
    n = max(abs(x1 - x0), abs(y1 - y0) * 2, 1)
    out: list[tuple[int, int]] = []
    for i in range(n + 1):
        t = i / n
        p = (round(x0 + (x1 - x0) * t), round(y0 + (y1 - y0) * t))
        if not out or out[-1] != p:
            out.append(p)
    return out


def _draw_arcs_out(c: Canvas, pts: list[tuple[int, int]], frame: int) -> None:
    """Thinking: faint dotted path + three Wi-Fi arcs in flight, goat -> AP."""
    n = len(pts)
    if n < 4:
        return
    for i, (x, y) in enumerate(pts):
        if i % 3 == 0:
            c.put(x, y, "·", Style(color="#37474f"))
    palette = ["#80d8ff", "#40c4ff", "#00b0ff", "#2979ff"]
    for k in range(3):
        t = ((frame * 0.05) + k / 3) % 1.0
        x, y = pts[int(t * (n - 1))]
        glyph = ")" if t < 0.3 else ("))" if t < 0.6 else ")))")
        if 0.42 < t < 0.58:
            glyph, x = "((•))", x - 2
        col = palette[min(int(t * len(palette)), len(palette) - 1)]
        c.put(x, y, glyph, Style(color=col, bold=True))


def _draw_arcs_in(c: Canvas, pts: list[tuple[int, int]], t: int) -> None:
    """Pass/chomp: green arcs come back from the AP into the goat's mouth."""
    n = len(pts)
    if n < 4:
        return
    for k in range(3):
        u = (t * 0.12) - k * 0.25
        if 0 <= u < 1:
            x, y = pts[n - 1 - int(u * (n - 1))]
            c.put(x, y, "(((" if u < 0.5 else "((", C_GREEN)


def _bubble(c: Canvas, x: int, y_bottom: int, lines: list[str], styles: list[Style], tail_x: int, max_w: int) -> None:
    """Speech bubble ending on row y_bottom-1 with an 'o' tail on y_bottom."""
    if max_w < 8:
        return
    lines = [_truncate(l, max_w - 4) for l in lines if l]
    if not lines:
        return
    room = y_bottom - 3                # rows available for text lines (top border at >= 0)
    lines = lines[: max(room, 1)]
    inner = max(len(l) for l in lines)
    w = inner + 4
    top = y_bottom - len(lines) - 3
    if top < 0:
        return
    c.put(x, top, "╭" + "─" * (w - 2) + "╮", C_BUBBLE)
    for i, l in enumerate(lines):
        c.put(x, top + 1 + i, "│ " + " " * inner + " │", C_BUBBLE)
        c.put(x + 2, top + 1 + i, l, styles[min(i, len(styles) - 1)])
    bot = top + len(lines) + 1
    c.put(x, bot, "╰" + "─" * (w - 2) + "╯", C_BUBBLE)
    tx = min(max(tail_x, x + 2), x + w - 3)
    c.put(tx, bot, "┬", C_BUBBLE)
    c.put(tx + 1, bot + 1, "o", C_BUBBLE)


# ── main entry ─────────────────────────────────────────────────────────────
def _goat_pose(state: str, t: int, frame: int):
    """-> art, eyes, mouth, body style, dx, dy, chomping"""
    blink = (frame // 4) % 2 == 0
    eyes, mouth = "oo", ("w" if frame % 6 < 3 else "~")
    art, body = _GOAT_STAND, C_GOAT
    dx = dy = 0
    chomping = False
    if state in ("idle", "scanning"):
        eyes = ["oo", "◔◔", "oo", "◑◑"][(frame // 10) % 4]
        if frame % 37 in (0, 1):
            eyes = "--"
    elif state == "thinking":
        art = _GOAT_THINK
        eyes = "◔◔" if (frame // 6) % 2 == 0 else "◕◕"
        mouth = "~" if (frame // 3) % 2 else "-"
    elif state == "pass":
        if t < 14:
            chomping = True
            mouth = "O" if (t // 2) % 2 == 0 else "w"
            eyes = "◕◕"
        else:
            jump = (frame // 3) % 2 == 0
            art = _GOAT_JUMP if jump else _GOAT_STAND
            dy = -1 if jump else 0
            eyes, mouth = "^^", "D"
    elif state == "warn":
        art, eyes, mouth = _GOAT_SHRUG, "--", "_"
    elif state == "fail":
        if t < FAIL_WOBBLE + 4:
            butt = (frame // 3) % 2 == 0
            art = _GOAT_BUTT if butt else _GOAT_STAND
            dx = 1 if butt else 0
            eyes, mouth = ("><" if butt else "ಠಠ"), "n"
        else:
            eyes, mouth = ("ಠಠ" if blink else "><"), "O"   # yelling
        body = Style(color="#ffcdd2", bold=True)
    elif state == "done":
        eyes, mouth = "^^", "w"
    return art, eyes, mouth, body, dx, dy, chomping


def render_frame(width: int, height: int, frame: int, scene: Scene) -> Canvas:
    W, H = max(width, 44), max(height, 14)
    c = Canvas(W, H)
    state = scene.state if scene.state in STATES else "idle"
    t = scene.state_t
    blink = (frame // 4) % 2 == 0

    # ceiling + floor
    c.put(0, 0, "▀" * W, C_CEIL)
    floor_y = H - 1
    c.put(0, floor_y, "▔" * W, C_FLOOR)
    for gx_ in range(3, W, 11):
        c.put(gx_, floor_y, "ʷ", C_GRASS)

    # geometry
    ax = max(W - 15, GOAT_W + 8)
    mount_x = ax + 5
    _, lid_y = _dumpster_geom(c, ax)
    art, eyes, mouth, body, dx, dy, chomping = _goat_pose(state, t, frame)
    gxa, gya = 2 + dx, floor_y - GOAT_H + dy
    head_x, head_y = gxa + HEAD_X, gya + HEAD_Y
    mouth_x, mouth_y = gxa + MOUTH_X, gya + MOUTH_Y

    # fail sequence: wobble -> fall -> in the bin
    fall_y: Optional[float] = None
    landed = False
    land_t = FAIL_WOBBLE + math.ceil(math.sqrt(max(lid_y - 2, 0) / FAIL_GRAVITY))
    if state == "fail" and t >= FAIL_WOBBLE:
        k = t - FAIL_WOBBLE
        fall_y = 2 + FAIL_GRAVITY * k * k
        landed = fall_y >= lid_y
    ap_absent = scene.ap_gone or landed

    # ── arcs (bottom layer) ──
    if state == "thinking":
        _draw_arcs_out(c, _line_points(head_x + 6, head_y, ax - 2, 3), frame)
    elif state == "pass" and chomping and not ap_absent:
        _draw_arcs_in(c, _line_points(mouth_x + 4, mouth_y, ax - 2, 4), t)
    elif state == "warn":
        for i, (x, y) in enumerate(_line_points(head_x + 6, head_y, ax - 2, 3)):
            if i % 4 == 0:
                c.put(x, y, "·", C_YELLOW)
    elif state == "fail" and fall_y is None:
        pts = _line_points(head_x + 6, head_y, ax - 2, 3)
        for i, (x, y) in enumerate(pts[: len(pts) // 2]):
            if i % 3 == 0:
                c.put(x, y, "·", Style(color="#b71c1c"))
        if pts:
            mx, my = pts[len(pts) // 2]
            c.put(mx, my, "✗" if (frame // 3) % 2 == 0 else "╳", C_RED)

    # ── label: AP ID always visible under the ceiling mount ──
    lx = max(ax - 9, 0)
    lw = min(W - lx - 1, 28)
    label = scene.label or "— no target —"
    c.put(lx, 5, _truncate(label, lw).center(lw), C_LABEL, transparent=True)
    sub = " · ".join(p for p in (scene.vendor, scene.band_info) if p)
    if sub:
        c.put(lx, 6, _truncate(sub, lw).center(lw), C_DIM, transparent=True)

    # ── mount + puck ──
    c.put(mount_x, 1, "┃", C_AP)
    if ap_absent or fall_y is not None:
        c.put(mount_x, 2, "╎" if blink else "┆", C_DIM)       # dangling cable
        if (frame % 7) < 2:
            c.put(mount_x + 1, 3, "⚡", C_YELLOW)
    if not ap_absent and fall_y is None:
        ay = 2 - max(0, 4 - scene.arrive_t)              # new AP slides down
        wob = (-1, 1)[t % 2] if state == "fail" else 0
        _draw_puck(c, ax + wob, ay, state, frame)
        if ay < 2:
            c.put(mount_x, max(ay + 3, 1), "┃", C_AP)
            c.put(mount_x - 4, 4, "▼ new AP ▼", C_BLUE)

    # glow / sparks around the puck
    if state == "pass" and not ap_absent:
        sparkle = "✦" if blink else "✧"
        c.put(ax - 2, 3, sparkle, C_GREEN)
        c.put(ax + 12, 3, sparkle, C_GREEN)
        c.put(ax - 1, 2, "·", C_GREEN)
        c.put(ax + 11, 2, "·", C_GREEN)
    elif state == "warn":
        c.put(ax - 2, 3, "!" if blink else " ", C_YELLOW)
        c.put(ax + 12, 3, "?" if blink else " ", C_YELLOW)
    elif state == "fail" and fall_y is None:
        sparks = ["✶", "✷", "*", "✸"]
        c.put(ax - 2, 2 + frame % 2, sparks[frame % 4], C_RED)
        c.put(ax + 13, 3 - frame % 2, sparks[(frame + 2) % 4], C_RED)
    elif state == "scanning":
        ring = Style(color="#40c4ff")
        for k in range(2):
            rad = (frame + k * 3) % 6
            c.put(ax - 1 - rad, 3, "(", ring)
            c.put(ax + 11 + rad, 3, ")", ring)

    # ── dumpster (visible after the first failure) ──
    if (scene.dumpster > 0 or state == "fail") and W >= 52:
        falling = state == "fail" and not landed
        shown = scene.dumpster - (1 if falling else 0)
        slam = state == "fail" and landed and t - land_t < 6
        _draw_dumpster(c, ax, max(shown, 0), lid_open=falling, slam=slam, frame=frame, stink=not falling)

    # falling AP (on top of the open dumpster, clipped at the lid)
    if fall_y is not None and not landed:
        shape = (_AP_PUCK, _AP_TILT, _AP_FLIP, _AP_TILT)[(t // 2) % 4]
        fy = int(fall_y)
        led, led_style = _led_strip("fail", frame)
        for r, row in enumerate(shape):
            if fy + r < lid_y:
                row = row.replace("LLLLLLLLL", led)
                c.put(ax, fy + r, row, C_RED)
        for dx_ in (2, 5, 8):
            c.put(ax + dx_, fy - 1, "'", C_DIM)

    # ── goat ──
    _draw_goat(c, gxa, gya, art, eyes, mouth, body)

    # decorations around the goat
    if state == "thinking":
        tap = (frame // 3) % 2 == 0
        c.put(gxa + 11, gya + 1, "▄▄" if tap else "▀▄", C_HOOF)
        if (frame // 2) % 2 == 0:
            c.put(gxa + 9, gya, "~", C_SPARK)
            c.put(head_x + 6, gya, "~", C_SPARK)
            c.put(gxa + 8, gya + 2, "∿", C_SPARK)
        else:
            c.put(gxa + 10, gya - 1, "~", C_SPARK)
            c.put(head_x + 7, gya + 1, "~", C_SPARK)
        c.put(head_x - 1, gya - 1, "✧" if blink else "✦", C_SPARK)
    elif state == "pass":
        if chomping:
            if (t // 2) % 2 == 1:
                c.put(mouth_x + 5, mouth_y + 1, "CHOMP!", C_GREEN)
        else:
            hy = gya - 1 - (frame % 3)
            c.put(head_x + 6, hy, "♥", Style(color="#ff4081", bold=True))
            if frame % 6 < 3:
                c.put(head_x - 4, hy + 1, "♥", Style(color="#ff4081", bold=True))
            if blink:
                c.put(head_x + 8, gya + 4, "BAAA!", C_GREEN)
    elif state == "warn":
        c.put(head_x + 8, gya + 4, "¯\\_(ツ)_/¯", C_YELLOW)
    elif state == "fail":
        if dx:
            c.put(head_x + 7, gya + 3, "✶ bonk", C_RED)
        if t >= FAIL_WOBBLE:
            c.put(mouth_x + 5, mouth_y, "BAAAAA" + "a" * (3 + frame % 4) + "d!", C_RED)
        c.put(head_x + 3, gya + 3 + (frame % 2), "'", Style(color="#40c4ff"))  # tear
    elif state == "scanning":
        c.put(head_x + 1, gya - 1, "◜◝◞◟"[frame % 4], C_BLUE)

    # speech bubble: line 1 = AP ID (or message), then the quip
    lab = scene.label
    if scene.message:
        first = scene.message
    elif state == "scanning":
        first = "scanning" + "." * (1 + frame // 3 % 3)
    elif state == "thinking":
        first = f"{lab}? · {scene.step_label}" if scene.step_label else f"{lab}?"
    else:
        first = lab
    bubble_max = max(min(lx - 2, 46), 16)
    quip_lines = _wrap2(scene.quip, bubble_max - 4) if scene.quip else []
    lines = ([first] if first else []) + quip_lines
    styles = ([C_BUBBLE_TXT] if first else []) + [C_QUIP, C_QUIP]
    _bubble(c, 1, gya, lines, styles, tail_x=head_x - 3, max_w=bubble_max)
    return c


# ── widget ─────────────────────────────────────────────────────────────────
class GoatWidget(Widget):
    """Animated goat + ceiling AP. Feed it via set_target / set_state / set_done."""

    DEFAULT_CSS = """
    GoatWidget { height: 1fr; min-height: 14; }
    """

    FPS = 10
    QUIP_EVERY = 55          # frames between quip rotations in long states
    HOLD = {"fail": 34, "pass": 24, "warn": 16}

    def __init__(self, *args, seed: Optional[int] = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.scene = Scene()
        self.frame = 0
        self.quips = QuipPicker(seed)
        self.quip_bucket: Optional[str] = None   # e.g. "setup": overrides the idle/done bucket
        self.scene.quip = self.quips.pick("idle")
        self._queue: list[tuple[str, Any]] = []
        self._hold = 0
        self._quip_t = 0
        self._bssid: Optional[str] = None

    def on_mount(self) -> None:
        self.set_interval(1 / self.FPS, self._tick)

    # public API (queued so short-lived states finish their animation)
    def set_target(self, target) -> None:
        self._queue.append(("target", target))
        self._drain()

    def set_state(self, state: str, step_label: Optional[str] = None, fail_step: Optional[str] = None,
                  detail: str = "", message: str = "") -> None:
        self._queue.append(("state", (state, step_label, fail_step, detail, message)))
        self._drain()

    def flush(self) -> None:
        """Apply everything queued immediately (tests / shutdown)."""
        self._hold = 0
        while self._queue:
            self._apply(*self._queue.pop(0))
            self._hold = 0
        self.refresh()

    # internals
    def _drain(self) -> None:
        while self._queue and self._hold <= 0:
            kind, payload = self._queue.pop(0)
            self._apply(kind, payload)
        self.refresh()

    def _apply(self, kind: str, payload: Any) -> None:
        sc = self.scene
        if kind == "target":
            target = payload
            if target is None:
                sc.label = sc.vendor = sc.band_info = ""
                return
            new_label = target.label
            if target.bssid != self._bssid or sc.ap_gone:
                sc.arrive_t = 0
            self._bssid = target.bssid
            sc.ap_gone = False
            sc.label = new_label
            sc.vendor = target.vendor or "unknown vendor"
            width = f" {target.chan_width_mhz}MHz" if target.chan_width_mhz else ""
            sc.band_info = f"{target.band.value}G ch{target.channel}{width}"
            return
        state, step_label, fail_step, detail, message = payload
        prev = sc.state
        if prev == "fail" and state != "fail":
            sc.ap_gone = True     # it's in the dumpster now
        if step_label is not None:
            sc.step_label = step_label
        sc.message = message
        if state != prev:
            sc.state = state
            sc.state_t = 0
            self._quip_t = 0
            if state == "fail":
                sc.dumpster += 1
                sc.quip = self.quips.fail(fail_step, detail)
            else:
                sc.quip = self.quips.pick(self._bucket(state))
        if state in TERMINAL:
            hold = self.HOLD[state]
            pending_terminal = sum(1 for k, p in self._queue if k == "state" and p[0] in TERMINAL)
            if pending_terminal > 3:
                hold = 4
            self._hold = hold

    def _bucket(self, state: str) -> str:
        return self.quip_bucket if self.quip_bucket and state in ("idle", "done") else state

    def _tick(self) -> None:
        self.frame += 1
        sc = self.scene
        sc.state_t += 1
        sc.arrive_t += 1
        self._quip_t += 1
        if self._hold > 0:
            self._hold -= 1
        if self._queue and self._hold <= 0:
            self._drain()
        if sc.state in ("idle", "scanning", "thinking", "done") and self._quip_t >= self.QUIP_EVERY:
            self._quip_t = 0
            sc.quip = self.quips.pick(self._bucket(sc.state))
        self.refresh()

    def render(self) -> Text:
        return render_frame(self.size.width, self.size.height, self.frame, self.scene).to_text()
