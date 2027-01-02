"""The one CSV reader for an uploaded import file (issue #1574).

Inventory's device and template importers and cabling's topology importer read a
caller's CSV through ``read_csv_rows``. Four things make it safe for any text a
client can upload:

- The text is opened with ``newline=""``, the csv module's documented way to read
  input, so ``\\n``, ``\\r\\n``, and bare ``\\r`` line endings are all read as line
  ends (a file saved with classic Mac line endings imports), a bare ``\\r`` in an
  unquoted cell ends the line the way a spreadsheet reads it, and a line break
  inside a quoted cell is kept.
- The csv module's field limit (process-wide, 131,072 characters by default) is
  raised for the read to the length of the text, so no field of the file can pass
  it: a cell is never longer than the text it sits in. The previous limit is put
  back before the function returns or raises. The importers call this on worker
  threads (``herd_common.bulk_work``, issue #1417), so two imports can read at
  once; the raise, the read, and the restore run under ``_FIELD_LIMIT_LOCK``, so
  one read never puts back a limit under another read still in progress (which
  made an honest long cell a 422 and could leave the limit raised for good), and
  the limit is at its previous value whenever no read is running. Reads wait for
  each other, never for the event loop: call this from a worker thread, never on
  the loop, where waiting for the lock would hold every request. A CSV reader on
  another thread that does not take the lock could see the raised limit; the
  services that call this read no other CSV.
- A file whose rows would be read as something other than what it says is refused whole,
  with 422 and a fixed sentence that names the line the row began on and never a cell
  (issue #2611). The classes under ``CsvRowUnreadable`` are the list of what that is.
- Anything else the csv module refuses (``csv.Error``) answers 422 with a fixed
  detail naming the physical line the reader had reached, never the module's own
  text and never a cell.

``read_csv_table`` is a second reader, for a table whose layout is not known yet (issue
#2608): it answers each row as a list of cells with the lines the row began and ended on, takes the
separator, and refuses what breaks the rules of quotation marks as ``read_csv_rows`` does. How
many cells a row should have, and so whether one is broken or too long, is its caller's to
say. It holds the same lock and restores the same limit.
"""

from __future__ import annotations

import csv
import io
import itertools
import re
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import NamedTuple

from fastapi import HTTPException

# The 422 detail for a CSV the csv module cannot read. `{line}` is the number of
# physical lines the reader had read when it stopped, the header being line 1; it is
# a count, never text from the file.
CSV_UNREADABLE_DETAIL = "Invalid CSV: line {line} could not be read; fix it and retry"

# The 422 detail for a CSV that is not well formed. `{line}` is the line the row began on,
# the header being line 1, and `{why}` is the `why` of a class below.
CSV_MALFORMED_DETAIL = (
    "Invalid CSV: the row that begins on line {line} could not be read: {why}. "
    "Nothing was imported; fix the file and retry"
)

# Held for the raise of the field limit, the read, and the restore (issue #1417).
_FIELD_LIMIT_LOCK = threading.Lock()


def _field_limit_for(text: str) -> int:
    """The field limit for reading ``text``: never below the module's current one,
    and never below the length of the text, so no field of ``text`` can exceed it."""
    return max(csv.field_size_limit(), len(text))


@contextmanager
def _lifted_field_limit(text: str) -> Iterator[None]:
    """The field limit raised for reading ``text``, one reading at a time, and put back."""
    with _FIELD_LIMIT_LOCK:
        previous = csv.field_size_limit(_field_limit_for(text))
        try:
            yield
        finally:
            csv.field_size_limit(previous)


class CsvRow(NamedTuple):
    """One row as it stands in the text: the number of the line it began on, from 1, its
    cells, unchanged, and the line it ended on, a later one where a line end stands inside
    quotation marks. An empty line is a row of no cells."""

    line: int
    cells: list[str]
    last_line: int


class CsvRowUnreadable(Exception):
    """The row that began on ``line`` cannot be read as what it says. Raised as itself when
    the csv module refuses the row for another reason than those of the classes below."""

    detail = CSV_UNREADABLE_DETAIL
    why = ""

    def __init__(self, line: int, reached: int | None = None) -> None:
        super().__init__(line)
        self.line = line
        # The line the reader was on when it stopped.
        self.reached = line if reached is None else reached

    def __str__(self) -> str:
        if not self.why:
            return self.detail.format(line=self.reached)
        return self.detail.format(line=self.line, why=self.why.format(reached=self.reached))


class CsvMarkNotClosed(CsvRowUnreadable):
    """A quotation mark opens a cell, and none closes it up to the end of the file."""

    detail = CSV_MALFORMED_DETAIL
    why = "a quotation mark is opened and not closed"


class CsvTextAfterMark(CsvRowUnreadable):
    """Text follows the mark that closes a cell. A mark left open also reads so: the next one
    in the file closes its cell, and what was meant to be quoted follows."""

    detail = CSV_MALFORMED_DETAIL
    why = (
        "text follows a closing quotation mark on line {reached}, "
        "so a mark is missing or in the wrong place"
    )


class CsvSpaceBeforeMark(CsvRowUnreadable):
    """A cell of the row that began on ``line`` has a space, a tab, or other white space before
    the quotation mark that was meant to open it, so the marks would become a part of the cell,
    and a separator between them would split it."""

    detail = CSV_MALFORMED_DETAIL
    why = "a space or a tab stands before the quotation mark that opens a cell"


class CsvRowBroken(CsvRowUnreadable):
    """A carriage return alone ends the row, in a file whose header line ends otherwise, and the
    row or the one after it is shorter than the header."""

    detail = CSV_MALFORMED_DETAIL
    why = "a carriage return inside it breaks it in two"


class CsvRowTooLong(CsvRowUnreadable):
    """The row has text in a cell beyond those the header line names."""

    detail = CSV_MALFORMED_DETAIL
    why = "it has text in more cells than the header line has"


def _row_at(text: str, separator: str, line: int, strict: bool) -> tuple[int | None, bool]:
    """The row that begins on ``line``, read again: the line the csv module stopped on, None
    when it takes the row, and whether it had asked for a line past the last."""
    past_the_end = False

    def lines() -> Iterator[str]:
        nonlocal past_the_end
        yield from itertools.islice(io.StringIO(text, newline=""), line - 1, None)
        past_the_end = True

    reader = csv.reader(lines(), delimiter=separator, strict=strict)
    try:
        next(reader, None)
    except csv.Error:
        return line - 1 + reader.line_num, past_the_end
    return None, past_the_end


def _unreadable(text: str, separator: str, line: int) -> CsvRowUnreadable:
    """Why the strict reading stopped in the row that begins on ``line``: told by how the row
    reads, never by the csv module's message."""
    reached, past_the_end = _row_at(text, separator, line, strict=True)
    if past_the_end:
        return CsvMarkNotClosed(line, reached)
    taken_when_lenient = _row_at(text, separator, line, strict=False)[0] is None
    return (CsvTextAfterMark if taken_when_lenient else CsvRowUnreadable)(line, reached)


def _rows_of(text: str, separator: str) -> Iterator[CsvRow]:
    """Every row of ``text``, the empty lines among them, read strictly."""
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=separator, strict=True)
    line = 1
    try:
        for cells in reader:
            yield CsvRow(line, cells, reader.line_num)
            line = reader.line_num + 1
    except csv.Error:
        raise _unreadable(text, separator, line) from None


def _refuse_a_space_before_a_mark(rows: Iterable[CsvRow], text: str, separator: str) -> None:
    """A quoted cell may itself hold a space and then a mark. The two are told apart by a
    second reading that skips the spaces: it changes only a cell that was not quoted. The csv
    module skips spaces alone, so the other white space inside a line is read as spaces."""
    as_spaces = {
        ord(char): " " for char in set(text) if char.isspace() and char not in f"\r\n{separator}"
    }
    reader = csv.reader(
        io.StringIO(text.translate(as_spaces), newline=""),
        delimiter=separator,
        strict=True,
        skipinitialspace=True,
    )
    for row in rows:
        try:
            again = next(reader)
        except csv.Error:
            raise CsvSpaceBeforeMark(row.line) from None
        for index, cell in enumerate(row.cells):
            if _space_then_mark(cell) and again[index : index + 1] != [cell.translate(as_spaces)]:
                raise CsvSpaceBeforeMark(row.line)


# Stands in every text that has a space before the mark of a cell, and in many that do not.
_SPACE_AND_MARK = re.compile(r'[^\S\r\n]"')


def _space_then_mark(cell: str) -> bool:
    return cell[:1].isspace() and cell.lstrip().startswith('"')


_LONE_RETURN = re.compile(r"\r(?!\n)")


def _refuse_a_broken_row(text: str) -> None:
    """A carriage return alone ends a line, as in a file with classic Mac line ends. Where the
    header line ends otherwise it may be a part of a cell instead, which then ends the row in
    the middle. The two are told apart by the halves: one of them lacks cells."""
    lines = io.StringIO(text, newline="")

    def ends_in_a_return(row: CsvRow) -> bool:
        return next(itertools.islice(lines, row.last_line - row.line, None)).endswith("\r")

    rows = _rows_of(text, ",")
    header = next(rows)
    if ends_in_a_return(header):
        return
    ended: CsvRow | None = None
    for row in rows:
        if ended and row.cells and min(len(ended.cells), len(row.cells)) < len(header.cells):
            raise CsvRowBroken(ended.line)
        ended = row if ends_in_a_return(row) and row.cells else None


def _has_text_past(width: int, row: CsvRow) -> bool:
    return any(map(str.strip, row.cells[width:]))


def _refuse_a_row_past_the_header(text: str) -> None:
    rows = _rows_of(text, ",")
    width = len(next(rows).cells)
    for row in rows:
        if _has_text_past(width, row):
            raise CsvRowTooLong(row.line)


def _refuse_misread_rows(text: str, header: Iterable[str], rows: list[dict]) -> None:
    """Refuse what the csv module takes and reads as something else than the file says. Each
    check reads the text once more, and only when the rows show that it may be needed."""
    if _SPACE_AND_MARK.search(text):
        cells = itertools.chain(header, itertools.chain.from_iterable(map(dict.values, rows)))
        if any(type(cell) is str and _space_then_mark(cell) for cell in cells):
            _refuse_a_space_before_a_mark(_rows_of(text, ","), text, ",")
    if _LONE_RETURN.search(text):
        _refuse_a_broken_row(text)
    if any(None in row for row in rows):
        _refuse_a_row_past_the_header(text)


def _read_dicts(text: str) -> list[dict]:
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    try:
        rows = list(reader)
    except csv.Error:
        # Read again to say which row and why: a dict reader does not tell where a row began.
        for _ in _rows_of(text, ","):
            pass
        raise
    _refuse_misread_rows(text, reader.fieldnames or [], rows)
    return rows


def read_csv_rows(text: str) -> list[dict]:
    """Read ``text`` (an already decoded import file) as CSV with a header row.

    Returns one dict per data row, keyed by the header, as ``csv.DictReader``
    builds it (a short row's missing cells are ``None``; a long row's extra cells, which are
    blank, sit under the key ``None``). Raises ``HTTPException(422)`` for a text that is not
    well formed: each class under ``CsvRowUnreadable`` says what that is.
    """
    with _lifted_field_limit(text):
        try:
            return _read_dicts(text)
        except CsvRowUnreadable as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None


def read_csv_table(text: str, separator: str) -> list[CsvRow]:
    """Every row of ``text``, the empty lines among them, split at ``separator``.

    A quotation mark that is never closed raises ``CsvMarkNotClosed``, text after a closing one
    ``CsvTextAfterMark``, and white space before the mark that opens a cell
    ``CsvSpaceBeforeMark``, each a ``CsvRowUnreadable``. A mark inside any other cell that does
    not begin with one is a character of the cell. No header is assumed and nothing is judged:
    how many cells a row should have is the caller's to say.
    """
    with _lifted_field_limit(text):
        rows = list(_rows_of(text, separator))
        if any(_space_then_mark(cell) for row in rows for cell in row.cells):
            _refuse_a_space_before_a_mark(rows, text, separator)
    return rows


__all__ = [
    "CSV_MALFORMED_DETAIL",
    "CSV_UNREADABLE_DETAIL",
    "CsvMarkNotClosed",
    "CsvRow",
    "CsvRowBroken",
    "CsvRowTooLong",
    "CsvRowUnreadable",
    "CsvSpaceBeforeMark",
    "CsvTextAfterMark",
    "read_csv_rows",
    "read_csv_table",
]
