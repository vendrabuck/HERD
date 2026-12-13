"""Unit tests for the pure parts of `scripts/manual_shots.py` (the manual's real screenshots).

No browser and no stack: the figure spec parser and its refusals, word for word; the
clip and percent geometry; the generated `.shot-stage` block; the marker rewrite, its
idempotence, its line ends, and its refusals; the orphan-marker scan; the read-only
request rule, the route guard that applies it, and the failure of a figure whose page
tried a write; the not-visible refusal for a clip or pin, on fake locators; the account
lookup; and the wiring (lint lists, the Makefile targets, every committed spec parses
and names a manual page). These run in per-PR CI, so the guard is pinned there. The
browser half (signing in, running steps, measuring, the screenshot) is exercised
without a HERD stack by `tests/e2e/test_manual_shots_engine_playwright.py`, which runs
in the nightly and the gates, not per PR, and against a seeded stack by `make
manual-screenshots-check`.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "manual_shots.py"
MAKEFILE = REPO_ROOT / "Makefile"
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _load():
    spec = importlib.util.spec_from_file_location("manual_shots", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses look the module up in sys.modules while the class body runs.
    sys.modules["manual_shots"] = module
    spec.loader.exec_module(module)
    return module


ms = _load()

GOOD = """
alt = "A dialog."
user = "user2"
route = "/reservations"
clip = 'role=dialog'

[[steps]]
action = "click"
selector = "#open"

[[pins]]
n = 2
selector = "#b"
side = "r"
color = "blue"
arrow = true
pad = 4

[[pins]]
n = 1
selector = "#a"
"""


def parse(text: str, figure_id: str = "user-reservations/detail-modal"):
    return ms.parse_spec(figure_id, text)


def refused(text: str, figure_id: str = "user-reservations/detail-modal") -> str:
    with pytest.raises(ms.SpecError) as info:
        parse(text, figure_id)
    return str(info.value)


# --- spec parsing ------------------------------------------------------------------------


def test_a_good_spec_parses_with_its_defaults_and_sorted_pins():
    spec = parse(GOOD)
    assert spec.id == "user-reservations/detail-modal"
    assert (spec.page, spec.name) == ("user-reservations", "detail-modal")
    assert spec.image == "assets/shots/user-reservations/detail-modal.png"
    assert spec.viewport == (1280, 1000)
    assert spec.margin == (24, 24, 24, 24)
    assert (spec.scale, spec.locale, spec.timezone, spec.css) == (
        2,
        "en-US",
        "America/Los_Angeles",
        "",
    )
    assert [p.n for p in spec.pins] == [1, 2]
    assert spec.pins[0] == ms.Pin(n=1, selector="#a")
    assert spec.pins[1] == ms.Pin(n=2, selector="#b", side="r", color="blue", arrow=True, pad=4)
    assert spec.steps == (ms.Step(action="click", selector="#open"),)


def test_margin_takes_one_number_or_four():
    assert parse(GOOD + "\n").margin == (24, 24, 24, 24)
    four = GOOD.replace("clip = ", "margin = [1, 2, 3, 4]\nclip = ")
    assert parse(four).margin == (1, 2, 3, 4)
    one = GOOD.replace("clip = ", "margin = 9\nclip = ")
    assert parse(one).margin == (9, 9, 9, 9)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            ('alt = "A dialog."\n', ""),
            'user-reservations/detail-modal: missing required key "alt"',
        ),
        (
            ('alt = "A dialog."', 'alt = "  "'),
            'user-reservations/detail-modal: "alt" must be a non-empty string',
        ),
        (
            ('alt = "A dialog."', 'alt = "A dialog."\ncolour = "red"'),
            'user-reservations/detail-modal: unknown key "colour"; known keys: alt, clip, '
            "css, locale, margin, pins, route, scale, steps, timezone, user, viewport",
        ),
        (
            ('route = "/reservations"', 'route = "reservations"'),
            'user-reservations/detail-modal: "route" must be a path that starts with /',
        ),
        (
            ('user = "user2"', 'user = "user1001"'),
            "user-reservations/detail-modal: user 'user1001' is not a seeded account; use "
            "superadmin, admin1 to admin50, or user1 to user1000",
        ),
        (
            ('user = "user2"', 'user = "jordan"'),
            "user-reservations/detail-modal: user 'jordan' is not a seeded account; use "
            "superadmin, admin1 to admin50, or user1 to user1000",
        ),
        (
            ('user = "user2"', 'user = "user02"'),
            "user-reservations/detail-modal: user 'user02' is not a seeded account; use "
            "superadmin, admin1 to admin50, or user1 to user1000",
        ),
        (
            ("clip = ", "viewport = [1280]\nclip = "),
            'user-reservations/detail-modal: "viewport" must be [width, height], each 200 to 4000',
        ),
        (
            ("clip = ", "viewport = [1280, 100]\nclip = "),
            'user-reservations/detail-modal: "viewport" must be [width, height], each 200 to 4000',
        ),
        (
            ("clip = ", "margin = [1, 2]\nclip = "),
            'user-reservations/detail-modal: "margin" must be a number or [top, right, '
            "bottom, left], each 0 to 400",
        ),
        (
            ("clip = ", "scale = 1.5\nclip = "),
            'user-reservations/detail-modal: "scale" must be 1, 2, or 3',
        ),
        (
            ("clip = ", "scale = true\nclip = "),
            'user-reservations/detail-modal: "scale" must be 1, 2, or 3',
        ),
        (
            ('action = "click"', 'action = "submit"'),
            "user-reservations/detail-modal: step 1: unknown action 'submit'; known "
            "actions: click, expect, goto, hover, press",
        ),
        (
            ('selector = "#open"', 'route = "/x"'),
            'user-reservations/detail-modal: step 1 (click): needs "selector"',
        ),
        (
            ('selector = "#open"', 'selector = "#open"\nkey = "Enter"'),
            'user-reservations/detail-modal: step 1 (click): "key" does not apply to click',
        ),
        (
            ('selector = "#open"', 'selector = "#open"\nmax = 3'),
            'user-reservations/detail-modal: step 1 (click): "max" needs "until"',
        ),
        (
            ('selector = "#open"', 'selector = "#open"\nuntil = "#row"\nmax = 0'),
            'user-reservations/detail-modal: step 1 (click): "max" must be a whole number '
            "from 1 to 100",
        ),
        (
            ('side = "r"', 'side = "top"'),
            "user-reservations/detail-modal: pin 2: side 'top' is not one of tl, tr, bl, "
            "br, t, b, l, r",
        ),
        (
            ('color = "blue"', 'color = "green"'),
            "user-reservations/detail-modal: pin 2: color 'green' is not one of red, blue",
        ),
        (
            ("arrow = true", 'arrow = "yes"'),
            'user-reservations/detail-modal: pin 2: "arrow" must be true or false',
        ),
        (
            ("pad = 4", "pad = 41"),
            'user-reservations/detail-modal: pin 2: "pad" must be a whole number from 0 to 40',
        ),
        (
            ("n = 2", "n = 0"),
            'user-reservations/detail-modal: pin entry 1: "n" must be a whole number from 1 up',
        ),
        (
            ("n = 2", "n = 1"),
            "user-reservations/detail-modal: pin number 1 appears twice",
        ),
        (
            ('selector = "#a"', 'shape = "ellipse"'),
            'user-reservations/detail-modal: pin 1: unknown key "shape"; known keys: arrow, '
            "color, ellipse, n, noring, pad, selector, side",
        ),
    ],
)
def test_a_bad_spec_is_refused_with_its_message(change, message):
    old, new = change
    assert old in GOOD
    assert refused(GOOD.replace(old, new, 1)) == message


def test_a_spec_without_pins_is_refused():
    text = GOOD[: GOOD.index("[[pins]]")]
    assert refused(text) == "user-reservations/detail-modal: a figure needs at least one pin"


def test_a_spec_that_is_not_toml_is_refused():
    assert refused('alt = "unterminated').startswith(
        "user-reservations/detail-modal: not valid TOML: "
    )


@pytest.mark.parametrize("figure_id", ["Detail/modal", "user_reservations/x", "page", "a/b/c"])
def test_a_figure_id_must_be_two_slugs(figure_id):
    assert refused(GOOD, figure_id) == (
        f"{figure_id}: figure id {figure_id!r} must be <page>/<figure> in lower-case words "
        "joined by -"
    )


def test_superadmin_and_the_last_seeded_accounts_are_accepted():
    for user in ("superadmin", "admin1", "admin50", "user1", "user1000"):
        assert parse(GOOD.replace('"user2"', f'"{user}"')).user == user
    assert "admin51" in refused(GOOD.replace('"user2"', '"admin51"'))


def test_load_specs_reads_page_and_figure_from_the_path(tmp_path):
    (tmp_path / "quickstart").mkdir()
    (tmp_path / "quickstart" / "login.toml").write_text(GOOD)
    specs = ms.load_specs(tmp_path)
    assert [s.id for s in specs] == ["quickstart/login"]
    assert specs[0].path == tmp_path / "quickstart" / "login.toml"


def test_load_specs_refuses_a_spec_at_the_wrong_depth(tmp_path):
    (tmp_path / "loose.toml").write_text(GOOD)
    with pytest.raises(ms.SpecError) as info:
        ms.load_specs(tmp_path)
    assert str(info.value) == (
        f"{tmp_path / 'loose.toml'}: a spec must sit at <page>/<figure>.toml under {tmp_path}"
    )


def test_load_specs_names_the_file_of_a_bad_spec(tmp_path):
    (tmp_path / "quickstart").mkdir()
    bad = tmp_path / "quickstart" / "login.toml"
    bad.write_text(GOOD.replace('side = "r"', 'side = "x"'))
    with pytest.raises(ms.SpecError) as info:
        ms.load_specs(tmp_path)
    assert str(info.value).startswith(f"{bad}: pin 2: side 'x'")


# --- geometry ----------------------------------------------------------------------------


def test_clip_box_grows_the_element_by_the_margin_to_whole_pixels():
    clip = ms.clip_box(ms.Box(100.4, 50.6, 200.2, 99.1), (10, 20, 30, 40), (1000, 800))
    # left floor(100.4) - 40, top floor(50.6) - 10, right ceil(300.6) + 20, bottom
    # ceil(149.7) + 30.
    assert clip == ms.Box(60, 40, 321 - 60, 180 - 40)


@pytest.mark.parametrize(
    "element",
    [
        ms.Box(9.5, 100, 10, 10),
        ms.Box(100, 9.5, 10, 10),
        ms.Box(980.5, 100, 10, 10),
        ms.Box(100, 780.5, 10, 10),
    ],
)
def test_clip_box_refuses_a_clip_past_the_viewport(element):
    with pytest.raises(ms.ShotError) as info:
        ms.clip_box(element, (10, 10, 10, 10), (1000, 800))
    assert "runs past the 1000x800 viewport; enlarge the viewport or reduce the margin" in str(
        info.value
    )


def test_clip_box_takes_a_clip_that_touches_the_viewport_edges():
    assert ms.clip_box(ms.Box(10, 10, 980, 780), (10, 10, 10, 10), (1000, 800)) == ms.Box(
        0, 0, 1000, 800
    )


def test_pin_percent_is_relative_to_the_clip_to_two_decimals():
    clip = ms.Box(100, 200, 800, 400)
    assert ms.pin_percent(ms.Box(100, 200, 800, 400), clip) == (0.0, 0.0, 100.0, 100.0)
    assert ms.pin_percent(ms.Box(300, 300, 80, 40), clip) == (25.0, 25.0, 10.0, 10.0)
    assert ms.pin_percent(ms.Box(101, 201, 1, 3), clip) == (0.12, 0.25, 0.12, 0.75)


@pytest.mark.parametrize(
    ("pin", "message"),
    [
        (ms.Box(99, 300, 10, 10), "the element lies outside the clip"),
        (ms.Box(300, 199, 10, 10), "the element lies outside the clip"),
        (ms.Box(895, 300, 10, 10), "the element lies outside the clip"),
        (ms.Box(300, 595, 10, 10), "the element lies outside the clip"),
        (ms.Box(300, 300, 0, 10), "the element has no area (is it hidden?)"),
        (ms.Box(300, 300, 10, 0), "the element has no area (is it hidden?)"),
    ],
)
def test_pin_percent_refuses_a_pin_off_the_image(pin, message):
    with pytest.raises(ms.ShotError) as info:
        ms.pin_percent(pin, ms.Box(100, 200, 800, 400))
    assert str(info.value) == message


# --- the block ---------------------------------------------------------------------------


def test_render_block_is_an_image_and_one_box_per_pin():
    spec = parse(GOOD.replace('"A dialog."', '"A <dialog> & \\"its\\" pins."'))
    block = ms.render_block(
        spec,
        (896, 794),
        {1: ms.Box(9.93, 14.36, 7.46, 4.0), 2: ms.Box(0.0, 50.0, 100.0, 3.27)},
    )
    assert block == (
        '<div class="shot-stage shot-real">\n'
        '  <img src="assets/shots/user-reservations/detail-modal.png" width="896" '
        'height="794" alt="A &lt;dialog&gt; &amp; &quot;its&quot; pins." loading="lazy" '
        'decoding="async" />\n'
        '  <span class="shot-pin" style="left:9.93%;top:14.36%;width:7.46%;height:4%" '
        'data-anno="1" data-anno-pin="tr" aria-hidden="true"></span>\n'
        '  <span class="shot-pin" style="left:0%;top:50%;width:100%;height:3.27%" '
        'data-anno="2" data-anno-pin="r" data-anno-color="blue" data-anno-pad="4" '
        'data-anno-arrow aria-hidden="true"></span>\n'
        "</div>"
    )


def test_render_block_writes_every_annotate_option():
    text = GOOD.replace("arrow = true", "arrow = true\nnoring = true\nellipse = true")
    block = ms.render_block(parse(text), (10, 10), {1: ms.Box(1, 1, 1, 1), 2: ms.Box(1, 1, 1, 1)})
    assert (
        'data-anno="2" data-anno-pin="r" data-anno-color="blue" data-anno-shape="ellipse" '
        'data-anno-pad="4" data-anno-arrow data-anno-noring aria-hidden="true"'
    ) in block


# --- the marker rewrite ------------------------------------------------------------------

FIG = "user-reservations/detail-modal"
START, END = ms.markers(FIG)
PAGE = (
    '<figure class="shot">\n'
    '  <div class="shot-frame">\n'
    f"    {START}\n"
    "    <p>old mock</p>\n"
    f"      {END}\n"
    "  </div>\n"
    '  <p class="shotcap">Caption.</p>\n'
    "</figure>\n"
)
BLOCK = '<div class="shot-stage shot-real">\n\n  <img />\n</div>'


def test_replace_block_rewrites_only_between_the_markers_at_the_start_indent():
    out = ms.replace_block(PAGE, FIG, BLOCK, "page.html")
    assert out == (
        '<figure class="shot">\n'
        '  <div class="shot-frame">\n'
        f"    {START}\n"
        '    <div class="shot-stage shot-real">\n'
        "\n"
        "      <img />\n"
        "    </div>\n"
        f"    {END}\n"
        "  </div>\n"
        '  <p class="shotcap">Caption.</p>\n'
        "</figure>\n"
    )


def test_replace_block_is_idempotent():
    once = ms.replace_block(PAGE, FIG, BLOCK, "page.html")
    assert ms.replace_block(once, FIG, BLOCK, "page.html") == once


def test_replace_block_leaves_another_figures_block_alone():
    other_start, other_end = ms.markers("user-reservations/calendar")
    page = PAGE + f"{other_start}\nkeep me\n{other_end}\n"
    out = ms.replace_block(page, FIG, BLOCK, "page.html")
    assert out.endswith(f"{other_start}\nkeep me\n{other_end}\n")


def test_replace_block_with_markers_on_one_line_mid_text():
    page = f"<div>{START}{END}</div>"
    assert (
        ms.replace_block(page, FIG, "<b>x</b>", "p.html") == f"<div>{START}\n<b>x</b>\n{END}</div>"
    )


@pytest.mark.parametrize(
    ("page", "message"),
    [
        (
            PAGE.replace(START, ""),
            f"{FIG}: page.html has no start marker {START}; put the start and end markers "
            "inside the figure's shot-frame",
        ),
        (
            PAGE.replace(END, ""),
            f"{FIG}: page.html has no end marker {END}; put the start and end markers inside "
            "the figure's shot-frame",
        ),
        (
            PAGE + START,
            f"{FIG}: page.html has the start marker {START} 2 times; keep exactly one",
        ),
        (
            PAGE + END + END,
            f"{FIG}: page.html has the end marker {END} 3 times; keep exactly one",
        ),
        (
            f"{END}\n{START}\n",
            f"{FIG}: page.html has the end marker before the start marker",
        ),
        (
            PAGE.replace(START, f"<!-- shot:{FIG}:start-->"),
            f"{FIG}: page.html has no start marker {START}; put the start and end markers "
            "inside the figure's shot-frame",
        ),
    ],
)
def test_replace_block_refuses_bad_markers(page, message):
    with pytest.raises(ms.ShotError) as info:
        ms.replace_block(page, FIG, BLOCK, "page.html")
    assert str(info.value) == message


def test_replace_block_refuses_another_figures_marker_between_the_markers():
    other_start, other_end = ms.markers("user-reservations/calendar")
    for inner in (f"{other_start}\nkeep me\n{other_end}", other_start, other_end):
        page = PAGE.replace("<p>old mock</p>", inner)
        with pytest.raises(ms.ShotError) as info:
            ms.replace_block(page, FIG, BLOCK, "page.html")
        assert str(info.value) == (
            f"{FIG}: page.html has a marker of user-reservations/calendar between the start "
            f"and end markers of {FIG}; give each figure its own block, outside the other's"
        )


def test_replace_block_keeps_crlf_line_ends():
    page = PAGE.replace("\n", "\r\n")
    out = ms.replace_block(page, FIG, BLOCK, "page.html")
    assert out == ms.replace_block(PAGE, FIG, BLOCK, "page.html").replace("\n", "\r\n")
    assert "\n" not in out.replace("\r\n", "")


def test_replace_block_keeps_the_spaces_after_the_start_marker():
    page = PAGE.replace(f"{START}\n", f"{START}  \n")
    out = ms.replace_block(page, FIG, BLOCK, "page.html")
    assert f"    {START}  \n    <div" in out
    assert ms.replace_block(out, FIG, BLOCK, "page.html") == out


def test_a_crlf_page_round_trips_through_read_and_write(tmp_path):
    path = tmp_path / "page.html"
    path.write_bytes(PAGE.replace("\n", "\r\n").encode())
    text = ms.read_page(path)
    assert text == PAGE.replace("\n", "\r\n")
    ms.write_page(path, ms.replace_block(text, FIG, BLOCK, "page.html"))
    written = path.read_bytes()
    assert written.count(b"\r\n") == written.count(b"\n") > 0
    # An LF page stays LF.
    path.write_bytes(PAGE.encode())
    ms.write_page(path, ms.replace_block(ms.read_page(path), FIG, BLOCK, "page.html"))
    assert b"\r" not in path.read_bytes()


def test_orphan_markers_names_a_marker_with_no_spec(tmp_path):
    (tmp_path / "a.html").write_text(PAGE)
    other = ms.markers("a/b")
    (tmp_path / "b.html").write_text(f"{other[0]}{other[1]}")
    assert ms.orphan_markers(tmp_path, {FIG}) == [
        "a/b: b.html has a shot marker but no spec scripts/manual_shot_specs/a/b.toml exists"
    ]
    assert ms.orphan_markers(tmp_path, {FIG, "a/b"}) == []


def test_the_real_manual_has_no_orphan_markers():
    ids = {s.id for s in ms.load_specs(ms.SPEC_DIR)}
    assert ms.orphan_markers(ms.MANUAL_DIR, ids) == []


# --- requests and accounts ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "url", "allowed"),
    [
        ("GET", "https://h/api/reservations/?all=true", True),
        ("get", "https://h/anything", True),
        ("HEAD", "https://h/x", True),
        ("OPTIONS", "https://h/api/x", True),
        ("POST", "https://h/api/auth/login", True),
        ("POST", "https://h/api/auth/refresh?x=1", True),
        ("POST", "https://h/api/auth/refresh/", True),
        ("POST", "https://h/api/auth/logout", False),
        ("POST", "https://h/api/reservations/", False),
        ("PUT", "https://h/api/auth/login", False),
        ("PATCH", "https://h/api/user-profile/preferences", False),
        ("DELETE", "https://h/api/reservations/1", False),
        ("POST", "https://h/api/auth/login-options", False),
        ("POST", "https://h/api/x?next=/api/auth/login", False),
        ("POST", "https://h:443/api/auth/login", True),
        ("POST", "HTTPS://H/api/auth/login", True),
        # Another origin, or the allowed path as a suffix of another path, is refused.
        ("POST", "https://evil.example/api/auth/login", False),
        ("POST", "https://h/api/inventory/api/auth/login", False),
        ("POST", "http://h/api/auth/login", False),
        ("POST", "https://h:8443/api/auth/login", False),
        ("POST", "https://h.evil.example/api/auth/login", False),
        ("POST", "https://h/x/api/auth/refresh", False),
        ("GET", "https://elsewhere.example/font.woff2", True),
    ],
)
def test_only_reads_the_sign_in_and_the_refresh_are_allowed(method, url, allowed):
    assert ms.is_allowed_request(method, url, "https://h") is allowed


def test_the_allowed_writes_sit_under_the_base_url_s_path():
    base = "https://h/herd/"
    assert ms.is_allowed_request("POST", "https://h/herd/api/auth/login", base)
    assert not ms.is_allowed_request("POST", "https://h/api/auth/login", base)


class _FakeRequest:
    def __init__(self, method: str, url: str) -> None:
        self.method = method
        self.url = url


class _FakeRoute:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def continue_(self) -> None:
        self.calls.append("continue")

    def abort(self) -> None:
        self.calls.append("abort")


def _guarded(method: str, url: str, base: str = "https://h") -> tuple[list[str], list[str]]:
    blocked: list[str] = []
    route = _FakeRoute()
    ms.make_guard(blocked, base)(route, _FakeRequest(method, url))
    return route.calls, blocked


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("GET", "https://h/api/reservations/?all=true"),
        ("HEAD", "https://h/x"),
        ("OPTIONS", "https://h/api/x"),
        ("POST", "https://h/api/auth/login"),
        ("POST", "https://h/api/auth/refresh"),
    ],
)
def test_the_guard_lets_reads_the_sign_in_and_the_refresh_through(method, url):
    assert _guarded(method, url) == (["continue"], [])


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_the_guard_aborts_and_records_a_write_to_an_api_path(method):
    calls, blocked = _guarded(method, "https://h/api/reservations/1?force=1")
    assert (calls, blocked) == (["abort"], [f"{method} https://h/api/reservations/1"])


@pytest.mark.parametrize(
    "url", ["https://evil.example/api/auth/login", "https://h/api/inventory/api/auth/login"]
)
def test_the_guard_aborts_a_sign_in_lookalike(url):
    assert _guarded("POST", url) == (["abort"], [f"POST {url}"])


def test_a_figure_with_a_blocked_request_fails_naming_it():
    ms.refuse_writes([])
    with pytest.raises(ms.ShotError) as info:
        ms.refuse_writes(["PUT https://h/api/thing", "DELETE https://h/api/x"])
    assert str(info.value) == (
        "the page tried to write (PUT https://h/api/thing, DELETE https://h/api/x); a capture "
        "is read-only, so a step must not save, and the request was blocked"
    )


class _FakeLocator:
    """A Playwright locator for one element: attached, and visible or not."""

    def __init__(self, visible: bool, box: dict | None) -> None:
        self.visible = visible
        self.box = box
        self.first = self

    def wait_for(self, state: str, timeout: int) -> None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        if state == "visible" and not self.visible:
            raise PlaywrightTimeout("Timeout exceeded")

    def count(self) -> int:
        return 1

    def bounding_box(self):
        return self.box


class _FakeScope:
    def __init__(self, locator: _FakeLocator) -> None:
        self.locator = lambda selector: locator


def test_a_hidden_pin_or_clip_is_refused_as_not_visible():
    runner = ms._Run(None, "https://h", check=True)
    hidden = _FakeLocator(visible=False, box=None)
    with pytest.raises(ms.ShotError) as info:
        runner._one(_FakeScope(hidden), "#gone", "pin 3", visible=True)
    assert str(info.value) == "pin 3 (#gone): the element is not visible"
    # A wait for attachment alone accepts it; measuring it is refused the same way.
    found = runner._one(_FakeScope(hidden), "#gone", "pin 3")
    with pytest.raises(ms.ShotError) as info:
        runner._box(found, "clip", "role=dialog")
    assert str(info.value) == "clip (role=dialog): the element is not visible"
    shown = _FakeLocator(visible=True, box={"x": 1, "y": 2, "width": 3, "height": 4})
    located = runner._one(_FakeScope(shown), "#a", "pin 1", visible=True)
    assert runner._box(located, "pin 1", "#a") == ms.Box(1, 2, 3, 4)


def test_credentials_of_a_seeded_account_come_from_the_catalog():
    email, password = ms.credentials("user2")
    assert email == "user2@herd.dev"
    assert password == "user2user2xx"


def test_credentials_of_the_superadmin_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("SUPERADMIN_EMAIL", "root@example.com")
    monkeypatch.setenv("SUPERADMIN_PASSWORD", "pw")
    assert ms.credentials("superadmin") == ("root@example.com", "pw")


def test_missing_superadmin_credentials_are_refused_without_a_value(monkeypatch):
    monkeypatch.delenv("SUPERADMIN_EMAIL", raising=False)
    monkeypatch.delenv("SUPERADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(ms, "_dotenv", lambda name: None)
    with pytest.raises(ms.ShotError) as info:
        ms.credentials("superadmin")
    assert str(info.value) == (
        "superadmin: SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD are not set in the environment "
        "or the repo-root .env"
    )


def test_main_refuses_to_run_without_a_stack_address(monkeypatch, capsys):
    monkeypatch.delenv("E2E_HOST_BASE_URL", raising=False)
    assert ms.main([]) == 2
    assert "no stack address; run `make manual-screenshots`" in capsys.readouterr().err


# --- wiring ------------------------------------------------------------------------------


def test_every_committed_spec_parses_and_names_a_manual_page():
    specs = ms.load_specs(ms.SPEC_DIR)
    assert specs, "no figure spec under scripts/manual_shot_specs/"
    for spec in specs:
        assert (ms.MANUAL_DIR / f"{spec.page}.html").is_file(), spec.id


def test_the_script_is_linted_locally_and_in_ci():
    root_py = next(
        line for line in MAKEFILE.read_text().splitlines() if line.startswith("ROOT_PY :=")
    )
    assert "scripts/manual_shots.py" in root_py.split()
    ruff_steps = [line for line in CI.read_text().splitlines() if "uv run ruff" in line]
    assert len(ruff_steps) == 2
    assert all("scripts/manual_shots.py" in line.split() for line in ruff_steps)


def test_the_make_targets_run_the_script_in_both_modes():
    lines = MAKEFILE.read_text().splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith(".PHONY:"))
    phony = []
    while True:
        phony += lines[at].removeprefix(".PHONY:").rstrip("\\").split()
        if not lines[at].endswith("\\"):
            break
        at += 1
    for target, flag in (("manual-screenshots", ""), ("manual-screenshots-check", " --check")):
        assert target in phony
        at = next(i for i, line in enumerate(lines) if line.startswith(f"{target}:"))
        assert lines[at + 1] == (
            f"\tuv run python scripts/manual_shots.py{flag} $(MANUAL_SHOTS_ARGS)"
        )
