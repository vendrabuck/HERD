"""Stack-free proof of the editor journeys' helpers (issue #1303).

`tests/e2e/editor_checks.py` decides what fails a topology editor journey in
the smoke pass (console and request watching, the canvas-ready wait, the label
contrast, the drop-point conversion, the floating panel's box, the room beside
a node, overlapping boxes, the pointer drag and its covered-handle check), and
`tests/e2e/editor_lab.py` how the journeys' stack objects are torn down and
how a reservation is waited for until ACTIVE. These
tests run each against pages served inside a real Chromium (a Playwright
route on a made-up origin, or `set_content`) and against `httpx.MockTransport`,
so no request leaves the host and no stack is needed: each check is shown to
fail its defect and pass its sound counterpart.

Marked `smoke`, so `make test-smoke` and ci.yml's integration job run them
beside the journeys. The conftest's session-scoped autouse
`_ensure_config_seeded` is shadowed by a no-op of the same name, as in
`tests/e2e/test_smoke_checks_playwright.py`, so this file run alone sends
nothing to any stack.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from tests.integration._topology_teardown import TopologyTeardownError, delete_topology_checked

from . import editor_lab
from .editor_checks import (
    BESIDE_GAP_PX,
    EDGE_MARGIN_PX,
    JourneyWatch,
    backdrop,
    boxes_intersect,
    contrast_problems,
    contrast_ratio,
    drag_to_canvas,
    drop_point_beside,
    floating_box,
    flow_position,
    label_contrasts,
    pointer_drag,
    pointer_target,
    viewport_scale,
    viewport_transform,
    wait_canvas_ready,
    wait_viewport_still,
)
from .editor_lab import Cleanup, Lab, LabDevice, StackApi
from .smoke_routes import AllowedResponse

pytestmark = [pytest.mark.smoke, pytest.mark.timeout(120)]

ORIGIN = "https://editor-checks.invalid"


@pytest.fixture(scope="session", autouse=True)
def _ensure_config_seeded():
    """Shadow tests/e2e/conftest.py's fixture of this name for this module only:
    these tests use no stack, so for them it does nothing."""
    yield


def _serve(page, html: str, api: dict[str, int] | None = None) -> None:
    """Answer every request to ORIGIN: `api` paths with their status, anything else with `html`."""
    api = api or {}

    def handle(route):
        path = route.request.url[len(ORIGIN) :].split("?", 1)[0]
        if path in api:
            route.fulfill(status=api[path], body="{}", content_type="application/json")
        else:
            route.fulfill(status=200, body=html, content_type="text/html")

    page.route(f"{ORIGIN}/**", handle)


# --- contrast arithmetic (WCAG 2) -------------------------------------------


def test_the_contrast_ratio_matches_wcag_on_known_pairs():
    white, black = (255, 255, 255), (0, 0, 0)
    assert contrast_ratio(black, white) == pytest.approx(21.0)
    assert contrast_ratio(white, black) == pytest.approx(21.0)
    assert contrast_ratio(white, white) == pytest.approx(1.0)
    # #767676 is the lightest gray that passes 4.5:1 on white; #777777 fails.
    assert contrast_ratio((0x76,) * 3, white) == pytest.approx(4.54, abs=0.01)
    assert contrast_ratio((0x77,) * 3, white) == pytest.approx(4.48, abs=0.01)
    # The stroke red the labels must not use for text (3.76:1) and the label red.
    assert contrast_ratio((0xEF, 0x44, 0x44), white) == pytest.approx(3.76, abs=0.01)
    assert contrast_ratio((0xB9, 0x1C, 0x1C), white) == pytest.approx(6.47, abs=0.01)


def test_the_backdrop_composites_from_the_outermost_background_in():
    opaque_black = [0, 0, 0, 255]
    half_white = [255, 255, 255, 128]
    # Half white over black is mid gray; nothing opaque at all is white.
    assert backdrop([half_white, opaque_black]) == pytest.approx((128.0,) * 3, abs=0.5)
    assert backdrop([]) == (255.0, 255.0, 255.0)
    assert backdrop([[0, 0, 0, 128]]) == pytest.approx((127.0,) * 3, abs=0.5)


# --- label contrast in a browser --------------------------------------------


def _labels(page, body: str):
    page.set_content(f"<!doctype html><html><body style='margin:0'>{body}</body></html>")
    return page.locator("#root")


def test_each_label_text_is_judged_against_its_own_background(pw_page):
    root = _labels(
        pw_page,
        "<div id='root'>"
        "<span style='color:#b91c1c;background:#ffffff'>invalid</span>"
        "<span style='color:#ef4444;background:#ffffff'>stroke red</span>"
        "</div>",
    )
    problems = contrast_problems(root)
    assert len(problems) == 1, problems
    assert problems[0] == "'stroke red': #ef4444 on #ffffff is 3.76:1, under 4.5:1", problems


def test_a_transparent_label_takes_the_first_opaque_background_behind_it(pw_page):
    dark = "<div id='root' style='background:#111827'><span style='color:{}'>2</span></div>"
    assert contrast_problems(_labels(pw_page, dark.format("#ffffff"))) == []
    problems = contrast_problems(_labels(pw_page, dark.format("#1f2937")))
    assert problems == ["'2': #1f2937 on #111827 is 1.21:1, under 4.5:1"], problems
    # A translucent white layer over the dark one is what the text sits on.
    layered = (
        "<div style='background:#000000'><div id='root' style='background:rgba(255,255,255,0.5)'>"
        "<span style='color:#808080'>mid</span></div></div>"
    )
    [measured] = label_contrasts(_labels(pw_page, layered))
    assert measured.background == pytest.approx((128.0,) * 3, abs=1)
    assert measured.ratio < 1.1


def test_translucent_text_is_blended_into_its_background(pw_page):
    faint = "<div id='root'><span style='color:rgba(0,0,0,0.3)'>faint</span></div>"
    [measured] = label_contrasts(_labels(pw_page, faint))
    assert measured.color == pytest.approx((178.5,) * 3, abs=1.5)
    assert contrast_problems(_labels(pw_page, faint))[0].startswith("'faint': #b2b2b2 on #ffffff")
    solid = "<div id='root'><span style='color:rgb(0,0,0)'>solid</span></div>"
    assert contrast_problems(_labels(pw_page, solid)) == []


def test_any_css_color_syntax_reads_the_same(pw_page):
    for color in ("black", "oklch(0 0 0)", "#000", "hsl(0 0% 0%)"):
        [measured] = label_contrasts(
            _labels(pw_page, f"<div id='root'><span style='color:{color}'>x</span></div>")
        )
        assert measured.ratio == pytest.approx(21.0), color
    [white] = label_contrasts(
        _labels(pw_page, "<div id='root'><span style='color:oklch(1 0 0)'>x</span></div>")
    )
    assert white.ratio == pytest.approx(1.0, abs=0.01)


def test_hidden_text_is_skipped_and_nested_text_is_judged_by_its_own_color(pw_page):
    # The bundle badge's shape: a button whose count is its own span.
    root = _labels(
        pw_page,
        "<div id='root'><button style='color:#111827;background:#ffffff;border:0'>"
        "<span style='color:#d1d5db'>2</span> connections</button>"
        "<span style='display:none;color:#ffffff'>hidden</span>"
        "<span style='visibility:hidden;color:#ffffff'>invisible</span></div>",
    )
    texts = [c.text for c in label_contrasts(root)]
    assert texts == ["connections", "2"], texts
    problems = contrast_problems(root)
    assert len(problems) == 1 and problems[0].startswith("'2': #d1d5db on #ffffff"), problems


def _wrapped(page, outer: str, inner: str):
    """A black-on-white `x` inside #root, with style `inner` on #root and
    style `outer` on a wrapper above it, outside the measured element."""
    return _labels(
        page,
        f"<div style='background:#ffffff;{outer}'><div id='root' style='{inner}'>"
        "<span style='color:#000000'>x</span></div></div>",
    )


@pytest.mark.parametrize(
    ("outer", "inner", "faded"),
    [
        pytest.param("opacity:0.1", "", True, id="faint-ancestor-outside-the-root"),
        pytest.param("opacity:0.5", "opacity:0.5", True, id="two-halves-multiply"),
        pytest.param("", "opacity:0.1", True, id="faint-root"),
        pytest.param("opacity:0.9", "", False, id="slightly-faded-still-readable"),
        pytest.param("", "", False, id="opaque"),
    ],
)
def test_opacity_up_the_ancestor_chain_fades_the_text(pw_page, outer, inner, faded):
    problems = contrast_problems(_wrapped(pw_page, outer, inner))
    if faded:
        assert len(problems) == 1 and problems[0].startswith("'x': #"), problems
    else:
        assert problems == [], problems
    # Two halves are a quarter: black at alpha 0.25 over white is #bfbfbf.
    if outer == inner == "opacity:0.5":
        [measured] = label_contrasts(_wrapped(pw_page, outer, inner))
        assert measured.color == pytest.approx((191.25,) * 3, abs=0.6)


@pytest.mark.parametrize(
    ("outer", "inner"),
    [
        pytest.param("filter:opacity(0)", "", id="ancestor-filter"),
        pytest.param("", "filter:blur(2px)", id="root-filter"),
    ],
)
def test_a_filter_is_reported_not_measured(pw_page, outer, inner):
    problems = contrast_problems(_wrapped(pw_page, outer, inner))
    assert len(problems) == 1, problems
    assert problems[0].startswith("'x': under filter "), problems
    assert problems[0].endswith(", which this check cannot measure"), problems
    assert contrast_problems(_wrapped(pw_page, "filter:none", "")) == []


def test_the_text_fill_color_is_what_is_judged(pw_page):
    white_fill = (
        "<div id='root' style='background:#ffffff'>"
        "<span style='color:#000000;-webkit-text-fill-color:#ffffff'>x</span></div>"
    )
    problems = contrast_problems(_labels(pw_page, white_fill))
    assert problems == ["'x': #ffffff on #ffffff is 1.00:1, under 4.5:1"], problems
    black_fill = (
        "<div id='root' style='background:#ffffff'>"
        "<span style='color:#ffffff;-webkit-text-fill-color:#000000'>x</span></div>"
    )
    assert contrast_problems(_labels(pw_page, black_fill)) == []


def test_fewer_texts_than_expected_is_a_problem(pw_page):
    two = "<div id='root'><span style='color:#000'>a</span><span style='color:#000'>b</span></div>"
    assert contrast_problems(_labels(pw_page, two), min_texts=2) == []
    problems = contrast_problems(_labels(pw_page, two), min_texts=3)
    assert problems == ["measured 2 texts, expected at least 3: ['a', 'b']"], problems


def test_a_label_without_text_is_a_problem(pw_page):
    root = _labels(pw_page, "<div id='root'><span style='color:#000'></span></div>")
    assert contrast_problems(root) == ["no rendered text to measure"]


# --- canvas readiness -------------------------------------------------------


def _editor(*, history_enabled: bool, cover: bool, flip_ms: int | None = None) -> str:
    """A page with the editor's ready signals; `flip_ms` makes it ready later."""
    flip = (
        f"<script>setTimeout(() => {{ document.getElementById('history').disabled = false;"
        f" document.getElementById('cover')?.remove(); }}, {flip_ms});</script>"
        if flip_ms is not None
        else ""
    )
    return (
        "<!doctype html><html><body>"
        f"<button id='history'{'' if history_enabled else ' disabled'}>History</button>"
        "<div class='react-flow' style='width:400px;height:300px'>"
        + ("<div id='cover' role='status'><p>Loading canvas...</p></div>" if cover else "")
        + f"</div>{flip}</body></html>"
    )


def test_wait_canvas_ready_waits_for_history_and_the_cover(pw_page):
    pw_page.set_content(_editor(history_enabled=False, cover=True, flip_ms=400))
    wait_canvas_ready(pw_page, timeout=5_000)
    assert pw_page.locator("#cover").count() == 0


@pytest.mark.parametrize(
    ("history_enabled", "cover"),
    [
        pytest.param(False, True, id="neither-ready"),
        pytest.param(True, True, id="cover-still-up"),
        pytest.param(False, False, id="history-still-disabled"),
    ],
)
def test_wait_canvas_ready_fails_while_either_signal_says_loading(pw_page, history_enabled, cover):
    pw_page.set_content(_editor(history_enabled=history_enabled, cover=cover))
    with pytest.raises(AssertionError):
        wait_canvas_ready(pw_page, timeout=800)


# --- drop point and pointer drag --------------------------------------------


def test_flow_position_inverts_the_viewport_transform(pw_page):
    pw_page.set_content(
        "<!doctype html><html><body style='margin:0'>"
        "<div class='react-flow' style='position:absolute;left:40px;top:30px;"
        "width:600px;height:400px'>"
        "<div class='react-flow__viewport' style='transform:translate(10px, 20px) scale(2);"
        "transform-origin:0 0'></div></div></body></html>"
    )
    # Canvas point (100, 50) is drawn at 40 + 10 + 2*100, 30 + 20 + 2*50.
    assert flow_position(pw_page, 250, 150) == pytest.approx({"x": 100, "y": 50})
    assert flow_position(pw_page, 50, 50) == pytest.approx({"x": 0, "y": 0})


@pytest.mark.parametrize(
    ("other", "overlap"),
    [
        pytest.param({"x": 150, "y": 50, "width": 100, "height": 100}, True, id="corner-overlap"),
        pytest.param({"x": 120, "y": 20, "width": 10, "height": 10}, True, id="inside"),
        pytest.param({"x": 0, "y": 0, "width": 400, "height": 400}, True, id="around"),
        pytest.param({"x": 200, "y": 0, "width": 100, "height": 100}, False, id="touching-right"),
        pytest.param({"x": 100, "y": 100, "width": 100, "height": 100}, False, id="touching-below"),
        pytest.param({"x": 300, "y": 0, "width": 100, "height": 100}, False, id="apart-in-x"),
        pytest.param({"x": 150, "y": 150, "width": 100, "height": 100}, False, id="apart-in-y"),
    ],
)
def test_boxes_intersect_only_on_shared_area(other, overlap):
    box = {"x": 100, "y": 0, "width": 100, "height": 100}
    assert boxes_intersect(box, other) is overlap
    assert boxes_intersect(other, box) is overlap


_DRAG_PAGE = """<!doctype html><html><body style='margin:0'>
<div id='card' draggable='true' style='width:120px;height:40px;background:#dbeafe'>card</div>
<div id='pane' style='position:absolute;left:300px;top:100px;width:500px;height:400px;
  background:#f9fafb'></div>
<script>
  document.getElementById('card').addEventListener('dragstart', (e) => {
    e.dataTransfer.setData('application/herd-device', JSON.stringify({ id: 'dev-1' }));
    e.dataTransfer.effectAllowed = 'copy';
  });
  const pane = document.getElementById('pane');
  pane.addEventListener('dragover', (e) => { e.preventDefault(); });
  pane.addEventListener('drop', (e) => {
    e.preventDefault();
    window.dropped = { data: e.dataTransfer.getData('application/herd-device'),
                       x: e.clientX, y: e.clientY };
  });
</script></body></html>"""


def test_drag_to_canvas_drops_the_cards_data_at_the_point(pw_page):
    pw_page.set_content(_DRAG_PAGE)
    drag_to_canvas(pw_page.locator("#card"), pw_page.locator("#pane"), 120, 80)
    dropped = pw_page.evaluate("window.dropped")
    assert dropped is not None, "no drop event reached the pane"
    assert json.loads(dropped["data"]) == {"id": "dev-1"}
    assert dropped["x"] == pytest.approx(300 + 120, abs=1)
    assert dropped["y"] == pytest.approx(100 + 80, abs=1)


# Two React Flow-like nodes with a 10x10 handle each (a handle carries its own
# data-id, as React Flow's do); with `cover`, node b is painted over node a's
# handle, the overlap #1303's first CI run hit. The page records every mouse
# event as (type, x, y, the target's id).
_HANDLES_PAGE = """<!doctype html><html><body style='margin:0'>
<div class='react-flow__node' data-id='a' style='position:absolute;left:100px;top:100px;
  width:200px;height:100px;background:#dbeafe'>
  <div id='ha' class='react-flow__handle' data-id='1-a-right-source' style='position:absolute;
    left:195px;top:45px;width:10px;height:10px;background:#555'></div></div>
<div class='react-flow__node' data-id='b' style='position:absolute;left:{b_left}px;top:100px;
  width:200px;height:100px;background:#e0e7ff'>
  <div id='hb' class='react-flow__handle' data-id='1-b-left-source' style='position:absolute;
    left:-5px;top:45px;width:10px;height:10px;background:#555'></div></div>
{lid}
<script>
  window.events = [];
  for (const type of ['mousedown', 'mousemove', 'mouseup']) {{
    document.addEventListener(type, (e) => {{
      window.events.push([type, e.clientX, e.clientY, e.target.id || e.target.dataset.id]);
    }});
  }}
</script></body></html>"""


# A plain div over node b's handle only (at 400, 150), as a floating bar would lie.
_LID = "<div id='lid' style='position:absolute;left:390px;top:140px;width:20px;height:20px'></div>"


def _handles(page, *, cover: bool, lid: bool = False):
    page.set_content(_HANDLES_PAGE.format(b_left=250 if cover else 400, lid=_LID if lid else ""))
    return page.locator("#ha"), page.locator("#hb")


def test_pointer_target_is_the_center_of_an_uncovered_element(pw_page):
    ha, hb = _handles(pw_page, cover=False)
    assert pointer_target(ha) == pytest.approx((300, 150))
    assert pointer_target(hb) == pytest.approx((400, 150))


def test_pointer_target_names_the_element_covering_the_center(pw_page):
    ha, _ = _handles(pw_page, cover=True)
    with pytest.raises(AssertionError) as info:
        pointer_target(ha)
    assert str(info.value).startswith(
        'the pointer at (300, 150) would press div.react-flow__node in [data-id="b"], '
        'not div.react-flow__handle in [data-id="a"], which it covers'
    ), str(info.value)


def test_pointer_drag_presses_the_source_moves_in_steps_and_releases_on_the_target(pw_page):
    ha, hb = _handles(pw_page, cover=False)
    pointer_drag(pw_page, ha, hb, steps=5)
    events = pw_page.evaluate("window.events")
    pressed = [e for e in events if e[0] == "mousedown"]
    released = [e for e in events if e[0] == "mouseup"]
    assert pressed == [["mousedown", 300, 150, "ha"]], events
    assert released == [["mouseup", 400, 150, "hb"]], events
    # React Flow starts a connection only after the pointer moves past its
    # drag threshold: two stepped legs of 5 moves each, none a jump.
    moves = [e for e in events if e[0] == "mousemove"]
    assert len(moves) >= 10, events
    xs = [e[1] for e in events[events.index(pressed[0]) : events.index(released[0])]]
    assert max(b - a for a, b in zip(xs, xs[1:], strict=False)) <= 10, xs


def test_pointer_drag_on_a_covered_handle_fails_before_pressing(pw_page):
    ha, hb = _handles(pw_page, cover=True)
    with pytest.raises(
        AssertionError, match=r'would press div.react-flow__node in \[data-id="b"\]'
    ):
        pointer_drag(pw_page, ha, hb)
    assert [e for e in pw_page.evaluate("window.events") if e[0] != "mousemove"] == []


def test_pointer_drag_on_a_covered_target_handle_fails_before_pressing(pw_page):
    ha, hb = _handles(pw_page, cover=False, lid=True)
    with pytest.raises(AssertionError) as info:
        pointer_drag(pw_page, ha, hb)
    assert str(info.value) == (
        "the pointer at (400, 150) would press div, "
        'not div.react-flow__handle in [data-id="b"], which it covers'
    )
    assert [e for e in pw_page.evaluate("window.events") if e[0] != "mousemove"] == []


# A canvas whose viewport zooms on the wheel the way d3-zoom does for React
# Flow: by 2 ** (-deltaY * 0.002) around the pointer, clamped to 0.5..2. The
# node sits at canvas (100, 50), 200x100; the pane is 800x400 at (0, 100).
_ZOOM_PAGE = """<!doctype html><html><body style='margin:0'>
<div class='react-flow' style='position:absolute;left:0;top:100px;width:800px;height:400px;
  overflow:hidden'>
  <div class='react-flow__pane' style='position:absolute;inset:0'></div>
  <div class='react-flow__viewport' style='position:absolute;left:0;top:0;
    transform-origin:0 0'>
    <div id='node' style='position:absolute;left:100px;top:50px;width:{width}px;height:100px;
      background:#dbeafe'></div></div></div>
<script>
  const flow = document.querySelector('.react-flow');
  const viewport = document.querySelector('.react-flow__viewport');
  let k = {zoom}, tx = 0, ty = {ty};
  const apply = () => {{
    viewport.style.transform = `translate(${{tx}}px, ${{ty}}px) scale(${{k}})`;
  }};
  apply();
  window.wheels = 0;
  flow.addEventListener('wheel', (e) => {{
    e.preventDefault();
    window.wheels += 1;
    const r = flow.getBoundingClientRect();
    const px = e.clientX - r.left, py = e.clientY - r.top;
    const next = Math.min(2, Math.max(0.5, k * Math.pow(2, -e.deltaY * 0.002)));
    tx = px - (px - tx) * next / k;
    ty = py - (py - ty) * next / k;
    k = next;
    apply();
  }}, {{ passive: false }});
</script></body></html>"""


def _zoom_canvas(page, *, zoom: float, width: int = 200, ty: float = 0):
    page.set_content(_ZOOM_PAGE.format(zoom=zoom, width=width, ty=ty))
    return page.locator("#node"), page.locator(".react-flow__pane")


def _assert_room_beside(node, pane, point, gap=BESIDE_GAP_PX):
    nbox, pbox = node.bounding_box(), pane.bounding_box()
    x, y = point
    assert x == pytest.approx(nbox["x"] + nbox["width"] + gap - pbox["x"])
    assert y == pytest.approx(nbox["y"] - pbox["y"])
    # A node of the same size dropped there is wholly inside the pane.
    assert x + nbox["width"] + EDGE_MARGIN_PX <= pbox["width"], (point, nbox, pbox)


def test_drop_point_beside_zooms_out_with_the_wheel_until_a_node_fits(pw_page):
    node, pane = _zoom_canvas(pw_page, zoom=2)
    point = drop_point_beside(pw_page, node, pane)
    # At zoom 2 the node is 400 px wide: no room for another beside it in
    # 800 px. 2 * 0.758 ** 3 = 0.871 is the first zoom with room.
    assert pw_page.evaluate("window.wheels") == 3
    assert viewport_scale(pw_page) == pytest.approx(2 * 2**-1.2, abs=0.001)
    _assert_room_beside(node, pane, point)


def test_drop_point_beside_zooms_out_until_the_node_is_inside_the_pane_vertically(pw_page):
    # At zoom 1 there is room to the right, but the node's top is 20 px above
    # the pane's (100 - 70 + 50): a node dropped level with it would be cut
    # off. Wheeling over the node's visible part (pane y 0 to 80) brings its
    # top to 5.5 px below the pane's on the second step.
    node, pane = _zoom_canvas(pw_page, zoom=1, ty=-70)
    assert node.bounding_box()["y"] == pytest.approx(80)
    point = drop_point_beside(pw_page, node, pane)
    assert pw_page.evaluate("window.wheels") == 2
    nbox, pbox = node.bounding_box(), pane.bounding_box()
    assert nbox["y"] >= pbox["y"], (nbox, pbox)
    _assert_room_beside(node, pane, point)


def test_drop_point_beside_leaves_the_zoom_alone_when_there_is_room(pw_page):
    node, pane = _zoom_canvas(pw_page, zoom=1)
    point = drop_point_beside(pw_page, node, pane)
    assert pw_page.evaluate("window.wheels") == 0
    _assert_room_beside(node, pane, point)


@pytest.mark.parametrize(
    "zoom",
    [
        # 5 wheel steps take 2 exactly to the minimum, the step budget.
        pytest.param(2, id="from-the-maximum-zoom"),
        # The third step reaches the minimum; a fourth would change nothing,
        # so the helper must stop there rather than wait for a change.
        pytest.param(1, id="from-zoom-1"),
    ],
)
def test_drop_point_beside_fails_when_even_the_minimum_zoom_has_no_room(pw_page, zoom):
    node, pane = _zoom_canvas(pw_page, zoom=zoom, width=900)
    with pytest.raises(AssertionError, match=r"^no room beside the node after \d wheel zoom-outs"):
        drop_point_beside(pw_page, node, pane)
    assert viewport_scale(pw_page) == pytest.approx(0.5)


_MOVING_VIEWPORT_PAGE = """<!doctype html><html><body style='margin:0'>
<div class='react-flow'><div class='react-flow__viewport'></div></div>
<script>
  const viewport = document.querySelector('.react-flow__viewport');
  let frame = 0;
  const step = () => {
    frame += 1;
    viewport.style.transform = `translate(${frame}px, 0px)`;
    if (frame < FRAMES) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
</script></body></html>"""


def test_wait_viewport_still_returns_after_the_viewport_stops_moving(pw_page):
    pw_page.set_content(_MOVING_VIEWPORT_PAGE.replace("FRAMES", "30"))
    wait_viewport_still(pw_page, timeout=5_000)
    assert viewport_transform(pw_page) == "matrix(1, 0, 0, 1, 30, 0)"


def test_wait_viewport_still_times_out_while_the_viewport_keeps_moving(pw_page):
    pw_page.set_content(_MOVING_VIEWPORT_PAGE.replace("FRAMES", "100000"))
    with pytest.raises(PlaywrightTimeoutError):
        wait_viewport_still(pw_page, timeout=800)


@pytest.mark.parametrize("position", ["absolute", "fixed"])
def test_floating_box_is_the_nearest_absolute_or_fixed_ancestor(pw_page, position):
    # The editor's shape: a floating panel, a relative wrapper inside it (not
    # a float), then the search field.
    pw_page.set_content(
        "<!doctype html><html><body style='margin:0'>"
        "<div style='position:relative;left:5px;top:5px'>"
        f"<div id='panel' style='position:{position};left:16px;top:20px;width:226px'>"
        "<div style='position:relative;width:100px'><input id='eq-search'></div>"
        "</div></div></body></html>"
    )
    box = floating_box(pw_page.locator("#eq-search"))
    assert box == pytest.approx(pw_page.locator("#panel").bounding_box())
    assert box["width"] == 226


def test_floating_box_fails_without_a_floating_ancestor(pw_page):
    pw_page.set_content("<div style='position:relative'><input id='eq-search'></div>")
    with pytest.raises(AssertionError, match="no absolutely or fixed positioned ancestor"):
        floating_box(pw_page.locator("#eq-search"))


# --- console and request watching over a journey ----------------------------

_JOURNEY_PAGE = """<!doctype html><html><body>
<button id='quiet'>Quiet</button>
<button id='loud' onclick="console.error('boom')">Loud</button>
<button id='fetch' onclick="fetch('/api/thing')">Fetch</button>
</body></html>"""


def _journey(page, button: str, **watch_kwargs) -> JourneyWatch:
    _serve(page, _JOURNEY_PAGE, api={"/api/thing": 500})
    watch = JourneyWatch(page, ORIGIN, **watch_kwargs)
    page.goto(f"{ORIGIN}/topology/t1")
    if button == "fetch":
        # The request finished, not only answered: a body still loading when a
        # later goto replaces the document would be aborted, and seen.
        with page.expect_request_finished(lambda r: r.url.endswith("/api/thing")):
            page.locator("#fetch").click()
    elif button == "loud":
        with page.expect_console_message():
            page.locator("#loud").click()
    else:
        page.locator(f"#{button}").click()
    return watch


def test_a_clean_journey_passes(pw_page):
    _journey(pw_page, "quiet").assert_clean()


def test_a_console_error_after_the_load_fails_the_journey(pw_page):
    watch = _journey(pw_page, "loud")
    with pytest.raises(AssertionError) as info:
        watch.assert_clean("probe")
    assert f"- console error: boom (at {ORIGIN}/topology/t1)" in str(info.value)


def test_a_failing_request_during_the_journey_fails_it_unless_allowed(pw_page):
    with pytest.raises(AssertionError) as info:
        _journey(pw_page, "fetch").assert_clean()
    assert "- GET /api/thing answered 500" in str(info.value)
    allowed = (AllowedResponse("GET", r"/api/thing", 500, "test"),)
    _journey(pw_page, "fetch", allowed=allowed).assert_clean()


def test_the_watch_as_a_context_manager_notes_problems_on_a_failing_body(pw_page):
    _serve(pw_page, _JOURNEY_PAGE)
    with pytest.raises(RuntimeError) as info:
        with JourneyWatch(pw_page, ORIGIN):
            pw_page.goto(f"{ORIGIN}/topology/t1")
            with pw_page.expect_console_message():
                pw_page.locator("#loud").click()
            raise RuntimeError("the journey broke")
    assert "console error: boom" in "".join(getattr(info.value, "__notes__", []))
    with pytest.raises(AssertionError):
        with JourneyWatch(pw_page, ORIGIN):
            with pw_page.expect_console_message():
                pw_page.locator("#loud").click()
    # The watch detached: a later error on the same page is not recorded.
    watch = JourneyWatch(pw_page, ORIGIN)
    watch.stop()
    with pw_page.expect_console_message():
        pw_page.locator("#loud").click()
    assert watch.stop() == []


# --- checked teardown, no stack ---------------------------------------------


class _Recorder:
    """An httpx MockTransport handler that records each request and answers
    from a table of (method, path) to status, 204 by default."""

    def __init__(self, answers: dict[tuple[str, str], int] | None = None) -> None:
        self.answers = answers or {}
        self.requests: list[tuple[str, str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path, request.headers.get("authorization", "")))
        if request.method == "GET" and path == "/api/cabling/connections":
            return httpx.Response(200, json={"items": []})
        status = self.answers.get((request.method, path), 204)
        return httpx.Response(status, json={"detail": "refused"} if status >= 400 else None)


def _api(recorder: _Recorder) -> StackApi:
    return StackApi(
        "tok", base_url="https://stack.invalid", transport=httpx.MockTransport(recorder)
    )


def test_run_checked_works_while_playwright_holds_the_threads_event_loop(pw_page):
    # The sync Playwright API keeps an event loop running in this thread, so a
    # bare asyncio.run here is refused; run_checked runs its own loop elsewhere.
    pw_page.set_content("<p>open</p>")

    async def probe():
        return 1

    coroutine = probe()
    with pytest.raises(RuntimeError, match="running event loop"):
        asyncio.run(coroutine)
    coroutine.close()
    recorder = _Recorder({("DELETE", "/api/cabling/topologies/t-409"): 409})
    api = _api(recorder)
    assert api.run_checked(delete_topology_checked, "t-1") is None
    with pytest.raises(TopologyTeardownError, match="t-409 could not be deleted"):
        api.run_checked(delete_topology_checked, "t-409")
    assert recorder.requests == [
        ("DELETE", "/api/cabling/topologies/t-1", "Bearer tok"),
        ("DELETE", "/api/cabling/topologies/t-409", "Bearer tok"),
    ]


def test_cleanup_cancels_reservations_before_deleting_topologies():
    recorder = _Recorder()
    cleanup = Cleanup(_api(recorder))
    cleanup.topology_ids = ["t-1", "t-2"]
    cleanup.reservation_ids = ["r-1"]
    cleanup.close()
    assert [(m, p) for m, p, _ in recorder.requests] == [
        ("DELETE", "/api/reservations/r-1"),
        ("DELETE", "/api/cabling/topologies/t-1"),
        ("DELETE", "/api/cabling/topologies/t-2"),
    ]


def test_cleanup_reports_every_refusal_after_trying_everything():
    recorder = _Recorder(
        {
            ("DELETE", "/api/reservations/r-1"): 500,
            ("DELETE", "/api/cabling/topologies/t-1"): 409,
        }
    )
    cleanup = Cleanup(_api(recorder))
    cleanup.topology_ids = ["t-1", "t-2"]
    cleanup.reservation_ids = ["r-1"]
    with pytest.raises(AssertionError) as info:
        cleanup.close()
    message = str(info.value)
    assert "DELETE /reservations/r-1 answered 500" in message
    assert "t-1 could not be deleted during teardown: 409" in message
    assert ("DELETE", "/api/cabling/topologies/t-2", "Bearer tok") in recorder.requests


def _lab(recorder: _Recorder) -> Lab:
    lab = Lab(_api(recorder), "t", suffix="s")
    lab.driver_id = "drv"
    lab.template_ids = ["tmpl-dev", "tmpl-port"]
    lab.devices = [LabDevice({"id": "dev-a", "name": "a"}, []), LabDevice({"id": "dev-b"}, [])]
    lab.cable_ids = ["cab-1"]
    return lab


def test_lab_teardown_removes_cables_then_devices_then_templates_then_the_driver():
    recorder = _Recorder()
    _lab(recorder).teardown()
    assert [(m, p) for m, p, _ in recorder.requests if m == "DELETE"] == [
        ("DELETE", "/api/cabling/connections/cab-1"),
        ("DELETE", "/api/inventory/devices/dev-a"),
        ("DELETE", "/api/inventory/devices/dev-b"),
        ("DELETE", "/api/inventory/templates/tmpl-dev"),
        ("DELETE", "/api/inventory/templates/tmpl-port"),
        ("DELETE", "/api/inventory/drivers/drv"),
    ]


def test_lab_teardown_raises_on_a_device_it_could_not_delete_and_still_tries_the_rest():
    recorder = _Recorder({("DELETE", "/api/inventory/devices/dev-a"): 500})
    with pytest.raises(AssertionError) as info:
        _lab(recorder).teardown()
    assert "device dev-a could not be deleted during teardown: 500" in str(info.value)
    deleted = [p for m, p, _ in recorder.requests if m == "DELETE"]
    assert deleted[-3:] == [
        "/api/inventory/templates/tmpl-dev",
        "/api/inventory/templates/tmpl-port",
        "/api/inventory/drivers/drv",
    ]
    assert "/api/inventory/devices/dev-b" in deleted


def _status_sequence(statuses: list[str]):
    """A MockTransport handler answering each reservation read with the next status."""
    reads = iter(statuses)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        status = next(reads)
        seen.append(status)
        return httpx.Response(200, json={"status": status})

    return handler, seen


@pytest.mark.parametrize(
    ("statuses", "result", "reads"),
    [
        pytest.param(
            ["PENDING_PROVISION", "ACTIVE", "ACTIVE"], "ACTIVE", 2, id="provision-then-active"
        ),
        pytest.param(["ACTIVE"], "ACTIVE", 1, id="active-at-once"),
        pytest.param(["FAILED", "ACTIVE"], "FAILED", 1, id="failed-returns-at-once"),
        pytest.param(["PENDING", "CANCELLED"], "CANCELLED", 2, id="cancelled-is-terminal"),
    ],
)
def test_wait_active_returns_on_active_or_a_terminal_status(monkeypatch, statuses, result, reads):
    handler, seen = _status_sequence(statuses)
    lab = Lab(
        StackApi("tok", base_url="https://stack.invalid", transport=httpx.MockTransport(handler)),
        "t",
    )
    sleeps: list[float] = []
    monkeypatch.setattr(editor_lab.time, "sleep", sleeps.append)
    assert lab.wait_active("r-1") == result
    assert len(seen) == reads, seen
    assert sleeps == [1] * (reads - 1)


def test_a_gone_object_is_not_a_refusal_and_a_refusal_carries_the_body():
    recorder = _Recorder({("DELETE", "/api/x/gone"): 404, ("DELETE", "/api/x/held"): 409})
    api = _api(recorder)
    assert api.delete("/x/gone") is None
    assert api.delete("/x/held") == 'DELETE /x/held answered 409: {"detail":"refused"}'
