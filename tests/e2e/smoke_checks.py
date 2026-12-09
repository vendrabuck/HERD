"""The page checks of the Playwright smoke pass (issue #1303).

`check_page` opens one URL in a Playwright page and returns every problem it
found, as text, empty when the page is sound. It fails a page when:

- the load did not reach network idle (no request for 500 ms) within
  PAGE_TIMEOUT_MS, or the browser ended on another path (a guard redirect);
- the page's landmark (its heading, or the control that defines it), or
  any of the further landmarks the caller names (`also`: on a parameter page,
  the loaded object's name), is not visible within PAGE_TIMEOUT_MS, or a
  landmark that names a `value` does not show it within that time;
- a console message of type `error` or `assert`, or an uncaught exception
  (`pageerror`), arrived between the start of the navigation and the end of
  the checks. Warnings and the other levels do not count. A message is
  excused only by its exact text in KNOWN_CONSOLE_ERRORS, with a reason, or
  when it is Chromium's own report of an excused response (below): a line
  that starts with FAILED_RESOURCE_PREFIX and names that response's URL;
- the browser refused a load under the page's Content-Security-Policy (issue
  #1332). Two signals are read. The first is the browser's
  `securitypolicyviolation` event, recorded in every document and frame the
  page loads while the probe is attached (an init script hands each event to
  a Playwright binding), and reported as `CSP violation: <directive> <blocked
  URI>`, the event's `effectiveDirective` and `blockedURI` (with ` (report
  only)` added for a report-only policy's event). The second is a console
  error whose text holds CSP_MARKER, reported as `CSP violation: <text>`
  unless it holds the blocked URI of a recorded event, in which case it is
  that event's own console line and the event already reported it. Each
  signal catches a refusal the other misses in Chromium 159: a refused `eval`
  logs no console line, and a page refused as a frame fires no event in the
  page that frames it. No KNOWN_CONSOLE_ERRORS entry excuses either;
- the caller names the policy the page must be served with (`policy`, the
  gateway's from `gateway_policy()`) and the page's document answer carried
  another `Content-Security-Policy`, or none, so a page that logs no violation
  is known to have run under the policy;
- a same-origin request failed at the network level, or answered 400 or
  above, in the same window; a caller excuses one by method, path, and status
  (`AllowedResponse`, each with a reason);
- the page's last control cannot be brought into view with the mouse wheel,
  or a control whose centre is below the viewport has no scroll container
  around it in a document that does not scroll, the invariant #1260 pinned
  at unit level in
  `frontend/src/test/pages/pageScrollContainer.test.tsx` (see
  `last_control_problem`), unless the caller names why the page is exempt.

Used by `tests/e2e/test_smoke_playwright.py` against the stack and proven
without a stack by `tests/e2e/test_smoke_checks_playwright.py`.
"""

from __future__ import annotations

import itertools
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect

from .smoke_routes import AllowedResponse, Landmark

# The budget for the navigation to reach network idle, and again for the
# landmark to show: the repo's usual e2e wait (WAIT_MS in sibling modules).
PAGE_TIMEOUT_MS = 15_000

CONSOLE_ERROR_TYPES = ("error", "assert")

# Exact console texts a page load may log, each with the reason it is benign.
# Empty: no page load logs one today. Add an entry only with its reason, and
# only as an exact text, never a prefix or a pattern.
KNOWN_CONSOLE_ERRORS: dict[str, str] = {}

# How Chromium reports, as a console error, a response of status 400 or above.
FAILED_RESOURCE_PREFIX = "Failed to load resource: the server responded with a status of "

# The text in the console errors Chromium 159 logs for the Content-Security-Policy
# refusals that it logs at all ("Loading the image '<url>' violates the
# following Content Security Policy directive: ..."); a refused `eval` logs
# none, so the violation events are the first signal (LoadProbe).
CSP_MARKER = "Content Security Policy"

# Hands every `securitypolicyviolation` event of a document to the Playwright
# binding whose name replaces %s (LoadProbe.attach). Added as an init script,
# so it listens before any of the document's own scripts run. The event is
# dispatched at the element that caused it, or at the document itself; the
# listener sits on the document in the capture phase, so it sees both.
_CSP_RECORDER_JS = """
document.addEventListener('securitypolicyviolation', (event) => {
  const record = window[%s];
  if (typeof record === 'function') {
    record({
      directive: event.effectiveDirective || event.violatedDirective || '',
      blocked: event.blockedURI || '',
      disposition: event.disposition || '',
    });
  }
}, true);
"""
_CSP_BINDING_NUMBERS = itertools.count()

# The gateway's dynamic configuration, which declares the frontend router's
# Content-Security-Policy (the `frontend-csp` middleware, issue #1332).
TRAEFIK_DYNAMIC = Path(__file__).resolve().parents[2] / "infra" / "traefik" / "dynamic.yml"


def gateway_policy() -> str:
    """The Content-Security-Policy the gateway sends on the frontend router."""
    middlewares = yaml.safe_load(TRAEFIK_DYNAMIC.read_text())["http"]["middlewares"]
    return middlewares["frontend-csp"]["headers"]["contentSecurityPolicy"]


# Mouse-wheel driving for the last-control check (see last_control_problem):
# - WHEEL_DELTA_PX: the smallest wheel step in pixels. A step is larger only
#   while the control's point is further than that below the viewport, and
#   then that far (rounded down to a whole pixel), so no step carries the
#   control past the viewport while the control moves with the content its
#   scroll containers scroll (a scroll-linked transform, such as a parallax
#   effect, can move it further; HERD has none), and a page scroller of any
#   length takes a few steps.
# - STILL_STEPS: how many steps in a row may scroll nothing (the control
#   stays where it was and no scroll offset on the page changes) before the
#   page counts as stuck.
# - BOUND_FACTOR: the derived bound on the steps is BOUND_FACTOR times the
#   steps the scrollable distance needs at WHEEL_DELTA_PX each, plus
#   STILL_STEPS, re-read before every step, so it rises as the page grows.
# - MAX_WHEEL_STEPS: the backstop, the most steps on any page, whatever the
#   derived bound says; it stops a page that keeps growing as it scrolls
#   (each growth raises the derived bound). A step takes about 50 ms (two
#   animation frames and the measurement, also on the seeded /reporting's
#   11,000 elements), so the backstop caps the wheel at about 25 s on one
#   page. 500 steps of 400 px are 200,000 px of scrolling, so an inner list
#   under the wheel point of about 6,200 rows of 32 px still passes when the
#   control sits less than 400 px below the fold (measured: 6,200 pass in 497
#   steps, 6,250 fail at the backstop); HERD's longest is the device group
#   page's TransferList of 1,067 seeded devices (34,144 px). A page that loads
#   more on each of 500 steps reaches the backstop too.
WHEEL_DELTA_PX = 400
STILL_STEPS = 6
BOUND_FACTOR = 2
MAX_WHEEL_STEPS = 500

# The root a page under AppLayout renders in (AppLayout.tsx's <main>).
LAYOUT_ROOT = "#main-content"


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


@dataclass
class LoadProbe:
    """Everything a page reported between attach and detach, same-origin
    requests only for the network side. Content-Security-Policy violation
    events are recorded from every document the page loads after attach
    (`csp_events`: directive, blocked URI, disposition)."""

    origin: str
    console: list[tuple[str, str, str]] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    failed_requests: list[str] = field(default_factory=list)
    error_responses: list[tuple[str, str, int, str]] = field(default_factory=list)
    csp_events: list[tuple[str, str, str]] = field(default_factory=list)
    _csp_hooks: list = field(default_factory=list, repr=False)

    def _on_console(self, msg) -> None:
        if msg.type in CONSOLE_ERROR_TYPES:
            location = msg.location or {}
            self.console.append((msg.type, msg.text, location.get("url", "")))

    def _on_page_error(self, exc) -> None:
        self.page_errors.append(str(exc))

    def _on_request_failed(self, request) -> None:
        if origin_of(request.url) == self.origin:
            path = urlsplit(request.url).path
            self.failed_requests.append(f"{request.method} {path}: {request.failure}")

    def _on_response(self, response) -> None:
        if response.status >= 400 and origin_of(response.url) == self.origin:
            path = urlsplit(response.url).path
            self.error_responses.append(
                (response.request.method, path, response.status, response.url)
            )

    def _on_csp_violation(self, _source, event) -> None:
        self.csp_events.append(
            (str(event["directive"]), str(event["blocked"]), str(event["disposition"]))
        )

    def attach(self, page) -> None:
        page.on("console", self._on_console)
        page.on("pageerror", self._on_page_error)
        page.on("requestfailed", self._on_request_failed)
        page.on("response", self._on_response)
        # A binding name of this probe's own, so two probes never share one.
        name = f"__herdSmokeCspViolation{next(_CSP_BINDING_NUMBERS)}"
        self._csp_hooks = [
            page.expose_binding(name, self._on_csp_violation),
            page.add_init_script(_CSP_RECORDER_JS % json.dumps(name)),
        ]

    def detach(self, page) -> None:
        page.remove_listener("console", self._on_console)
        page.remove_listener("pageerror", self._on_page_error)
        page.remove_listener("requestfailed", self._on_request_failed)
        page.remove_listener("response", self._on_response)
        for hook in self._csp_hooks:
            hook.close()
        self._csp_hooks = []

    def problems(self, allowed: tuple[AllowedResponse, ...] = ()) -> list[str]:
        out: list[str] = []
        excused_urls: set[str] = set()
        for method, path, status, url in self.error_responses:
            if any(
                a.method == method and a.status == status and re.fullmatch(a.path, path)
                for a in allowed
            ):
                excused_urls.add(url)
            else:
                out.append(f"{method} {path} answered {status}")
        out.extend(f"request failed: {line}" for line in self.failed_requests)
        out.extend(f"uncaught exception: {text}" for text in self.page_errors)
        for directive, blocked, disposition in self.csp_events:
            line = " ".join(part for part in ("CSP violation:", directive, blocked) if part)
            out.append(line + (" (report only)" if disposition == "report" else ""))
        blocked_uris = [blocked for _, blocked, _ in self.csp_events if blocked]
        for kind, text, url in self.console:
            where = f" (at {url})" if url else ""
            if CSP_MARKER in text:
                if not any(blocked in text for blocked in blocked_uris):
                    out.append(f"CSP violation: {text}{where}")
                continue
            if text in KNOWN_CONSOLE_ERRORS:
                continue
            if text.startswith(FAILED_RESOURCE_PREFIX) and url in excused_urls:
                continue
            out.append(f"console {kind}: {text}{where}")
        return out


def locate(page, landmark: Landmark):
    if landmark.kind == "css":
        return page.locator(landmark.name)
    if landmark.kind == "text":
        return page.get_by_text(landmark.name, exact=True)
    if landmark.pattern:
        return page.get_by_role(landmark.kind, name=re.compile(rf"^(?:{landmark.name})$"))
    return page.get_by_role(landmark.kind, name=landmark.name, exact=True)


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__


# Marks the page's last control with data-smoke-last and describes it. A
# control is a link, button, form field, summary, or an element with a
# control role or a non-negative tabindex, inside the root, at least 2x2 px,
# visible (`checkVisibility`, so not inside a closed <details>), and not inside
# a dialog, an inert or aria-hidden subtree, or a fixed-position box. A
# control inside a scroll container nested in the page's
# own scroll container stands for that nested container instead (it is
# reached by scrolling the nested box, a different check): the nested box is
# then the candidate, and its bottom edge is what must come into view. The
# last control is the candidate whose bottom edge is lowest at load. A scroll
# container here is an element whose computed overflow-y is auto or scroll and
# whose content is taller than its box.
#
# Before it marks anything it returns an error when a control's centre is
# below the viewport while none of the control's ancestors (inside the root or
# not) is a scroll container and the document does not scroll: nothing can
# bring that control into view, so the page fails without the wheel being
# turned, even when an inner list elsewhere on the page holds a lower control
# and scrolls (the #1260 defect beside a long list, #1303 review). The lowest
# such control is the one named.
_MARK_LAST_CONTROL_JS = r"""
(rootSelector) => {
  const root = rootSelector ? document.querySelector(rootSelector) : document.body;
  if (!root) return { error: `the page has no ${rootSelector} element` };
  for (const old of document.querySelectorAll('[data-smoke-last]')) {
    old.removeAttribute('data-smoke-last');
  }
  const CONTROLS = 'a[href], button, input:not([type="hidden"]), select, textarea, summary, ' +
    '[role="button"], [role="link"], [role="checkbox"], [role="switch"], [role="tab"], ' +
    '[tabindex]:not([tabindex="-1"])';
  const describe = (el) => {
    const label = el.getAttribute('aria-label') || (el.textContent || '').trim().slice(0, 60) ||
      el.getAttribute('name') || el.id || el.getAttribute('type') || '';
    return `${el.tagName.toLowerCase()} "${label}"`;
  };
  const scrolls = (el) => {
    const style = getComputedStyle(el);
    return (style.overflowY === 'auto' || style.overflowY === 'scroll') &&
      el.scrollHeight > el.clientHeight + 1;
  };
  // checkVisibility is false inside a closed <details> (its content is
  // content-visibility: hidden) and for a visibility of hidden or collapse.
  // content-visibility: auto is not asked about: it skips content merely
  // because it is off screen, which is exactly where a last control sits.
  const shown = (el) => {
    const box = el.getBoundingClientRect();
    return box.width >= 2 && box.height >= 2 && getComputedStyle(el).visibility === 'visible' &&
      el.checkVisibility({ visibilityProperty: true });
  };
  const outOfFlow = (el) => {
    for (let a = el; a && a !== root; a = a.parentElement) {
      if (a.tagName === 'DIALOG' || a.hasAttribute('inert') ||
          a.getAttribute('aria-hidden') === 'true') return true;
      if (getComputedStyle(a).position === 'fixed') return true;
    }
    return false;
  };
  const scrollChain = (el) => {
    const chain = [];
    for (let a = el.parentElement; a && root.contains(a); a = a.parentElement) {
      if (scrolls(a)) chain.push(a);
    }
    return chain;
  };
  // Whether the document itself scrolls: the viewport takes the root
  // element's overflow, or the body's when the root element's is visible.
  const documentScrolls = () => {
    const doc = document.scrollingElement || document.documentElement;
    const html = document.documentElement;
    const source = getComputedStyle(html).overflowY === 'visible' && document.body
      ? document.body : html;
    const overflow = getComputedStyle(source).overflowY;
    return overflow !== 'hidden' && overflow !== 'clip' && doc.scrollHeight > doc.clientHeight + 1;
  };
  const heldByAScroller = (el) => {
    for (let a = el.parentElement; a; a = a.parentElement) {
      if (scrolls(a)) return true;
    }
    return documentScrolls();
  };
  const controls = [...root.querySelectorAll(CONTROLS)].filter((el) => shown(el) && !outOfFlow(el));
  // A control whose centre is below the viewport, with no scroll container
  // among its ancestors and a document that does not scroll, can never be
  // scrolled to, whatever else the wheel moves (an inner list under the wheel
  // point can hold the lowest control and still scroll). The lowest such
  // control is reported.
  let stranded = null;
  for (const el of controls) {
    if (heldByAScroller(el)) continue;
    const box = el.getBoundingClientRect();
    const centre = box.top + box.height / 2;
    if (centre >= window.innerHeight && (!stranded || centre > stranded.centre)) {
      stranded = { el, centre };
    }
  }
  if (stranded) {
    return {
      error: `the control ${describe(stranded.el)} cannot be reached with the mouse wheel: ` +
        `its centre is at y=${Math.round(stranded.centre)}, below the ${window.innerHeight} px ` +
        'viewport, and no scroll container holds it',
    };
  }
  const candidates = new Map();
  for (const el of controls) {
    const chain = scrollChain(el);
    if (chain.length >= 2) {
      const nested = chain[chain.length - 2];
      if (!candidates.has(nested)) candidates.set(nested, 'scroller');
    } else {
      candidates.set(el, 'control');
    }
  }
  if (candidates.size === 0) return { none: true };
  let last = null;
  let lastBottom = -Infinity;
  for (const el of candidates.keys()) {
    const bottom = el.getBoundingClientRect().bottom;
    if (bottom > lastBottom) {
      last = el;
      lastBottom = bottom;
    }
  }
  const kind = candidates.get(last);
  last.setAttribute('data-smoke-last', kind);
  const box = last.getBoundingClientRect();
  return {
    label: describe(last),
    kind,
    top: box.top,
    bottom: box.bottom,
    viewport: window.innerHeight,
    scrollers: scrollChain(last).map(describe),
  };
}
"""

# Whether the marked control can be hit where a user would point at it: its
# centre (a nested scroll container: 4 px above its bottom edge) is inside the
# viewport and `elementFromPoint` there returns the control or something inside
# it. Its own pointer-events are forced on for the probe, so a disabled control
# styled `pointer-events: none` is still found under the point. Before it
# measures, it scrolls each overflow-x auto or scroll ancestor sideways so the
# control is horizontally inside it (a wide table's last column); it never
# scrolls vertically. It also returns `inView`, whether that point is inside
# the viewport and the control or an element inside it is among the elements
# `elementsFromPoint` returns there with the control's pointer-events forced
# on the same way: the browser's own hit test, so a point that an ancestor's
# overflow, clip-path, or contain: paint clips away is not in view, a point
# under another element is, and zoom, transforms, and an absolutely
# positioned control outside a box that does not contain it are measured as
# the browser paints them (only the wording of a failure depends on it);
# `scrolled`, the summed vertical scroll offset the wheel loop compares;
# `below`, how far the point it measures sits below the viewport's bottom
# edge; and `distance` and `steps`, the scrollable distance seen so far and
# the wheel steps of `delta` px it needs.
#
# The scrollable distance counts every scroll container (overflow-y auto or
# scroll, content taller than its box) among the control's ancestors or among
# the wheel point's element and its ancestors, and the document when it
# scrolls: each counts its scroll range (scrollHeight - clientHeight), the
# largest seen for it since _RESET_RANGES_JS, and needs at most
# ceil(range / delta) steps of delta px or more: each container counts by
# itself because one wheel step scrolls one container (Chromium does not pass
# the rest of a step on to the next container once the first reaches its end,
# even for a step many times the viewport's height).
_RESET_RANGES_JS = "() => { window.__smokeRanges = new Map(); }"

_REACH_JS = r"""
([wheelX, wheelY, delta]) => {
  const el = document.querySelector('[data-smoke-last]');
  if (!el) return { gone: true };
  const ranges = window.__smokeRanges || (window.__smokeRanges = new Map());
  const scrolls = (e) => {
    const style = getComputedStyle(e);
    return (style.overflowY === 'auto' || style.overflowY === 'scroll') &&
      e.scrollHeight > e.clientHeight + 1;
  };
  const count = (e) => {
    const range = Math.max(0, e.scrollHeight - e.clientHeight);
    ranges.set(e, Math.max(ranges.get(e) || 0, range));
  };
  const underWheel = document.elementFromPoint(wheelX, wheelY);
  for (const start of [el.parentElement, underWheel]) {
    for (let a = start; a; a = a.parentElement) {
      if (scrolls(a)) count(a);
    }
  }
  const doc = document.scrollingElement || document.documentElement;
  const html = document.documentElement;
  const source = getComputedStyle(html).overflowY === 'visible' && document.body
    ? document.body : html;
  const overflow = getComputedStyle(source).overflowY;
  if (overflow !== 'hidden' && overflow !== 'clip' && doc.scrollHeight > doc.clientHeight + 1) {
    count(doc);
  }
  let distance = 0;
  let steps = 0;
  for (const range of ranges.values()) {
    distance += range;
    steps += Math.ceil(range / delta);
  }
  // Sideways only: each overflow-x auto or scroll ancestor that has room to
  // scroll and holds the control outside its box is scrolled to centre it
  // (innermost first), as a user would with the horizontal scrollbar; the
  // vertical position is left to the wheel.
  for (let a = el.parentElement; a; a = a.parentElement) {
    const overflowX = getComputedStyle(a).overflowX;
    if ((overflowX !== 'auto' && overflowX !== 'scroll') || a.scrollWidth <= a.clientWidth) {
      continue;
    }
    const inner = el.getBoundingClientRect();
    const left = a.getBoundingClientRect().left + a.clientLeft;
    if (inner.left < left || inner.right > left + a.clientWidth) {
      a.scrollLeft += inner.left + inner.width / 2 - (left + a.clientWidth / 2);
    }
  }
  const box = el.getBoundingClientRect();
  const x = box.left + box.width / 2;
  const y = el.getAttribute('data-smoke-last') === 'scroller'
    ? box.bottom - Math.min(4, box.height / 2)
    : box.top + box.height / 2;
  // `hit` is the topmost element at the point; `inView` says whether the
  // control, or an element inside it, is anywhere in the browser's hit test
  // there (elementsFromPoint lists every element the browser hit-tests at
  // the point, covered ones included, and none that a clip such as overflow,
  // clip-path, or contain: paint cuts away there). Both read the point only
  // inside the viewport.
  let hit = null;
  let inView = false;
  if (x >= 0 && x < window.innerWidth && y >= 0 && y < window.innerHeight) {
    const before = el.style.pointerEvents;
    el.style.pointerEvents = 'auto';
    hit = document.elementFromPoint(x, y);
    inView = document.elementsFromPoint(x, y).some((e) => e === el || el.contains(e));
    el.style.pointerEvents = before;
  }
  const label = hit
    ? `${hit.tagName.toLowerCase()} "${(hit.textContent || '').trim().slice(0, 40)}"`
    : null;
  // How far everything on the page has scrolled: the document's offset plus
  // that of every element whose overflow-y is auto or scroll (an element at
  // offset 0 adds nothing, so its style is not read).
  let scrolled = (document.scrollingElement || document.documentElement).scrollTop;
  for (const e of document.querySelectorAll('*')) {
    if (e.scrollTop === 0) continue;
    const overflow = getComputedStyle(e).overflowY;
    if (overflow === 'auto' || overflow === 'scroll') scrolled += e.scrollTop;
  }
  return {
    reachable: hit !== null && (hit === el || el.contains(hit)),
    inView,
    top: box.top,
    bottom: box.bottom,
    hit: label,
    scrolled,
    below: y - window.innerHeight,
    distance: Math.round(distance),
    steps,
  };
}
"""

_TWO_FRAMES_JS = (
    "() => new Promise((resolve) => "
    "requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))"
)


def _wheel_point(page, root_selector: str | None) -> tuple[float, float]:
    """The centre of the visible part of the root, where the wheel is turned."""
    size = page.viewport_size or {"width": 1280, "height": 720}
    width, height = size["width"], size["height"]
    box = page.locator(root_selector).bounding_box() if root_selector else None
    if not box:
        return width / 2, height / 2
    left, top = max(box["x"], 0), max(box["y"], 0)
    right = min(box["x"] + box["width"], width)
    bottom = min(box["y"] + box["height"], height)
    return (left + right) / 2, (top + bottom) / 2


# One measurement of the wheel loop: the steps turned so far, the wheel delta
# of the last step in px (None before the first), the control's top and the
# summed scroll offset as _REACH_JS measured them (not rounded), and a note (a
# re-marked control), empty when there is none.
TraceEntry = tuple[int, int | None, float, float, str]


def trace_text(trace: list[TraceEntry]) -> str:
    """The wheel loop's measurements as text, every step accounted for.

    A run of consecutive steps with the same delta and the same top and
    offset as measured (the values the still stop compares, not rounded) and
    no note is written once as `a to b`, so a page stuck for its last steps
    adds one entry, not one per step; the measurement at load is `load`. The
    top and the offset are printed rounded to a pixel, so two neighbouring
    entries can print alike when they differ by less than a pixel.

    A run written once is shorter than its steps written one by one, so the
    longest trace has an entry per measurement: at most MAX_WHEEL_STEPS + 1
    of them, each at most 47 characters with its separator while every delta,
    top, and offset has at most seven digits (about 23.5 KB), plus one note
    when the control was marked again. The backstop failure of the infinite
    feed in tests/e2e/test_smoke_checks_playwright.py is 19,964 characters
    whole.
    """
    groups: list[list] = []
    for step, delta, top, scrolled, note in trace:
        last = groups[-1] if groups else None
        if (
            last is not None
            and not note
            and not last[4]
            and step == last[1] + 1
            and (delta, top, scrolled) == (last[2], last[3], last[5])
        ):
            last[1] = step
        else:
            groups.append([step, step, delta, top, note, scrolled])
    parts = []
    for first, final, delta, top, note, scrolled in groups:
        steps = "load" if first == 0 else str(first) if first == final else f"{first} to {final}"
        wheel = "-" if delta is None else f"{delta} px"
        part = f"{steps}: {wheel}, top {round(top)}, offset {round(scrolled)}"
        parts.append(f"{part} ({note})" if note else part)
    return (
        "the wheel's steps (steps: wheel delta, control top, summed scroll offset): "
        + "; ".join(parts)
    )


def last_control_problem(page, root_selector: str | None) -> str | None:
    """None when the mouse wheel brings the page's last control into reach.

    The wheel is turned over the page as a user would (Playwright's
    scroll_into_view_if_needed and click scroll even an `overflow: hidden` box
    programmatically, so they cannot prove a scroll defect, see
    docs/specs/TESTING.md), one step at a time with two animation frames after
    each to let it settle: smooth wheel scrolling does not animate in
    Playwright's headless Chromium, but scroll-snap animations do run, so the
    settle holds for pages without scroll-snap (HERD uses none). A step is
    WHEEL_DELTA_PX, or, while the point _REACH_JS measures on
    the control is further than that below the viewport, that far (rounded
    down): a step moves the control by at most the step's own delta, so a long
    step leaves the control at or below the viewport's bottom edge, never past
    the viewport, while the control moves with the content its scroll
    containers scroll (a scroll-linked transform, such as a parallax effect,
    can move it further; HERD has none), and a long page takes a few steps
    instead of one per WHEEL_DELTA_PX. A step over an inner list scrolls the list alone, the step
    that takes it to its end included, and the step after that chains to the
    container around it (proven stack-free for a step over sixty times the
    viewport's height).

    The wheel turns for as long as the steps make progress, and stops at the
    first of:
    - the control is reachable (_REACH_JS): the page passes;
    - STILL_STEPS steps in a row scroll nothing (the control's top and the
      summed scroll offset of the document and of every overflow-y auto or
      scroll element are both unchanged, so a step that scrolls an inner list
      under the wheel point is not still);
    - the derived bound: BOUND_FACTOR times the steps the scrollable distance
      needs (_REACH_JS `steps`, re-read before every step, so it rises as the
      page grows), plus STILL_STEPS, have run;
    - the backstop: MAX_WHEEL_STEPS steps have run (a page that keeps growing
      as it scrolls raises the derived bound with every step).
    The problem says which of the last three stopped the wheel, by how much
    the scrollable distance grew while the wheel turned when it grew, the
    derived bound in force at the last measurement and the backstop, and every
    measurement the loop took (trace_text). Its verdict is `is covered where
    a user points at it` when the point _REACH_JS measures is inside the
    viewport and the control, or an element inside it, is among the elements
    the browser hit-tests there (`inView`, read with `elementsFromPoint`) while
    another element is the topmost one, and `cannot be reached with the mouse
    wheel` otherwise: the point is outside the viewport, or a box clips it away
    from the control (overflow, clip-path, contain: paint), so no element of
    the control is there (issue #1899: a calendar row's reservation block
    under its twin was reported as out of the wheel's reach at y=691).
    `root_selector` None measures the whole document.

    A control no scroll container holds and whose centre is below the viewport
    fails the page before the wheel is turned (_MARK_LAST_CONTROL_JS). When the
    marked control leaves the page during the scroll, it is marked again once;
    a second departure, or no control left to mark, fails the page.
    """
    info = page.evaluate(_MARK_LAST_CONTROL_JS, root_selector)
    if info.get("error"):
        return info["error"]
    if info.get("none"):
        return None
    wheel_x, wheel_y = _wheel_point(page, root_selector)
    page.mouse.move(wheel_x, wheel_y)
    page.evaluate(_RESET_RANGES_JS)
    previous = None
    still = 0
    remarked = False
    state: dict = {}
    first_distance = None
    turned = 0
    delta: int | None = None
    note = ""
    trace: list[TraceEntry] = []
    while True:
        state = page.evaluate(_REACH_JS, [wheel_x, wheel_y, WHEEL_DELTA_PX])
        if state.get("gone"):
            if remarked:
                return f"the last control, {info['label']}, left the page while it was scrolled"
            label = info["label"]
            info = page.evaluate(_MARK_LAST_CONTROL_JS, root_selector)
            if info.get("error"):
                return info["error"]
            if info.get("none"):
                return f"the last control, {label}, left the page while it was scrolled"
            remarked = True
            note = f"{label} left the page, {info['label']} marked"
            continue
        if state["reachable"]:
            return None
        trace.append((turned, delta, state["top"], state["scrolled"], note))
        note = ""
        if first_distance is None:
            first_distance = state["distance"]
        bound = BOUND_FACTOR * state["steps"] + STILL_STEPS
        position = (state["top"], state["scrolled"])
        if position == previous:
            still += 1
            if still >= STILL_STEPS:
                stopped = (
                    f"the wheel stopped after {turned} steps, the last {STILL_STEPS} "
                    "of them scrolling nothing"
                )
                break
        else:
            still = 0
        previous = position
        if turned >= MAX_WHEEL_STEPS:
            stopped = f"the wheel stopped at the backstop of {MAX_WHEEL_STEPS} steps"
            break
        if turned >= bound:
            stopped = (
                f"the wheel stopped after {turned} steps, the bound for "
                f"{state['distance']} px of scrollable distance"
            )
            break
        delta = max(WHEEL_DELTA_PX, math.floor(state["below"]))
        page.mouse.wheel(0, delta)
        page.evaluate(_TWO_FRAMES_JS)
        turned += 1
    scrollers = ", ".join(info["scrollers"]) or "none"
    # In the hit test but not on top of it: something else lies over the
    # point, so the wheel did its part and the verdict says what covers the
    # control instead (`inView` is true only when the hit test found elements
    # at the point, so `hit`, the topmost of them, is set).
    covered = bool(state["inView"])
    verdict = (
        "is covered where a user points at it"
        if covered
        else "cannot be reached with the mouse wheel"
    )
    under = state["hit"] or "outside the viewport"
    problem = (
        f"the last control, {info['label']}, {verdict}: "
        f"it ends at y={state['bottom']:.0f} in a {info['viewport']} px "
        f"viewport (y={info['bottom']:.0f} at load), the point under its centre is "
        f"{under}{', another element' if covered else ''}, and its scroll containers are: "
        f"{scrollers}"
    )
    if first_distance is not None and state["distance"] > first_distance:
        stopped = (
            f"the scrollable distance grew from {first_distance} px to "
            f"{state['distance']} px while the wheel turned, and {stopped}"
        )
    return (
        f"{problem}; {stopped}; the bound in force was {bound} steps ({BOUND_FACTOR} times "
        f"the {state['steps']} steps of {WHEEL_DELTA_PX} px that {state['distance']} px of "
        f"scrollable distance needs, plus {STILL_STEPS}) and the backstop "
        f"{MAX_WHEEL_STEPS} steps; {trace_text(trace)}"
    )


def landmark_problem(page, landmark: Landmark) -> str | None:
    """None when the landmark is visible (and shows its `value`, when it names one).

    A landmark must match exactly one element (the visibility wait fails at
    once on a strict-mode violation). When the wait fails and the landmark
    matches more than one element, the problem says how many, rather than the
    wait's own first line, which hides that cause.
    """
    locator = locate(page, landmark)
    try:
        expect(locator).to_be_visible(timeout=PAGE_TIMEOUT_MS)
    except (AssertionError, PlaywrightError) as exc:
        count = locator.count()
        if count > 1:
            return f"{landmark.kind} {landmark.name!r} matches {count} elements, not one"
        return f"{landmark.kind} {landmark.name!r} did not render: {_first_line(exc)}"
    if landmark.value:
        try:
            expect(locator).to_have_value(landmark.value, timeout=PAGE_TIMEOUT_MS)
        except (AssertionError, PlaywrightError) as exc:
            return (
                f"{landmark.kind} {landmark.name!r} did not show {landmark.value!r}: "
                f"{_first_line(exc)}"
            )
    return None


def check_page(
    page,
    url: str,
    landmark: Landmark,
    *,
    in_layout: bool,
    scroll_exempt: str = "",
    allowed: tuple[AllowedResponse, ...] = (),
    also: tuple[Landmark, ...] = (),
    policy: str | None = None,
) -> list[str]:
    """Open `url` in `page` and return every problem found (empty: the page is sound).

    The last-control check runs only once every landmark rendered: a page
    that did not render has no last control worth judging. With `policy`, the
    document answer must carry exactly that Content-Security-Policy; a load
    that never got its document answer is already a problem of its own.
    """
    problems: list[str] = []
    probe = LoadProbe(origin_of(url))
    probe.attach(page)
    try:
        response = None
        try:
            response = page.goto(url, wait_until="networkidle", timeout=PAGE_TIMEOUT_MS)
        except PlaywrightError as exc:
            problems.append(
                f"the load did not reach network idle within {PAGE_TIMEOUT_MS} ms: "
                f"{_first_line(exc)}"
            )
        if policy is not None and response is not None:
            served = response.header_value("content-security-policy")
            if served != policy:
                problems.append(
                    f"the page was served with Content-Security-Policy {served!r}, not {policy!r}"
                )
        if urlsplit(page.url).path != urlsplit(url).path:
            problems.append(f"the browser ended at {page.url}, not at the page it opened")
        rendered = True
        for mark in (landmark, *also):
            problem = landmark_problem(page, mark)
            if problem:
                problems.append(problem)
                rendered = False
        if rendered and not scroll_exempt:
            problem = last_control_problem(page, LAYOUT_ROOT if in_layout else None)
            if problem:
                problems.append(problem)
    finally:
        probe.detach(page)
    problems.extend(probe.problems(allowed))
    return problems


def report(label: str, page, problems: list[str]) -> str:
    lines = [f"{label} ({page.url}): {len(problems)} problem(s)"]
    lines.extend(f"- {problem}" for problem in problems)
    return "\n".join(lines)
