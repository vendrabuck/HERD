"""Static pin: the frontend's "already cancelled" refusal text is the cancel route's (issue #1812).

`cancel_apply_job` in services/inventory/app/routers/apply_jobs.py refuses a job that
is not `pending` with 409 `f"Job is {status!r}, not cancellable"` (CFG-JOB-10), at two
places: before its compare-and-swap, and after a swap that changed nothing
(CFG-STATE-4). frontend/src/api/deviceConfigJobs.ts reads that 409 for a job already
`cancelled` as done (`isAlreadyCancelled`, CFG-UI-5, CFG-UI-6), by comparing the detail
with `ALREADY_CANCELLED_DETAIL` word for word. A drift either way turns that answer
back into a refusal the user sees as a failure after a cancel that committed.

No import of the inventory package (every service names its package `app`): the route
is read with `ast` and each 409 detail rendered for the status `cancelled` the way
Python formats it; the backend's own wording test and the TypeScript constant are read
as text, the same static posture as tests/unit/test_dynamic_request_cap_parity.py. It
reads every `HTTPException(status_code=409, detail=...)` in `cancel_apply_job` whose
detail is an f-string; a 409 built some other way (a variable, a helper) is not seen,
and the count check below then fails rather than passing on fewer sites.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ROUTE_PATH = REPO_ROOT / "services/inventory/app/routers/apply_jobs.py"
WORDING_TEST_PATH = REPO_ROOT / "services/inventory/tests/test_refusal_wording.py"
WORDING_TEST = "test_cancel_of_a_job_that_is_not_pending_answers_409_naming_its_status"
FRONTEND_PATH = REPO_ROOT / "frontend/src/api/deviceConfigJobs.ts"

# The route refuses a job that is not pending before its swap and after a swap that lost.
ROUTE_409_SITES = 2


def _function(tree: ast.Module, name: str) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} not found")


def _render(detail: ast.JoinedStr, status: str) -> str:
    """The f-string's text with every interpolated value replaced by `status`."""
    parts = []
    for value in detail.values:
        if isinstance(value, ast.Constant):
            parts.append(value.value)
            continue
        assert isinstance(value, ast.FormattedValue), ast.dump(value)
        assert value.format_spec is None, ast.dump(value)
        if value.conversion == ord("r"):
            parts.append(repr(status))
        elif value.conversion in (-1, ord("s")):
            parts.append(str(status))
        else:
            raise AssertionError(f"unexpected conversion in {ast.dump(value)}")
    return "".join(parts)


def _route_409_details(status: str) -> list[str]:
    func = _function(ast.parse(ROUTE_PATH.read_text()), "cancel_apply_job")
    details = []
    for node in ast.walk(func):
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "HTTPException"):
            continue
        kwargs = {kw.arg: kw.value for kw in node.keywords}
        code = kwargs.get("status_code")
        if not (isinstance(code, ast.Constant) and code.value == 409):
            continue
        detail = kwargs.get("detail")
        assert isinstance(detail, ast.JoinedStr), (
            f"a 409 in cancel_apply_job has a detail this pin cannot read: {ast.dump(detail)}"
        )
        details.append(_render(detail, status))
    return details


def _wording_test_cancelled_detail() -> str:
    func = _function(ast.parse(WORDING_TEST_PATH.read_text()), WORDING_TEST)
    found = [
        node.value
        for node in ast.walk(func)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.endswith("not cancellable")
    ]
    assert len(found) == 1, f"{WORDING_TEST} pins {found!r}"
    return found[0]


def _frontend_detail() -> str:
    match = re.search(
        r'^export const ALREADY_CANCELLED_DETAIL = "([^"\\]*)";$', FRONTEND_PATH.read_text(), re.M
    )
    assert match, f"ALREADY_CANCELLED_DETAIL not found in {FRONTEND_PATH}"
    return match.group(1)


def test_the_route_refuses_a_job_that_is_not_pending_at_both_sites():
    assert len(_route_409_details("cancelled")) == ROUTE_409_SITES


def test_the_frontend_reads_the_routes_409_for_a_cancelled_job_word_for_word():
    frontend = _frontend_detail()
    for rendered in _route_409_details("cancelled"):
        assert rendered == frontend, (
            f"{ROUTE_PATH.name} cancel_apply_job answers {rendered!r} for a cancelled job, "
            f"but {FRONTEND_PATH.name} ALREADY_CANCELLED_DETAIL is {frontend!r}"
        )


def test_the_backends_wording_test_pins_the_same_text():
    assert _wording_test_cancelled_detail() == _frontend_detail()


def test_the_text_differs_for_every_other_status():
    """Only `cancelled` reads as done: no other status renders the same text."""
    frontend = _frontend_detail()
    for status in ("pending", "running", "success", "failed", "skipped"):
        for rendered in _route_409_details(status):
            assert rendered != frontend, status
