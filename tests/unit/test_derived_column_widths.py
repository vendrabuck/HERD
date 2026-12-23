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
`mapped_column(...)` of the model class: an integer literal, or a name bound to one by a
top-level statement of the same file (`NAME = 255` or `NAME: int = 255`), or a name that
file imports by a top-level `from app.models.<module> import NAME`, resolved the same way
in that module. A width name bound more than once among a file's top-level statements
(two assignments, an assignment and an import, an augmented assignment, or a binding by
unpacking) fails the guard, since which binding Python keeps is not the reader's to guess.

Limits: the tables are the enumeration, written by hand from a sweep of every service
(issue #1822 lists it); a new derived write is seen only when an entry is added. A
column whose type is not a literal `String(n)` in that shape is reported as unreadable,
never passed. A template's placeholders must each be a bare name listed in its entry, or
`name or '<text>'` (counted as the wider of the name's width and the text's length).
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
_FORK = "services/cabling/app/models/fork.py"
FORK_CONNECTION_PORT_A: Column = (_FORK, "ForkConnection", "port_a")
FORK_CONNECTION_PORT_B: Column = (_FORK, "ForkConnection", "port_b")
ROUTE_DESTINATION: Column = (_FORK, "ForkL3Route", "destination")
ROUTE_NEXT_HOP: Column = (_FORK, "ForkL3Route", "next_hop")
ROUTE_INTERFACE: Column = (_FORK, "ForkL3Route", "interface")
ROUTE_VIRTUAL_ROUTER: Column = (_FORK, "ForkL3Route", "virtual_router")
HEALTH_STATUS: Column = (
    "services/execution/app/models/device_health_status.py",
    "DeviceHealthStatus",
    "last_status",
)
# The widest text of a PostgreSQL `integer` (execution's consecutive failure count).
INTEGER_TEXT_WIDTH = len(str(-(2**31)))

# Every port name the wiring passes write to a ledger or a run: the fork's connections
# (execution reads them from cabling's internal fork GET and from the wiring events'
# built and released wires), copied from cabling's connections over inventory's ports.
# The L1 and L2 passes and their retries read the same wires, or the ledger rows
# written from them.
_PORT_SOURCES = (
    FORK_CONNECTION_PORT_A,
    FORK_CONNECTION_PORT_B,
    CONNECTION_PORT_A,
    CONNECTION_PORT_B,
    PORT_NAME,
)
_L1 = "services/execution/app/models/l1_connection_assignment.py"
_L2 = "services/execution/app/models/l2_port_assignment.py"
_RUN = "services/execution/app/models/execution_run.py"

COPIED: dict[Column, tuple[Column, ...]] = {
    (_L1, "L1ConnectionAssignment", "port_a"): _PORT_SOURCES,
    (_L1, "L1ConnectionAssignment", "port_b"): _PORT_SOURCES,
    (_L2, "L2PortAssignment", "port"): _PORT_SOURCES,
    # An L3 route's run records the route's destination in `port_a`
    # (`_route_run_identity` in execution's consumer); its `port_b` is in TEMPLATED.
    (_RUN, "ExecutionRun", "port_a"): (*_PORT_SOURCES, ROUTE_DESTINATION),
    (_RUN, "ExecutionRun", "port_b"): _PORT_SOURCES,
}

_EVENT_ROUTER = "services/notifications/app/services/event_router.py"
_NOTIFICATION = "services/notifications/app/models/notification.py"
_EXEC_CONSUMER = "services/execution/app/services/nats_consumer.py"

# destination to (renderer file, function, placeholder widths): every f-string that is
# the second element of a tuple the function returns (a health message's body, a route
# run's `port_b`).
TEMPLATED: dict[Column, tuple[str, str, dict[str, Column | int]]] = {
    (_NOTIFICATION, "Notification", "body"): (
        _EVENT_ROUTER,
        "_render_health_transition",
        {"name": DEVICE_NAME, "new_status": HEALTH_STATUS, "fails": INTEGER_TEXT_WIDTH},
    ),
    (_RUN, "ExecutionRun", "port_b"): (
        _EXEC_CONSUMER,
        "_route_run_identity",
        {
            "interface": ROUTE_INTERFACE,
            "next_hop": ROUTE_NEXT_HOP,
            "virtual_router": ROUTE_VIRTUAL_ROUTER,
        },
    ),
}

# destination to (test file, test name) that pins the cut.
CUT_TO_FIT: dict[Column, tuple[str, str]] = {
    (_NOTIFICATION, "Notification", "title"): (
        "services/notifications/tests/test_event_router_health.py",
        "test_every_device_name_length_gives_a_title_within_the_column",
    ),
    # A reservation's purpose (up to 2000 characters) in a notification's body (#2153).
    (_NOTIFICATION, "Notification", "body"): (
        "services/notifications/tests/test_reservation_purpose_in_text.py",
        "test_the_longest_purpose_leaves_a_body_its_column_holds",
    ),
}


def _module(path: str) -> ast.Module:
    return ast.parse((REPO_ROOT / path).read_text(), filename=path)


def _binds(stmt: ast.stmt, name: str) -> bool:
    """Whether the top-level statement `stmt` binds `name` (an assignment of any form,
    an annotated assignment with a value, an augmented assignment, or an import)."""
    if isinstance(stmt, ast.Assign):
        return any(
            isinstance(n, ast.Name) and n.id == name for t in stmt.targets for n in ast.walk(t)
        )
    if isinstance(stmt, ast.AnnAssign | ast.AugAssign):
        is_binding = stmt.value is not None or isinstance(stmt, ast.AugAssign)
        return is_binding and isinstance(stmt.target, ast.Name) and stmt.target.id == name
    if isinstance(stmt, ast.Import | ast.ImportFrom):
        return any((alias.asname or alias.name.split(".")[0]) == name for alias in stmt.names)
    return False


def _resolve_int(path: str, node: ast.expr) -> int:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if not isinstance(node, ast.Name):
        raise AssertionError(f"{path}: width {ast.unparse(node)!r} is not a literal or a name")
    bindings = [stmt for stmt in _module(path).body if _binds(stmt, node.id)]
    if not bindings:
        raise AssertionError(f"{path}: width name {node.id!r} is not defined there")
    if len(bindings) > 1:
        lines = ", ".join(str(stmt.lineno) for stmt in bindings)
        raise AssertionError(
            f"{path}: width name {node.id!r} is bound more than once at module level "
            f"(lines {lines}); bind it once"
        )
    [stmt] = bindings
    if isinstance(stmt, ast.Assign) and [type(t) for t in stmt.targets] == [ast.Name]:
        return _resolve_int(path, stmt.value)
    if isinstance(stmt, ast.AnnAssign):
        return _resolve_int(path, stmt.value)
    if isinstance(stmt, ast.ImportFrom) and (stmt.module or "").startswith("app.models."):
        alias = next(a for a in stmt.names if (a.asname or a.name) == node.id)
        service_root = path.split("/app/", 1)[0]
        other = f"{service_root}/{stmt.module.replace('.', '/')}.py"
        return _resolve_int(other, ast.Name(id=alias.name))
    raise AssertionError(
        f"{path}: width name {node.id!r} is bound by {ast.unparse(stmt)!r}, "
        "not by `NAME = <int>`, `NAME: int = <int>`, or an app.models import"
    )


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
        assert isinstance(part, ast.FormattedValue), f"{ast.unparse(part)!r} is not text"
        value, fallback = part.value, 0
        # `name or '<text>'`: the name's value, or the text when the value is empty.
        if (
            isinstance(value, ast.BoolOp)
            and isinstance(value.op, ast.Or)
            and len(value.values) == 2
            and isinstance(value.values[1], ast.Constant)
            and isinstance(value.values[1].value, str)
        ):
            value, fallback = value.values[0], len(value.values[1].value)
        assert isinstance(value, ast.Name) and part.format_spec is None and part.conversion == -1, (
            f"placeholder {ast.unparse(part)!r} is not a bare name or `name or '<text>'`"
        )
        width = widths.get(value.id)
        assert width is not None, f"placeholder {value.id!r} has no width in the entry"
        total += max(width if isinstance(width, int) else column_width(width), fallback)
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


_MODEL_HEAD = "from sqlalchemy import String\n"


def _model_file(tmp_path, body: str, columns: str) -> str:
    """A model file under `tmp_path/<svc>/app/models/` with `body` at module level and a
    class `M` holding `columns`; returns its absolute path (the reader takes one)."""
    models = tmp_path / "svc" / "app" / "models"
    models.mkdir(parents=True, exist_ok=True)
    path = models / "m.py"
    path.write_text(_MODEL_HEAD + body + "\n\nclass M:\n" + columns)
    return str(path)


def test_the_width_reader_takes_an_annotated_constant(tmp_path):
    path = _model_file(
        tmp_path,
        "WIDTH: int = 255\nDECLARED: int\nDECLARED = 64",
        "    a: Mapped[str] = mapped_column(String(WIDTH))\n"
        "    b: Mapped[str] = mapped_column(String(DECLARED))\n",
    )
    assert column_width((path, "M", "a")) == 255
    # An annotation without a value binds nothing: the one assignment is the width.
    assert column_width((path, "M", "b")) == 64


@pytest.mark.parametrize(
    "body",
    [
        "WIDTH = 128\nWIDTH = 255",
        "WIDTH: int = 128\nWIDTH = 255",
        "WIDTH = 255\nWIDTH += 1",
        "from app.models.other import WIDTH\nWIDTH = 255",
        "WIDTH = 255\nWIDTH, OTHER = 1, 2",
    ],
    ids=["assign-twice", "annotated-then-assigned", "augmented", "import-and-assign", "unpack"],
)
def test_the_width_reader_refuses_a_width_name_bound_twice(tmp_path, body):
    path = _model_file(tmp_path, body, "    a: Mapped[str] = mapped_column(String(WIDTH))\n")
    with pytest.raises(AssertionError, match="bound more than once at module level"):
        column_width((path, "M", "a"))


def test_the_width_reader_refuses_a_binding_it_cannot_read(tmp_path):
    path = _model_file(
        tmp_path, "WIDTH, OTHER = 255, 1", "    a: Mapped[str] = mapped_column(String(WIDTH))\n"
    )
    with pytest.raises(AssertionError, match="is bound by"):
        column_width((path, "M", "a"))


def _fstring(source: str) -> ast.JoinedStr:
    # The outermost f-string (a format spec is an f-string of its own).
    return next(n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.JoinedStr))


def test_the_template_reader_counts_fixed_text_and_placeholders():
    template = _fstring('f"{name} is {fails}!"')
    assert widest_template(template, {"name": DEVICE_NAME, "fails": 3}) == 255 + 4 + 3 + 1
    with pytest.raises(AssertionError, match="has no width"):
        widest_template(template, {"name": DEVICE_NAME})
    # `name or '<text>'` counts the wider of the name's width and the text.
    assert widest_template(_fstring("f\"{a or ''}|{b or 'none'}\""), {"a": 7, "b": 2}) == 7 + 1 + 4
    for shape in ('f"{a!r}"', 'f"{a:>300}"', 'f"{a or b}"', 'f"{a.b}"'):
        with pytest.raises(AssertionError, match="is not a bare name"):
            widest_template(_fstring(shape), {"a": 7, "b": 2})
