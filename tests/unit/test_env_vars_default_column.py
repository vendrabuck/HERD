"""Static pin (issue #1737): the `Default` cell of a Settings field's row in
docs/ENV_VARS.md states the field's Settings default.

The default of a setting lives in three places: the Settings field, the
`${VAR:-default}` line in docker-compose.yml, and the `Default` column of the
variable's row in docs/ENV_VARS.md. test_compose_settings_wiring.py ties the first
two together (OPS-GUARD-1); this file ties the third to the first (OPS-GUARD-18).

What is compared. Every Settings field of every service in SERVICE_NAMES that has
a default (a required field has none) and one operator-facing variable (its own
name upper-cased, or the renamed variable test_compose_settings_wiring.py records;
DATABASE_URL, built from three variables, is not compared). Its Settings default is
the value _load_settings_fields reports, JSON-decoded (a value JSON cannot hold
arrives as its str(), so a non-empty SecretStr default arrives masked). For each
such variable, in this order:

- it must have at least one row in docs/ENV_VARS.md, in any table read, or the guard
  fails (a renamed or new field with no row is caught here); this holds for an
  exempt variable too;
- a variable in DEFAULT_CELL_EXEMPTIONS is judged no further;
- at least one of its rows must be in a table with a `Default` column, unless the
  variable is listed in NO_DEFAULT_CELL with a reason (the variables that today are
  documented only in the Required table and the superadmin seed table);
- every service that has the variable must have the same default, since a row
  cannot say which service it documents;
- the default must have a written form (below); one that has none (None, a dict)
  fails, saying the variable needs an exemption with its reason;
- every row of it in a table with a `Default` column is compared, so a variable
  documented in two such rows is held to both.

How a table is read. A table is a header row, then a delimiter row, then body rows,
each a line that starts with `|` after at most three spaces; cells are split on
`|` not preceded by a backslash, and `\\|` in a cell reads as `|`. In every table
a header cell that, ignoring case, `*`, `_`, backticks, and surrounding white space,
starts with `variable` must be exactly `Variable`; in a table whose header has a
cell `Variable`, one that starts with `default` must be exactly `Default`; a header
holds at most one cell of each kind. A header that breaks this fails, naming its
line (a near miss such as `Default value` would otherwise turn the table's defaults
off). Only tables whose header has a cell `Variable` are read; a row counts when its
`Variable` cell is exactly the variable's name in single backticks (`` `NAME` ``,
nothing before or after it, so `` `NAME` (deprecated) `` is not a row of NAME). The
`Default` cell, stripped of surrounding white space, is read three ways only:

- it starts with a code span (a run of backticks closed by a run of the same
  length; one space is removed from each end of the content when both ends have
  one and the content is not all spaces): the value is that span's content, and
  the text after the span is ignored, so `` `604800` (7 days) `` reads `604800`;
- it is exactly `(empty)`: the value is the empty string;
- anything else (prose, `empty` without parentheses, text before the first code
  span) cannot be read and fails unless exempt.

How a value is compared. A Settings default that is an int or a float (a bool is
not) matches a value written as decimal digits with an optional sign and an
optional fraction, compared as a number, so `90.0` matches 90 and `90` matches
90.0; `1e1`, `10_000`, and `nan` do not match any number. Every other default is
written as an operator writes it in .env and compared as exact text: a bool as
`true` or `false`, a list as its items joined by commas with no spaces, a string as
itself. A default of None, a dict, or any other type has no written form. Nothing
else is normalized: no case folding, no unit conversion, no quote stripping, so
`""` is two quote characters, not the empty string.

Exemptions. A variable whose cell the guard cannot judge is listed in
DEFAULT_CELL_EXEMPTIONS with a one-line reason; the exemption waives every check
after the first, never the row it must have. A variable documented only in tables without
a `Default` column is listed in NO_DEFAULT_CELL with a reason. An entry of either
list is stale, and fails, when no compared Settings field has that variable (the
field is gone, required, or reached through several variables); an exemption is
also stale when the variable would pass without it, and a NO_DEFAULT_CELL entry when
the variable now has a row with a `Default` cell.

Limits (not seen):

- the defaults of the NO_DEFAULT_CELL variables, which no `Default` cell states;
- rows whose variable is no Settings field (compose-level knobs such as
  `HERD_GATEWAY_BIND`, the config service's own settings, Makefile and test-runner
  variables) and the fields of the config service, which has no Settings model;
- which service a row documents: a variable whose services share one default is
  compared against every row, and one whose services differ needs an exemption;
- a default the document writes in another unit (`7 days` for 604800) or in other
  words fails as a mismatch or as unreadable; it is never converted;
- the text after a cell's leading code span, even when it contradicts the span:
  `` `10` (really 99) `` reads `10`;
- a table indented four or more spaces: GitHub renders one inside a list item, but
  the guard does not read it, so a variable documented only there fails as having no
  row, and the message says to unindent the table;
- markdown structure around a table: rows inside an HTML comment or a fenced code
  block are read like any other, so a wrong default there fails and a variable whose
  only row is there passes the row check;
- tables in any other document (the specs, the ADRs): only docs/ENV_VARS.md is read;
- the compose `${VAR:-default}` is not read here; OPS-GUARD-1 holds it equal to the
  Settings default.
"""

from __future__ import annotations

import functools
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest

from tests.unit.test_compose_settings_wiring import (
    SERVICE_NAMES,
    _load_settings_fields,
    operator_variables,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_VARS_PATH = REPO_ROOT / "docs" / "ENV_VARS.md"

DEFAULT_CELL_EXEMPTIONS: dict[str, str] = {
    "DB_SCHEMA": (
        "each service defaults to its own schema name, and each of the two rows "
        "documents one service's (ai-orchestrator, integration); a row cannot say "
        "which service it is for."
    ),
    "CORS_ORIGINS": (
        "the cell states the code default and the compose default separately "
        '(OPS-GUARD-1\'s one compose difference), writing the empty code default as `""`.'
    ),
}

NO_DEFAULT_CELL: dict[str, str] = {
    "INTERNAL_API_TOKEN": (
        "documented in the Required table, which gives an example or format instead of "
        "a default because the value must be set."
    ),
    "SECRETS_KEK": (
        "documented in the Required table, which gives an example or format instead of "
        "a default because the value must be set."
    ),
    "SECRETS_KEK_PREVIOUS": (
        "documented in the Required table beside SECRETS_KEK, as normally unset; that "
        "table has no Default column."
    ),
    "SUPERADMIN_EMAIL": "documented in the superadmin seed table, which has no Default column.",
    "SUPERADMIN_USERNAME": "documented in the superadmin seed table, which has no Default column.",
    "SUPERADMIN_PASSWORD": "documented in the superadmin seed table, which has no Default column.",
}

_TABLE_ROW = re.compile(r"^ {0,3}\|")
_DELIMITER_CELL = re.compile(r":?-+:?")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_LEADING_BACKTICKS = re.compile(r"^`+")
_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DECIMAL_NUMBER = re.compile(r"[+-]?[0-9]+(\.[0-9]+)?")
_HEADER_NOISE = re.compile(r"[*_`]")
_INDENT_HINT = (
    "a table indented four or more spaces, as inside a list item, is not read: unindent it"
)


@dataclass(frozen=True)
class DocRow:
    """One body row of a docs/ENV_VARS.md table whose Variable cell names a variable."""

    line: int
    variable: str
    default_cell: str | None  # None: the row's table has no Default column


@dataclass(frozen=True)
class Table:
    """A markdown table: its header line number, header cells, and numbered body rows."""

    header_line: int
    header: list[str]
    body: list[tuple[int, list[str]]]


def split_cells(line: str) -> list[str]:
    """The cells of a table line, split on unescaped `|`, `\\|` read as `|`."""
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|") and not text.endswith("\\|"):
        text = text[:-1]
    return [cell.strip().replace("\\|", "|") for cell in _CELL_SPLIT.split(text)]


def leading_code_span(cell: str) -> str | None:
    """The content of the code span the cell starts with, or None when it does not
    start with a closed code span (CommonMark: a backtick run closed by a run of the
    same length; one space stripped from each end when both ends have one and the
    content is not all spaces)."""
    opening = _LEADING_BACKTICKS.match(cell)
    if opening is None:
        return None
    fence = opening.group(0)
    closing = re.search(rf"(?<!`){fence}(?!`)", cell[len(fence) :])
    if closing is None:
        return None
    content = cell[len(fence) : len(fence) + closing.start()]
    if len(content) >= 2 and content[0] == " " and content[-1] == " " and content.strip(" "):
        content = content[1:-1]
    return content


def read_default_cell(cell: str) -> str | None:
    """The default a Default cell states, or None when the guard cannot read it."""
    cell = cell.strip()
    if cell == "(empty)":
        return ""
    return leading_code_span(cell)


def parse_tables(text: str) -> list[Table]:
    """Every table in the text (module docstring, "How a table is read")."""
    tables = []
    lines = text.splitlines()
    index = 0
    while index < len(lines) - 1:
        header_line, delimiter_line = lines[index], lines[index + 1]
        if not (_TABLE_ROW.match(header_line) and _TABLE_ROW.match(delimiter_line)):
            index += 1
            continue
        if not all(_DELIMITER_CELL.fullmatch(cell) for cell in split_cells(delimiter_line)):
            index += 1
            continue
        table = Table(index + 1, split_cells(header_line), [])
        index += 2
        while index < len(lines) and _TABLE_ROW.match(lines[index]):
            table.body.append((index + 1, split_cells(lines[index])))
            index += 1
        tables.append(table)
    return tables


def header_problems(text: str) -> list[str]:
    """Every header whose `Variable` or `Default` column is misnamed or doubled."""
    problems = []
    for table in parse_tables(text):
        for word in ("Variable", "Default"):
            if word == "Default" and "Variable" not in table.header:
                continue
            near = [
                cell
                for cell in table.header
                if _HEADER_NOISE.sub("", cell).strip().lower().startswith(word.lower())
            ]
            misnamed = [cell for cell in near if cell != word]
            if misnamed or len(near) > 1:
                problems.append(
                    f"docs/ENV_VARS.md:{table.header_line}: header cells {near!r} of a "
                    f"table; the {word} column must be one cell exactly {word!r} so the "
                    "guard reads it"
                )
    return problems


def parse_env_var_rows(text: str) -> dict[str, list[DocRow]]:
    """Every table body row whose Variable cell is exactly a name in single
    backticks, by variable, with its Default cell when the table has a Default
    column."""
    rows: dict[str, list[DocRow]] = {}
    for table in parse_tables(text):
        if "Variable" not in table.header:
            continue
        variable_column = table.header.index("Variable")
        default_column = table.header.index("Default") if "Default" in table.header else None
        for line, cells in table.body:
            if variable_column >= len(cells):
                continue
            name = leading_code_span(cells[variable_column])
            whole = f"`{name}`" == cells[variable_column]
            if name is not None and whole and _VARIABLE_NAME.fullmatch(name):
                default_cell = None
                if default_column is not None:
                    default_cell = cells[default_column] if default_column < len(cells) else ""
                rows.setdefault(name, []).append(DocRow(line, name, default_cell))
    return rows


def has_written_form(settings_default: object) -> bool:
    """Whether a Default cell can state this Settings default at all."""
    return isinstance(settings_default, (bool, int, float, list, str))


def written_default_matches(value: str, settings_default: object) -> bool:
    """Whether the value a cell states is the Settings default (module docstring,
    "How a value is compared")."""
    if isinstance(settings_default, bool):
        return value == ("true" if settings_default else "false")
    if isinstance(settings_default, (int, float)):
        if not _DECIMAL_NUMBER.fullmatch(value):
            return False
        return Decimal(value) == Decimal(str(settings_default))
    if isinstance(settings_default, list):
        return value == ",".join(str(item) for item in settings_default)
    if isinstance(settings_default, str):
        return value == settings_default
    return False


def no_row_problem(variable: str, defaults: dict[str, object]) -> str:
    return (
        f"{variable}: no row in docs/ENV_VARS.md for the Settings field of "
        f"{', '.join(sorted(defaults))}; add one with its default ({_INDENT_HINT})"
    )


def variable_problems(
    variable: str,
    defaults: dict[str, object],
    rows: list[DocRow],
    no_default_cell: dict[str, str],
) -> list[str]:
    """What is wrong with one variable's rows, given each service's default for it
    ({service: default}); empty when the document states the default. Exemptions
    are the caller's business."""
    if not rows:
        return [no_row_problem(variable, defaults)]
    with_cell = [row for row in rows if row.default_cell is not None]
    if not with_cell:
        if variable in no_default_cell:
            return []
        lines = ", ".join(f"docs/ENV_VARS.md:{row.line}" for row in rows)
        return [
            f"{variable}: every row ({lines}) is in a table without a Default column; "
            "give it a row in a table with one, or list it in NO_DEFAULT_CELL with a "
            f"reason ({_INDENT_HINT})"
        ]
    distinct = {json.dumps(value, sort_keys=True): value for value in defaults.values()}
    if len(distinct) > 1:
        return [
            f"{variable}: the services' Settings defaults differ "
            f"({', '.join(f'{svc}={defaults[svc]!r}' for svc in sorted(defaults))}), so no "
            "one Default cell can state them; exempt it with a reason"
        ]
    settings_default = next(iter(distinct.values()))
    if not has_written_form(settings_default):
        kind = "None" if settings_default is None else type(settings_default).__name__
        return [
            f"{variable}: the Settings default is {settings_default!r}, and a {kind} "
            "default has no written form in a Default cell; the variable needs an entry "
            "in DEFAULT_CELL_EXEMPTIONS with its reason"
        ]
    problems = []
    for row in with_cell:
        value = read_default_cell(row.default_cell)
        if value is None:
            problems.append(
                f"{variable} (docs/ENV_VARS.md:{row.line}): Default cell "
                f"{row.default_cell!r} neither starts with a code span nor is (empty)"
            )
        elif not written_default_matches(value, settings_default):
            problems.append(
                f"{variable} (docs/ENV_VARS.md:{row.line}): Default cell states "
                f"{value!r}, the Settings default is {settings_default!r}"
            )
    return problems


def compared_defaults(
    fields_by_service: dict[str, dict[str, dict]],
) -> dict[str, dict[str, object]]:
    """{variable: {service: default}} for every field the guard compares: one with a
    default, reached through one operator-facing variable."""
    compared: dict[str, dict[str, object]] = {}
    for service, fields in fields_by_service.items():
        for field_name, meta in fields.items():
            if meta["required"]:
                continue
            variables = operator_variables(field_name)
            if len(variables) != 1:
                continue
            compared.setdefault(next(iter(variables)), {})[service] = meta["default"]
    return compared


def default_cell_problems(
    fields_by_service: dict[str, dict[str, dict]],
    doc_text: str,
    exemptions: dict[str, str],
    no_default_cell: dict[str, str] | None = None,
) -> list[str]:
    """Every header problem, then every problem with a compared variable; an exempt
    variable is held only to having a row."""
    no_default_cell = no_default_cell or {}
    rows = parse_env_var_rows(doc_text)
    problems = header_problems(doc_text)
    for variable, defaults in sorted(compared_defaults(fields_by_service).items()):
        variable_rows = rows.get(variable, [])
        if variable in exemptions:
            if not variable_rows:
                problems.append(no_row_problem(variable, defaults))
            continue
        problems.extend(variable_problems(variable, defaults, variable_rows, no_default_cell))
    return problems


def stale_exemptions(
    fields_by_service: dict[str, dict[str, dict]],
    doc_text: str,
    exemptions: dict[str, str],
    no_default_cell: dict[str, str] | None = None,
) -> list[str]:
    """Exemptions for a variable no compared field has, or that would pass without
    the exemption."""
    no_default_cell = no_default_cell or {}
    rows = parse_env_var_rows(doc_text)
    compared = compared_defaults(fields_by_service)
    stale = []
    for variable in sorted(exemptions):
        if variable not in compared:
            stale.append(f"{variable}: exempt but no compared Settings field has it")
        elif not variable_problems(
            variable, compared[variable], rows.get(variable, []), no_default_cell
        ):
            stale.append(f"{variable}: exempt but its Default cells now state the default")
    return stale


def stale_no_default_cell(
    fields_by_service: dict[str, dict[str, dict]],
    doc_text: str,
    no_default_cell: dict[str, str],
) -> list[str]:
    """NO_DEFAULT_CELL entries for a variable no compared field has, or that now has
    a row with a Default cell."""
    rows = parse_env_var_rows(doc_text)
    compared = compared_defaults(fields_by_service)
    stale = []
    for variable in sorted(no_default_cell):
        with_cell = [row for row in rows.get(variable, []) if row.default_cell is not None]
        if variable not in compared:
            stale.append(
                f"{variable}: listed in NO_DEFAULT_CELL but no compared Settings field has it"
            )
        elif with_cell:
            stale.append(
                f"{variable}: listed in NO_DEFAULT_CELL but docs/ENV_VARS.md:"
                f"{with_cell[0].line} is a row of it with a Default cell"
            )
    return stale


@functools.cache
def _repo_fields() -> dict[str, dict[str, dict]]:
    return {service: _load_settings_fields(service) for service in SERVICE_NAMES}


def test_every_default_cell_states_the_settings_default():
    """Also the proof that the parser reads the document: a parser that found no
    rows would fail here once for every compared variable (no row)."""
    problems = default_cell_problems(
        _repo_fields(), ENV_VARS_PATH.read_text(), DEFAULT_CELL_EXEMPTIONS, NO_DEFAULT_CELL
    )
    assert not problems, "docs/ENV_VARS.md Default cells:\n" + "\n".join(problems)


def test_no_stale_default_cell_exemptions():
    stale = stale_exemptions(
        _repo_fields(), ENV_VARS_PATH.read_text(), DEFAULT_CELL_EXEMPTIONS, NO_DEFAULT_CELL
    )
    assert not stale, "stale Default-cell exemptions:\n" + "\n".join(stale)


def test_no_stale_no_default_cell_entries():
    stale = stale_no_default_cell(_repo_fields(), ENV_VARS_PATH.read_text(), NO_DEFAULT_CELL)
    assert not stale, "stale NO_DEFAULT_CELL entries:\n" + "\n".join(stale)


def test_only_env_vars_md_is_read(monkeypatch: pytest.MonkeyPatch):
    """The tables in other documents (specs, ADRs) are not read: the three
    repository checks read docs/ENV_VARS.md and no other markdown file (reads
    through Path.read_text are recorded)."""
    read: list[Path] = []
    real_read_text = Path.read_text

    def recording_read_text(self: Path, *args, **kwargs) -> str:
        read.append(self)
        return real_read_text(self, *args, **kwargs)

    _repo_fields()  # the Settings come from subprocesses; load them before recording
    monkeypatch.setattr(Path, "read_text", recording_read_text)
    test_every_default_cell_states_the_settings_default()
    test_no_stale_default_cell_exemptions()
    test_no_stale_no_default_cell_entries()
    assert {path for path in read if path.suffix == ".md"} == {ENV_VARS_PATH}


# --- the cell reader, both directions


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("`31536000`", "31536000"),
        ("`604800` (7 days)", "604800"),
        ("`262144` (256 KiB; 4194304 before #1484)", "262144"),
        ("`(sAMAccountName={username})`", "(sAMAccountName={username})"),
        ("`single sign-on`", "single sign-on"),
        ("(empty)", ""),
        ("  (empty)  ", ""),
        ("``a`b``", "a`b"),
        ("`` `x` ``", "`x`"),
        ("`  `", "  "),
        ("``", None),
        ("empty", None),
        ("(empty) by default", None),
        ("unset (every IPv4 interface, `0.0.0.0`)", None),
        ("default `5`", None),
        ("`5", None),
        ("``5`", None),
        ("", None),
    ],
)
def test_read_default_cell(cell: str, expected: str | None):
    assert read_default_cell(cell) == expected


@pytest.mark.parametrize(
    ("value", "settings_default"),
    [
        ("90.0", 90.0),
        ("90.0", 90),
        ("90", 90.0),
        ("10", 10),
        ("-1", -1),
        ("+5", 5),
        ("true", True),
        ("false", False),
        ("", ""),
        ("HS256", "HS256"),
        ("a,b,c", ["a", "b", "c"]),
        ("1,5,15,60,120", "1,5,15,60,120"),
    ],
)
def test_a_value_that_states_the_default_matches(value: str, settings_default: object):
    assert written_default_matches(value, settings_default)


@pytest.mark.parametrize(
    ("value", "settings_default"),
    [
        ("31536001", 31536000),
        ("90.5", 90),
        ("1e1", 10),
        ("10_000", 10000),
        ("nan", float("nan")),
        (" 10", 10),
        ("", 0),
        ("True", True),
        ("1", True),
        ("true", 1),
        ("0", False),
        ("hs256", "HS256"),
        ('""', ""),
        ("a, b, c", ["a", "b", "c"]),
        ("10", "10.0"),
        ("", None),
        ("None", None),
    ],
)
def test_a_value_that_does_not_state_the_default_fails(value: str, settings_default: object):
    assert not written_default_matches(value, settings_default)


# --- the table reader


_DOC = """\
# Doc

| Variable | Default | Purpose |
|---|---|---|
| `ALPHA` | `31536000` | Bound. |
  | `BETA` | `604800` (7 days) | Indented row, still in the table. |
| `GAMMA` | (empty) | Pipe \\| inside. |
| not a variable | `1` | Ignored. |

| Variable | Example / format | Purpose |
| --- | --- | --- |
| `DELTA` | 64 hex digits | No Default column. |

   | Variable | Default | Purpose |
   |---|---|---|
   | `ZETA` | `3` | Three spaces: a table, read. |

    | Variable | Default | Purpose |
    |---|---|---|
    | `EPSILON` | `4` | Four spaces: a code block, not read. |

| Variable | Default | Read by |
|---|---|---|
| `ALPHA` | `31536000` | Second row of the same variable. |
"""


def test_table_reader_finds_rows_and_their_default_cells():
    rows = parse_env_var_rows(_DOC)
    assert sorted(rows) == ["ALPHA", "BETA", "DELTA", "GAMMA", "ZETA"]
    assert [(row.line, row.default_cell) for row in rows["ALPHA"]] == [
        (5, "`31536000`"),
        (24, "`31536000`"),
    ]
    assert rows["BETA"][0].default_cell == "`604800` (7 days)"
    assert rows["GAMMA"][0].default_cell == "(empty)"
    assert rows["DELTA"][0].default_cell is None
    assert [(row.line, row.default_cell) for row in rows["ZETA"]] == [(16, "`3`")]


def test_a_table_indented_four_spaces_is_not_read_and_the_message_says_to_unindent():
    doc = "- item\n\n" + "".join(
        f"    {line}\n"
        for line in ("| Variable | Default | Purpose |", "|---|---|---|", "| `ALPHA` | `1` | x |")
    )
    assert parse_env_var_rows(doc) == {}
    assert default_cell_problems(_fields(alpha=1), doc, {}) == [
        "ALPHA: no row in docs/ENV_VARS.md for the Settings field of svc; add one with "
        "its default (a table indented four or more spaces, as inside a list item, is "
        "not read: unindent it)"
    ]


def test_split_cells_keeps_an_escaped_pipe_in_its_cell():
    assert split_cells("| `A` | `x\\|y` | p |") == ["`A`", "`x|y`", "p"]


@pytest.mark.parametrize(
    "cell",
    ["`ALPHA` (deprecated)", "**`ALPHA`**", "``ALPHA``", "` ALPHA `", "`ALPHA`, `BETA`", "ALPHA"],
)
def test_a_variable_cell_that_is_not_exactly_the_name_in_backticks_is_not_a_row(cell: str):
    assert parse_env_var_rows(_doc(f"| {cell} | `1` | x |")) == {}


@pytest.mark.parametrize(
    ("header", "cells"),
    [
        ("| Variable | Default value | Purpose |", ["Default value"]),
        ("| Variable | default | Purpose |", ["default"]),
        ("| Variable | Default (code) | Purpose |", ["Default (code)"]),
        ("| Variable | **Default** | Purpose |", ["**Default**"]),
        ("| Variable | _Default_ | Purpose |", ["_Default_"]),
        ("| Variable | `Default` | Purpose |", ["`Default`"]),
        ("| Variable | DEFAULT | Purpose |", ["DEFAULT"]),
        ("| Variable | Defaults | Purpose |", ["Defaults"]),
        ("| Variable | Default | Default |", ["Default", "Default"]),
        ("| Variable | Default | Default note |", ["Default", "Default note"]),
        ("| **Variable** | Default | Purpose |", ["**Variable**"]),
        ("| variable name | Default | Purpose |", ["variable name"]),
        ("| Variable | Variable | Default |", ["Variable", "Variable"]),
    ],
)
def test_a_header_near_miss_fails_naming_the_line(header: str, cells: list[str]):
    """A misnamed column would turn the table off and let a wrong default pass."""
    doc = "# Doc\n\n" + _doc("| `ALPHA` | `99` | x |", header=header)
    problems = default_cell_problems(_fields(), doc, {})
    word = "Default" if cells[0].strip("*_`").lower().startswith("default") else "Variable"
    assert problems == [
        f"docs/ENV_VARS.md:3: header cells {cells!r} of a table; the {word} column must "
        f"be one cell exactly {word!r} so the guard reads it"
    ]


@pytest.mark.parametrize(
    "header",
    [
        "| Variable | Default | Purpose |",
        "| Variable | Default | Read by |",
        "| Variable | Default | Set by | Purpose |",
        "| Variable | Example / format | Used by | Purpose |",
        "| Variable | Purpose |",
        "| Setting | Default value |",
        "| Name | Defaults to |",
    ],
)
def test_an_exact_header_or_a_table_without_a_variable_column_passes(header: str):
    assert header_problems(_doc(header=header)) == []


# --- the guard over a synthetic repository, both directions


def _fields(**defaults: object) -> dict[str, dict[str, dict]]:
    """One service whose fields (lower-case names) have the given defaults."""
    return {
        "svc": {
            name: {"required": False, "default": value, "alias": None, "validation_alias": None}
            for name, value in defaults.items()
        }
    }


def _doc(*rows: str, header: str = "| Variable | Default | Purpose |") -> str:
    return "\n".join([header, "|---|---|---|", *rows]) + "\n"


def test_an_honest_document_passes():
    fields = _fields(alpha=31536000, beta=90, gamma="", delta=True, epsilon=["a", "b"])
    doc = _doc(
        "| `ALPHA` | `31536000` | x |",
        "| `BETA` | `90.0` | x |",
        "| `GAMMA` | (empty) | x |",
        "| `DELTA` | `true` (on) | x |",
        "| `EPSILON` | `a,b` | x |",
    )
    assert default_cell_problems(fields, doc, {}) == []


def test_a_drifted_default_fails_naming_the_line_and_both_values():
    problems = default_cell_problems(
        _fields(alpha=31536000), _doc("| `ALPHA` | `31536001` | x |"), {}
    )
    assert problems == [
        "ALPHA (docs/ENV_VARS.md:3): Default cell states '31536001', "
        "the Settings default is 31536000"
    ]


def test_text_after_the_leading_code_span_is_ignored_even_when_it_contradicts():
    doc = _doc("| `ALPHA` | `10` (really 99) | x |")
    assert default_cell_problems(_fields(alpha=10), doc, {}) == []
    assert default_cell_problems(_fields(alpha=99), doc, {}) == [
        "ALPHA (docs/ENV_VARS.md:3): Default cell states '10', the Settings default is 99"
    ]


def test_a_field_with_no_row_fails():
    problems = default_cell_problems(_fields(renamed_alpha=1), _doc("| `ALPHA` | `1` | x |"), {})
    assert problems == [
        "RENAMED_ALPHA: no row in docs/ENV_VARS.md for the Settings field of svc; "
        "add one with its default (a table indented four or more spaces, as inside a "
        "list item, is not read: unindent it)"
    ]


def test_an_unreadable_cell_fails():
    problems = default_cell_problems(_fields(alpha=""), _doc("| `ALPHA` | empty | x |"), {})
    assert problems == [
        "ALPHA (docs/ENV_VARS.md:3): Default cell 'empty' neither starts with a code "
        "span nor is (empty)"
    ]


@pytest.mark.parametrize(
    ("cells", "wrong_line"),
    [
        (["`1`", "`2`"], 4),
        (["`2`", "`1`"], 3),
        (["`1`", "`2`", "`1`"], 4),
    ],
    ids=["last-wrong", "first-wrong", "middle-of-three-wrong"],
)
def test_every_default_row_of_a_variable_is_compared(cells: list[str], wrong_line: int):
    doc = _doc(*(f"| `ALPHA` | {cell} | x |" for cell in cells))
    assert default_cell_problems(_fields(alpha=1), doc, {}) == [
        f"ALPHA (docs/ENV_VARS.md:{wrong_line}): Default cell states '2', the Settings default is 1"
    ]


def test_a_row_in_a_table_without_a_default_column_is_a_row_but_not_compared():
    doc = _doc("| `ALPHA` | 64 hex digits | x |", header="| Variable | Example | Purpose |")
    doc += "\n" + _doc("| `ALPHA` | `anything` | x |")
    assert default_cell_problems(_fields(alpha="anything"), doc, {}) == []


def test_a_variable_with_rows_only_in_tables_without_a_default_column_fails():
    doc = _doc("| `ALPHA` | 64 hex digits | x |", header="| Variable | Example | Purpose |")
    assert default_cell_problems(_fields(alpha="anything"), doc, {}) == [
        "ALPHA: every row (docs/ENV_VARS.md:3) is in a table without a Default column; "
        "give it a row in a table with one, or list it in NO_DEFAULT_CELL with a reason "
        "(a table indented four or more spaces, as inside a list item, is not read: "
        "unindent it)"
    ]
    assert default_cell_problems(_fields(alpha="anything"), doc, {}, {"ALPHA": "reason"}) == []


def test_a_no_default_cell_variable_still_needs_a_row():
    problems = default_cell_problems(_fields(alpha=""), _doc(), {}, {"ALPHA": "reason"})
    assert problems == [
        "ALPHA: no row in docs/ENV_VARS.md for the Settings field of svc; add one with "
        "its default (a table indented four or more spaces, as inside a list item, is "
        "not read: unindent it)"
    ]


def test_a_no_default_cell_variable_with_a_default_cell_is_compared():
    doc = _doc("| `ALPHA` | `2` | x |")
    assert default_cell_problems(_fields(alpha=1), doc, {}, {"ALPHA": "reason"}) == [
        "ALPHA (docs/ENV_VARS.md:3): Default cell states '2', the Settings default is 1"
    ]


@pytest.mark.parametrize(
    ("entry", "fields", "doc", "message"),
    [
        (
            "GONE",
            _fields(alpha=1),
            _doc("| `ALPHA` | `1` | x |"),
            "GONE: listed in NO_DEFAULT_CELL but no compared Settings field has it",
        ),
        (
            "BETA",
            {"svc": {"beta": {"required": True, "default": None}}},
            _doc("| `BETA` | x | x |", header="| Variable | Example | Purpose |"),
            "BETA: listed in NO_DEFAULT_CELL but no compared Settings field has it",
        ),
        (
            "ALPHA",
            _fields(alpha=""),
            _doc("| `ALPHA` | x | x |", header="| Variable | Example | Purpose |")
            + "\n"
            + _doc("| `ALPHA` | (empty) | x |"),
            "ALPHA: listed in NO_DEFAULT_CELL but docs/ENV_VARS.md:7 is a row of it with a "
            "Default cell",
        ),
    ],
    ids=["field-gone", "field-not-compared", "now-has-a-default-cell"],
)
def test_a_stale_no_default_cell_entry_fails(entry, fields, doc, message):
    assert stale_no_default_cell(fields, doc, {entry: "reason"}) == [message]


def test_a_no_default_cell_entry_still_needed_is_not_stale():
    doc = _doc("| `ALPHA` | x | x |", header="| Variable | Example | Purpose |")
    assert stale_no_default_cell(_fields(alpha=""), doc, {"ALPHA": "reason"}) == []


@pytest.mark.parametrize(
    ("default", "kind"),
    [(None, "None"), ({"a": 1}, "dict")],
)
def test_a_default_with_no_written_form_fails_saying_to_exempt_it(default: object, kind: str):
    doc = _doc("| `ALPHA` | (empty) | x |")
    assert default_cell_problems(_fields(alpha=default), doc, {}) == [
        f"ALPHA: the Settings default is {default!r}, and a {kind} default has no "
        "written form in a Default cell; the variable needs an entry in "
        "DEFAULT_CELL_EXEMPTIONS with its reason"
    ]
    assert default_cell_problems(_fields(alpha=default), doc, {"ALPHA": "reason"}) == []
    assert stale_exemptions(_fields(alpha=default), doc, {"ALPHA": "reason"}) == []


def test_rows_in_an_html_comment_or_a_fenced_block_are_read():
    fenced = "```markdown\n" + _doc("| `ALPHA` | `2` | x |") + "```\n"
    assert default_cell_problems(_fields(alpha=1), fenced, {}) == [
        "ALPHA (docs/ENV_VARS.md:4): Default cell states '2', the Settings default is 1"
    ]
    commented = "<!--\n" + _doc("| `ALPHA` | `1` | x |") + "-->\n"
    assert default_cell_problems(_fields(alpha=1), commented, {}) == []
    assert sorted(parse_env_var_rows(commented)) == ["ALPHA"]


def test_services_that_disagree_fail_unless_exempt():
    fields = {
        "one": _fields(db_schema="one")["svc"],
        "two": _fields(db_schema="two")["svc"],
    }
    doc = _doc("| `DB_SCHEMA` | `one` | x |")
    assert default_cell_problems(fields, doc, {}) == [
        "DB_SCHEMA: the services' Settings defaults differ (one='one', two='two'), so "
        "no one Default cell can state them; exempt it with a reason"
    ]
    assert default_cell_problems(fields, doc, {"DB_SCHEMA": "reason"}) == []
    assert stale_exemptions(fields, doc, {"DB_SCHEMA": "reason"}) == []


def test_required_and_several_variable_fields_are_not_compared():
    fields = _fields(alpha=1, database_url="sqlite://")
    fields["svc"]["secret_key"] = {
        "required": True,
        "default": None,
        "alias": None,
        "validation_alias": None,
    }
    assert sorted(compared_defaults(fields)) == ["ALPHA"]
    assert default_cell_problems(fields, _doc("| `ALPHA` | `1` | x |"), {}) == []


def test_a_renamed_field_is_compared_under_its_operator_variable():
    assert sorted(compared_defaults(_fields(algorithm="HS256"))) == ["AUTH_ALGORITHM"]


def test_an_exempt_variable_is_skipped():
    doc = _doc("| `ALPHA` | `2` | x |")
    assert default_cell_problems(_fields(alpha=1), doc, {"ALPHA": "reason"}) == []


def test_an_exempt_variable_still_needs_a_row():
    problems = default_cell_problems(_fields(alpha=1), _doc(), {"ALPHA": "reason"})
    assert problems == [
        "ALPHA: no row in docs/ENV_VARS.md for the Settings field of svc; add one with "
        "its default (a table indented four or more spaces, as inside a list item, is "
        "not read: unindent it)"
    ]
    assert stale_exemptions(_fields(alpha=1), _doc(), {"ALPHA": "reason"}) == []


def test_an_exemption_for_a_field_that_no_longer_exists_is_stale():
    doc = _doc("| `ALPHA` | `1` | x |")
    assert stale_exemptions(_fields(alpha=1), doc, {"GONE": "reason"}) == [
        "GONE: exempt but no compared Settings field has it"
    ]


def test_an_exemption_that_is_no_longer_needed_is_stale():
    doc = _doc("| `ALPHA` | `1` | x |")
    assert stale_exemptions(_fields(alpha=1), doc, {"ALPHA": "reason"}) == [
        "ALPHA: exempt but its Default cells now state the default"
    ]


def test_an_exemption_still_needed_is_not_stale():
    doc = _doc('| `ALPHA` | `""` in code | x |')
    assert stale_exemptions(_fields(alpha=""), doc, {"ALPHA": "reason"}) == []
