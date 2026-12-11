"""The time bounds of the dynamic-instance hold read, across inventory and execution
(issues #2004 and #2005; DYN-HOLD-2 in docs/specs/dynamic-resources.md).

An admin write holds its template's or hypervisor's row for at most its ask of
execution plus two lock waits; execution's hold read waits for that row on inventory's
side for longer than that, and execution's client waits for inventory's answer longer
than inventory waits for the lock, all inside execution's total internal-read deadline.
So a hold read that meets a write waits it out and is answered, and a lock wait that
somehow outlasts its bound is answered 503 by inventory rather than cut off by the
client. The constants live in two services that cannot import each other, so this reads
each module's literal assignments (AST, no import).

Limit: only a module-level `NAME = <number literal>` is read; a constant computed from
others, or moved to settings, fails this test with a missing name, by design.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INVENTORY = ROOT / "services/inventory/app/services/live_ledger.py"
EXECUTION = ROOT / "services/execution/app/services/wiring/upstream.py"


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


def test_a_hold_read_outwaits_a_write_and_the_client_outwaits_the_lock():
    inventory = _constants(INVENTORY)
    execution = _constants(EXECUTION)
    held_ms = (
        inventory["LIVE_ROWS_ASK_TIMEOUT_SECONDS"] * 1000 + 2 * inventory["ADMIN_LOCK_TIMEOUT_MS"]
    )
    assert held_ms < inventory["RECIPE_HOLD_LOCK_TIMEOUT_MS"]
    assert (
        inventory["RECIPE_HOLD_LOCK_TIMEOUT_MS"]
        < execution["RECIPE_HOLD_READ_TIMEOUT_SECONDS"] * 1000
    )
    assert (
        execution["RECIPE_HOLD_READ_TIMEOUT_SECONDS"] < execution["INTERNAL_READ_DEADLINE_SECONDS"]
    )
