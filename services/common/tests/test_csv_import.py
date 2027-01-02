"""Unit tests for the shared import CSV reader (issues #1574 and #2611).

Before the reader existed, each importer wrapped its text in `io.StringIO(text)`
and iterated `csv.DictReader` with no handler: a cell over the csv module's field
limit (131,072 characters by default) or a bare carriage return outside quotes
raised `csv.Error`, and the route answered 500. It then read a file whose quotation marks
do not match, or whose rows are broken, as rows the file does not hold: `_MALFORMED` is the
table of what is refused instead, `_READ_AS_WRITTEN` of what looks odd and is not.
"""

import csv
import io
import json
import random
import threading
import time

import pytest
from fastapi import HTTPException
from herd_common import csv_import
from herd_common.csv_import import (
    CSV_MALFORMED_DETAIL,
    CSV_UNREADABLE_DETAIL,
    CsvMarkNotClosed,
    CsvRowUnreadable,
    CsvSpaceBeforeMark,
    CsvTextAfterMark,
    read_csv_rows,
    read_csv_table,
)

_DEFAULT_FIELD_LIMIT = 131_072


@pytest.fixture(autouse=True)
def _default_field_limit():
    """Every test starts and must end at the module's default limit."""
    assert csv.field_size_limit() == _DEFAULT_FIELD_LIMIT
    yield
    assert csv.field_size_limit() == _DEFAULT_FIELD_LIMIT


def test_the_detail_is_fixed_and_names_only_a_line():
    assert CSV_UNREADABLE_DETAIL.format(line=7) == (
        "Invalid CSV: line 7 could not be read; fix it and retry"
    )
    assert CSV_MALFORMED_DETAIL.format(line=7, why="it has a fault") == (
        "Invalid CSV: the row that begins on line 7 could not be read: it has a fault. "
        "Nothing was imported; fix the file and retry"
    )


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
def test_every_line_ending_reads_the_same_rows(ending):
    text = ending.join(["name,model", "a,m1", "b,m2"]) + ending
    assert read_csv_rows(text) == [
        {"name": "a", "model": "m1"},
        {"name": "b", "model": "m2"},
    ]


def test_a_cr_only_file_without_a_final_line_end_reads():
    assert read_csv_rows("name,model\ra,m1\rb,m2") == [
        {"name": "a", "model": "m1"},
        {"name": "b", "model": "m2"},
    ]


@pytest.mark.parametrize("brk", ["\r", "\n", "\r\n"], ids=["cr", "lf", "crlf"])
def test_a_line_break_inside_a_quoted_cell_is_kept(brk):
    assert read_csv_rows(f'name,model\n"a{brk}b",m1\n') == [{"name": f"a{brk}b", "model": "m1"}]


@pytest.mark.parametrize("length", [_DEFAULT_FIELD_LIMIT, _DEFAULT_FIELD_LIMIT + 1, 1_000_000])
@pytest.mark.parametrize("quoted", [False, True], ids=["unquoted", "quoted"])
def test_a_cell_past_the_default_field_limit_reads(length, quoted):
    cell = "x" * length
    written = f'"{cell}"' if quoted else cell
    rows = read_csv_rows(f"name,model\n{written},m1\n")
    assert len(rows) == 1
    assert rows[0]["model"] == "m1"
    assert len(rows[0]["name"]) == length


def test_a_header_cell_past_the_default_field_limit_reads():
    header = "h" * (_DEFAULT_FIELD_LIMIT + 1)
    assert read_csv_rows(f"{header}\nv\n") == [{header: "v"}]


def test_the_field_limit_is_the_text_length_and_never_lowered():
    assert csv_import._field_limit_for("") == _DEFAULT_FIELD_LIMIT
    text = "x" * (_DEFAULT_FIELD_LIMIT + 5)
    assert csv_import._field_limit_for(text) == len(text)


def test_the_limit_is_raised_only_during_the_read(monkeypatch):
    seen: list[int] = []
    real_dict_reader = csv.DictReader

    class _Spy(real_dict_reader):
        def __next__(self):
            seen.append(csv.field_size_limit())
            return super().__next__()

    monkeypatch.setattr(csv_import.csv, "DictReader", _Spy)
    text = "name\n" + "x" * 200_000 + "\n"
    read_csv_rows(text)
    assert seen and set(seen) == {len(text)}
    assert csv.field_size_limit() == _DEFAULT_FIELD_LIMIT


def _refusing(monkeypatch, limit: int) -> None:
    """Make the csv module itself refuse any cell longer than `limit`."""
    monkeypatch.setattr(csv_import, "_field_limit_for", lambda text: limit)


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("name_is_long,model\na,m1\n", 1),
        ("name,model\nabcdefghijkl,m1\n", 2),
        ("name,model\na,m1\nb,m2\nabcdefghijkl,m3\n", 4),
        ('name,model\n"a\nb\nc",m1\nabcdefghijkl,m2\n', 5),
        ("name,model\ra,m1\rabcdefghijkl,m2\r", 3),
        ('name,model\n"abcdefghijkl",m1\n', 2),
        ('name,model\n"a\nb",abcdefghijkl\n', 3),
    ],
    ids=[
        "header",
        "first_row",
        "fourth_line",
        "after_a_multiline_cell",
        "cr_lines",
        "quoted",
        "last_line_of_its_row",
    ],
)
def test_a_csv_error_answers_the_fixed_422_naming_the_line(monkeypatch, text, line):
    _refusing(monkeypatch, 8)
    with pytest.raises(HTTPException) as exc:
        read_csv_rows(text)
    assert exc.value.status_code == 422
    assert exc.value.detail == f"Invalid CSV: line {line} could not be read; fix it and retry"
    # Nothing of the module's own error, nor of the file, rides along.
    assert exc.value.__cause__ is None
    assert exc.value.__suppress_context__ is True
    assert "abcdefghijkl" not in exc.value.detail
    assert csv.field_size_limit() == _DEFAULT_FIELD_LIMIT


def test_a_csv_error_puts_the_previous_limit_back(monkeypatch):
    _refusing(monkeypatch, 8)
    with pytest.raises(HTTPException):
        read_csv_rows("name\nabcdefghijkl\n")
    assert csv.field_size_limit() == _DEFAULT_FIELD_LIMIT


def test_the_limit_is_put_back_when_the_read_raises_anything_else(monkeypatch):
    class _Boom(csv.DictReader):
        def __next__(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(csv_import.csv, "DictReader", _Boom)
    with pytest.raises(RuntimeError):
        read_csv_rows("name\n" + "x" * 200_000 + "\n")
    assert csv.field_size_limit() == _DEFAULT_FIELD_LIMIT


# Two imports read at once (issue #1417) ----------------------------------------------
#
# The importers call the reader on worker threads, so two reads can overlap. The field
# limit is process-wide: without the lock, a read that started first could put the
# limit back while a second read was still using its raised one, which made an honest
# long cell a 422 and left the first read's limit in place for good.

_WAIT = 10.0


def test_two_overlapping_reads_never_put_the_limit_back_under_each_other(monkeypatch):
    """The first read holds inside its rows; the second starts, then the first
    finishes, then the second reads its long cell. With the lock the second cannot
    start until the first is done; without it, the first's restore leaves the second
    reading under the default limit. Mutation-checked: removing the `with
    _FIELD_LIMIT_LOCK:` fails this (the second read answers 422, and the autouse
    fixture finds the limit left raised)."""
    first_cell = "y" * (_DEFAULT_FIELD_LIMIT + 5)
    long_cell = "x" * (_DEFAULT_FIELD_LIMIT + 10)
    gates: dict[int, tuple[threading.Event, threading.Event]] = {}
    second_started = threading.Event()  # at the lock, or inside the read without one
    second_ident: list[int] = []
    real_dict_reader = csv.DictReader

    def mark_if_second() -> None:
        if second_ident and threading.get_ident() == second_ident[0]:
            second_started.set()

    class _Gated(real_dict_reader):
        """Holds the first row of a gated thread's read until its gate opens."""

        def __next__(self):
            gate = gates.pop(threading.get_ident(), None)
            if gate is not None:
                inside, go = gate
                mark_if_second()
                inside.set()
                assert go.wait(_WAIT), "the gate never opened"
            return super().__next__()

    class _WatchedLock:
        def __init__(self) -> None:
            self._lock = threading.Lock()

        def __enter__(self):
            mark_if_second()
            self._lock.acquire()
            return self

        def __exit__(self, *exc_info) -> None:
            self._lock.release()

    monkeypatch.setattr(csv_import.csv, "DictReader", _Gated)
    monkeypatch.setattr(csv_import, "_FIELD_LIMIT_LOCK", _WatchedLock())
    results: dict[str, object] = {}

    def read(label: str, cell: str, gate: tuple[threading.Event, threading.Event]) -> None:
        if label == "second":
            second_ident.append(threading.get_ident())
        gates[threading.get_ident()] = gate
        try:
            results[label] = read_csv_rows("name\n" + cell + "\n")
        except Exception as exc:
            results[label] = exc

    first_gate = (threading.Event(), threading.Event())
    second_gate = (threading.Event(), threading.Event())
    first = threading.Thread(target=read, args=("first", first_cell, first_gate))
    second = threading.Thread(target=read, args=("second", long_cell, second_gate))
    try:
        first.start()
        assert first_gate[0].wait(_WAIT), "the first read never started"
        second.start()
        assert second_started.wait(_WAIT), "the second read never started"
        first_gate[1].set()
        first.join(_WAIT)
        assert not first.is_alive()
        assert second_gate[0].wait(_WAIT), "the second read never reached its rows"
        second_gate[1].set()
        second.join(_WAIT)
        assert not second.is_alive()
    finally:
        first_gate[1].set()
        second_gate[1].set()
    assert results["first"] == [{"name": first_cell}]
    assert results["second"] == [{"name": long_cell}]


# --- A file that is not well formed (issue #2611) -----------------------------------------

_OPEN = "a quotation mark is opened and not closed"
_SPACE = "a space or a tab stands before the quotation mark that opens a cell"
_BROKEN = "a carriage return inside it breaks it in two"
_LONG = "it has text in more cells than the header line has"


def _after(line: int) -> str:
    return (
        f"text follows a closing quotation mark on line {line}, "
        "so a mark is missing or in the wrong place"
    )


_MALFORMED = {
    "open, first cell of the first row": ('n,m\n"abc,m1\nb,m2\n', 2, _OPEN),
    "open, a middle row": ('n,m\na,m1\nb,"m2\nc,m3\n', 3, _OPEN),
    "open, last cell of the last row": ('n,m\na,m1\nb,"m2\n', 3, _OPEN),
    "open, last cell, no last line end": ('n,m\na,m1\nb,"m2', 3, _OPEN),
    "open, nothing after the mark": ('n,m\na,"', 2, _OPEN),
    "open, its last mark is an escaped one": ('n,m\na,"m""', 2, _OPEN),
    "open, in the header": ('n,"m\na,m1\n', 1, _OPEN),
    "open, after empty lines": ('n,m\n\n\na,"m1\n', 4, _OPEN),
    "open, after a cell of three lines": ('n,m\n"a\nb\nc",m1\nd,"m2\n', 5, _OPEN),
    "open, crlf": ('n,m\r\na,m1\r\nb,"m2\r\n', 3, _OPEN),
    "open, cr": ('n,m\ra,m1\rb,"m2\r', 3, _OPEN),
    "text after a mark": ('n,m\n"ab"c,m1\n', 2, _after(2)),
    "text after a mark, last cell, no line end": ('n,m\na,"b"c', 2, _after(2)),
    "a space after a mark": ('n,m\n"ab" ,m1\n', 2, _after(2)),
    "text after a mark, in the header": ('"n"x,m\na,m1\n', 1, _after(1)),
    "open, and a later cell is quoted": ('n,m\n"abc,m1\nb,m2\nc,"m3"\n', 2, _after(4)),
    "a mark inside a quoted cell": ('n,m\na,m1\n"19" rack",m2\n', 3, _after(3)),
    "a space before a mark": ('n,m\na, "b"\n', 2, _SPACE),
    "a tab before a mark": ('n,m\n\t"a",b\n', 2, _SPACE),
    "a space before a mark, in the header": ('n, "m"\na,b\n', 1, _SPACE),
    "a space before a mark, no other row": ('n, "m"', 1, _SPACE),
    "a space before a mark that a comma splits": ('n,m,o,p\na, "b, c",,\n', 2, _SPACE),
    "a space before a mark, and so a cell too many": ('n,m\na, "b, c"\n', 2, _SPACE),
    "another white space before a mark": ('n,m\na,\xa0"b"\n', 2, _SPACE),
    "a space before a mark, in a row of three lines": ('n,m\na,m1\n"b\nc\nd", "m2"\n', 3, _SPACE),
    "a space before a mark that the cells past it split": ('n,m\n"b\nc", "a\n', 2, _SPACE),
    "a space before a mark, under a heading that stands twice": ('n,n\n "a, b",c\n', 2, _SPACE),
    "a space before a mark, past the header": ('n,m\na,m1, "x"\n', 2, _SPACE),
    "a space before a mark, after a row that is broken": ('n,m\na\rb,m1\nc, "d"\n', 4, _SPACE),
    "a carriage return in the first cell": ("n,m\r\na\rb,m1\r\n", 2, _BROKEN),
    "a carriage return in the last cell": ("n,m\na,m1\rx\nb,m2\n", 2, _BROKEN),
    "a carriage return in a later row": ("n,m,o\na,1,2\n\nb,1\r1,2\n", 4, _BROKEN),
    "a carriage return, and a quoted line break": ('n,m,o\n"a\nb",1,1\nc,2\r2,2\n', 4, _BROKEN),
    "a carriage return after a quoted one": ('n,m,o\n"a\rb",1,1\nc,2\r2,2\n', 4, _BROKEN),
    "a carriage return in the row after one that ends in one": (
        "n,m,o\na,1,1\rb,2\r2,2\n",
        # The row that is whole is named: its successor, which has too few cells, may be its rest.
        2,
        _BROKEN,
    ),
    "a carriage return, and a cell too many": ("n,m\na\rb,m1,x\n", 2, _BROKEN),
    "text past the header": ("n,m\na,m1\nb,m2,extra\n", 3, _LONG),
    "text past the header after an empty cell": ("n,m\na,m1,,extra\n", 2, _LONG),
    "text past the header, lines counted": ('n,m\n\n"a\nb",m1\nb,m2,x\n', 5, _LONG),
    "text past the header, in a row of two lines": ('n,m\n"a\nb",m1,x\n', 2, _LONG),
    "a line above the header": ("My devices\nn,m\na,m1\n", 2, _LONG),
    "text under an empty first line": ("\nn,m\na,m1\n", 2, _LONG),
}


@pytest.mark.parametrize("case", _MALFORMED)
def test_a_file_that_is_not_well_formed_is_refused_with_the_line_and_the_reason(case):
    text, line, why = _MALFORMED[case]
    with pytest.raises(HTTPException) as exc:
        read_csv_rows(text)
    assert exc.value.status_code == 422
    assert exc.value.detail == CSV_MALFORMED_DETAIL.format(line=line, why=why)
    assert exc.value.__suppress_context__ is True


# What looks odd and is read as it is written, pinned so a change here, or in a later
# Python, shows up as a failure rather than as a surprise in an importer.
_READ_AS_WRITTEN = {
    "empty": ("", []),
    "header only": ("n,m\n", []),
    "only line ends": ("\r\n\r\n", []),
    "a nul": ("n,m\na\x00b,m1\n", [("a\x00b", "m1")]),
    "a mark inside an unquoted cell": ('n,m\n19" rack,m1\n', [('19" rack', "m1")]),
    "json in an unquoted cell": ('n,m\na,{"k": 1}\n', [("a", '{"k": 1}')]),
    "a quoted space and mark": ('n,m\n" ""a""",", ""b"" "\n', [(' "a"', ', "b" ')]),
    "a short row, and a quoted space and mark": (
        'n,m\na\n" ""b""",m2\n',
        [("a", None), (' "b"', "m2")],
    ),
    "a space before a cell with no mark": ("n,m\na, m1\n", [("a", " m1")]),
    "unicode line separators": ("n,m\na\u2028b\x85c,m1\n", [("a\u2028b\x85c", "m1")]),
    "a row with fewer cells": ("n,m\na\nb,m2\n", [("a", None), ("b", "m2")]),
    "empty lines": ("n,m\n\na,m1\n\n\nb,m2\n\n", [("a", "m1"), ("b", "m2")]),
    "cr and a short row": ("n,m\ra\rb,m2\r", [("a", None), ("b", "m2")]),
    "cr cr lf": ("n,m\r\r\na\r\r\nb,m2\r\r\n", [("a", None), ("b", "m2")]),
    "lf, and whole rows that end in cr": ("n,m\na,m1\rb,m2\rc,m3\n", "a1 b2 c3"),
    "lf, and a short row that ends in cr cr lf": ("n,m\na\r\r\nb,m2\n", [("a", None), ("b", "m2")]),
    "an empty line that ends in cr, and a short row": ("n,m\n\ra\n", [("a", None)]),
    "a cr at the end of the file": ("n,m\na,m1\nb\r", [("a", "m1"), ("b", None)]),
    "a quoted cr in a short row": ('n,m\n"a\rb"\nc,m2\n', [("a\rb", None), ("c", "m2")]),
}


@pytest.mark.parametrize("case", _READ_AS_WRITTEN)
def test_what_only_looks_malformed_is_read_as_it_is_written(case):
    text, rows = _READ_AS_WRITTEN[case]
    if isinstance(rows, str):
        rows = [(n, f"m{m}") for n, m in rows.split()]
    assert read_csv_rows(text) == [dict(zip(("n", "m"), row, strict=True)) for row in rows]


def test_empty_cells_past_the_header_are_left_to_the_caller():
    """A file whose lines end in separators, as some tools write them."""
    assert read_csv_rows("n,m\na,m1,\nb,m2,, \n") == [
        {"n": "a", "m": "m1", None: [""]},
        {"n": "b", "m": "m2", None: ["", " "]},
    ]
    assert read_csv_rows('n,m\na,m1,\n" ""b""",m2\n') == [
        {"n": "a", "m": "m1", None: [""]},
        {"n": ' "b"', "m": "m2"},
    ]


# The characters that mean something to CSV, and some that only look as if they did.
_CELL = "ab1 ,\"'\n\r\t;=\u00e9\u2028\ufeff\U0001f5a7"


def _cell(chosen: random.Random) -> str:
    if chosen.random() < 0.2:
        return json.dumps({"k": "".join(chosen.choices(_CELL, k=4)), "l": [1, "", ", x"]})
    return "".join(chosen.choices(_CELL, k=chosen.randrange(7)))


def test_every_file_the_csv_module_writes_is_read_back_as_it_was():
    """3,000 random files, written as both exporters write theirs (`csv.DictWriter` as it
    comes) and with the other line ends and quoting, with and without a last line end."""
    chosen = random.Random("files")
    for _ in range(3000):
        columns = [f"c{n}" for n in range(chosen.randrange(1, 6))]
        rows = [
            {column: _cell(chosen) for column in columns} for _ in range(chosen.randrange(0, 7))
        ]
        ending = chosen.choice(["\r\n", "\r\n", "\n", "\r"])
        quoting = chosen.choice([csv.QUOTE_MINIMAL, csv.QUOTE_MINIMAL, csv.QUOTE_ALL])
        out = io.StringIO(newline="")
        writer = csv.DictWriter(out, columns, lineterminator=ending, quoting=quoting)
        writer.writeheader()
        writer.writerows(rows)
        text = out.getvalue()
        if chosen.random() < 0.3:
            text = text.removesuffix(ending)
        assert read_csv_rows(text) == rows, text


def test_a_mark_left_open_anywhere_in_a_written_file_is_refused_at_its_row():
    """A quotation mark typed before each unquoted cell of 300 random files in turn. The cells
    do not begin with a separator or a line end: after such a cell's own mark the one left open
    would be closed rightly, and no reading can tell."""
    chosen = random.Random("marks")
    tried = 0
    for _ in range(300):
        width = chosen.randrange(1, 5)
        table = [[f"c{n}" for n in range(width)]]
        for _ in range(chosen.randrange(1, 6)):
            table.append(["x" + _cell(chosen) for _ in range(width)])
        line = 1
        for at, row in enumerate(table):
            for column in range(width):
                if any(char in row[column] for char in ',"\r\n'):
                    continue
                cells = [[_written(cell) for cell in line_of] for line_of in table]
                cells[at][column] = '"' + cells[at][column]
                with pytest.raises(HTTPException) as exc:
                    read_csv_rows("".join(",".join(line_of) + "\r\n" for line_of in cells))
                begins = f"Invalid CSV: the row that begins on line {line} could not be read: "
                assert exc.value.detail.startswith(begins)
                assert exc.value.detail[len(begins) :].startswith((_OPEN, "text follows a closing"))
                tried += 1
            line += len(io.StringIO(",".join(map(_written, row)), newline="").readlines())
    assert tried > 1000


def _written(cell: str) -> str:
    out = io.StringIO(newline="")
    csv.writer(out, lineterminator="").writerow([cell, ""])
    return out.getvalue().removesuffix(",")


@pytest.mark.parametrize(
    "file",
    [
        lambda n: 'n,m\n"a,1\n' + "b,2\n" * n,
        lambda n: "n,m\n" + "b,2\n" * n + '"a"x,1\n',
        lambda n: "n,m\n" + "b,2\n" * n + "a,1,x\n",
        lambda n: "n,m\n" + 'b," ""2"\n' * n + 'a, "1"\n',
        lambda n: "n,m\n" + "b,2\r" * n + "a\n",
        lambda n: 'n,m\n"' + "a," * n,
    ],
    ids=["open", "text after", "long", "space", "return", "open in one line"],
)
def test_a_refusal_costs_time_in_proportion_to_the_file(file):
    """Eight times the rows, at most sixteen times the CPU time (the best of five)."""

    def best(text: str) -> float:
        times = []
        for _ in range(5):
            started = time.process_time()
            with pytest.raises(HTTPException):
                read_csv_rows(text)
            times.append(time.process_time() - started)
        return min(times)

    assert best(file(160_000)) < 16 * best(file(20_000))


# --- The reader of a table whose layout is not known (issue #2608) ------------------------


@pytest.mark.parametrize("separator", [",", "\t", ";"])
def test_a_table_written_with_any_quoting_and_line_end_reads_back_as_it_was(separator):
    """400 random tables a separator: rows of any length, cells of any of the characters that
    mean something to CSV, each row on the lines it really begins and ends on."""
    chosen = random.Random(f"tables {separator}")
    letters = "ab ,;\t\"'\n\r\u00e9"
    for _ in range(400):
        rows = [
            ["".join(chosen.choices(letters, k=chosen.randrange(5))) for _ in range(n)]
            for n in chosen.choices(range(1, 6), k=chosen.randrange(1, 8))
        ]
        out = io.StringIO(newline="")
        ending = chosen.choice(["\n", "\r\n", "\r"])
        quoting = chosen.choice([csv.QUOTE_MINIMAL, csv.QUOTE_ALL])
        writer = csv.writer(out, delimiter=separator, lineterminator=ending, quoting=quoting)
        begins, ends = [], []
        for row in rows:
            begins.append(len(io.StringIO(out.getvalue(), newline="").readlines()) + 1)
            writer.writerow(row)
            ends.append(len(io.StringIO(out.getvalue(), newline="").readlines()))
        text = out.getvalue()
        if chosen.random() < 0.5:
            text = text.removesuffix(ending)
        read = read_csv_table(text, separator)
        assert [tuple(row) for row in read] == list(zip(begins, rows, ends, strict=True))


def test_an_empty_line_is_a_row_of_no_cells_and_keeps_the_count():
    rows = read_csv_table('a,b\n\n"x\ny",1\n\nc,d\n', ",")
    assert [tuple(row) for row in rows] == [
        (1, ["a", "b"], 1),
        (2, [], 2),
        (3, ["x\ny", "1"], 4),
        (5, [], 5),
        (6, ["c", "d"], 6),
    ]
    assert read_csv_table("", ",") == []


@pytest.mark.parametrize(
    ("text", "line", "kind"),
    [
        ('a,b\n"c,d\ne,f\n', 2, CsvMarkNotClosed),
        ('a,b\nc,"', 2, CsvMarkNotClosed),
        ('"a\nb",c\n"d"e,f\n', 3, CsvTextAfterMark),
        ('"a" ,b', 1, CsvTextAfterMark),
    ],
)
def test_a_quotation_mark_against_the_rules_names_the_line_the_row_began_on(text, line, kind):
    with pytest.raises(CsvRowUnreadable) as raised:
        read_csv_table(text, ",")
    assert (type(raised.value), raised.value.line) == (kind, line)


def test_a_table_is_not_judged_by_how_many_cells_a_row_has():
    text = "a,b\nc\rd,e,f\n"
    assert [row.cells for row in read_csv_table(text, ",")] == [["a", "b"], ["c"], ["d", "e", "f"]]


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ('a,b\nc, "d"', 2),
        (' "a",b', 1),
        ('a,b\n" ""c""",d\ne,  "f, g"\n', 3),
        ('a, "b', 1),
        ('a\n" ""b""",x, "c', 2),
        ('a,b\nc,\t"d"', 2),
        ('a,b\nc,\u00a0"d, e"', 2),
        ('a," \t""q"""\nc, \t "d"', 2),
    ],
)
def test_a_space_before_the_mark_that_opens_a_cell_is_told_from_a_quoted_space(text, line):
    with pytest.raises(CsvSpaceBeforeMark) as raised:
        read_csv_table(text, ",")
    assert raised.value.line == line
    assert read_csv_table('a," ""b"" c"', ",")[0].cells == ["a", ' "b" c']


@pytest.mark.parametrize("space", [" ", "\t", "\u00a0", "\u2003", "\x0b", "\n", " \t\n "])
def test_white_space_and_a_mark_inside_a_quoted_cell_are_its_own(space):
    first, second = read_csv_table(f'a,"{space}""b"", c"\nd,e\n', ",")
    assert (first.cells, second.cells) == (["a", f'{space}"b", c'], ["d", "e"])
    # As a separator the tab before a mark opens the cell and is no part of it.
    assert read_csv_table('a\t"b"', "\t")[0].cells == ["a", "b"]


def test_a_mark_inside_a_cell_that_does_not_begin_with_one_is_a_character():
    assert read_csv_table('19" rack,b"c"d', ",")[0].cells == ['19" rack', 'b"c"d']


def test_a_long_cell_is_read_whole_and_the_limit_is_put_back_after_an_error_too():
    long = "x" * (_DEFAULT_FIELD_LIMIT + 10)
    assert read_csv_table(f"a,{long}", ",")[0].cells == ["a", long]
    with pytest.raises(CsvRowUnreadable):
        read_csv_table(f'a,"{long}', ",")
    assert csv.field_size_limit() == _DEFAULT_FIELD_LIMIT


def test_both_readers_hold_the_one_lock_while_they_read():
    with csv_import._FIELD_LIMIT_LOCK:
        reading = threading.Thread(target=read_csv_table, args=("a,b", ","))
        reading.start()
        reading.join(0.1)
        assert reading.is_alive()
    reading.join(5)
    assert not reading.is_alive()
