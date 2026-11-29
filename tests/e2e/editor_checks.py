"""Page helpers for the topology editor journeys of the smoke pass (issue #1303).

Every helper here reads the page the way a user meets it, and none needs a
stack: `tests/e2e/test_editor_checks_playwright.py` proves each one on pages
served inside the browser.

- `JourneyWatch` keeps the smoke pass's load checks on for a whole journey:
  the `LoadProbe` of `tests/e2e/smoke_checks.py` is attached before the first
  navigation and read after the last action, so a console error, an uncaught
  exception, or a failed or 4xx/5xx same-origin request anywhere in between
  fails the journey (an `AllowedResponse` excuses one by method, path, and
  status, with its reason).
- `wait_canvas_ready` waits for the editor's ready state (TOPO-UI-13): the
  React Flow canvas visible, the toolbar's History button enabled, and the
  `Loading canvas...` cover gone.
- `label_contrasts` and `contrast_problems` measure what TOPO-UI-19 promises,
  each canvas label text at 4.5:1 or better against what is behind it, from
  the computed styles: the text color, and the background colors from the
  text's element up to the first opaque one, composited over white when none
  is opaque. Colors are converted by the browser's own canvas, so any CSS
  color syntax (`rgb`, `oklch`, a keyword) reads the same. Limits: `opacity`,
  filters, background images, and text shadows are not taken into account;
  each element with its own text is judged by its own color, so a child span
  with another color is judged on its own.
- `flow_position` converts a point on the screen to the canvas coordinates
  React Flow stores, from the canvas's box and its viewport transform, the way
  React Flow's `screenToFlowPosition` does.
- `drag_to_canvas` drags a palette card onto the canvas with the pointer
  (Playwright's `drag_to`, a real HTML5 drag in Chromium, its dataTransfer
  carried to the drop).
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
    out.push({ text, color: rgba(getComputedStyle(el).color), backgrounds });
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


def label_contrasts(locator) -> list[LabelContrast]:
    """The contrast of every rendered text inside `locator` (one element)."""
    out = []
    for entry in locator.evaluate(_LABEL_COLORS_JS):
        background = backdrop(entry["backgrounds"])
        color = over(entry["color"], background)
        out.append(
            LabelContrast(entry["text"], color, background, contrast_ratio(color, background))
        )
    return out


def _hex(rgb: RGB) -> str:
    return "#" + "".join(f"{round(v):02x}" for v in rgb)


def contrast_problems(locator, minimum: float = MIN_TEXT_CONTRAST) -> list[str]:
    """Every text inside `locator` under `minimum`, or one problem when there is no text."""
    contrasts = label_contrasts(locator)
    if not contrasts:
        return ["no rendered text to measure"]
    return [
        f"{c.text!r}: {_hex(c.color)} on {_hex(c.background)} is {c.ratio:.2f}:1, under {minimum}:1"
        for c in contrasts
        if c.ratio < minimum
    ]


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


def drag_to_canvas(card, pane, x: float, y: float) -> None:
    """Drag `card` with the pointer and drop it at (x, y) inside `pane`'s box."""
    card.drag_to(pane, target_position={"x": x, "y": y})
