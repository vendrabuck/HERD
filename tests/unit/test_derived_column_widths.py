"""Static guard: a column that takes a value DERIVED from another service's stored text
is at least as wide as the widest value that can reach it (issue #1822).

A request field is bounded by the column it is written to where the request arrives
(issue #1803, each service's `test_request_text_nul.py`). A value built later from
stored text, a name copied into another service's column or a sentence around a name,
is past every request check, and PostgreSQL refuses it with SQLSTATE 22001 when it is
longer than a `varchar(n)` column, while the SQLite unit suites store it. This guard
enumerates those writes:

- `COPIED`: a stored name copied unchanged into another column. The destination must
  be at least as wide as every source column the name can come from.
- `TEMPLATED`: a sentence built around stored values (an f-string in the renderer the
  entry names). The destination must be at least as wide as the f-string's fixed
  characters plus the widest value of each placeholder, for every f-string the entry
  names. The fixed text is read from the f-string itself, so a longer wording is seen.
- `CUT_TO_FIT`: a sentence whose stored part is cut to fit the column where it is
  built; the cut is pinned by the service test the entry names, and the guard checks
  that the test is defined.

The widths are read statically with the `ast` module, never by importing a service:
every service names its package `app`, so two cannot be imported in one process (the
posture of `test_poll_floor_parity.py`). A width is the argument of `String(...)` in a
`mapped_column(...)` of the model class: an integer literal, or a module-level integer
constant of the same file, or one that file imports from another `app.models` module.

Limits: the tables are the enumeration, written by hand from a sweep of every service
(issue #1822 lists it); a new derived write is seen only when an entry is added. A
column whose type is not a literal `String(n)` in that shape is reported as unreadable,
never passed. A template's placeholders must each be a bare name listed in its entry.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# A column: (path under the repo root, model class, attribute).
Column = tuple[str, str, str]

DEVICE_NAME: Column = ("services/inventory/app/models/device.py", "Device", "name")
PORT_NAME: Column = ("services/inventory/app/models/port.py", "Port", "name")
CONNECTION_PORT_A: Column = ("services/cabling/app/models/connection.py", "Connection", "port_a")
CONNECTION_PORT_B: Column = ("services/cabling/app/models/connection.py", "Connection", "port_b")
HEALTH_STATUS: Column = (
    "services/execution/app/models/device_health_status.py",
    "DeviceHealthStatus",
    "last_status",
)
# The widest text of a PostgreSQL `integer` (execution's consecutive failure count).
INTEGER_TEXT_WIDTH = len(str(-(2**31)))

# Every port name the wiring passes write: a connection's ports on the fork canvas,
# which are inventory port names.
_PORT_SOURCES = (CONNECTION_PORT_A, CONNECTION_PORT_B, PORT_NAME)
_L1 = "services/execution/app/models/l1_connection_assignment.py"
_L2 = "services/execution/app/models/l2_port_assignment.py"
_RUN = "services/execution/app/models/execution_run.py"

COPIED: dict[Column, tuple[Column, ...]] = {
    (_L1, "L1ConnectionAssignment", "port_a"): _PORT_SOURCES,
    (_L1, "L1ConnectionAssignment", "port_b"): _PORT_SOURCES,
    (_L2, "L2PortAssignment", "port"): _PORT_SOURCES,
    (_RUN, "ExecutionRun", "port_a"): _PORT_SOURCES,
    (_RUN, "ExecutionRun", "port_b"): _PORT_SOURCES,
}

_EVENT_ROUTER = "services/notifications/app/services/event_router.py"
_NOTIFICATION = "services/notifications/app/models/notification.py"

# destination to (renderer file, function, placeholder widths): every f-string the
# function returns as the body, i.e. the second element of each returned tuple.
TEMPLATED: dict[Column, tuple[str, str, dict[str, Column | int]]] = {
    (_NOTIFICATION, "Notification", "body"): (
        _EVENT_ROUTER,
        "_render_health_transition",
        {"name": DEVICE_NAME, "new_status": HEALTH_STATUS, "fails": INTEGER_TEXT_WIDTH},
    ),
}

# destination to (test file, test name) that pins the cut.
CUT_TO_FIT: dict[Column, tuple[str, str]] = {
    (_NOTIFICATION, "Notification", "title"): (
        "services/notifications/tests/test_event_router_health.py",
        "test_every_device_name_length_gives_a_title_within_the_column",
    ),
}


def _module(path: str) -> ast.Module:
    return ast.parse((REPO_ROOT / path).read_text(), filename=path)


def _resolve_int(path: str, node: ast.expr) -> int:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if not isinstance(node, ast.Name):
        raise AssertionError(f"{path}: width {ast.unparse(node)!r} is not a literal or a name")
    tree = _module(path)
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == node.id for t in stmt.targets
        ):
            return _resolve_int(path, stmt.value)
        if isinstance(stmt, ast.ImportFrom) and (stmt.module or "").startswith("app.models."):
            if any((alias.asname or alias.name) == node.id for alias in stmt.names):
                service_root = path.split("/app/", 1)[0]
                other = f"{service_root}/{stmt.module.replace('.', '/')}.py"
                return _resolve_int(other, ast.Name(id=node.id))
    raise AssertionError(f"{path}: width name {node.id!r} is not defined there")


def column_width(column: Column) -> int:
    """The `n` of `<attr>: Mapped[...] = mapped_column(String(n), ...)` in the class."""
    path, cls, attr = column
    for stmt in _module(path).body:
        if isinstance(stmt, ast.ClassDef) and stmt.name == cls:
            for item in stmt.body:
                if (
                    isinstance(item, ast.AnnAssign)
                    and isinstance(item.target, ast.Name)
                    and item.target.id == attr
                    and isinstance(item.value, ast.Call)
                ):
                    for arg in item.value.args:
                        if (
                            isinstance(arg, ast.Call)
                            and isinstance(arg.func, ast.Name)
                            and arg.func.id == "String"
                            and arg.args
                        ):
                            return _resolve_int(path, arg.args[0])
    raise AssertionError(f"{path}: {cls}.{attr} is not a mapped String(n) column")


def _returned_bodies(path: str, function: str) -> list[ast.JoinedStr]:
    for stmt in ast.walk(_module(path)):
        if isinstance(stmt, ast.FunctionDef) and stmt.name == function:
            bodies = []
            for node in ast.walk(stmt):
                if isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple):
                    body = node.value.elts[1]
                    assert isinstance(body, ast.JoinedStr), f"{function}: a body is not an f-string"
                    bodies.append(body)
            assert bodies, f"{function} returns no (title, body) tuple"
            return bodies
    raise AssertionError(f"{path}: no function {function}")


def widest_template(template: ast.JoinedStr, widths: dict[str, Column | int]) -> int:
    total = 0
    for part in template.values:
        if isinstance(part, ast.Constant):
            total += len(part.value)
            continue
        assert isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name), (
            f"placeholder {ast.unparse(part)!r} is not a bare name"
        )
        width = widths.get(part.value.id)
        assert width is not None, f"placeholder {part.value.id!r} has no width in the entry"
        total += width if isinstance(width, int) else column_width(width)
    return total


def _test_defined(path: str, name: str) -> bool:
    return any(
        isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef) and stmt.name == name
        for stmt in _module(path).body
    )


def _label(column: Column) -> str:
    return f"{column[1]}.{column[2]}"


@pytest.mark.parametrize("destination", list(COPIED), ids=_label)
def test_a_copied_name_fits_the_column_it_is_copied_to(destination):
    width = column_width(destination)
    too_narrow = {
        _label(source): column_width(source)
        for source in COPIED[destination]
        if column_width(source) > width
    }
    assert too_narrow == {}, f"{_label(destination)} is varchar({width})"


@pytest.mark.parametrize("destination", list(TEMPLATED), ids=_label)
def test_a_templated_sentence_fits_its_column(destination):
    path, function, widths = TEMPLATED[destination]
    width = column_width(destination)
    widest = [widest_template(t, widths) for t in _returned_bodies(path, function)]
    assert max(widest) <= width, (widest, width)


@pytest.mark.parametrize("destination", list(CUT_TO_FIT), ids=_label)
def test_a_cut_to_fit_column_names_the_test_that_pins_the_cut(destination):
    path, name = CUT_TO_FIT[destination]
    column_width(destination)
    assert _test_defined(path, name), f"{path} defines no {name}"


def test_the_width_reader_resolves_each_shape_it_claims():
    """The reader's own cases, so a pass above is not a misread width."""
    assert column_width(DEVICE_NAME) == 255
    # A module-level constant of the same file.
    assert column_width((_RUN, "ExecutionRun", "port_a")) == 255
    # A constant imported from another app.models module.
    assert column_width((_L2, "L2PortAssignment", "port")) == 255
    assert column_width(HEALTH_STATUS) == 20
    assert INTEGER_TEXT_WIDTH == 11
    with pytest.raises(AssertionError, match="is not a mapped String"):
        column_width((_RUN, "ExecutionRun", "input_params"))


def test_the_template_reader_counts_fixed_text_and_placeholders():
    [template] = [
        node
        for node in ast.walk(ast.parse('f"{name} is {fails}!"'))
        if isinstance(node, ast.JoinedStr)
    ]
    assert widest_template(template, {"name": DEVICE_NAME, "fails": 3}) == 255 + 4 + 3 + 1
    with pytest.raises(AssertionError, match="has no width"):
        widest_template(template, {"name": DEVICE_NAME})
