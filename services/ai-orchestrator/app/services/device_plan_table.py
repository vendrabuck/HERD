"""An administrator's table, read by HERD alone (ADR 0020, issue #2608).

`read_table` turns the bytes of a CSV file, or of pasted text, into columns known by their
number and rows of cells, or raises PlanRefused. What it cannot know for certain it does not
guess: a row with more cells than the header keeps none of them, since no cell is sure of
its place, and nothing is left out without a count. Which columns the model hears of is in
`device_plan_columns.py`, how a cell becomes a value in `device_plan_cells.py`. Nothing here
logs or stores.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from herd_common.csv_import import CsvRow, CsvRowUnreadable, CsvSpaceBeforeMark, read_csv_table

from app.services.device_plan import PlanRefused
from app.services.device_plan_shapes import looks_like_data

TABLE_MAX_BYTES = 1024 * 1024
MAX_TABLE_ROWS = 500
MAX_TABLE_COLUMNS = 60

SeparatorName = Literal["comma", "tab", "semicolon"]
SEPARATORS: dict[SeparatorName, str] = {"comma": ",", "tab": "\t", "semicolon": ";"}


@dataclass(frozen=True)
class Column:
    number: int
    # "Column 4" where the table gives none.
    header: str
    # How many of its cells, the header among them, lost spaces at an end.
    trimmed: int


@dataclass(frozen=True)
class TableRow:
    """One line of the table. `cells` has one text for each column, without the spaces at its
    ends; it is empty for a line with more cells than there are columns (`is_long`)."""

    line: int
    # A later line where a quotation mark carries the row over more than one. A value may hold a
    # line break; a mark left open takes in the devices below it, which then have no row.
    last_line: int
    cells: list[str]
    # The cells of a long line, which belong to no column; none where they are more than a
    # table may have columns. Only the warning `lines_like_headers` reads them: under a title
    # such a line may hold the real headers.
    unplaced: list[str]
    # How many cells the line has; for a long one, up to its last that is not empty.
    count: int
    # The line is judged by its whole count of cells, empty cells at the end counted: they
    # would hide one too many or one too few. It is held against the table's `cells_in_a_line`
    # and against the count most lines have (`_usual`): where the two differ, a line with the
    # header's count is the odd one, and its cells are the ones that moved.
    is_short: bool
    is_long: bool
    # More cells, and the ones past the count empty: a separator that is part of a value may
    # have moved the others, as in a long line, but every value has a column.
    has_extra: bool


@dataclass(frozen=True)
class Table:
    separator: SeparatorName
    # 0 when the table has no header.
    header_line: int
    # A warning for the person: the line reads like one of the devices.
    header_looks_like_device: bool
    # How many cells a line should have (`_count`): `columns` can be fewer.
    cells_in_a_line: int
    # Lines with nothing in them, and lines with something above the header: neither is a row.
    empty_lines: int
    lines_above: int
    columns: list[Column]
    rows: list[TableRow]


def read_table(raw: bytes, separator: SeparatorName | None, header_line: int | None) -> Table:
    """The table in `raw`. An absent `separator` is found (`_find_separator`), and 0 says that
    no line holds the headers. An absent `header_line` is the first line that is not empty: a
    guess to show the person, on which no plan is made."""
    text = _text_of(raw)
    first = header_line or 1
    if separator is None:
        separator = _find_separator(text, first)
    lines = _read(text, separator)
    filled = [line for line in lines if not _is_empty(line)]
    body = [line for line in filled if line.line >= first]
    if not body:
        raise _no_rows()
    header = None if header_line == 0 else body.pop(0)
    if header:
        _judge_header(header, header_line)
    if not body:
        raise _no_rows()
    if len(body) > MAX_TABLE_ROWS:
        raise PlanRefused(
            422,
            "too_many_rows",
            f"The table has {len(body)} devices, and one plan holds at most {MAX_TABLE_ROWS}. No "
            "plan was made. Split the table.",
        )
    count = _count(header, body)
    usual = _usual(count, body)
    width = _width(count, header, body)
    if width > MAX_TABLE_COLUMNS:
        raise PlanRefused(
            422,
            "too_many_columns",
            f"The table has {width} columns, and HERD reads at most {MAX_TABLE_COLUMNS}. No plan "
            "was made. Remove the ones that are not needed.",
        )
    rows = [_row(line, count, usual, width) for line in body]
    return Table(
        separator=separator,
        header_line=header.line if header else 0,
        header_looks_like_device=header is not None
        and (looks_like_data(header.cells) or _stands_again(header, rows)),
        cells_in_a_line=count,
        empty_lines=len(lines) - len(filled),
        lines_above=len(filled) - len(body) - (1 if header else 0),
        columns=_columns(header, body, width),
        rows=rows,
    )


def header_line_needed() -> PlanRefused:
    return PlanRefused(
        422,
        "header_line_needed",
        "This request does not say which line of the table holds the headers, so no plan was "
        "made. Look at the columns HERD reads in this table and name that line (`header_line`, "
        "0 when there is none).",
    )


def _judge_header(header: CsvRow, header_line: int | None) -> None:
    """The headers are the named line and no more. A quotation mark can carry their row over
    the lines below it, and nothing tells a header written on two lines from a mark left open
    by mistake, which takes in the devices down to the next one."""
    if header_line and header.line != header_line:
        raise PlanRefused(
            422,
            "no_header_line",
            f"No row of the table begins on line {header_line}, so it cannot be the header. "
            "No plan was made. Choose the line that holds the headers.",
        )
    if header.last_line > header.line:
        raise PlanRefused(
            422,
            "header_over_lines",
            f"The row of headers that begins on line {header.line} holds a quotation mark that is "
            "not closed on that line, so the lines below it would be read as headers too. No plan "
            "was made. Close the mark on that line, remove the line break inside the header, or "
            "name another line.",
        )


def _text_of(raw: bytes) -> str:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = None
    # UTF-16 without its mark decodes, with a NUL beside each letter.
    if text is None or "\x00" in text:
        raise PlanRefused(
            422,
            "table_not_text",
            "This is not UTF-8 text, so no plan was made. In a spreadsheet program, save the "
            'table as "CSV UTF-8" and choose that file.',
        )
    return text


def _find_separator(text: str, first: int) -> SeparatorName:
    """The one separator that gives every row from line `first` on the same count of cells,
    at least two. A text that holds none of them is a table of one column."""
    occurring = [name for name, char in SEPARATORS.items() if char in text]
    if not occurring:
        return "comma"
    fitting: list[SeparatorName] = []
    unreadable: list[PlanRefused] = []
    for name in occurring:
        try:
            lines = _read(text, name)
        except PlanRefused as exc:
            unreadable.append(exc)
            continue
        counts = {len(line.cells) for line in lines if line.line >= first and not _is_empty(line)}
        if not counts:
            # No row there, whatever splits it: the caller says so.
            return name
        if len(counts) == 1 and min(counts) >= 2:
            fitting.append(name)
    if len(fitting) == 1:
        return fitting[0]
    if len(unreadable) == len(occurring):
        raise unreadable[0]
    raise PlanRefused(
        422,
        "separator_unclear",
        "HERD cannot tell which character separates the columns, so no plan was made. Choose "
        "comma, tab, or semicolon.",
    )


def _read(text: str, separator: SeparatorName) -> list[CsvRow]:
    try:
        return read_csv_table(text, SEPARATORS[separator])
    except CsvRowUnreadable as exc:
        line, why = exc.line, "a quotation mark is not closed, or text follows one"
        if isinstance(exc, CsvSpaceBeforeMark):
            why = "a space or a tab stands before a quotation mark. Remove it"
    raise PlanRefused(
        422,
        "table_not_read",
        f"The row that begins on line {line} could not be read: {why}. No plan was made.",
    )


def _no_rows() -> PlanRefused:
    return PlanRefused(
        422, "no_rows", "The table has no row under its header, so no plan was made."
    )


def _is_empty(line: CsvRow) -> bool:
    return not any(map(str.strip, line.cells))


def _last(line: CsvRow) -> int:
    """How many cells the line has up to its last that is not empty."""
    return max((n for n, cell in enumerate(line.cells, start=1) if cell.strip()), default=0)


def _count(header: CsvRow | None, body: Sequence[CsvRow]) -> int:
    """How many cells a line should have: the header's count, or without a header the count
    most lines have, the smaller of two as frequent."""
    if header:
        return len(header.cells)
    times = Counter(len(line.cells) for line in body)
    return min(times, key=lambda cells: (-times[cells], cells))


def _usual(count: int, body: Sequence[CsvRow]) -> int:
    """How many cells most lines have; `count` where as many have that."""
    times = Counter(len(line.cells) for line in body)
    return max(times, key=lambda cells: (times[cells], cells == count))


def _width(count: int, header: CsvRow | None, body: Sequence[CsvRow]) -> int:
    """How many columns the table has: `count`, without those at the end that have no header
    and no cell."""
    lines = [header, *body] if header else body
    return max((last for line in lines if (last := _last(line)) <= count), default=count)


def _columns(header: CsvRow | None, body: Sequence[CsvRow], width: int) -> list[Column]:
    counted = [line for line in body if _last(line) <= width]
    if header:
        counted.append(header)
    columns = []
    for index in range(width):
        cells = [line.cells[index] for line in counted if index < len(line.cells)]
        given = header.cells[index].strip() if header and index < len(header.cells) else ""
        columns.append(
            Column(
                number=index + 1,
                header=given or f"Column {index + 1}",
                trimmed=sum(cell != cell.strip() for cell in cells),
            )
        )
    return columns


def _stands_again(header: CsvRow, rows: Sequence[TableRow]) -> bool:
    """Whether a cell of the header line is, letter for letter, the value of a row in the same
    column, as a rack or a password that two devices share is where the table has no header."""
    names = [cell.strip() for cell in header.cells]
    return any(
        name and name == cell for row in rows for name, cell in zip(names, row.cells, strict=False)
    )


def _row(line: CsvRow, count: int, usual: int, width: int) -> TableRow:
    last, found = _last(line), len(line.cells)
    if last > count:
        unplaced = line.cells[:last] if last <= MAX_TABLE_COLUMNS else []
        return TableRow(
            line.line,
            line.last_line,
            [],
            unplaced,
            last,
            is_short=False,
            is_long=True,
            has_extra=False,
        )
    cells = [cell.strip() for cell in line.cells[:width]] + [""] * (width - found)
    return TableRow(
        line.line,
        line.last_line,
        cells,
        [],
        found,
        is_short=found < max(count, usual),
        is_long=False,
        has_extra=found > min(count, usual),
    )
