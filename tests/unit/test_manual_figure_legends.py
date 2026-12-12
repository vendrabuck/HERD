"""Guard: every pinned figure in the manual has a legend whose pictured items are exactly its pins.

The manual under `docs/manual/` is hand-written HTML. A figure is an HTML mock of a
screen inside a `<figure>` element; its numbered pins are elements carrying
`data-anno="N"` (drawn by `docs/manual/assets/annotate.js`), and the numbered list that
explains them is the `<ol class="legend">` after the figure. A legend item that cannot be
pictured in that figure (another role, another status) keeps its place in the numbering
and is marked:

    <li data-not-pictured="admin only, on a finished reservation">
      <span class="badge not-pictured">not pictured</span> <b>Classify now</b> ...</li>

The attribute value is the short reason. A numbered list that explains no picture is
`<ol class="list">`, never a legend.

Terms: the pages are the `*.html` files directly in `docs/manual/` except those whose name
starts with `release-` (the release pages are historical and keep their own markup). A
legend is an `<ol>` element whose class list includes `legend` (so `legend blue` counts).
Its items are the `<li>` elements directly inside it, numbered from 1 in document order;
an `<li>` inside a list nested in an item belongs to that item. An item is not pictured
when it carries a `data-not-pictured` attribute; every other item is pictured. A figure's
pins are the `data-anno` values on the `<figure>` element itself and on every element
inside it. A figure and a legend are paired when the legend is the next figure-or-legend
element after the figure in document order.

What it requires, per page (each rule is checked by `scan_page`, which returns a list of
problem strings, run against the real pages and against small inline samples below):

1. Every pin value is a positive whole number written in plain digits.
2. A figure with at least one pin is followed by a legend: the next figure-or-legend
   element after it is a legend.
3. A legend directly follows a figure with at least one pin: the figure-or-legend element
   before it is a figure, and that figure has a pin.
4. For a paired figure and legend, the set of pin numbers equals the set of positions of
   the pictured items: a pictured item with no pin fails, a pin with no item fails, and a
   pin on a not-pictured item fails.
5. Every not-pictured item has a non-empty reason (the attribute value with surrounding
   whitespace removed) and contains a `<span>` whose class list includes both `badge` and
   `not-pictured`; an item that contains that badge but has no `data-not-pictured`
   attribute fails too.

Failure messages name the page, the figure's caption (the text of the `<p>` inside the
figure whose class includes `shotcap`, cut to 60 characters, or the figure's line when it
has none), and the numbers that are off.

Limits:

- Pairing is by document order only. Prose, a callout, or a heading between a figure and
  its legend is not judged; only another figure or another legend breaks the pair. A
  figure whose next figure-or-legend element is a legend nested somewhere else on the page
  is still paired with it.
- A pin is counted as a number, not as a place: the guard does not check that a pin sits
  on the element its legend item describes, that two pins with the same number are meant,
  or that the drawing matches the real screen. Those take a reader and the product code.
- A `data-anno` outside every `<figure>` is not read. A figure without pins, with or
  without a caption, is not judged unless a legend follows it.
- An `<ol>` without the `legend` class is not read, so a legend misspelled as
  `class="legends"` escapes the guard; so does a `<ul class="legend">`.
- The badge check reads the class list of `<span>` elements only, and does not read the
  badge's text or where in the item it sits.
- HTML is read with the standard library's forgiving parser: an `<li>` whose end tag is
  omitted runs to the next item of the same legend or to the legend's end, an unclosed
  `<figure>` runs to the end of the page, and a `<figure>` inside a `<figure>` adds its
  pins to the outer one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MANUAL_DIR = REPO_ROOT / "docs" / "manual"

_PIN = re.compile(r"^[1-9][0-9]*$")
_CAPTION_LIMIT = 60


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


@dataclass
class _Figure:
    line: int
    pins: list[str] = field(default_factory=list)
    caption: str = ""

    def label(self) -> str:
        if not self.caption:
            return f"figure at line {self.line}"
        text = self.caption
        if len(text) > _CAPTION_LIMIT:
            text = text[: _CAPTION_LIMIT - 3].rstrip() + "..."
        return f'figure "{text}" (line {self.line})'


@dataclass
class _Item:
    line: int
    not_pictured: str | None  # None: attribute absent; otherwise its value ("" when bare)
    has_badge: bool = False


@dataclass
class _Legend:
    line: int
    items: list[_Item] = field(default_factory=list)


class _ManualParser(HTMLParser):
    """Collects figures and legends, in document order, as one list of blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[_Figure | _Legend] = []
        self._figure: _Figure | None = None
        self._figure_depth = 0
        self._caption_depth = 0
        self._caption_parts: list[str] = []
        self._legend: _Legend | None = None
        self._list_depth = 0  # ol/ul depth inside the open legend; 1 is the legend itself
        self._item: _Item | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        classes = (values.get("class") or "").split()
        line = self.getpos()[0]

        if tag == "figure":
            if self._figure is None:
                self._figure = _Figure(line=line)
                self.blocks.append(self._figure)
            self._figure_depth += 1
        if self._figure is not None:
            if "data-anno" in values:
                self._figure.pins.append((values["data-anno"] or "").strip())
            if self._caption_depth and tag == "p":
                self._caption_depth += 1
            elif tag == "p" and "shotcap" in classes and not self._figure.caption:
                self._caption_depth = 1
                self._caption_parts = []

        if self._legend is not None:
            if tag in ("ol", "ul"):
                self._list_depth += 1
            elif tag == "li" and self._list_depth == 1:
                self._item = _Item(line=line, not_pictured=None)
                if "data-not-pictured" in values:
                    self._item.not_pictured = values["data-not-pictured"] or ""
                self._legend.items.append(self._item)
            elif (
                tag == "span"
                and self._item is not None
                and "badge" in classes
                and "not-pictured" in classes
            ):
                self._item.has_badge = True
        elif tag == "ol" and "legend" in classes:
            self._legend = _Legend(line=line)
            self.blocks.append(self._legend)
            self._list_depth = 1

    def handle_endtag(self, tag: str) -> None:
        if self._caption_depth and tag == "p":
            self._caption_depth -= 1
            if self._caption_depth == 0 and self._figure is not None:
                self._figure.caption = _collapse("".join(self._caption_parts))
        if tag == "figure" and self._figure is not None:
            self._figure_depth -= 1
            if self._figure_depth == 0:
                self._figure = None
                self._caption_depth = 0

        if self._legend is not None:
            if tag == "li" and self._list_depth == 1:
                self._item = None
            elif tag in ("ol", "ul"):
                self._list_depth -= 1
                if self._list_depth == 0:
                    self._legend = None
                    self._item = None

    def handle_data(self, data: str) -> None:
        if self._caption_depth:
            self._caption_parts.append(data)


def _numbers(values: list[int]) -> str:
    return ", ".join(str(v) for v in sorted(set(values)))


def _check_pair(page: str, figure: _Figure, legend: _Legend, pins: set[int]) -> list[str]:
    where = f"{page}: {figure.label()}"
    pictured = {i for i, item in enumerate(legend.items, 1) if item.not_pictured is None}
    marked = {i for i, item in enumerate(legend.items, 1) if item.not_pictured is not None}
    problems = []
    unpinned = sorted(pictured - pins)
    if unpinned:
        problems.append(
            f"{where}: legend item(s) {_numbers(unpinned)} have no pin in the figure; "
            "add the pin, or mark the item data-not-pictured with its reason"
        )
    on_marked = sorted(pins & marked)
    if on_marked:
        problems.append(
            f"{where}: pin(s) {_numbers(on_marked)} point at legend item(s) marked not pictured"
        )
    beyond = sorted(pins - pictured - marked)
    if beyond:
        problems.append(
            f"{where}: pin(s) {_numbers(beyond)} have no legend item "
            f"(the legend has {len(legend.items)} item(s))"
        )
    return problems


def _check_items(page: str, legend: _Legend, label: str) -> list[str]:
    problems = []
    for position, item in enumerate(legend.items, 1):
        where = f"{page}: {label}, legend item {position} (line {item.line})"
        if item.not_pictured is not None:
            if not item.not_pictured.strip():
                problems.append(f"{where}: data-not-pictured has no reason")
            if not item.has_badge:
                problems.append(
                    f"{where}: marked data-not-pictured but has no "
                    '<span class="badge not-pictured">'
                )
        elif item.has_badge:
            problems.append(
                f'{where}: carries <span class="badge not-pictured"> '
                "but no data-not-pictured attribute"
            )
    return problems


def scan_page(page: str, html: str) -> list[str]:
    """Every problem on one page; `page` is the name the messages use."""
    parser = _ManualParser()
    parser.feed(html)
    parser.close()
    problems: list[str] = []
    blocks = parser.blocks

    pin_sets: dict[int, set[int]] = {}
    for index, block in enumerate(blocks):
        if isinstance(block, _Figure):
            numbers = set()
            for value in block.pins:
                if _PIN.match(value):
                    numbers.add(int(value))
                else:
                    problems.append(
                        f'{page}: {block.label()}: pin data-anno="{value}" '
                        "is not a positive whole number"
                    )
            pin_sets[index] = numbers

    for index, block in enumerate(blocks):
        before = blocks[index - 1] if index > 0 else None
        after = blocks[index + 1] if index + 1 < len(blocks) else None
        if isinstance(block, _Figure):
            has_pins = bool(block.pins)
            if has_pins and not isinstance(after, _Legend):
                problems.append(
                    f'{page}: {block.label()}: has pins but no <ol class="legend"> follows it'
                )
            continue
        if isinstance(before, _Figure) and before.pins:
            label = before.label()
            problems.extend(_check_pair(page, before, block, pin_sets[index - 1]))
        else:
            label = f"legend at line {block.line}"
            if isinstance(before, _Figure):
                reason = f"the {before.label()} before it has no pins"
            elif isinstance(before, _Legend):
                reason = f"the element before it is the legend at line {before.line}"
            else:
                reason = "no figure comes before it"
            problems.append(
                f'{page}: {label}: an <ol class="legend"> must directly follow a figure '
                f"with at least one pin ({reason}); "
                'a list that explains no picture is <ol class="list">'
            )
        problems.extend(_check_items(page, block, label))
    return problems


def manual_pages(manual_dir: Path) -> list[Path]:
    return sorted(p for p in manual_dir.glob("*.html") if not p.name.startswith("release-"))


def check_manual(manual_dir: Path) -> list[str]:
    problems: list[str] = []
    for path in manual_pages(manual_dir):
        problems.extend(scan_page(path.name, path.read_text(encoding="utf-8")))
    return problems


# ---------------------------------------------------------------- the real manual


def test_real_manual_has_pinned_figures():
    pages = manual_pages(MANUAL_DIR)
    assert pages, f"no manual pages found in {MANUAL_DIR}"
    assert any('data-anno="1"' in p.read_text(encoding="utf-8") for p in pages), (
        "no manual page has a pinned figure; the guard would prove nothing"
    )


def test_real_manual_figures_match_their_legends():
    problems = check_manual(MANUAL_DIR)
    assert problems == [], "\n".join(problems)


# ---------------------------------------------------------------- the scanner itself


def _figure(pins: list[int], caption: str = "A sample screen.") -> str:
    spans = "".join(f'<span data-anno="{n}">x</span>' for n in pins)
    return (
        f'<figure class="shot"><div class="shot-stage">{spans}</div>'
        f'<p class="shotcap"><b>{caption}</b> More words.</p></figure>'
    )


def _legend(*items: str, cls: str = "legend") -> str:
    return f'<ol class="{cls}">' + "".join(items) + "</ol>"


_BADGE = '<span class="badge not-pictured">not pictured</span>'


def _marked(reason: str = "admin only") -> str:
    return f'<li data-not-pictured="{reason}">{_BADGE} <b>Thing.</b> Words.</li>'


def test_matching_figure_and_legend_pass():
    html = _figure([1, 2, 3]) + "<p>Prose.</p>" + _legend("<li>a</li>", "<li>b</li>", "<li>c</li>")
    assert scan_page("p.html", html) == []


def test_a_legend_class_with_a_modifier_is_a_legend():
    html = _figure([1]) + _legend("<li>a</li>", "<li>b</li>", cls="legend blue")
    assert scan_page("p.html", html) == [
        'p.html: figure "A sample screen. More words." (line 1): legend item(s) 2 have no pin '
        "in the figure; add the pin, or mark the item data-not-pictured with its reason"
    ]


def test_an_unpinned_legend_item_fails_and_names_the_number():
    html = _figure([1, 2], caption="The detail modal.") + _legend(
        "<li>a</li>", "<li>b</li>", "<li>c</li>", "<li>d</li>"
    )
    problems = scan_page("user-reservations.html", html)
    assert len(problems) == 1
    assert problems[0].startswith(
        'user-reservations.html: figure "The detail modal. More words." (line 1): '
        "legend item(s) 3, 4 have no pin"
    )


def test_a_pin_with_no_legend_item_fails():
    html = _figure([1, 2, 5]) + _legend("<li>a</li>", "<li>b</li>")
    problems = scan_page("p.html", html)
    assert len(problems) == 1
    assert "pin(s) 5 have no legend item (the legend has 2 item(s))" in problems[0]


def test_a_marked_not_pictured_item_passes_and_keeps_its_place():
    html = _figure([1, 3]) + _legend("<li>a</li>", _marked("admin only, finished"), "<li>c</li>")
    assert scan_page("p.html", html) == []


def test_a_pin_on_a_marked_item_fails():
    html = _figure([1, 2]) + _legend("<li>a</li>", _marked())
    problems = scan_page("p.html", html)
    assert len(problems) == 1
    assert "pin(s) 2 point at legend item(s) marked not pictured" in problems[0]


def test_an_empty_or_blank_reason_fails():
    for attribute in ('data-not-pictured=""', 'data-not-pictured="   "', "data-not-pictured"):
        html = _figure([1]) + _legend("<li>a</li>", f"<li {attribute}>{_BADGE} b</li>")
        problems = scan_page("p.html", html)
        assert problems == [
            'p.html: figure "A sample screen. More words." (line 1), legend item 2 (line 1): '
            "data-not-pictured has no reason"
        ], attribute


def test_a_marked_item_without_the_badge_fails():
    html = _figure([1]) + _legend("<li>a</li>", '<li data-not-pictured="admin only">b</li>')
    problems = scan_page("p.html", html)
    assert len(problems) == 1
    assert 'marked data-not-pictured but has no <span class="badge not-pictured">' in problems[0]


def test_a_badge_without_the_attribute_fails_twice():
    # Dropping the attribute makes the item pictured (so it lacks a pin) and leaves the badge.
    html = _figure([1]) + _legend("<li>a</li>", f"<li>{_BADGE} b</li>")
    problems = scan_page("p.html", html)
    assert len(problems) == 2
    assert "legend item(s) 2 have no pin" in problems[0]
    assert "but no data-not-pictured attribute" in problems[1]


def test_a_legend_with_no_figure_fails():
    problems = scan_page("admin-setup.html", "<p>Prose.</p>" + _legend("<li>a</li>"))
    assert problems == [
        'admin-setup.html: legend at line 1: an <ol class="legend"> must directly follow a figure '
        "with at least one pin (no figure comes before it); "
        'a list that explains no picture is <ol class="list">'
    ]


def test_a_second_legend_after_a_figure_fails():
    html = _figure([1]) + _legend("<li>a</li>") + "<p>More.</p>" + _legend("<li>b</li>")
    problems = scan_page("p.html", html)
    assert len(problems) == 1
    assert "the element before it is the legend at line 1" in problems[0]


def test_a_legend_after_an_unpinned_figure_fails():
    html = _figure([]) + _legend("<li>a</li>")
    problems = scan_page("p.html", html)
    assert len(problems) == 1
    assert "before it has no pins" in problems[0]


def test_a_figure_with_pins_and_no_legend_fails():
    html = (
        _figure([1])
        + "<p>Prose.</p>"
        + _figure([1, 2], caption="Second.")
        + _legend("<li>a</li>", "<li>b</li>")
    )
    problems = scan_page("p.html", html)
    assert problems == [
        'p.html: figure "A sample screen. More words." (line 1): has pins but no '
        '<ol class="legend"> follows it'
    ]


def test_an_unpinned_figure_without_a_legend_passes_and_a_list_is_not_a_legend():
    html = _figure([]) + '<ol class="list"><li>a</li></ol>'
    assert scan_page("p.html", html) == []


def test_a_bad_pin_value_fails():
    html = '<figure><span data-anno="2b">x</span></figure>' + _legend("<li>a</li>")
    problems = scan_page("p.html", html)
    assert 'p.html: figure at line 1: pin data-anno="2b" is not a positive whole number' in problems


def test_items_of_a_nested_list_belong_to_their_item():
    html = _figure([1, 2]) + _legend(
        "<li>a<ol><li>inner</li><li>inner</li><li>inner</li></ol></li>", "<li>b</li>"
    )
    assert scan_page("p.html", html) == []


def test_an_item_without_an_end_tag_ends_at_the_next_item():
    html = _figure([1, 2]) + '<ol class="legend"><li>a<li>b</ol>'
    assert scan_page("p.html", html) == []


def test_the_caption_is_cut_and_the_line_is_named():
    html = "\n\n" + _figure([1], caption="x" * 80) + _legend("<li>a</li>", "<li>b</li>")
    problems = scan_page("p.html", html)
    assert problems[0].startswith('p.html: figure "' + "x" * 57 + '..." (line 3)')


def test_release_pages_are_not_read(tmp_path):
    bad = _figure([1]) + _legend("<li>a</li>", "<li>b</li>")
    (tmp_path / "release-0-1-0.html").write_text(bad, encoding="utf-8")
    (tmp_path / "ok.html").write_text(_figure([1]) + _legend("<li>a</li>"), encoding="utf-8")
    assert check_manual(tmp_path) == []
    (tmp_path / "bad.html").write_text(bad, encoding="utf-8")
    problems = check_manual(tmp_path)
    assert len(problems) == 1 and problems[0].startswith("bad.html: ")
