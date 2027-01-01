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
(`make seed`): every figure but a signed-out one signs in as a seeded account, the
superadmin, or an account the manual's story creates (`make seed-manual` registers it).

A figure spec is one TOML file, `scripts/manual_shot_specs/<page>/<figure>.toml`; the
figure's id is `<page>/<figure>`, and `<page>` names `docs/manual/<page>.html`. Keys:

- `alt` (required): the image's alt text.
- `user` (required): the account that signs in: `superadmin` (SUPERADMIN_EMAIL and
  SUPERADMIN_PASSWORD from the environment or the repo-root `.env`), a seeded `adminN`
  or `userN` from `seedtools/catalog.py`, an account the manual's story creates
  (`seedtools.manual.MANUAL_ACCOUNTS`, today `newcomer`, which `make seed-manual`
  registers; its email and password come from there), or `none` for a figure taken
  signed out (the sign-in page: no account signs in, and the figure starts with no
  session).
  Each account signs in once per run; its session is reused for every figure it takes.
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
- `[[steps]]`: steps that reach the state, in order; none may save (the request guard
  below fails a figure whose page tried), save the one refused request of
  `expect_refused`. `action` is one of
  `click` (`selector`; with `until`, click again, at most `max` times, default 10,
  until the `until` selector matches, the way to page through a list; with
  `modifiers`, a list of distinct keys from Alt, Control, Meta, and Shift, held down
  during each click: the topology canvas adds a node to the selection on a Control
  click in headless Chromium on Linux, Meta on macOS), `hover` (`selector`), `expect`
  (`selector`: wait until it is visible; the way a spec states the seeded state it
  needs; `proves_refusal = true` marks the read that shows the cause of the refusal
  `expect_refused` names, see there), `goto` (`route`), `press` (`key`), `fill`
  (`selector`, `text`: replace the field's value with the text), `select`
  (`selector`, `option`: choose the option of a `<select>` whose value or label is
  `option`), `drag` (`selector`, the element the
  drag starts on, at its centre; `to`, a selector whose element's centre is the drop
  point, or with `offset`, `[x, y]` CSS px, the point that far from that element's top
  left; `offset` alone drops that far from the start; at least one of the two; both
  points must lie inside the viewport; the mouse is pressed, moved in 12 steps, and
  released, which drives both the canvas's pointer drags and, in Chromium, an HTML5
  drag and drop such as a palette card's), or `upload` (`selector`, an
  `<input type="file">`; `file`, a path relative to the spec's own folder,
  `scripts/manual_shot_specs/<page>/`, with no `..`, naming a file that exists when the
  spec is read and is not a `.toml` file, since every `.toml` file there is taken for a
  figure spec (a CSV or JSON sample sits beside the spec); the tool reads the file and
  hands the page its bytes, its name, and a type from its extension).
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
- `tolerate_blocked`: a list of `"<METHOD> <path>"` strings (`parse_tolerated`), each a
  request the guard below blocks that check mode does not fail the figure for: a method
  from POST, PUT, PATCH, and DELETE, one space, and a path that starts with `/`, holds
  no `?`, `#`, whitespace, or control character, and is on none of the guard's
  allowlists; no entry twice. It is for a
  request the product sends by itself when a deployment option is on, such as the
  new-reservation form's purpose suggestion (`POST /api/ai/classify-purpose/preview`)
  where purpose classification is on: the figure is captured where the option is off,
  and the check still passes on a stack where it is on. The guard aborts the request
  either way.

- `expect_refused`: a list of `"POST <path>"` strings (`parse_expect_refused`), each
  a path of REFUSED_POSTS exactly as written there (`{id}` included), each once: a
  request that writes when the stack accepts it, which the figure's page must send
  and the stack must refuse. It is the one way a capture sends a write that is not
  on the allowlists below, and it changes nothing for any other spec or request. The
  rule that goes with it: such a spec first proves by a read that the refusal's cause
  is present, so a stack where the cause is gone fails the figure before anything is
  sent. The tool enforces the order: the spec must mark one `expect` step
  `proves_refusal = true` (a spec without `expect_refused` may not), and the guard
  aborts the request unsent until that step has passed in the figure. Whether the
  marked read really shows the cause, the tool cannot know; the spec's reviewer checks
  it. What the read cannot catch is a cause that goes in the seconds between it and
  the request.

What a run does with a figure: it opens the route as the spec's user, runs the steps,
adds the css, waits for the network and the fonts to settle, and measures the clip and
every pin. A step or pin selector that matches nothing, or more than one element where
one is needed, a clip or pin element that is not visible (`display: none`,
`visibility: hidden`), or a pin whose mark would not fit inside the clip, fails the
figure with a message that names the figure and the
selector, and the run goes on to the next figure: that is the drift alarm the mocks
never had. It is an alarm for a missing state or element only: check mode compares
neither the image nor the pins' positions with what is committed.

A capture never changes the stack's data, save its session: the sign-in and the token
refresh are the only writes a capture sends that the stack accepts, and they only open
and renew its session; the one other write it may send must be refused
(`expect_refused`, below). The browser's requests pass a guard (`is_allowed_request`,
`make_guard`): GET, HEAD, and OPTIONS go through, and of the rest only these POSTs to
the stack's own origin (its scheme, host, and port) do:

- the sign-in (`/api/auth/login`) and the token refresh (`/api/auth/refresh`), at
  exactly that path and with no query string, as the frontend sends them;
- four POSTs that only read, at exactly their path and with no query string
  (`READ_ONLY_POSTS`): `/api/inventory/devices/batch` (the topology editor loads its
  devices), `/api/cabling/pathfind/batch` (the editor's and the Routes tab's paths),
  `/api/reservations/availability` (the reservation forms' availability check), and
  `/api/ai/admin/plans/table/columns` (Create with AI shows the columns of a table);
  each route's service code was read and writes nothing;
- the device import `/api/inventory/devices/import` only as a dry run
  (`DRY_RUN_POSTS`): its query string must be exactly `format=csv&dry_run=true` or
  `format=json&dry_run=true`, since the service reads `dry_run` from the query alone
  and rolls a dry run back.

A separate rule, not an allowlist: a POST of REFUSED_POSTS that the figure's spec names
in `expect_refused` (`refused_post_path`: the stack's own origin, no query, the path
with `{id}` one canonical lowercase UUID) is sent by the guard once a figure, and its
answer reaches the page only when it is the refusal status REFUSED_POSTS names; the
service code behind each entry was read and writes nothing on that refusal, and a
`make seed-manual` piece holds the state that makes the refusal certain. The guard
sends it only after the spec's `proves_refusal` read passed in the figure (before
that it is aborted unsent and fails the figure). Any other answer is aborted and fails
the figure saying the stack may have changed (the tool cannot unsend it, so the stack
is reseeded with `make seed-manual` before the next capture), and so does a second
send, and a figure whose page never sent it fails too (`refuse_unsent`).

Paths and queries are compared character for character as the browser sends them,
never decoded, so a request that differs from an allowed one by a prefix, a suffix, a
trailing slash, a doubled slash, a dot segment, a percent-encoding, its query, its
origin, or its method is blocked.
The guard sends an allowed POST itself and never follows a redirect: a 3xx answer is
not handed to the page and counts as blocked. Every other request is blocked, and a
figure whose page sent one fails, naming it (`PATCH /api/user-profile/preferences`,
for one, which a list's search box sends half a second after it is typed into). The
check (`refuse_writes`) runs twice: after the page has settled before the capture, and
again after the pins are measured and, in write mode, the screenshot taken; a request
the page sends after that is still blocked but does not fail the figure. A blocked
request that a `tolerate_blocked` entry names (`is_tolerated`: the same method, the
stack's own origin, a path equal character for character to the stack's path plus the
entry's, and no query; never a redirect) does not fail the figure in check mode, whose
`ok` line then names the entry; in write mode it fails the figure as any other, since
the image would show the page with that request failed. In write mode
the run then writes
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

The pure parts (spec parsing, the geometry, the drag's points, the block, the rewrite,
the request guard) need no browser and are tested in `tests/unit/test_manual_shots.py`,
which runs in per-PR CI; the browser half is `tests/e2e/test_manual_shots_engine_playwright.py`,
which runs in the nightly and the gates.
"""

from __future__ import annotations

import argparse
import html
import math
import mimetypes
import os
import re
import sys
import time
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit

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
# Each step action and the keys it requires; OPTIONAL_KEYS adds the keys it may take.
ACTIONS = {
    "click": ("selector",),
    "hover": ("selector",),
    "expect": ("selector",),
    "goto": ("route",),
    "press": ("key",),
    "fill": ("selector", "text"),
    "select": ("selector", "option"),
    "drag": ("selector",),
    "upload": ("selector", "file"),
}
OPTIONAL_KEYS = {
    "click": ("until", "max", "modifiers"),
    "drag": ("to", "offset"),
    "expect": ("proves_refusal",),
}
STEP_KEYS = {
    "action",
    "selector",
    "route",
    "key",
    "until",
    "max",
    "modifiers",
    "text",
    "option",
    "to",
    "offset",
    "file",
    "proves_refusal",
}
# The keys a click may hold down (Playwright's names).
MODIFIERS = ("Alt", "Control", "Meta", "Shift")
# A drag's offset bound, in CSS pixels either way: the largest viewport.
OFFSET_LIMIT = 4000
# The `user` of a figure taken signed out: no account signs in, the browser has no session.
SIGNED_OUT = "none"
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
    "tolerate_blocked",
    "expect_refused",
}
REQUIRED = ("alt", "user", "route", "clip")
SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SEEDED_USER = re.compile(r"^(admin|user)([1-9][0-9]*)$")

# Requests a capture may send that write: the sign-in and the token refresh, a POST to
# the stack's own origin at exactly this path with no query string, as the frontend
# sends them (`frontend/src/api/auth.ts`, `frontend/src/api/client.ts`).
ALLOWED_WRITES = ("/api/auth/login", "/api/auth/refresh")
# POSTs that read: each route's handler and everything it calls were read and write
# nothing (no row, no outbox event, no usage meter, no stored cache). Allowed only to
# the stack's own origin, at exactly this path, with no query string.
# - inventory `POST /devices/batch` (get_devices_batch): the editor hydrates its canvas;
# - cabling `POST /pathfind/batch` (pathfind_batch_endpoint): the editor's and the
#   Routes tab's edge paths;
# - reservations `POST /availability` (get_availability): the new-reservation form;
# - ai-orchestrator `POST /admin/plans/table/columns` (read_table_columns): the columns of a
#   table on Create with AI. It reads the template and the table, asks no model, and books
#   no tokens (AI-TABLE-1); `POST /admin/plans/table`, which stores a plan, stays blocked.
READ_ONLY_POSTS = (
    "/api/inventory/devices/batch",
    "/api/cabling/pathfind/batch",
    "/api/reservations/availability",
    "/api/ai/admin/plans/table/columns",
)
# The device import, allowed only as a dry run (inventory `import_devices_endpoint`,
# which reads `dry_run` from the query string alone and, when it is true, runs the
# import on a rehearsal session that is rolled back). The query string must be exactly
# one of these, character for character: a dry run that is absent, false, repeated,
# spelled another way, or joined by another parameter is blocked.
DRY_RUN_POSTS = {
    "/api/inventory/devices/import": ("format=csv&dry_run=true", "format=json&dry_run=true"),
}
# POSTs that write when the stack accepts them, which a capture sends only where the
# stack is sure to refuse them, writing nothing (`expect_refused`, a separate rule from
# the allowlists above). Each maps a path, in which `{id}` stands for one canonical
# lowercase UUID, to the one status its refusal answers. The guard sends such a POST
# only for a figure whose spec names it, to the stack's own origin, with no query, at
# most once a figure, and only after the spec's `proves_refusal` read passed; it hands
# the answer to the page only when the status is this one, and otherwise aborts it and
# fails the figure, saying the stack may have changed.
# Every other spec, and every other request, finds it blocked as before. A route goes
# here only when its refusal path was read and writes nothing, and a `make seed-manual`
# piece holds the state that makes the refusal certain:
# - reservations `POST /{reservation_id}/fork/save` (save_reservation_fork), 409: a port
#   another ACTIVE booking holds. Reservations writes nothing before it relays cabling's
#   409 (the wiring staging and the activity record come after a 2xx only), and naming
#   each holder only reads (`_name_port_claim_holders`); cabling's `save_fork_internal`
#   raises the claim's 409 from `check_claims_after_choice` inside `save_fork`'s
#   reconcile, before `commit_fork_with_new_version` commits, and its session is never
#   committed on that path, so the draft canvas it set and the port locks are rolled
#   back. The held-port piece's "Trunk add-on" booking draws a line whose only path
#   runs over a trunk another booking's fork holds. The spec's proving read is the
#   "Failover rehearsal" booking's Wiring tab saying its ports are in use by other
#   active bookings: that booking needs the same trunk, so some ACTIVE fork holds it.
REFUSED_POSTS = {
    "/api/reservations/{id}/fork/save": 409,
}
UUID_PATTERN = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
READ_METHODS = ("GET", "HEAD", "OPTIONS")
# The methods a `tolerate_blocked` entry may name: the guard lets every read through, so
# naming one is a mistake.
WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")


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
    modifiers: tuple[str, ...] = ()
    text: str | None = None
    option: str | None = None
    to: str | None = None
    offset: tuple[int, int] | None = None
    file: Path | None = None
    # An `expect` step's `proves_refusal`: the read that shows the cause of the refusal
    # the spec's `expect_refused` names (see `parse_spec`).
    proves_refusal: bool = False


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
    # `tolerate_blocked`: (method, path) pairs, see `parse_tolerated`.
    tolerate_blocked: tuple[tuple[str, str], ...] = ()
    # `expect_refused`: keys of REFUSED_POSTS, see `parse_expect_refused`.
    expect_refused: tuple[str, ...] = ()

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
    account the manual's story creates (`seedtools.manual.MANUAL_ACCOUNTS`). The spec
    parser takes `none` (SIGNED_OUT) before it calls this, so the refusal names it too."""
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
        f"admin1 to admin{NUM_ADMINS}, user1 to user{NUM_USERS}, one the manual's "
        f"story creates ({', '.join(story)}), or {SIGNED_OUT} for a figure taken signed out"
    )


def _modifiers(label: str, value: object) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(m, str) and m in MODIFIERS for m in value)
        or len(set(value)) != len(value)
    ):
        raise SpecError(
            f'{label}: "modifiers" must be a list of distinct keys from {", ".join(MODIFIERS)}'
        )
    return tuple(value)


def _offset(label: str, value: object) -> tuple[int, int]:
    if not (
        isinstance(value, list)
        and len(value) == 2
        and all(_whole(v) and -OFFSET_LIMIT <= v <= OFFSET_LIMIT for v in value)
    ):
        raise SpecError(
            f'{label}: "offset" must be [x, y], whole CSS pixels from -{OFFSET_LIMIT} to '
            f"{OFFSET_LIMIT}"
        )
    return value[0], value[1]


def _upload_file(label: str, value: str, folder: Path) -> Path:
    """The file an upload step names: a relative path inside the spec's own folder
    (`folder`, the `<page>` directory), which must exist when the spec is read."""
    rel = Path(value)
    if rel.is_absolute() or ".." in rel.parts or "\\" in value:
        raise SpecError(
            f'{label}: "file" must be a relative path inside the spec\'s folder, with no ..'
        )
    if rel.suffix == ".toml":
        raise SpecError(
            f'{label}: "file" must not be a .toml file: every .toml file under '
            "scripts/manual_shot_specs is taken for a figure spec"
        )
    target = (folder / rel).resolve()
    if folder.resolve() not in target.parents or not target.is_file():
        raise SpecError(f'{label}: "file" {value!r} is not a file in {folder}')
    return target


def _parse_step(where: str, i: int, data: object, folder: Path) -> Step:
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
    allowed = set(ACTIONS[action]) | set(OPTIONAL_KEYS.get(action, ())) | {"action"}
    stray = sorted(set(data) - allowed)
    if stray:
        raise SpecError(f'{label}: "{stray[0]}" does not apply to {action}')
    if "max" in data and "until" not in data:
        raise SpecError(f'{label}: "max" needs "until"')
    if "max" in data and (not _whole(data["max"]) or not 1 <= data["max"] <= 100):
        raise SpecError(f'{label}: "max" must be a whole number from 1 to 100')
    if action == "drag" and "to" not in data and "offset" not in data:
        raise SpecError(f'{label}: needs "to", "offset", or both')
    if "proves_refusal" in data and data["proves_refusal"] is not True:
        raise SpecError(f'{label}: "proves_refusal" must be true (or left out)')
    for key in ("selector", "until", "key", "text", "option", "to", "file"):
        if key in data:
            _text(label, data, key)
    return Step(
        action=action,
        selector=data.get("selector"),
        route=_route(label, data["route"]) if "route" in data else None,
        key=data.get("key"),
        until=data.get("until"),
        max=data.get("max", 10),
        modifiers=_modifiers(label, data["modifiers"]) if "modifiers" in data else (),
        text=data.get("text"),
        option=data.get("option"),
        to=data.get("to"),
        offset=_offset(label, data["offset"]) if "offset" in data else None,
        file=_upload_file(label, data["file"], folder) if "file" in data else None,
        proves_refusal="proves_refusal" in data,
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


def parse_tolerated(where: str, value: object) -> tuple[tuple[str, str], ...]:
    """The `tolerate_blocked` key: a list of `"<METHOD> <path>"` strings, each a request
    the guard blocks that check mode does not fail the figure for (`refuse_writes`)."""
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise SpecError(f'{where}: "tolerate_blocked" must be an array of strings')
    allowed = {*ALLOWED_WRITES, *READ_ONLY_POSTS, *DRY_RUN_POSTS}
    entries: list[tuple[str, str]] = []
    for i, entry in enumerate(value, 1):
        label = f"{where}: tolerate_blocked entry {i} ({entry!r})"
        parts = entry.split(" ")
        if len(parts) != 2 or not all(parts):
            raise SpecError(f'{label} must be "<METHOD> <path>", one space between the two')
        method, path = parts
        if method not in WRITE_METHODS:
            raise SpecError(
                f"{label}: the method must be one of {', '.join(WRITE_METHODS)}; the "
                "guard never blocks a read"
            )
        if not path.startswith("/") or any(
            c in "?#" or c.isspace() or not c.isprintable() for c in path
        ):
            raise SpecError(
                f"{label}: the path must start with / and hold no ?, #, whitespace, or "
                "control character"
            )
        if path in allowed:
            raise SpecError(
                f"{label}: {path} is on the guard's allowlists (ALLOWED_WRITES, "
                "READ_ONLY_POSTS, DRY_RUN_POSTS), so a spec may not tolerate it"
            )
        if (method, path) in entries:
            raise SpecError(f"{label} appears twice")
        entries.append((method, path))
    return tuple(entries)


def parse_expect_refused(where: str, value: object) -> tuple[str, ...]:
    """The `expect_refused` key: a list of `"POST <path>"` strings, each a key of
    REFUSED_POSTS exactly (`{id}` included), each once."""
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise SpecError(f'{where}: "expect_refused" must be an array of strings')
    paths: list[str] = []
    for i, entry in enumerate(value, 1):
        label = f"{where}: expect_refused entry {i} ({entry!r})"
        method, _, path = entry.partition(" ")
        if method != "POST" or path not in REFUSED_POSTS:
            raise SpecError(
                f'{label} must be "POST <path>" naming a path of REFUSED_POSTS '
                f"({', '.join(sorted(REFUSED_POSTS))})"
            )
        if path in paths:
            raise SpecError(f"{label} appears twice")
        paths.append(path)
    return tuple(paths)


def refused_post_path(method: str, url: str, base_url: str, paths: Iterable[str]) -> str | None:
    """The REFUSED_POSTS path of `paths` a request is, or None: a POST to the stack's
    own origin, with no query or fragment, whose path is `base_url`'s own path plus the
    pattern with `{id}` one canonical lowercase UUID, compared as the browser sent it."""
    if method.upper() != "POST" or _origin(url) != _origin(base_url):
        return None
    parts = urlsplit(url)
    if parts.query or parts.fragment or "?" in url or "#" in url:
        return None
    prefix = urlsplit(base_url).path.rstrip("/")
    for path in paths:
        pattern = re.escape(prefix + path).replace(re.escape("{id}"), UUID_PATTERN)
        if re.fullmatch(pattern, parts.path):
            return path
    return None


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
    user = data["user"] if data["user"] == SIGNED_OUT else check_user(where, data["user"])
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
    # An upload's file sits in the spec's own folder: the file's folder when the spec
    # was read from one, else scripts/manual_shot_specs/<page>.
    folder = path.parent if path else SPEC_DIR / page
    steps = tuple(_parse_step(where, i, s, folder) for i, s in enumerate(raw_steps, 1))
    pins = tuple(_parse_pin(where, i, p) for i, p in enumerate(raw_pins, 1))
    if not pins:
        raise SpecError(f"{where}: a figure needs at least one pin")
    seen: set[int] = set()
    for pin in pins:
        if pin.n in seen:
            raise SpecError(f"{where}: pin number {pin.n} appears twice")
        seen.add(pin.n)
    expect_refused = parse_expect_refused(where, data.get("expect_refused", []))
    proving = any(s.proves_refusal for s in steps)
    if expect_refused and not proving:
        raise SpecError(
            f'{where}: a spec with "expect_refused" needs an expect step with '
            "proves_refusal = true, the read that shows the refusal's cause is present "
            "before the step that sends the request"
        )
    if proving and not expect_refused:
        raise SpecError(f'{where}: "proves_refusal" applies only to a spec with "expect_refused"')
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
        tolerate_blocked=parse_tolerated(where, data.get("tolerate_blocked", [])),
        expect_refused=expect_refused,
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


def drag_points(
    source: Box,
    target: Box | None,
    offset: tuple[int, int] | None,
    viewport: tuple[int, int],
) -> tuple[tuple[float, float], tuple[float, float]]:
    """A drag's start and drop points in the page, CSS pixels.

    It starts at the source element's centre. With a target element it drops at the
    target's centre, or `offset` from the target's top left when the step gives one;
    without a target it drops `offset` from the start. Both points must lie inside
    the viewport (the mouse cannot reach past it): refused otherwise, naming the point.
    """
    start = (source.x + source.w / 2, source.y + source.h / 2)
    if target is None:
        assert offset is not None
        end = (start[0] + offset[0], start[1] + offset[1])
    elif offset is None:
        end = (target.x + target.w / 2, target.y + target.h / 2)
    else:
        end = (target.x + offset[0], target.y + offset[1])
    for name, (x, y) in (("start", start), ("drop", end)):
        if not (0 <= x < viewport[0] and 0 <= y < viewport[1]):
            raise ShotError(
                f"the drag's {name} point, x {_num(x)} and y {_num(y)}, lies outside the "
                f"{viewport[0]}x{viewport[1]} viewport"
            )
    return start, end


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
    """True for a request a capture may send: a read (GET, HEAD, OPTIONS, any origin),
    or a POST to the stack itself (the same scheme, host, and port as `base_url`) at a
    path under `base_url`'s own path that is
    - one of ALLOWED_WRITES (the sign-in or the token refresh) or of READ_ONLY_POSTS
      exactly, with no query string;
    - a key of DRY_RUN_POSTS exactly, with a query string that is exactly one of its
      values.
    The path and the query are compared as the browser sends them, never decoded, so
    an encoded, dot-segment, doubled-slash, or trailing-slash spelling of an allowed
    path is refused."""
    if method.upper() in READ_METHODS:
        return True
    if method.upper() != "POST" or _origin(url) != _origin(base_url):
        return False
    prefix = urlsplit(base_url).path.rstrip("/")
    parts = urlsplit(url)
    exact = {prefix + path for path in (*ALLOWED_WRITES, *READ_ONLY_POSTS)}
    if not parts.query and parts.path in exact:
        return True
    return any(
        parts.path == prefix + path and parts.query in queries
        for path, queries in DRY_RUN_POSTS.items()
    )


@dataclass(frozen=True)
class Blocked:
    """A request the guard aborted: its method and its whole URL as the browser sent
    it, and, for an allowed POST answered with a redirect, `answered`, the text that
    says so. Printed as `<METHOD> <url without its query>` and that text."""

    method: str
    url: str
    answered: str = ""

    def __str__(self) -> str:
        text = f"{self.method} {self.url.split('?', 1)[0]}"
        return f"{text} {self.answered}" if self.answered else text


def make_guard(
    blocked: list[Blocked],
    base_url: str,
    expect_refused: tuple[str, ...] = (),
    refused: list[tuple[str, int]] | None = None,
    proven: Callable[[], bool] = lambda: False,
):
    """The browser context's route handler.

    A read continues. Any other request `is_allowed_request` refuses is aborted and
    recorded in `blocked` (a `Blocked`, its whole URL kept). An allowed POST is
    sent by the guard itself (`route.fetch` with no redirect followed) and its answer
    handed to the page, so a redirect can never carry the browser on to an unchecked
    request: an answer from 300 to 399 is not handed on, the request is aborted, and
    `blocked` records it, printed `<METHOD> <url> answered <status>, a redirect to
    <target>` (queries left out). An allowed POST that gets no answer is aborted as a failed
    request and not recorded.

    A POST that is one of `expect_refused` (`refused_post_path`, the spec's
    REFUSED_POSTS paths) is sent by the guard the same way, once a figure, and only after
    `proven()` holds (the spec's `proves_refusal` read passed; before it, the request
    is aborted unsent and recorded): its path and status are appended to `refused`, and
    its answer reaches the page only when the status is the refusal REFUSED_POSTS names;
    any other answer is aborted and recorded, and so is a second send."""
    sent = refused if refused is not None else []

    def guard(route, request) -> None:
        from playwright.sync_api import Error as PlaywrightError

        method = request.method
        if method.upper() in READ_METHODS:
            route.continue_()
            return
        path = refused_post_path(method, request.url, base_url, expect_refused)
        if path is not None:
            if not proven():
                blocked.append(
                    Blocked(
                        method,
                        request.url,
                        "not sent: the page sent it before the spec's proves_refusal read "
                        "passed, and that read must first show the refusal's cause",
                    )
                )
                route.abort()
                return
            if any(p == path for p, _ in sent):
                blocked.append(
                    Blocked(
                        method,
                        request.url,
                        "sent again; a request a spec expects refused is sent once a figure",
                    )
                )
                route.abort()
                return
            try:
                response = route.fetch(max_redirects=0)
            except PlaywrightError:
                sent.append((path, 0))
                blocked.append(Blocked(method, request.url, "got no answer"))
                route.abort()
                return
            sent.append((path, response.status))
            if response.status != REFUSED_POSTS[path]:
                blocked.append(
                    Blocked(
                        method,
                        request.url,
                        f"answered {response.status} where the stack must refuse it with "
                        f"{REFUSED_POSTS[path]}; the stack may have changed, so reseed it "
                        "(make seed-manual) before the next capture",
                    )
                )
                route.abort()
                return
            try:
                route.fulfill(response=response)
            except PlaywrightError:
                pass
            return
        if not is_allowed_request(method, request.url, base_url):
            blocked.append(Blocked(method, request.url))
            route.abort()
            return
        try:
            response = route.fetch(max_redirects=0)
        except PlaywrightError:
            route.abort()
            return
        if 300 <= response.status <= 399:
            target = urljoin(request.url, response.headers.get("location", ""))
            blocked.append(
                Blocked(
                    method,
                    request.url,
                    f"answered {response.status}, a redirect to {target.split('?', 1)[0]}",
                )
            )
            route.abort()
            return
        try:
            route.fulfill(response=response)
        except PlaywrightError:
            # The page gave up on the request while it was answered (an aborted
            # fetch); there is nothing left to hand the answer to.
            pass

    return guard


def upload_payload(path: Path) -> dict:
    """The file an upload step gives the page, as bytes the tool read itself (its name,
    its type by extension, its content). Never a path: Chromium leaves a file read from
    disk out of the request body a route handler sees, so the guard's own send of an
    allowed POST (`make_guard`) would carry the form without the file."""
    kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return {"name": path.name, "mimeType": kind, "buffer": path.read_bytes()}


def not_visible(what: str, selector: str) -> str:
    """The refusal for a clip or pin element that is found but not visible."""
    return f"{what} ({selector}): the element is not visible"


def is_tolerated(entry: tuple[str, str], request: Blocked, base_url: str) -> bool:
    """True when a blocked request is the one a `tolerate_blocked` entry names: the
    same method, the stack's own origin, a path equal character for character to
    `base_url`'s own path plus the entry's path, and no query. A redirect is never
    tolerated."""
    method, path = entry
    if request.answered or request.method != method:
        return False
    if _origin(request.url) != _origin(base_url):
        return False
    parts = urlsplit(request.url)
    prefix = urlsplit(base_url).path.rstrip("/")
    return parts.path == prefix + path and not parts.query and not parts.fragment


def refuse_unsent(expect_refused: tuple[str, ...], refused: list[tuple[str, int]]) -> None:
    """Fail the figure when its page never sent a request its spec expects refused:
    the figure's state is the refusal's answer, and without the request it is not."""
    missing = [p for p in expect_refused if not any(s == p for s, _ in refused)]
    if missing:
        raise ShotError(
            f"the spec expects POST {', POST '.join(missing)} refused, and the page never "
            "sent it; a step must send it (the figure shows the refusal's answer)"
        )


def refuse_writes(
    blocked: list[Blocked],
    tolerated: tuple[tuple[str, str], ...] = (),
    check: bool = False,
    base_url: str = "",
) -> list[str]:
    """Fail the figure when the guard blocked a request its page sent: a write it
    refused, or an allowed POST answered with a redirect it did not follow.

    A blocked request that a `tolerate_blocked` entry names (`is_tolerated`) does not
    fail the figure in check mode, and the entries it matched are returned, each once,
    as `<METHOD> <path>`; in capture mode it still fails the figure. The guard aborted
    it either way: tolerating a request never lets it reach the stack."""
    refused: list[Blocked] = []
    hits: list[str] = []
    for request in blocked:
        entry = next((e for e in tolerated if is_tolerated(e, request, base_url)), None)
        if entry is None:
            refused.append(request)
        elif f"{entry[0]} {entry[1]}" not in hits:
            hits.append(f"{entry[0]} {entry[1]}")
    if refused:
        raise ShotError(
            f"the capture blocked a request the page sent "
            f"({', '.join(str(r) for r in refused)}); a capture is read-only, so a step "
            "must not save, and a redirect is not followed"
        )
    if hits and not check:
        raise ShotError(
            f"the capture blocked a request the page sent ({', '.join(hits)}) that the "
            "spec's tolerate_blocked names; it is tolerated only under --check, so capture "
            "this figure from a stack where its page does not send it"
        )
    return hits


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
        blocked: list[Blocked] = []
        self.refused: list[tuple[str, int]] = []
        self.proven = False
        guard = make_guard(
            blocked, self.base_url, spec.expect_refused, self.refused, lambda: self.proven
        )
        context.route("**/*", guard)
        return context, blocked

    def session(self, spec: FigureSpec) -> dict | None:
        """The account's signed-in storage state, signing in the first time; None for
        a signed-out figure, which signs in as no one."""
        if spec.user == SIGNED_OUT:
            return None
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

    DRAG_STEPS = 12

    def _drag(self, page, step: Step, what: str) -> None:
        """Press the mouse on the source, move it to the drop point in DRAG_STEPS
        moves, and release it (`drag_points`): the pointer events a React Flow handle
        reads, and in Chromium the HTML5 drag and drop a palette card starts."""
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        source = self._one(page, step.selector, what, visible=True)
        source.scroll_into_view_if_needed()
        target_box = None
        if step.to is not None:
            target = self._one(page, step.to, what, visible=True)
            target_box = self._box(target, what, step.to)
        source_box = self._box(source, what, step.selector)
        viewport = page.viewport_size
        try:
            start, end = drag_points(
                source_box, target_box, step.offset, (viewport["width"], viewport["height"])
            )
        except ShotError as exc:
            raise ShotError(f"{what}: {exc}") from None
        # Hovering first has Playwright check that the source takes the pointer at its
        # centre, the drag's start: another element over it fails the step here instead
        # of taking the press.
        try:
            source.hover(timeout=self.STEP_TIMEOUT_MS)
        except PlaywrightTimeout:
            raise ShotError(
                f"{what}: {step.selector} cannot take the pointer (hidden, moving, or under "
                f"another element) within {self.STEP_TIMEOUT_MS // 1000} s"
            ) from None
        page.mouse.move(*start)
        page.mouse.down()
        page.mouse.move(*end, steps=self.DRAG_STEPS)
        page.mouse.up()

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
            if step.proves_refusal:
                self.proven = True
        elif step.action == "hover":
            self._one(page, step.selector, what).hover()
        elif step.action == "fill":
            field = self._one(page, step.selector, what)
            try:
                field.fill(step.text, timeout=self.STEP_TIMEOUT_MS)
            except PlaywrightTimeout:
                raise ShotError(
                    f"{what}: {step.selector} cannot be filled (not a visible, enabled, "
                    f"editable field) within {self.STEP_TIMEOUT_MS // 1000} s"
                ) from None
        elif step.action == "select":
            try:
                self._one(page, step.selector, what).select_option(
                    step.option, timeout=self.STEP_TIMEOUT_MS
                )
            except PlaywrightTimeout:
                raise ShotError(
                    f"{what}: {step.selector} has no option {step.option!r} (by value or "
                    f"label), or is not selectable, within {self.STEP_TIMEOUT_MS // 1000} s"
                ) from None
        elif step.action == "upload":
            field = self._one(page, step.selector, what)
            try:
                field.set_input_files(upload_payload(step.file), timeout=self.STEP_TIMEOUT_MS)
            except PlaywrightTimeout:
                raise ShotError(
                    f"{what}: {step.selector} took no file within {self.STEP_TIMEOUT_MS // 1000} s"
                ) from None
        elif step.action == "drag":
            self._drag(page, step, what)
        elif step.until is None:
            self._one(page, step.selector, what).click(modifiers=list(step.modifiers))
        else:
            for _ in range(step.max):
                if page.locator(step.until).count():
                    return
                self._one(page, step.selector, what).click(modifiers=list(step.modifiers))
                self._settle(page, what)
            if not page.locator(step.until).count():
                raise ShotError(
                    f"{what}: {step.until} still matches nothing after {step.max} clicks "
                    f"on {step.selector}"
                )

    def figure(self, spec: FigureSpec) -> tuple[bytes | None, Box, dict[int, Placed], list[str]]:
        """Reach the spec's state; return (png or None in check mode, clip, placed pins,
        the `tolerate_blocked` entries a blocked request matched, check mode only)."""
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
            refuse_writes(blocked, spec.tolerate_blocked, self.check, self.base_url)
            refuse_unsent(spec.expect_refused, self.refused)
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
            # Again, for a request the page sent while the pins were measured and the
            # image taken (a debounced save that fired late): the image may show a state
            # the product would have saved.
            tolerated = refuse_writes(blocked, spec.tolerate_blocked, self.check, self.base_url)
            if spec.user != SIGNED_OUT:
                self.sessions[spec.user] = context.storage_state()
            return png, clip, boxes, tolerated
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
                png, clip, boxes, tolerated = runner.figure(spec)
            except ShotError as exc:
                raise ShotError(f"{spec.id}: {exc}") from None
            except PlaywrightError as exc:
                # The first line names the call and the cause; the call log is noise here.
                first = str(exc).strip().splitlines()[0] if str(exc).strip() else repr(exc)
                raise ShotError(f"{spec.id}: {first}") from None
            if check:
                who = "signed out" if spec.user == SIGNED_OUT else f"as {spec.user}"
                note = f"; tolerated {', '.join(tolerated)}" if tolerated else ""
                out(f"{spec.id}: ok ({len(boxes)} pins found, {who}{note})")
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
