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

Themes (Scene.theme, toggled with D / S / G in the app) swap the creature:

    goat   the default, exactly as above
    dino   a stegosaurus. Thinks with its back plates (they light up), beams from the
           plates, chomps the signal. On fail it turns round, reverses up to the AP
           (beep beep), swings its spiked tail (thagomizer) and SLAPS the AP off the
           ceiling; the AP tumbles into the dumpster.
    sheep  a woolly sheep with an `l34n` name tag on its collar; behaves like the goat

`render_frame(width, height, frame, scene)` is a pure function so frames can be
eyeballed / tested without a running app; GoatWidget ticks frames, queues
updates so short states still get to finish their animation, and picks quips.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Optional

from rich.style import Style
from rich.text import Text
from textual.binding import Binding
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

THEMES = ("goat", "dino", "sheep")

# ── stegosaurus art ────────────────────────────────────────────────────────
# Half-block pixel art (two pixels per cell, stacked), facing right, 30 x 18 px = 30 x 9 cells.
#   p/P plates (two shades, alternating rows of plates)   g body   G shading   b belly
#   t tail   s thagomizer spikes   f feet   . empty
# Body rows 0-13 plus a leg variant (rows 14-17). Turned round to slap, the t/s pixels are
# left out and the tail is drawn procedurally so it can swing up to the ceiling.
_STEGO_BODY = [
    "..............P...............",
    ".............PPP..p...........",
    "..........p..PPP.ppp..........",
    ".........ppp.PPP.ppp..........",
    ".........pppPPPPPppp..P.......",
    ".........pppPPPPPppp.PPP......",
    ".......PpppppPPPpppppPPP......",
    "..s...PPPpgggggggggggPPP......",
    "s..s..PPgggggggggggggggPPp....",
    ".s..s.gggGgggGgggGgggGggppp...",
    "..s.tgggggggggggggggggggggggg.",
    "..tttggggggGgggGgggGgggggggggg",
    "tttttgggggbbbbbbbbbbbggggggggg",
    ".s.s..ggbbbbbbbbbbbbbbbg..bbb.",
]
_STEGO_LEGS = {
    "stand": ["s.s....GGggg......GGggg.......",
              ".s.....GGggg......GGggg.......",
              ".......GGggg......GGggg.......",
              ".......fffff......fffff......."],
    "walk": ["s.s...GG..ggg......GGggg......",
             ".s....GG..ggg......GGggg......",
             "......GG..ggg......GGggg......",
             "......ff..fff......fffff......"],
    "jump": ["s.s....GGggg......GGggg.......",
             ".s.....GGggg......GGggg.......",
             ".......fffff......fffff.......",
             ".............................."],
    "stomp": ["s.s....GGggg......GG.ggg......",
              ".s.....GGggg......GG.fff......",
              ".......GGggg......GG..........",
              ".......fffff......ff.........."],
    "think": ["s.s....GGggg......GG.gggggff..",   # front foot up at the chin
              ".s.....GGggg......GG.gg.......",
              ".......GGggg......GG..........",
              ".......fffff......ff.........."],
    "think2": ["s.s....GGggg......GG.ggggg....",  # ... tap tap
               ".s.....GGggg......GG.gg...ff..",
               ".......GGggg......GG..........",
               ".......fffff......ff.........."],
}
D_ART_W = len(_STEGO_BODY[0])
D_ART_H = (len(_STEGO_BODY) + 4) // 2          # cells
D_EYE = (27, 5)                                 # cell (x, row) of the eye
D_MOUTH = ((27, 12), (28, 12), (29, 12))        # pixels along the mouth line
D_RUMP = (25, 11)                               # turned round: first tail pixel (mirrored x, py)

_PAL = {"p": "#ff7043", "P": "#e64a19", "g": "#8bc34a", "G": "#558b2f", "b": "#c5e1a5",
        "t": "#8bc34a", "s": "#fff3e0", "f": "#795548", "m": "#33691e", "r": "#d50000"}
_PAL_ANGRY = dict(_PAL, p="#ff1744", P="#b71c1c", g="#9ccc65", t="#9ccc65", m="#b71c1c")
_GLOW = {"p": "#18ffff", "P": "#00b8d4"}
C_DINO = Style(color=_PAL["g"], bold=True)
C_DINO_ANGRY = Style(color=_PAL_ANGRY["g"], bold=True)
C_SPIKE = Style(color=_PAL["s"], bold=True)

# dino fail sequence (frames @10 fps): stomp, turn + reverse to the AP, wind up, THWACK
D_TURN = 5                 # stomping until then
D_BACK = 6                 # frames spent reversing toward the AP
D_WIND = D_TURN + D_BACK   # tail cocked low
D_SWING = D_WIND + 2       # tail mid-swing
D_HIT = D_SWING + 1        # tail meets AP: AP launched
D_V0 = 1.0                 # AP launch: upward speed (rows/frame) ...
D_G = 0.35                 # ... and gravity
D_DRIFT = 4                # columns the AP sails out to the right before dropping in
D_ROAR = 8                 # frames of roaring at the dumpster before walking home
D_HOME = 6                 # frames to walk home

# ── sheep art ──────────────────────────────────────────────────────────────
# Facing right. E = eye, M = mouth, # = hoof, H = raised hoof, * = tail.
# The name tag "[l34n]" hangs from the collar (=o=) in every pose.
C_WOOL = Style(color="#f5f5f5", bold=True)
C_WOOL_SHADE = Style(color="#cfd8dc")
C_FACE = Style(color="#bcaaa4", bold=True)
C_COLLAR = Style(color="#ff5252", bold=True)
C_TAG = Style(color="#1a1a1a", bgcolor="#ffd54f", bold=True)
C_TAG_EDGE = Style(color="#ffd54f", bold=True)
C_SHEEP_ANGRY = Style(color="#ffcdd2", bold=True)
SHEEP_TAG = "l34n"

_SHEEP_STAND = [
    r"                 ,,,,,     ",
    r"   .-~~-.-~~-.  {@@@@@}    ",
    r" .(%%%%%%%%%%%)~( E E )~   ",
    r"(%%%%%%%%%%%%%%%) \ M /    ",
    r"*(%%%%%%%%%%%%%)  \_/     ",
    r" (%%%%%%%%%%%%%) ==o==     ",
    r"  `-~~-.-~~-.-'  [l34n]    ",
    r"    ||  ||   ||  ||        ",
    r"    ##  ##   ##  ##        ",
]

_SHEEP_THINK = [  # right front leg raised, hoof on the temple
    r"               HH,,,,,     ",
    r"   .-~~-.-~~-./ {@@@@@}    ",
    r" .(%%%%%%%%%%/)~( E E )~   ",
    r"(%%%%%%%%%%%/%%%) \ M /    ",
    r"*(%%%%%%%%%%%%%)  \_/     ",
    r" (%%%%%%%%%%%%%) ==o==     ",
    r"  `-~~-.-~~-.-'  [l34n]    ",
    r"    ||  ||   ||            ",
    r"    ##  ##   ##            ",
]

_SHEEP_JUMP = [  # airborne: legs tucked
    r"                 ,,,,,     ",
    r"   .-~~-.-~~-.  {@@@@@}    ",
    r" .(%%%%%%%%%%%)~( E E )~   ",
    r"(%%%%%%%%%%%%%%%) \ M /    ",
    r"*(%%%%%%%%%%%%%)  \_/     ",
    r" (%%%%%%%%%%%%%) ==o==     ",
    r"  `-~~-.-~~-.-'  [l34n]    ",
    r"    \\  //   \\  //        ",
    r"     #  #     #  #         ",
]

_SHEEP_SHRUG = [
    r"                 ,,,,,     ",
    r"   .-~~-.-~~-.\_{@@@@@}_/  ",
    r" .(%%%%%%%%%%%)~( E E )~   ",
    r"(%%%%%%%%%%%%%%%) \ M /    ",
    r"*(%%%%%%%%%%%%%)  \_/     ",
    r" (%%%%%%%%%%%%%) ==o==     ",
    r"  `-~~-.-~~-.-'  [l34n]    ",
    r"    ||  ||   ||  ||        ",
    r"    ##  ##   ##  ##        ",
]

_SHEEP_BUTT = [  # head lowered, charging right
    r"                           ",
    r"   .-~~-.-~~-.   ,,,,,     ",
    r" .(%%%%%%%%%%%) {@@@@@}    ",
    r"(%%%%%%%%%%%%%%%)( E E )~  ",
    r"*(%%%%%%%%%%%%%) \ M /     ",
    r" (%%%%%%%%%%%%%)==o=_/     ",
    r"  `-~~-.-~~-.-'  [l34n]    ",
    r"   //  //   \\  \\         ",
    r"   ##  ##    ##  ##        ",
]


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
    theme: str = "goat"      # goat | dino | sheep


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


# ── poses ──────────────────────────────────────────────────────────────────
@dataclass
class Pose:
    art: list[str]
    eyes: str
    mouth: str
    body: Style
    dx: int = 0
    dy: int = 0
    chomping: bool = False
    mirror: bool = False          # dino: turned round (facing left) to slap with its tail
    tail: Optional[str] = None    # dino, mirrored: tail phase (rest/wind/swing/hit/follow)


def _ruminant_pose(state: str, t: int, frame: int, stand, think, jump, shrug, butt, angry: Style,
                   body: Style):
    """-> art, eyes, mouth, body style, dx, dy, chomping"""
    blink = (frame // 4) % 2 == 0
    eyes, mouth = "oo", ("w" if frame % 6 < 3 else "~")
    art = stand
    dx = dy = 0
    chomping = False
    if state in ("idle", "scanning"):
        eyes = ["oo", "◔◔", "oo", "◑◑"][(frame // 10) % 4]
        if frame % 37 in (0, 1):
            eyes = "--"
    elif state == "thinking":
        art = think
        eyes = "◔◔" if (frame // 6) % 2 == 0 else "◕◕"
        mouth = "~" if (frame // 3) % 2 else "-"
    elif state == "pass":
        if t < 14:
            chomping = True
            mouth = "O" if (t // 2) % 2 == 0 else "w"
            eyes = "◕◕"
        else:
            jumping = (frame // 3) % 2 == 0
            art = jump if jumping else stand
            dy = -1 if jumping else 0
            eyes, mouth = "^^", "D"
    elif state == "warn":
        art, eyes, mouth = shrug, "--", "_"
    elif state == "fail":
        if t < FAIL_WOBBLE + 4:
            bonk = (frame // 3) % 2 == 0
            art = butt if bonk else stand
            dx = 1 if bonk else 0
            eyes, mouth = ("><" if bonk else "ಠಠ"), "n"
        else:
            eyes, mouth = ("ಠಠ" if blink else "><"), "O"   # yelling
        body = angry
    elif state == "done":
        eyes, mouth = "^^", "w"
    return art, eyes, mouth, body, dx, dy, chomping


def _goat_pose(state: str, t: int, frame: int):
    """-> art, eyes, mouth, body style, dx, dy, chomping"""
    return _ruminant_pose(state, t, frame, _GOAT_STAND, _GOAT_THINK, _GOAT_JUMP, _GOAT_SHRUG, _GOAT_BUTT,
                          Style(color="#ffcdd2", bold=True), C_GOAT)


def _sheep_pose(state: str, t: int, frame: int, **_: Any) -> Pose:
    return Pose(*_ruminant_pose(state, t, frame, _SHEEP_STAND, _SHEEP_THINK, _SHEEP_JUMP, _SHEEP_SHRUG,
                                _SHEEP_BUTT, C_SHEEP_ANGRY, C_WOOL))


def _dino_tail_phase(t: int) -> str:
    if t < D_WIND:
        return "rest"
    if t < D_SWING:
        return "wind"
    if t < D_HIT:
        return "swing"
    if t < D_HIT + 2:
        return "hit"
    if t < D_HIT + 4:
        return "follow"
    return "rest"


def _dino_pose(state: str, t: int, frame: int, reach: int = 0, land_t: int = 0) -> Pose:
    """Pose.art is a leg variant of _STEGO_LEGS; eyes is one glyph."""
    blink = (frame // 4) % 2 == 0
    eyes, mouth = "o", ("w" if frame % 6 < 3 else "~")
    if state in ("idle", "scanning"):
        eyes = ["o", "◔", "o", "◑"][(frame // 10) % 4]
        if frame % 37 in (0, 1):
            eyes = "-"
        return Pose("stand", eyes, mouth, C_DINO)
    if state == "thinking":
        return Pose("think" if (frame // 3) % 2 == 0 else "think2", "◔" if (frame // 6) % 2 == 0 else "◕",
                    "~" if (frame // 3) % 2 else "-", C_DINO)
    if state == "pass":
        if t < 14:
            return Pose("stand", "◕", "O" if (t // 2) % 2 == 0 else "w", C_DINO, chomping=True)
        jumping = (frame // 3) % 2 == 0
        return Pose("jump" if jumping else "stand", "^", "D", C_DINO, dy=-1 if jumping else 0)
    if state == "warn":
        return Pose("stand", "-", "_", C_DINO)
    if state == "fail":
        if t < D_TURN:                                   # stomp stomp
            stomp = (frame // 3) % 2 == 0
            return Pose("stomp" if stomp else "stand", ">" if stomp else "ಠ", "n", C_DINO_ANGRY,
                        dx=1 if stomp else 0)
        roaring = t >= land_t
        eyes = ("ಠ" if blink else ">") if roaring else "ಠ"
        mouth = "O" if roaring else "n"
        home_t = land_t + D_ROAR
        if t < home_t:                                   # turned round: reverse, wind up, THWACK
            k = min(1.0, (t - D_TURN + 1) / D_BACK)
            walking = k < 1 and t % 2 == 0
            return Pose("walk" if walking else "stand", eyes, mouth, C_DINO_ANGRY,
                        dx=round(reach * (1 - (1 - k) ** 2)), mirror=True, tail=_dino_tail_phase(t))
        if t < home_t + D_HOME:                          # stomp back home
            k = (t - home_t + 1) / D_HOME
            return Pose("walk" if t % 2 == 0 else "stand", eyes, mouth, C_DINO_ANGRY,
                        dx=round(reach * (1 - k)), mirror=True, tail="rest")
        return Pose("stand", eyes, "O", C_DINO_ANGRY)
    if state == "done":
        return Pose("stand", "^", "w", C_DINO)
    return Pose("stand", eyes, mouth, C_DINO)


# ── creature drawing ───────────────────────────────────────────────────────
class _Pixels:
    """Half-block pixel layer: (x, py) -> colour, py = 2 * row (+1 = bottom half of the cell)."""

    def __init__(self) -> None:
        self.px: dict[tuple[int, int], str] = {}

    def set(self, x: int, py: int, color: str) -> None:
        self.px[(x, py)] = color

    def blit(self, c: Canvas) -> None:
        for x, y in sorted({(x, py // 2) for x, py in self.px}):
            top, bot = self.px.get((x, 2 * y)), self.px.get((x, 2 * y + 1))
            if top and top == bot:
                c.put(x, y, " ", Style(bgcolor=top))       # solid cell: no gaps between rows
            elif top and bot:
                c.put(x, y, "▀", Style(color=top, bgcolor=bot))
            elif top:
                c.put(x, y, "▀", Style(color=top))
            elif bot:
                c.put(x, y, "▄", Style(color=bot))


def _draw_dino(c: Canvas, px: _Pixels, gx: int, gy: int, pose: Pose, frame: int,
               glow: Optional[int] = None) -> None:
    """Stegosaurus into the pixel layer (pose.art = leg variant); the eye goes on the canvas after
    the blit. mirror: facing left, without the t/s tail pixels (drawn separately while it swings).
    glow: plates light up around this column (thinking)."""
    angry = pose.body is C_DINO_ANGRY
    pal = _PAL_ANGRY if angry else _PAL
    rows = _STEGO_BODY + _STEGO_LEGS.get(pose.art, _STEGO_LEGS["stand"])

    def fx(i: int) -> int:
        return gx + (D_ART_W - 1 - i if pose.mirror else i)

    for py, line in enumerate(rows):
        for i, ch in enumerate(line):
            if ch == "." or (pose.mirror and ch in "ts"):
                continue
            col = pal[ch]
            if glow is not None and ch in "pP" and abs(i - glow) <= 1:
                col = _GLOW[ch]
            px.set(fx(i), 2 * gy + py, col)
    if pose.mouth in "OD":                    # wide open
        mouth, col = D_MOUTH, pal["r"]
    elif pose.mouth == "~":
        mouth, col = D_MOUTH[2:], pal["m"]
    else:
        mouth, col = D_MOUTH[1:], pal["m"]
    for mx, my in mouth:
        px.set(fx(mx), 2 * gy + my, col)


def _dino_eye(c: Canvas, gx: int, gy: int, pose: Pose) -> None:
    angry = pose.body is C_DINO_ANGRY
    ex, ey = D_EYE
    x = gx + (D_ART_W - 1 - ex if pose.mirror else ex)
    c.put(x, gy + ey, pose.eyes[:1], Style(color="#d50000" if angry else "#102010", bold=True,
                                           bgcolor=(_PAL_ANGRY if angry else _PAL)["g"]))


def _draw_sheep(c: Canvas, gx: int, gy: int, art: list[str], eyes: str, mouth: str, body: Style) -> None:
    eye_i = 0
    for r, line in enumerate(art):
        tag = line.find("[" + SHEEP_TAG + "]")
        collar = line.find("=o=")
        for i, ch in enumerate(line):
            if ch == " ":
                continue
            st = body
            if tag >= 0 and tag <= i < tag + len(SHEEP_TAG) + 2:
                st = C_TAG if ch not in "[]" else C_TAG_EDGE
                ch = {"[": "▐", "]": "▌"}.get(ch, ch)
            elif collar >= 0 and collar - 2 <= i < collar + 5 and ch in "=o":
                st = C_COLLAR
                ch = "●" if ch == "o" else "━"
            elif ch == "E":
                ch, st = eyes[min(eye_i, len(eyes) - 1)], C_EYE
                eye_i += 1
            elif ch == "M":
                ch, st = mouth, (C_RED if mouth in "Oo" else C_FACE)
            elif ch == "#":
                ch, st = "▀", C_HOOF
            elif ch == "H":
                ch, st = "▄", C_HOOF
            elif ch == "*":
                ch, st = "o", C_WOOL_SHADE
            elif ch == "%":
                ch, st = "@", C_WOOL_SHADE
            elif ch == "@":
                st = C_WOOL
            elif ch == "|":
                st = C_FACE
            elif ch in "\\/_" and i >= 16:
                st = C_FACE
            elif ch in "~" and i >= 16:
                st = C_FACE
            c.put(gx + i, gy + r, ch, st)


# ── creatures ──────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Creature:
    key: str
    name: str                     # panel title: "the goat"
    emoji: str
    width: int                    # art width (+ padding): keeps the AP clear of it
    height: int
    head: tuple[int, int]         # top of the head (decorations hang off it)
    mouth: tuple[int, int]
    beam: tuple[int, int]         # where outgoing Wi-Fi arcs start
    chomp: tuple[int, int]        # where returning arcs end
    tap: tuple[int, int]          # raised hoof/foot while thinking
    speak_x: int                  # speech bubble tail
    cheer: str
    bonk: str
    yell: Callable[[int], str]
    fail_hold: int                # frames a failure holds the stage


def _baaad(frame: int) -> str:
    return "BAAAAA" + "a" * (3 + frame % 4) + "d!"


def _rawr(frame: int) -> str:
    return "RAAAW" + "R" * (2 + frame % 4) + "!"


CREATURES: dict[str, Creature] = {
    "goat": Creature("goat", "goat", "🐐", GOAT_W, GOAT_H, (HEAD_X, HEAD_Y), (MOUTH_X, MOUTH_Y),
                     (HEAD_X + 6, HEAD_Y), (MOUTH_X + 4, MOUTH_Y), (11, 1), HEAD_X - 3,
                     "BAAA!", "✶ bonk", _baaad, 34),
    "dino": Creature("dino", "stegosaurus", "🦕", D_ART_W, D_ART_H, (27, 5), (29, 6),
                     (15, 0), (31, 6), (26, 7), 11,
                     "RAWR!", "✶ stomp", _rawr, 40),
    "sheep": Creature("sheep", "sheep", "🐑", 27, len(_SHEEP_STAND), (19, 1), (20, 3),
                      (25, 1), (24, 3), (15, 0), 16,
                      "BAAA!", "✶ bonk", _baaad, 34),
}


def creature(theme: Optional[str]) -> Creature:
    return CREATURES.get(theme or "goat") or CREATURES["goat"]


THEME_ACCENT = {"goat": "#ffd54f", "dino": "#9ccc65", "sheep": "#eceff1"}

# shift+D / shift+S / shift+G, on the App and on every modal (modals cut the App's bindings off).
# Never priority: a capital letter typed into an Input stays in the Input.
THEME_BINDINGS = [
    Binding("D", "app.creature('dino')", "Dino mode (D again: goat)", show=False),
    Binding("S", "app.creature('sheep')", "Sheep mode (S again: goat)", show=False),
    Binding("G", "app.creature('goat')", "Goat mode", show=False),
]


def app_theme(node: Any) -> str:
    """The app-wide creature theme (GoatFiApp.creature, toggled with D / S / G); goat by default."""
    try:
        theme = getattr(node.app, "creature", "goat")
    except Exception:  # noqa: BLE001 - no app (unit tests, plain console)
        return "goat"
    return theme if theme in THEMES else "goat"


def brand_style(theme: str) -> str:
    """Style of the ' <emoji> GoatFi ' label in the top bars."""
    return f"bold #000000 on {THEME_ACCENT.get(theme, THEME_ACCENT['goat'])}"


def _creature_pose(cr: Creature, state: str, t: int, frame: int, reach: int, land_t: int) -> Pose:
    if cr.key == "dino":
        return _dino_pose(state, t, frame, reach=reach, land_t=land_t)
    if cr.key == "sheep":
        return _sheep_pose(state, t, frame)
    return Pose(*_goat_pose(state, t, frame))


# ── dino tail slap ─────────────────────────────────────────────────────────
def _dino_tip(ax: int) -> tuple[int, int]:
    """Pixel (x, py) where the tail tip meets the hanging AP: its bottom-left edge."""
    return ax + 2, 9


def _dino_reach(ax: int, gya: int) -> int:
    """How far the stego reverses so its swung tail meets the AP on a diagonal, clear of the bin."""
    tip_x, tip_py = _dino_tip(ax)
    rise = max(2 * gya + D_RUMP[1] - tip_py, 2)
    base_x = min(tip_x - round(rise * 0.9), ax - 4)
    return max(0, base_x - (2 + D_RUMP[0]))


def _slap_land_k(lid_y: int) -> int:
    """Frames from THWACK until the AP is in the dumpster (y = 2 - V0 k + G k^2 >= lid_y)."""
    d = max(lid_y - 2, 0)
    return max(1, math.ceil((D_V0 + math.sqrt(D_V0 * D_V0 + 4 * D_G * d)) / (2 * D_G)))


def _bezier(p0: tuple[int, int], p1: tuple[float, float], p2: tuple[int, int]) -> list[tuple[int, int]]:
    n = 3 * (abs(p2[0] - p0[0]) + abs(p2[1] - p0[1])) + 2
    out: list[tuple[int, int]] = []
    for i in range(n + 1):
        u = i / n
        x = (1 - u) ** 2 * p0[0] + 2 * (1 - u) * u * p1[0] + u * u * p2[0]
        y = (1 - u) ** 2 * p0[1] + 2 * (1 - u) * u * p1[1] + u * u * p2[1]
        p = (round(x), round(y))
        if not out or out[-1] != p:
            out.append(p)
    return out


def _draw_tail(px: _Pixels, base: tuple[int, int], tip: tuple[int, int], pal: dict[str, str]) -> None:
    """Pixel tail from the rump to tip (thick at the root, curving up under the tip), thagomizer on the end."""
    bx, by = base
    tx, ty = tip
    ctrl = (tx, by) if ty < by - 2 else ((bx + tx) / 2, max(by, ty))
    pts = _bezier(base, ctrl, tip)
    n = len(pts)
    for i, (x, y) in enumerate(pts):
        px.set(x, y, pal["t"])
        if i < n * 0.55:
            px.set(x, y + 1, pal["t"])
            if i < n * 0.25:
                px.set(x, y - 1, pal["t"])
    a = pts[max(n - 5, 0)]
    dx, dy = tx - a[0], ty - a[1]
    ln = math.hypot(dx, dy) or 1.0
    ux, uy = dx / ln, dy / ln
    nx, ny = -uy, ux
    for back in (0, 3):                     # two pairs of spikes, splayed out and toward the tip
        ox, oy = tx - ux * back, ty - uy * back
        for side in (1, -1):
            for k in (1, 2, 3):
                px.set(round(ox + (side * nx + 0.6 * ux) * k), round(oy + (side * ny + 0.6 * uy) * k), pal["s"])


# ── main entry ─────────────────────────────────────────────────────────────
@dataclass
class _Ctx:
    """Everything the per-creature decorations need about the current frame."""
    c: Canvas
    cr: Creature
    state: str
    t: int
    frame: int
    blink: bool
    pose: Pose
    gxa: int
    gya: int
    head_x: int
    head_y: int
    mouth_x: int
    mouth_y: int
    ax: int
    floor_y: int
    reach: int
    land_t: int
    tail_tip: Optional[tuple[int, int]] = None   # dino: pixel (x, py) of the swinging tail's tip


def _decor_ruminant(x: _Ctx) -> None:
    """Goat / sheep: hoof tap + sparkles, CHOMP + hearts, shrug, bonk + yell + tear, radar."""
    c, cr, state, t, frame, blink = x.c, x.cr, x.state, x.t, x.frame, x.blink
    gya, head_x, mouth_x, mouth_y = x.gya, x.head_x, x.mouth_x, x.mouth_y
    tx, ty = x.gxa + cr.tap[0], gya + cr.tap[1]
    if state == "thinking":
        tap = (frame // 3) % 2 == 0
        c.put(tx, ty, "▄▄" if tap else "▀▄", C_HOOF)
        if (frame // 2) % 2 == 0:
            c.put(tx - 2, ty - 1, "~", C_SPARK)
            c.put(head_x + 6, gya, "~", C_SPARK)
            c.put(tx - 3, ty + 1, "∿", C_SPARK)
        else:
            c.put(tx - 1, ty - 2, "~", C_SPARK)
            c.put(head_x + 7, gya + 1, "~", C_SPARK)
        c.put(head_x - 1, gya - 1, "✧" if blink else "✦", C_SPARK)
    elif state == "pass":
        if x.pose.chomping:
            if (t // 2) % 2 == 1:
                c.put(mouth_x + 5, mouth_y + 1, "CHOMP!", C_GREEN)
        else:
            hy = gya - 1 - (frame % 3)
            c.put(head_x + 6, hy, "♥", Style(color="#ff4081", bold=True))
            if frame % 6 < 3:
                c.put(head_x - 4, hy + 1, "♥", Style(color="#ff4081", bold=True))
            if blink:
                c.put(head_x + 8, gya + 4, cr.cheer, C_GREEN)
    elif state == "warn":
        c.put(head_x + 8, gya + 4, "¯\\_(ツ)_/¯", C_YELLOW)
    elif state == "fail":
        if x.pose.dx:
            c.put(head_x + 7, gya + 3, cr.bonk, C_RED)
        if t >= FAIL_WOBBLE:
            c.put(mouth_x + 5, mouth_y, cr.yell(frame), C_RED)
        c.put(head_x + 3, gya + 3 + (frame % 2), "'", Style(color="#40c4ff"))  # tear
    elif state == "scanning":
        c.put(head_x + 1, gya - 1, "◜◝◞◟"[frame % 4], C_BLUE)


def _decor_dino(x: _Ctx) -> None:
    """Stegosaurus: sparks off the plates, CHOMP + hearts, shrug, and the tail slap."""
    c, cr, state, t, frame, blink, p = x.c, x.cr, x.state, x.t, x.frame, x.blink, x.pose
    gxa, gya = x.gxa, x.gya
    if state == "thinking":
        for k, (px_, py_) in enumerate(((14, -1), (18, -1), (10, 0), (22, 1))):
            if (frame + k) % 4 == 0:
                c.put(gxa + px_, gya + py_, "✧" if blink else "✦", C_SPARK)
            elif (frame + k) % 4 == 2:
                c.put(gxa + px_ + 1, gya + py_, "~", C_SPARK)
    elif state == "pass":
        if p.chomping:
            if (t // 2) % 2 == 1:
                c.put(gxa + 31, gya + 7, "CHOMP!", C_GREEN)
        else:
            hy = gya - 1 - (frame % 3)
            c.put(gxa + 15, hy, "♥", Style(color="#ff4081", bold=True))
            if frame % 6 < 3:
                c.put(gxa + 9, hy + 1, "♥", Style(color="#ff4081", bold=True))
            if blink:
                c.put(gxa + 31, gya + 4, cr.cheer, C_GREEN)
    elif state == "warn":
        c.put(gxa + 31, gya + 4, "¯\\_(ツ)_/¯", C_YELLOW)
    elif state == "scanning":
        c.put(gxa + 15, gya - 1, "◜◝◞◟"[frame % 4], C_BLUE)
    elif state == "fail":
        _decor_dino_fail(x)


def _decor_dino_fail(x: _Ctx) -> None:
    """Facing right: stomp, then (home again) roar. Turned round: beep beep, the tail, THWACK."""
    c, cr, t, frame, blink, p = x.c, x.cr, x.t, x.frame, x.blink, x.pose
    gxa, gya, ax = x.gxa, x.gya, x.ax
    if not p.mirror:
        if t < D_TURN:
            if p.dx:
                c.put(gxa + 31, gya + 5, cr.bonk, C_RED)
                c.put(gxa + 20, x.floor_y - 1, "'", C_DIM)
        else:
            c.put(gxa + 31, gya + 5, cr.yell(frame), C_RED)
        return
    if x.tail_tip is not None and p.tail == "hit":
        tx, ty = x.tail_tip[0], x.tail_tip[1] // 2
        c.put(tx - 1, ty, "✶", C_YELLOW)
        c.put(tx + 3, ty, "✸", C_RED)
        c.put(max(ax - 10, 0), 2, "THWACK!", C_YELLOW)
    elif p.tail == "follow":
        c.put(max(ax - 10, 0), 2, "THWACK!", Style(color="#ffd600"))
    elif p.tail in ("wind", "swing"):
        c.put(gxa + D_RUMP[0] + 2, gya + 1, "~whoosh~" if p.tail == "swing" else "...", Style(color="#80deea"))
    if (t - D_TURN + 1) < D_BACK:                       # reversing toward the AP
        if blink or t == D_TURN:
            c.put(gxa + D_RUMP[0] + 1, gya + 2, "beep! beep!", C_YELLOW)
        c.put(gxa - 1 - (t % 3), x.floor_y - 1, "°" if t % 2 else "·", C_DIM)
    if t >= x.land_t:                                   # roar (head is on the left now)
        rawr = cr.yell(frame)
        if gxa >= len(rawr) + 1:
            c.put(gxa - len(rawr) - 1, gya + 5, rawr, C_RED)
        else:
            c.put(gxa, gya + 3, "RAWR!", C_RED)


def render_frame(width: int, height: int, frame: int, scene: Scene) -> Canvas:
    W, H = max(width, 44), max(height, 14)
    c = Canvas(W, H)
    cr = creature(scene.theme)
    state = scene.state if scene.state in STATES else "idle"
    t = scene.state_t
    blink = (frame // 4) % 2 == 0

    # ceiling + floor
    c.put(0, 0, "▀" * W, C_CEIL)
    floor_y = H - 1
    c.put(0, floor_y, "▔" * W, C_FLOOR)
    for gx_ in range(3, W, 11):
        c.put(gx_, floor_y, "ʷ", C_GRASS)

    # geometry (for the goat, min() never bites at W >= 44: ax = max(W - 15, 32))
    ax = min(max(W - 15, cr.width + 8), W - 12)
    mount_x = ax + 5
    _, lid_y = _dumpster_geom(c, ax)
    gy0 = floor_y - cr.height
    slap = cr.key == "dino" and state == "fail"

    # fail sequence. goat/sheep: wobble -> fall -> in the bin.
    # dino: wobble while the stego lines up -> THWACK -> AP sails up/right, tumbles into the bin.
    fall_y: Optional[float] = None
    drift = 0
    landed = False
    if slap:
        land_k = _slap_land_k(lid_y)
        land_t = D_HIT + land_k
        if t >= D_HIT:
            k = t - D_HIT
            fall_y = max(2 - D_V0 * k + D_G * k * k, 1.0)
            landed = k >= land_k
            drift = round(D_DRIFT * math.sin(math.pi * min(k / land_k, 1.0)))
    else:
        land_t = FAIL_WOBBLE + math.ceil(math.sqrt(max(lid_y - 2, 0) / FAIL_GRAVITY))
        if state == "fail" and t >= FAIL_WOBBLE:
            k = t - FAIL_WOBBLE
            fall_y = 2 + FAIL_GRAVITY * k * k
            landed = fall_y >= lid_y
    ap_absent = scene.ap_gone or landed

    reach = _dino_reach(ax, gy0) if slap else 0
    pose = _creature_pose(cr, state, t, frame, reach, land_t)
    gxa, gya = 2 + pose.dx, gy0 + pose.dy
    head_x, head_y = gxa + cr.head[0], gya + cr.head[1]
    mouth_x, mouth_y = gxa + cr.mouth[0], gya + cr.mouth[1]
    beam_x, beam_y = gxa + cr.beam[0], gya + cr.beam[1]

    # ── arcs (bottom layer) ──
    if state == "thinking":
        _draw_arcs_out(c, _line_points(beam_x, beam_y, ax - 2, 3), frame)
    elif state == "pass" and pose.chomping and not ap_absent:
        _draw_arcs_in(c, _line_points(gxa + cr.chomp[0], gya + cr.chomp[1], ax - 2, 4), t)
    elif state == "warn":
        for i, (x, y) in enumerate(_line_points(beam_x, beam_y, ax - 2, 3)):
            if i % 4 == 0:
                c.put(x, y, "·", C_YELLOW)
    elif state == "fail" and fall_y is None and not pose.mirror:
        pts = _line_points(beam_x, beam_y, ax - 2, 3)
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
        spin = t - D_HIT if slap else t          # the slapped AP starts tumbling from flat
        shape = (_AP_PUCK, _AP_TILT, _AP_FLIP, _AP_TILT)[(spin // 2) % 4]
        fy = int(fall_y)
        led, led_style = _led_strip("fail", frame)
        for r, row in enumerate(shape):
            if fy + r < lid_y:
                row = row.replace("LLLLLLLLL", led)
                c.put(ax + drift, fy + r, row, C_RED)
        for dx_ in (2, 5, 8):
            c.put(ax + drift + dx_, fy - 1, "'", C_DIM)

    # ── the creature ──
    tail_tip: Optional[tuple[int, int]] = None
    if cr.key == "dino":
        px = _Pixels()
        glow = 6 + (frame % 10) * 2 if state == "thinking" else None
        _draw_dino(c, px, gxa, gya, pose, frame, glow=glow)
        if pose.mirror:                      # turned round: the tail swings from the rump
            base = (gxa + D_RUMP[0], 2 * gya + D_RUMP[1])
            hit = _dino_tip(ax)
            tips = {
                "rest": (base[0] + 5, base[1] + 1),
                "wind": (base[0] + 4, min(base[1] + 5, 2 * floor_y - 2)),
                "swing": (base[0] + 8, base[1] - 5),
                "hit": hit,
                "follow": (base[0] + max((hit[0] - base[0]) // 3, 2), hit[1] - 2),
            }
            tail_tip = tips.get(pose.tail or "rest", tips["rest"])
            _draw_tail(px, base, tail_tip, _PAL_ANGRY if pose.body is C_DINO_ANGRY else _PAL)
        px.blit(c)
        _dino_eye(c, gxa, gya, pose)
    elif cr.key == "sheep":
        _draw_sheep(c, gxa, gya, pose.art, pose.eyes, pose.mouth, pose.body)
    else:
        _draw_goat(c, gxa, gya, pose.art, pose.eyes, pose.mouth, pose.body)

    # decorations around it
    ctx = _Ctx(c, cr, state, t, frame, blink, pose, gxa, gya, head_x, head_y, mouth_x, mouth_y,
               ax, floor_y, reach, land_t, tail_tip)
    if cr.key == "dino":
        _decor_dino(ctx)
        if slap and landed and t - land_t < 6 and W >= 52:
            dx_, dy_ = _dumpster_geom(c, ax)
            c.put(dx_ - 7, dy_ - 1, "SLAM!", C_RED)
    else:
        _decor_ruminant(ctx)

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
    _bubble(c, 1, gya, lines, styles, tail_x=gxa + cr.speak_x, max_w=bubble_max)
    return c


# ── widget ─────────────────────────────────────────────────────────────────
def retitle(title: str, theme: str) -> str:
    """Panel title in the theme's words: '🐐 the goat' -> '🦕 the stegosaurus' (emoji + name)."""
    to = creature(theme)
    for cr in CREATURES.values():
        if cr.key != to.key:
            title = title.replace(f"the {cr.name}", f"the {to.name}").replace(cr.emoji, to.emoji)
    return title


class GoatWidget(Widget):
    """Animated goat + ceiling AP. Feed it via set_target / set_state / set_done.
    set_theme("dino" | "sheep" | "goat") swaps the creature (and its quips and panel title)."""

    DEFAULT_CSS = """
    GoatWidget { height: 1fr; min-height: 14; }
    """

    FPS = 10
    QUIP_EVERY = 55          # frames between quip rotations in long states
    HOLD = {"fail": 34, "pass": 24, "warn": 16}

    def __init__(self, *args, seed: Optional[int] = None, theme: str = "goat", **kwargs) -> None:
        super().__init__(*args, **kwargs)
        theme = theme if theme in THEMES else "goat"
        self.scene = Scene(theme=theme)
        self.frame = 0
        self.quips = QuipPicker(seed, theme=theme)
        self.quip_bucket: Optional[str] = None   # e.g. "setup": overrides the idle/done bucket
        self.scene.quip = self.quips.pick("idle")
        self._queue: list[tuple[str, Any]] = []
        self._hold = 0
        self._quip_t = 0
        self._bssid: Optional[str] = None
        self._fail_args: tuple[Optional[str], str] = (None, "")
        self._title_seen: Optional[str] = None

    def on_mount(self) -> None:
        self.set_interval(1 / self.FPS, self._tick)
        theme = getattr(self.app, "creature", None)      # the app's D / S / G choice
        if isinstance(theme, str):
            self.set_theme(theme)

    @property
    def theme_name(self) -> str:
        return self.scene.theme

    def set_theme(self, theme: str) -> None:
        """Swap the creature; the current animation carries on in the new skin."""
        theme = theme if theme in THEMES else "goat"
        if theme != self.scene.theme:
            sc = self.scene
            sc.theme = self.quips.theme = theme
            sc.quip = self.quips.fail(*self._fail_args) if sc.state == "fail" else self.quips.pick(self._bucket(sc.state))
            self._quip_t = 0
        self._retitle()
        self.refresh()

    def _retitle(self) -> None:
        title = self.border_title
        if title:
            new = retitle(title, self.scene.theme)
            if new != title:
                self.border_title = new
        self._title_seen = self.border_title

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
                self._fail_args = (fail_step, detail or "")
                sc.quip = self.quips.fail(fail_step, detail)
            else:
                sc.quip = self.quips.pick(self._bucket(state))
        if state in TERMINAL:
            hold = self.HOLD[state]
            if state == "fail" and sc.theme != "goat":       # the tail slap takes longer
                hold = creature(sc.theme).fail_hold
            pending_terminal = sum(1 for k, p in self._queue if k == "state" and p[0] in TERMINAL)
            if pending_terminal > 3:
                hold = 4
            self._hold = hold

    def _bucket(self, state: str) -> str:
        return self.quip_bucket if self.quip_bucket and state in ("idle", "done") else state

    def _tick(self) -> None:
        if self.border_title != self._title_seen:      # a screen (re)set our title: say it in our words
            self._retitle()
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
