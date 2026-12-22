"""Guard: the logo is one drawing in two files, and each use on a fixed background says which.

`frontend/public/herd.svg` (the web app) and `docs/manual/assets/herd-logo.svg` (the
manual) are the same file, because the manual is published without the frontend (issue
#2180). The drawing has no background of its own: its green follows the reader's colour
scheme, which suits a tab icon, and `#on-light` or `#on-dark` fixes it for an `<img>` on a
background that does not. That the browser really paints those colours is
`tests/e2e/test_smoke_checks_playwright.py`.

What it requires:

1. The two files hold the same bytes.
2. In every `*.html` file directly in `docs/manual/`, the `<img>` elements whose `src`
   names `herd-logo.svg` are exactly one, and its `src` is
   `assets/herd-logo.svg#on-dark`: the manual's header bar is dark for every reader.

Limits: pages are read with a regular expression over `<img ...>` tags, so a mark drawn by
CSS, by script, or as inline SVG is not seen; the three pages of the web app that show the
mark are checked in `frontend/src/test/components/HerdMark.test.tsx`.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
APP_LOGO = ROOT / "frontend" / "public" / "herd.svg"
MANUAL = ROOT / "docs" / "manual"
MANUAL_LOGO = MANUAL / "assets" / "herd-logo.svg"

HEADER_SRC = "assets/herd-logo.svg#on-dark"


def _logo_sources(html: str) -> list[str]:
    sources = re.findall(r"<img\b[^>]*?\bsrc=\"([^\"]*)\"", html)
    return [src for src in sources if "herd-logo.svg" in src]


def test_the_two_logo_files_are_the_same_drawing():
    assert APP_LOGO.read_bytes() == MANUAL_LOGO.read_bytes()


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
