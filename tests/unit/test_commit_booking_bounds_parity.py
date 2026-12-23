"""Static pin: an AI commit is held to the size bounds of the reservation it books (#2041).

ai-orchestrator's commit builds the reservation create from its own request, after it has
written a topology. A bound that only reservations checks is learned too late: the topology
is written, then deleted. So each field the commit forwards that `ReservationCreate`
(services/reservations/app/schemas/reservation.py) bounds with `max_length` is bounded by
`CommitRequest` (services/ai-orchestrator/app/schemas/generate.py) as well (rule
AI-COMMIT-2): the device count by the same number, since a lower one would refuse a commit
that can be booked, and the purpose by a number no higher.

The bounded fields are read from the schema and the forwarded ones from the body
`_create_reservation` posts (its dict literal and each `body[<key>] = ...`), so a new
`max_length` on a forwarded field, or a newly forwarded bounded field, fails here until it
is paired below.

Limits: only `max_length` written in the field's own `Field(...)` call is read, as a number
or as a constant of the same file. A bound of another kind (`min_length`, an annotated
type, a validator, the window checks) is not seen, and neither is a key `body` gets another
way (`body.update(...)`, a helper). That a bound is applied is for the tests AI-COMMIT-2
names.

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

# The commit's field for each bounded field of the reservation create it fills.
COMMIT_FIELD = {"device_ids": "devices", "purpose": "purpose"}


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
