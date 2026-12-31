"""Static pin: ai-orchestrator reads inventory's words for a failed database as they are.

The device import reports a row its database failed on only by the wording of the row's
`reason` (INV-BULK-28), and such a row may be stored all the same, when the connection was
lost while it was committed, so the device plans read its name again before they call it
refused (AI-PLAN-14). ai-orchestrator
holds its own copy of the three texts, in
services/ai-orchestrator/app/services/device_plan_results.py; they must stay equal to those
of services/inventory/app/services/bulk_service.py.

No import of either service (every service names its package `app`): each module is read
with `ast`, and each name's one top-level `<NAME> = "<literal>"` assignment is taken. A
name built at run time, or assigned inside a function, is not found and fails the test
rather than passing it. A fourth reason of this kind added to inventory is not seen here:
`_row_failure_reason` and `_database_reason` there are the functions that would return it,
and the second test pins the names they do return.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INVENTORY = REPO_ROOT / "services/inventory/app/services/bulk_service.py"
ORCHESTRATOR = REPO_ROOT / "services/ai-orchestrator/app/services/device_plan_results.py"
NAMES = {"DATABASE_REFUSED_REASON", "DATABASE_UNAVAILABLE_REASON", "ROW_UNEXPECTED_REASON"}


def _texts(path: Path) -> dict[str, str]:
    return {
        target.id: ast.literal_eval(stmt.value)
        for stmt in ast.parse(path.read_text()).body
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant)
        for target in stmt.targets
        if isinstance(target, ast.Name) and target.id in NAMES
    }


def test_both_services_hold_the_same_three_texts():
    texts = _texts(INVENTORY)
    assert set(texts) == NAMES
    assert _texts(ORCHESTRATOR) == texts


def test_inventorys_failure_functions_return_no_other_named_reason():
    returned = {
        node.id
        for function in ast.parse(INVENTORY.read_text()).body
        if isinstance(function, ast.FunctionDef)
        and function.name in ("_database_reason", "_row_failure_reason")
        for statement in ast.walk(function)
        if isinstance(statement, ast.Return) and statement.value is not None
        for node in ast.walk(statement.value)
        if isinstance(node, ast.Name) and node.id.endswith("_REASON")
    }
    assert returned == NAMES
