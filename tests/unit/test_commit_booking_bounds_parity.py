"""Static pin: an AI commit makes every check of the booking the request alone can fail.

ai-orchestrator's commit builds the reservation create from its own request, after it has
written a topology. A check that only reservations makes is learned too late: the topology
is written, then deleted (issues #2041, #2223; rule AI-COMMIT-2). So for the fields the
commit forwards:

- a `max_length` of `ReservationCreate` (services/reservations/app/schemas/reservation.py)
  is held by `CommitRequest` (services/ai-orchestrator/app/schemas/generate.py) as well:
  the device count by the same number, since a lower one would refuse a commit that can be
  booked, and the purpose by a number no higher;
- the type of each forwarded field is `FORWARDED_TYPES`' and the type of a device id is the
  one `BOOKED_DEVICE_ID` checks;
- the validators of `ReservationCreate` are `BOOKING_VALIDATORS`' and hold as many `raise`
  statements, with what they call in their own module, as it says;
- the functions of `herd_common.reservation_window` those validators reach are the ones
  `booking_window` calls, each with the same settings.

The forwarded fields are read from the body `_create_reservation` posts (its dict literal
and each `body[<key>] = ...`). So a new bound, a new validator, a new refusal in one there
is, a new shared window check, another setting, or a newly forwarded field fails here until
the commit makes the check and the table names it, within the limits below.

Limits. `max_length` is read only from the field's own `Field(...)` call, as a number or as
a constant of the same file; another constraint there (`min_length`, `gt`) is not seen, and
neither is a key `body` gets another way (`body.update(...)`, a helper). A refusal is
counted, not read: a condition changed in place, one `raise` replaced by another, an
`assert`, and a check made in the route or the service behind the schema are not seen.
Only validators written in `ReservationCreate`'s own body are read, with the module-level
functions of the same file they call by name. So these are not seen either: a validator
inherited from a base class; a refusal inside a function imported from another module, other
than a new call to one of `herd_common.reservation_window`; and a refusal inside a method of
another class.
Settings are compared by name; that both services fill them from one variable is
docker-compose.yml's. That a check is applied, before any call, is for the tests
AI-COMMIT-2 names.

No service package is imported (every service names its package `app`); the files are read
with `ast`, as in tests/unit/test_topology_name_bound_parity.py.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RESERVATION_PATH = REPO_ROOT / "services/reservations/app/schemas/reservation.py"
COMMIT_PATH = REPO_ROOT / "services/ai-orchestrator/app/schemas/generate.py"
COMMITTER_PATH = REPO_ROOT / "services/ai-orchestrator/app/services/committer.py"
WINDOW_PATH = REPO_ROOT / "services/ai-orchestrator/app/services/booking_window.py"

# The commit's field for each bounded field of the reservation create it fills.
COMMIT_FIELD = {"device_ids": "devices", "purpose": "purpose"}

# The type `ReservationCreate` gives each field the commit forwards. A type refuses text by
# itself (a UUID, a NUL in a ColumnText), so another one here means another check to make.
FORWARDED_TYPES = {
    "device_ids": "list[uuid.UUID]",  # CommitDevice.device_id, through BOOKED_DEVICE_ID
    "topology_id": "uuid.UUID | None",  # cabling's answer, not the request's
    "purpose": "ColumnText | None",  # CommitRequest.purpose has the same type
    "start_time": "datetime",  # CommitRequest has the same type
    "end_time": "datetime",
}

# Each validator of `ReservationCreate`: how many `raise` statements it reaches in its own
# module, and where the commit makes the same check.
BOOKING_VALIDATORS = {
    "dedupe_device_ids": 0,  # refuses nothing
    "as_utc_instant": 1,  # booking_window, through window_instant
    "end_after_start": 1,  # CommitRequest.end_after_start and booking_window
    "require_device_or_dynamic": 1,  # CommitRequest.devices_not_empty
    "revision_is_of_a_topology": 1,  # the commit names no topology_revision
    "validate_window": 0,  # booking_window, through the shared checks
}


def _max_lengths(path: Path, class_name: str) -> dict[str, int]:
    """Each field of `class_name` with a `max_length` in its `Field(...)`, and the number."""
    body = ast.parse(path.read_text()).body
    constants = {
        target.id: stmt.value
        for stmt in body
        if isinstance(stmt, ast.Assign)
        for target in stmt.targets
        if isinstance(target, ast.Name)
    }
    [schema] = [n for n in body if isinstance(n, ast.ClassDef) and n.name == class_name]
    found = {}
    for stmt in schema.body:
        if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.value, ast.Call)):
            continue
        for keyword in stmt.value.keywords:
            if keyword.arg == "max_length":
                value = keyword.value
                if isinstance(value, ast.Name):
                    value = constants[value.id]
                found[stmt.target.id] = ast.literal_eval(value)
    return found


def _forwarded_fields() -> set[str]:
    """The keys of the `body` dict `_create_reservation` posts to reservations."""
    keys = []
    for node in ast.walk(ast.parse(COMMITTER_PATH.read_text())):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_create_reservation":
            for stmt in ast.walk(node):
                for target in stmt.targets if isinstance(stmt, ast.Assign) else []:
                    if ast.unparse(target) == "body" and isinstance(stmt.value, ast.Dict):
                        keys += stmt.value.keys
                    elif isinstance(target, ast.Subscript) and ast.unparse(target.value) == "body":
                        keys.append(target.slice)
    assert keys, f"the body of _create_reservation was not found in {COMMITTER_PATH}"
    return {ast.literal_eval(key) for key in keys}


def _class(path: Path, name: str) -> ast.ClassDef:
    [found] = [
        n
        for n in ast.parse(path.read_text()).body
        if isinstance(n, ast.ClassDef) and n.name == name
    ]
    return found


def _types(path: Path, class_name: str) -> dict[str, str]:
    return {
        stmt.target.id: ast.unparse(stmt.annotation)
        for stmt in _class(path, class_name).body
        if isinstance(stmt, ast.AnnAssign)
    }


def _reached(path: Path, start: ast.FunctionDef) -> list[ast.FunctionDef]:
    """`start` and every module-level function of `path` it calls by name, directly or
    through another."""
    functions = {
        n.name: n for n in ast.parse(path.read_text()).body if isinstance(n, ast.FunctionDef)
    }
    reached, queue = {start.name: start}, [start]
    while queue:
        for node in ast.walk(queue.pop()):
            if isinstance(node, ast.Name) and node.id in functions and node.id not in reached:
                reached[node.id] = functions[node.id]
                queue.append(functions[node.id])
    return list(reached.values())


def _validators() -> dict[str, list[ast.FunctionDef]]:
    """Each validator of `ReservationCreate` with the functions it reaches."""
    return {
        node.name: _reached(RESERVATION_PATH, node)
        for node in _class(RESERVATION_PATH, "ReservationCreate").body
        if isinstance(node, ast.FunctionDef)
    }


def _window_checks(path: Path, functions: list[ast.FunctionDef]) -> dict[str, dict[str, str]]:
    """Each function of `herd_common.reservation_window` that `functions` call, with the
    keyword arguments it is given (the settings)."""
    shared = {
        alias.asname or alias.name
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.ImportFrom) and node.module == "herd_common.reservation_window"
        for alias in node.names
    }
    return {
        node.func.id: {str(k.arg): ast.unparse(k.value) for k in node.keywords}
        for function in functions
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in shared
    }


def test_a_commit_takes_exactly_the_devices_a_reservation_takes():
    booked = _max_lengths(RESERVATION_PATH, "ReservationCreate")["device_ids"]
    assert _max_lengths(COMMIT_PATH, "CommitRequest").get("devices") == booked


def test_every_bounded_field_the_commit_forwards_is_bounded_by_the_commit_too():
    reservation = _max_lengths(RESERVATION_PATH, "ReservationCreate")
    commit = _max_lengths(COMMIT_PATH, "CommitRequest")
    bounded = _forwarded_fields() & set(reservation)
    assert bounded == set(COMMIT_FIELD)
    for field in sorted(bounded):
        own = commit.get(COMMIT_FIELD[field])
        assert own is not None, f"CommitRequest.{COMMIT_FIELD[field]} has no max_length"
        assert own <= reservation[field], (
            f"CommitRequest.{COMMIT_FIELD[field]} takes {own}, "
            f"ReservationCreate.{field} takes {reservation[field]}"
        )


def test_the_types_of_the_forwarded_fields_are_the_ones_the_commit_checks():
    booked = _types(RESERVATION_PATH, "ReservationCreate")
    assert {field: booked[field] for field in _forwarded_fields()} == FORWARDED_TYPES
    commit = _types(COMMIT_PATH, "CommitRequest")
    assert {f: commit[f] for f in ("purpose", "start_time", "end_time")} == {
        f: FORWARDED_TYPES[f] for f in ("purpose", "start_time", "end_time")
    }


def test_a_device_id_is_held_to_the_type_of_a_booked_one():
    booked = _types(RESERVATION_PATH, "ReservationCreate")["device_ids"]
    [checked] = [
        ast.unparse(node.value)
        for node in ast.parse(COMMIT_PATH.read_text()).body
        if isinstance(node, ast.AnnAssign) and ast.unparse(node.target) == "BOOKED_DEVICE_ID"
    ]
    assert f"list[{checked.removeprefix('TypeAdapter(').removesuffix(')')}]" == booked
    assert (
        _types(COMMIT_PATH, "CommitDevice")["device_id"]
        == "Annotated[str, AfterValidator(booked_device_id)]"
    )


def test_every_validator_of_the_booking_is_one_the_commit_answers_for():
    raises = {
        name: sum(isinstance(n, ast.Raise) for f in functions for n in ast.walk(f))
        for name, functions in _validators().items()
    }
    assert raises == BOOKING_VALIDATORS, (
        "ReservationCreate refuses something BOOKING_VALIDATORS does not know: make the same "
        "check in the commit before its first call (AI-COMMIT-2), then update the table"
    )


def test_the_commit_calls_the_window_checks_the_booking_calls_with_the_same_settings():
    booking: dict[str, dict[str, str]] = {}
    for functions in _validators().values():
        booking |= _window_checks(RESERVATION_PATH, functions)
    [window] = [
        n
        for n in ast.parse(WINDOW_PATH.read_text()).body
        if isinstance(n, ast.FunctionDef) and n.name == "booking_window"
    ]
    assert booking, "no window check of the booking was found"
    assert _window_checks(WINDOW_PATH, [window]) == booking


def test_the_commit_judges_the_window_before_it_opens_a_client():
    """`booking_window` is called in `commit_proposal`, above the `httpx.AsyncClient`."""
    [commit] = [
        n
        for n in ast.parse(COMMITTER_PATH.read_text()).body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "commit_proposal"
    ]
    lines = {
        name: [
            n.lineno
            for n in ast.walk(commit)
            if isinstance(n, ast.Call) and ast.unparse(n.func) == name
        ]
        for name in ("booking_window", "httpx.AsyncClient")
    }
    assert len(lines["booking_window"]) == len(lines["httpx.AsyncClient"]) == 1, lines
    assert lines["booking_window"] < lines["httpx.AsyncClient"]
