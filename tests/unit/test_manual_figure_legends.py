"""Guard: every pinned figure in the manual has a legend whose pictured items are exactly its pins.

The manual under `docs/manual/` is hand-written HTML. A figure is an HTML mock of a
screen inside a `<figure>` element; its numbered pins are elements carrying
`data-anno="N"` inside the figure's `.shot-stage`, which is where
`docs/manual/assets/annotate.js` draws them, and the numbered list that explains them is
the `<ol class="legend">` right after the figure. A legend item that cannot be pictured in
that figure (another role, another status) keeps its place in the numbering and is marked:

    <li data-not-pictured="admin only, on a finished reservation">
      <span class="badge not-pictured">not pictured</span> <b>Classify now</b> ...</li>

The attribute value is the short reason. A numbered list that explains no picture is
`<ol class="list">`, never a legend.

Terms: the pages are the `*.html` files directly in `docs/manual/` except those whose name
starts with `release-` (the release pages are historical and keep their own markup). Each
page is read into an element tree. A legend is an `<ol>` element whose class list includes
`legend` (so `legend blue` counts); its items are the `<li>` elements that are its
children, numbered from 1 in document order. An item is not pictured when it carries a
`data-not-pictured` attribute; every other item is pictured. A pin is an element with a
`data-anno` attribute that annotate.js draws: it has an ancestor whose class list includes
`shot-stage`, and no `<template>` or `<textarea>` ancestor (a browser draws neither's
content). A pin belongs to the nearest `<figure>` that contains it. Two elements are
adjacent when they have the same parent and nothing but whitespace or comments lies
between them; a figure and a legend are paired when the legend is adjacent after the
figure.

What it requires, per page (each rule is checked by `scan_page`, which returns a list of
problem strings, run against the real pages and against small inline samples below):

1. Every `data-anno` on the page is a pin of some figure. One on the `<figure>` element
   itself, in the caption, anywhere else outside a `.shot-stage`, or inside a
   `<template>` or `<textarea>` fails, because the author expects a pin the reader never
   sees; so does a pin in a `.shot-stage` that is in no `<figure>`, because no legend can
   pair with it. (`<script>` and `<style>` content is text, not elements, so a
   `data-anno` written there is not an attribute and is not read.)
2. Every pin value, with surrounding whitespace removed, is a whole number from 1 up in
   plain digits with no leading zero: " 1 " is pin 1; "0", "01", "", and "2b" fail. No
   two pins of one figure share a number.
3. A figure with at least one pin is followed by an adjacent legend.
4. A legend is adjacent after a figure that has at least one pin.
5. For a paired figure and legend, the set of pin numbers equals the set of positions of
   the pictured items: a pictured item with no pin fails, a pin with no item fails, and a
   pin on a not-pictured item fails.
6. No legend item contains an `<ol>` or `<ul>`: the legend's CSS counter numbers nested
   items too, so every number after it would be wrong.
7. Every not-pictured item has a non-empty reason (the attribute value with surrounding
   whitespace removed) and contains a `<span>` whose class list includes both `badge` and
   `not-pictured`; an item that contains that badge but has no `data-not-pictured`
   attribute fails too.

Failure messages name the page, the figure's caption (the text of the first `<p>` inside
the figure whose class includes `shotcap`, cut to 60 characters, or the figure's line when
it has none) or the legend's line, and the numbers that are off.

Limits:

- A pin is counted as a number, not as a place: the guard does not check that a pin sits
  on the element its legend item describes, or that the drawing matches the real screen.
  Those take a reader and the product code.
- A figure without pins, with or without a caption, is not judged unless a legend follows
  it.
- An `<ol>` without the `legend` class is not read, so a legend misspelled as
  `class="legends"` escapes the guard; so does a `<ul class="legend">`.
- The badge check reads the class list of `<span>` elements only, and does not read the
  badge's text or where in the item it sits.
- The element tree follows only the HTML parsing rules the manual relies on: an `<li>`
  whose end tag is omitted ends at the next `<li>` of the same list, a `<p>` whose end tag
  is omitted ends at the next block element, an end tag closes the nearest open element
  of its name and any left open inside it, and an end tag with no open element of its
  name is ignored. Markup that a browser repairs in other ways (a `<figure>` left open to
  the end of the page, a table's misplaced content) can read differently here.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MANUAL_DIR = REPO_ROOT / "docs" / "manual"

_PIN = re.compile(r"^[1-9][0-9]*$")
_ZERO_LED = re.compile(r"^0[0-9]*$")
_CAPTION_LIMIT = 60

# Elements with no end tag.
_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
# Start tags that end an open <p> (the HTML "closes a p element" list, trimmed to tags
# a manual page could use).
_CLOSES_P = frozenset(
    "address article aside blockquote details div dl fieldset figcaption figure footer "
    "form h1 h2 h3 h4 h5 h6 header hr main nav ol p pre section table ul".split()
)
# Open elements that stop the search for a <p> or <li> to close.
_P_SCOPE = frozenset("button caption html object table td template th".split())
# A browser never draws elements inside these, so a data-anno there is not a pin.
_UNDRAWN = frozenset({"template", "textarea"})


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


@dataclass(eq=False)
class _Node:
    tag: str
    attrs: dict[str, str | None]
    line: int
    parent: _Node | None
    children: list[_Node | str] = field(default_factory=list)

    @property
    def classes(self) -> list[str]:
        return (self.attrs.get("class") or "").split()

    def elements(self):
        """Every element below this one, in document order."""
        for child in self.children:
            if isinstance(child, _Node):
                yield child
                yield from child.elements()

    def ancestors(self):
        node = self.parent
        while node is not None:
            yield node
            node = node.parent

    def text(self) -> str:
        return "".join(c if isinstance(c, str) else c.text() for c in self.children)

    def sibling(self, step: int) -> _Node | str | None:
        """The adjacent element before (-1) or after (+1) this one.

        Whitespace is skipped (comments are never stored). Returns the string "text" when
        other text comes first, or None at the edge of the parent.
        """
        siblings = self.parent.children if self.parent is not None else []
        index = next(i for i, c in enumerate(siblings) if c is self) + step
        while 0 <= index < len(siblings):
            child = siblings[index]
            if isinstance(child, _Node):
                return child
            if child.strip():
                return "text"
            index += step
        return None


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node(tag="#document", attrs={}, line=1, parent=None)
        self._open: list[_Node] = [self.root]

    def _close_in_scope(self, tag: str, stops: frozenset[str]) -> None:
        for depth in range(len(self._open) - 1, 0, -1):
            name = self._open[depth].tag
            if name == tag:
                del self._open[depth:]
                return
            if name in stops:
                return

    def _add(self, tag: str, attrs: list[tuple[str, str | None]]) -> _Node:
        if tag == "li":
            self._close_in_scope("li", _P_SCOPE | {"ol", "ul"})
        if tag in _CLOSES_P:
            self._close_in_scope("p", _P_SCOPE)
        parent = self._open[-1]
        node = _Node(tag=tag, attrs=dict(attrs), line=self.getpos()[0], parent=parent)
        parent.children.append(node)
        return node

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = self._add(tag, attrs)
        if tag not in _VOID:
            self._open.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._add(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        for depth in range(len(self._open) - 1, 0, -1):
            if self._open[depth].tag == tag:
                del self._open[depth:]
                return

    def handle_data(self, data: str) -> None:
        self._open[-1].children.append(data)


def _describe(node: _Node | str | None) -> str:
    if node is None:
        return "nothing"
    if isinstance(node, str):
        return "text"
    if node.tag == "ol" and "legend" in node.classes:
        return f"the legend at line {node.line}"
    return f"<{node.tag}> (line {node.line})"


def _figure_label(figure: _Node) -> str:
    caption = next((e for e in figure.elements() if e.tag == "p" and "shotcap" in e.classes), None)
    text = _collapse(caption.text()) if caption is not None else ""
    if not text:
        return f"figure at line {figure.line}"
    if len(text) > _CAPTION_LIMIT:
        text = text[: _CAPTION_LIMIT - 3].rstrip() + "..."
    return f'figure "{text}" (line {figure.line})'


def _is_legend(node: _Node | str | None) -> bool:
    return isinstance(node, _Node) and node.tag == "ol" and "legend" in node.classes


def _numbers(values) -> str:
    return ", ".join(str(v) for v in sorted(set(values)))


def _stray(page: str, element: _Node) -> str | None:
    """Why a data-anno element is not a pin of any figure, or None when it is one."""
    ancestors = list(element.ancestors())
    figure = next((a for a in [element, *ancestors] if a.tag == "figure"), None)
    where = f"{page}: {_figure_label(figure)}" if figure is not None else page
    value = element.attrs["data-anno"] or ""
    what = f'data-anno="{value}" on <{element.tag}> (line {element.line})'
    undrawn = next((a for a in ancestors if a.tag in _UNDRAWN), None)
    if undrawn is not None:
        return (
            f"{where}: {what} is inside a <{undrawn.tag}>, so annotate.js never draws it; "
            "a pin goes on an element inside the figure's .shot-stage"
        )
    if not any("shot-stage" in a.classes for a in ancestors):
        return (
            f"{where}: {what} is outside every .shot-stage, so annotate.js never draws it; "
            "a pin goes on an element inside the figure's .shot-stage"
        )
    if figure is None:
        return (
            f"{where}: {what} is drawn in a .shot-stage that is in no <figure>, "
            "so no legend can pair with it"
        )
    return None


def _pin_numbers(page: str, figure: _Node, values: list[str]) -> tuple[set[int], list[str]]:
    problems = []
    numbers: list[int] = []
    for raw in values:
        value = raw.strip()
        if _PIN.match(value):
            numbers.append(int(value))
        elif _ZERO_LED.match(value):
            problems.append(
                f'{page}: {_figure_label(figure)}: pin data-anno="{raw}" starts with 0; '
                "pins are numbered from 1 with no leading zero"
            )
        else:
            problems.append(
                f'{page}: {_figure_label(figure)}: pin data-anno="{raw}" '
                "is not a whole number written in plain digits"
            )
    repeated = sorted(n for n, count in Counter(numbers).items() if count > 1)
    if repeated:
        problems.append(
            f"{page}: {_figure_label(figure)}: pin(s) {_numbers(repeated)} appear more than "
            "once; each legend item has one pin"
        )
    return set(numbers), problems


def _check_pair(page: str, figure: _Node, legend: _Node, pins: set[int]) -> list[str]:
    where = f"{page}: {_figure_label(figure)}"
    items = _items(legend)
    pictured = {i for i, item in enumerate(items, 1) if "data-not-pictured" not in item.attrs}
    marked = {i for i, item in enumerate(items, 1) if "data-not-pictured" in item.attrs}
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
            f"(the legend has {len(items)} item(s))"
        )
    return problems


def _items(legend: _Node) -> list[_Node]:
    return [c for c in legend.children if isinstance(c, _Node) and c.tag == "li"]


def _check_items(page: str, legend: _Node, label: str) -> list[str]:
    problems = []
    for position, item in enumerate(_items(legend), 1):
        where = f"{page}: {label}, legend item {position} (line {item.line})"
        inside = list(item.elements())
        nested = next((e for e in inside if e.tag in ("ol", "ul")), None)
        if nested is not None:
            problems.append(
                f"{where}: contains a nested <{nested.tag}> (line {nested.line}); the legend "
                "numbers nested items too, so the numbers after it go wrong"
            )
        has_badge = any(
            e.tag == "span" and "badge" in e.classes and "not-pictured" in e.classes for e in inside
        )
        if "data-not-pictured" in item.attrs:
            if not (item.attrs["data-not-pictured"] or "").strip():
                problems.append(f"{where}: data-not-pictured has no reason")
            if not has_badge:
                problems.append(
                    f"{where}: marked data-not-pictured but has no "
                    '<span class="badge not-pictured">'
                )
        elif has_badge:
            problems.append(
                f'{where}: carries <span class="badge not-pictured"> '
                "but no data-not-pictured attribute"
            )
    return problems


def scan_page(page: str, html: str) -> list[str]:
    """Every problem on one page; `page` is the name the messages use."""
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    elements = list(builder.root.elements())
    problems: list[str] = []

    pin_values: dict[_Node, list[str]] = {}
    for element in elements:
        if "data-anno" not in element.attrs:
            continue
        reason = _stray(page, element)
        if reason is not None:
            problems.append(reason)
            continue
        figure = next(a for a in element.ancestors() if a.tag == "figure")
        pin_values.setdefault(figure, []).append(element.attrs["data-anno"] or "")

    pin_sets: dict[_Node, set[int]] = {}
    for element in elements:
        if element.tag == "figure":
            numbers, value_problems = _pin_numbers(page, element, pin_values.get(element, []))
            pin_sets[element] = numbers
            problems.extend(value_problems)

    for element in elements:
        if element.tag == "figure":
            after = element.sibling(+1)
            if element in pin_values and not _is_legend(after):
                problems.append(
                    f"{page}: {_figure_label(element)}: has pins but the next thing after it "
                    f'is {_describe(after)}, not an <ol class="legend">'
                )
            continue
        if not _is_legend(element):
            continue
        before = element.sibling(-1)
        if isinstance(before, _Node) and before.tag == "figure" and before in pin_values:
            label = _figure_label(before)
            problems.extend(_check_pair(page, before, element, pin_sets[before]))
        else:
            label = f"legend at line {element.line}"
            if isinstance(before, _Node) and before.tag == "figure":
                reason = f"the {_figure_label(before)} before it has no pins"
            else:
                reason = f"the thing before it is {_describe(before)}"
            problems.append(
                f'{page}: {label}: an <ol class="legend"> must come right after a figure '
                f"with at least one pin, with only whitespace or comments between ({reason}); "
                'a list that explains no picture is <ol class="list">'
            )
        problems.extend(_check_items(page, element, label))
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


def _figure(pins: list, caption: str = "A sample screen.") -> str:
    spans = "".join(f'<span data-anno="{n}">x</span>' for n in pins)
    return (
        f'<figure class="shot"><div class="shot-stage">{spans}</div>'
        f'<p class="shotcap"><b>{caption}</b> More words.</p></figure>'
    )


def _legend(*items: str, cls: str = "legend") -> str:
    return f'<ol class="{cls}">' + "".join(items) + "</ol>"


_BADGE = '<span class="badge not-pictured">not pictured</span>'
_SAMPLE = 'p.html: figure "A sample screen. More words." (line 1)'


def _marked(reason: str = "admin only") -> str:
    return f'<li data-not-pictured="{reason}">{_BADGE} <b>Thing.</b> Words.</li>'


def test_matching_figure_and_legend_pass():
    html = (
        _figure([1, 2, 3]) + "\n  <!-- c -->\n" + _legend("<li>a</li>", "<li>b</li>", "<li>c</li>")
    )
    assert scan_page("p.html", html) == []


def test_a_legend_class_with_a_modifier_is_a_legend():
    html = _figure([1]) + _legend("<li>a</li>", "<li>b</li>", cls="legend blue")
    assert scan_page("p.html", html) == [
        f"{_SAMPLE}: legend item(s) 2 have no pin "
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
            f"{_SAMPLE}, legend item 2 (line 1): data-not-pictured has no reason"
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
        'admin-setup.html: legend at line 1: an <ol class="legend"> must come right after a '
        "figure with at least one pin, with only whitespace or comments between (the thing "
        'before it is <p> (line 1)); a list that explains no picture is <ol class="list">'
    ]


def test_a_legend_first_in_its_parent_fails():
    problems = scan_page("p.html", "<div>\n" + _legend("<li>a</li>") + "</div>")
    assert len(problems) == 1
    assert "(the thing before it is nothing)" in problems[0]


def test_a_second_legend_after_a_figure_fails():
    html = _figure([1]) + _legend("<li>a</li>") + _legend("<li>b</li>")
    problems = scan_page("p.html", html)
    assert len(problems) == 1
    assert "(the thing before it is the legend at line 1)" in problems[0]


def test_a_legend_after_an_unpinned_figure_fails():
    html = _figure([]) + _legend("<li>a</li>")
    problems = scan_page("p.html", html)
    assert len(problems) == 1
    assert "before it has no pins" in problems[0]


def test_prose_between_a_figure_and_its_legend_fails_on_both_sides():
    html = _figure([1]) + "<p>Prose.</p>" + _legend("<li>a</li>")
    assert scan_page("p.html", html) == [
        f"{_SAMPLE}: has pins but the next thing after it is <p> (line 1), "
        'not an <ol class="legend">',
        'p.html: legend at line 1: an <ol class="legend"> must come right after a figure with '
        "at least one pin, with only whitespace or comments between (the thing before it is "
        '<p> (line 1)); a list that explains no picture is <ol class="list">',
    ]


def test_bare_text_between_a_figure_and_its_legend_fails():
    html = _figure([1]) + " Words. " + _legend("<li>a</li>")
    problems = scan_page("p.html", html)
    assert len(problems) == 2
    assert "the next thing after it is text" in problems[0]
    assert "(the thing before it is text)" in problems[1]


def test_a_legend_in_another_parent_does_not_pair():
    # The old document-order pairing accepted a legend several sections later.
    html = (
        "<section>"
        + _figure([1])
        + "</section><section><h2>Next</h2>"
        + _legend("<li>a</li>")
        + "</section>"
    )
    problems = scan_page("p.html", html)
    assert len(problems) == 2
    assert "the next thing after it is nothing" in problems[0]
    assert "(the thing before it is <h2> (line 1))" in problems[1]


def test_a_figure_with_pins_and_no_legend_fails():
    html = _figure([1]) + _figure([1, 2], caption="Second.") + _legend("<li>a</li>", "<li>b</li>")
    problems = scan_page("p.html", html)
    assert problems == [
        f"{_SAMPLE}: has pins but the next thing after it is <figure> (line 1), "
        'not an <ol class="legend">'
    ]


def test_an_unpinned_figure_without_a_legend_passes_and_a_list_is_not_a_legend():
    html = _figure([]) + '<ol class="list"><li>a</li></ol>'
    assert scan_page("p.html", html) == []


def test_pin_values_with_surrounding_whitespace_are_read_as_their_number():
    """Outcome: " 1 " is pin 1 (the drawn pin shows 1), so the pair matches."""
    html = _figure([" 1 ", "\t2\n"]) + _legend("<li>a</li>", "<li>b</li>")
    assert scan_page("p.html", html) == []


def test_pin_zero_fails():
    """Outcome: "0" fails; pins count from 1, and legend positions start at 1."""
    html = _figure(["0", 1]) + _legend("<li>a</li>")
    assert scan_page("p.html", html) == [
        f'{_SAMPLE}: pin data-anno="0" starts with 0; pins are numbered from 1 with no leading zero'
    ]


def test_a_leading_zero_fails_and_says_so():
    """Outcome: "01" fails (the drawn pin would show "01"), and is not counted as pin 1."""
    html = _figure(["01"]) + _legend("<li>a</li>")
    assert scan_page("p.html", html) == [
        f'{_SAMPLE}: pin data-anno="01" starts with 0; pins are numbered from 1 with no '
        "leading zero",
        f"{_SAMPLE}: legend item(s) 1 have no pin in the figure; add the pin, or mark the "
        "item data-not-pictured with its reason",
    ]


def test_a_pin_that_is_not_a_number_fails():
    """Outcome: "2b", "", and "two" fail, each named, and none is counted."""
    for value in ("2b", "", "two", "1.0", "-1"):
        html = _figure([1, value]) + _legend("<li>a</li>")
        assert scan_page("p.html", html) == [
            f'{_SAMPLE}: pin data-anno="{value}" is not a whole number written in plain digits'
        ], value


def test_a_repeated_pin_number_fails():
    """Outcome: two pins with one number fail; the reader sees two 2s for one item."""
    html = _figure([1, 2, 2]) + _legend("<li>a</li>", "<li>b</li>")
    assert scan_page("p.html", html) == [
        f"{_SAMPLE}: pin(s) 2 appear more than once; each legend item has one pin"
    ]


def test_data_anno_on_the_figure_element_is_not_a_pin_and_fails():
    html = (
        '<figure class="shot" data-anno="2"><div class="shot-stage">'
        '<span data-anno="1">x</span></div></figure>' + _legend("<li>a</li>", "<li>b</li>")
    )
    problems = scan_page("p.html", html)
    assert problems == [
        'p.html: figure at line 1: data-anno="2" on <figure> (line 1) is outside every '
        ".shot-stage, so annotate.js never draws it; a pin goes on an element inside the "
        "figure's .shot-stage",
        "p.html: figure at line 1: legend item(s) 2 have no pin in the figure; add the pin, "
        "or mark the item data-not-pictured with its reason",
    ]


def test_data_anno_in_the_caption_or_on_the_stage_itself_is_not_a_pin_and_fails():
    for stray in (
        '<p class="shotcap"><b data-anno="2">Cap.</b></p>',
        '<div class="shot-stage" data-anno="2"></div>',
    ):
        html = (
            '<figure><div class="shot-stage"><span data-anno="1">x</span></div>'
            + stray
            + "</figure>"
            + _legend("<li>a</li>", "<li>b</li>")
        )
        problems = scan_page("p.html", html)
        assert len(problems) == 2, stray
        assert 'data-anno="2"' in problems[0] and "outside every .shot-stage" in problems[0]
        assert "legend item(s) 2 have no pin" in problems[1]


def test_data_anno_inside_a_template_or_textarea_is_not_a_pin():
    for wrapper in ("template", "textarea"):
        html = (
            f'<figure><div class="shot-stage"><span data-anno="1">x</span>'
            f'<{wrapper}><span data-anno="2">y</span></{wrapper}></div></figure>'
            + _legend("<li>a</li>", "<li>b</li>")
        )
        problems = scan_page("p.html", html)
        # Item 2 is never matched by the undrawn pin; a parser that reads the wrapper's
        # content as elements also names the stray attribute.
        assert any("legend item(s) 2 have no pin" in p for p in problems), wrapper
        if wrapper == "template":
            assert f"is inside a <{wrapper}>, so annotate.js never draws it" in problems[0]


def test_data_anno_inside_a_script_is_text_and_is_not_read():
    html = (
        '<figure><div class="shot-stage"><span data-anno="1">x</span>'
        '<script type="application/json">{"a": "<span data-anno=\\"2\\">"}</script>'
        "</div></figure>" + _legend("<li>a</li>")
    )
    assert scan_page("p.html", html) == []


def test_data_anno_outside_every_figure_fails():
    for html in (
        '<p><span data-anno="1">x</span></p>',
        '<div class="shot-stage"><i data-anno="1"></i></div>',
    ):
        problems = scan_page("p.html", html)
        assert len(problems) == 1, html
        assert problems[0].startswith('p.html: data-anno="1" on <')


def test_a_nested_list_in_a_legend_item_fails():
    """The legend counter numbers nested items, so "b" would render as 5, not 2."""
    for inner in ("ol", "ul"):
        html = _figure([1, 2]) + _legend(
            f"<li>a<{inner}><li>x</li><li>y</li><li>z</li></{inner}></li>", "<li>b</li>"
        )
        assert scan_page("p.html", html) == [
            f"{_SAMPLE}, legend item 1 (line 1): contains a nested <{inner}> (line 1); the "
            "legend numbers nested items too, so the numbers after it go wrong"
        ], inner


def test_an_item_without_an_end_tag_ends_at_the_next_item():
    html = _figure([1, 2]) + '<ol class="legend"><li>a<li>b</ol>'
    assert scan_page("p.html", html) == []


def test_a_paragraph_without_an_end_tag_ends_before_the_figure():
    html = "<div><p>Intro." + _figure([1]) + _legend("<li>a</li>") + "</div>"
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
