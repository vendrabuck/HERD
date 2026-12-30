"""A 503 of `POST /execute` says that nothing was run (CFG-EXEC-5): the AI commit reports a
push answered with one as failed, and one answered with any other 5xx as not known
(AI-COMMIT-23 in docs/specs/ai-features.md).

Two scans. In every module of the service, the functions that write a 503 are the ones
named here, so a new one fails until its place is judged; a 503 is the number or its name
in `status` or `HTTPStatus`, anywhere but in a comparison. And no function used from the
write of the run on, directly or through other functions of the service, is one of the
named ones; nor is one used by the configure lease, which ends after the run. A use is a
name alone, so a function that only shares a name with one that is used counts too.

Not seen: a status that is not written out (one relayed from another service's answer, or
worked out), a 503 made outside the service's own code (`herd_common`, a library, a proxy),
a 503 or a named function under another name (an import `as`, a value set outside a
function, `getattr`), and a use on an earlier line that runs after the run, as in a loop, a
lambda, or the end of another context manager.
"""

import ast
from pathlib import Path

import pytest
from app.routers import executions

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

SOURCES = [file.read_text() for file in Path(executions.__file__).parents[1].rglob("*.py")]
FUNCTIONS: dict[str, list[ast.AST]] = {}
for _node in (node for source in SOURCES for node in ast.walk(ast.parse(source))):
    if isinstance(_node, ast.FunctionDef | ast.AsyncFunctionDef):
        FUNCTIONS.setdefault(_node.name, []).append(_node)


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
    """The functions of the service `function` names, called or passed on; with `first`,
    from the line of its one use of `first` on."""
    names = [
        (node.lineno, _name(node))
        for definition in FUNCTIONS[function]
        for node in ast.walk(definition)
        if _name(node) in FUNCTIONS
    ]
    start = 0
    if first is not None:
        [start] = [line for line, name in names if name == first]
    return {name for line, name in names if line >= start}


def _reached(names: set[str]) -> set[str]:
    """`names` and every function of the service they use, however far down."""
    reached: set[str] = set()
    waiting = set(names)
    while waiting:
        reached |= waiting
        waiting = {used for name in waiting for used in _used(name)} - reached
    return reached


def test_the_functions_of_the_service_that_write_a_503_are_the_ones_named_here():
    found = {name for source in SOURCES for name in _writers_of_503(source)}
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
    # Through the other modules too, and it does reach what a push refuses with.
    assert {"load_driver", "execute_driver_method"} <= after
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
