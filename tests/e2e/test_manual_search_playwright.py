"""Playwright e2e tests for the published manual's search (issue #1298).

The manual (`docs/manual/`) is static HTML, so these tests need no HERD stack and no
login: a module fixture serves `docs/manual/` from a ThreadingHTTPServer it starts itself
on a free port bound to 127.0.0.1, and one test opens the pages from `file://`, where the
index must still load (manual.js adds it as a script element, not a fetch). They use the
shared `pw_page`/`pw_contexts` fixtures from conftest.py for the browser and the failure
artifacts. The conftest's session-scoped autouse `_ensure_config_seeded` (which GETs
`/api/config/status` at `E2E_HOST_BASE_URL` and may PUT settings) is overridden in this
module by a fixture of the same name that does nothing, so a run of this file alone
sends nothing to any stack. In a run that also collects other e2e modules, the
conftest's fixture still runs once for them, as it always has.

What they prove in a real Chromium: every page shows the search box and loads no index
until the box is used; typing a query lists results and a click lands on the right page
and anchor, below the sticky header; a query typed before the index arrives is answered
when it does, and a failed load says so; the keyboard-only path (`/`, arrows, Enter,
Escape); the visible no-results state; release pages labeled and ranked after current
pages, in the same order the pure function returns; markup-looking text in the index
renders inert (served through a fixture index with `page.route`); the header at every
width from 721 to 1100 px on three page kinds (no nav link outside the bar, no
horizontal scroll); and the phone breakpoint, where the search sits beside the nav
toggle. For issue #1361: a result whose match sits only inside a closed Troubleshooting
accordion opens that accordion, and no other, with the matched text visible below the
header, when followed from another page, from the same page, from the URL the page
already has, by a reload, by a pasted link in a fresh context, from `file://`, after
back and forward, and in a window short enough that the match needs scrolling, both on
arrival from another document and when the result differs from the page's URL only in
the hash; a match in an entry's title (its `<summary>`, "422") opens that entry so its
answer shows; after a result, the sidebar's in-page links land on their headings and
open nothing; a result opened in another tab with Ctrl changes nothing on the page; and
the `/` shortcut works through AltGr (Ctrl plus Alt, or `getModifierState("AltGraph")`)
but not through Ctrl, Alt, or Meta alone, and never while an input, a textarea, a
select, or a contenteditable element has focus.

The pure matching and ranking function is tested directly in
`frontend/src/test/manual/manualSearch.test.ts`; the index generator and its drift guard
in `tests/unit/test_manual_search_index.py`. Nothing here writes to a file or a service:
the only server is the module's own, and it only reads `docs/manual/`.
"""

import functools
import http.server
import json
import re
import threading
from pathlib import Path

import pytest
from playwright.sync_api import expect

MANUAL_DIR = Path(__file__).resolve().parents[2] / "docs" / "manual"
PAGES = sorted(p.name for p in MANUAL_DIR.glob("*.html"))
INDEX_ROUTE = "**/assets/search-index.js"


@pytest.fixture(scope="session", autouse=True)
def _ensure_config_seeded():
    """Shadow tests/e2e/conftest.py's fixture of this name for this module only.

    That fixture seeds a running stack's config service; these tests use no stack, so
    for them it does nothing. pytest resolves a fixture name from the requesting test's
    module first, so the conftest's version never runs for a test in this file.
    """
    yield


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - the base class's signature
        pass


@pytest.fixture(scope="module")
def manual_url():
    handler = functools.partial(_QuietHandler, directory=str(MANUAL_DIR))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _errors(page) -> list[str]:
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    return errors


def _search(page):
    return page.locator("#msearch-input")


def _options(page):
    return page.locator("#msearch-results [role='option']")


def test_every_page_shows_the_search_box_and_loads_the_index_only_on_use(pw_page, manual_url):
    assert len(PAGES) >= 20
    errors = _errors(pw_page)
    requested: list[str] = []
    pw_page.on("request", lambda r: requested.append(r.url))
    for name in PAGES:
        requested.clear()
        pw_page.goto(f"{manual_url}/{name}")
        expect(pw_page.locator("header.manualbar #msearch-input")).to_be_visible()
        assert pw_page.evaluate("typeof window.HERD_MANUAL_SEARCH_INDEX") == "undefined", name
        assert not [u for u in requested if u.endswith("/assets/search-index.js")], name
        _search(pw_page).focus()
        pw_page.wait_for_function("() => window.HERD_MANUAL_SEARCH_INDEX !== undefined")
        sections = pw_page.evaluate("window.HERD_MANUAL_SEARCH_INDEX.sections.length")
        assert sections > len(PAGES), name
        assert [u for u in requested if u.endswith("/assets/search-index.js")] == [
            f"{manual_url}/assets/search-index.js"
        ], name
    assert errors == []


def test_a_query_typed_before_the_index_arrives_is_answered_when_it_does(pw_page, manual_url):
    held = []
    pw_page.route(INDEX_ROUTE, lambda route: held.append(route))
    pw_page.goto(f"{manual_url}/user-ai.html")
    _search(pw_page).fill("dry run")
    expect(pw_page.locator(".msearch-count")).to_have_text("Loading the search index\u2026")
    expect(pw_page.locator("#msearch-status")).to_have_text("Loading the search index\u2026")
    expect(_options(pw_page)).to_have_count(0)
    for _ in range(100):
        if held:
            break
        pw_page.wait_for_timeout(50)
    assert len(held) == 1
    held[0].continue_()
    expect(_options(pw_page).first).to_have_attribute("href", "glossary.html?q=dry%20run#dry-run")
    expect(pw_page.locator(".msearch-count")).not_to_have_text("Loading the search index\u2026")


def test_a_failed_index_load_says_so(pw_page, manual_url):
    pw_page.route(INDEX_ROUTE, lambda route: route.abort())
    pw_page.goto(f"{manual_url}/index.html")
    _search(pw_page).fill("fork")
    expect(pw_page.locator(".msearch-count")).to_have_text("The search index did not load.")
    expect(pw_page.locator("#msearch-status")).to_have_text("The search index did not load.")


def test_query_lists_results_and_a_click_lands_on_the_anchor(pw_page, manual_url):
    pw_page.goto(f"{manual_url}/user-ai.html")
    _search(pw_page).fill("dry run")
    first = _options(pw_page).first
    expect(first).to_be_visible()
    expect(first.locator(".msearch-page")).to_have_text("Glossary")
    expect(first.locator(".msearch-heading")).to_have_text("Dry run")
    expect(first.locator(".msearch-heading mark")).to_have_text(["Dry", "run"])
    assert first.get_attribute("href") == "glossary.html?q=dry%20run#dry-run"
    first.click()
    expect(pw_page).to_have_url(re.compile(r"/glossary\.html\?q=dry%20run#dry-run$"))
    target = pw_page.locator("#dry-run")
    expect(target).to_be_in_viewport()
    # Below the sticky 56 px header, not hidden under it.
    pw_page.wait_for_function(
        "() => { const r = document.getElementById('dry-run').getBoundingClientRect();"
        " return r.top >= 56 && r.top < window.innerHeight; }"
    )


def test_keyboard_only_path(pw_page, manual_url):
    pw_page.goto(f"{manual_url}/index.html")
    pw_page.locator("body").press("/")
    assert pw_page.evaluate("document.activeElement.id") == "msearch-input"
    search = _search(pw_page)
    focus_ring = search.evaluate("el => getComputedStyle(el).boxShadow")
    assert focus_ring != "none"
    pw_page.keyboard.type("device group")
    expect(search).to_have_value("device group")
    expect(search).to_have_attribute("aria-expanded", "true")
    expect(_options(pw_page).first).to_be_visible()

    pw_page.keyboard.press("ArrowDown")
    expect(search).to_have_attribute("aria-activedescendant", "msearch-opt-0")
    pw_page.keyboard.press("ArrowDown")
    expect(search).to_have_attribute("aria-activedescendant", "msearch-opt-1")
    expect(pw_page.locator("#msearch-opt-1")).to_have_attribute("aria-selected", "true")
    pw_page.keyboard.press("ArrowUp")
    expect(search).to_have_attribute("aria-activedescendant", "msearch-opt-0")

    pw_page.keyboard.press("Escape")
    expect(search).to_have_attribute("aria-expanded", "false")
    expect(pw_page.locator(".msearch-panel")).to_be_hidden()
    expect(search).to_have_value("device group")
    pw_page.keyboard.press("Escape")
    expect(search).to_have_value("")

    # "/" typed inside the search box is text, not the shortcut.
    pw_page.keyboard.type("eth1/1")
    expect(search).to_have_value("eth1/1")

    search.fill("")
    pw_page.keyboard.type("device group")
    pw_page.keyboard.press("ArrowDown")
    pw_page.keyboard.press("ArrowDown")
    href = pw_page.locator("#msearch-opt-1").get_attribute("href")
    assert href and "#" in href
    pw_page.keyboard.press("Enter")
    expect(pw_page).to_have_url(re.compile(re.escape(href) + "$"))
    anchor = href.split("#", 1)[1]
    expect(pw_page.locator(f"[id='{anchor}']")).to_be_in_viewport()


def test_no_results_state_is_visible(pw_page, manual_url):
    pw_page.goto(f"{manual_url}/glossary.html")
    _search(pw_page).fill("zzqqxxnothing")
    shown = pw_page.locator(".msearch-count")
    expect(shown).to_be_visible()
    expect(shown).to_have_text("No results for \u201czzqqxxnothing\u201d.")
    expect(pw_page.locator("#msearch-status")).to_have_text(
        "No results for \u201czzqqxxnothing\u201d."
    )
    expect(_options(pw_page)).to_have_count(0)


def test_release_pages_are_labeled_and_earlier_releases_rank_last(pw_page, manual_url):
    pw_page.goto(f"{manual_url}/index.html")
    query = "webhook"
    _search(pw_page).fill(query)
    expect(_options(pw_page).first).to_be_visible()
    expected = pw_page.evaluate(
        "q => HERDManualSearch.search(window.HERD_MANUAL_SEARCH_INDEX, q, 20).results"
        ".map(r => [r.href, r.kind])",
        query,
    )
    kinds = [kind for _, kind in expected]
    assert "earlier-release" in kinds and "page" in kinds, (
        f"pick another query: {query!r} no longer hits both kinds ({kinds})"
    )
    options = _options(pw_page)
    expect(options).to_have_count(len(expected))
    seen_earlier = False
    for i, (href, kind) in enumerate(expected):
        option = options.nth(i)
        assert option.get_attribute("href") == href
        tag = option.locator(".msearch-tag")
        if kind in ("release", "earlier-release"):
            expect(tag).to_have_text("Release notes")
        else:
            expect(tag).to_have_count(0)
        if kind == "earlier-release":
            seen_earlier = True
        else:
            assert not seen_earlier, f"{href} ({kind}) ranks below an earlier release page"


def _fixture_index() -> str:
    evil = "<img src=x onerror=\"window.__pwned='{}'\">"
    index = {
        "format": 1,
        "pages": [{"file": "glossary.html", "kind": "page", "title": "Fixture " + evil.format(1)}],
        "sections": [
            {
                "page": 0,
                "anchor": "fork",
                "heading": evil.format(2) + " onerror heading",
                "eyebrow": "",
                "text": "Body "
                + evil.format(3)
                + " and <script>window.__pwned='4'</script> onerror text.",
            }
        ],
    }
    return f"window.HERD_MANUAL_SEARCH_INDEX = {json.dumps(index)};\n"


def test_markup_in_index_text_renders_inert(pw_page, manual_url):
    errors = _errors(pw_page)
    pw_page.route(
        INDEX_ROUTE,
        lambda route: route.fulfill(body=_fixture_index(), content_type="text/javascript"),
    )
    pw_page.goto(f"{manual_url}/index.html")
    _search(pw_page).fill("onerror")
    option = _options(pw_page).first
    expect(option).to_be_visible()
    panel = pw_page.locator(".msearch-panel")
    expect(panel.locator("img, script")).to_have_count(0)
    expect(option.locator(".msearch-page")).to_have_text(
        "Fixture <img src=x onerror=\"window.__pwned='1'\">"
    )
    expect(option.locator(".msearch-snippet")).to_contain_text(
        "<img src=x onerror=\"window.__pwned='3'\">"
    )
    expect(option.locator("mark")).to_have_count(4)
    pw_page.wait_for_timeout(300)
    assert pw_page.evaluate("window.__pwned") is None
    assert errors == []


def test_search_works_from_file_urls(pw_page):
    pw_page.goto((MANUAL_DIR / "user-topology.html").as_uri())
    _search(pw_page).fill("fork")
    first = _options(pw_page).first
    expect(first).to_have_attribute("href", "glossary.html?q=fork#fork")
    first.click()
    expect(pw_page).to_have_url(re.compile(r"^file://.*/glossary\.html\?q=fork#fork$"))
    expect(pw_page.locator("#fork")).to_be_in_viewport()


def test_mobile_breakpoint_beside_the_nav_toggle(pw_contexts, manual_url):
    context = pw_contexts.new(viewport={"width": 375, "height": 740})
    page = context.new_page()
    page.goto(f"{manual_url}/user-ai.html")
    toggle = page.locator(".navtoggle")
    nav = page.locator(".manualbar nav")
    search = _search(page)
    expect(toggle).to_be_visible()
    expect(search).to_be_visible()
    expect(nav).to_be_hidden()
    toggle.click()
    expect(nav).to_be_visible()
    search.click()
    expect(nav).to_be_hidden()
    page.keyboard.type("fork")
    panel = page.locator(".msearch-panel")
    expect(panel).to_be_visible()
    box = panel.bounding_box()
    assert box is not None
    assert box["x"] >= 0 and box["x"] + box["width"] <= 375
    no_hscroll = "document.documentElement.scrollWidth <= window.innerWidth"
    assert page.evaluate(no_hscroll)
    _options(page).first.click()
    expect(page).to_have_url(re.compile(r"/glossary\.html\?q=fork#fork$"))


SWEEP_WIDTHS = [*range(721, 1101, 20), 980, 981, 1100]
HEADER_FIT = """() => {
  const bar = document.querySelector('.manualbar').getBoundingClientRect();
  const out = [];
  for (const el of document.querySelectorAll('.manualbar nav a, .manualbar .msearch')) {
    const r = el.getBoundingClientRect();
    if (!r.width && !r.height) continue;
    if (r.top < bar.top - 0.5 || r.bottom > bar.bottom + 0.5 || r.left < -0.5
        || r.right > window.innerWidth + 0.5) {
      out.push(`${el.textContent.trim() || el.className} at ${Math.round(r.left)},`
        + `${Math.round(r.top)} to ${Math.round(r.right)},${Math.round(r.bottom)}`);
    }
  }
  return {outside: out, hscroll: document.documentElement.scrollWidth > window.innerWidth,
          navShown: getComputedStyle(document.querySelector('.manualbar nav')).display !== 'none'};
}"""


@pytest.mark.parametrize("name", ["index.html", "user-ai.html", "release-0-7-0.html"])
def test_header_fits_its_bar_at_every_width(pw_page, manual_url, name):
    pw_page.goto(f"{manual_url}/{name}")
    problems = []
    for width in SWEEP_WIDTHS:
        pw_page.set_viewport_size({"width": width, "height": 800})
        fit = pw_page.evaluate(HEADER_FIT)
        if fit["outside"]:
            problems.append(f"{width}px: outside the header bar: {fit['outside']}")
        if fit["hscroll"]:
            problems.append(f"{width}px: the page scrolls horizontally")
        # The nav collapses behind the toggle at 980 px and below.
        if fit["navShown"] != (width > 980):
            problems.append(f"{width}px: nav shown is {fit['navShown']}")
    assert problems == [], "\n".join(problems)


# Issue #1361: a result whose match is inside a closed Troubleshooting accordion.
# "rmdir" appears in the manual only in the body of the Traefik entry under
# #admin, which the page ships closed.
ACCORDION_QUERY = "rmdir"
ACCORDION_HREF = "troubleshooting.html?q=rmdir#admin"
ACCORDION_TEXT = "sudo rmdir infra/traefik/traefik.yml"
OPEN_COUNT = "document.querySelectorAll('details[open]').length"
BELOW_HEADER = """text => {
  const el = [...document.querySelectorAll('code')].find(c => c.textContent === text);
  const r = el.getBoundingClientRect();
  const bar = document.querySelector('.manualbar').getBoundingClientRect();
  return r.top >= bar.bottom && r.bottom <= window.innerHeight;
}"""


def _matched(page):
    return page.locator("code", has_text=ACCORDION_TEXT)


def _shipped_open_count(page, base: str) -> int:
    """Open accordions on a plain load, after checking the match starts hidden."""
    page.goto(f"{base}/troubleshooting.html")
    expect(_matched(page)).to_have_count(1)
    expect(_matched(page)).to_be_hidden()
    return page.evaluate(OPEN_COUNT)


def _assert_revealed(page, shipped_open: int) -> None:
    expect(_matched(page)).to_be_visible()
    expect(_matched(page)).to_be_in_viewport()
    page.wait_for_function(BELOW_HEADER, arg=ACCORDION_TEXT)
    # Exactly the one accordion that holds the match was opened.
    assert page.evaluate(OPEN_COUNT) == shipped_open + 1


def _follow_accordion_result(page) -> None:
    _search(page).fill(ACCORDION_QUERY)
    first = _options(page).first
    expect(first).to_have_attribute("href", ACCORDION_HREF)
    expect(_options(page)).to_have_count(1)
    first.click()


def _close_matched_accordion(page) -> None:
    page.locator("details[open]", has=_matched(page)).locator("summary").click()
    expect(_matched(page)).to_be_hidden()


def test_a_result_inside_a_closed_accordion_opens_it_from_another_page(pw_page, manual_url):
    errors = _errors(pw_page)
    shipped_open = _shipped_open_count(pw_page, manual_url)
    pw_page.goto(f"{manual_url}/index.html")
    _follow_accordion_result(pw_page)
    expect(pw_page).to_have_url(f"{manual_url}/{ACCORDION_HREF}")
    _assert_revealed(pw_page, shipped_open)
    # Back returns to the page the search was made on (no extra history entry),
    # and forward shows the match again.
    pw_page.go_back()
    expect(pw_page).to_have_url(f"{manual_url}/index.html")
    pw_page.go_forward()
    expect(pw_page).to_have_url(f"{manual_url}/{ACCORDION_HREF}")
    _assert_revealed(pw_page, shipped_open)
    assert errors == []


def test_a_result_inside_a_closed_accordion_on_the_same_page_reload_and_pasted_link(
    pw_page, pw_contexts, manual_url
):
    errors = _errors(pw_page)
    shipped_open = _shipped_open_count(pw_page, manual_url)
    # Searching from the page itself: the link adds ?q=, so the page reloads.
    _follow_accordion_result(pw_page)
    expect(pw_page).to_have_url(f"{manual_url}/{ACCORDION_HREF}")
    _assert_revealed(pw_page, shipped_open)
    # The same result again, from the URL the page already has: no reload, no
    # hashchange, and the closed accordion still opens.
    _close_matched_accordion(pw_page)
    pw_page.evaluate("window.scrollTo(0, 0)")
    _follow_accordion_result(pw_page)
    _assert_revealed(pw_page, shipped_open)
    # A reload after closing it opens it again.
    _close_matched_accordion(pw_page)
    pw_page.reload()
    _assert_revealed(pw_page, shipped_open)
    # A pasted copy of the link, in a fresh browser context.
    pasted = pw_contexts.new().new_page()
    pasted.goto(f"{manual_url}/{ACCORDION_HREF}")
    _assert_revealed(pasted, shipped_open)
    assert errors == []


def test_a_result_inside_a_closed_accordion_opens_it_from_file_urls(pw_page):
    shipped_open = _shipped_open_count(pw_page, MANUAL_DIR.as_uri())
    pw_page.goto((MANUAL_DIR / "index.html").as_uri())
    _follow_accordion_result(pw_page)
    expect(pw_page).to_have_url(re.compile(r"^file://.*/troubleshooting\.html\?q=rmdir#admin$"))
    _assert_revealed(pw_page, shipped_open)


def test_an_accordion_match_below_the_fold_is_scrolled_into_view(pw_contexts, manual_url):
    # In a short window the browser's own scroll to #admin leaves the entry
    # below the fold; manual.js scrolls the match up below the header.
    page = pw_contexts.new(viewport={"width": 1100, "height": 360}).new_page()
    shipped_open = _shipped_open_count(page, manual_url)
    heading_top = "document.getElementById('admin').getBoundingClientRect().top"
    # On arrival from another document.
    page.goto(f"{manual_url}/{ACCORDION_HREF}")
    _assert_revealed(page, shipped_open)
    assert page.evaluate(heading_top) < 0, (
        "the match is near enough to #admin to need no scroll; shorten the window"
    )
    # Following a result within the same document: the page already has the
    # query, so the result differs only in the hash and nothing reloads. The
    # page is complete by then, so this pins that the scroll does not wait
    # for a load event that will not come. (The detour through index.html
    # makes the next goto load a fresh document.)
    page.goto(f"{manual_url}/index.html")
    page.goto(f"{manual_url}/troubleshooting.html?q={ACCORDION_QUERY}#login")
    page.wait_for_load_state("load")
    assert page.evaluate(OPEN_COUNT) == shipped_open
    expect(_matched(page)).to_be_hidden()
    _follow_accordion_result(page)
    expect(page).to_have_url(f"{manual_url}/{ACCORDION_HREF}")
    _assert_revealed(page, shipped_open)
    assert page.evaluate(heading_top) < 0


def test_a_match_in_an_entry_title_opens_that_entry(pw_page, manual_url):
    # "422" first appears in the title (the <summary>) of the Troubleshooting
    # entry "Driver upload fails with 422 or 409"; its answer is in the body.
    errors = _errors(pw_page)
    shipped_open = _shipped_open_count(pw_page, manual_url)
    answer = pw_page.locator(
        ".acc-body p", has_text="the package was refused and nothing was stored"
    )
    expect(answer).to_have_count(1)
    expect(answer).to_be_hidden()
    pw_page.goto(f"{manual_url}/index.html")
    _search(pw_page).fill("422")
    result = pw_page.locator("#msearch-results a[href='troubleshooting.html?q=422#admin']")
    expect(result).to_have_count(1)
    result.click()
    expect(pw_page).to_have_url(f"{manual_url}/troubleshooting.html?q=422#admin")
    expect(answer).to_be_visible()
    title = pw_page.locator("summary", has_text="Driver upload fails with 422 or 409")
    expect(title).to_be_in_viewport()
    assert pw_page.evaluate(OPEN_COUNT) == shipped_open + 1
    assert errors == []


# "cause" leads with a result in #ai, and the first "cause" of #admin's body is
# inside a closed entry, so a reveal run for #admin would open it.
SIDEBAR_QUERY = "cause"
HIDDEN_IN_ADMIN = """q => {
  const m = HERDManualSearch.locate(document, 'admin', q);
  return !!m && !!m.node.parentElement.closest('details:not([open])');
}"""
HEADING_BELOW_HEADER = """id => {
  const r = document.getElementById(id).getBoundingClientRect();
  const bar = document.querySelector('.manualbar').getBoundingClientRect();
  return location.hash === '#' + id && r.top >= bar.bottom - 1 && r.top < window.innerHeight;
}"""


def _arrive_by_result(page, base: str, query: str, href: str) -> None:
    page.goto(f"{base}/index.html")
    _search(page).fill(query)
    result = page.locator(f"#msearch-results a[href='{href}']")
    expect(result).to_have_count(1)
    result.click()
    expect(page).to_have_url(f"{base}/{href}")
    page.wait_for_load_state("load")


def test_after_a_result_the_pages_own_in_page_links_land_on_their_heading(pw_page, manual_url):
    # The query stays in the URL, so the sidebar's "Jump to" links change only
    # the hash; they must land on their heading and open nothing.
    _arrive_by_result(
        pw_page, manual_url, SIDEBAR_QUERY, f"troubleshooting.html?q={SIDEBAR_QUERY}#ai"
    )
    assert pw_page.evaluate(HIDDEN_IN_ADMIN, SIDEBAR_QUERY), (
        f"pick another query: {SIDEBAR_QUERY!r} no longer hides in #admin"
    )
    opened = pw_page.evaluate(OPEN_COUNT)
    for anchor in ("admin", "login", "ai"):
        pw_page.locator(f".side a[href='#{anchor}']").click()
        pw_page.wait_for_function(HEADING_BELOW_HEADER, arg=anchor)
        # Past any reveal a hash change could start: a task, then a frame.
        pw_page.evaluate("() => new Promise(r => setTimeout(() => requestAnimationFrame(r), 50))")
        assert pw_page.evaluate(OPEN_COUNT) == opened, anchor
        assert pw_page.evaluate(HEADING_BELOW_HEADER, anchor), anchor


def test_a_result_opened_in_another_tab_changes_nothing_on_this_page(pw_page, manual_url):
    # Ctrl+click opens the result elsewhere; this page's URL stays, so its
    # entries stay as the reader left them.
    shipped_open = _shipped_open_count(pw_page, manual_url)
    _arrive_by_result(
        pw_page, manual_url, SIDEBAR_QUERY, f"troubleshooting.html?q={SIDEBAR_QUERY}#ai"
    )
    # The reader closes the entries the arrival opened.
    pw_page.evaluate(
        """q => HERDManualSearch.locateEach(document, 'ai', q).forEach(m => {
          for (let d = m.node.parentElement.closest('details'); d;
               d = d.parentElement.closest('details')) d.open = false;
        })""",
        SIDEBAR_QUERY,
    )
    assert pw_page.evaluate(OPEN_COUNT) == shipped_open
    _search(pw_page).fill(SIDEBAR_QUERY)
    other = pw_page.locator(
        f"#msearch-results a[href='troubleshooting.html?q={SIDEBAR_QUERY}#admin']"
    )
    expect(other).to_have_count(1)
    with pw_page.context.expect_page() as new_tab:
        other.click(modifiers=["ControlOrMeta"])
    new_tab.value.close()
    pw_page.evaluate("() => new Promise(r => setTimeout(() => requestAnimationFrame(r), 50))")
    expect(pw_page).to_have_url(f"{manual_url}/troubleshooting.html?q={SIDEBAR_QUERY}#ai")
    assert pw_page.evaluate(OPEN_COUNT) == shipped_open


SLASH_WITH_ALTGRAPH = """() => {
  document.activeElement.blur();
  const e = new KeyboardEvent('keydown', {key: '/', modifierAltGraph: true, bubbles: true,
                                          cancelable: true});
  document.body.dispatchEvent(e);
  return [document.activeElement.id, e.defaultPrevented];
}"""


def test_slash_shortcut_through_altgr_and_not_through_a_browser_shortcut(pw_page, manual_url):
    pw_page.goto(f"{manual_url}/index.html")
    active = "document.activeElement.id"
    blur = "document.activeElement.blur()"
    for combination in ("Control+Slash", "Alt+Slash", "Meta+Slash"):
        pw_page.evaluate(blur)
        pw_page.keyboard.press(combination)
        assert pw_page.evaluate(active) != "msearch-input", combination
    # AltGr as Windows reports it: Ctrl and Alt together.
    pw_page.evaluate(blur)
    pw_page.keyboard.press("Control+Alt+Slash")
    assert pw_page.evaluate(active) == "msearch-input"
    # AltGr as reported through getModifierState("AltGraph").
    assert pw_page.evaluate(SLASH_WITH_ALTGRAPH) == ["msearch-input", True]


FIELDS = {
    "input": "document.createElement('input')",
    "textarea": "document.createElement('textarea')",
    "select": """(() => { const s = document.createElement('select');
        for (const v of ['a', '/', 'b']) s.add(new Option(v, v)); return s; })()""",
    "contenteditable": """(() => { const d = document.createElement('div');
        d.contentEditable = 'true'; d.textContent = 'x'; return d; })()""",
}


@pytest.mark.parametrize("field", sorted(FIELDS))
def test_slash_shortcut_leaves_a_field_the_reader_is_typing_in_alone(pw_page, manual_url, field):
    pw_page.goto(f"{manual_url}/index.html")
    pw_page.evaluate(
        f"""() => {{ const el = {FIELDS[field]}; el.id = 'typing-here';
        document.body.append(el); el.focus(); }}"""
    )
    assert pw_page.evaluate("document.activeElement.id") == "typing-here"
    for combination in ("Slash", "Control+Alt+Slash"):
        pw_page.keyboard.press(combination)
        assert pw_page.evaluate("document.activeElement.id") == "typing-here", combination
    if field in ("input", "textarea"):
        assert "/" in pw_page.locator("#typing-here").input_value()
    elif field == "contenteditable":
        assert "/" in pw_page.locator("#typing-here").inner_text()
    expect(_search(pw_page)).to_have_value("")
