"""Static pin: an AI commit's topology name is bounded as cabling bounds it.

Cabling holds a topology name to `NAME_MAX_LENGTH` (services/cabling/app/schemas/_types.py).
Two other files keep a copy of that number as `TOPOLOGY_NAME_MAX_LENGTH`:
services/ai-orchestrator/app/schemas/generate.py, which bounds
`CommitRequest.topology_name` with it (rule AI-COMMIT-2), and
frontend/src/components/topology-editor/AICommitDialog.tsx, which cuts the default name
and limits the input with it (rule AI-UI-6). A copy above cabling's number lets through
a name that cabling then refuses with 422; a copy below it refuses a name cabling takes.

Limit: this compares the constants. That each one is applied is for the service and
component tests those rules name.

No service package is imported (every service names its package `app`); the Python
constants are read with `ast` and the TypeScript constant with a regular expression, as
in tests/unit/test_dynamic_request_cap_parity.py.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CABLING_PATH = REPO_ROOT / "services/cabling/app/schemas/_types.py"
COMMIT_PATH = REPO_ROOT / "services/ai-orchestrator/app/schemas/generate.py"
DIALOG_PATH = REPO_ROOT / "frontend/src/components/topology-editor/AICommitDialog.tsx"


def _python_constant(path: Path, name: str) -> int:
    for stmt in ast.parse(path.read_text()).body:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in stmt.targets
        ):
            return ast.literal_eval(stmt.value)
    raise AssertionError(f"{name} not found in {path}")


def _dialog_constant() -> int:
    pattern = r"^export const TOPOLOGY_NAME_MAX_LENGTH = (\d+);$"
    match = re.search(pattern, DIALOG_PATH.read_text(), re.M)
    assert match, f"TOPOLOGY_NAME_MAX_LENGTH not found in {DIALOG_PATH}"
    return int(match.group(1))


def test_ai_commit_route_holds_a_topology_name_to_cablings_bound():
    assert _python_constant(COMMIT_PATH, "TOPOLOGY_NAME_MAX_LENGTH") == _python_constant(
        CABLING_PATH, "NAME_MAX_LENGTH"
    )


def test_ai_commit_dialog_holds_a_topology_name_to_cablings_bound():
    assert _dialog_constant() == _python_constant(CABLING_PATH, "NAME_MAX_LENGTH")
