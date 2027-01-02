"""Static pin: an AI commit waits for its booking as long as reservations may take to answer
(issue #2358, AI-COMMIT-12), and nothing HERD sets between the browser and the commit gives up
first.

ai-orchestrator works its wait out in `booking_bound_seconds`
(services/ai-orchestrator/app/services/committer.py) from constants that repeat reservations'
own bounds. A create that may take longer than they say would leave the commit giving up on a
booking that works, which it then tells as one of unknown outcome. So this parses the source of
services/reservations/app and services/common/herd_common, runs none of it, and follows the
names from the create route: a name, or an attribute, reaches every function, class, and
assignment at the top level of any of those files that has it, but for `call_service` and
`retry_with_backoff`, which are judged where they are called. What it finds must be what the
tables below say:

- `BOOKING_REQUESTS`: each definition reached that makes a request, with the committer's
  constant for it (`DYNAMIC_ONLY` make one for a booking with dynamic requests alone, which the
  commit never sends). A request is a call of `call_service`, or of a method named in
  `REQUEST_VERBS` that is awaited, entered, or given an argument named in `REQUEST_ARGUMENTS`,
  on anything but a database session (`SESSIONS`); a function that names `AsyncClient`, and a
  definition that names `call_service`, count as making one;
- each definition in that table makes one request, with one `timeout`, equal to its constant.
  The timeout must be a number, a constant its file binds once to a number, or a keyword
  parameter's default that no caller reached from the route overrides;
- `CALLS`: how often each definition on the way from the route to a request names the next one,
  itself and a function written inside it included;
- a loop or a comprehension round a request, or round a step of that way, stands only in
  `LOOPS`, `AT_ONCE`, and `SENDS_AGAIN`, whose rounds together have the timeout of one
  request: the function that starts them awaits them once, as a step of an `asyncio.timeout`
  of it, and names no `reschedule`. In `AT_ONCE`, where the round only starts the requests,
  nothing is awaited but the request and one `gather`, neither of them in a round, and
  nothing is entered with `async with` but the client, so one request waits for another only
  for a connection; and the client is given none of `POOL_ARGUMENTS`, so its connections are
  as many as httpx's default;
- only `RETRIED` name `retry_with_backoff`, with the attempts and the waits of the
  committer's constants; nothing reached names `sleep`; and no definition on the way but the
  route has a decorator.

The sum of the longest way is written out in its own test and compared with what
`booking_bound_seconds` answers, the one function this runs.

Then the chain: the longest a commit takes, from its own bounds. The gateway sets no bound on
an answer (docker-compose.yml, infra/traefik/dynamic.yml), and axios is given none
(frontend/src/test/api/ai.test.tsx pins that). `LONGEST_WITHOUT_PUSHES_SECONDS` is a limit of
this test's own, five minutes, so that a longer bound in the sum is a decision and not an
accident. A commit with pushes may take longer: they alone may take
`AI_COMMIT_CONFIG_DEADLINE_S`. A proxy or a browser that gives up first is AI-UI-24's case.

It also fails on some changes that make no create take longer, and its message says so: a
step renamed or moved into a definition of its own, a second call that excludes the first or
runs beside it, a timeout made shorter or written in another way than those above, requests
started together by something other than `gather`, a limit of the time they take together, a
client in `AT_ONCE` given httpx's own default limits, a sleep of nothing, a definition that
only shares its name with something the create uses.

Limits, what it does not see:

- a request the route makes through none of the names it uses: in a middleware, or in a package
  other than the two; one that is none of the calls above, such as a method kept in a variable
  first (`send = client.post`) in a function that does not name `AsyncClient`; and one httpx
  repeats by itself (a redirect it follows, a transport's own retries);
- a function called through a variable: it is counted where it is named, not where it is
  called. `HANDED_ON`, the read again that the overlap report is given, is followed. In
  `AT_ONCE`, requests handed to another function, which may await them one after another,
  inside the `gather`;
- which way a create takes: how often the loops in `LOOPS` go round (the status batch sends
  again only for a release, never for the write a create retries), that two calls in `CALLS`
  exclude each other, and the code of `retry_with_backoff` beyond its defaults;
- the way through a create that fails to mark the devices reserved: it makes the same attempts
  and then one release, a read of the devices and one write, less than the copy of the
  topology and the read again it leaves out; so does a create refused for its topology, which
  makes none of those attempts;
- any other wait: the locks and the database, for which the margin is. Each request is counted
  once at its timeout, though httpx gives the connect, the write, and each read that long. The
  margin is for a slow connect; an answer that comes in pieces, each within the timeout, has no
  limit at all, here or in reservations. Only for `AT_ONCE` is the wait for a connection
  counted too, once at the same timeout. With its default limits httpx then gives the request
  up; with a pool no larger than the idle connections it may keep, each connection that comes
  free starts that wait again, and the requests take turns for as long as they are many;
- the commit's judgment of its configurations, processor time before its first write.
"""

from __future__ import annotations

import ast
import copy
import functools
from collections import Counter
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMITTER = REPO_ROOT / "services/ai-orchestrator/app/services/committer.py"
SCANNED = (REPO_ROOT / "services/reservations/app", REPO_ROOT / "services/common/herd_common")
ROUTE = "create_new_reservation"

# Each definition that makes a request of the create, and the committer's constant for it.
BOOKING_REQUESTS = {
    "_fetch_visible_device_ids_strict": "BOOKING_REQUEST_SECONDS",
    "_fetch_devices": "BOOKING_REQUEST_SECONDS",
    "_validate_topology_connectivity": "BOOKING_TOPOLOGY_CHECK_SECONDS",
    "require_stored_topology": "BOOKING_REQUEST_SECONDS",
    "_update_device_statuses": "BOOKING_REQUEST_SECONDS",
    "_create_reservation_fork": "BOOKING_REQUEST_SECONDS",
    # Each device the read again's batch left out, one hidden from the caller or deleted since
    # the create's first read. That first read refuses a create that names one, so on the
    # longest way these are reached from the read again alone. The release of a create that
    # failed asks for its devices too.
    "_fetch_devices_best_effort": "BOOKING_REQUEST_SECONDS",
}
DYNAMIC_ONLY = {"_fetch_dynamic_templates", "_fetch_hypervisor_internal"}
REQUEST_VERBS = {"get", "post", "put", "patch", "delete", "request", "send", "stream"}
REQUEST_ARGUMENTS = {"timeout", "headers", "json", "params"}
SESSIONS = {"db", "own", "session"}
HANDED_ON = "read_exclusive"
# How often each definition on the way to a request names the next. The create names the read
# again once per way through it that ends there.
CALLS = {
    "create_new_reservation": {"_fetch_visible_device_ids": 1, "create_reservation": 1},
    "_fetch_visible_device_ids": {"_fetch_visible_device_ids_strict": 1},
    "create_reservation": {
        "_fetch_devices": 1,
        "_judge_booked_topology": 1,
        "_validate_dynamic_requests": 1,
        "_keep_if_its_topology_stays": 1,
        "reserve_devices": 1,
        "_fail_create_after_its_flip": 1,
        "_make_fork_of_started_booking": 1,
        "_exclusive_read_with_token": 2,
        "_report_overlaps_after_exclusive_flip": 2,
    },
    "_judge_booked_topology": {"_validate_topology_connectivity": 1},
    # A booking it refuses ends there, and its devices are released.
    "_keep_if_its_topology_stays": {"require_stored_topology": 1, "fail_before_its_start": 1},
    "_make_fork_of_started_booking": {"_create_reservation_fork_best_effort": 1},
    "_validate_dynamic_requests": {
        "_fetch_dynamic_templates": 1,
        "_fetch_hypervisor_internal": 1,
    },
    "_fetch_dynamic_templates": {"fetch_one": 1},
    "reserve_devices": {"attempt": 1, "write_device_statuses": 1},
    # Its two writes, of different devices, are started together.
    "write_device_statuses": {"_update_device_statuses": 2},
    "_fail_create_after_its_flip": {"fail_before_its_start": 1},
    "fail_before_its_start": {"_release_exclusive_devices_best_effort": 1},
    "_release_exclusive_devices_best_effort": {"release_owed_devices": 1},
    "release_owed_devices": {"_judge_owed_devices": 1, "write_device_statuses": 1},
    "_judge_owed_devices": {"_fetch_devices_best_effort": 1},
    "_create_reservation_fork_best_effort": {"_create_reservation_fork": 1, "_one_try": 1},
    "_create_reservation_fork": {"_send_fork_create": 1, "post": 2},
    # Under the one limit of the create: the devices of a booking with dynamic requests, read
    # at once, and then the copy itself.
    "_send_fork_create": {"_fetch_devices_best_effort": 1, "send": 1},
    "_exclusive_read_with_token": {"judged_devices_or_all_exclusive": 1, "read": 1},
    "judged_devices_or_all_exclusive": {"_fetch_devices": 1, "_judged_as_system": 1},
    "_judged_as_system": {"_fetch_devices_best_effort": 1},
    "_fetch_devices_best_effort": {"fetch_one": 1},
    "_report_overlaps_after_exclusive_flip": {"_report_overlaps": 1, "read_exclusive": 1},
    "_report_overlaps": {"read_exclusive": 1},
}
# The hypervisors of dynamic requests, and the status batch.
LOOPS = {"_validate_dynamic_requests", "_fetch_dynamic_templates", "_update_device_statuses"}
# Sends the copy of the topology again for a newer device set, and who holds all of it to the
# committer's constant for one request.
IN_ONE_LIMIT = {"_send_fork_create": "_create_reservation_fork"}
# What sends a call again, and the one function on the way that calls it.
SENDS_AGAIN = {"for_device_set": "_send_fork_create"}
# One request for each device, all started together.
AT_ONCE = {"_fetch_devices_best_effort"}
# What gives a client a pool of its own; None is `**` and a name that cannot be read here.
POOL_ARGUMENTS = {"limits", "transport", "mounts", None}
RETRIED = {"reserve_devices", "_create_reservation_fork_best_effort"}
LONGEST_WITHOUT_PUSHES_SECONDS = 300.0

WHAT_TO_DO = (
    "A booking may now take longer than an AI commit waits for it. Find the longest way through "
    "reservations' create again. If it is longer, bring booking_bound_seconds and its constants "
    "in services/ai-orchestrator/app/services/committer.py, AI-COMMIT-12 in "
    "docs/specs/ai-features.md, and this file's tables and sum to it. If it is not (a step was "
    "renamed or moved, or its timeout is shorter), change this file's tables, or the constant "
    "and the rule."
)

Function = ast.FunctionDef | ast.AsyncFunctionDef
Definitions = dict[str, list[tuple[Path, ast.stmt]]]


def _told(what: str) -> str:
    return f"{what}\n{WHAT_TO_DO}"


@functools.cache
def _tree(path: Path) -> ast.Module:
    """A file's code, with each name imported `as` another under its own name again."""
    tree = ast.parse(path.read_text())
    own = {
        alias.asname: alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.asname
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            node.id = own.get(node.id, node.id)
    return tree


def _bound(code: ast.AST) -> list[str]:
    """The names a piece of code assigns, once for each time it does."""
    names = (n for n in ast.walk(code) if isinstance(n, ast.Name))
    return [n.id for n in names if isinstance(n.ctx, ast.Store)]


@functools.cache
def _constants(path: Path) -> dict[str, object]:
    """The literals a file binds at its top level to names it assigns nowhere else."""
    tree, found = _tree(path), {}
    times = Counter(_bound(tree))
    for stmt in tree.body:
        target = stmt.targets[0] if isinstance(stmt, ast.Assign) else getattr(stmt, "target", None)
        if isinstance(target, ast.Name) and getattr(stmt, "value", None) and times[target.id] == 1:
            try:
                found[target.id] = ast.literal_eval(stmt.value)
            except ValueError:
                continue
    return found


@functools.cache
def _definitions() -> Definitions:
    """Every function, class, and assignment at the top level of a scanned file, by name."""
    found: Definitions = {}
    for path in sorted(p for root in SCANNED for p in root.rglob("*.py")):
        for stmt in _tree(path).body:
            if isinstance(stmt, Function | ast.ClassDef):
                names = [stmt.name]
            else:
                names = _bound(stmt) if isinstance(stmt, ast.Assign | ast.AnnAssign) else []
            for name in names:
                found.setdefault(name, []).append((path, stmt))
    return found


@functools.cache
def _used(code: ast.AST) -> tuple[str, ...]:
    """Every name and attribute a piece of code uses."""
    nodes = tuple(ast.walk(code))
    names = tuple(n.id for n in nodes if isinstance(n, ast.Name))
    return names + tuple(n.attr for n in nodes if isinstance(n, ast.Attribute))


def _reached(definitions: Definitions) -> dict[str, list[ast.stmt]]:
    assert ROUTE in definitions, _told(f"reservations has no {ROUTE}")
    reached, waiting = {}, [ROUTE]
    while waiting:
        name = waiting.pop()
        # These two are read for what they are, where they are called.
        if name in reached or name in {"call_service", "retry_with_backoff"}:
            continue
        reached[name] = [node for _path, node in definitions[name]]
        waiting += [n for node in reached[name] for n in _used(node) if n in definitions]
    return reached


@functools.cache
def _requests(code: ast.AST) -> list[ast.Call]:
    run = {n.value for n in ast.walk(code) if isinstance(n, ast.Await)}
    run |= {n.context_expr for n in ast.walk(code) if isinstance(n, ast.withitem)}
    found = []
    for call in (n for n in ast.walk(code) if isinstance(n, ast.Call)):
        called = getattr(call.func, "attr", getattr(call.func, "id", None))
        asks = call in run or not REQUEST_ARGUMENTS.isdisjoint(k.arg for k in call.keywords)
        method = isinstance(call.func, ast.Attribute) and called in REQUEST_VERBS
        on_a_session = method and getattr(call.func.value, "id", None) in SESSIONS
        if called == "call_service" or (method and asks and not on_a_session):
            found.append(call)
    return found


@functools.cache
def _asks(code: ast.AST) -> bool:
    client = isinstance(code, Function) and "AsyncClient" in _used(code)
    return client or "call_service" in _used(code) or bool(_requests(code))


def _on_the_way(reached: dict[str, list[ast.stmt]]) -> dict[str, dict[str, int]]:
    """Each definition reached that names one which makes a request, or one on the way to it,
    with how often it names each."""
    asking = {name for name, nodes in reached.items() if any(map(_asks, nodes))} | {HANDED_ON}
    calls: dict[str, dict[str, int]] = {}
    while True:
        found = {}
        for name, nodes in reached.items():
            on_it = asking | set(calls)
            for inner in (n for node in nodes for n in ast.walk(node) if n not in nodes):
                if isinstance(inner, Function):
                    if _asks(inner) or not on_it.isdisjoint(_used(inner)):
                        on_it = on_it | {inner.name}
            counts = Counter(n for node in nodes for n in _used(node) if n in on_it)
            if counts:
                found[name] = dict(counts)
        if found == calls:
            return calls
        calls = found


@functools.cache
def _repeated(code: ast.AST) -> list[ast.AST]:
    """What a piece of code runs once for each round of a loop or a comprehension."""
    found: list[ast.AST] = []
    for node in ast.walk(code):
        if isinstance(node, ast.For | ast.AsyncFor):
            found += node.body
        elif isinstance(node, ast.While):
            found += [node.test, *node.body]
        elif isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp):
            first = node.generators[0].iter
            found += [n for n in ast.iter_child_nodes(node) if not isinstance(n, ast.comprehension)]
            found += [n for g in node.generators for n in (g.iter, *g.ifs) if n is not first]
    return found


def _one(definitions: Definitions, name: str) -> tuple[Path, Function]:
    found = [(p, n) for p, n in definitions.get(name, []) if isinstance(n, Function)]
    assert len(found) == 1, _told(f"{len(found)} functions are named {name}, and not one")
    return found[0]


def _value(node: ast.expr, name: str, definitions: Definitions) -> object:
    """What an argument in the function `name` is: a literal, a constant of its file, or the
    default of a keyword parameter that no caller reached gives, itself one of the two."""
    path, function = _one(definitions, name)
    what = _told(f"{name}: {ast.unparse(node)} is no number that can be read here")
    parameters = zip(function.args.kwonlyargs, function.args.kw_defaults, strict=True)
    defaults = {a.arg: default for a, default in parameters if default is not None}
    if isinstance(node, ast.Name):
        assert node.id not in _bound(function), what
        for caller, codes in _reached(definitions).items() if node.id in defaults else ():
            for call in (n for code in codes for n in ast.walk(code) if isinstance(n, ast.Call)):
                named = [getattr(n, "attr", getattr(n, "id", "")) for n in (call.func, *call.args)]
                overrides = name in named and {node.id, None} & {k.arg for k in call.keywords}
                assert not overrides, _told(f"{caller} gives {name} its {node.id}")
        node = defaults.get(node.id, node)
    if isinstance(node, ast.Name):
        assert node.id in _constants(path), what
        return _constants(path)[node.id]
    try:
        return ast.literal_eval(node)
    except ValueError:
        raise AssertionError(what) from None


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


def _uses(nodes: list[ast.stmt]) -> set[str]:
    return {name for node in nodes for name in _used(node)}


def _judge_requests(definitions: Definitions) -> None:
    asking = {n for n, nodes in _reached(definitions).items() if any(map(_asks, nodes))}
    counted = set(BOOKING_REQUESTS) | DYNAMIC_ONLY
    assert asking == counted, _told(
        f"requests not counted: {sorted(asking - counted)}; gone: {sorted(counted - asking)}"
    )


def _judge_timeouts(definitions: Definitions) -> None:
    for name, constant in BOOKING_REQUESTS.items():
        _path, function = _one(definitions, name)
        requests = _requests(function)
        assert len(requests) == 1, _told(f"{name} makes {len(requests)} requests, and not one")
        timeouts = [
            _value(keyword.value, name, definitions)
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            for keyword in node.keywords
            if keyword.arg == "timeout"
        ]
        expected = _constants(COMMITTER)[constant]
        assert timeouts == [expected], _told(f"{name}: timeouts {timeouts}, {constant} {expected}")


def _judge_retries(definitions: Definitions) -> None:
    _path, retry = _one(definitions, "retry_with_backoff")
    parameters = zip(retry.args.kwonlyargs, retry.args.kw_defaults, strict=True)
    defaults = {a.arg: default for a, default in parameters}
    counted = _constants(COMMITTER)["BOOKING_RETRY_WAITS_SECONDS"]
    for name in RETRIED:
        _path, function = _one(definitions, name)
        calls = [
            n
            for n in ast.walk(function)
            if isinstance(n, ast.Call) and "retry_with_backoff" in _used(n.func)
        ]
        assert len(calls) == 1, _told(f"{name} retries {len(calls)} steps, and not one")
        given = {k.arg: k.value for k in calls[0].keywords}
        assert None not in given, _told(
            f"{name} gives its retry arguments that are not written out"
        )
        attempts, first, factor, most = (
            _value(given[k], name, definitions) if k in given else ast.literal_eval(defaults[k])
            for k in ("attempts", "initial_delay", "factor", "max_delay")
        )
        waits = tuple(min(first * factor**n, most) for n in range(attempts - 1))
        assert waits == counted, _told(f"{name} waits {waits} between its attempts, not {counted}")


def _judge_calls(definitions: Definitions) -> None:
    calls = _on_the_way(_reached(definitions))
    changed = {n: calls.get(n) for n in {*calls, *CALLS} if calls.get(n) != CALLS.get(n)}
    assert not changed, _told(f"what these call on the way to a request has changed: {changed}")


def _judge_repeats(definitions: Definitions) -> None:
    way = set(CALLS) | set(BOOKING_REQUESTS) | {name for calls in CALLS.values() for name in calls}
    found = {"retry": set(), "sleep": set(), "loop": set(), "are decorated": set()}
    for name, nodes in _reached(definitions).items():
        used = _uses(nodes)
        if "retry_with_backoff" in used:
            found["retry"].add(name)
        if "sleep" in used:
            found["sleep"].add(name)
        if any(_asks(r) or not way.isdisjoint(_used(r)) for n in nodes for r in _repeated(n)):
            found["loop"].add(name)
        if name in way - {ROUTE} and any(getattr(n, "decorator_list", None) for n in nodes):
            found["are decorated"].add(name)
    loops = LOOPS | AT_ONCE | set(SENDS_AGAIN)
    expected = {"retry": RETRIED, "sleep": set(), "loop": loops, "are decorated": set()}
    for what, names in expected.items():
        assert found[what] == names, _told(f"{sorted(found[what])} {what}, not {sorted(names)}")


def _judge_at_once(definitions: Definitions) -> None:
    for name in AT_ONCE:
        _path, function = _one(definitions, name)
        nodes, requests = list(ast.walk(function)), _requests(function)
        awaited = [n.value for n in nodes if isinstance(n, ast.Await)]
        gathers = [n for n in awaited if "gather" in _used(getattr(n, "func", n))]
        entered = [i.context_expr for n in nodes if isinstance(n, ast.AsyncWith) for i in n.items]
        waits = [n for n in awaited if n not in gathers and n not in requests]
        waits += [n for n in entered if "AsyncClient" not in _used(n) and n not in requests]
        waits += [n for r in _repeated(function) for n in ast.walk(r) if isinstance(n, ast.Await)]
        assert len(gathers) == 1 and not waits, _told(
            f"{name} gathers {len(gathers)} times, and not once, or its requests wait for more "
            f"than a connection: {[ast.unparse(n) for n in waits]}"
        )
        clients = [n for n in nodes if isinstance(n, ast.Call) and "AsyncClient" in _used(n.func)]
        pools = [ast.unparse(n) for n in clients if POOL_ARGUMENTS & {k.arg for k in n.keywords}]
        assert not pools, _told(f"{name} opens a client with a pool of its own: {pools}")


def _judge_one_limit(definitions: Definitions) -> None:
    for repeats, name in IN_ONE_LIMIT.items():
        _path, function = _one(definitions, name)
        named = [n for n in ast.walk(function) if getattr(n, "id", None) == repeats]
        awaited = {n for n in ast.walk(function) if isinstance(n, ast.Await)}
        awaited = {n for n in awaited if getattr(n.value, "func", None) in named}
        limits = [
            _value(given, name, definitions)
            for entered in ast.walk(function)
            if isinstance(entered, ast.AsyncWith)
            and awaited & {getattr(step, "value", None) for step in entered.body}
            for item in entered.items
            if ast.unparse(item.context_expr).startswith("asyncio.timeout(")
            for given in (*item.context_expr.args, *(k.value for k in item.context_expr.keywords))
        ]
        expected = _constants(COMMITTER)[BOOKING_REQUESTS[name]]
        assert (len(named), limits) == (1, [expected]), _told(
            f"{name} calls {repeats} {len(named)} times, under {limits}, and not once under "
            f"{expected}"
        )
        assert "reschedule" not in _used(function), _told(
            f"{name} moves the limit it calls {repeats} under"
        )
        callers = {n for n, nodes in _reached(definitions).items() if repeats in _uses(nodes)}
        assert callers == {name}, _told(f"{sorted(callers)} call {repeats}, and not {name} alone")
    for repeats, name in SENDS_AGAIN.items():
        callers = {n for n, nodes in _reached(definitions).items() if repeats in _uses(nodes)}
        assert callers == {name}, _told(f"{sorted(callers)} call {repeats}, and not {name} alone")


JUDGES = (
    _judge_requests,
    _judge_timeouts,
    _judge_retries,
    _judge_calls,
    _judge_repeats,
    _judge_one_limit,
    _judge_at_once,
)


def test_every_request_of_the_create_is_one_the_wait_counts():
    _judge_requests(_definitions())


def test_each_request_has_the_timeout_the_wait_counts_for_it():
    _judge_timeouts(_definitions())


def test_each_retried_step_has_the_attempts_and_waits_the_wait_counts():
    _judge_retries(_definitions())


def test_each_function_on_the_way_to_a_request_calls_the_next_as_often_as_counted():
    _judge_calls(_definitions())


def test_nothing_on_the_way_repeats_or_sleeps_but_the_steps_named_for_it():
    _judge_repeats(_definitions())


def test_the_copy_of_the_topology_is_sent_again_within_the_time_of_one_request():
    _judge_one_limit(_definitions())


def _with_the_copy_sent_by(limit: str, inside: str, after: str = "") -> Definitions:
    """The definitions with the copy of the topology sent by `inside`, under `limit`, and
    then `after`."""
    definitions = {n: list(found) for n, found in _definitions().items()}
    path, function = _one(definitions, "_create_reservation_fork")
    changed = copy.deepcopy(function)
    [entered] = [
        n
        for n in ast.walk(changed)
        if isinstance(n, ast.AsyncWith) and "_send_fork_create" in _used(n)
    ]
    code = f"async def _():\n    async with {limit}:\n        {inside}"
    [written] = ast.parse(code).body[0].body
    entered.items, entered.body = written.items, written.body
    changed.body += ast.parse(after).body
    definitions["_create_reservation_fork"] = [(path, changed)]
    return definitions


COPY = "_send_fork_create(reservation_id, post)"
LIMIT = "_FORK_CREATE_TIMEOUT_SECONDS"


@pytest.mark.parametrize(
    ("limit", "inside", "after"),
    [
        (f"asyncio.timeout({LIMIT})", f"asked = {COPY}", "await asked"),
        (f"asyncio.timeout({LIMIT})", f"async def ask(): await {COPY}", "await ask()"),
        ("asyncio.timeout(60)", f"await {COPY}", ""),
        ("asyncio.timeout(delay=60)", f"await {COPY}", ""),
        ("asyncio.timeout(None)", f"await {COPY}", ""),
        ("turn", f"await {COPY}", ""),
    ],
)
def test_a_copy_of_the_topology_awaited_outside_its_limit_is_found(limit, inside, after):
    with pytest.raises(AssertionError, match="not once under") as found:
        _judge_one_limit(_with_the_copy_sent_by(limit, inside, after))
    assert WHAT_TO_DO in str(found.value)


def test_a_limit_that_is_moved_after_it_was_set_is_found():
    inside = f"limit.reschedule(None); await {COPY}"
    with pytest.raises(AssertionError, match="moves the limit"):
        _judge_one_limit(_with_the_copy_sent_by(f"asyncio.timeout({LIMIT}) as limit", inside))


@pytest.mark.parametrize("given", [LIMIT, f"delay={LIMIT}", "10.0"])
def test_a_copy_of_the_topology_awaited_in_its_limit_passes(given):
    _judge_one_limit(_with_the_copy_sent_by(f"asyncio.timeout({given})", f"await {COPY}"))


def test_the_requests_counted_as_made_at_once_are():
    _judge_at_once(_definitions())


def _with(name: str, code: str) -> Definitions:
    """The definitions with `code` put first in the function `name`, and anything it defines
    at its own top level put beside it."""
    definitions = {n: list(found) for n, found in _definitions().items()}
    path, function = _one(definitions, name)
    changed = copy.deepcopy(function)
    for stmt in ast.parse(code).body:
        if isinstance(stmt, Function):
            definitions[stmt.name] = [(path, stmt)]
        else:
            changed.body.insert(0, stmt)
    definitions[name] = [(path, changed)]
    return definitions


ASK = "call_service(url, 'GET', '/', timeout=10.0, auth=auth)"
# The read of each device by itself, with how one is asked for and how all are.
EACH_DEVICE = """
async def _fetch_devices_best_effort(ids):
    async with httpx.AsyncClient() as client:
        async def fetch_one(one):
            {one}
        {all}
"""
ONE = "return await client.get(url, timeout=10.0)"
ALL = "return await asyncio.gather(*[fetch_one(one) for one in ids])"


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("create_reservation", "await _fetch_devices(ids, token)"),
        ("create_reservation", "await reservation_service._fetch_devices(ids, token)"),
        ("create_reservation", f"await more()\nasync def more():\n    await {ASK}"),
        ("create_reservation", "await more()\nasync def more():\n    await HTTP.get(url)"),
        ("create_reservation", "await _fetch_devices_for_edit(ids, held, token)"),
        ("_device_names", "asyncio.sleep(60)"),
        ("_fetch_devices", f"await {ASK}"),
        ("_fetch_devices", "await client.post(url)"),
        ("_fetch_devices", "await _fetch_devices(ids, token)"),
        (
            "_fetch_visible_device_ids",
            "for _ in ids:\n    await _fetch_visible_device_ids_strict(u, t)",
        ),
        ("_fetch_visible_device_ids", "await retry_with_backoff(more)"),
        ("create_reservation", "await retry_with_backoff(more)"),
        ("_create_reservation_fork_best_effort", "await _one_try()"),
        ("_create_reservation_fork", "await for_device_set(reservation_id, send)"),
        ("create_reservation", "await for_device_set(reservation_id, more)"),
        ("_report_overlaps", "await read_exclusive(ids)"),
        # The devices one by one before the read that refuses a create naming a hidden one.
        ("create_reservation", "await _judged_as_system(data.device_ids)"),
        ("create_reservation", "await judged_devices_or_all_exclusive(data.device_ids, token)"),
        ("judged_devices_or_all_exclusive", "await _judged_as_system(device_ids)"),
        (
            "create_reservation",
            EACH_DEVICE.format(one=ONE, all="return [await fetch_one(one) for one in ids]"),
        ),
        (
            "create_reservation",
            EACH_DEVICE.format(
                one=ONE, all="for some in ids: await asyncio.gather(*map(fetch_one, some))"
            ),
        ),
        (
            "create_reservation",
            EACH_DEVICE.format(one=f"async with FEW_AT_ONCE: {ONE}", all=ALL),
        ),
        ("create_reservation", EACH_DEVICE.format(one=f"await turn(); {ONE}", all=ALL)),
        (
            "create_reservation",
            EACH_DEVICE.format(
                one=ONE,
                all="asked = [fetch_one(one) for one in ids]; await asyncio.gather(*asked[:9]); "
                "return await asyncio.gather(*asked[9:])",
            ),
        ),
        *(
            (
                "create_reservation",
                EACH_DEVICE.format(one=ONE, all=ALL).replace(
                    "AsyncClient()", f"AsyncClient({own})"
                ),
            )
            for own in ("limits=FEW", "transport=FEW", "mounts=FEW", "**FEW")
        ),
    ],
)
def test_a_create_that_asks_or_waits_once_more_is_found(name, code):
    changed, found = _with(name, code), []
    for judge in JUDGES:
        try:
            judge(changed)
        except AssertionError as exc:
            found.append(str(exc))
    assert found and all(WHAT_TO_DO in text for text in found)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("create_reservation", "logger.info('booking %s', data.device_ids)"),
        ("create_reservation", "row = await db.get(Reservation, user_id)"),
        ("create_reservation", "note(data)\ndef note(data):\n    return data.get('timeout')"),
        ("_fetch_devices", "ids = [str(d) for d in device_ids]"),
        ("_fetch_devices", "'''Ask again with call_service, in a loop.'''"),
        ("create_reservation", EACH_DEVICE.format(one=ONE, all=ALL)),
        (
            "create_reservation",
            EACH_DEVICE.format(
                one=ONE,
                all="asked = [fetch_one(one) for one in ids]; return await asyncio.gather(*asked)",
            ),
        ),
    ],
)
def test_a_create_that_takes_no_longer_passes(name, code):
    changed = _with(name, code)
    for judge in JUDGES:
        judge(changed)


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


def test_the_wait_is_the_sum_of_the_steps_of_the_longest_way_through_the_create():
    """The visible devices, the devices, the check; whether the topology is still stored; the
    two retried steps; the devices again, and then each one that read left out. `CALLS` counts
    the read again twice, on two ways through the create that exclude each other (a later
    start returns after its own).

    The devices left out are asked for at once, up to 200 of them, on a client that opens 100
    connections: a request waits for a connection as long as its timeout at most, and then has
    its timeout, however many there are."""
    committer = _constants(COMMITTER)
    request = committer["BOOKING_REQUEST_SECONDS"]
    waits = committer["BOOKING_RETRY_WAITS_SECONDS"]
    retried = (len(waits) + 1) * request + sum(waits)
    longest = (
        request  # the devices the caller may see
        + request  # the devices
        + committer["BOOKING_TOPOLOGY_CHECK_SECONDS"]
        + request  # whether the topology is still stored
        + retried  # the devices marked reserved
        + retried  # the copy of the topology
        + request  # the devices again
        + request  # a connection for each device that read left out
        + request  # each of those devices, all at once
    )
    assert _booking_bound() == longest
    assert committer["BOOKING_MARGIN_SECONDS"] >= request


def test_a_commit_that_pushes_nothing_ends_within_five_minutes():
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
    assert longest < LONGEST_WITHOUT_PUSHES_SECONDS, longest


def test_the_gateway_sets_no_bound_on_an_answer():
    """Traefik's defaults are none: `writeTimeout` 0 and `responseHeaderTimeout` 0. A bound
    given here must be longer than a commit with its pushes."""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    said = " ".join(str(part) for part in compose["services"]["traefik"]["command"]).lower()
    said += str(yaml.safe_load((REPO_ROOT / "infra/traefik/dynamic.yml").read_text())).lower()
    for bound in ("writetimeout", "responseheadertimeout", "forwardingtimeouts"):
        assert bound not in said, f"the gateway now sets {bound}: judge it against AI-COMMIT-12"
