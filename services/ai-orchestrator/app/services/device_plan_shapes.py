"""What kind of text a cell holds, in words that carry nothing of the cell (ADR 0020,
issue #2608).

The model is told the shapes of a few cells of each column and never gets a cell of a data
line. `CellShape` is the whole set of answers, and `shape_of` THE one place a cell becomes one
of them: the answer is chosen from the set and never built from the cell. A shape is there
because it speaks for a kind of field. One that would only narrow a password (its length, its
signs, how it begins) is left out: whatever is no address, number, yes or no, date, or host
name is told apart by white space alone.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from ipaddress import ip_interface
from typing import Literal, get_args

CellShape = Literal[
    "empty",
    "IPv4 address",
    "IPv6 address",
    "MAC address",
    "whole number",
    "number with a point",
    "yes or no",
    "date",
    "host name",
    "one word",
    "several words",
]
SHAPES: tuple[CellShape, ...] = get_args(CellShape)

_ADDRESSES = frozenset({"IPv4 address", "IPv6 address", "MAC address"})
# What a header is not. A header can well be a word, or a path such as `mgmt.port.ip`.
_OF_DATA = _ADDRESSES | {"whole number", "number with a point", "yes or no", "date"}

# The words inventory's import reads for its own `exclusive` column, copies of the constants
# in services/inventory/app/services/bulk_service.py
# (tests/unit/test_import_boolean_words_parity.py keeps them equal).
TRUE_WORDS = frozenset({"1", "true", "yes", "y"})
FALSE_WORDS = frozenset({"0", "false", "no", "n"})

NUMBER = re.compile(r"-?[0-9]+(\.[0-9]+)?")
_MAC = re.compile(
    r"[0-9A-Fa-f]{2}([:-])[0-9A-Fa-f]{2}(\1[0-9A-Fa-f]{2}){4}|[0-9A-Fa-f]{4}(\.[0-9A-Fa-f]{4}){2}"
)
_YEAR_FIRST = r"[0-9]{4}(?P<a>[-/.])[0-9]{1,2}(?P=a)[0-9]{1,2}"
_YEAR_LAST = r"[0-9]{1,2}(?P<b>[-/.])[0-9]{1,2}(?P=b)[0-9]{4}"
_DATE = re.compile(rf"({_YEAR_FIRST}|{_YEAR_LAST})([ T][0-9:.+Z-]+)?")
# With a domain of two names at least: a shorter one is `one word`, as a password would be.
_HOST = re.compile(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+\.[A-Za-z]{2,}")


def shape_of(cell: str) -> CellShape:
    """The one shape of a cell, the first of these that fits."""
    text = cell.strip()
    if not text:
        return "empty"
    version = _address_version(text)
    if version:
        return "IPv4 address" if version == 4 else "IPv6 address"
    if _MAC.fullmatch(text):
        return "MAC address"
    number = NUMBER.fullmatch(text)
    if number:
        return "number with a point" if number[1] else "whole number"
    if text.lower() in TRUE_WORDS | FALSE_WORDS:
        return "yes or no"
    if _DATE.fullmatch(text):
        return "date"
    if _HOST.fullmatch(text):
        return "host name"
    return "several words" if len(text.split(maxsplit=1)) > 1 else "one word"


def _address_version(text: str) -> int | None:
    """4 or 6 for an address, with or without the length of its network."""
    try:
        return ip_interface(text).version
    except ValueError:
        return None


def shapes_of(cells: Iterable[str]) -> dict[CellShape, int]:
    """How many of the cells have each shape, in the order of the set."""
    times = Counter(map(shape_of, cells))
    return {shape: times[shape] for shape in SHAPES if times[shape]}


def looks_like_data(cells: Sequence[str]) -> bool:
    """Whether a line reads like one of devices rather than of headers: a cell is an address or
    has one among its words, or more than half of the cells that are not empty are data. A
    warning for the person: nothing the model gets depends on it."""
    filled = [cell for cell in cells if cell.strip()]
    return any(shape_of(word) in _ADDRESSES for cell in filled for word in cell.split()) or (
        2 * sum(shape_of(cell) in _OF_DATA for cell in filled) > len(filled)
    )
