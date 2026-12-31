"""A table becomes a plan, piece by piece: reading it, the columns held back, the question
the model gets, the judgment of a mapping, and the cells as values (ADR 0020, issue #2608)."""

import dataclasses
import itertools
import json
import random
import re

import pytest
from app.services import device_plan as plans
from app.services import device_plan_cells as cells
from app.services import device_plan_columns as columns
from app.services.device_plan import PlanRefused
from app.services.device_plan_columns import ColumnMapping
from app.services.device_plan_table import (
    MAX_TABLE_COLUMNS,
    MAX_TABLE_ROWS,
    SEPARATORS,
    read_table,
)
from herd_common import config_redaction

from tests._tables import FIELDS, PLAIN_KEYS, random_cell, written

TYPE_OF = {field.key: field.type for field in FIELDS}


def _read(text, separator=None, header_line=None):
    return read_table(text.encode() if isinstance(text, str) else text, separator, header_line)


def _refused(*args) -> PlanRefused:
    with pytest.raises(PlanRefused) as raised:
        _read(*args)
    assert raised.value.status_code == 422
    return raised.value


def _rows(table):
    return [(row.line, row.cells) for row in table.rows]


# --- Every value is the cell of its line and column ------------------------------------


def _generated(chosen: random.Random):
    """A table as bytes, and for each line that is a row the cells a person sees in it:
    `(line, cells)`, more of them than there are columns in a long line."""
    separator = chosen.choice(list(SEPARATORS))
    width = chosen.randrange(2, 9)
    kinds = ["name", *chosen.choices(["number", "boolean", "text"], k=width - 1)]
    has_header = chosen.random() < 0.7
    # Equal headers, empty ones, and ones with spaces at the ends.
    header = [chosen.choice(["Name", "IP", "IP", "", " Site ", "Rack row"]) for _ in kinds]
    header[0] = "Name"
    ending = chosen.choice(["\n", "\r\n", "\r"])
    lines, body = [], []
    if has_header:
        lines.append(header)
    for _ in range(chosen.randrange(1, 12)):
        row = [random_cell(chosen, kind) for kind in kinds]
        row[0] = f"leaf-{chosen.randrange(99)}{chosen.choice(['', ' ', '  x'])}"
        cut = chosen.random()
        if cut < 0.15:
            row = row[: chosen.randrange(1, width)]
        elif cut < 0.25:
            row += ["more"]
        elif cut < 0.35:
            row += ["", " "]
        lines.append(row)
        body.append(row)
        if chosen.random() < 0.2:
            lines.append([""] * chosen.randrange(2))
    text, at, begun = "", 1, []
    for row in lines:
        line = written(row, SEPARATORS[separator], chosen.random() < 0.3)
        begun.append(at)
        text += line + ending
        at += len(re.findall(r"\r\n|\r|\n", line)) + 1
    if chosen.random() < 0.3:
        text = text.removesuffix(ending)
    raw = (b"\xef\xbb\xbf" if chosen.random() < 0.3 else b"") + text.encode()
    seen = [
        (line, row)
        for line, row in zip(begun, lines, strict=True)
        if any(cell.strip() for cell in row) and not (has_header and row is header)
    ]
    return raw, separator, 0 if not has_header else None, seen, width


def _same_width(seen, width):
    """Without a header the count most lines have stands in its place."""
    counts = [len(row) for _, row in seen]
    return max(counts, key=lambda count: (counts.count(count), -count)) == width


def test_every_value_of_a_generated_table_is_its_cell_or_is_kept_beside_it():
    chosen = random.Random(2608)
    judged = values = changed = over_lines = 0
    while judged < 1500:
        raw, separator, header_line, seen, width = _generated(chosen)
        if header_line == 0 and not _same_width(seen, width):
            continue
        table = read_table(raw, separator, header_line)
        # Columns at the end with no header and no cell are not there.
        assert len(table.columns) <= width
        keys = chosen.sample(PLAIN_KEYS, k=min(len(PLAIN_KEYS), len(table.columns)))
        mapping = ColumnMapping(1, {key: n for n, key in enumerate(keys, start=1)})
        rows = cells.table_rows(table, mapping, FIELDS, {})
        # No row is dropped, none is added, and each knows its line.
        assert [row["source"]["line"] for row in rows] == [line for line, _ in seen]
        # And the last one too: one more for each line break in its cells.
        assert [row["source"]["last_line"] for row in rows] == [
            line + sum(cell.count("\n") for cell in row_cells) for line, row_cells in seen
        ]
        over_lines += sum(row["source"]["last_line"] > row["source"]["line"] for row in rows)
        counts = [len(row_cells) for _, row_cells in seen]
        usual = max(counts, key=lambda count: (counts.count(count), count == width))
        for row, (_, row_cells) in zip(rows, seen, strict=True):
            source = row["source"]
            last = max(n for n, cell in enumerate(row_cells, start=1) if cell.strip())
            assert source["long_line"] == (last > width)
            assert source["short_line"] == (last <= width and len(row_cells) < max(width, usual))
            assert source["extra_cells"] == (last <= width and len(row_cells) > min(width, usual))
            if source["long_line"]:
                assert (row["name"], row["values"], source["written"]) == ("", {}, {})
                assert f"Line {source['line']} " in row["refused"]
                continue
            assert row["refused"] is None
            cell_of = {
                key: row_cells[n - 1].strip() if n <= len(row_cells) else ""
                for key, n in mapping.column_of.items()
            }
            assert row["name"] == row_cells[0].strip()
            assert set(row["values"]) == {key for key, cell in cell_of.items() if cell}
            for key, value in row["values"].items():
                if key in source["written"]:
                    assert source["written"][key] == cell_of[key]
                    assert TYPE_OF[key] in ("number", "boolean")
                    assert value == _meant(cell_of[key], TYPE_OF[key])
                    changed += 1
                else:
                    assert plans.text_form(value) == cell_of[key]
                values += 1
        judged += 1
    assert values > 10000 and changed > 300 and over_lines > 300


def _meant(cell: str, kind: str):
    """What a person reads in a cell that was changed, worked out another way."""
    if kind == "boolean":
        return {"yes": True, "y": True, "1": True, "true": True}.get(cell.casefold(), False)
    return json.loads(re.sub(r"^(-?)0+(?=[0-9])", r"\1", cell))


# --- Reading, case by case ---------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "name,ip\nleaf-é,1\n".encode("windows-1252"),
        "name,ip\nleaf,1\n".encode("utf-16"),
        "name,ip\nleaf,1\n".encode("utf-16-le"),
        b"name,ip\nle\x00af,1\n",
    ],
)
def test_a_file_that_is_not_utf_8_text_is_refused(raw):
    refused = _refused(raw)
    assert refused.code == "table_not_text"
    assert "CSV UTF-8" in refused.message


@pytest.mark.parametrize("name", SEPARATORS)
def test_the_separator_that_fits_every_row_is_found(name):
    char = SEPARATORS[name]
    table = _read(f"name{char}ip\nleaf{char}1\n\n{char}\nspine{char}\n")
    assert (table.separator, len(table.columns), len(table.rows)) == (name, 2, 2)
    # A line of separators alone is an empty line.
    assert table.empty_lines == 2


@pytest.mark.parametrize(
    "text",
    [
        "a,b;c\n1,2;3\n",  # two fit
        "a,b\n1,2,3\n",  # none does: a row is longer
        "a,b,c\n1,2\n",  # and one shorter
        'note\n"a, b"\n',  # one cell a row is no table of two columns
    ],
)
def test_where_none_or_more_than_one_separator_fits_the_person_is_asked(text):
    assert _refused(text).code == "separator_unclear"
    assert _read(text, "comma").rows


def test_a_separator_that_only_breaks_the_marks_does_not_hide_that_none_fits():
    """Read at the comma a mark is not closed, but nobody said that the comma separates."""
    text = 'a;b\n1;2;3\nx,"y;z\n'
    assert _refused(text).code == "separator_unclear"
    assert _refused(text, "comma").code == "table_not_read"


def test_a_table_without_any_separator_has_one_column():
    table = _read("name\nleaf-01\nleaf-02")
    assert _rows(table) == [(2, ["leaf-01"]), (3, ["leaf-02"])]


def test_a_title_above_the_header_is_counted_and_does_not_hide_the_separator():
    table = _read("Rack 4\n\nname;ip\nleaf;1\n", None, 3)
    assert (table.separator, table.header_line, table.lines_above) == ("semicolon", 3, 1)
    assert (table.empty_lines, _rows(table)) == (1, [(4, ["leaf", "1"])])


@pytest.mark.parametrize("header_line", [2, 4, 99])
def test_a_header_line_no_row_begins_on_is_refused(header_line):
    text = 'name,ip\n\n"le\naf",1\nspine,2\n'
    assert _refused(text, None, header_line).code in ("no_header_line", "no_rows")


@pytest.mark.parametrize("header_line", [None, 1])
@pytest.mark.parametrize(
    "text",
    [
        # A mark left open by mistake, closed by the inch mark of the first device.
        'name,"size,password\nleaf-01,19",S3cret\nleaf-02,19,S3cret2\n',
        # The same over two devices, and at each kind of line end.
        'name,"size\r\nleaf-01,S3cret\r\nleaf-02,19",x\r\nleaf-03,19,x\r\n',
        'name,"size\rleaf-01,19"\rleaf-02,19\r',
        # A header that a spreadsheet wrote on two lines: nothing tells it from the others.
        'name,"IP\nAddress"\nleaf-01,10.0.0.1\n',
    ],
)
def test_headers_that_go_on_over_the_next_line_are_refused(text, header_line):
    refused = _refused(text, "comma", header_line)
    assert refused.code == "header_over_lines"
    assert "begins on line 1 " in refused.message and "S3cret" not in refused.message
    assert "not closed on that line" in refused.message
    assert "remove the line break inside the header" in refused.message


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("cell", ["{}S3cret", "size{}", "{}", "a{0}{0}b"])
def test_a_line_end_at_either_end_of_a_header_is_not_lost_with_its_spaces(cell, ending):
    """Without the spaces at its ends the first cell is the text of the next line alone."""
    text = f'Export\nname,"{cell.format(ending)}"\nleaf-01,x\n'
    refused = _refused(text, "comma", 2)
    assert refused.code == "header_over_lines" and "begins on line 2 " in refused.message


@pytest.mark.parametrize(
    ("text", "header_line", "code", "says"),
    [
        # A mark opened above takes the named line into its row: that row began elsewhere.
        ('"Lab,x\nname",ip\nleaf-01,x\n', 2, "no_header_line", "begins on line 2,"),
        ('Lab\n"x\ny\nname",ip\nleaf-01,x\n', 4, "no_header_line", "begins on line 4,"),
        # And the mark it holds itself closes the one above.
        ('"Lab,x\nname,"\nleaf-01,x\n', 2, "no_header_line", "begins on line 2,"),
        # The rest of the text is inside the marks.
        ('Lab,x\nname,"ip', 2, "table_not_read", "begins on line 2 "),
        ('Lab,x\nname,"ip\n', 2, "table_not_read", "begins on line 2 "),
        ('Lab,x\nname,"ip\nleaf-01,x"', 2, "header_over_lines", "begins on line 2 "),
    ],
)
def test_a_named_line_inside_a_quoted_cell_is_never_read_as_the_headers(
    text, header_line, code, says
):
    refused = _refused(text, "comma", header_line)
    assert refused.code == code and says in refused.message


def test_a_line_end_in_a_cell_above_or_below_the_headers_refuses_nothing():
    text = '"Lab\nexport",x\nname,note\nleaf-01,"upper\nhalf"\nleaf-02,x\n'
    table = read_table(text.encode(), "comma", 3)
    assert [column.header for column in table.columns] == ["name", "note"]
    assert [(row.line, row.cells) for row in table.rows] == [
        (4, ["leaf-01", "upper\nhalf"]),
        (6, ["leaf-02", "x"]),
    ]
    with_none = read_table(text.encode(), "comma", 0)
    assert [row.line for row in with_none.rows] == [1, 3, 4, 6]


@pytest.mark.parametrize(
    ("text", "line", "why"),
    [
        ('name,ip\nleaf,1\n"spine,2\nx,3\n', 3, "a quotation mark is not closed"),
        ('name,ip\n"le\naf",1\n"spine"x,2\n', 4, "or text follows one"),
        ('name, "ip"\nleaf, "1"\n', 1, "a space or a tab stands before a quotation mark"),
        ('name,ip\nleaf, "1"\n', 2, "a space or a tab stands before a quotation mark"),
    ],
)
def test_a_row_against_the_rules_of_quotation_marks_is_named_by_its_line(text, line, why):
    for separator in (None, "comma"):
        refused = _refused(text, separator)
        assert refused.code == "table_not_read"
        assert f"The row that begins on line {line} could not be read" in refused.message
        assert why in refused.message


@pytest.mark.parametrize("text", ["", "\n\n", "name,ip\n", "\ufeff", "name,ip\n,\n \n"])
def test_a_table_with_no_row_is_refused(text):
    assert _refused(text).code == "no_rows"


def test_the_limits_are_counted_and_nothing_is_left_out():
    row = "leaf,1\n"
    assert len(_read("name,ip\n" + row * MAX_TABLE_ROWS).rows) == 500
    refused = _refused("name,ip\n" + row * 612)
    assert (refused.code, "612 devices" in refused.message) == ("too_many_rows", True)
    wide = ",".join(["x"] * MAX_TABLE_COLUMNS)
    assert len(_read(f"{wide}\n{wide}\n").columns) == 60
    refused = _refused(f"{wide},x\n{wide},x\n")
    assert (refused.code, "61 columns" in refused.message) == ("too_many_columns", True)


def test_spaces_at_the_ends_are_removed_and_counted_for_each_column():
    table = _read("name, ip\nleaf , 1\nspine, 2 \n\u00a0x,3\n")
    assert _rows(table) == [(2, ["leaf", "1"]), (3, ["spine", "2"]), (4, ["x", "3"])]
    assert [(c.header, c.trimmed) for c in table.columns] == [("name", 2), ("ip", 3)]
    # A line that keeps no cell lost no space.
    table = _read("name,ip\nleaf ,1\n a , b , c\n", "comma")
    assert [column.trimmed for column in table.columns] == [1, 0]


def test_a_column_without_a_header_is_called_by_its_number():
    table = _read("name,,ip,,\nleaf,x,1,,\n")
    assert [column.header for column in table.columns] == ["name", "Column 2", "ip"]
    bare = _read("leaf,1\nspine,2\n", None, 0)
    assert [column.header for column in bare.columns] == ["Column 1", "Column 2"]
    assert (bare.header_line, len(bare.rows)) == (0, 2)


def test_a_cell_under_no_header_keeps_its_column():
    table = _read("name,ip,,\nleaf,1,,x\n")
    assert [column.header for column in table.columns] == ["name", "ip", "Column 3", "Column 4"]


@pytest.mark.parametrize(
    ("first", "looks"),
    [
        *(("leaf,10.0.0.1", True), ("leaf, fe80::1", True), ("leaf,10.0.0.1/24", True)),
        *(("leaf,00:1c:73:aa:bb:01", True), ("leaf,mgmt 10.0.0.1", True)),
        *(("name,ip", False), ("n,10.0.0", False), ("mgmt.port.ip,name", False)),
        # Data in more than half of the cells that hold something.
        *(("7,2026-12-31,leaf", True), ("7,leaf", False), ("7,yes", True), ("7,", True)),
        # A cell that is the value of a device in its column, and only there.
        *(("leaf,Rack 1", True), ("leaf, Rack 1 ", True), ("leaf,rack 1", False)),
        ("Rack 1,leaf", False),
    ],
)
def test_a_first_line_that_reads_like_a_device_is_reported(first, looks):
    text = f"{first}\nspine,Rack 2\nlong,Rack 3,x,y\nborder,Rack 1\n"
    for header_line in (None, 1):
        table = _read(text, "comma", header_line)
        assert table.header_looks_like_device is looks
    assert _read(text, "comma", 0).header_looks_like_device is False


def test_a_longer_row_loses_its_cells_and_a_shorter_one_is_marked():
    table = _read("name,ip,note\na,1\nb,2,x,\nc,3,x,S3cret\nd,4,x, ,\n", "comma")
    assert [(r.is_short, r.is_long, r.has_extra, r.count) for r in table.rows] == [
        (True, False, False, 2),
        (False, False, True, 4),
        (False, True, False, 4),
        (False, False, True, 5),
    ]
    assert _rows(table)[0] == (2, ["a", "1", ""])
    assert table.rows[2].cells == []


def _is_whole(row):
    """No mark says that a cell of the line may have moved."""
    return not (row.is_short or row.is_long or row.has_extra)


def _moved(cells):
    """The line as it is, and with a cell left out, one more, or an empty one more at every
    place, each with up to three empty cells after it."""
    lines = [cells]
    for at in range(len(cells) + 1):
        lines += [cells[:at] + [more] + cells[at:] for more in ("M-more", "")]
        if at < len(cells):
            lines.append(cells[:at] + cells[at + 1 :])
    return [line + [""] * empty for line in lines for empty in range(4)]


@pytest.mark.parametrize("padding", [0, 1, 2])
@pytest.mark.parametrize("last", ["M-note", ""])
@pytest.mark.parametrize("name", SEPARATORS)
def test_a_line_with_another_count_of_cells_is_marked(name, last, padding):
    char = SEPARATORS[name]
    header = ["name", "location", "password", "note"] + [""] * padding
    honest = ["leaf-02", "r2", "p-2", "n2"] + [""] * padding
    counts = set()
    for line in _moved(["M-leaf", "M-rack", "M-S3cret", last]):
        text = "\n".join(char.join(cells) for cells in (header, line, [""] * len(line), honest))
        table = _read(text, name)
        moved, other = table.rows
        assert (table.empty_lines, _is_whole(other)) == (1, True)
        counts.add(len(line) - len(header))
        assert _is_whole(moved) == (len(line) == len(header)), line
        assert [moved.is_short, moved.is_long, moved.has_extra].count(True) == (
            len(line) != len(header)
        )
        message, _ = _question(columns.shown_columns(table, FIELDS))
        assert "M-" not in message and "leaf-02" not in message, line
        [row, _] = cells.table_rows(table, ColumnMapping(1, {"ip": 2, "note": 4}), FIELDS, {})
        marks = [row["source"][mark] for mark in ("short_line", "long_line", "extra_cells")]
        assert marks == [moved.is_short, moved.is_long, moved.has_extra]
        # What stands past the header's count leaves no cell a sure place.
        if moved.is_long:
            assert (row["name"], row["values"]) == ("", {}) and row["refused"]
    assert {-1, 0, 1, 2} <= counts


def test_lines_that_all_end_in_one_separator_more_are_whole_only_where_the_header_does_too():
    """`Rack 1, Row 2` in every line and an empty last column gives the same counts as an
    export that ends each line in one separator more, so HERD does not take it for one."""
    lines = "".join(f"leaf-{n},10.0.0.{n},p-{n},\n" for n in range(3))
    padded = _read("name,ip,password,\n" + lines, "comma")
    assert [column.header for column in padded.columns] == ["name", "ip", "password"]
    assert all(map(_is_whole, padded.rows))
    bare = _read("name,ip,password\n" + lines, "comma")
    assert all(row.has_extra for row in bare.rows) and _rows(bare) == _rows(padded)
    # The marks are for the person. What the model gets of the columns does not depend on them.
    assert columns.shown_columns(bare, FIELDS) == columns.shown_columns(padded, FIELDS)
    moved = _read("name,location,password,note\n" + "leaf,Rack 1, Row 2,S3cret,\n" * 3, "comma")
    assert all(row.has_extra for row in moved.rows)


def _with_one_defect(cells):
    """The line with one cell left out, and with one separator too many inside a value, at
    every place."""
    for at in range(len(cells)):
        yield cells[:at] + cells[at + 1 :]
        yield cells[:at] + ["M-Rack 1", " M-Row 2"] + cells[at + 1 :]


@pytest.mark.parametrize("of_header, of_lines", [(0, 1), (1, 0), (1, 2), (2, 1), (0, 3), (3, 0)])
@pytest.mark.parametrize("order", list(itertools.permutations(["location", "password", "note"])))
def test_one_defect_never_passes_for_a_whole_line_where_the_others_end_otherwise(
    order, of_header, of_lines
):
    """The header and the lines end in another number of separators, so the one line with a
    cell left out, or with one too many, is the one that has the header's count."""
    header = ["name", *order]
    honest = [["leaf-02", *(f"{key}-2" for key in order)] + [""] * of_lines] * 2
    use = ColumnMapping(1, {"note": header.index("note") + 1, "ip": header.index("location") + 1})
    reached = 0
    for line in _with_one_defect(["M-leaf", *(f"M-{key}" for key in order)]):
        lines = [header + [""] * of_header, line + [""] * of_lines, *honest]
        table = _read("\n".join(map(",".join, lines)), "comma")
        source = cells.table_rows(table, use, FIELDS, {})[0]["source"]
        assert source["short_line"] or source["long_line"] or source["extra_cells"], lines
        reached += len(line) + of_lines == len(header) + of_header
    assert reached == (4 if abs(of_header - of_lines) == 1 else 0)


def test_where_as_many_lines_have_the_headers_count_the_header_decides():
    table = _read("name,ip,note\na,1,x\nb,2\n", "comma")
    assert [*map(_is_whole, table.rows)] == [True, False]


def test_a_line_too_long_is_told_the_whole_count_of_the_header():
    table = _read("name,ip,,\nleaf,1,,\nspine,a,b,c,d\n", "comma")
    assert len(table.columns) == 2
    rows = cells.table_rows(table, ColumnMapping(1, {"ip": 2}), FIELDS, {})
    assert "has 5 cells and the header has 4" in rows[1]["refused"]


def test_without_a_header_the_count_most_lines_have_is_the_width():
    table = _read("a,1,x,y\nb,2\nc,3\nd,4\n", "comma", 0)
    assert [row.is_long for row in table.rows] == [True, False, False, False]
    rows = cells.table_rows(table, ColumnMapping(1, {"ip": 2}), FIELDS, {})
    assert "has 4 cells and most lines have 2" in rows[0]["refused"]


# --- The columns held back --------------------------------------------------------------


# What the key rule of the shared masking knows, and what this feature adds to it.
KNOWN_HEADERS = sorted(config_redaction._KEY_PARTS | columns.CREDENTIAL_HEADER_WORDS)


@pytest.mark.parametrize("word", KNOWN_HEADERS)
@pytest.mark.parametrize("shape", ["{}", "Login {}", "{}_1", "ssh-{}", "{} (old)", "\u200b{}"])
def test_every_word_of_the_lists_holds_its_column_back_in_any_case_and_company(word, shape):
    for header in (shape.format(word), shape.format(word.upper()), shape.format(word.title())):
        assert columns.held_back_by_header(header, []) == "credential_name", header


def test_the_words_this_feature_adds_are_the_ones_the_issue_names_and_a_few_more():
    assert columns.CREDENTIAL_HEADER_WORDS == {
        *("pw", "pwd", "pass", "cred", "creds", "credential", "pin", "passwort", "kennwort"),
        *("passcode", "passkey", "pswd", "otp", "authkey", "privkey"),
    }
    assert columns.CREDENTIAL_WORD_ENDINGS == ("pw", "pwd", "pass")


@pytest.mark.parametrize("word", sorted(columns.HONEST_WORDS))
def test_an_honest_word_that_ends_like_a_credential_is_open_and_covers_no_other(word):
    for header in (word, word.title(), f"{word}es", f"{word} mode", f"{word}Mode", f"{word}1"):
        assert columns.held_back_by_header(header, []) is None, header
    for header in (f"{word} pass", f"{word}pass", f"{word} PW"):
        assert columns.held_back_by_header(header, []) == "credential_name", header


SIGNS = [" ", "_", "-", ".", "  ", "/", ": ", "\n"]


def _plural(word):
    if word == "creds":
        return [word]
    if word == "community":
        return [word, "communities"]
    return [word, word + ("es" if word.endswith("ss") else "s")]


@pytest.mark.parametrize("word", KNOWN_HEADERS)
def test_a_word_is_found_whatever_ends_it_and_begins_the_next(word):
    """Alone and as a plural, in every case, beside another word, after any sign or where only
    a capital letter or a digit says that a word begins."""
    for one in _plural(word):
        capital = one[0].upper() + one[1:]
        # `PINs`: the letters of the word are capitals, the plural is not.
        loud = word.upper() + one[len(word) :] if one.startswith(word) else one.upper()
        headers = {one, capital, loud, one.upper()}
        for each in (one, capital, loud, one.upper()):
            headers |= {f"Login{sign}{each}{sign}old" for sign in SIGNS}
        for each in (capital, loud):
            headers |= {f"login{each}", f"{each}Login", f"login{each}Old", f"my{each}2"}
        for each in (one, capital, loud, one.upper()):
            headers |= {f"{each}1", f"{each}_1", f"2{each}", f"{each}(2)"}
        if word == "md5":  # which ends in a digit of its own
            headers = {
                header for header in headers if not re.search(r"5s?[12]|[2]md5", header, re.I)
            }
        for header in headers:
            assert columns.held_back_by_header(header, []) == "credential_name", header


@pytest.mark.parametrize("key", ["snmp-ro", "snmpRo", "SNMP_RO", "snmp.ro"])
def test_a_password_field_is_known_by_its_key_and_its_label_however_they_are_written(key):
    field = plans.PlanField(key, "Read only: string", "password", True, None, None, False)
    plain = dataclasses.replace(field, type="string")
    for name in (("snmp", "ro"), ("read", "only", "string")):
        for sign in ("", *SIGNS):
            joined = sign.join(name)
            for header in (joined, joined.upper(), joined.title(), f" {joined}: "):
                assert columns.held_back_by_header(header, [field]) == "password_field", header
                assert columns.held_back_by_header(header, [plain]) is None, header
    assert columns.held_back_by_header("snmp", [field]) is None
    # A field named by signs alone is not every header without a letter.
    signs = dataclasses.replace(field, key="--", label="??")
    assert columns.held_back_by_header("#", [signs]) is None


@pytest.mark.parametrize(
    "header",
    [
        *(
            "\uff30\uff37",
            "P\u200bW",
            "Login P\u200bW old",
            "Pass\u00adwort",
            "ApiKey",
            "SNMP community",
        ),
        *(
            "enable secret",
            "P/W",
            "Old PiN",
            "O.T.P.",
            "Admin/rootpw",
            "loginpwd",
            "dbpass",
            "enablepass",
            "SNMPv3 AUTHPASS",
            "userpasses",
            "Zugang\u00e9PW",
        ),
        *("AdminPwd", "loginPw", "sshPass", "SSHPass", "pwd1", "PW2", "PINs", "API Keys"),
    ],
)
def test_other_spellings_of_a_credential_are_held_back(header):
    assert columns.held_back_by_header(header, []) == "credential_name"


@pytest.mark.parametrize(
    "header",
    [
        *("Name", "Passage", "Pinnacle", "Column 4", "IP", "Keyboard", "Compass", "Pinout"),
        *(
            "PINout",
            "Passenger",
            "Spin rate",
            "Bypass",
            "bypassMode",
            "Monkeys",
            "Group W",
            "Stop w",
        ),
        *("Hotpot", "Spins", "Credit", "Author", "Mb/s", "10GE ports", "Rack-Unit", "Series"),
    ],
)
def test_an_honest_header_is_not_held_back(header):
    assert columns.held_back_by_header(header, FIELDS) is None


@pytest.mark.parametrize("header", ["enable", "ENABLE", "Enable Password", " password "])
def test_the_key_and_the_label_of_a_password_field_hold_a_column_back(header):
    assert columns.held_back_by_header(header, FIELDS) == "password_field"


TABLE = _read(
    "Name,Where,Asset key,Col,PW\n"
    "short,S-short\n"
    "leaf-01,10.0.0.1,K-1,password: S-cell,S-1\n"
    "long,10.0.0.9,x,y,z,S-long\n"
    + "".join(f"leaf-{n},10.0.0.{n},K-{n},{'x' * 100},S-{n}\n" for n in range(2, 9)),
    "comma",
)


def test_the_model_gets_the_shapes_of_the_first_five_rows_that_keep_their_cells():
    shown = columns.shown_columns(TABLE, FIELDS, {2})
    assert [(c.number, c.held_back) for c in shown] == [
        (1, None),
        (2, "marked"),
        (3, "credential_name"),
        (4, None),
        (5, "credential_name"),
    ]
    # The short line is one of them, the long one has no cell to speak of.
    assert shown[0].shapes == {"one word": 5}
    assert shown[3].shapes == {"empty": 1, "one word": 3, "several words": 1}
    assert all(column.shapes == {} for column in shown if column.held_back)
    assert columns.shown_columns(TABLE, FIELDS)[1].shapes == {"IPv4 address": 4, "one word": 1}


def _why(table, marked=()):
    return [c.held_back for c in columns.shown_columns(table, FIELDS, marked)]


def _like_headers(table):
    return columns.lines_like_headers(table, FIELDS)


@pytest.mark.parametrize("at", range(4))
def test_the_real_header_under_a_title_is_pointed_at_and_named_holds_the_passwords_back(at):
    """Every title, the one that names all the columns too, with up to two more lines of it,
    over a password column at every place."""
    names, cells_of = ["name", "ip", "note"], ["leaf-1", "10.0.0.1", "x"]
    names.insert(at, "password")
    cells_of.insert(at, "S3cret")
    for given in itertools.product(["", "Export"], repeat=4):
        for more in ([], [["", "Site", "", ""]], [["Union City", "", "", ""], ["", "", "x", ""]]):
            above = [list(given), *more]
            if not any(given):
                continue
            text = "\n".join(",".join(line) for line in (*above, names, cells_of, cells_of))
            table = _read(text, "comma")
            assert (table.header_line, _like_headers(table)) == (1, [len(above) + 1])
            real = _read(text, "comma", len(above) + 1)
            assert [w for w in _why(real) if w] == ["password_field"]
            assert _like_headers(real) == []


@pytest.mark.parametrize("title", ["Export,Site 4", "Export,Site 4\nOwner,Bob", "Export"])
def test_a_real_header_longer_than_the_title_above_it_is_pointed_at(title):
    """Such a line has too many cells, which belong to no column."""
    table = _read(title + "\nname,password,note\nleaf-01,S3cret\nleaf-02,S3cret\n", "comma")
    assert _like_headers(table) == [title.count("\n") + 2]
    # One that names no credential, is a device's, or has more cells than a table may have
    # columns is not.
    for line in ("spare,a,b", "10.0.0.1,auth server,b", "auth server," + "x," * 60 + "x"):
        table = _read(f"name,ip\n{line}\nleaf-02,2\n", "comma")
        assert (table.rows[0].is_long, _like_headers(table)) == (True, [])


@pytest.mark.parametrize(
    "name",
    [
        *("password", "Password 1", "pwd1", "Password (old)", "Password (min 12)"),
        *("Password: SSH", "Auth password 2026", "PW="),
    ],
)
def test_a_credentials_name_in_a_line_under_a_title_is_a_name_whatever_stands_beside_it(name):
    table = _read(f"Export,Site,Lab\nname,{name},rack\nleaf-01,S3cret,r1\n", "comma")
    assert _like_headers(table) == [2]


@pytest.mark.parametrize(
    ("text", "lines"),
    [
        ("name,ip\nleaf,1\n", []),
        (",name,ip,password\n0,leaf,r1,pass 1\n", []),
        ("name,PW,\nleaf,my pass,x\n", []),
        # The line under the header may be the header, whatever the title leaves without a name.
        ("Lab,Site,May\nname,password,ip\nleaf,x,1\n", [2]),
        ("Lab,Site,May\nIn,the,lab\nname,Auth password,ip\nleaf,x,1\n", [3]),
        ("Lab,,\nname,PW,rack\nleaf,x,r1\n", [2]),
        ("Lab,Site,May\nof,key contact,all\nname,rack,PW\n", [2, 3]),
        # None after the last line of the sample is looked at.
        ("n,i\n" + "leaf,1\n" * 5 + "name,PW\n", []),
        ("n,i\n" + "leaf,1\n" * 4 + "name,PW\n", [6]),
        # A device whose name or note has a credential's word in it.
        ("n,i\nauth-01,r1\nkey-0042,r2\n", []),
        ("n,i,c\nleaf,10.0.0.1,key contact\n", []),
        ("n,i\nleaf,key contact\n", [2]),
        ("n,i\nleaf,password: x\n", [2]),
    ],
)
def test_the_lines_that_may_be_the_real_headers_are_told_and_hold_nothing_back(text, lines):
    """A warning, the same for a line HERD took and for one the person named."""
    for header_line in (None, 1):
        table = _read(text, "comma", header_line)
        assert _like_headers(table) == lines
        assert _why(table) == [
            columns.held_back_by_header(column.header, FIELDS) for column in table.columns
        ]


def test_a_line_that_reads_like_a_device_holds_no_column_back():
    table = _read("leaf,10.0.0.1,S3cret\nspine,10.0.0.2,S3cret\n")
    assert table.header_looks_like_device and _why(table) == [None] * 3


def test_the_persons_mark_is_the_reason_shown():
    table = _read("name,PW,note\nleaf,x,1\n")
    assert _why(table, marked={1, 2}) == ["marked", "marked", None]


@pytest.mark.parametrize("number", [0, 6, -1])
def test_a_column_the_table_does_not_have_cannot_be_marked(number):
    with pytest.raises(PlanRefused) as raised:
        columns.shown_columns(TABLE, FIELDS, {1, number})
    assert (raised.value.code, raised.value.message) == (
        "mapping_not_usable",
        f"There is no column {number} in this table. No plan was made.",
    )


def _asked(marked=(), filled=()):
    return _question(columns.shown_columns(TABLE, FIELDS, marked), filled)


def test_a_header_is_masked_too_and_the_mask_comes_before_the_cut():
    """Cut first, the address would lose the sign that tells the mask where its password ends."""
    address = "https://ada:S3cret" + "x" * 80 + "@host"
    table = _read(f"name,{address}\nleaf,x\n")
    assert columns.shown_columns(table, FIELDS)[1].header == "https://ada:[redacted]@host"
    long = _read(f"name,{'n' * 100}\nleaf,x\n")
    assert columns.shown_columns(long, FIELDS)[1].header == "n" * 77 + "..."


def _question(shown, filled=()):
    offered = [column for column in shown if column.held_back is None]
    open_fields = [field for field in FIELDS if field.key not in filled]
    message = columns.mapping_message("Leaf Switch", open_fields, offered)
    return message, columns.build_mapping_tool(offered, open_fields)


def test_the_model_never_hears_of_a_column_held_back_or_of_a_password_field():
    message, tool = _asked(marked={2}, filled={"note"})
    whole = message + json.dumps(tool.input_schema)
    for hidden in ("S-", "K-", "10.0.0.", "Asset", "PW", "Where", "Password", "enable", "note"):
        assert hidden not in whole
    shape = tool.input_schema["properties"]
    assert shape["name_column"]["enum"] == [1, 4, None]
    entry = shape["fields"]["items"]["properties"]
    assert entry["column"]["enum"] == [1, 4]
    assert entry["field"]["enum"] == ["ip", "port", "role", "managed"]
    assert set(shape) == {"name_column", "fields", "explanation"}


# --- The judgment of a mapping ----------------------------------------------------------

SHOWN = columns.shown_columns(TABLE, FIELDS, {2})


def _answer(**changes):
    honest = {"name_column": 1, "fields": [{"column": 4, "field": "note"}], "explanation": "x"}
    return {**honest, **changes}


def _entry(column=4, field="note", **more):
    return [{"column": column, "field": field, **more}]


@pytest.mark.parametrize(
    "answer",
    [
        None,
        [],
        "text",
        _answer(devices=["leaf-99"]),
        _answer(values={"ip": "10.9.9.9"}),
        {"name_column": 1},
        _answer(fields=None),
        _answer(fields={"note": 4}),
        _answer(fields=["note"]),
        _answer(fields=_entry(value="10.9.9.9")),
        _answer(fields=[{"column": 4}]),
        _answer(fields=_entry(column="4")),
        _answer(fields=_entry(column=True)),
        _answer(fields=_entry(column=4.0)),
        _answer(fields=_entry(column=0)),
        _answer(fields=_entry(column=6)),
        _answer(fields=_entry(column=2)),  # the person marked it
        _answer(fields=_entry(column=5)),  # its header held it back
        _answer(fields=_entry(field=None)),
        _answer(fields=_entry(field="rack")),
        _answer(fields=_entry(field="Note")),
        _answer(fields=_entry(field="password")),
        _answer(fields=_entry(field="enable")),
        _answer(fields=_entry(field="role")),  # given one value for every row
        _answer(fields=_entry(1) + _entry(4)),
        _answer(fields=_entry(4) + _entry(4)),
        _answer(name_column="1"),
        _answer(name_column=True),
        _answer(name_column=0),
        _answer(name_column=2),
        _answer(name_column=5),
        _answer(name_column=9),
        _answer(name_column=None, fields=_entry(field="password")),
        _answer(explanation="a\x00b"),
        _answer(explanation="a\ud800b"),
    ],
)
def test_an_answer_that_is_not_one_whole_mapping_is_refused(answer):
    with pytest.raises(PlanRefused) as raised:
        columns.read_mapping(answer, SHOWN, FIELDS, {"role": "leaf"})
    assert (raised.value.status_code, raised.value.code) == (502, "mapping_unreadable")


def test_an_answer_may_use_a_column_twice_and_leave_others_out():
    entries = _entry(1, "ip") + _entry(4, "note") + _entry(4, "role")
    mapping, words = columns.read_mapping(
        _answer(fields=entries, explanation=" y" * 9000), SHOWN, FIELDS, {}
    )
    assert mapping == ColumnMapping(1, {"ip": 1, "note": 4, "role": 4})
    assert len(words) == plans.EXPLANATION_MAX_LENGTH
    assert columns.read_mapping(_answer(fields=[]), SHOWN, FIELDS, {})[0].column_of == {}


@pytest.mark.parametrize("answer", [_answer(name_column=None), {"fields": []}])
def test_an_honest_none_for_the_name_asks_the_person(answer):
    with pytest.raises(PlanRefused) as raised:
        columns.read_mapping(answer, SHOWN, FIELDS, {})
    assert raised.value.code == "no_name_column"


def _choices(name_column, pairs):
    fields = [{"column": column, "field": key} for column, key in pairs]
    return columns.MappingAnswer(name_column=name_column, fields=fields)


@pytest.mark.parametrize(
    ("name_column", "pairs", "says"),
    [
        (9, [], "There is no column 9 in this table."),
        (0, [], "There is no column 0"),
        (2, [], "Column 2 is held back"),
        (1, [(2, "ip")], "Column 2 is held back"),
        (1, [(7, "ip")], "There is no column 7"),
        (1, [(4, "rack")], "no field 'rack' for column 4"),
        (1, [(4, "x" * 200)], "..."),
        (1, [(5, "password")], "Column 5 cannot fill the field 'password'"),
        (1, [(4, "role")], "one value for every row"),
        (1, [(3, "ip"), (4, "ip")], "Columns 3 and 4 are both mapped to the field 'ip'"),
    ],
)
def test_the_persons_mapping_is_refused_with_the_column_and_the_field(name_column, pairs, says):
    with pytest.raises(PlanRefused) as raised:
        columns.requested_mapping(
            _choices(name_column, pairs), TABLE.columns, {2}, FIELDS, {"role": "leaf"}
        )
    assert (raised.value.status_code, raised.value.code) == (422, "mapping_not_usable")
    assert says in raised.value.message and len(raised.value.message) < 250


def test_the_person_may_use_a_column_its_header_held_back():
    mapping = columns.requested_mapping(_choices(3, [(3, "note")]), TABLE.columns, {2}, FIELDS, {})
    kept = cells.source_table(TABLE, SHOWN, mapping, {}, "person")
    assert kept["columns"][2] == {
        "number": 3,
        "use": "used",
        "header": "Asset key",
        "is_name": True,
        "fields": ["note"],
        "trimmed": 0,
    }
    alone = columns.requested_mapping(_choices(3, []), TABLE.columns, {2}, FIELDS, {})
    named = cells.source_table(TABLE, SHOWN, alone, {}, "person")["columns"][2]
    assert (named["use"], named["is_name"], named["fields"]) == ("used", True, [])
    # Of a column held back the plan keeps its number alone.
    assert kept["columns"][1] == {"number": 2, "use": "held_back"}
    assert kept["columns"][4] == {"number": 5, "use": "held_back"}
    assert kept["columns"][3]["use"] == "not_used"


@pytest.mark.parametrize("key", ["password", "enable", "rack"])
def test_one_value_for_every_row_goes_to_a_plain_field_alone(key):
    with pytest.raises(PlanRefused) as raised:
        columns.filled_values({key: "S3cret"}, FIELDS)
    assert raised.value.code == "mapping_not_usable" and "S3cret" not in raised.value.message
    assert columns.filled_values({"note": "x", key: ""}, FIELDS) == {"note": "x"}


# --- Cells as values ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cell", "kind", "value"),
    [
        ("22", "number", 22),
        ("0022", "number", 22),
        ("-5", "number", -5),
        ("1.10", "number", 1.1),
        ("9" * 300, "number", int("9" * 300)),
        ("9" * 301, "number", "9" * 301),
        *((text, "number", text) for text in ("1,500", "1e3", "9_0", "+4", ".5", "7.", "- 5")),
        *((text, "number", text) for text in ("\u0665", "inf", "nan", "0x10", "22\n", "1.2.3")),
        *((text, "boolean", True) for text in ("1", "true", "YES", "Y")),
        *((text, "boolean", False) for text in ("0", "False", "no", "N")),
        *((text, "boolean", text) for text in ("on", "ja", "t", "2")),
        ("0022", "string", "0022"),
        ("Leaf", "dropdown", "Leaf"),
        ("yes", "string", "yes"),
    ],
)
def test_a_cell_becomes_the_value_its_field_asks_for_or_stays_as_it_is(cell, kind, value):
    read = cells.value_of(cell, kind)
    assert (read, type(read)) == (value, type(value))


def test_what_was_read_differently_is_kept_and_what_looks_like_a_credential_is_named():
    table = _read(
        "name;port;managed;note;ip\n"
        "a;0022;YES;password X;auth server 10.0.0.1\n"
        "b;22;true;1.10;10.0.0.2\n"
    )
    mapping = ColumnMapping(1, {"port": 2, "managed": 3, "note": 4, "ip": 5})
    first, second = cells.table_rows(table, mapping, FIELDS, {"role": "leaf"})
    assert first["values"] == {
        "ip": "auth server 10.0.0.1",
        "port": 22,
        "role": "leaf",
        "note": "password X",
        "managed": True,
    }
    assert first["source"] == {
        "line": 2,
        "last_line": 2,
        "written": {"port": "0022", "managed": "YES"},
        "looks_like_credential": ["ip", "note"],
        "short_line": False,
        "long_line": False,
        "extra_cells": False,
    }
    assert second["source"]["written"] == {} == second["marks"]["values"]
    assert second["source"]["looks_like_credential"] == []


@pytest.mark.parametrize("sign", ["", "-"])
def test_a_whole_number_a_browser_would_round_keeps_its_cell_beside_it(sign):
    """2 to the 53rd and one more are the same number to a browser."""
    table = _read(f"name;port\na;{sign}{2**53 - 1}\nb;{sign}{2**53}\nc;{sign}{2**53 + 1}\n")
    rows = cells.table_rows(table, ColumnMapping(1, {"port": 2}), FIELDS, {})
    assert [row["values"]["port"] for row in rows] == [
        int(f"{sign}{2**53 + more}") for more in (-1, 0, 1)
    ]
    assert [row["source"]["written"] for row in rows] == [
        {},
        {"port": f"{sign}{2**53}"},
        {"port": f"{sign}{2**53 + 1}"},
    ]


def test_characters_that_do_not_show_are_marked_and_no_cell_is_called_a_stranger():
    table = _read("name,note\nle\u200baf,a\u2028b\nspine,x\n")
    rows = cells.table_rows(table, ColumnMapping(1, {"note": 2}), FIELDS, {})
    assert rows[0]["marks"]["name"] == ["hidden_characters"]
    assert rows[0]["marks"]["values"] == {"note": ["hidden_characters"]}
    assert rows[1]["marks"] == {
        "name": [],
        "values": {},
        "from_template": ["port", "enable"],
        "missing": ["ip"],
    }


# --- The fingerprint ------------------------------------------------------------------------


def test_the_fingerprint_covers_where_a_plan_came_from():
    table = _read("name,ip\na,1\n")
    mapping = ColumnMapping(1, {"ip": 2})
    shown = columns.shown_columns(table, FIELDS)
    content = plans.PlanContent(
        template_id="t",
        template_name="n",
        template_updated_at="u",
        topology_type="CLOUD",
        fields=[],
        rows=cells.table_rows(table, mapping, FIELDS, {}),
        masked_lines=[],
        from_plan_id=None,
        source_table=cells.source_table(table, shown, mapping, {}, "person"),
    )
    [row], kept = content.rows, content.source_table
    others = [{**kept, key: "other"} for key in kept] + [None, {}]
    changed = [dataclasses.replace(content, source_table=other) for other in others]
    changed += [
        dataclasses.replace(content, rows=[{**row, "source": {**row["source"], key: "other"}}])
        for key in row["source"]
    ]
    prints = {plans.fingerprint(each) for each in (content, *changed)}
    assert len(prints) == len(changed) + 1
