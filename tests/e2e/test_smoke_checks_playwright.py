"""Stack-free proof of the smoke pass's page checks (issue #1303).

`tests/e2e/smoke_checks.py` decides what fails a page in the smoke pass. These
tests run its `check_page` in a real Chromium against pages served by a
Playwright route on a made-up origin, so no request leaves the browser and no
stack is needed: each problem class is shown to fail a page and its sound
counterpart to pass. The scroll pages copy the shape that matters from the app:
AppLayout's `h-screen overflow-hidden` column with `#main-content` set to
`flex-1 overflow-hidden`, and a page whose own wrapper is (`h-full
overflow-y-auto`) or is not (the #1260 defect) its scroll container.

Marked `smoke`, so `make test-smoke` and ci.yml's integration job run them
beside the stack pages; a change to the checks that stops them catching a
defect fails here first. The conftest's session-scoped autouse
`_ensure_config_seeded` is shadowed by a no-op of the same name, as in
`tests/e2e/test_manual_search_playwright.py`, so this file run alone sends
nothing to any stack.
"""

from __future__ import annotations

import http.server
import re
import threading
from pathlib import Path

import pytest

from . import smoke_checks
from .smoke_checks import check_page
from .smoke_routes import ROUTES, AllowedResponse, Landmark

pytestmark = [pytest.mark.smoke, pytest.mark.timeout(120)]

ORIGIN = "https://smoke-checks.invalid"
SETTINGS = Landmark("heading", "Settings")


@pytest.fixture(scope="session", autouse=True)
def _ensure_config_seeded():
    """Shadow tests/e2e/conftest.py's fixture of this name for this module only:
    these tests use no stack, so for them it does nothing."""
    yield


def _layout(page_html: str) -> str:
    return (
        "<!doctype html><html><head><meta charset='utf-8'></head>"
        "<body style='margin:0'>"
        "<div style='display:flex;flex-direction:column;height:100vh;overflow:hidden'>"
        "<header style='height:48px;flex:none'><a href='/topology'>HERD</a></header>"
        f"<main id='main-content' style='flex:1;overflow:hidden'>{page_html}</main>"
        "</div></body></html>"
    )


def _settings(wrapper_style: str, *, tail: str = "<button>Save</button>") -> str:
    return _layout(
        f"<div style='{wrapper_style}'><div style='padding:24px'>"
        "<h1>Settings</h1><label><input type='checkbox'> In-app</label>"
        f"<div style='height:1500px'></div>{tail}</div></div>"
    )


SCROLLS = "height:100%;overflow-y:auto"
NO_SCROLL = ""


def _serve(page, html: str, api: dict[str, int] | None = None, abort: tuple[str, ...] = ()):
    """Answer every request to ORIGIN: `api` paths with their status, `abort`
    paths with a network failure, anything else with `html`."""
    api = api or {}

    def handle(route):
        path = route.request.url[len(ORIGIN) :].split("?", 1)[0]
        if path in abort:
            route.abort()
        elif path in api:
            route.fulfill(status=api[path], body="{}", content_type="application/json")
        else:
            route.fulfill(status=200, body=html, content_type="text/html")

    page.route(f"{ORIGIN}/**", handle)


def _check(page, landmark: Landmark = SETTINGS, **kwargs) -> list[str]:
    kwargs.setdefault("in_layout", True)
    return check_page(page, f"{ORIGIN}/settings", landmark, **kwargs)


def test_a_page_that_owns_its_scroll_container_passes(pw_page):
    _serve(pw_page, _settings(SCROLLS))
    assert _check(pw_page) == []


def _stranded(label: str) -> re.Pattern[str]:
    """The exact problem for a control nothing can scroll into view."""
    return re.compile(
        rf"the control {re.escape(label)} cannot be reached with the mouse wheel: its centre "
        r"is at y=\d+, below the 720 px viewport, and no scroll container holds it"
    )


def test_the_1260_shape_fails_on_the_unreachable_last_control(pw_page):
    _serve(pw_page, _settings(NO_SCROLL))
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    assert _stranded('button "Save"').fullmatch(problems[0]), problems


def test_a_disabled_last_control_without_pointer_events_is_still_found(pw_page):
    tail = "<button disabled style='pointer-events:none'>Save</button>"
    _serve(pw_page, _settings(SCROLLS, tail=tail))
    assert _check(pw_page) == []
    _serve(pw_page, _settings(NO_SCROLL, tail=tail))
    assert len(_check(pw_page)) == 1


def test_dialogs_fixed_boxes_and_hidden_controls_are_not_the_last_control(pw_page):
    # Every control after the spacer sits below Save, so each would be the last
    # control if its exclusion were dropped; none counts, so Save stays last and
    # the page without a scroll container still fails on Save.
    tail = (
        "<button>Save</button><div style='height:2000px'></div>"
        "<dialog><button>In a closed dialog</button></dialog>"
        "<dialog open style='position:static'><button>In an open dialog</button></dialog>"
        "<div style='position:fixed;top:3000px'><button>Fixed</button></div>"
        "<button style='display:none'>Not displayed</button>"
        "<button style='visibility:hidden'>Invisible</button>"
        "<div aria-hidden='true'><button>Aria hidden</button></div>"
        "<div inert><button>Inert</button></div>"
        "<button style='width:1px;height:1px;padding:0;border:0'>Tiny</button>"
    )
    _serve(pw_page, _settings(NO_SCROLL, tail=tail))
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    assert _stranded('button "Save"').fullmatch(problems[0]), problems


def test_a_nested_scroll_container_stands_for_its_controls(pw_page):
    rows = "".join(f"<button>Row {i}</button><br>" for i in range(60))
    nested = f"<div style='height:300px;overflow-y:auto'>{rows}</div>"
    # Last on the page: the nested list, inside a page that scrolls.
    _serve(pw_page, _settings(SCROLLS, tail=nested))
    assert _check(pw_page) == []
    # The same list below the fold of a page that does not scroll: the list is
    # then the only scroll container, so it counts as the page's, its last row
    # is the last control, and the wheel over the page cannot reach it.
    _serve(pw_page, _settings(NO_SCROLL, tail=nested))
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    assert problems[0].startswith('the last control, button "Row 59", cannot be reached'), problems
    assert 'its scroll containers are: div "Row 0' in problems[0], problems


def _transfer_list(wrapper_style: str, rows: int = 120, gap: int = 600) -> str:
    """A page with TransferList's shape (frontend/src/components/ui/TransferList.tsx,
    `overflow-y-auto max-h-64`): a 256 px list of `rows` 32 px rows under the
    wheel point, and Save `gap` px below the list, below the fold."""
    buttons = "".join(
        f"<button style='display:block;height:32px'>Device {i}</button>" for i in range(rows)
    )
    return _layout(
        f"<div style='{wrapper_style}'><div style='padding:24px'><h1>Settings</h1>"
        "<div style='height:150px'></div>"
        f"<div id='list' style='max-height:256px;overflow-y:auto'>{buttons}</div>"
        f"<div style='height:{gap}px'></div><button>Save</button></div></div>"
    )


def _list_under_wheel(page) -> bool:
    """Whether the list sits under the wheel point of the page as loaded."""
    page.goto(f"{ORIGIN}/settings")
    return page.evaluate(
        "([x, y]) => document.getElementById('list').contains(document.elementFromPoint(x, y))",
        list(smoke_checks._wheel_point(page, smoke_checks.LAYOUT_ROOT)),
    )


def _list_at_its_end(page) -> bool:
    return page.evaluate(
        "() => { const l = document.getElementById('list');"
        " return l.scrollTop + l.clientHeight >= l.scrollHeight - 1; }"
    )


def test_an_inner_list_under_the_wheel_does_not_hide_the_1260_shape(pw_page):
    # Without the page's own scroll container the list's last row is the
    # lowest control and the wheel scrolls the list to it, but Save, which no
    # scroll container holds, can never come into view.
    _serve(pw_page, _transfer_list(NO_SCROLL))
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    assert _stranded('button "Save"').fullmatch(problems[0]), problems


@pytest.mark.parametrize("rows", [100, 120])
def test_a_long_inner_list_under_the_wheel_does_not_stop_a_page_that_scrolls(pw_page, rows):
    # The wheel scrolls the list first while Save stays put; those steps are
    # not still, so the wheel keeps turning until the scroll chains to the
    # page's own container and Save comes into view.
    _serve(pw_page, _transfer_list(SCROLLS, rows))
    assert _list_under_wheel(pw_page), (
        "the list must sit under the wheel point at load for this test to hold"
    )
    assert _check(pw_page) == []


def _swallowing(count: str) -> str:
    """A page that scrolls, whose wrapper cancels its first `count` wheel
    events (a JS expression), as a widget that takes the wheel for a moment
    would."""
    return _layout(
        f"<div id='w' style='{SCROLLS}'><div style='padding:24px'><h1>Settings</h1>"
        "<div style='height:1500px'></div><button>Save</button></div></div>"
        "<script>let seen = 0; document.getElementById('w').addEventListener('wheel', (e) => {"
        f"if (seen++ < {count}) e.preventDefault(); }}, {{ passive: false }});</script>"
    )


def test_a_few_wheel_steps_that_scroll_nothing_do_not_stop_the_wheel(pw_page):
    # Five steps in a row that scroll nothing are tolerated (STILL_STEPS is
    # 6): the sixth wheel step scrolls and Save comes into view.
    _serve(pw_page, _swallowing("5"))
    assert _check(pw_page) == []
    # A page that never lets the wheel scroll fails once STILL_STEPS steps in
    # a row scrolled nothing, and promptly: after exactly that many steps.
    _serve(pw_page, _swallowing("Infinity") + COUNT_WHEELS)
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    assert _wheels(pw_page) == smoke_checks.STILL_STEPS
    # The problem says so (issue #1899): the still steps stopped the wheel,
    # and the trace is the load and one run of six steps at the same place.
    stuck = _wheel_problem(problems[0], _wheels(pw_page))
    assert stuck["label"] == 'button "Save"', problems
    assert stuck["verdict"] == "cannot be reached with the mouse wheel", problems
    assert stuck["hit"] == "outside the viewport", problems
    assert stuck["scrollers"] == 'div "SettingsSave"', problems
    assert stuck["turned"] == str(smoke_checks.STILL_STEPS), problems
    assert stuck["grew"] is None, problems
    assert re.fullmatch(
        rf"load: -, top (\d+), offset 0; 1 to {smoke_checks.STILL_STEPS}: \d+ px, top \1, "
        r"offset 0",
        stuck["trace"],
    ), problems


# Counts the wheel events the page receives, in window.wheels: the number of
# wheel steps the check turned.
COUNT_WHEELS = (
    "<script>window.wheels = 0; window.addEventListener('wheel', () => { window.wheels++; },"
    " { capture: true, passive: true });</script>"
)


def _wheels(page) -> int:
    return page.evaluate("window.wheels")


# The whole problem the wheel loop returns (issue #1899): its verdict, where
# the control ends, why the wheel stopped, the bound in force, and the trace.
_WHEEL_PROBLEM = re.compile(
    r"the last control, (?P<label>.+?), (?P<verdict>cannot be reached with the mouse wheel"
    r"|is covered where a user points at it): it ends at y=(?P<y>-?\d+) in a 720 px viewport "
    r"\(y=-?\d+ at load\), the point under its centre is (?P<hit>.+?), and its scroll "
    r"containers are: (?P<scrollers>.*?); (?P<grew>the scrollable distance grew from \d+ px "
    r"to \d+ px while the wheel turned, and )?the wheel stopped (?P<stop>after (?P<turned>\d+) "
    rf"steps, the last {smoke_checks.STILL_STEPS} of them scrolling nothing|after "
    r"(?P<bound_turned>\d+) steps, the bound for (?P<bound_distance>\d+) px of scrollable "
    rf"distance|at the backstop of {smoke_checks.MAX_WHEEL_STEPS} steps); the bound in force "
    rf"was (?P<bound>\d+) steps \({smoke_checks.BOUND_FACTOR} times the (?P<steps>\d+) steps "
    rf"of {smoke_checks.WHEEL_DELTA_PX} px that (?P<distance>\d+) px of scrollable distance "
    rf"needs, plus {smoke_checks.STILL_STEPS}\) and the backstop "
    rf"{smoke_checks.MAX_WHEEL_STEPS} steps; the wheel's steps \(steps: wheel delta, control "
    r"top, summed scroll offset\): (?P<trace>.+)"
)

_TRACE_ENTRY = re.compile(
    r"(?P<steps>load|\d+|\d+ to \d+): (?P<delta>-|\d+ px), top (?P<top>-?\d+), "
    r"offset (?P<offset>\d+)(?: \((?P<note>[^)]*)\))?"
)


def _wheel_problem(problem: str, wheels: int) -> re.Match[str]:
    """The problem parsed by _WHEEL_PROBLEM, after checking what holds for
    every wheel failure: the steps a still or bound stop names are the
    `wheels` the page received, the bound in force is BOUND_FACTOR times its
    steps plus STILL_STEPS, and the trace names every step from load to the
    last of those `wheels`, each once and in order."""
    match = _WHEEL_PROBLEM.fullmatch(problem)
    assert match, problem
    named = match["turned"] or match["bound_turned"]
    assert named is None or int(named) == wheels, (problem, wheels)
    bound = smoke_checks.BOUND_FACTOR * int(match["steps"]) + smoke_checks.STILL_STEPS
    assert int(match["bound"]) == bound, problem
    covered: list[int] = []
    for entry in match["trace"].split("; "):
        parsed = _TRACE_ENTRY.fullmatch(entry)
        assert parsed, entry
        steps = parsed["steps"]
        if steps == "load":
            assert parsed["delta"] == "-", entry
            covered.append(0)
        else:
            first, _, last = steps.partition(" to ")
            covered.extend(range(int(first), int(last or first) + 1))
    assert covered == list(range(wheels + 1)), (covered, wheels)
    return match


def _long_page(height: int) -> str:
    """A correct page whose content is `height` px tall: its wrapper is its
    scroll container and Save is the bottom 40 px."""
    return _layout(
        f"<div style='{SCROLLS}'><h1 style='height:40px;margin:0'>Settings</h1>"
        f"<div style='height:{height - 80}px'></div>"
        "<button style='display:block;height:40px;margin:0'>Save</button></div>" + COUNT_WHEELS
    )


@pytest.mark.parametrize("height", [45_000, 200_000])
def test_a_correct_page_of_any_length_reaches_its_last_control(pw_page, height):
    # 45,000 px is the seeded gate's /reporting (41,532 px to Download CSV),
    # past the old fixed ceiling of 80 steps of 400 px (32,000 px); 200,000 px
    # is nearly five times that page.
    _serve(pw_page, _long_page(height))
    assert _check(pw_page) == []
    # One long step brings Save's centre to the viewport's bottom edge and one
    # WHEEL_DELTA_PX step brings it in: two steps, where 400 px steps would
    # take one per 400 px of the wrapper's range (height - 672 px).
    assert _wheels(pw_page) == 2


def _tail_below(control_at: int, tail: int) -> str:
    """A correct page whose Save sits `control_at` px down with `tail` px of
    page below it, so the wrapper's end leaves Save far above the viewport."""
    return _layout(
        f"<div style='{SCROLLS}'><h1 style='height:40px;margin:0'>Settings</h1>"
        f"<div style='height:{control_at - 40}px'></div>"
        "<button style='display:block;height:40px;margin:0'>Save</button>"
        f"<div style='height:{tail}px'>Footer text</div></div>" + COUNT_WHEELS
    )


def test_a_long_step_never_carries_the_control_past_the_viewport(pw_page):
    # A step that crossed the 672 px the wrapper shows would leave Save above
    # the viewport, and every later step would scroll it further away.
    _serve(pw_page, _tail_below(40_000, 20_000))
    assert _check(pw_page) == []
    assert _wheels(pw_page) == 2


def test_a_very_long_inner_list_under_the_wheel_does_not_stop_a_page_that_scrolls(pw_page):
    # 2,000 rows of 32 px in the 256 px list: a 63,744 px range the wheel
    # scrolls a step at a time while Save stays put (each step is the 430 px
    # or so Save starts below the viewport), then the wheel chains to the
    # wrapper. That is well past the 80 steps the old fixed ceiling allowed.
    _serve(pw_page, _transfer_list(SCROLLS, 2_000) + COUNT_WHEELS)
    assert _list_under_wheel(pw_page)
    assert _check(pw_page) == []
    assert _list_at_its_end(pw_page)
    assert _wheels(pw_page) > 80


def test_a_step_longer_than_the_viewport_still_chains_from_an_inner_list_to_the_page(pw_page):
    # Save sits 45,000 px below the 120-row list under the wheel point, so the
    # first step is about 45,000 px, over sixty times the 720 px viewport. The
    # list takes that step alone (it scrolls to its end, and the rest of the
    # step is not passed on to the wrapper), the next step chains to the
    # wrapper and leaves Save's centre at the viewport's bottom edge, and one
    # WHEEL_DELTA_PX step brings it in: three steps, where 400 px steps would
    # take over a hundred.
    _serve(pw_page, _transfer_list(SCROLLS, gap=45_000) + COUNT_WHEELS)
    assert _list_under_wheel(pw_page)
    assert _check(pw_page) == []
    assert _list_at_its_end(pw_page)
    assert _wheels(pw_page) == 3


def _wheel_trap() -> str:
    """A page that scrolls whose list under the wheel point jumps back to its
    top whenever it reaches its end, so the wheel never chains to the page and
    Save, below the list, never comes into view; the page never grows."""
    return (
        _transfer_list(SCROLLS) + "<script>const list = document.getElementById('list');"
        "list.addEventListener('scroll', () => {"
        "if (list.scrollTop + list.clientHeight >= list.scrollHeight - 1) list.scrollTop = 0; });"
        "</script>" + COUNT_WHEELS
    )


def test_a_page_that_scrolls_forever_without_growing_stops_at_its_derived_bound(pw_page):
    # Every step scrolls the list, so no step is still: the bound derived from
    # the scrollable distance (twice the steps it needs, plus STILL_STEPS)
    # stops the wheel long before the backstop.
    _serve(pw_page, _wheel_trap())
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    stopped = _wheel_problem(problems[0], _wheels(pw_page))
    assert stopped["label"] == 'button "Save"', problems
    assert stopped["verdict"] == "cannot be reached with the mouse wheel", problems
    assert stopped["hit"] == "outside the viewport", problems
    assert stopped["scrollers"].startswith('div "Settings'), problems
    assert stopped["bound_turned"] is not None and stopped["grew"] is None, problems
    # The steps the problem names are the steps turned, about 30 (the list's
    # 3,584 px range is 9 steps), far below the backstop, and they are the
    # bound in force, for the distance the stop names.
    assert int(stopped["bound_turned"]) == _wheels(pw_page) < 100
    assert stopped["bound"] == stopped["bound_turned"], problems
    assert stopped["bound_distance"] == stopped["distance"], problems


def _feed(pages: str) -> str:
    """A feed: a page that scrolls whose Load more button sits below a feed
    that grows by 2,000 px on each of its first `pages` scrolls (a JS
    expression; Infinity is an infinite feed)."""
    return _layout(
        f"<div id='w' style='{SCROLLS}'><h1>Settings</h1>"
        "<div id='feed'><div style='height:2000px'></div></div><button>Load more</button></div>"
        "<script>let loaded = 0; document.getElementById('w').addEventListener('scroll', () => {"
        f"if (loaded++ >= {pages}) return;"
        "const row = document.createElement('div'); row.style.height = '2000px';"
        "document.getElementById('feed').append(row); });</script>" + COUNT_WHEELS
    )


def test_a_page_that_loads_more_as_it_scrolls_and_then_stops_passes(pw_page):
    # The page starts with about 1,400 px to scroll (4 steps, a bound of 2 x 4
    # + STILL_STEPS = 14 steps); it then grows 2,000 px on each of 30 scrolls
    # and needs more steps than that, so it passes only because the bound is
    # re-read as the page grows.
    _serve(pw_page, _feed("30"))
    assert _check(pw_page) == []
    assert _wheels(pw_page) > 2 * 4 + smoke_checks.STILL_STEPS


def test_a_page_that_moves_less_than_a_step_per_step_passes_inside_the_factor(pw_page):
    # The wrapper takes the wheel itself and scrolls 300 px per wheel event,
    # whatever the step's delta. Its 9,408 px range is 24 steps of
    # WHEEL_DELTA_PX, so the bound is 2 x 24 + STILL_STEPS = 54; Save needs 32
    # steps of 300 px, more than 1 x 24 + STILL_STEPS = 30, so the page passes
    # only because BOUND_FACTOR leaves room for steps that move less than
    # WHEEL_DELTA_PX.
    html = _layout(
        f"<div id='w' style='{SCROLLS}'><h1 style='height:40px;margin:0'>Settings</h1>"
        "<div style='height:10000px'></div>"
        "<button style='display:block;height:40px;margin:0'>Save</button></div>"
        "<script>const w = document.getElementById('w');"
        "w.addEventListener('wheel', (e) => { e.preventDefault();"
        " w.scrollTop += Math.sign(e.deltaY) * 300; }, { passive: false });</script>" + COUNT_WHEELS
    )
    _serve(pw_page, html)
    assert _check(pw_page) == []
    assert _wheels(pw_page) == 32


def test_a_document_page_counts_the_documents_range(pw_page):
    # A page outside the layout scrolls with the document, which no element
    # among the control's or the wheel point's ancestors stands for: its
    # range of about 2,400 px is 6 steps, a bound of 18. The page swallows its
    # first five wheel events, so Save comes in on the seventh step; without
    # the document's range the bound would be STILL_STEPS and stop the wheel
    # after 6 steps.
    html = (
        "<!doctype html><html><body style='margin:0'><h1>Settings</h1>"
        "<div style='height:3000px'></div><button>Save</button>"
        "<script>let seen = 0; window.addEventListener('wheel', (e) => {"
        " if (seen++ < 5) e.preventDefault(); }, { passive: false });</script>"
        + COUNT_WHEELS
        + "</body></html>"
    )
    _serve(pw_page, html)
    assert _check(pw_page, in_layout=False) == []
    assert _wheels(pw_page) == 7


def test_a_page_that_keeps_growing_fails_at_the_backstop(pw_page):
    _serve(pw_page, _feed("Infinity"))
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    assert _wheels(pw_page) == smoke_checks.MAX_WHEEL_STEPS
    stopped = _wheel_problem(problems[0], _wheels(pw_page))
    assert stopped["label"] == 'button "Load more"', problems
    assert stopped["verdict"] == "cannot be reached with the mouse wheel", problems
    assert stopped["stop"] == f"at the backstop of {smoke_checks.MAX_WHEEL_STEPS} steps"
    assert stopped["grew"] is not None, problems
    # The bound in force at the backstop is above it: the page grew past it.
    assert int(stopped["bound"]) > smoke_checks.MAX_WHEEL_STEPS, problems


def _covered(overlay_height: int) -> str:
    """A page that scrolls inside a non-scrolling `position: relative` box
    whose in-flow absolute overlay covers the bottom `overlay_height` px,
    where the wheel leaves Save."""
    return _layout(
        "<div style='position:relative;height:100%'>"
        f"<div style='{SCROLLS}'><div style='padding:24px'><h1>Settings</h1>"
        "<div style='height:1500px'></div><button>Save</button></div></div>"
        "<div style='position:absolute;bottom:0;left:0;right:0;"
        f"height:{overlay_height}px;background:#eee'>Footer</div></div>"
    )


def test_a_last_control_covered_at_its_final_position_fails(pw_page):
    _serve(pw_page, _covered(120) + COUNT_WHEELS)
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    # Promptly: a long step brings Save's centre to the viewport's bottom edge,
    # a WHEEL_DELTA_PX step takes the wrapper to its end with Save under the
    # footer, then STILL_STEPS steps scroll nothing.
    assert _wheels(pw_page) == 2 + smoke_checks.STILL_STEPS
    # Save is in view, so the verdict is that it is covered, by the footer
    # (issue #1899), not that the wheel cannot reach it.
    covered = _wheel_problem(problems[0], _wheels(pw_page))
    assert covered["verdict"] == "is covered where a user points at it", problems
    assert covered["hit"] == 'div "Footer", another element', problems
    assert covered["scrollers"] == 'div "SettingsSave"', problems
    assert int(covered["y"]) <= 720, problems
    # The same page with the overlay too short to reach Save passes.
    _serve(pw_page, _covered(10))
    assert _check(pw_page) == []


# A reservation block of ReservationCalendarPage.tsx as issue #1903 draws it:
# a button with no padding and `overflow-hidden`, the owner's name in an inner
# span with `block truncate px-1`, at `left` % of its row and as wide as the
# 0.5 % minimum of a week (0.595238 % in the failed run's page.html, issue
# #1899). In a row of one lane it is inset 4 px top and bottom (`top-1
# h-[calc(100%-8px)]`); in a row of N lanes it is 36 px tall at 4 + 40k px.
_BLOCK = (
    "<button style='position:absolute;top:{top};height:{height};left:{left}%;"
    "width:0.595238%;font-size:10px;padding:0;overflow:hidden;border:0'>"
    "<span style='display:block;padding:0 4px;overflow:hidden;white-space:nowrap;"
    "text-overflow:ellipsis'>admin</span></button>"
)
_ONE_LANE = ("4px", "calc(100% - 8px)")


def _calendar(rows: int, last_row: tuple[tuple[float, str, str], ...], track: int = 40) -> str:
    """The calendar's week view: the page's `h-full overflow-y-auto` wrapper,
    its controls, and an `overflow-x-auto` timeline of `rows` device rows, one
    block each, the last row holding a block at each `(left, top, height)` of
    `last_row` on a track at least `track` px tall. 290 rows are about
    12,600 px, the failed run's page."""

    def row(i: int, blocks: tuple[tuple[float, str, str], ...], min_height: int) -> str:
        drawn = "".join(
            _BLOCK.format(left=left, top=top, height=height) for left, top, height in blocks
        )
        return (
            "<div style='display:flex;border-bottom:1px solid #eee'>"
            f"<div style='width:160px;flex:none;padding:12px'>dev{i:04d}</div>"
            f"<div style='flex:1;position:relative;min-height:{min_height}px'>{drawn}</div></div>"
        )

    body = "".join(row(i, ((43.7328, *_ONE_LANE),), 40) for i in range(rows - 1))
    body += row(rows - 1, last_row, track)
    return _layout(
        f"<div style='{SCROLLS}'><div style='padding:24px'><h1>Settings</h1>"
        "<div><button>Prev</button><button>Today</button><button>Next</button></div>"
        "<div style='overflow-x:auto'><div style='min-width:800px'>"
        f"{body}</div></div></div></div>" + COUNT_WHEELS
    )


@pytest.mark.parametrize("rows", [290, 1200])
def test_a_control_drawn_under_its_twin_is_covered_not_out_of_the_wheels_reach(pw_page, rows):
    # Two controls drawn on top of each other, the shape the calendar had
    # before issue #1903: the failed run's last device row held two blocks of
    # the same owner in one lane at 43.721 % and 43.7212 %, and the later one
    # paints over the earlier one, which is the last control (the first of the
    # tied bottoms). The wheel brings it into view in two steps on a page of
    # 12,600 or 51,700 px, far inside the bound in force, and the page then
    # fails as covered, by the other block's label.
    _serve(pw_page, _calendar(rows, ((43.721, *_ONE_LANE), (43.7212, *_ONE_LANE))))
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    covered = _wheel_problem(problems[0], _wheels(pw_page))
    assert covered["label"] == 'button "admin"', problems
    assert covered["verdict"] == "is covered where a user points at it", problems
    assert covered["hit"] == 'span "admin", another element', problems
    assert 0 < int(covered["y"]) <= 720, problems
    # Two steps that move it and six still ones: the stop names all eight.
    assert int(covered["turned"]) == 2 + smoke_checks.STILL_STEPS, problems
    assert _wheels(pw_page) == 2 + smoke_checks.STILL_STEPS < int(covered["bound"]), problems
    # The bound in force is a function of the page's height: its scrollable
    # distance in steps of WHEEL_DELTA_PX.
    assert int(covered["steps"]) == -(-int(covered["distance"]) // smoke_checks.WHEEL_DELTA_PX)
    assert int(covered["distance"]) > (rows - 10) * 40, problems
    # One block in the last row: the same page, the same height, passes.
    _serve(pw_page, _calendar(rows, ((43.721, *_ONE_LANE),)))
    assert _check(pw_page) == []


@pytest.mark.parametrize("rows", [290, 1200])
def test_a_calendar_row_with_overlapping_blocks_in_two_lanes_passes(pw_page, rows):
    # Issue #1903's acceptance: the same two blocks in the last row of the
    # same tall page, now in two lanes of a row grown to 84 px (36 px blocks
    # at 4 px and 44 px), pass the last-control check: the lower block, the
    # last control, is the element under its own centre once the wheel has
    # brought it into view.
    lanes = ((43.721, "4px", "36px"), (43.7212, "44px", "36px"))
    _serve(pw_page, _calendar(rows, lanes, track=84))
    assert _check(pw_page) == []


# Boxes that clip Save away, 300 px down a 100 px box no wheel scrolls. Save
# sits inside an `overflow-x: auto` box within the clipping one, the
# calendar's shape (the nearest ancestor of a block whose overflow is not
# visible is the timeline's sideways scroller, which clips nothing here), so
# the clip is not the control's nearest such ancestor.
_CLIPS = {
    "overflow-hidden": "overflow:hidden",
    "clip-path": "clip-path:inset(0)",
    "contain-paint": "contain:paint",
}


@pytest.mark.parametrize("clip", list(_CLIPS))
def test_a_control_clipped_by_a_box_inside_the_viewport_is_out_of_reach_not_covered(pw_page, clip):
    # Once the page is at its end, the point at Save's centre is in the
    # viewport but below the clipping box, where the browser hit-tests the
    # next element and no part of Save. That is a control the wheel cannot
    # bring into view, not a covered one.
    tail = (
        f"<div style='height:100px;{_CLIPS[clip]}'><div style='overflow-x:auto'>"
        "<div style='height:300px'></div><button>Save</button></div></div>"
        "<div style='height:600px'>after</div>"
    )
    _serve(pw_page, _settings(SCROLLS, tail=tail) + COUNT_WHEELS)
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    clipped = _wheel_problem(problems[0], _wheels(pw_page))
    assert clipped["label"] == 'button "Save"', problems
    assert clipped["verdict"] == "cannot be reached with the mouse wheel", problems
    assert clipped["hit"] == 'div "after"', problems
    assert 0 < int(clipped["y"]) <= 720, problems


FIXED_FOOTER = (
    "<div style='position:fixed;left:0;right:0;bottom:0;height:120px;background:#ccc'>Footer</div>"
)
_OVERLAY = "<div style='position:absolute;inset:0'>overlay</div>"


def _in_view_under(kind: str, cover: bool) -> str:
    """A page whose last control the wheel brings into view where the
    browser paints it but where something lies over it when `cover`; the
    same page without the cover passes. Each shape is one a box walk misreads:
    a zoomed or scaled box (its clientWidth is not scaled, the control's box
    is), a control absolutely positioned outside an `overflow: hidden` box
    that is not its containing block (the box does not clip it), and an SVG
    link, which the browser never hit-tests itself, only the shapes inside it."""
    overlay = _OVERLAY if cover else ""
    footer = FIXED_FOOTER if cover else ""
    if kind == "zoom":
        return _settings(
            SCROLLS,
            tail="<div style='zoom:2;overflow:hidden;width:300px;height:60px;"
            "position:relative'><button style='position:absolute;left:200px;top:10px'>"
            f"Save</button>{overlay}</div>",
        )
    if kind == "scale":
        return _settings(
            SCROLLS,
            tail="<div style='transform:scale(2);transform-origin:0 0;overflow:hidden;"
            "width:300px;height:60px;position:relative;margin-bottom:80px'>"
            "<button style='position:absolute;left:200px;top:10px'>Save</button>"
            f"{overlay}</div>",
        )
    if kind == "absolute-escape":
        return _layout(
            f"<div style='{SCROLLS}'><div style='padding:24px;position:relative'>"
            "<h1>Settings</h1><div style='height:1500px'></div>"
            "<div style='height:20px;overflow:hidden'>"
            "<button style='position:absolute;bottom:10px;left:24px'>Save</button>"
            f"</div></div></div>{footer}"
        )
    assert kind == "svg-link", kind
    return _settings(
        SCROLLS,
        tail="<svg width='200' height='60' style='display:block'><a href='/save'>"
        "<rect width='200' height='60' fill='#ccc'/><text x='10' y='35'>Save</text></a>"
        f"</svg>{footer}",
    )


@pytest.mark.parametrize(
    ("kind", "label", "under"),
    [
        ("zoom", 'button "Save"', 'div "overlay"'),
        ("scale", 'button "Save"', 'div "overlay"'),
        ("absolute-escape", 'button "Save"', 'div "Footer"'),
        ("svg-link", 'a "Save"', 'div "Footer"'),
    ],
)
def test_a_control_in_view_under_another_element_is_covered_whatever_its_geometry(
    pw_page, kind, label, under
):
    # The verdict reads the browser's own hit test at the point: the control,
    # or a shape inside it (the SVG link's rect), is there under the cover.
    _serve(pw_page, _in_view_under(kind, cover=True) + COUNT_WHEELS)
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    covered = _wheel_problem(problems[0], _wheels(pw_page))
    assert covered["label"] == label, problems
    assert covered["verdict"] == "is covered where a user points at it", problems
    assert covered["hit"] == f"{under}, another element", problems
    assert 0 < int(covered["y"]) <= 720, problems
    # Without the cover the same control is hit where it is painted: it passes.
    _serve(pw_page, _in_view_under(kind, cover=False))
    assert _check(pw_page) == []


def test_a_control_only_a_scroll_container_outside_the_root_holds_is_not_stranded(pw_page):
    # The column around #main-content scrolls instead of the page's wrapper:
    # Save is held by a scroll container, just not one inside the root.
    html = (
        _settings(NO_SCROLL)
        .replace("height:100vh;overflow:hidden", "height:100vh;overflow-y:auto")
        .replace("id='main-content' style='flex:1;overflow:hidden'", "id='main-content'")
    )
    _serve(pw_page, html)
    assert _check(pw_page) == []


def test_a_control_cut_by_the_fold_is_judged_by_its_centre(pw_page):
    # Nothing scrolls. The 40 px Save straddles the 720 px bottom edge (the
    # 48 px header and 40 px heading sit above the spacer): with its centre at
    # y=710 it can be pointed at and passes; at y=730 it fails.
    for centre, fails in ((710, False), (730, True)):
        spacer = centre - 20 - 48 - 40
        html = _layout(
            "<div><h1 style='height:40px;margin:0'>Settings</h1>"
            f"<div style='height:{spacer}px'></div>"
            "<button style='display:block;height:40px;margin:0'>Save</button></div>"
        )
        _serve(pw_page, html)
        problems = _check(pw_page)
        if fails:
            assert len(problems) == 1, problems
            assert _stranded('button "Save"').fullmatch(problems[0]), problems
        else:
            assert problems == [], problems


def _swapped_on_scroll(swap: str) -> str:
    """A scrolling page whose only control, Save, is changed by `swap` (a
    script statement on `save`, the button) on the wrapper's first scroll."""
    return _layout(
        f"<div id='w' style='{SCROLLS}'><h1>Settings</h1><div style='height:1500px'></div>"
        "<button id='save'>Save</button></div>"
        "<script>const w = document.getElementById('w'); let done = false;"
        "w.addEventListener('scroll', () => { if (done) return; done = true;"
        f"const save = document.getElementById('save'); {swap} }});</script>"
    )


def test_a_last_control_replaced_while_scrolling_is_marked_again(pw_page):
    # A re-render that swaps the control for a new element (which does not
    # carry the old one's mark): it is marked again and reached.
    replace = (
        "const again = document.createElement('button'); again.textContent = 'Save';"
        "save.replaceWith(again);"
    )
    _serve(pw_page, _swapped_on_scroll(replace))
    assert _check(pw_page) == []
    # Replaced by a control the wheel then cannot move (the wrapper cancels
    # every later wheel event): the trace names the step at which it was
    # marked again.
    freeze = replace + (
        "w.addEventListener('wheel', (e) => e.preventDefault(), { passive: false });"
    )
    _serve(pw_page, _swapped_on_scroll(freeze) + COUNT_WHEELS)
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    again = _wheel_problem(problems[0], _wheels(pw_page))
    assert again["verdict"] == "cannot be reached with the mouse wheel", problems
    assert re.fullmatch(
        r"load: -, top \d+, offset 0; 1: \d+ px, top (\d+), offset (\d+) "
        r'\(button "Save" left the page, button "Save" marked\); '
        rf"2 to {1 + smoke_checks.STILL_STEPS}: {smoke_checks.WHEEL_DELTA_PX} px, top \1, "
        r"offset \2",
        again["trace"],
    ), problems
    # Removed with no control left to mark: the page fails.
    _serve(pw_page, _swapped_on_scroll("save.remove();"))
    assert _check(pw_page) == [
        'the last control, button "Save", left the page while it was scrolled'
    ]


def test_a_control_inside_a_closed_details_is_not_counted(pw_page):
    # Below the details' summary sits a button only an open details shows.
    details = "<details{}><summary>More</summary><button>Inside</button></details>"
    # On a page that scrolls: closed, the summary is the last control and is
    # reached; open, the button is, and is reached too.
    for state in ("", " open"):
        _serve(pw_page, _settings(SCROLLS, tail=details.format(state)))
        assert _check(pw_page) == [], state
    # On the #1260 shape the lowest stranded control names which one counted.
    for state, label in (("", 'summary "More"'), (" open", 'button "Inside"')):
        _serve(pw_page, _settings(NO_SCROLL, tail=details.format(state)))
        problems = _check(pw_page)
        assert len(problems) == 1, (state, problems)
        assert _stranded(label).fullmatch(problems[0]), (state, problems)


def _wide_table(overflow_x: str) -> str:
    """A page that scrolls whose last control, Delete, sits in the last column
    of a 2400 px table, right of the 1280 px viewport, inside a box with
    `overflow_x`."""
    return _settings(
        SCROLLS,
        tail=(
            f"<div style='overflow-x:{overflow_x}'><table style='width:2400px'><tr>"
            "<td style='width:2200px'>name</td><td><button>Delete</button></td></tr></table></div>"
        ),
    )


def test_a_last_control_right_of_the_viewport_in_a_sideways_scroller_is_reached(pw_page):
    # The inventory table on wide data: the box scrolls sideways, so the
    # control is brought in from the side and the wheel brings it up.
    _serve(pw_page, _wide_table("auto"))
    assert _check(pw_page) == []
    # A box that clips sideways cannot be scrolled there: the page fails.
    _serve(pw_page, _wide_table("hidden"))
    problems = _check(pw_page)
    assert len(problems) == 1, problems
    assert problems[0].startswith(
        'the last control, button "Delete", cannot be reached with the mouse wheel: '
    ), problems
    assert "the point under its centre is outside the viewport" in problems[0], problems


def test_a_page_outside_the_layout_scrolls_with_the_document(pw_page):
    html = (
        "<!doctype html><html><body style='margin:0'><h1>Settings</h1>"
        "<div style='height:2000px'></div><button>Sign in</button></body></html>"
    )
    _serve(pw_page, html)
    assert _check(pw_page, in_layout=False) == []
    clipped = html.replace("<body style='margin:0'>", "<body style='margin:0;overflow:hidden'>")
    _serve(pw_page, clipped)
    problems = _check(pw_page, in_layout=False)
    assert len(problems) == 1, problems
    assert _stranded('button "Sign in"').fullmatch(problems[0]), problems


def test_a_scroll_exempt_page_is_not_scrolled(pw_page):
    _serve(pw_page, _settings(NO_SCROLL))
    assert _check(pw_page, scroll_exempt="the canvas pans; no page scroll") == []


def _with_script(script: str) -> str:
    return _settings(SCROLLS, tail=f"<button>Save</button><script>{script}</script>")


def test_a_failing_same_origin_response_fails_the_page(pw_page):
    _serve(pw_page, _with_script("fetch('/api/thing')"), api={"/api/thing": 500})
    problems = _check(pw_page)
    assert "GET /api/thing answered 500" in problems, problems
    assert any(
        p.startswith(f"console error: {smoke_checks.FAILED_RESOURCE_PREFIX}500") for p in problems
    ), problems
    _serve(pw_page, _with_script("fetch('/api/thing')"), api={"/api/thing": 400})
    assert "GET /api/thing answered 400" in _check(pw_page)


def test_an_allowed_response_excuses_it_and_its_console_line_only(pw_page):
    allowed = (AllowedResponse("GET", r"/api/thing", 500, "test"),)
    _serve(pw_page, _with_script("fetch('/api/thing')"), api={"/api/thing": 500})
    assert _check(pw_page, allowed=allowed) == []
    # Another status, method, or path is not excused.
    _serve(pw_page, _with_script("fetch('/api/thing')"), api={"/api/thing": 503})
    assert "GET /api/thing answered 503" in _check(pw_page, allowed=allowed)
    _serve(pw_page, _with_script("fetch('/api/thing2')"), api={"/api/thing2": 500})
    assert "GET /api/thing2 answered 500" in _check(pw_page, allowed=allowed)
    _serve(
        pw_page,
        _with_script("fetch('/api/thing', {method: 'POST'})"),
        api={"/api/thing": 500},
    )
    assert "POST /api/thing answered 500" in _check(pw_page, allowed=allowed)


def test_a_network_failure_fails_the_page(pw_page):
    _serve(pw_page, _with_script("fetch('/api/gone').catch(() => {})"), abort=("/api/gone",))
    problems = _check(pw_page)
    assert any(p.startswith("request failed: GET /api/gone: ") for p in problems), problems


def test_console_errors_and_uncaught_exceptions_fail_the_page_and_warnings_do_not(pw_page):
    script = (
        "console.warn('only a warning'); console.info('info'); console.error('boom');"
        "console.assert(false, 'asserted'); setTimeout(() => { throw new Error('kaput'); });"
    )
    _serve(pw_page, _with_script(script))
    problems = _check(pw_page)
    assert f"console error: boom (at {ORIGIN}/settings)" in problems, problems
    assert any(p.startswith("console assert: ") and "asserted" in p for p in problems), problems
    assert any(p.startswith("uncaught exception: ") and "kaput" in p for p in problems), problems
    assert not any("warning" in p or "info" in p for p in problems), problems


def test_an_error_logged_while_the_wheel_turns_fails_the_page(pw_page):
    # The listeners stay attached through the last-control check: the page
    # logs its error only once the wheel scrolls it.
    script = (
        "document.querySelector('main > div').addEventListener('scroll', () => "
        "console.error('scrolled boom'), { once: true });"
    )
    _serve(pw_page, _with_script(script))
    assert _check(pw_page) == [f"console error: scrolled boom (at {ORIGIN}/settings)"]
    # Not scrolled (an exempt page), the same page logs nothing.
    assert _check(pw_page, scroll_exempt="not scrolled in this test") == []


def test_a_request_that_fails_after_the_load_event_still_fails_the_page(pw_page):
    # The data request starts 250 ms after `load`: the wait for network idle
    # (no request for 500 ms) is still running then, so its 500 lands inside
    # the checks' window; a wait for `load` alone would end the checks first
    # on this short page, whose Save needs no scrolling.
    script = (
        "window.addEventListener('load', () => "
        "setTimeout(() => fetch('/api/late').catch(() => {}), 250));"
    )
    page_html = _layout(
        f"<div style='{SCROLLS}'><h1>Settings</h1><button>Save</button>"
        f"<script>{script}</script></div>"
    )
    _serve(pw_page, page_html, api={"/api/late": 500})
    problems = _check(pw_page)
    assert "GET /api/late answered 500" in problems, problems


def test_a_known_console_error_is_excused_by_its_exact_text_only(pw_page, monkeypatch):
    monkeypatch.setitem(smoke_checks.KNOWN_CONSOLE_ERRORS, "boom", "test")
    _serve(pw_page, _with_script("console.error('boom'); console.error('boom!')"))
    assert _check(pw_page) == [f"console error: boom! (at {ORIGIN}/settings)"]


# Content-Security-Policy (issue #1332). POLICY is the gateway's own, read from
# infra/traefik/dynamic.yml, so these tests prove what the frontend router's real
# policy admits and refuses in Chromium, not a copy of it.
POLICY = smoke_checks.gateway_policy()
FOREIGN = "https://cdn.smoke-checks.invalid"
PIXEL = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
    "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
LOGO = (
    "<svg xmlns='http://www.w3.org/2000/svg' width='8' height='8'>"
    "<rect width='8' height='8'/></svg>"
)


def _serve_files(page, html: str, files: dict[str, tuple[str, str]] | None = None, *, csp=None):
    """Answer `files` paths with their (content type, body), `/api/thing` with 200
    `{}`, and anything else with `html`; every answer carries `csp` as its
    Content-Security-Policy when one is given."""
    files = files or {}
    headers = {"Content-Security-Policy": csp} if csp is not None else {}

    def handle(route):
        path = route.request.url[len(ORIGIN) :].split("?", 1)[0]
        if path == "/api/thing":
            route.fulfill(status=200, body="{}", content_type="application/json", headers=headers)
        elif path in files:
            content_type, body = files[path]
            route.fulfill(status=200, body=body, content_type=content_type, headers=headers)
        else:
            route.fulfill(status=200, body=html, content_type="text/html", headers=headers)

    page.route(f"{ORIGIN}/**", handle)


def _module(script: str, tail: str = "") -> tuple[str, dict[str, tuple[str, str]]]:
    """A settings page that loads `script` as a same-origin module, as the web
    app's index.html loads its entry chunk."""
    page_html = _settings(
        SCROLLS, tail=f"<button>Save</button>{tail}<script type='module' src='/app.js'></script>"
    )
    return page_html, {"/app.js": ("text/javascript", script)}


# What the built web app does under the policy (docs/OPERATIONS.md, "Browser
# security headers"): its entry and lazy chunks are same-origin module scripts
# loaded by a script element, modulepreload links, and import(); its CSS is
# same-origin stylesheets; react-hot-toast's goober writes its rules into a
# <style id="_goober"> it creates at run time; markup carries style attributes;
# template icons are data: URLs and the logo a same-origin image; the API is
# same-origin fetch.
_APP_JS = """
const sheet = Object.assign(document.createElement('style'), { innerHTML: ' ', id: '_goober' });
document.head.appendChild(sheet);
sheet.firstChild.data = '#probe { color: rgb(1, 2, 3); }';
document.getElementById('probe').setAttribute('style', 'text-decoration-line: underline');
const preload = document.createElement('link');
preload.rel = 'modulepreload';
preload.href = '/lazy.js';
document.head.appendChild(preload);
const lazy = await import('/lazy.js');
const answer = await fetch('/api/thing');
window.__app = { lazy: lazy.value, status: answer.status };
"""
_APP_TAIL = (
    f"<p id='probe'>probe</p><img alt='icon' src='{PIXEL}'><img alt='logo' src='/logo.svg'>"
    "<link rel='stylesheet' href='/app.css'>"
)


def test_the_gateway_policy_admits_what_the_web_app_loads(pw_page):
    page_html, files = _module(_APP_JS, _APP_TAIL)
    files.update(
        {
            "/lazy.js": ("text/javascript", "export const value = 'lazy';"),
            "/app.css": ("text/css", "#probe { font-weight: 700; }"),
            "/logo.svg": ("image/svg+xml", LOGO),
        }
    )
    _serve_files(pw_page, page_html, files, csp=POLICY)
    assert _check(pw_page, policy=POLICY) == []
    pw_page.wait_for_function("() => window.__app !== undefined", timeout=5_000)
    seen = pw_page.evaluate(
        "() => { const p = getComputedStyle(document.getElementById('probe'));"
        " return { app: window.__app, color: p.color, weight: p.fontWeight,"
        " line: p.textDecorationLine,"
        " images: [...document.images].map((i) => i.complete && i.naturalWidth > 0) }; }"
    )
    assert seen == {
        "app": {"lazy": "lazy", "status": 200},
        "color": "rgb(1, 2, 3)",
        "weight": "700",
        "line": "underline",
        "images": [True, True],
    }, seen


DARK_GREEN = [39, 103, 56]
LIGHT_GREEN = [104, 184, 101]


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_shipped_logo_paints_the_green_its_background_needs(pw_page, scheme):
    """The logo file's own <style> works in an image under the policy (issue #2180):
    alone, as the tab icon, its green follows the reader's colour scheme; a page that
    names a background gets that green whatever the scheme; outside the drawing the
    file is transparent. (40, 34) is inside the head."""
    logo = (Path(__file__).resolve().parents[2] / "frontend/public/herd.svg").read_text()
    uses = ["/herd.svg", "/herd.svg#on-light", "/herd.svg#on-dark"]
    tail = "".join(f"<img alt='logo' width='64' height='64' src='{use}'>" for use in uses)
    pw_page.emulate_media(color_scheme=scheme)
    _serve_files(
        pw_page,
        _settings(SCROLLS, tail=tail),
        {"/herd.svg": ("image/svg+xml", logo)},
        csp=POLICY,
    )
    assert _check(pw_page, policy=POLICY) == []
    painted = pw_page.evaluate(
        "() => [...document.images].map((image) => {"
        " const canvas = document.createElement('canvas');"
        " canvas.width = canvas.height = 64;"
        " const context = canvas.getContext('2d');"
        " context.drawImage(image, 0, 0, 64, 64);"
        " const at = (x, y) => [...context.getImageData(x, y, 1, 1).data];"
        " return { head: at(40, 34), corner: at(1, 1) }; })"
    )
    followed = LIGHT_GREEN if scheme == "dark" else DARK_GREEN
    assert [p["head"] for p in painted] == [
        [*followed, 255],
        [*DARK_GREEN, 255],
        [*LIGHT_GREEN, 255],
    ]
    assert [p["corner"][3] for p in painted] == [0, 0, 0]


# Each case: (page tail, module script or None, the problem the check reports).
# Each line is the violation event's effectiveDirective and blockedURI, which
# Chromium gives whatever its console says (a refused eval logs no console line
# at all); the console line of each refusal holds the event's blocked URI and is
# not reported a second time. A page framed by itself is the exception: the
# refusal fires no event in the framing page, so only its console line reports
# it (FRAMED below).
REFUSED = {
    "inline-script": (
        "<script>window.__ran = 1</script>",
        None,
        "CSP violation: script-src-elem inline",
    ),
    "eval": ("", "try { eval('1'); } catch (e) {}", "CSP violation: script-src eval"),
    "foreign-script": (
        f"<script src='{FOREIGN}/x.js'></script>",
        None,
        f"CSP violation: script-src-elem {FOREIGN}/x.js",
    ),
    "foreign-stylesheet": (
        f"<link rel='stylesheet' href='{FOREIGN}/x.css'>",
        None,
        f"CSP violation: style-src-elem {FOREIGN}/x.css",
    ),
    "foreign-image": (
        f"<img alt='x' src='{FOREIGN}/x.png'>",
        None,
        f"CSP violation: img-src {FOREIGN}/x.png",
    ),
    "blob-image": (
        "",
        "const url = URL.createObjectURL(new Blob(['<svg xmlns=\"http://www.w3.org/2000/svg\"/>'],"
        " { type: 'image/svg+xml' })); document.body.appendChild("
        "Object.assign(document.createElement('img'), { alt: 'b', src: url }));",
        "CSP violation: img-src blob",
    ),
    "foreign-connect": (
        "",
        f"fetch('{FOREIGN}/api').catch(() => {{}});",
        f"CSP violation: connect-src {FOREIGN}/api",
    ),
    "plugin-object": (
        "<object data='/logo.svg' type='image/svg+xml'></object>",
        None,
        f"CSP violation: object-src {ORIGIN}/logo.svg",
    ),
    "foreign-base": (
        f"<base href='{FOREIGN}/'>",
        None,
        f"CSP violation: base-uri {FOREIGN}/",
    ),
}
FRAMED = "<iframe title='framed' src='/framed'></iframe>"
FRAME_BLOCKED = "request failed: GET /framed: net::ERR_BLOCKED_BY_RESPONSE"


def _refusing_page(page, tail: str, script: str | None) -> None:
    if script is None:
        page_html = _settings(SCROLLS, tail=f"<button>Save</button>{tail}")
        files: dict[str, tuple[str, str]] = {}
    else:
        page_html, files = _module(script, tail)
    files["/logo.svg"] = ("image/svg+xml", LOGO)
    _serve_files(page, page_html, files, csp=POLICY)


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_the_gateway_policy_refuses_and_the_check_reports_it(pw_page, case):
    tail, script, expected = REFUSED[case]
    _refusing_page(pw_page, tail, script)
    assert _check(pw_page, policy=POLICY) == [expected]


def test_framing_is_refused_and_reported_from_the_console(pw_page):
    # The framed document's answer is blocked, so its request fails too.
    _refusing_page(pw_page, FRAMED, None)
    problems = _check(pw_page, policy=POLICY)
    assert len(problems) == 2, problems
    assert problems[0] == FRAME_BLOCKED, problems
    assert problems[1].startswith("CSP violation: "), problems
    assert "\"frame-ancestors 'none'\"" in problems[1], problems


def test_two_refusals_are_two_problems(pw_page):
    # An eval refusal (an event, no console line) beside a framing refusal (a
    # console line, no event): neither hides the other.
    page_html, files = _module("try { eval('1'); } catch (e) {}", FRAMED)
    _serve_files(pw_page, page_html, files, csp=POLICY)
    problems = _check(pw_page, policy=POLICY)
    assert len(problems) == 3, problems
    assert problems[:2] == [FRAME_BLOCKED, "CSP violation: script-src eval"], problems
    assert problems[2].startswith("CSP violation: "), problems
    assert "frame-ancestors" in problems[2], problems


def test_a_csp_violation_fails_the_page_and_no_known_text_excuses_it(pw_page, monkeypatch):
    console: list[str] = []
    pw_page.on("console", lambda msg: console.append(msg.text) if msg.type == "error" else None)
    _serve_files(pw_page, _with_script("window.__ran = 1"), csp="script-src 'none'")
    problems = _check(pw_page)
    assert problems == ["CSP violation: script-src-elem inline"], problems
    assert len(console) == 1 and smoke_checks.CSP_MARKER in console[0], console
    # Excusing the refusal's console line, or the problem's own text, by its
    # exact text changes nothing.
    for text in (console[0], problems[0], problems[0][len("CSP violation: ") :]):
        monkeypatch.setitem(smoke_checks.KNOWN_CONSOLE_ERRORS, text, "test")
    assert _check(pw_page) == problems
    # The same page with no policy logs nothing.
    _serve(pw_page, _with_script("window.__ran = 1"))
    assert _check(pw_page) == []


def test_a_report_only_violation_is_reported_too(pw_page):
    def handle(route):
        route.fulfill(
            status=200,
            body=_with_script("window.__ran = 1"),
            content_type="text/html",
            headers={"Content-Security-Policy-Report-Only": "script-src 'none'"},
        )

    pw_page.route(f"{ORIGIN}/**", handle)
    assert _check(pw_page) == ["CSP violation: script-src-elem inline (report only)"]


# A policy other than the gateway's that still admits the test page (its
# inline `style` attributes), so the header comparison is the only problem.
ADMITTING = "default-src 'self'; style-src 'unsafe-inline'"


def _mismatch(served: str | None) -> str:
    return f"the page was served with Content-Security-Policy {served!r}, not {POLICY!r}"


def test_a_page_must_be_served_with_the_policy_it_is_checked_against(pw_page):
    _serve(pw_page, _settings(SCROLLS))
    assert _check(pw_page, policy=POLICY) == [_mismatch(None)]
    for other in (ADMITTING, f"{POLICY}; worker-src 'none'"):
        _serve_files(pw_page, _settings(SCROLLS), csp=other)
        assert _check(pw_page, policy=POLICY) == [_mismatch(other)]
    _serve_files(pw_page, _settings(SCROLLS), csp=POLICY)
    assert _check(pw_page, policy=POLICY) == []
    # Without `policy` the header is not asked about.
    _serve_files(pw_page, _settings(SCROLLS), csp=ADMITTING)
    assert _check(pw_page) == []


@pytest.fixture
def two_policy_origin():
    """A loopback server whose every answer is the settings page with two
    Content-Security-Policy header lines, each the gateway's policy: a
    Playwright route can send a header name only once."""
    body = _settings(SCROLLS).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (the stdlib's name)
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", POLICY)
            self.send_header("Content-Security-Policy", POLICY)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_a_page_served_with_the_policy_twice_is_not_served_with_exactly_it(
    pw_page, two_policy_origin
):
    problems = check_page(
        pw_page, f"{two_policy_origin}/settings", SETTINGS, in_layout=True, policy=POLICY
    )
    assert problems == [_mismatch(f"{POLICY}, {POLICY}")]


def test_a_missing_landmark_fails_the_page(pw_page, monkeypatch):
    monkeypatch.setattr(smoke_checks, "PAGE_TIMEOUT_MS", 1_000)
    _serve(pw_page, _settings(SCROLLS))
    problems = _check(pw_page, Landmark("heading", "Setting"))
    assert len(problems) == 1 and problems[0].startswith("heading 'Setting' did not render"), (
        problems
    )


def test_a_landmark_that_matches_twice_says_so(pw_page, monkeypatch):
    monkeypatch.setattr(smoke_checks, "PAGE_TIMEOUT_MS", 1_000)
    page_html = _layout(
        f"<div style='{SCROLLS}'><h1>Settings</h1><h2>Settings</h2><button>Save</button></div>"
    )
    _serve(pw_page, page_html)
    assert _check(pw_page) == ["heading 'Settings' matches 2 elements, not one"]
    # Two headings that render 1.5 s in, well after network idle (500 ms
    # without a request), while the visibility wait is running.
    monkeypatch.setattr(smoke_checks, "PAGE_TIMEOUT_MS", 4_000)
    late = _layout(
        f"<div id='w' style='{SCROLLS}'><button>Save</button></div>"
        "<script>setTimeout(() => { for (const tag of ['h1', 'h2']) {"
        "const h = document.createElement(tag); h.textContent = 'Settings';"
        "document.getElementById('w').prepend(h); } }, 1500);</script>"
    )
    _serve(pw_page, late)
    assert _check(pw_page) == ["heading 'Settings' matches 2 elements, not one"]
    # One match that is not visible did not render; it is not a duplicate.
    monkeypatch.setattr(smoke_checks, "PAGE_TIMEOUT_MS", 1_000)
    _serve(pw_page, _settings(SCROLLS, tail="<div class='canvas' style='display:none'></div>"))
    problems = _check(pw_page, Landmark("css", ".canvas"))
    assert len(problems) == 1, problems
    assert problems[0].startswith("css '.canvas' did not render: "), problems


def test_a_counted_heading_matches_with_its_count(pw_page):
    counted = _route("/inventory").landmark
    for heading in (
        "All Devices<span>(3)</span>",
        "All Devices <span style='margin-left:8px'>(0)</span>",
    ):
        _serve(pw_page, _layout(f"<div style='{SCROLLS}'><h2>{heading}</h2></div>"))
        assert _check(pw_page, counted) == [], heading


def test_a_counted_heading_must_match_its_whole_name_and_count(pw_page, monkeypatch):
    # "All Devices" alone is the heading while the list loads or after it
    # failed: the count is what proves the list answered.
    monkeypatch.setattr(smoke_checks, "PAGE_TIMEOUT_MS", 1_000)
    counted = _route("/inventory").landmark
    for heading in (
        "All Devices",
        "All Devices ()",
        "Not All Devices (3)",
        "All Devices (3) archived",
    ):
        _serve(pw_page, _layout(f"<div style='{SCROLLS}'><h2>{heading}</h2></div>"))
        problems = _check(pw_page, counted)
        assert len(problems) == 1 and "did not render" in problems[0], (heading, problems)


def test_a_redirect_away_fails_the_page(pw_page):
    _serve(pw_page, _with_script("history.replaceState(null, '', '/topology')"))
    problems = _check(pw_page)
    assert problems == [f"the browser ended at {ORIGIN}/topology, not at the page it opened"]


def test_every_further_landmark_must_render_and_a_failed_one_skips_the_scroll_check(
    pw_page, monkeypatch
):
    monkeypatch.setattr(smoke_checks, "PAGE_TIMEOUT_MS", 1_000)
    page_html = _settings(SCROLLS, tail="<h3>smoke-1303-device-ab12</h3><button>Save</button>")
    _serve(pw_page, page_html)
    assert _check(pw_page, also=(Landmark("heading", "smoke-1303-device-ab12"),)) == []
    problems = _check(pw_page, also=(Landmark("heading", "smoke-1303-device-cd34"),))
    assert len(problems) == 1, problems
    assert problems[0].startswith("heading 'smoke-1303-device-cd34' did not render: "), problems
    # The #1260 shape with a missing further landmark reports the landmark
    # alone: the last-control check runs only on a page that rendered.
    _serve(pw_page, _settings(NO_SCROLL))
    problems = _check(pw_page, also=(Landmark("heading", "smoke-1303-device-cd34"),))
    assert len(problems) == 1 and "did not render" in problems[0], problems


def test_a_landmark_value_must_be_the_fields_value(pw_page, monkeypatch):
    monkeypatch.setattr(smoke_checks, "PAGE_TIMEOUT_MS", 1_000)
    field = "<label for='group-name'>Name</label><input id='group-name' value='{}'>"
    name = Landmark("textbox", "Name", value="smoke-1303-group-ab12")
    _serve(pw_page, _settings(SCROLLS, tail=field.format("smoke-1303-group-ab12")))
    assert _check(pw_page, also=(name,)) == []
    for shown in ("", "smoke-1303-group-ab1", "smoke-1303-group-ab123"):
        _serve(pw_page, _settings(SCROLLS, tail=field.format(shown)))
        problems = _check(pw_page, also=(name,))
        assert len(problems) == 1, (shown, problems)
        assert problems[0].startswith("textbox 'Name' did not show 'smoke-1303-group-ab12': "), (
            shown,
            problems,
        )


def test_a_text_landmark_matches_the_whole_text_only(pw_page, monkeypatch):
    monkeypatch.setattr(smoke_checks, "PAGE_TIMEOUT_MS", 1_000)
    topology = Landmark("text", "smoke-1303-topology-ab12")
    _serve(pw_page, _settings(SCROLLS, tail="<span>smoke-1303-topology-ab12</span>"))
    assert _check(pw_page, also=(topology,)) == []
    _serve(pw_page, _settings(SCROLLS, tail="<span>smoke-1303-topology-ab12-copy</span>"))
    problems = _check(pw_page, also=(topology,))
    assert len(problems) == 1 and problems[0].startswith(
        "text 'smoke-1303-topology-ab12' did not render: "
    ), problems


def _route(path: str):
    (route,) = [r for r in ROUTES if r.route == path]
    return route


GROUP_VALUES = {
    "group_id": "1f0c",
    "group_name": "smoke-1303-group-ab12",
    "device_group_id": "2e1d",
    "device_group_name": "smoke-1303-device-group-ab12",
}


@pytest.mark.parametrize(
    ("path", "heading", "name_key"),
    [
        ("/admin/groups/:id", "Edit User Group", "group_name"),
        ("/admin/device-groups/:id", "Edit Device Group", "device_group_name"),
    ],
)
def test_a_group_page_error_state_with_the_same_heading_fails(
    pw_page, monkeypatch, path, heading, name_key
):
    """The table's own group entries: GroupDetailPage and DeviceGroupDetailPage
    keep the edit heading in their load-error state, so only the loaded name
    tells the two apart."""
    monkeypatch.setattr(smoke_checks, "PAGE_TIMEOUT_MS", 1_000)
    target, landmark, also = _route(path).resolve(GROUP_VALUES)
    assert target.endswith(GROUP_VALUES[name_key.replace("_name", "_id")]), target
    loaded = (
        f"<div style='{SCROLLS}'><h2>{heading}</h2><label for='n'>Name</label>"
        f"<input id='n' value='{GROUP_VALUES[name_key]}'><button>Save</button></div>"
    )
    errored = (
        f"<div style='{SCROLLS}'><button>Back</button><h2>{heading}</h2>"
        "<p role='alert'>Could not load this group.</p><button>Retry</button></div>"
    )
    url = f"{ORIGIN}{target}"
    _serve(pw_page, _layout(loaded))
    assert check_page(pw_page, url, landmark, in_layout=True, also=also) == []
    _serve(pw_page, _layout(errored))
    problems = check_page(pw_page, url, landmark, in_layout=True, also=also)
    assert problems and all("textbox 'Name' did not render" in p for p in problems), problems
