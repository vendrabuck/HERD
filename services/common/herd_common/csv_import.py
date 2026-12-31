"""The one CSV reader for an uploaded import file (issue #1574).

Inventory's device and template importers and cabling's topology importer read a
caller's CSV through ``read_csv_rows``. Three things make it safe for any text a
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
- Anything the csv module still refuses (``csv.Error``) answers 422 with a fixed
  detail naming the physical line the reader had reached, never the module's own
  text and never a cell.

``read_csv_table`` is a second reader, for a table whose layout is not known yet (issue
#2608): it answers each row as a list of cells with the lines the row began and ended on, takes the
separator, and reads strictly, so a quotation mark that is not closed is an error and never
a shorter table. It holds the same lock and restores the same limit.
"""

from __future__ import annotations

import csv
import io
import threading
from typing import NamedTuple

from fastapi import HTTPException

# The 422 detail for a CSV the csv module cannot read. `{line}` is the number of
# physical lines the reader had read when it stopped, the header being line 1; it is
# a count, never text from the file.
CSV_UNREADABLE_DETAIL = "Invalid CSV: line {line} could not be read; fix it and retry"

# Held for the raise of the field limit, the read, and the restore (issue #1417).
_FIELD_LIMIT_LOCK = threading.Lock()


def _field_limit_for(text: str) -> int:
    """The field limit for reading ``text``: never below the module's current one,
    and never below the length of the text, so no field of ``text`` can exceed it."""
    return max(csv.field_size_limit(), len(text))


def read_csv_rows(text: str) -> list[dict]:
    """Read ``text`` (an already decoded import file) as CSV with a header row.

    Returns one dict per data row, keyed by the header, as ``csv.DictReader``
    builds it (a short row's missing cells are ``None``; a long row's extra cells
    sit under the key ``None``). Raises ``HTTPException(422)`` with
    ``CSV_UNREADABLE_DETAIL`` when the csv module refuses the text.
    """
    with _FIELD_LIMIT_LOCK:
        previous = csv.field_size_limit(_field_limit_for(text))
        reader = csv.DictReader(io.StringIO(text, newline=""))
        try:
            return list(reader)
        except csv.Error:
            # `reader.line_num` is updated only after a row is returned; the inner
            # reader's count includes the line it was reading when it refused.
            raise HTTPException(
                status_code=422, detail=CSV_UNREADABLE_DETAIL.format(line=reader.reader.line_num)
            ) from None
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
    """The row that began on ``line`` breaks the rules of quotation marks."""

    def __init__(self, line: int) -> None:
        super().__init__(line)
        self.line = line


class CsvSpaceBeforeMark(CsvRowUnreadable):
    """A cell of the row that began on ``line`` has a space, a tab, or other white space before
    the quotation mark that was meant to open it, so the marks would become a part of the cell,
    and a separator between them would split it."""


def _refuse_a_space_before_a_mark(rows: list[CsvRow], text: str, separator: str) -> None:
    """A quoted cell may itself hold a space and then a mark. The two are told apart by a
    second reading that skips the spaces: it changes only a cell that was not quoted. The csv
    module skips spaces alone, so the other white space inside a line is read as spaces."""
    if not any(_space_then_mark(cell) for row in rows for cell in row.cells):
        return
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


def _space_then_mark(cell: str) -> bool:
    return cell[:1].isspace() and cell.lstrip().startswith('"')


def read_csv_table(text: str, separator: str) -> list[CsvRow]:
    """Every row of ``text``, the empty lines among them, split at ``separator``.

    A quotation mark that is never closed, or text after a closing one, raises
    ``CsvRowUnreadable``, and white space before the mark that opens a cell its
    ``CsvSpaceBeforeMark``. A mark inside any other cell that does not begin with one is a
    character of the cell. No header is assumed and nothing is judged: how many cells a row should
    have is the caller's to say.
    """
    rows: list[CsvRow] = []
    with _FIELD_LIMIT_LOCK:
        previous = csv.field_size_limit(_field_limit_for(text))
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=separator, strict=True)
        line = 1
        try:
            for cells in reader:
                rows.append(CsvRow(line, cells, reader.line_num))
                line = reader.line_num + 1
            _refuse_a_space_before_a_mark(rows, text, separator)
        except csv.Error:
            raise CsvRowUnreadable(line) from None
        finally:
            csv.field_size_limit(previous)
    return rows


__all__ = [
    "CSV_UNREADABLE_DETAIL",
    "CsvRow",
    "CsvRowUnreadable",
    "CsvSpaceBeforeMark",
    "read_csv_rows",
    "read_csv_table",
]
