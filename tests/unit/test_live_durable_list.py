"""Issue #1997: the live consumer-configuration check reads every durable HERD declares.

`tests/integration/test_nats_consumer_configs_live.py` (OPS-NATS-7) reads the
server-side config of each durable in its own list, `_DURABLES`, on a running stack
and compares its `ack_wait` with `_EXPECTED_ACK_WAIT` of the durable's service. The
list is written by hand, and it fell behind when reservations gained its two activity
durables (#1944, #1945). This guard derives the durables from the services' code and
holds the live check's two lists to them. No stack, no import of any service: every
check is an AST scan of source text, or a YAML read of the compose files.

- `scan_module` reads one module of `services/<svc>/app/` for the two calls a service
  declares a durable with: `DurableSubscription(...)`, the shared runtime's input
  (the runtime hands each one to `ensure_consumer`), and a direct
  `ensure_consumer(...)`, the shape execution's consumer uses. Each gives one
  `(stream, durable)`, owned by the service whose directory holds the module. The
  same scan reads every `pull_subscribe(...)` or `pull_subscribe_bind(...)` call's
  durable and refuses one the module does not declare, so a durable bound without a
  declaration cannot slip past.
- `_DURABLES` must equal the set the scan derives over every service, in both
  directions: a declared durable the list leaves out fails, and so does an entry no
  service declares (a durable renamed or removed in code only).
- `_EXPECTED_ACK_WAIT` must name exactly the services of `_DURABLES`, and each value
  must equal that service's `NATS_ACK_WAIT_SECONDS` on the test stack, read from the
  compose files the Makefile's `TEST_STACK_COMPOSE_FILE` names (the stack the CI
  `integration` job runs), the later file winning, `${NATS_ACK_WAIT_SECONDS:-N}` read
  as N.

A call counts by its callee: a name that is the helper's own or an alias imported for
it from `herd_common.jetstream`, or any attribute of that name (`jetstream.X(...)`).
A stream or durable argument counts when it is a string literal, or a name the module
binds exactly once in the whole file (every assignment, annotated or augmented,
`for`, `with`, `except`, or walrus target, import, def, class, and parameter of that
name counted), by a plain assignment of a string literal. `DurableSubscription`'s
positional arguments are read in its field order (stream, subject, durable);
`ensure_consumer`'s stream and durable only by keyword, as its signature takes them. A
pull consumer's durable is its `durable=` keyword, or its second positional argument
(`pull_subscribe`) or first (`pull_subscribe_bind`), read the same way.

Limits. The scan reads source; it does not execute anything:

- not seen: whether a declaration is reached (a call in a function nothing calls, or
  under `if False`); a declaration in a file outside `services/*/app/` (the shared
  runtime itself, in `herd_common`, is driven by the services' `DurableSubscription`
  values and declares none of its own); a durable created another way (`add_consumer`
  called directly, the `nats` CLI); a helper reached through an assigned alias
  (`make = DurableSubscription`) or `getattr`; and an `ack_wait` a stack takes from an
  environment variable or `.env` rather than the compose default;
- read conservatively (refused though it may be sound): a stream or durable that is
  built (an f-string, a concatenation, a call), imported from another module, an
  attribute, or a name bound more than once; a call with `*args` or `**kwargs`; a
  local function or class that shares a helper's name is read as the helper (a false
  red, never a false green); a compose `environment` that is neither a mapping nor a
  list, a bare `NATS_ACK_WAIT_SECONDS` list entry (the host's value passed through),
  and a value of any other form than a number or `${NATS_ACK_WAIT_SECONDS:-N}`.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
LIVE_CHECK = REPO / "tests" / "integration" / "test_nats_consumer_configs_live.py"
MAKEFILE = REPO / "Makefile"

JETSTREAM_MODULE = "herd_common.jetstream"
SUBSCRIPTION = "DurableSubscription"
ENSURE = "ensure_consumer"
DECLARING_HELPERS = (SUBSCRIPTION, ENSURE)
# DurableSubscription's fields, in order (herd_common.jetstream).
SUBSCRIPTION_FIELDS = ("stream", "subject", "durable", "dlq_subject", "task_attr")
PULL_ATTRIBUTES = ("pull_subscribe", "pull_subscribe_bind")
ACK_WAIT_VARIABLE = "NATS_ACK_WAIT_SECONDS"
_ACK_WAIT_DEFAULT = re.compile(r"^\$\{" + ACK_WAIT_VARIABLE + r":-(\d+)\}$")


# --- The scan of one service module ---------------------------------------------------


def _binding_counts(tree: ast.Module) -> dict[str, int]:
    """How many times each name is bound anywhere in the module."""
    counts: dict[str, int] = {}

    def bump(name: str) -> None:
        counts[name] = counts.get(name, 0) + 1

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
            bump(node.id)
        elif isinstance(node, ast.alias):
            bump((node.asname or node.name).split(".")[0])
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bump(node.name)
        elif isinstance(node, ast.arg):
            bump(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bump(node.name)
        elif isinstance(node, ast.MatchAs | ast.MatchStar) and node.name:
            bump(node.name)
    return counts


def _string_constants(tree: ast.Module) -> dict[str, str]:
    """Names the module binds exactly once, by a plain assignment of a string literal."""
    counts = _binding_counts(tree)
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            and counts.get(node.targets[0].id) == 1
        ):
            found[node.targets[0].id] = node.value.value
    return found


def _helper_names(tree: ast.Module) -> dict[str, str]:
    """Each local name a declaring helper answers to: its own name, and every alias
    imported for it from herd_common.jetstream."""
    names = {helper: helper for helper in DECLARING_HELPERS}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == JETSTREAM_MODULE:
            for alias in node.names:
                if alias.name in DECLARING_HELPERS and alias.asname:
                    names[alias.asname] = alias.name
    return names


def _callee(func: ast.expr, helpers: dict[str, str], attributes: tuple[str, ...]) -> str | None:
    if isinstance(func, ast.Name) and func.id in helpers:
        return helpers[func.id]
    if isinstance(func, ast.Attribute) and func.attr in attributes:
        return func.attr
    return None


def _argument(call: ast.Call, keyword: str, position: int | None) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == keyword:
            return kw.value
    if position is not None and position < len(call.args):
        return call.args[position]
    return None


def scan_module(source: str) -> tuple[set[tuple[str, str]], list[str]]:
    """The `(stream, durable)` pairs one module declares, and every problem the scan
    found: a declaring call whose stream or durable it cannot read, and a pull
    consumer bound to a durable the module does not declare."""
    tree = ast.parse(source)
    constants = _string_constants(tree)
    helpers = _helper_names(tree)
    declared: set[tuple[str, str]] = set()
    problems: list[str] = []

    def value_of(node: ast.expr | None) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return constants.get(node.id)
        return None

    pulls: list[ast.Call] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _callee(node.func, {}, PULL_ATTRIBUTES):
            pulls.append(node)
            continue
        helper = _callee(node.func, helpers, DECLARING_HELPERS)
        if helper is None:
            continue
        where = f"line {node.lineno}: {helper}(...)"
        if any(isinstance(a, ast.Starred) for a in node.args) or any(
            kw.arg is None for kw in node.keywords
        ):
            problems.append(f"{where} passes *args or **kwargs, which the scan cannot read")
            continue
        positional = helper == SUBSCRIPTION
        stream = value_of(
            _argument(node, "stream", SUBSCRIPTION_FIELDS.index("stream") if positional else None)
        )
        durable = value_of(
            _argument(node, "durable", SUBSCRIPTION_FIELDS.index("durable") if positional else None)
        )
        if stream is None or durable is None:
            problems.append(
                f"{where}: its stream and durable must each be a string literal or a"
                " name bound once in the module to one"
            )
            continue
        declared.add((stream, durable))

    durables = {durable for _stream, durable in declared}
    for call in pulls:
        position = 0 if call.func.attr == "pull_subscribe_bind" else 1
        durable = value_of(_argument(call, "durable", position))
        if durable is None or durable not in durables:
            problems.append(
                f"line {call.lineno}: {call.func.attr}(...) binds a durable this module does"
                " not declare with DurableSubscription or ensure_consumer"
            )
    return declared, problems


def declared_durables(services: Path) -> tuple[set[tuple[str, str, str]], list[str]]:
    """Every `(stream, service, durable)` the services declare, and the scan's problems."""
    found: set[tuple[str, str, str]] = set()
    problems: list[str] = []
    for path in sorted(services.glob("*/app/**/*.py")):
        source = path.read_text()
        if not any(name in source for name in (*DECLARING_HELPERS, *PULL_ATTRIBUTES)):
            continue
        service = path.relative_to(services).parts[0]
        declared, module_problems = scan_module(source)
        found |= {(stream, service, durable) for stream, durable in declared}
        problems += [f"{path.relative_to(services.parent)} {p}" for p in module_problems]
    return found, problems


# --- The live check's lists and the test stack's ack_wait -----------------------------


def live_check_lists(source: str) -> tuple[list[tuple[str, str, str]], dict[str, int]]:
    """`_DURABLES` and `_EXPECTED_ACK_WAIT` of the live check, each a module-level
    literal bound exactly once."""
    tree = ast.parse(source)
    counts = _binding_counts(tree)
    values: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in ("_DURABLES", "_EXPECTED_ACK_WAIT"):
                values[target.id] = ast.literal_eval(node.value)
    for name in ("_DURABLES", "_EXPECTED_ACK_WAIT"):
        assert name in values and counts.get(name) == 1, (
            f"the live check must bind {name} exactly once, at module level, to a literal"
        )
    durables = [tuple(entry) for entry in values["_DURABLES"]]
    return durables, dict(values["_EXPECTED_ACK_WAIT"])


def stack_compose_files(makefile_text: str) -> list[str]:
    """The compose files of the Makefile's `TEST_STACK_COMPOSE_FILE`, in order."""
    found = re.search(r"^TEST_STACK_COMPOSE_FILE\s*:=\s*(\S+)\s*$", makefile_text, re.MULTILINE)
    assert found, "the Makefile defines no TEST_STACK_COMPOSE_FILE"
    return found.group(1).split(":")


def compose_ack_waits(documents: list[dict]) -> tuple[dict[str, int], list[str]]:
    """Each service's NATS_ACK_WAIT_SECONDS over the layered compose documents, the
    later document winning, and every value the reading refused."""
    raw: dict[str, object] = {}
    problems: list[str] = []
    for document in documents:
        for service, body in ((document or {}).get("services") or {}).items():
            environment = (body or {}).get("environment")
            if environment is None:
                continue
            if isinstance(environment, list):
                # The list form: `KEY=VALUE` entries; a bare `KEY` passes the host's
                # value through, which the reading cannot know.
                for entry in environment:
                    key, sep, value = str(entry).partition("=")
                    if key.strip() == ACK_WAIT_VARIABLE:
                        raw[service] = value if sep else None
            elif isinstance(environment, dict):
                if ACK_WAIT_VARIABLE in environment:
                    raw[service] = environment[ACK_WAIT_VARIABLE]
            else:
                problems.append(f"{service}: environment is neither a mapping nor a list")
    waits: dict[str, int] = {}
    for service, value in raw.items():
        text = "" if value is None else str(value).strip()
        matched = _ACK_WAIT_DEFAULT.match(text)
        if matched:
            waits[service] = int(matched.group(1))
        elif text.isdigit():
            waits[service] = int(text)
        else:
            problems.append(f"{service}: {ACK_WAIT_VARIABLE} is {value!r}, which is not read")
    return waits, problems


def live_list_problems(
    declared: set[tuple[str, str, str]],
    live: list[tuple[str, str, str]],
    expected_ack_wait: dict[str, int],
    stack_ack_wait: dict[str, int],
) -> list[str]:
    """Every way the live check's lists disagree with the declarations and the stack."""
    problems: list[str] = []
    live_set = set(live)
    if len(live_set) != len(live):
        problems.append(f"_DURABLES lists an entry twice: {sorted(live)}")
    for entry in sorted(declared - live_set):
        problems.append(f"declared but not read by the live check: {entry}")
    for entry in sorted(live_set - declared):
        problems.append(f"read by the live check but declared by no service: {entry}")
    services = {service for _stream, service, _durable in live_set}
    for service in sorted(services - expected_ack_wait.keys()):
        problems.append(f"_EXPECTED_ACK_WAIT has no entry for {service}")
    for service in sorted(expected_ack_wait.keys() - services):
        problems.append(f"_EXPECTED_ACK_WAIT names {service}, which has no durable in the list")
    for service in sorted(services & expected_ack_wait.keys()):
        if service not in stack_ack_wait:
            problems.append(
                f"the test stack's compose files set no {ACK_WAIT_VARIABLE} for {service}"
            )
        elif stack_ack_wait[service] != expected_ack_wait[service]:
            problems.append(
                f"_EXPECTED_ACK_WAIT[{service!r}] is {expected_ack_wait[service]}, the test"
                f" stack's {ACK_WAIT_VARIABLE} is {stack_ack_wait[service]}"
            )
    return problems


# --- The real tree --------------------------------------------------------------------


def _real_tree() -> tuple[set, list, dict, dict, list[str]]:
    declared, problems = declared_durables(REPO / "services")
    live, expected = live_check_lists(LIVE_CHECK.read_text())
    files = stack_compose_files(MAKEFILE.read_text())
    waits, compose_problems = compose_ack_waits(
        [yaml.safe_load((REPO / name).read_text()) for name in files]
    )
    return declared, live, expected, waits, problems + compose_problems


def test_the_scan_finds_every_consumer_service():
    declared, _live, _expected, _waits, problems = _real_tree()
    assert not problems, "\n".join(problems)
    services = {service for _stream, service, _durable in declared}
    assert {"execution", "integration", "notifications", "reservations"} <= services, declared


def test_the_live_check_reads_every_declared_durable():
    declared, live, expected, waits, problems = _real_tree()
    assert not problems, "\n".join(problems)
    found = live_list_problems(declared, live, expected, waits)
    assert not found, "\n".join(found)


# --- The scan's own behavior ----------------------------------------------------------

_RUNTIME_SHAPE = (
    "from herd_common.jetstream import DurableSubscription\n"
    "STREAM = 'HERD_A'\n"
    "DURABLE = 'a-consumer'\n"
    "SUBSCRIPTIONS = (\n"
    "    DurableSubscription(stream=STREAM, subject='a.*', durable=DURABLE,\n"
    "                        dlq_subject='a.dlq', task_attr='t'),\n"
    "    DurableSubscription('HERD_B', 'b.*', 'b-consumer', 'b.dlq', 't2'),\n"
    ")\n"
)

_DIRECT_SHAPE = (
    "from herd_common.jetstream import ensure_consumer\n"
    "STREAM = 'HERD_C'\n"
    "DURABLE = 'c-consumer'\n"
    "async def start(js, config):\n"
    "    await ensure_consumer(js, stream=STREAM, subject='c.*', durable=DURABLE,\n"
    "                          config=config)\n"
    "    return await js.pull_subscribe('c.*', durable=DURABLE, config=config)\n"
)


def test_the_scan_reads_both_declaring_calls_in_every_argument_form():
    assert scan_module(_RUNTIME_SHAPE) == ({("HERD_A", "a-consumer"), ("HERD_B", "b-consumer")}, [])
    assert scan_module(_DIRECT_SHAPE) == ({("HERD_C", "c-consumer")}, [])


@pytest.mark.parametrize(
    "source",
    [
        "from herd_common import jetstream\n"
        "S = jetstream.DurableSubscription(stream='HERD_D', subject='d', durable='d-c',"
        " dlq_subject='x', task_attr='t')\n",
        "from herd_common.jetstream import DurableSubscription as Sub\n"
        "S = Sub(stream='HERD_D', subject='d', durable='d-c', dlq_subject='x', task_attr='t')\n",
        "from herd_common.jetstream import ensure_consumer as ensure\n"
        "async def go(js, c):\n"
        "    await ensure(js, stream='HERD_D', subject='d', durable='d-c', config=c)\n",
        "from herd_common import jetstream\n"
        "async def go(js, c):\n"
        "    await jetstream.ensure_consumer(js, stream='HERD_D', subject='d',"
        " durable='d-c', config=c)\n",
    ],
    ids=["module-attribute", "import-alias", "ensure-alias", "ensure-attribute"],
)
def test_the_scan_finds_a_declaration_under_any_spelling_of_the_callee(source: str):
    assert scan_module(source) == ({("HERD_D", "d-c")}, [])


def test_a_mention_is_not_a_declaration():
    source = (
        '"""DurableSubscription(stream="HERD_X", durable="x") is how a service declares."""\n'
        "# ensure_consumer(js, stream='HERD_Y', durable='y')\n"
        "NOTE = \"DurableSubscription(stream='HERD_Z', durable='z')\"\n"
    )
    assert scan_module(source) == (set(), [])


@pytest.mark.parametrize(
    "source",
    [
        # A name bound twice.
        "D = 'a'\nD = 'b'\nS = DurableSubscription(stream='HERD_A', subject='s', durable=D,"
        " dlq_subject='x', task_attr='t')\n",
        # A name bound once more by a function parameter.
        "D = 'a'\ndef f(D):\n    return D\n"
        "S = DurableSubscription(stream='HERD_A', subject='s', durable=D, dlq_subject='x',"
        " task_attr='t')\n",
        # A built value.
        "P = 'a'\nS = DurableSubscription(stream='HERD_A', subject='s', durable=f'{P}-c',"
        " dlq_subject='x', task_attr='t')\n",
        # An imported value.
        "from elsewhere import D\nS = DurableSubscription(stream='HERD_A', subject='s',"
        " durable=D, dlq_subject='x', task_attr='t')\n",
        # An attribute.
        "S = DurableSubscription(stream=cfg.stream, subject='s', durable='a',"
        " dlq_subject='x', task_attr='t')\n",
        # Keyword arguments the scan cannot read.
        "S = DurableSubscription(**fields)\n",
        "async def go(js, c):\n    await ensure_consumer(js, *args, config=c)\n",
        # ensure_consumer takes stream and durable by keyword only.
        "async def go(js, c):\n    await ensure_consumer(js, 'HERD_A', 's', 'a', c)\n",
    ],
    ids=[
        "bound-twice",
        "rebound-by-parameter",
        "f-string",
        "imported",
        "attribute",
        "double-star",
        "star",
        "positional-ensure",
    ],
)
def test_the_scan_refuses_a_value_it_cannot_follow(source: str):
    declared, problems = scan_module(source)
    assert declared == set()
    assert len(problems) == 1, problems


def test_a_pull_consumer_on_an_undeclared_durable_is_refused():
    source = (
        "async def go(js, c):\n"
        "    await js.pull_subscribe('s', durable='orphan', config=c)\n"
        "    await js.pull_subscribe_bind('other', 'S')\n"
    )
    declared, problems = scan_module(source)
    assert declared == set()
    assert [p.split(":")[0] for p in problems] == ["line 2", "line 3"], problems


def test_the_live_lists_are_compared_both_ways():
    declared = {("HERD_A", "svc", "a"), ("HERD_B", "svc", "b")}
    assert live_list_problems(declared, sorted(declared), {"svc": 30}, {"svc": 30}) == []
    assert live_list_problems(declared, [("HERD_A", "svc", "a")], {"svc": 30}, {"svc": 30}) == [
        "declared but not read by the live check: ('HERD_B', 'svc', 'b')"
    ]
    stale = [("HERD_A", "svc", "a"), ("HERD_B", "svc", "b"), ("HERD_B", "svc", "old")]
    assert live_list_problems(declared, stale, {"svc": 30}, {"svc": 30}) == [
        "read by the live check but declared by no service: ('HERD_B', 'svc', 'old')"
    ]
    twice = sorted(declared) + [("HERD_A", "svc", "a")]
    assert live_list_problems(declared, twice, {"svc": 30}, {"svc": 30})[0].startswith(
        "_DURABLES lists an entry twice"
    )


def test_the_expected_ack_wait_is_held_to_the_services_and_the_stack():
    declared = {("HERD_A", "one", "a"), ("HERD_B", "two", "b")}
    live = sorted(declared)
    assert live_list_problems(declared, live, {"one": 30}, {"one": 30, "two": 30}) == [
        "_EXPECTED_ACK_WAIT has no entry for two"
    ]
    assert live_list_problems(
        declared, live, {"one": 30, "two": 30, "three": 30}, {"one": 30, "two": 30}
    ) == ["_EXPECTED_ACK_WAIT names three, which has no durable in the list"]
    assert live_list_problems(declared, live, {"one": 30, "two": 4}, {"one": 30, "two": 30}) == [
        "_EXPECTED_ACK_WAIT['two'] is 4, the test stack's NATS_ACK_WAIT_SECONDS is 30"
    ]
    assert live_list_problems(declared, live, {"one": 30, "two": 30}, {"one": 30}) == [
        "the test stack's compose files set no NATS_ACK_WAIT_SECONDS for two"
    ]


def test_the_compose_reading_layers_files_and_reads_the_default():
    base = {
        "services": {
            "one": {"environment": {ACK_WAIT_VARIABLE: "${NATS_ACK_WAIT_SECONDS:-30}"}},
            "two": {"environment": {ACK_WAIT_VARIABLE: "${NATS_ACK_WAIT_SECONDS:-30}"}},
            "three": {"image": "x"},
        }
    }
    override = {"services": {"two": {"environment": {ACK_WAIT_VARIABLE: "4"}}}}
    assert compose_ack_waits([base, override]) == ({"one": 30, "two": 4}, [])
    assert compose_ack_waits([override, base]) == ({"one": 30, "two": 30}, [])
    listed = {"services": {"one": {"environment": ["OTHER=1", f"{ACK_WAIT_VARIABLE}=7"]}}}
    assert compose_ack_waits([base, listed]) == ({"one": 7, "two": 30}, [])
    refused = {
        "services": {
            "one": {"environment": {ACK_WAIT_VARIABLE: "${OTHER:-30}"}},
            "two": {"environment": [ACK_WAIT_VARIABLE]},
            "three": {"environment": {ACK_WAIT_VARIABLE: "${NATS_ACK_WAIT_SECONDS}"}},
            "four": {"environment": "NATS_ACK_WAIT_SECONDS=30"},
        }
    }
    waits, problems = compose_ack_waits([refused])
    assert waits == {}
    assert [p.split(":")[0] for p in problems] == ["four", "one", "two", "three"], problems


def test_the_live_lists_must_be_module_literals():
    source = "_DURABLES = [('S', 'svc', 'd')]\n_EXPECTED_ACK_WAIT = {'svc': 3}\n"
    assert live_check_lists(source) == ([("S", "svc", "d")], {"svc": 3})
    with pytest.raises(AssertionError, match="_EXPECTED_ACK_WAIT exactly once"):
        live_check_lists("_DURABLES = []\n")
    with pytest.raises(AssertionError, match="_DURABLES exactly once"):
        live_check_lists("_DURABLES = []\n_DURABLES = []\n_EXPECTED_ACK_WAIT = {}\n")
