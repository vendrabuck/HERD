"""A 503 of `POST /execute` says that nothing was run (CFG-EXEC-5): the AI commit reports a
push answered with one as failed, and one answered with any other 5xx as not known
(AI-COMMIT-23 in docs/specs/ai-features.md).

A scan of the three modules a call goes through: the functions that raise a 503 are the
ones named here, and each is called before the run is written. A new 503 fails it until its
place is judged. It sees `HTTPException(503, ...)` and `HTTPException(status_code=503, ...)`
with the number written out, and calls by a function's own name; a 503 that comes from
another module, or through a constant or another exception, is not seen.
"""

import ast
from pathlib import Path

from app.routers import executions
from app.services import configure_lease, execution_service

BEFORE_THE_RUN = {
    "_assert_execute_reservation",
    "_assert_ports_unprotected",
    "_fetch_inventory_internal",
}
# Of the other routes: a run retry's and the two wiring retries'.
OTHER_ROUTES = {"_recover_masked_kwargs", "internal_wiring_retry", "redrive_pinned_release_rows"}


def _functions(module) -> dict[str, ast.AST]:
    tree = ast.parse(Path(module.__file__).read_text())
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def _raises_503(function: ast.AST) -> bool:
    return any(
        isinstance(call, ast.Call)
        and ast.unparse(call.func) == "HTTPException"
        and any(
            isinstance(value, ast.Constant) and value.value == 503
            for value in [
                *call.args[:1],
                *(k.value for k in call.keywords if k.arg == "status_code"),
            ]
        )
        for call in ast.walk(function)
    )


def _calls(function: ast.AST, name: str) -> list[int]:
    return [
        call.lineno
        for call in ast.walk(function)
        if isinstance(call, ast.Call) and ast.unparse(call.func).split(".")[-1] == name
    ]


def test_the_503s_of_the_modules_a_push_goes_through_are_the_ones_named_here():
    found = {
        name
        for module in (executions, execution_service, configure_lease)
        for name, function in _functions(module).items()
        if _raises_503(function)
    }
    assert found == BEFORE_THE_RUN | OTHER_ROUTES


def test_each_503_of_a_push_comes_before_the_run_is_written():
    route = _functions(executions)["manual_execute"]
    service = _functions(execution_service)
    [run_starts] = _calls(route, "run_driver_action")
    for name in ("_assert_execute_reservation", "fetch_device", "fetch_template"):
        [called] = _calls(route, name)
        assert called < run_starts
    [row_written] = _calls(service["run_driver_action"], "create_execution_run")
    [ports_checked] = _calls(service["run_driver_action"], "_assert_ports_unprotected")
    assert ports_checked < row_written
    # What runs once the row exists calls none of them.
    for name in ("_drive_run", "_fail_run_unexpected", "store_run_result", "_store_transcript"):
        for refusing in ("_assert_ports_unprotected", "fetch_device", "fetch_template"):
            assert _calls(service[name], refusing) == []
    for function in (route, *service.values()):
        for other in OTHER_ROUTES:
            assert _calls(function, other) == []
