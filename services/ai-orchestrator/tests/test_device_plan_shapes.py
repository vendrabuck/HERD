"""No text of a line of data is in the question to the model: a cell becomes one word of a
closed set, and the question is built from the header line and those words (ADR 0020, ADM-4,
issue #2608). The same question as it leaves the service is in test_device_plan_table_routes.py."""

import dataclasses
import json
import random
import string

import pytest
from app.services import device_plan as plans
from app.services import device_plan_columns as columns
from app.services import device_plan_shapes as shapes
from app.services.device_plan_shapes import SHAPES, shape_of, shapes_of
from app.services.device_plan_table import SEPARATORS, read_table

from tests._tables import FIELDS, written


def test_the_set_is_closed_and_small():
    assert SHAPES == (
        *("empty", "IPv4 address", "IPv6 address", "MAC address", "whole number"),
        *("number with a point", "yes or no", "date", "host name", "one word", "several words"),
    )


@pytest.mark.parametrize(
    ("shape", "cells"),
    [
        ("empty", ["", " ", "\t\u00a0"]),
        ("IPv4 address", ["10.0.0.1", " 10.0.0.1 ", "10.0.0.0/24", "10.0.0.1/255.255.255.0"]),
        ("IPv6 address", ["::1", "fe80::1%eth0", "2001:db8::/32"]),
        ("MAC address", ["00:1C:73:aa:bb:01", "00-1c-73-aa-bb-01", "001c.73aa.bb01"]),
        ("whole number", ["0", "1", "0022", "-5", "9" * 400]),
        ("number with a point", ["1.10", "-0.5"]),
        ("yes or no", ["yes", "NO", "True", "f" + "alse", "y", "N"]),
        ("date", ["2026-12-31", "31.12.2026", "12/31/2026", "2026-12-31T10:00:00Z"]),
        ("date", ["2026-12-31 10:00"]),
        ("host name", ["leaf-01.lab.example", "a.b.cd"]),
        # What a password looks like is told by its white space alone.
        ("one word", ["leaf-01", "leaf-01.lab", "S3cret", "S3cret!", "pa$$/w\u00f6rd", "x" * 9999]),
        ("one word", ["001c73aabb01", "00:1c-73:aa:bb:01", "2026-12/31", "10.0.0", "1.2.3", "+4"]),
        # Nothing beside it, or it is no such thing.
        ("one word", ["10.0.0.1!", "00:1C:73:aa:bb:01!", "22!", "2026-12-31!", "a.b.cd!"]),
        ("one word", ["one", "1e3", "\u0661\u0662", "a..b.cd", "10.0.0.1:22"]),
        ("several words", ["Rack 1", "a\nb", "correct horse battery staple", *SHAPES[1:9:4]]),
    ],
)
def test_each_shape_and_what_does_not_have_it(shape, cells):
    assert {cell: shape_of(cell) for cell in cells} == dict.fromkeys(cells, shape)


def _cells(chosen: random.Random, count: int):
    """Cells of every kind: of few signs that make numbers, dates, and addresses, of any sign,
    and the names of the shapes themselves with something beside them."""
    alphabets = ["0123456789", "0123456789.:-/T", "0123456789abcdef:.-", string.printable]
    alphabets += [
        "yesnotrufalYESNO01",
        "\u00e9\u4e2d\u200b\u0661\ud7ff\U0001f600 a.",
        "ab. \n",
        "12.",
    ]
    for _ in range(count):
        text = "".join(chosen.choices(chosen.choice(alphabets), k=chosen.randrange(24)))
        yield text if chosen.random() < 0.9 else chosen.choice(SHAPES) + text
    yield from (*SHAPES, "00:1c:73:aa:bb:01")


def test_the_answer_is_always_a_member_of_the_set_and_never_made_of_the_cell():
    answered = set()
    for cell in _cells(random.Random(2608), 100_000):
        answer = shape_of(cell)
        # The very object of the set: chosen, not put together.
        assert any(answer is shape for shape in SHAPES), repr(cell)
        answered.add(answer)
    assert answered == set(SHAPES)


def test_the_counts_are_of_the_members_in_the_order_of_the_set():
    cells = ["x", "", "10.0.0.1", "S3cret", "x y"]
    assert list(shapes_of(cells).items()) == [
        ("empty", 1),
        ("IPv4 address", 1),
        ("one word", 2),
        ("several words", 1),
    ]
    assert shapes_of([]) == {}


# --- The question to the model ----------------------------------------------------------

HEADERS = ["Name", "IP Address", "Password", "Login PW", "Rack", "", "Port", "Zone", "n\u00f6te"]


def _question(table):
    offered = [c for c in columns.shown_columns(table, FIELDS) if c.held_back is None]
    tool = columns.build_mapping_tool(offered, FIELDS)
    return offered, columns.mapping_message("Leaf Switch", FIELDS, offered), tool


def _marked(chosen: random.Random, count: int):
    """A cell for every place, each with a marker no other text has: alone, or in a cell of
    another shape."""
    around = ["{}", "{}", "{} {}", "password: {}", "https://ada:{}@host", "10.0.0.1 {}", "{}.x.lab"]
    return [chosen.choice(around).replace("{}", f"MARK{n}K") for n in range(count)]


def _spoiled_table(chosen: random.Random):
    """A table with a marker in every cell of every line of data, spoiled in any of the ways a
    line can be: `(text, separator, header_line, the cells of the header or None)`."""
    separator = chosen.choice(list(SEPARATORS))
    width = chosen.randrange(2, len(HEADERS))
    header = chosen.sample(HEADERS, width)
    if not any(header):
        header[0] = "Name"
    lines = [[""] * chosen.randrange(3) for _ in range(chosen.randrange(2))]
    header_line = chosen.choice([None, len(lines) + 1])
    if chosen.random() < 0.2:
        header, header_line = None, 0
    else:
        lines.append(header + [""] * chosen.randrange(3))
    for _ in range(chosen.randrange(1, 9)):
        cells = _marked(chosen, width + chosen.choice([0, 0, 0, -1, 1, 2]))
        for at in range(1, len(cells)):
            if chosen.random() < 0.2:
                cells[at] = chosen.choice(["", " ", "22", "yes", "Password", "10.0.0.1"])
        lines.append(cells + [""] * chosen.randrange(3))
    quoted = chosen.random() < 0.3
    text = "\n".join(written(line, SEPARATORS[separator], quoted) for line in lines)
    return text, separator, header_line, header


def test_the_question_is_built_from_the_header_line_and_the_closed_set_alone():
    """Every cell of every line of data holds a marker, and none is in the question. It cannot
    be otherwise: the test builds the same question, letter for letter, from the header cells
    and members of the set, with no cell of the table at hand."""
    chosen, asked = random.Random(17), 0
    while asked < 3000:
        text, separator, header_line, header = _spoiled_table(chosen)
        table = read_table(text.encode(), separator, header_line)
        assert "MARK" in text
        offered, message, tool = _question(table)
        assert "MARK" not in message + repr(tool) + repr(offered)
        assert "MARK" not in repr(columns.shown_columns(table, FIELDS))
        lines = []
        for column in offered:
            given = header[column.number - 1] if header and column.number <= len(header) else ""
            for shape, times in column.shapes.items():
                assert any(shape is member for member in SHAPES) and type(times) is int
            assert 0 < sum(column.shapes.values()) <= columns.SAMPLE_ROWS or all(
                row.is_long for row in table.rows
            )
            told = {
                "number": column.number,
                "header": given or f"Column {column.number}",
                "shapes": column.shapes,
            }
            lines.append(json.dumps(told))
        assert message == "\n\n".join(
            [
                *plans.described_template("Leaf Switch", FIELDS),
                "=== COLUMNS OF THE TABLE (data) ===\n"
                "One line for each column, with the shapes of its first cells.\n"
                + "\n".join(lines),
            ]
        )
        asked += bool(offered)


SAME_SHAPE = {
    "empty": ["", "  "],
    "IPv4 address": ["10.0.0.1", "192.0.2.77"],
    "whole number": ["7", "123456"],
    "date": ["2026-12-31", "01.02.2025"],
    "one word": ["leaf-01", "S3cret!", "Tr0ub4dor&3"],
    "several words": ["Rack 1", "correct horse battery staple"],
}


def test_two_tables_of_the_same_headers_and_shapes_are_the_same_question():
    """The other way to say it: which texts stand in the cells changes nothing."""
    chosen = random.Random(5)
    for _ in range(500):
        width, rows = chosen.randrange(2, 7), chosen.randrange(1, 8)
        header = ["Name", *chosen.sample(["IP", "Rack", "Zugang", "Port", "Zone", ""], width - 1)]
        kinds = [["one word", *chosen.choices(list(SAME_SHAPE), k=width - 1)] for _ in range(rows)]
        asked = set()
        for _ in range(3):
            lines = [[chosen.choice(SAME_SHAPE[kind]) for kind in line] for line in kinds]
            text = "\n".join(",".join(line) for line in [header, *lines])
            _, message, tool = _question(read_table(text.encode(), "comma", 1))
            asked.add((message, repr(tool)))
        assert len(asked) == 1


def test_a_column_has_no_place_for_a_cell():
    """What one function makes of a column is all the person and the model get of it."""
    kinds = {field.name: field.type for field in dataclasses.fields(columns.ShownColumn)}
    assert kinds == {
        "number": "int",
        "header": "str",
        "held_back": "HeldBack | None",
        "shapes": "dict[CellShape, int]",
        "trimmed": "int",
    }
    assert columns.CellShape is shapes.CellShape


def test_a_first_line_that_reads_like_headers_is_taken_for_them_until_the_person_says_no():
    """The one way left for a cell of a device to be in the question, and what ends it."""
    text = "leaf-01,Rack 1,MARK-1\nleaf-02,Rack 2,MARK-2\n"
    _, message, _ = _question(read_table(text.encode(), None, None))
    assert "MARK-1" in message and "MARK-2" not in message
    _, message, _ = _question(read_table(text.encode(), None, 0))
    assert "MARK" not in message and '"header": "Column 3", "shapes": {"one word": 2}' in message
    # Two devices with one password, or one rack, give the line away.
    shared = text.replace("Rack 2", "Rack 1")
    assert not _question(read_table(shared.encode(), None, None))[0]
