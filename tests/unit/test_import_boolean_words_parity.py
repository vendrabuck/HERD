"""Static pin: a plan from a table reads yes and no by the words inventory's import reads.

ai-orchestrator holds its own copy of the two sets of words (AI-TABLE-9), in
services/ai-orchestrator/app/services/device_plan_shapes.py; they must stay equal to those of
services/inventory/app/services/bulk_service.py, where the import reads its `exclusive`
column by them.

No import of either service (every service names its package `app`): each module is read with
`ast`, and each name's one top-level `<NAME> = frozenset({<literals>})` assignment is taken.
Words built in another way are not found and fail the test rather than passing it. How the
two services use the words (in any case, spaces at the ends removed) is not compared here.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INVENTORY = REPO_ROOT / "services/inventory/app/services/bulk_service.py"
ORCHESTRATOR = REPO_ROOT / "services/ai-orchestrator/app/services/device_plan_shapes.py"


def _words(path: Path, names: tuple[str, str]) -> list[set[str]]:
    found = {
        target.id: ast.literal_eval(stmt.value.args[0])
        for stmt in ast.parse(path.read_text()).body
        if isinstance(stmt, ast.Assign)
        and isinstance(stmt.value, ast.Call)
        and ast.unparse(stmt.value.func) == "frozenset"
        for target in stmt.targets
        if isinstance(target, ast.Name) and target.id in names
    }
    return [found[name] for name in names]


def test_both_services_read_the_same_words():
    words = _words(INVENTORY, ("_TRUE_WORDS", "_FALSE_WORDS"))
    assert all(words)
    assert _words(ORCHESTRATOR, ("TRUE_WORDS", "FALSE_WORDS")) == words
