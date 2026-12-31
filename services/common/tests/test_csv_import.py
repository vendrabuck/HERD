"""Unit tests for the shared import CSV reader (issue #1574).

Before the reader existed, each importer wrapped its text in `io.StringIO(text)`
and iterated `csv.DictReader` with no handler: a cell over the csv module's field
limit (131,072 characters by default) or a bare carriage return outside quotes
raised `csv.Error`, and the route answered 500.
"""

import csv
import io
import random
import threading

import pytest
from fastapi import HTTPException
from herd_common import csv_import
from herd_common.csv_import import (
    CSV_UNREADABLE_DETAIL,
    CsvRowUnreadable,
    CsvSpaceBeforeMark,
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


def test_a_bare_cr_in_an_unquoted_cell_ends_the_line():
    """The way a spreadsheet reads it: the cell's text after the CR starts a new row."""
    assert read_csv_rows("name,model\r\na\rb,m1\r\n") == [
        {"name": "a", "model": None},
        {"name": "b", "model": "m1"},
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
    ],
    ids=["header", "first_row", "fourth_line", "after_a_multiline_cell", "cr_lines", "quoted"],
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


# What the csv module reads without complaint, pinned so a change in a later Python
# shows up here rather than as a surprise in an importer.
@pytest.mark.parametrize(
    ("text", "rows"),
    [
        ("", []),
        ("name,model\n", []),
        ("name,model\na\x00b,m1\n", [{"name": "a\x00b", "model": "m1"}]),
        ('name,model\n"abc,m1\n', [{"name": "abc,m1\n", "model": None}]),
        ('name,model\n"abc', [{"name": "abc", "model": None}]),
        ('name,model\nab"c,m1\n', [{"name": 'ab"c', "model": "m1"}]),
        ('name,model\n"ab"c,m1\n', [{"name": "abc", "model": "m1"}]),
        ("name,model\na,m1,extra\n", [{"name": "a", "model": "m1", None: ["extra"]}]),
        ("name,model\na b\x85c,m1\n", [{"name": "a b\x85c", "model": "m1"}]),
    ],
    ids=[
        "empty",
        "header_only",
        "nul",
        "unterminated_quote",
        "unterminated_quote_at_eof",
        "quote_inside_unquoted_cell",
        "text_after_a_closing_quote",
        "extra_cell",
        "unicode_line_separators",
    ],
)
def test_input_the_csv_module_reads_leniently(text, rows):
    assert read_csv_rows(text) == rows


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
    ("text", "line"),
    [
        ('a,b\n"c,d\ne,f\n', 2),
        ('a,b\nc,"', 2),
        ('"a\nb",c\n"d"e,f\n', 3),
        ('"a" ,b', 1),
    ],
)
def test_a_quotation_mark_against_the_rules_names_the_line_the_row_began_on(text, line):
    with pytest.raises(CsvRowUnreadable) as raised:
        read_csv_table(text, ",")
    assert raised.value.line == line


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
