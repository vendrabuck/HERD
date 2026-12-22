"""Guard: the logo is one drawing in two files, and each use of it names the right link.

`frontend/public/herd.svg` (the web app) and `docs/manual/assets/herd-logo.svg` (the
manual) are the same file, because the manual is published without the frontend (issue
#2180). The drawing has no background of its own: its green follows the reader's colour
scheme, which suits a tab icon, and `#on-light` or `#on-dark` fixes it for an `<img>` on a
background that does not. That the browser really paints those colours is
`tests/e2e/test_smoke_checks_playwright.py`.

What it requires:

1. The two files hold the same bytes, and those bytes draw the nine shapes of issue #2180:
   its eight `d` values and its `points`, exactly and in its order, on its `viewBox`. No
   other element that draws, and no attribute on a shape, a `<g>`, or the `<svg>` that
   could move or hide one, beside the default fill and the two link names. The `<style>` is
   compared whole.
2. In every `*.html` file directly in `docs/manual/`, the `<img>` elements whose `src`
   names `herd-logo.svg` are exactly one, and its `src` is
   `assets/herd-logo.svg#on-dark`: the manual's header bar is dark for every reader.
3. `frontend/index.html` and the sources under `frontend/src/` (tests apart) name
   `/herd.svg` in a quoted string twice: the tab icon and `HerdMark`, both as
   `/herd.svg?v=2`. A browser that visited HERD before issue #2180 holds the old logo
   under the bare URL for up to a year (`frontend/nginx.conf`).

Limits: manual pages are read with a regular expression over `<img ...>` tags, so a mark
drawn by CSS, by script, or as inline SVG is not seen; the three pages of the web app that
show the mark are checked in `frontend/src/test/components/HerdMark.test.tsx`. A URL that
the app builds from parts is not seen either.
"""

import re
from pathlib import Path
from xml.etree import ElementTree

import pytest

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
APP_LOGO = FRONTEND / "public" / "herd.svg"
MANUAL = ROOT / "docs" / "manual"
MANUAL_LOGO = MANUAL / "assets" / "herd-logo.svg"

HEADER_SRC = "assets/herd-logo.svg#on-dark"

SVG = "{http://www.w3.org/2000/svg}"
SHAPES = [
    ("path", {"d": "M25 25 L15 15 L15 4 L20 4 L20 13 L28 21 L28 25 Z"}),
    ("path", {"d": "M13 17 L5 9 L5 4 L9 4 L9 7 L13 11 Z"}),
    ("path", {"d": "M39 25 L49 15 L49 4 L44 4 L44 13 L36 21 L36 25 Z"}),
    ("path", {"d": "M51 17 L59 9 L59 4 L55 4 L55 7 L51 11 Z"}),
    ("path", {"d": "M18 28 L8 24 L8 30 L15 33 Z"}),
    ("path", {"d": "M46 28 L56 24 L56 30 L49 33 Z"}),
    ("path", {"d": "M30 28 L20 28 L16 34 L26 54 L30 54 Z"}),
    ("path", {"d": "M34 28 L44 28 L48 34 L38 54 L34 54 Z"}),
    ("polygon", {"points": "32,51 35,56 32,61 29,56"}),
]
FRAME = [
    ("svg", {"viewBox": "0 0 64 64", "fill": "#276738"}),
    ("style", {}),
    ("g", {"id": "on-light"}),
    ("g", {"id": "on-dark"}),
]
STYLE = (
    "@media (prefers-color-scheme: dark) { svg { fill: #68b865; } } "
    "#on-light:target { fill: #276738; } "
    "#on-dark:target { fill: #68b865; }"
)


def _logo_sources(html: str) -> list[str]:
    sources = re.findall(r"<img\b[^>]*?\bsrc=\"([^\"]*)\"", html)
    return [src for src in sources if "herd-logo.svg" in src]


def _app_links(text: str) -> list[str]:
    return re.findall(r"""["'`(](/herd\.svg[^"'`)]*)["'`)]""", text)


@pytest.mark.parametrize("logo", [APP_LOGO, MANUAL_LOGO], ids=lambda p: p.name)
def test_each_logo_file_draws_the_nine_shapes_and_nothing_else(logo):
    root = ElementTree.fromstring(logo.read_text(encoding="utf-8"))
    drawn = [(el.tag.removeprefix(SVG), dict(el.attrib)) for el in root.iter()]
    assert drawn == FRAME + SHAPES
    assert " ".join(root.findtext(f"{SVG}style").split()) == STYLE


def test_the_two_logo_files_are_the_same_drawing():
    assert APP_LOGO.read_bytes() == MANUAL_LOGO.read_bytes()


def test_the_app_links_the_logo_by_a_url_no_old_copy_is_stored_under():
    sources = [
        path
        for path in sorted((FRONTEND / "src").rglob("*.ts*"))
        if "test" not in path.relative_to(FRONTEND / "src").parts
    ]
    assert sources
    links = {
        path.relative_to(FRONTEND).as_posix(): found
        for path in [FRONTEND / "index.html", *sources]
        if (found := _app_links(path.read_text(encoding="utf-8")))
    }
    assert links == {
        "index.html": ["/herd.svg?v=2"],
        "src/components/layout/HerdMark.tsx": ["/herd.svg?v=2#on-light"],
    }


def test_every_manual_page_shows_the_mark_for_a_dark_bar_once():
    pages = sorted(MANUAL.glob("*.html"))
    assert pages
    wrong = {
        page.name: sources
        for page in pages
        if (sources := _logo_sources(page.read_text(encoding="utf-8"))) != [HEADER_SRC]
    }
    assert wrong == {}


@pytest.mark.parametrize(
    ("html", "sources"),
    [
        ('<img src="assets/herd-logo.svg#on-dark" alt="" />', [HEADER_SRC]),
        ('<img alt="" src="assets/herd-logo.svg" />', ["assets/herd-logo.svg"]),
        ('<link rel="icon" href="assets/herd-logo.svg" /><img src="assets/x.png">', []),
    ],
)
def test_the_scan_reads_image_sources_only(html, sources):
    assert _logo_sources(html) == sources
