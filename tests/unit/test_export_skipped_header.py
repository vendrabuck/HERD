"""Static pin: the two exports that leave rows out name their count with one header.

Cabling's topology export (TOPO-BULK-24) and inventory's device export (INV-BULK-29)
each answer the number of rows they left out in a response header, named by a
module-level `EXPORT_SKIPPED_HEADER` in their bulk router
(services/cabling/app/routes/bulk.py and services/inventory/app/routers/bulk.py). A
client reads both the same way, so the two names must stay equal.

No import of either service (every service names its package `app`): each module is
read with `ast` and its one top-level `EXPORT_SKIPPED_HEADER = "<literal>"` assignment
is taken. The scan sees only a plain assignment of a string literal at module level;
a name built at run time, or assigned inside a function, is not found and fails the
test rather than passing it, the same static posture as
tests/unit/test_dynamic_request_cap_parity.py.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ROUTERS = (
    REPO_ROOT / "services/cabling/app/routes/bulk.py",
    REPO_ROOT / "services/inventory/app/routers/bulk.py",
)


def _header(path: Path) -> str:
    found = [
        ast.literal_eval(stmt.value)
        for stmt in ast.parse(path.read_text()).body
        if isinstance(stmt, ast.Assign)
        and [t.id for t in stmt.targets if isinstance(t, ast.Name)] == ["EXPORT_SKIPPED_HEADER"]
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    ]
    assert len(found) == 1, f"one EXPORT_SKIPPED_HEADER string literal expected in {path}"
    return found[0]


def test_both_exports_name_the_skipped_count_x_export_skipped():
    assert [_header(path) for path in ROUTERS] == ["X-Export-Skipped", "X-Export-Skipped"]
