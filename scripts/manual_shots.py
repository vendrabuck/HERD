"""Capture the user manual's real screenshots from a running seeded stack.

The manual under `docs/manual/` drew its screens as HTML mocks, and an audit found about
sixty mocks that did not match the product. This tool replaces a mock with a screenshot
of the real screen, taken by headless Chromium (Playwright) against a seeded stack, and
keeps the numbered pins: `docs/manual/assets/annotate.js` draws marks and pins on any
element inside a `.shot-stage` that carries `data-anno`, so the generated figure places
one transparent box per pin over the image, at the pinned element's recorded position
in percent, and annotate.js draws on those boxes as it does on mock elements (a bracket
or a plain pin here, by the rule under `[[pins]]`).

Usage, from the repo root (or `make manual-screenshots`, `make manual-screenshots-check`):

    python scripts/manual_shots.py            # capture every figure and rewrite its block
    python scripts/manual_shots.py --check    # verify state and selectors, write nothing
    python scripts/manual_shots.py --only user-reservations/detail-modal

The stack's address is `E2E_HOST_BASE_URL` (the Makefile exports it from
`HERD_GATEWAY_BIND`, `make gateway-url`), or `--base-url`. The stack must be seeded
(`make seed`): every figure signs in as a seeded account.

A figure spec is one TOML file, `scripts/manual_shot_specs/<page>/<figure>.toml`; the
figure's id is `<page>/<figure>`, and `<page>` names `docs/manual/<page>.html`. Keys:

- `alt` (required): the image's alt text.
- `user` (required): the account that signs in: `superadmin` (SUPERADMIN_EMAIL and
  SUPERADMIN_PASSWORD from the environment or the repo-root `.env`), or a seeded
  `adminN` or `userN` from `seedtools/catalog.py`. Each account signs in once per run;
  its session is reused for every figure it takes.
- `route` (required): the path the browser opens first, such as `/reservations`.
- `clip` (required): a Playwright selector for the one element the image shows.
- `viewport`: `[width, height]` in CSS pixels, default `[1280, 1000]`; the clip and its
  margin must fit inside it.
- `margin`: CSS pixels of the page kept around the clip element, one number or
  `[top, right, bottom, left]`; default 24. Room for pins that sit outside the element.
- `scale`: device scale factor, default 2 (sharp text on a high-density screen).
- `locale` and `timezone`: default `en-US` and `America/Los_Angeles`, so dates read
  the same on every host.
- `css`: a style sheet added after the steps, before anything is measured; for chrome
  only (a flat backdrop behind a dialog), never to change what the product shows.
- `[[steps]]`: read-only steps that reach the state, in order. `action` is one of
  `click` (`selector`; with `until`, click again, at most `max` times, default 10,
  until the `until` selector matches, the way to page through a list), `hover`
  (`selector`), `expect` (`selector`: wait until it is visible; the way a spec states
  the seeded state it needs), `goto` (`route`), or `press` (`key`).
- `[[pins]]`: `n` (the legend number), `selector` (looked up INSIDE the clip element and
  matching exactly one element), `mark` (`bracket` or `pin`; left out, the element's
  measured size decides: one at least 240 CSS px wide AND 36 tall is a block and gets a
  `bracket`, a thin line on one edge with the pin on its middle, unless that edge (the
  height for `l` or `r`, the width for `t` or `b`) is under 64 CSS px, when it gets a
  plain pin; anything smaller gets a plain `pin` with no ring; a `bracket` asked for on
  an edge under 64 px is refused), `side` (`tl`, `tr`, `bl`, `br`, `t`, `b`, `l`, `r`;
  the edge a bracket sits on, so only `t`, `b`, `l`, or `r` for one, or where a plain
  pin sits; left out, `r` for a bracket and `tr` for a pin), and `pad` (CSS pixels
  between the element and its bracket, default 14 and never less, so the bracket's pin
  stays clear of the element; or the box a plain pin is placed out from, default 7).
  Every pin is drawn in the one annotation colour; there is no colour option. The whole
  mark, pin included, must fit inside the clip (`choose_mark`, `mark_layout`).

What a run does with a figure: it opens the route as the spec's user, runs the steps,
adds the css, waits for the network and the fonts to settle, and measures the clip and
every pin. A step or pin selector that matches nothing, or more than one element where
one is needed, a clip or pin element that is not visible (`display: none`,
`visibility: hidden`), or a pin whose mark would not fit inside the clip, fails the
figure with a message that names the figure and the
selector, and the run goes on to the next figure: that is the drift alarm the mocks
never had. It is an alarm for a missing state or element only: check mode compares
neither the image nor the pins' positions with what is committed. Every request the
page sends other than GET, HEAD, and OPTIONS is blocked, save a POST of the sign-in
(`/api/auth/login`) or the token refresh (`/api/auth/refresh`) to the stack's own
origin, and a figure whose page tried to write fails, naming the request: a capture
never changes the stack. In write mode it then takes the screenshot, writes
`docs/manual/assets/shots/<page>/<figure>.png` (only when the bytes differ), and
rewrites the figure's block (the `.shot-stage` and, after it, a link to the image that
manual.css shows only at phone width) between the page's two markers:

    <!-- shot:<page>/<figure>:start -->
    <!-- shot:<page>/<figure>:end -->

Only the text between the markers changes; the figure, its frame, its caption, and its
legend are the author's. The markers go inside the figure's `<div class="shot-frame">`.
A page without the markers, with a marker twice, with the end before the start, or
with another figure's marker between the two fails the figure. The page keeps its line
ends (CRLF or LF). A marker on any manual page whose id has no spec fails the run (when
every spec runs, not with `--only`). Check mode does everything except the screenshot
and the writes, so it verifies the specs, the markers, that the seeded state is
reachable, that every pinned element exists and is visible, and that its mark fits;
it does not compare the image or the pin positions. Two captures close together on the
same data give the same bytes; captures hours apart may not (the Activity table's
reserved hours keep counting, and dates and instance ids change whenever seed-manual
books a new sample).

The pure parts (spec parsing, the geometry, the block, the rewrite, the request guard)
need no browser and are tested in `tests/unit/test_manual_shots.py`, which runs in
per-PR CI; the browser half is `tests/e2e/test_manual_shots_engine_playwright.py`,
which runs in the nightly and the gates.
"""

from __future__ import annotations

import argparse
import html
import math
import os
import re
import sys
import time
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    # seedtools (the seeded accounts) is imported from the repo root.
    sys.path.insert(0, str(REPO_ROOT))
SPEC_DIR = REPO_ROOT / "scripts" / "manual_shot_specs"
MANUAL_DIR = REPO_ROOT / "docs" / "manual"
SHOTS_DIR = "assets/shots"

PIN_SIDES = ("tl", "tr", "bl", "br", "t", "b", "l", "r")
EDGE_SIDES = ("t", "b", "l", "r")
EDGE_NAMES = {"t": "top", "b": "bottom", "l": "left", "r": "right"}
MARKS = ("bracket", "pin")

# The mark geometry, in CSS pixels; `docs/manual/assets/annotate.js` draws with the same
# numbers (its PIN_R, PIN_HALO, PIN_OFF, PAD, and ARM), and the engine test in
# tests/e2e/test_manual_shots_engine_playwright.py compares the two.
PIN_RADIUS = 11  # a pin is a 22 px disc
PIN_HALO = 2  # with a 2 px white ring around it
PIN_OFFSET = 17  # a plain pin's centre, out from the padded box on its side
DEFAULT_PAD = 7  # a plain pin's padded box: the element grown by `pad`, 7 by default
# A bracket's line sits `pad` out from its edge, 14 by default and never less, so the
# pin on its middle, with its white ring, stays 1 px clear of the element it marks.
BRACKET_PAD = PIN_RADIUS + PIN_HALO + 1
BRACKET_ARM = 6  # a bracket's two short arms, back toward the element
# The mark-choice rule: an element at least this wide AND this tall is a block and gets
# a bracket; anything smaller (a tab, a button, a field) gets a plain pin.
BLOCK_MIN_WIDTH = 240
BLOCK_MIN_HEIGHT = 36
# A bracket is never shorter than its own pin: the edge it runs along (the height for
# an `l` or `r` bracket, the width for a `t` or `b` one) is at least this long, or the
# block gets a plain pin instead.
BRACKET_MIN_LENGTH = 64
ACTIONS = {
    "click": ("selector",),
    "hover": ("selector",),
    "expect": ("selector",),
    "goto": ("route",),
    "press": ("key",),
}
STEP_KEYS = {"action", "selector", "route", "key", "until", "max"}
PIN_KEYS = {"n", "selector", "side", "mark", "pad"}
TOP_KEYS = {
    "alt",
    "user",
    "route",
    "clip",
    "viewport",
    "margin",
    "scale",
    "locale",
    "timezone",
    "css",
    "steps",
    "pins",
}
REQUIRED = ("alt", "user", "route", "clip")
SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SEEDED_USER = re.compile(r"^(admin|user)([1-9][0-9]*)$")

# Requests a capture may send that are not reads: the sign-in and the token refresh.
ALLOWED_WRITES = ("/api/auth/login", "/api/auth/refresh")
READ_METHODS = ("GET", "HEAD", "OPTIONS")


class SpecError(ValueError):
    """A figure spec that cannot be used; the message names the file."""


class ShotError(RuntimeError):
    """A figure that could not be captured or written; the message names the figure."""


@dataclass(frozen=True)
class Box:
    """A rectangle in CSS pixels: left, top, width, height."""

    x: float
    y: float
    w: float
    h: float


@dataclass(frozen=True)
class Pin:
    """One `[[pins]]` entry; `side` and `mark` are None when the spec leaves them out."""

    n: int
    selector: str
    side: str | None = None
    mark: str | None = None
    pad: int | None = None


@dataclass(frozen=True)
class Placed:
    """A measured pin: its box in percent of the clip, its mark, and its side."""

    box: Box
    mark: str
    side: str


@dataclass(frozen=True)
class Step:
    action: str
    selector: str | None = None
    route: str | None = None
    key: str | None = None
    until: str | None = None
    max: int = 10


@dataclass(frozen=True)
class FigureSpec:
    id: str
    page: str
    name: str
    path: Path
    alt: str
    user: str
    route: str
    clip: str
    viewport: tuple[int, int] = (1280, 1000)
    margin: tuple[int, int, int, int] = (24, 24, 24, 24)
    scale: int = 2
    locale: str = "en-US"
    timezone: str = "America/Los_Angeles"
    css: str = ""
    steps: tuple[Step, ...] = ()
    pins: tuple[Pin, ...] = field(default_factory=tuple)

    @property
    def image(self) -> str:
        """The image's path relative to the manual directory (and to every page)."""
        return f"{SHOTS_DIR}/{self.page}/{self.name}.png"


# ---------------------------------------------------------------- spec parsing


def _whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _text(where: str, data: dict, key: str) -> str:
    value = data[key]
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f'{where}: "{key}" must be a non-empty string')
    return value


def _unknown(where: str, data: dict, known: Iterable[str]) -> None:
    extra = sorted(set(data) - set(known))
    if extra:
        raise SpecError(
            f'{where}: unknown key "{extra[0]}"; known keys: {", ".join(sorted(known))}'
        )


def _route(where: str, value: object, key: str = "route") -> str:
    if not isinstance(value, str) or not value.startswith("/"):
        raise SpecError(f'{where}: "{key}" must be a path that starts with /')
    return value


def check_user(where: str, user: object) -> str:
    """The account name, when it is `superadmin`, a seeded adminN or userN, or an
    account the manual's story creates (`seedtools.manual.MANUAL_ACCOUNTS`)."""
    from seedtools.catalog import NUM_ADMINS, NUM_USERS
    from seedtools.manual import MANUAL_ACCOUNTS

    story = [a["username"] for a in MANUAL_ACCOUNTS]
    if isinstance(user, str):
        if user == "superadmin" or user in story:
            return user
        m = SEEDED_USER.match(user)
        if m and int(m.group(2)) <= (NUM_ADMINS if m.group(1) == "admin" else NUM_USERS):
            return user
    raise SpecError(
        f"{where}: user {user!r} is not a seeded account; use superadmin, "
        f"admin1 to admin{NUM_ADMINS}, user1 to user{NUM_USERS}, or one the manual's "
        f"story creates ({', '.join(story)})"
    )


def _parse_step(where: str, i: int, data: object) -> Step:
    label = f"{where}: step {i}"
    if not isinstance(data, dict):
        raise SpecError(f"{label}: must be a table")
    _unknown(label, data, STEP_KEYS)
    action = data.get("action")
    if action not in ACTIONS:
        raise SpecError(
            f"{label}: unknown action {action!r}; known actions: {', '.join(sorted(ACTIONS))}"
        )
    label = f"{label} ({action})"
    for key in ACTIONS[action]:
        if key not in data:
            raise SpecError(f'{label}: needs "{key}"')
    allowed = set(ACTIONS[action]) | {"action"}
    if action == "click":
        allowed |= {"until", "max"}
    stray = sorted(set(data) - allowed)
    if stray:
        raise SpecError(f'{label}: "{stray[0]}" does not apply to {action}')
    if "max" in data and "until" not in data:
        raise SpecError(f'{label}: "max" needs "until"')
    if "max" in data and (not _whole(data["max"]) or not 1 <= data["max"] <= 100):
        raise SpecError(f'{label}: "max" must be a whole number from 1 to 100')
    for key in ("selector", "until", "key"):
        if key in data:
            _text(label, data, key)
    return Step(
        action=action,
        selector=data.get("selector"),
        route=_route(label, data["route"]) if "route" in data else None,
        key=data.get("key"),
        until=data.get("until"),
        max=data.get("max", 10),
    )


def _parse_pin(where: str, i: int, data: object) -> Pin:
    label = f"{where}: pin entry {i}"
    if not isinstance(data, dict):
        raise SpecError(f"{label}: must be a table")
    n = data.get("n")
    if not _whole(n) or n < 1:
        raise SpecError(f'{label}: "n" must be a whole number from 1 up')
    label = f"{where}: pin {n}"
    _unknown(label, data, PIN_KEYS)
    if "selector" not in data:
        raise SpecError(f'{label}: needs "selector"')
    _text(label, data, "selector")
    side = data.get("side")
    if side is not None and side not in PIN_SIDES:
        raise SpecError(f"{label}: side {side!r} is not one of {', '.join(PIN_SIDES)}")
    mark = data.get("mark")
    if mark is not None and mark not in MARKS:
        raise SpecError(f"{label}: mark {mark!r} is not one of {', '.join(MARKS)}")
    if mark == "bracket" and side is not None and side not in EDGE_SIDES:
        raise SpecError(
            f"{label}: a bracket sits on one edge; side {side!r} is not one of "
            f"{', '.join(EDGE_SIDES)}"
        )
    pad = data.get("pad")
    if pad is not None and (not _whole(pad) or not 0 <= pad <= 40):
        raise SpecError(f'{label}: "pad" must be a whole number from 0 to 40')
    if mark == "bracket" and pad is not None and pad < BRACKET_PAD:
        raise SpecError(
            f'{label}: a bracket\'s "pad" must be at least {BRACKET_PAD}, so its pin stays '
            "clear of the element"
        )
    return Pin(n=n, selector=data["selector"], side=side, mark=mark, pad=pad)


def parse_spec(figure_id: str, text: str, path: Path | None = None) -> FigureSpec:
    """Parse one spec's TOML text; `figure_id` is `<page>/<figure>`."""
    where = str(path) if path else figure_id
    page, _, name = figure_id.partition("/")
    if not (SLUG.match(page) and SLUG.match(name)):
        raise SpecError(
            f"{where}: figure id {figure_id!r} must be <page>/<figure> in lower-case "
            "words joined by -"
        )
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SpecError(f"{where}: not valid TOML: {exc}") from None
    _unknown(where, data, TOP_KEYS)
    for key in REQUIRED:
        if key not in data:
            raise SpecError(f'{where}: missing required key "{key}"')
        _text(where, data, key)
    user = check_user(where, data["user"])
    viewport = data.get("viewport", [1280, 1000])
    if not (
        isinstance(viewport, list)
        and len(viewport) == 2
        and all(_whole(v) and 200 <= v <= 4000 for v in viewport)
    ):
        raise SpecError(f'{where}: "viewport" must be [width, height], each 200 to 4000')
    margin = data.get("margin", 24)
    if _whole(margin):
        margin = [margin] * 4
    if not (
        isinstance(margin, list)
        and len(margin) == 4
        and all(_whole(v) and 0 <= v <= 400 for v in margin)
    ):
        raise SpecError(
            f'{where}: "margin" must be a number or [top, right, bottom, left], each 0 to 400'
        )
    scale = data.get("scale", 2)
    if scale not in (1, 2, 3) or not _whole(scale):
        raise SpecError(f'{where}: "scale" must be 1, 2, or 3')
    for key in ("locale", "timezone", "css"):
        if key in data and not isinstance(data[key], str):
            raise SpecError(f'{where}: "{key}" must be a string')
    raw_steps = data.get("steps", [])
    raw_pins = data.get("pins", [])
    if not isinstance(raw_steps, list) or not isinstance(raw_pins, list):
        raise SpecError(f'{where}: "steps" and "pins" must be arrays of tables')
    steps = tuple(_parse_step(where, i, s) for i, s in enumerate(raw_steps, 1))
    pins = tuple(_parse_pin(where, i, p) for i, p in enumerate(raw_pins, 1))
    if not pins:
        raise SpecError(f"{where}: a figure needs at least one pin")
    seen: set[int] = set()
    for pin in pins:
        if pin.n in seen:
            raise SpecError(f"{where}: pin number {pin.n} appears twice")
        seen.add(pin.n)
    return FigureSpec(
        id=figure_id,
        page=page,
        name=name,
        path=path or Path(figure_id),
        alt=data["alt"].strip(),
        user=user,
        route=_route(where, data["route"]),
        clip=data["clip"],
        viewport=(viewport[0], viewport[1]),
        margin=tuple(margin),
        scale=scale,
        locale=data.get("locale", "en-US"),
        timezone=data.get("timezone", "America/Los_Angeles"),
        css=data.get("css", ""),
        steps=steps,
        pins=tuple(sorted(pins, key=lambda p: p.n)),
    )


def load_specs(spec_dir: Path) -> list[FigureSpec]:
    """Every `<page>/<figure>.toml` under `spec_dir`, sorted by id."""
    specs = []
    for path in sorted(spec_dir.glob("*/*.toml")):
        figure_id = f"{path.parent.name}/{path.stem}"
        specs.append(parse_spec(figure_id, path.read_text(encoding="utf-8"), path))
    stray = sorted(p for p in spec_dir.rglob("*.toml") if p.parent.parent != spec_dir)
    if stray:
        raise SpecError(f"{stray[0]}: a spec must sit at <page>/<figure>.toml under {spec_dir}")
    return specs


# ---------------------------------------------------------------- geometry


def clip_box(element: Box, margin: tuple[int, int, int, int], viewport: tuple[int, int]) -> Box:
    """The clip: the element grown by the margin, in whole CSS pixels, inside the viewport."""
    top, right, bottom, left = margin
    x0 = math.floor(element.x) - left
    y0 = math.floor(element.y) - top
    x1 = math.ceil(element.x + element.w) + right
    y1 = math.ceil(element.y + element.h) + bottom
    if x0 < 0 or y0 < 0 or x1 > viewport[0] or y1 > viewport[1]:
        raise ShotError(
            f"the clip with its margin, x {x0} to {x1} and y {y0} to {y1}, runs past the "
            f"{viewport[0]}x{viewport[1]} viewport; enlarge the viewport or reduce the margin"
        )
    return Box(x0, y0, x1 - x0, y1 - y0)


def pin_percent(pin: Box, clip: Box) -> tuple[float, float, float, float]:
    """The pin's left, top, width, height as percents of the clip, to two decimals."""
    if pin.w <= 0 or pin.h <= 0:
        raise ShotError("the element has no area (is it hidden?)")
    if (
        pin.x < clip.x
        or pin.y < clip.y
        or pin.x + pin.w > clip.x + clip.w
        or (pin.y + pin.h > clip.y + clip.h)
    ):
        raise ShotError("the element lies outside the clip")

    def pct(value: float, whole: float) -> float:
        return round(value / whole * 100, 2)

    return (
        pct(pin.x - clip.x, clip.w),
        pct(pin.y - clip.y, clip.h),
        pct(pin.w, clip.w),
        pct(pin.h, clip.h),
    )


SIDE_NAMES = {
    "tl": "top left",
    "tr": "top right",
    "bl": "bottom left",
    "br": "bottom right",
    **EDGE_NAMES,
}


def choose_mark(pin: Pin, element: Box) -> tuple[str, str]:
    """The pin's (mark, side): the spec's `mark`, else by the element's measured size.

    The rule: an element at least BLOCK_MIN_WIDTH wide and BLOCK_MIN_HEIGHT tall (CSS
    pixels) is a block and gets a `bracket`; any other element gets a plain `pin`. The
    side is the spec's `side`, else `r` for a bracket and `tr` for a pin. A bracket sits
    on one edge, so a block whose spec names a corner side is refused. A bracket is
    never shorter than its own pin: when the edge it would run along (the element's
    height for `l` or `r`, its width for `t` or `b`) is under BRACKET_MIN_LENGTH, a
    block gets a plain pin instead (on the spec's side, else `tr`), and a spec that
    asks for `mark = "bracket"` is refused. That fallback comes before the corner
    refusal: a corner side names its left or right letter's edge, so a block too short
    for a bracket on that edge gets a plain pin at the corner.
    """
    block = element.w >= BLOCK_MIN_WIDTH and element.h >= BLOCK_MIN_HEIGHT
    mark = pin.mark or ("bracket" if block else "pin")
    side = pin.side or ("r" if mark == "bracket" else "tr")
    if mark == "bracket" and pin.mark is None:
        edge = side[-1] if side in ("tl", "tr", "bl", "br") else side
        if (element.h if edge in ("l", "r") else element.w) < BRACKET_MIN_LENGTH:
            return "pin", pin.side or "tr"
    if mark == "bracket" and side not in EDGE_SIDES:
        raise ShotError(
            f"the element is a block ({_num(element.w)}x{_num(element.h)} CSS px, at least "
            f"{BLOCK_MIN_WIDTH}x{BLOCK_MIN_HEIGHT}), so it gets a bracket on one edge, and "
            f'side {side!r} is a corner; set side to t, b, l, or r, or mark = "pin"'
        )
    if mark == "bracket":
        # Only a bracket the spec asked for reaches here with a short edge.
        length = element.h if side in ("l", "r") else element.w
        if length < BRACKET_MIN_LENGTH:
            raise ShotError(
                f"a bracket on the {EDGE_NAMES[side]} edge would be {_num(length)} CSS px "
                f"long, shorter than the {BRACKET_MIN_LENGTH} a bracket needs; choose "
                f'another side or mark = "pin"'
            )
    return mark, side


@dataclass(frozen=True)
class MarkLayout:
    """Where annotate.js draws a mark, in CSS pixels from the clip's top left: the pin's
    centre and, for a bracket, its four points (arm, corner, corner, arm)."""

    pin: tuple[float, float]
    bracket: tuple[tuple[float, float], ...] = ()


def mark_layout(
    mark: str, side: str, pad: int | None, element: Box, size: tuple[float, float]
) -> MarkLayout:
    """The mark's geometry for `element` (relative to the clip, whose size is `size`).

    The padded box is the element grown by `pad` on every side (when None, DEFAULT_PAD
    for a plain pin and BRACKET_PAD for a bracket). A bracket is a line on the padded
    box's `side` edge, as long as the element's own edge (so brackets on blocks stacked
    closer than twice the pad never touch), with a BRACKET_ARM arm back toward the
    element at each end, and its pin is centred on the middle of that line; a bracket's
    pad under BRACKET_PAD is refused, since its pin would cover the element.
    A plain pin's centre is PIN_OFFSET out from the padded box on its side (both ways for
    a corner). The whole mark, the pin with its white ring included, must lie inside the
    clip, or the pin would be pushed onto the element it marks: refused, naming the
    edge it crosses.
    """
    width, height = size
    if pad is None:
        p = BRACKET_PAD if mark == "bracket" else DEFAULT_PAD
    else:
        p = pad
    if mark == "bracket" and p < BRACKET_PAD:
        raise ShotError(
            f"a bracket's pad is {p}, under {BRACKET_PAD}, so its pin would cover the "
            f'element; leave pad out, set it to {BRACKET_PAD} or more, or mark = "pin"'
        )
    x0, y0 = element.x - p, element.y - p
    x1, y1 = element.x + element.w + p, element.y + element.h + p
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    arm = BRACKET_ARM
    bracket: tuple[tuple[float, float], ...] = ()
    if mark == "bracket":
        ex0, ey0 = element.x, element.y
        ex1, ey1 = element.x + element.w, element.y + element.h
        if side == "r":
            bracket = ((x1 - arm, ey0), (x1, ey0), (x1, ey1), (x1 - arm, ey1))
            pin = (x1, cy)
        elif side == "l":
            bracket = ((x0 + arm, ey0), (x0, ey0), (x0, ey1), (x0 + arm, ey1))
            pin = (x0, cy)
        elif side == "t":
            bracket = ((ex0, y0 + arm), (ex0, y0), (ex1, y0), (ex1, y0 + arm))
            pin = (cx, y0)
        else:
            bracket = ((ex0, y1 - arm), (ex0, y1), (ex1, y1), (ex1, y1 - arm))
            pin = (cx, y1)
    else:
        off = PIN_OFFSET
        px = {"l": x0 - off, "r": x1 + off, "t": cx, "b": cx}.get(
            side, x0 - off if side.endswith("l") else x1 + off
        )
        py = {"t": y0 - off, "b": y1 + off, "l": cy, "r": cy}.get(
            side, y0 - off if side.startswith("t") else y1 + off
        )
        pin = (px, py)
    reach = PIN_RADIUS + PIN_HALO
    xs = [pt[0] for pt in bracket] + [pin[0] - reach, pin[0] + reach]
    ys = [pt[1] for pt in bracket] + [pin[1] - reach, pin[1] + reach]
    where = f"the {mark} on the {SIDE_NAMES[side]} side"
    hint = "widen the spec's margin on that side or choose another side"
    if min(xs) < 0:
        raise ShotError(f"{where} reaches x {_num(min(xs))}, past the clip's left edge; {hint}")
    if max(xs) > width:
        raise ShotError(
            f"{where} reaches x {_num(max(xs))}, past the clip's right edge at "
            f"{_num(width)}; {hint}"
        )
    if min(ys) < 0:
        raise ShotError(f"{where} reaches y {_num(min(ys))}, past the clip's top edge; {hint}")
    if max(ys) > height:
        raise ShotError(
            f"{where} reaches y {_num(max(ys))}, past the clip's bottom edge at "
            f"{_num(height)}; {hint}"
        )
    return MarkLayout(pin=pin, bracket=bracket)


def place_pin(pin: Pin, element: Box, clip: Box) -> Placed:
    """A measured pin element, placed: its percent box, its mark, and its side; refused
    when the element is not inside the clip, has no area, or its mark does not fit."""
    box = Box(*pin_percent(element, clip))
    mark, side = choose_mark(pin, element)
    relative = Box(element.x - clip.x, element.y - clip.y, element.w, element.h)
    mark_layout(mark, side, pin.pad, relative, (clip.w, clip.h))
    return Placed(box=box, mark=mark, side=side)


# ---------------------------------------------------------------- the block


def _num(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text or "0"


FULL_SIZE_LINK = "Open the full-size image"


def render_block(spec: FigureSpec, size: tuple[int, int], placed: dict[int, Placed]) -> str:
    """The `.shot-stage` that goes between the markers, then the full-size image link.

    `size` is the clip's size in CSS pixels; `placed` the pins by number, each with its
    percent box (left, top, width, height), its mark, and its side. A bracket is written
    as `data-anno-shape="bracket"` and a plain pin as `data-anno-noring`, the attributes
    annotate.js reads. The link (`.shot-full`, shown by manual.css only at phone width)
    opens the image itself.
    """
    lines = [
        '<div class="shot-stage shot-real">',
        f'  <img src="{spec.image}" width="{size[0]}" height="{size[1]}" '
        f'alt="{html.escape(spec.alt)}" loading="lazy" decoding="async" />',
    ]
    for pin in spec.pins:
        p = placed[pin.n]
        b = p.box
        attrs = [f'data-anno="{pin.n}"', f'data-anno-pin="{p.side}"']
        attrs.append('data-anno-shape="bracket"' if p.mark == "bracket" else "data-anno-noring")
        if pin.pad is not None:
            attrs.append(f'data-anno-pad="{pin.pad}"')
        style = f"left:{_num(b.x)}%;top:{_num(b.y)}%;width:{_num(b.w)}%;height:{_num(b.h)}%"
        lines.append(
            f'  <span class="shot-pin" style="{style}" {" ".join(attrs)} aria-hidden="true"></span>'
        )
    lines.append("</div>")
    lines.append(f'<a class="shot-full" href="{spec.image}">{FULL_SIZE_LINK}</a>')
    return "\n".join(lines)


def markers(figure_id: str) -> tuple[str, str]:
    return f"<!-- shot:{figure_id}:start -->", f"<!-- shot:{figure_id}:end -->"


MARKER = re.compile(r"<!-- shot:([^ ]+?):(start|end) -->")


def replace_block(page_text: str, figure_id: str, block: str, page_label: str) -> str:
    """`page_text` with the text between the figure's markers replaced by `block`.

    The block is indented like the start marker's line; the end marker goes on its own
    line at the same indent. Nothing outside the markers changes: the page's line ends
    (CRLF when the page has any, else LF) and any spaces right after the start marker
    are kept. Another figure's marker between the two is refused, never deleted.
    """
    start, end = markers(figure_id)
    for marker, which in ((start, "start"), (end, "end")):
        count = page_text.count(marker)
        if count == 0:
            raise ShotError(
                f"{figure_id}: {page_label} has no {which} marker {marker}; put the start "
                "and end markers inside the figure's shot-frame"
            )
        if count > 1:
            raise ShotError(
                f"{figure_id}: {page_label} has the {which} marker {marker} {count} times; "
                "keep exactly one"
            )
    s = page_text.index(start)
    e = page_text.index(end)
    if e < s:
        raise ShotError(f"{figure_id}: {page_label} has the end marker before the start marker")
    inside = MARKER.search(page_text, s + len(start), e)
    if inside:
        raise ShotError(
            f"{figure_id}: {page_label} has a marker of {inside.group(1)} between the start "
            f"and end markers of {figure_id}; give each figure its own block, outside the "
            "other's"
        )
    newline = "\r\n" if "\r\n" in page_text else "\n"
    line_start = page_text.rfind("\n", 0, s) + 1
    indent = page_text[line_start:s]
    if indent.strip():
        indent = ""
    kept = re.match(r"[ \t]*", page_text[s + len(start) : e]).group()
    body = newline.join(indent + line if line else line for line in block.split("\n"))
    return page_text[: s + len(start)] + kept + newline + body + newline + indent + page_text[e:]


def read_page(path: Path) -> str:
    """A manual page's text with its line ends as they are on disk (no translation)."""
    return path.read_bytes().decode("utf-8")


def write_page(path: Path, text: str) -> None:
    """Write a page's text as given, line ends included (no translation)."""
    path.write_bytes(text.encode("utf-8"))


def orphan_markers(manual_dir: Path, ids: set[str]) -> list[str]:
    """One problem per marker id on a manual page that no spec names."""
    problems = []
    for page in sorted(manual_dir.glob("*.html")):
        for found in sorted({m.group(1) for m in MARKER.finditer(page.read_text("utf-8"))}):
            if found not in ids:
                problems.append(
                    f"{found}: {page.name} has a shot marker but no spec "
                    f"scripts/manual_shot_specs/{found}.toml exists"
                )
    return problems


# ---------------------------------------------------------------- requests and accounts


def _origin(url: str) -> tuple[str, str, int | None]:
    """(scheme, host, port) of a URL, the port filled in for http and https."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        port = -1
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return scheme, (parts.hostname or "").lower(), port


def is_allowed_request(method: str, url: str, base_url: str) -> bool:
    """True for a request a capture may send: a read (any origin), or a POST of the
    sign-in or the token refresh to the stack itself: the same origin as `base_url`
    and exactly one of ALLOWED_WRITES under its path, a trailing slash aside."""
    if method.upper() in READ_METHODS:
        return True
    if method.upper() != "POST" or _origin(url) != _origin(base_url):
        return False
    prefix = urlsplit(base_url).path.rstrip("/")
    path = urlsplit(url).path.rstrip("/")
    return path in {prefix + write for write in ALLOWED_WRITES}


def make_guard(blocked: list[str], base_url: str):
    """The browser context's route handler: an allowed request continues; any other is
    aborted and recorded in `blocked` as `<METHOD> <url without its query>`."""

    def guard(route, request) -> None:
        if is_allowed_request(request.method, request.url, base_url):
            route.continue_()
        else:
            blocked.append(f"{request.method} {request.url.split('?', 1)[0]}")
            route.abort()

    return guard


def not_visible(what: str, selector: str) -> str:
    """The refusal for a clip or pin element that is found but not visible."""
    return f"{what} ({selector}): the element is not visible"


def refuse_writes(blocked: list[str]) -> None:
    """Fail the figure when its page tried a request the guard blocked."""
    if blocked:
        raise ShotError(
            f"the page tried to write ({', '.join(blocked)}); a capture is read-only, so a "
            "step must not save, and the request was blocked"
        )


def _dotenv(name: str) -> str | None:
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        return None
    for raw in env_path.read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            if key.strip() == name:
                return value.strip().strip('"').strip("'")
    return None


def credentials(user: str) -> tuple[str, str]:
    """(email, password) for a spec's account; the password is never printed."""
    if user == "superadmin":
        email = os.environ.get("SUPERADMIN_EMAIL") or _dotenv("SUPERADMIN_EMAIL")
        password = os.environ.get("SUPERADMIN_PASSWORD") or _dotenv("SUPERADMIN_PASSWORD")
        if not email or not password:
            raise ShotError(
                "superadmin: SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD are not set in the "
                "environment or the repo-root .env"
            )
        return email, password
    from seedtools.catalog import SEED_USERS
    from seedtools.manual import MANUAL_ACCOUNTS

    for account in (*SEED_USERS, *MANUAL_ACCOUNTS):
        if account["username"] == user:
            return account["email"], account["password"]
    raise ShotError(
        f"{user}: not in seedtools.catalog.SEED_USERS nor seedtools.manual.MANUAL_ACCOUNTS"
    )


# ---------------------------------------------------------------- the browser part


class _Run:
    """One browser for the run; one sign-in per account, its session reused."""

    STEP_TIMEOUT_MS = 15_000
    QUIET_MS = 500

    def __init__(self, browser, base_url: str, check: bool) -> None:
        self.browser = browser
        self.base_url = base_url.rstrip("/")
        self.check = check
        self.sessions: dict[str, dict] = {}

    def _context(self, spec: FigureSpec, state: dict | None):
        context = self.browser.new_context(
            ignore_https_errors=True,
            viewport={"width": spec.viewport[0], "height": spec.viewport[1]},
            device_scale_factor=spec.scale,
            locale=spec.locale,
            timezone_id=spec.timezone,
            storage_state=state,
            reduced_motion="reduce",
        )
        blocked: list[str] = []
        context.route("**/*", make_guard(blocked, self.base_url))
        return context, blocked

    def session(self, spec: FigureSpec) -> dict:
        if spec.user in self.sessions:
            return self.sessions[spec.user]
        email, password = credentials(spec.user)
        context, _ = self._context(spec, None)
        try:
            page = context.new_page()
            page.goto(f"{self.base_url}/login")
            page.fill("#login-email", email)
            page.fill("#login-password", password)
            with page.expect_response(
                lambda r: (
                    r.request.method == "POST"
                    and r.url.split("?", 1)[0].endswith("/api/auth/login")
                )
            ) as info:
                page.click("button[type='submit']")
            if info.value.status != 200:
                raise ShotError(f"sign-in as {spec.user} answered {info.value.status}")
            page.wait_for_url("**/topology**", wait_until="commit")
            state = context.storage_state()
        finally:
            context.close()
        self.sessions[spec.user] = state
        return state

    def _settle(self, page, what: str) -> None:
        """Wait until the page has had no request in flight for QUIET_MS, then two frames.

        A load state does not help after a click in a single-page app (no navigation
        happens), so the page's own requests are counted instead.
        """
        deadline = time.monotonic() + self.STEP_TIMEOUT_MS / 1000
        quiet_since = None
        while True:
            now = time.monotonic()
            if page.inflight:
                quiet_since = None
            elif quiet_since is None:
                quiet_since = now
            elif now - quiet_since >= self.QUIET_MS / 1000:
                break
            if now > deadline:
                raise ShotError(
                    f"{what}: the page did not settle; requests were still in flight after "
                    f"{self.STEP_TIMEOUT_MS // 1000} s"
                )
            page.wait_for_timeout(50)
        page.evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")

    def _page(self, context):
        page = context.new_page()
        page.inflight = 0

        def started(_request) -> None:
            page.inflight += 1

        def ended(_request) -> None:
            page.inflight = max(0, page.inflight - 1)

        page.on("request", started)
        page.on("requestfinished", ended)
        page.on("requestfailed", ended)
        return page

    def _one(self, scope, selector: str, what: str, visible: bool = False):
        """The locator for exactly one element matching `selector`, after waiting for it;
        with `visible`, also waiting until that element is visible (a measured clip or
        pin: `display: none` has no box, and `visibility: hidden` would be ringed over
        nothing)."""
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        locator = scope.locator(selector)
        try:
            locator.first.wait_for(state="attached", timeout=self.STEP_TIMEOUT_MS)
        except PlaywrightTimeout:
            seconds = self.STEP_TIMEOUT_MS // 1000
            raise ShotError(f"{what}: no element matches {selector} within {seconds} s") from None
        count = locator.count()
        if count != 1:
            raise ShotError(f"{what}: {selector} matches {count} elements; it must match one")
        if visible:
            try:
                locator.wait_for(state="visible", timeout=self.STEP_TIMEOUT_MS)
            except PlaywrightTimeout:
                raise ShotError(not_visible(what, selector)) from None
        return locator

    def _box(self, locator, what: str, selector: str) -> Box:
        """The element's box; one that has none (hidden since it was found) is refused."""
        raw = locator.bounding_box()
        if raw is None:
            raise ShotError(not_visible(what, selector))
        return Box(raw["x"], raw["y"], raw["width"], raw["height"])

    def _step(self, page, i: int, step: Step) -> None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        what = f"step {i} ({step.action})"
        if step.action == "goto":
            page.goto(f"{self.base_url}{step.route}")
        elif step.action == "press":
            page.keyboard.press(step.key)
        elif step.action == "expect":
            try:
                page.locator(step.selector).first.wait_for(
                    state="visible", timeout=self.STEP_TIMEOUT_MS
                )
            except PlaywrightTimeout:
                raise ShotError(
                    f"{what}: the state is not reached: nothing visible matches "
                    f"{step.selector} within {self.STEP_TIMEOUT_MS // 1000} s"
                ) from None
        elif step.action == "hover":
            self._one(page, step.selector, what).hover()
        elif step.until is None:
            self._one(page, step.selector, what).click()
        else:
            for _ in range(step.max):
                if page.locator(step.until).count():
                    return
                self._one(page, step.selector, what).click()
                self._settle(page, what)
            if not page.locator(step.until).count():
                raise ShotError(
                    f"{what}: {step.until} still matches nothing after {step.max} clicks "
                    f"on {step.selector}"
                )

    def figure(self, spec: FigureSpec) -> tuple[bytes | None, Box, dict[int, Placed]]:
        """Reach the spec's state; return (png or None in check mode, clip, placed pins)."""
        context, blocked = self._context(spec, self.session(spec))
        try:
            page = self._page(context)
            page.goto(f"{self.base_url}{spec.route}")
            self._settle(page, "the route")
            for i, step in enumerate(spec.steps, 1):
                self._step(page, i, step)
                self._settle(page, f"step {i} ({step.action})")
            if spec.css:
                page.add_style_tag(content=spec.css)
            page.mouse.move(0, 0)
            page.evaluate("document.fonts.ready.then(() => true)")
            self._settle(page, "before the capture")
            refuse_writes(blocked)
            clip_el = self._one(page, spec.clip, "clip", visible=True)
            clip = clip_box(self._box(clip_el, "clip", spec.clip), spec.margin, spec.viewport)
            boxes: dict[int, Placed] = {}
            for pin in spec.pins:
                what = f"pin {pin.n}"
                found = self._one(clip_el, pin.selector, what, visible=True)
                found_box = self._box(found, what, pin.selector)
                try:
                    boxes[pin.n] = place_pin(pin, found_box, clip)
                except ShotError as exc:
                    raise ShotError(f"pin {pin.n} ({pin.selector}): {exc}") from None
            png = None
            if not self.check:
                png = page.screenshot(
                    clip={"x": clip.x, "y": clip.y, "width": clip.w, "height": clip.h},
                    animations="disabled",
                    caret="hide",
                )
            self.sessions[spec.user] = context.storage_state()
            return png, clip, boxes
        finally:
            context.close()


def run(
    specs: list[FigureSpec],
    base_url: str,
    manual_dir: Path,
    check: bool,
    out=print,
    browser=None,
) -> list[str]:
    """Capture (or check) every spec; return one problem line per failed figure.

    `browser` is a Playwright Chromium browser to use; without one the run launches
    its own (headless) and closes it at the end.
    """
    if browser is None:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            own = p.chromium.launch()
            try:
                return run(specs, base_url, manual_dir, check, out, own)
            finally:
                own.close()
    from playwright.sync_api import Error as PlaywrightError

    problems: list[str] = []
    runner = _Run(browser, base_url, check)
    for spec in specs:
        page_path = manual_dir / f"{spec.page}.html"
        label = f"docs/manual/{spec.page}.html" if manual_dir == MANUAL_DIR else str(page_path)
        try:
            if not page_path.is_file():
                raise ShotError(f"{spec.id}: the page {label} does not exist")
            page_text = read_page(page_path)
            # The markers are checked before the browser runs, so check mode reports a
            # missing one too.
            replace_block(page_text, spec.id, "", label)
            try:
                png, clip, boxes = runner.figure(spec)
            except ShotError as exc:
                raise ShotError(f"{spec.id}: {exc}") from None
            except PlaywrightError as exc:
                # The first line names the call and the cause; the call log is noise here.
                first = str(exc).strip().splitlines()[0] if str(exc).strip() else repr(exc)
                raise ShotError(f"{spec.id}: {first}") from None
            if check:
                out(f"{spec.id}: ok ({len(boxes)} pins found, as {spec.user})")
                continue
            image = manual_dir / spec.image
            image.parent.mkdir(parents=True, exist_ok=True)
            image_changed = not image.is_file() or image.read_bytes() != png
            if image_changed:
                image.write_bytes(png)
            block = render_block(spec, (int(clip.w), int(clip.h)), boxes)
            new_text = replace_block(page_text, spec.id, block, label)
            block_changed = new_text != page_text
            if block_changed:
                write_page(page_path, new_text)
            out(
                f"{spec.id}: {int(clip.w)}x{int(clip.h)} CSS px at scale {spec.scale}, "
                f"{len(png)} bytes, {len(boxes)} pins; image "
                f"{'updated' if image_changed else 'unchanged'}, block "
                f"{'updated' if block_changed else 'unchanged'}"
            )
        except ShotError as exc:
            problems.append(str(exc))
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--check", action="store_true", help="verify only; write nothing")
    parser.add_argument("--only", action="append", default=[], metavar="PAGE/FIGURE")
    parser.add_argument("--specs", type=Path, default=SPEC_DIR, help=argparse.SUPPRESS)
    parser.add_argument("--manual-dir", type=Path, default=MANUAL_DIR, help=argparse.SUPPRESS)
    parser.add_argument("--base-url", default=os.environ.get("E2E_HOST_BASE_URL"))
    args = parser.parse_args(argv)
    if not args.base_url:
        print(
            "manual_shots: no stack address; run `make manual-screenshots` (it exports "
            "E2E_HOST_BASE_URL) or pass --base-url",
            file=sys.stderr,
        )
        return 2
    try:
        specs = load_specs(args.specs)
    except SpecError as exc:
        print(f"manual_shots: {exc}", file=sys.stderr)
        return 1
    problems: list[str] = []
    if args.only:
        known = {s.id for s in specs}
        problems += [f"{i}: no spec with this id" for i in args.only if i not in known]
        specs = [s for s in specs if s.id in args.only]
    else:
        problems += orphan_markers(args.manual_dir, {s.id for s in specs})
    problems += run(specs, args.base_url, args.manual_dir, args.check)
    for line in problems:
        print(f"FAILED {line}", file=sys.stderr)
    mode = "checked" if args.check else "captured"
    print(f"manual_shots: {len(specs)} figures {mode}, {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
