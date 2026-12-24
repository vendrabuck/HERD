"""Static pin: an AI commit waits for its booking as long as reservations may take to answer
(issue #2358, AI-COMMIT-12), and nothing between the browser and the commit gives up first.

ai-orchestrator works its wait out in `booking_bound_seconds`
(services/ai-orchestrator/app/services/committer.py) from constants that repeat reservations'
own bounds. A bound raised in reservations, a request added to its create, or one more
attempt would leave the commit giving up on a booking that works, which it then tells as one
of unknown outcome. So this reads the create in reservations' code and compares:

- `BOOKING_REQUESTS` names every function that opens an HTTP client and can be reached from
  the create route, by the names each function's body uses, across services/reservations/app
  (`DYNAMIC_ONLY` are reached for a booking with dynamic requests alone, which the commit
  never sends); a new one fails here until the wait counts it and the table names it;
- the timeout of each request, and the attempts and waits of the two retried steps, are the
  committer's constants;
- the create calls each step as often as the longest way through it, the one that books a
  window that starts now, is counted.

Then the chain: the longest a commit takes, from its own bounds, against what the gateway and
the browser allow. The gateway sets no bound on an answer, and axios is given none
(frontend/src/test/api/ai.test.tsx pins that). `BROWSER_GIVES_UP_SECONDS` is Firefox's
default `network.http.response.timeout`. A commit that pushes no configuration ends inside
it. One that does may not: its pushes alone may take `AI_COMMIT_CONFIG_DEADLINE_S`, and a
browser that gives up then shows AI-UI-24's words.

Limits. Functions are matched by bare name, so a request made through a method or an
attribute (`service.fetch(...)`) or inside `herd_common` is not seen. Each request is counted
once at its timeout, though httpx gives the connect, the write, and the read each that long:
the margin covers a slow one. Not counted, for the same margin: the locks and the database.
The way through a create that fails to mark the devices reserved is not read: it makes the
same attempts and then one release, which is less than the copy of the topology and the read
again it leaves out. The commit's judgment of its configurations, before its first write, is
processor time and in no sum here.
"""

from __future__ import annotations

import ast
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMITTER = REPO_ROOT / "services/ai-orchestrator/app/services/committer.py"
RESERVATIONS = REPO_ROOT / "services/reservations/app"
ROUTE = "create_new_reservation"

# Each function that makes a request of the create, and the committer's constant for it.
BOOKING_REQUESTS = {
    "_fetch_visible_device_ids_strict": "BOOKING_REQUEST_SECONDS",
    "_fetch_devices": "BOOKING_REQUEST_SECONDS",
    "_validate_topology_connectivity": "BOOKING_TOPOLOGY_CHECK_SECONDS",
    "_update_device_statuses": "BOOKING_REQUEST_SECONDS",
    "_create_reservation_fork": "BOOKING_REQUEST_SECONDS",
}
DYNAMIC_ONLY = {"_fetch_dynamic_templates", "_fetch_hypervisor_internal"}
RETRIED = ("create_reservation", "_create_reservation_fork_best_effort")
BROWSER_GIVES_UP_SECONDS = 300.0

Function = ast.FunctionDef | ast.AsyncFunctionDef


def _constants(path: Path) -> dict[str, object]:
    found = {}
    for stmt in ast.parse(path.read_text()).body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name):
            try:
                found[stmt.targets[0].id] = ast.literal_eval(stmt.value)
            except ValueError:
                continue
    return found


def _functions() -> dict[str, list[tuple[Path, Function]]]:
    """Every module-level function of reservations, by name."""
    found: dict[str, list[tuple[Path, Function]]] = {}
    for path in sorted(RESERVATIONS.rglob("*.py")):
        for stmt in ast.parse(path.read_text()).body:
            if isinstance(stmt, Function):
                found.setdefault(stmt.name, []).append((path, stmt))
    return found


def _names(function: Function) -> list[str]:
    return [n.id for n in ast.walk(function) if isinstance(n, ast.Name)]


def _reached(functions, start: str) -> set[str]:
    assert start in functions, f"reservations has no {start}"
    reached, waiting = set(), [start]
    while waiting:
        name = waiting.pop()
        if name in reached:
            continue
        reached.add(name)
        for _path, function in functions[name]:
            waiting += [n for n in _names(function) if n in functions]
    return reached


def _opens_a_client(function: Function) -> bool:
    return any(isinstance(n, ast.Attribute) and n.attr == "AsyncClient" for n in ast.walk(function))


def _one(functions, name: str) -> tuple[Path, Function]:
    assert len(functions[name]) == 1, f"reservations has more than one {name}"
    return functions[name][0]


def _calls(function: Function, name: str) -> list[ast.Call]:
    return [
        n
        for n in ast.walk(function)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name
    ]


def _value(node: ast.expr, path: Path, function: Function) -> object:
    """A literal, a constant of the module, or a parameter's default."""
    if not isinstance(node, ast.Name):
        return ast.literal_eval(node)
    arguments = function.args
    defaults = dict(zip([a.arg for a in arguments.kwonlyargs], arguments.kw_defaults, strict=True))
    if node.id in defaults:
        return ast.literal_eval(defaults[node.id])
    return _constants(path)[node.id]


def _booking_bound() -> float:
    """The committer's own `booking_bound_seconds`, run on its own constants."""
    namespace = dict(_constants(COMMITTER))
    [function] = [
        s
        for s in ast.parse(COMMITTER.read_text()).body
        if isinstance(s, Function) and s.name == "booking_bound_seconds"
    ]
    exec(compile(ast.Module([function], []), str(COMMITTER), "exec"), namespace)
    return namespace["booking_bound_seconds"]()


def test_every_request_of_the_create_is_one_the_wait_counts():
    functions = _functions()
    asking = {
        name
        for name in _reached(functions, ROUTE)
        if any(_opens_a_client(function) for _path, function in functions[name])
    }
    assert asking == set(BOOKING_REQUESTS) | DYNAMIC_ONLY


def test_the_commit_sends_no_dynamic_request():
    [function] = [
        s
        for s in ast.parse(COMMITTER.read_text()).body
        if isinstance(s, Function) and s.name == "_create_reservation"
    ]
    keys = {
        key.value
        for node in ast.walk(function)
        if isinstance(node, ast.Dict)
        for key in node.keys
        if isinstance(key, ast.Constant)
    }
    assert "device_ids" in keys and "dynamic_requests" not in keys


def test_each_request_has_the_timeout_the_wait_counts_for_it():
    functions, committer = _functions(), _constants(COMMITTER)
    for name, constant in BOOKING_REQUESTS.items():
        path, function = _one(functions, name)
        timeouts = [
            _value(keyword.value, path, function)
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            for keyword in node.keywords
            if keyword.arg == "timeout"
        ]
        assert timeouts == [committer[constant]], f"{name}: {timeouts}, {constant}"


def test_each_retried_step_has_the_attempts_and_waits_the_wait_counts():
    functions, committer = _functions(), _constants(COMMITTER)
    for name in RETRIED:
        path, function = _one(functions, name)
        [call] = _calls(function, "retry_with_backoff")
        given = {
            k.arg: _value(k.value, path, function) for k in call.keywords if k.arg != "retryable"
        }
        waits = tuple(
            min(given["initial_delay"] * given["factor"] ** n, given["max_delay"])
            for n in range(given["attempts"] - 1)
        )
        assert waits == committer["BOOKING_RETRY_WAITS_SECONDS"], name


def test_the_create_makes_each_step_as_often_as_the_wait_counts_it():
    """The visible devices, the devices, the check; the two retried steps; the devices again.
    The read again is written twice, on two ways through the create that exclude each other
    (a later start returns after its own)."""
    functions = _functions()
    _path, create = _one(functions, "create_reservation")
    steps = {
        "_fetch_devices": 1,
        "_validate_topology_connectivity": 1,
        "_reserve_attempt": 1,
        "_create_reservation_fork_best_effort": 1,
        "_report_overlaps_after_exclusive_flip": 2,
    }
    assert {step: len(_calls(create, step)) for step in steps} == steps
    [fork] = _calls(create, "_create_reservation_fork_best_effort")
    assert not {"attempts", "deadline_seconds"} & {k.arg for k in fork.keywords}

    committer = _constants(COMMITTER)
    request = committer["BOOKING_REQUEST_SECONDS"]
    waits = committer["BOOKING_RETRY_WAITS_SECONDS"]
    retried = (len(waits) + 1) * request + sum(waits)
    longest = (
        request  # the devices the caller may see
        + request  # the devices
        + committer["BOOKING_TOPOLOGY_CHECK_SECONDS"]
        + retried  # the devices marked reserved
        + retried  # the copy of the topology
        + request  # the devices again
    )
    assert _booking_bound() == longest
    assert committer["BOOKING_MARGIN_SECONDS"] >= request


def test_a_commit_that_pushes_nothing_ends_before_a_browser_gives_up():
    committer = _constants(COMMITTER)
    each = committer["HTTP_TIMEOUT"]
    longest = (
        each  # the devices, for a commit that carries a configuration
        + committer["PORT_READS_DEADLINE_SECONDS"]
        + 3 * each  # the topology's create, save, and check
        + _booking_bound()
        + committer["BOOKING_MARGIN_SECONDS"]
        + each  # the topology's delete
    )
    assert longest < BROWSER_GIVES_UP_SECONDS, longest


def test_the_gateway_sets_no_bound_on_an_answer():
    """Traefik's defaults are none: `writeTimeout` 0 and `responseHeaderTimeout` 0. A bound
    given here must be longer than a commit with its pushes."""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    said = " ".join(str(part) for part in compose["services"]["traefik"]["command"]).lower()
    said += (REPO_ROOT / "infra/traefik/dynamic.yml").read_text().lower()
    for bound in ("writetimeout", "responseheadertimeout", "forwardingtimeouts"):
        assert bound not in said, f"the gateway now sets {bound}: judge it against AI-COMMIT-12"
