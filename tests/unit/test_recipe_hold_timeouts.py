"""The time bounds of the dynamic-instance hold read, across inventory and execution
(issues #2004 and #2005; DYN-HOLD-2 and DYN-HOLD-3 in docs/specs/dynamic-resources.md,
INV-DYN-12 in docs/specs/inventory.md).

Three relations, one test each:

- An admin write holds its template's or hypervisor's row for at most its ask of
  execution (`LIVE_ROWS_ASK_TIMEOUT_SECONDS`) plus two lock waits of
  `ADMIN_LOCK_TIMEOUT_MS` (its UPDATE's foreign key checks), and that sum is below the
  hold read's wait for one lock (`RECIPE_HOLD_LOCK_TIMEOUT_MS`), so a hold read that meets
  a write waits it out and is answered.
- Inventory's hold route (`hold_recipe`) waits for one lock per `with_for_update` call
  in its body, each bounded by the `lock_timeout` it sets once from
  `RECIPE_HOLD_LOCK_TIMEOUT_MS`; that many waits of that bound are below execution's
  per-phase timeout of the read (`RECIPE_HOLD_READ_TIMEOUT_SECONDS`), so a route that
  waits out every lock answers before the client gives up.
- That per-phase timeout is below execution's total internal-read deadline
  (`INTERNAL_READ_DEADLINE_SECONDS`), so the deadline still bounds the whole read.

The constants live in two services that cannot import each other, so this reads each
module's literal assignments and `hold_recipe`'s body by AST, with no import.

Limits: only a module-level `NAME = <number literal>` is read, so a constant computed
from others, or moved to settings, fails with a missing name, by design. The lock count
is the number of `with_for_update` calls written in `hold_recipe` itself: a lock taken
in a helper it calls, a loop that runs one call several times, or a lock taken another
way (raw SQL) is not counted. The "two" lock waits of an admin write are this file's
own figure, not read from the code (they are the foreign key checks of the UPDATE, which
the code does not name). Statement time and connect time are not counted; the margins
between the bounds (3 s, 2 s, 2 s) are what covers them.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INVENTORY = ROOT / "services/inventory/app/services/live_ledger.py"
EXECUTION = ROOT / "services/execution/app/services/wiring/upstream.py"

# The lock waits an admin write may take after it holds its row: the foreign key checks
# of its UPDATE (a driver and a hypervisor), each bounded by ADMIN_LOCK_TIMEOUT_MS.
ADMIN_WRITE_LOCK_WAITS = 2


def _constants(path: Path) -> dict[str, float]:
    values = {}
    for node in ast.parse(path.read_text()).body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, (int, float))
        ):
            values[node.targets[0].id] = node.value.value
    return values


def _function(path: Path, name: str) -> ast.AsyncFunctionDef | ast.FunctionDef:
    [function] = [
        node
        for node in ast.parse(path.read_text()).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    ]
    return function


def _calls(function: ast.AST, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Attribute) and node.func.attr == name)
            or (isinstance(node.func, ast.Name) and node.func.id == name)
        )
    ]


def test_a_write_holds_its_row_for_less_than_the_hold_read_waits_for_one_lock():
    inventory = _constants(INVENTORY)
    held_ms = (
        inventory["LIVE_ROWS_ASK_TIMEOUT_SECONDS"] * 1000
        + ADMIN_WRITE_LOCK_WAITS * inventory["ADMIN_LOCK_TIMEOUT_MS"]
    )
    assert held_ms < inventory["RECIPE_HOLD_LOCK_TIMEOUT_MS"]


def test_the_hold_routes_worst_case_is_below_the_clients_timeout():
    inventory = _constants(INVENTORY)
    execution = _constants(EXECUTION)
    hold = _function(INVENTORY, "hold_recipe")
    # The bound of every lock wait is the one lock_timeout the route sets, from the
    # constant read above.
    [setter] = _calls(hold, "set_lock_timeout")
    assert [getattr(arg, "id", None) for arg in setter.args[1:]] == ["RECIPE_HOLD_LOCK_TIMEOUT_MS"]
    assert setter.keywords == []
    lock_waits = len(_calls(hold, "with_for_update"))
    assert lock_waits >= 1
    worst_ms = lock_waits * inventory["RECIPE_HOLD_LOCK_TIMEOUT_MS"]
    assert worst_ms < execution["RECIPE_HOLD_READ_TIMEOUT_SECONDS"] * 1000


def test_the_clients_timeout_is_below_its_read_deadline():
    execution = _constants(EXECUTION)
    assert (
        execution["RECIPE_HOLD_READ_TIMEOUT_SECONDS"] < execution["INTERNAL_READ_DEADLINE_SECONDS"]
    )
