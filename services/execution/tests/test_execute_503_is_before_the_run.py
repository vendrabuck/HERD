"""A 503 of `POST /execute` says that nothing was run (CFG-EXEC-5): the AI commit reports a
push answered with one as failed, and one answered with any other 5xx as not known
(AI-COMMIT-23 in docs/specs/ai-features.md).

Two scans. In every module of the service, the functions that write a 503 are the ones
named here, so a new one fails until its place is judged; a 503 is the number or its name
in `status` or `HTTPStatus`, anywhere but in a comparison. And in the three modules a push
goes through, no function used from the write of the run on, directly or through other
functions of these modules, is one of the named ones; nor is one used by the configure
lease, which ends after the run.

Not seen: a status that is not written out (one relayed from another service's answer), a
503 made outside the service's own code (`herd_common`, a library, a proxy), a named
function used after the run by way of a fourth module, and one used on an earlier line that
runs again after the run, as in a loop.
"""

import ast
from pathlib import Path

import pytest
from app.routers import executions
from app.services import configure_lease, execution_service

BEFORE_THE_RUN = {
    "_assert_execute_reservation",
    "_assert_ports_unprotected",
    "_fetch_inventory_internal",
}
# Of the other routes: a run retry's, the two wiring retries', and the run and health reads'.
OTHER_ROUTES = {
    "_recover_masked_kwargs",
    "internal_wiring_retry",
    "redrive_pinned_release_rows",
    "resolve_caller_visibility",
}

FUNCTIONS = {
    node.name: node
    for module in (executions, execution_service, configure_lease)
    for node in ast.walk(ast.parse(Path(module.__file__).read_text()))
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
}


def _name(node: ast.AST) -> str | None:
    """The last part of a name or an attribute, None for any other node."""
    return getattr(node, "attr", None) or getattr(node, "id", None)


def _writes_503(node: ast.AST) -> bool:
    if isinstance(node, ast.Compare):
        return False
    if isinstance(node, ast.Constant) and node.value == 503:
        return True
    if _name(node) in ("HTTP_503_SERVICE_UNAVAILABLE", "SERVICE_UNAVAILABLE"):
        return True
    return any(_writes_503(child) for child in ast.iter_child_nodes(node))


def _writers_of_503(source: str) -> set[str]:
    """The top-level functions and classes that write one, and any other statement that does."""
    return {
        getattr(statement, "name", None) or ast.unparse(statement)
        for statement in ast.parse(source).body
        if _writes_503(statement)
    }


def _used(function: str, first: str | None = None) -> set[str]:
    """The functions of the three modules `function` names, called or passed on; with
    `first`, from the line of its one use of `first` on."""
    names = [
        (node.lineno, _name(node))
        for node in ast.walk(FUNCTIONS[function])
        if _name(node) in FUNCTIONS
    ]
    start = 0
    if first is not None:
        [start] = [line for line, name in names if name == first]
    return {name for line, name in names if line >= start}


def _reached(names: set[str]) -> set[str]:
    """`names` and every function of the three modules they use, however far down."""
    reached: set[str] = set()
    waiting = set(names)
    while waiting:
        reached |= waiting
        waiting = {used for name in waiting for used in _used(name)} - reached
    return reached


def test_the_functions_of_the_service_that_write_a_503_are_the_ones_named_here():
    app = Path(executions.__file__).parents[1]
    found = {name for file in app.rglob("*.py") for name in _writers_of_503(file.read_text())}
    assert found == BEFORE_THE_RUN | OTHER_ROUTES


def test_each_503_of_a_push_comes_before_the_run_is_written():
    raising = BEFORE_THE_RUN | OTHER_ROUTES
    # The route once it has called what runs the action, that function from the write of the
    # run on, and the lease it holds around both.
    after = _reached(
        _used("manual_execute", "run_driver_action") - {"run_driver_action"}
        | _used("run_driver_action", "create_execution_run")
        | {"device_lease"}
    )
    assert {"create_execution_run", "_drive_run", "store_run_result", "_release"} <= after
    assert after & raising == set()
    # The scan does reach what a push refuses with, from the route.
    assert _reached({"manual_execute"}) & raising == BEFORE_THE_RUN


@pytest.mark.parametrize(
    "statement",
    [
        "raise HTTPException(503, 'x')",
        "raise fastapi.HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)",
        "raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE)",
        "return JSONResponse({}, status_code=503)",
        "answer.status_code = 503",
        "raise HTTPException(503 if late == 1 else 409)",
    ],
)
def test_a_503_is_seen_however_it_is_written(statement):
    assert _writers_of_503(f"async def f():\n    {statement}\n") == {"f"}
    assert _writers_of_503("NOT_NOW = 503\n") == {"NOT_NOW = 503"}


@pytest.mark.parametrize(
    "statement",
    ["raise HTTPException(409)", "return answer.status_code == 503", "'''Answers 503.'''"],
)
def test_what_answers_no_503_is_left_alone(statement):
    assert _writers_of_503(f"async def f():\n    {statement}\n") == set()
