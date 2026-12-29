"""The number of a reservation's device set (RES-FORK-28): what raises it."""

import ast
import uuid
from pathlib import Path

import pytest
from app.models.reservation import Reservation

A, B, C, D = (uuid.uuid4() for _ in range(4))


# --- what raises it ---


@pytest.mark.parametrize(
    ("devices", "raised"),
    [
        pytest.param([A, B], 0, id="the_same"),
        pytest.param([B, A, A], 0, id="the_same_named_again"),
        pytest.param([A, B, C], 1, id="one_joins"),
        pytest.param([A, B, C, D], 1, id="two_join"),
        pytest.param([A], 1, id="one_leaves"),
        pytest.param([A, C], 2, id="one_joins_and_one_leaves"),
        pytest.param([C, D], 2, id="all_change"),
    ],
)
def test_a_change_of_the_set_raises_its_number(devices, raised):
    row = Reservation()
    row.add_devices([A, B], {})
    assert row.device_set_number == 1
    row.replace_devices(devices, {}, name_kept=True)
    assert row.device_set_number == 1 + raised
    assert {m.device_id for m in row.devices} == set(devices)


@pytest.mark.parametrize(("devices", "number"), [([A], 4), ([A, C, C], 5), ([], 4)])
def test_devices_that_join_raise_the_number_once(devices, number):
    row = Reservation(device_set_number=4)
    row.device_ids = [A]
    row.add_devices(devices, {})
    assert row.device_set_number == number


MEMBERSHIP_WRITES = (
    "ReservationDevice(",
    "insert(ReservationDevice",
    "delete(ReservationDevice",
    "self.devices.append(",
    "self.devices.remove(",
)


def _functions_that_write(tree: ast.Module) -> set[str]:
    return {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and ast.unparse(node).startswith(MEMBERSHIP_WRITES)
    }


def _assigns_the_set(node: ast.AST) -> bool:
    """`<something>.device_ids = ...` or `.devices = ...`, but not an exception's own."""
    return isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Attribute)
        and target.attr in ("device_ids", "devices")
        and ast.unparse(target.value) != "self"
        for target in node.targets
    )


def test_only_the_two_writers_of_the_set_write_a_membership():
    """A third writer would change the set and leave its number."""
    writers, assignments = set(), []
    for path in sorted((Path(__file__).resolve().parents[1] / "app").rglob("*.py")):
        tree = ast.parse(path.read_text())
        writers |= {(path.name, name) for name in _functions_that_write(tree)}
        assignments += [(path.name, n.lineno) for n in ast.walk(tree) if _assigns_the_set(n)]
    assert writers == {("reservation.py", "add_devices"), ("reservation.py", "replace_devices")}
    assert assignments == []
