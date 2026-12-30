"""A 503 of `POST /execute` says that nothing was run (CFG-EXEC-5): the AI commit reports a
push answered with one as failed, and one answered with any other 5xx as not known
(AI-COMMIT-23 in docs/specs/ai-features.md).

A scan of the three modules a call goes through: the functions that raise a 503 are the
ones named here, and no function called from the write of the run on, directly or through
other functions of these modules, is one of them. A new 503 fails it until its place is
judged. It sees an `HTTPException` whose status is written out, as the number or as
FastAPI's `HTTP_503_SERVICE_UNAVAILABLE`, and calls by a function's own name; a 503 that
comes from another module, or through a constant of HERD's own or another exception, is not
seen.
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


FUNCTIONS = {
    name: function
    for module in (executions, execution_service, configure_lease)
    for name, function in _functions(module).items()
}


def _is_503(value: ast.expr) -> bool:
    written = ast.unparse(value).split(".")[-1]
    return written in ("503", "HTTP_503_SERVICE_UNAVAILABLE")


def _raises_503(function: ast.AST) -> bool:
    return any(
        isinstance(call, ast.Call)
        and ast.unparse(call.func) == "HTTPException"
        and any(
            _is_503(value)
            for value in [
                *call.args[:1],
                *(k.value for k in call.keywords if k.arg == "status_code"),
            ]
        )
        for call in ast.walk(function)
    )


def _calls(function: ast.AST) -> list[tuple[int, str]]:
    """Each call in it, in the order of the lines: its line and the function's own name."""
    return sorted(
        (call.lineno, ast.unparse(call.func).split(".")[-1])
        for call in ast.walk(function)
        if isinstance(call, ast.Call)
    )


def _reached(names: set[str]) -> set[str]:
    """`names` and every function of the three modules they call, however far down."""
    reached: set[str] = set()
    waiting = names & FUNCTIONS.keys()
    while waiting:
        reached |= waiting
        waiting = {
            called for name in waiting for _line, called in _calls(FUNCTIONS[name])
        } & FUNCTIONS.keys() - reached
    return reached


def _called_from(function: str, first: str) -> set[str]:
    """What `function` calls from its one call of `first` on, that call included."""
    calls = _calls(FUNCTIONS[function])
    [start] = [line for line, called in calls if called == first]
    return {called for line, called in calls if line >= start}


def test_the_503s_of_the_modules_a_push_goes_through_are_the_ones_named_here():
    found = {name for name, function in FUNCTIONS.items() if _raises_503(function)}
    assert found == BEFORE_THE_RUN | OTHER_ROUTES


def test_each_503_of_a_push_comes_before_the_run_is_written():
    raising = BEFORE_THE_RUN | OTHER_ROUTES
    # The route once it has called what runs the action, and that function from the write of
    # the run on.
    after = _reached(
        _called_from("manual_execute", "run_driver_action") - {"run_driver_action"}
        | _called_from("run_driver_action", "create_execution_run")
    )
    assert {"create_execution_run", "_drive_run", "store_run_result"} <= after
    assert after & raising == set()
    # The scan does reach what a push refuses with, from the route.
    assert _reached({"manual_execute"}) & raising == BEFORE_THE_RUN
