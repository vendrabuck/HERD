"""Page helpers for the topology editor journeys of the smoke pass (issue #1303).

Every helper here reads the page the way a user meets it, and none needs a
stack: `tests/e2e/test_editor_checks_playwright.py` proves each one on pages
served inside the browser.

- `JourneyWatch` keeps the smoke pass's load checks on for a whole journey:
  the `LoadProbe` of `tests/e2e/smoke_checks.py` is attached before the first
  navigation and read after the last action, so a console error, an uncaught
  exception, a Content-Security-Policy violation, or a failed or 4xx/5xx
  same-origin request anywhere in between fails the journey (an
  `AllowedResponse` excuses one by method, path, and status, with its reason).
- `wait_canvas_ready` waits for the editor's ready state (TOPO-UI-13): the
  React Flow canvas visible, the toolbar's History button enabled, and the
  `Loading canvas...` cover gone.
- `label_contrasts` and `contrast_problems` measure what TOPO-UI-19 promises,
  each canvas label text at 4.5:1 or better against what is behind it, from
  the computed styles: the text's fill color (`-webkit-text-fill-color`,
  which computes to `color` unless set), its alpha multiplied by the
  `opacity` of the element and of every ancestor, and the background colors
  from the text's element up to the first opaque one, composited over white
  when none is opaque. Colors are converted by the browser's own canvas, so
  any CSS color syntax (`rgb`, `oklch`, a keyword) reads the same. A `filter`
  other than `none` on the element or an ancestor is reported as a problem,
  not measured. `contrast_problems` also fails when it measured fewer texts
  than the caller expects (`min_texts`). Limits: `opacity` fades the text
  only, not the backgrounds it is judged against; background images and text
  shadows are not taken into account; a covering element is not looked for
  (labels may sit under a floating bar); each element with its own text is
  judged by its own color, so a child span with another color is judged on
  its own.
- `flow_position` converts a point on the screen to the canvas coordinates
  React Flow stores, from the canvas's box and its viewport transform, the way
  React Flow's `screenToFlowPosition` does.
- `drag_to_canvas` drags a palette card onto the canvas with the pointer
  (Playwright's `drag_to`, a real HTML5 drag in Chromium, its dataTransfer
  carried to the drop).
- `floating_box` is the box of the nearest absolutely or fixed positioned
  ancestor of an element: for the equipment browser's search field, the
  floating panel that holds the browser, which has no role or test id.
- `wait_viewport_still` returns once the canvas's viewport transform has
  stayed the same for a few animation frames, so a box or a drop point read
  next is not one a pan or zoom is still moving.
- `drop_point_beside` finds where a drop puts a second node of a node's size
  wholly to its right, clear of it, inside the canvas, zooming out with the
  mouse wheel over that node until there is room. It exists because the editor's
  canvas fits its view when the first node appears on an empty canvas
  (React Flow's `fitView` stays queued until a node is measured), which at
  1280x720 zooms to the maximum, 2: a second device dropped a fixed number of
  pixels from the first can land on it and cover its handle, and a drag from
  that handle drags the covering node instead (#1303's first CI run).
- `pointer_drag` draws a line from one handle to another the way the passing
  wiring tests do (press, two stepped moves, release), after checking that
  each handle's center is the topmost element there (`elementFromPoint`), so
  a covered handle fails with the element that covers it, not with a dialog
  that never opens.
"""

from __future__ import annotations

from dataclasses import dataclass

from playwright.sync_api import expect

from .smoke_checks import LoadProbe, origin_of
from .smoke_routes import AllowedResponse

WAIT_MS = 15_000
# TOPO-UI-19 and WCAG 1.4.3: small text needs 4.5:1.
MIN_TEXT_CONTRAST = 4.5

LOADING_CANVAS = "Loading canvas..."


class JourneyWatch:
    """The smoke pass's console and request checks over a whole journey.

    Attached when constructed; `assert_clean` detaches and fails on any
    problem. As a context manager it asserts on a clean exit and, when the
    body raised, detaches and adds the problems seen so far to that error.

    Attach it on a page with no same-origin request in flight (a fresh page,
    or one sent to `about:blank` first): the journey's first navigation
    aborts whatever the previous document still had loading, and an aborted
    request counts as a failed one.
    """

    def __init__(self, page, base_url: str, allowed: tuple[AllowedResponse, ...] = ()) -> None:
        self.page = page
        self.allowed = allowed
        self.probe = LoadProbe(origin_of(base_url))
        self.probe.attach(page)
        self.attached = True

    def stop(self) -> list[str]:
        if self.attached:
            self.probe.detach(self.page)
            self.attached = False
        return self.probe.problems(self.allowed)

    def assert_clean(self, label: str = "journey") -> None:
        problems = self.stop()
        assert not problems, "\n".join(
            [f"{label} ({self.page.url}): {len(problems)} problem(s)"]
            + [f"- {problem}" for problem in problems]
        )

    def __enter__(self) -> JourneyWatch:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc is None:
            self.assert_clean()
            return
        problems = self.stop()
        if problems:
            exc.add_note("console and requests during the journey: " + "; ".join(problems))


def wait_canvas_ready(page, timeout: int = WAIT_MS) -> None:
    """Return once the editor's canvas is ready to act on (TOPO-UI-13)."""
    expect(page.locator(".react-flow")).to_be_visible(timeout=timeout)
    expect(page.get_by_role("button", name="History", exact=True)).to_be_enabled(timeout=timeout)
    expect(page.get_by_role("status").filter(has_text=LOADING_CANVAS)).to_have_count(
        0, timeout=timeout
    )


# For the root and every element inside it that has its own text (a non-blank
# text node child) and is rendered: the text, its computed color, and the
# computed background colors from it upwards, stopping at the first opaque one,
# each as [r, g, b, a] in 0..255, converted by a 2D canvas.
_LABEL_COLORS_JS = r"""
(root) => {
  const canvas = document.createElement('canvas');
  canvas.width = 1;
  canvas.height = 1;
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  const rgba = (css) => {
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = 'rgba(0, 0, 0, 0)';
    ctx.fillStyle = css;
    ctx.fillRect(0, 0, 1, 1);
    return Array.from(ctx.getImageData(0, 0, 1, 1).data);
  };
  const ownText = (el) => Array.from(el.childNodes)
    .filter((n) => n.nodeType === Node.TEXT_NODE)
    .map((n) => n.textContent)
    .join('')
    .replace(/\s+/g, ' ')
    .trim();
  const rendered = (el) => el.getClientRects().length > 0 &&
    getComputedStyle(el).visibility === 'visible';
  const out = [];
  for (const el of [root, ...root.querySelectorAll('*')]) {
    const text = ownText(el);
    if (!text || !rendered(el)) continue;
    const backgrounds = [];
    for (let a = el; a; a = a.parentElement) {
      const bg = rgba(getComputedStyle(a).backgroundColor);
      if (bg[3] > 0) backgrounds.push(bg);
      if (bg[3] === 255) break;
    }
    let alpha = 1;
    for (let a = el; a; a = a.parentElement) alpha *= Number(getComputedStyle(a).opacity);
    const filtered = [];
    for (let a = el; a; a = a.parentElement) {
      const f = getComputedStyle(a).filter;
      if (f !== 'none') filtered.push(`${f} on ${a.tagName.toLowerCase()}`);
    }
    const style = getComputedStyle(el);
    const fill = style.webkitTextFillColor;
    const color = rgba(fill);
    color[3] = color[3] * alpha;
    out.push({ text, color, backgrounds, filters: filtered });
  }
  return out;
}
"""

RGB = tuple[float, float, float]
WHITE: RGB = (255.0, 255.0, 255.0)


def over(top: list[int] | tuple[int, ...], below: RGB) -> RGB:
    """`top` (r, g, b, a in 0..255) painted over the opaque color `below`."""
    alpha = top[3] / 255
    return tuple(alpha * top[i] + (1 - alpha) * below[i] for i in range(3))  # type: ignore[return-value]


def backdrop(backgrounds: list[list[int]]) -> RGB:
    """What lies behind a text: its backgrounds (innermost first, the last one
    opaque when any is) composited outwards in, over white when none is opaque."""
    color = WHITE
    for bg in reversed(backgrounds):
        color = over(bg, color)
    return color


def relative_luminance(rgb: RGB) -> float:
    """WCAG 2 relative luminance of an sRGB color given in 0..255."""

    def channel(value: float) -> float:
        c = value / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: RGB, b: RGB) -> float:
    """WCAG 2 contrast ratio of two opaque colors, from 1 to 21."""
    light, dark = sorted((relative_luminance(a), relative_luminance(b)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


@dataclass(frozen=True)
class LabelContrast:
    text: str
    color: RGB
    background: RGB
    ratio: float
    # Each `filter` other than none on the text's element or an ancestor.
    filters: tuple[str, ...] = ()


def label_contrasts(locator) -> list[LabelContrast]:
    """The contrast of every rendered text inside `locator` (one element)."""
    out = []
    for entry in locator.evaluate(_LABEL_COLORS_JS):
        background = backdrop(entry["backgrounds"])
        color = over(entry["color"], background)
        ratio = contrast_ratio(color, background)
        out.append(LabelContrast(entry["text"], color, background, ratio, tuple(entry["filters"])))
    return out


def _hex(rgb: RGB) -> str:
    return "#" + "".join(f"{round(v):02x}" for v in rgb)


def contrast_problems(locator, minimum: float = MIN_TEXT_CONTRAST, min_texts: int = 1) -> list[str]:
    """Every text inside `locator` under `minimum` or under a filter, and a
    problem when fewer than `min_texts` texts were measured (one alone, when
    there is no text at all)."""
    contrasts = label_contrasts(locator)
    if not contrasts:
        return ["no rendered text to measure"]
    problems = []
    if len(contrasts) < min_texts:
        problems.append(
            f"measured {len(contrasts)} texts, expected at least {min_texts}: "
            f"{[c.text for c in contrasts]}"
        )
    for c in contrasts:
        if c.ratio < minimum:
            problems.append(
                f"{c.text!r}: {_hex(c.color)} on {_hex(c.background)} is {c.ratio:.2f}:1, "
                f"under {minimum}:1"
            )
        for f in c.filters:
            problems.append(f"{c.text!r}: under filter {f}, which this check cannot measure")
    return problems


_FLOW_POSITION_JS = r"""
([x, y]) => {
  const flow = document.querySelector('.react-flow');
  const viewport = flow.querySelector('.react-flow__viewport');
  const rect = flow.getBoundingClientRect();
  const m = new DOMMatrixReadOnly(getComputedStyle(viewport).transform);
  return { x: (x - rect.left - m.e) / m.a, y: (y - rect.top - m.f) / m.d };
}
"""


def flow_position(page, x: float, y: float) -> dict:
    """The canvas coordinates of the screen point (x, y), as React Flow stores them."""
    return page.evaluate(_FLOW_POSITION_JS, [x, y])


_FLOATING_BOX_JS = r"""
(el) => {
  for (let a = el.parentElement; a; a = a.parentElement) {
    const position = getComputedStyle(a).position;
    if (position === 'absolute' || position === 'fixed') {
      const r = a.getBoundingClientRect();
      return { x: r.x, y: r.y, width: r.width, height: r.height };
    }
  }
  return null;
}
"""


def floating_box(locator) -> dict:
    """The box of the nearest ancestor of `locator`'s element positioned
    `absolute` or `fixed`; fails when there is none."""
    box = locator.evaluate(_FLOATING_BOX_JS)
    assert box, "no absolutely or fixed positioned ancestor"
    return box


def boxes_intersect(one: dict, other: dict) -> bool:
    """Whether two boxes (x, y, width, height) share any area; boxes that only
    touch along an edge do not."""
    return (
        one["x"] < other["x"] + other["width"]
        and other["x"] < one["x"] + one["width"]
        and one["y"] < other["y"] + other["height"]
        and other["y"] < one["y"] + one["height"]
    )


def drag_to_canvas(card, pane, x: float, y: float) -> None:
    """Drag `card` with the pointer and drop it at (x, y) inside `pane`'s box."""
    card.drag_to(pane, target_position={"x": x, "y": y})


# Frames the viewport transform must hold still before a layout is read.
STILL_FRAMES = 3
_VIEWPORT_TRANSFORM_JS = (
    "() => getComputedStyle(document.querySelector('.react-flow__viewport')).transform"
)
# Polled once per animation frame (wait_for_function's default polling).
_VIEWPORT_STILL_JS = r"""
(frames) => {
  const now = getComputedStyle(document.querySelector('.react-flow__viewport')).transform;
  const s = window.__herdViewportStill;
  s.count = now === s.last ? s.count + 1 : 0;
  s.last = now;
  return s.count >= frames;
}
"""


def viewport_transform(page) -> str:
    """The canvas viewport's computed transform, as CSS reports it."""
    return page.evaluate(_VIEWPORT_TRANSFORM_JS)


def wait_viewport_still(page, timeout: int = WAIT_MS) -> None:
    """Return once the viewport transform is unchanged for STILL_FRAMES frames."""
    page.evaluate("() => { window.__herdViewportStill = { last: null, count: 0 }; }")
    page.wait_for_function(_VIEWPORT_STILL_JS, arg=STILL_FRAMES, timeout=timeout)


# The clear space between two nodes placed side by side, in screen pixels.
BESIDE_GAP_PX = 80
# Kept free between a placed node and the canvas's right edge.
EDGE_MARGIN_PX = 16
# One wheel step: d3-zoom scales by 2 ** (-deltaY * 0.002) for a pixel-mode
# wheel event, so 200 px zooms out by 2 ** -0.4 (0.758), and 5 steps take
# React Flow's maximum zoom, 2, to its minimum, 0.5.
WHEEL_STEP_PX = 200
MAX_ZOOM_OUTS = 5
# React Flow's default minimum zoom, which the editor keeps; a computed
# transform carries about six significant digits.
MIN_ZOOM = 0.5
ZOOM_EPSILON = 1e-3


def viewport_scale(page) -> float:
    """The canvas viewport's zoom, from its computed transform."""
    return page.evaluate(f"() => new DOMMatrixReadOnly(({_VIEWPORT_TRANSFORM_JS})()).a")


def _visible_center(nbox: dict, pbox: dict) -> tuple[float, float]:
    """The center of the part of the node inside the pane, or the pane's center
    when none of it is: where a wheel turn reaches the canvas."""
    left, top = max(nbox["x"], pbox["x"]), max(nbox["y"], pbox["y"])
    right = min(nbox["x"] + nbox["width"], pbox["x"] + pbox["width"])
    bottom = min(nbox["y"] + nbox["height"], pbox["y"] + pbox["height"])
    if left >= right or top >= bottom:
        left, top = pbox["x"], pbox["y"]
        right, bottom = left + pbox["width"], top + pbox["height"]
    return (left + right) / 2, (top + bottom) / 2


def drop_point_beside(page, node, pane, gap: float = BESIDE_GAP_PX) -> tuple[float, float]:
    """Where, relative to `pane`'s box, a drop puts a node of `node`'s size to
    its right, `gap` px clear of it and wholly inside the pane, level with its
    top; zooms out with the mouse wheel over the node's visible part until such
    a point exists.

    The wheel, not the canvas's `Zoom Out` button: at 1280x720 the open
    equipment panel covers that button, so a user cannot press it, and a
    Playwright click on a covered button scrolls the nearest scrollable
    ancestor to uncover it, here React Flow's overflow-hidden container, which
    moves the whole canvas (seen on React Flow 13.0.3 with the editor's
    layout). The point is read with the viewport still, so a drop there lands
    where `flow_position` says (TOPO-UI-4 puts a node's top left at the
    pointer).
    """
    for steps in range(MAX_ZOOM_OUTS + 1):
        wait_viewport_still(page)
        nbox, pbox = node.bounding_box(), pane.bounding_box()
        assert nbox and pbox, "the node or the canvas pane has no box"
        x = nbox["x"] + nbox["width"] + gap
        fits = (
            x + nbox["width"] + EDGE_MARGIN_PX <= pbox["x"] + pbox["width"]
            and nbox["y"] >= pbox["y"]
            and nbox["y"] + nbox["height"] <= pbox["y"] + pbox["height"]
        )
        if fits:
            return x - pbox["x"], nbox["y"] - pbox["y"]
        if steps == MAX_ZOOM_OUTS or viewport_scale(page) <= MIN_ZOOM + ZOOM_EPSILON:
            break
        before = viewport_transform(page)
        page.mouse.move(*_visible_center(nbox, pbox))
        page.mouse.wheel(0, WHEEL_STEP_PX)
        page.wait_for_function(
            f"(before) => ({_VIEWPORT_TRANSFORM_JS})() !== before", arg=before, timeout=WAIT_MS
        )
    raise AssertionError(
        f"no room beside the node after {steps} wheel zoom-outs: node {nbox}, pane {pbox}"
    )


# The center of the element and what the pointer would press there: the
# topmost element at that point, described by its tag, its first class, and
# the `data-id` of the React Flow node holding it (else of the nearest element
# at or above it that has one; a handle has its own).
_POINTER_TARGET_JS = r"""
(el) => {
  const r = el.getBoundingClientRect();
  const x = r.left + r.width / 2;
  const y = r.top + r.height / 2;
  const top = document.elementFromPoint(x, y);
  const describe = (e) => {
    if (!e) return 'nothing';
    const cls = typeof e.className === 'string' ? e.className.trim().split(/\s+/)[0] : '';
    const owner = e.closest('.react-flow__node') || e.closest('[data-id]');
    return e.tagName.toLowerCase() + (cls ? '.' + cls : '') +
      (owner ? ` in [data-id="${owner.getAttribute('data-id')}"]` : '');
  };
  return { x, y, onTop: top !== null && (top === el || el.contains(top)),
           self: describe(el), top: describe(top) };
}
"""


def pointer_target(locator) -> tuple[float, float]:
    """The center of `locator`'s element, failing when another element covers it there."""
    hit = locator.evaluate(_POINTER_TARGET_JS)
    assert hit["onTop"], (
        f"the pointer at ({hit['x']:.0f}, {hit['y']:.0f}) would press {hit['top']}, "
        f"not {hit['self']}, which it covers"
    )
    return hit["x"], hit["y"]


def pointer_drag(page, source, target, steps: int = 5) -> None:
    """Press on `source`'s center, move in two stepped legs to `target`'s center,
    release: the gesture the wiring dialog e2e tests draw a line with."""
    sx, sy = pointer_target(source)
    tx, ty = pointer_target(target)
    page.mouse.move(sx, sy)
    page.mouse.down()
    page.mouse.move((sx + tx) / 2, (sy + ty) / 2, steps=steps)
    page.mouse.move(tx, ty, steps=steps)
    page.mouse.up()
