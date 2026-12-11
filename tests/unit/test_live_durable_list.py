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
  same scan reads every nats-py call that binds a consumer, `pull_subscribe`,
  `pull_subscribe_bind`, `subscribe_bind`, and a `subscribe` given a `durable=`, and
  refuses one whose durable the module does not declare, or, when the call names a
  stream, does not declare on that stream; so a durable bound without a declaration
  cannot slip past. It also refuses a `replace(...)` call (`dataclasses.replace`,
  `copy.replace`, any callee of that name) that changes a `durable` or a `stream`, so
  a declared subscription cannot be copied under another name.
- `_DURABLES` must equal the set the scan derives over every service, in both
  directions: a declared durable the list leaves out fails, and so does an entry no
  service declares (a durable renamed or removed in code only).
- `_EXPECTED_ACK_WAIT` must name exactly the services of `_DURABLES`, and each value
  must equal that service's `NATS_ACK_WAIT_SECONDS` on the test stack, read from the
  compose files the Makefile's `TEST_STACK_COMPOSE_FILE` names (the stack the CI
  `integration` job runs), the later file winning, `${NATS_ACK_WAIT_SECONDS:-N}` read
  as N.

A call counts by its callee: a name that is the helper's own or an alias imported for it
from any module (`from herd_common import DurableSubscription as Sub` included), or any
attribute of that name (`jetstream.X(...)`). A stream or durable argument counts when it
is a string literal, or a name the module binds exactly once in the whole file (every
assignment, annotated or augmented, `for`, `with`, `except`, or walrus target, import,
def, class, and parameter of that name counted), by a plain assignment of a string
literal. `DurableSubscription`'s positional arguments are read in its field order
(stream, subject, durable); `ensure_consumer`'s stream and durable only by keyword, as
its signature takes them. A binding call's durable and stream are read the same way,
where nats-py's signatures put them: `pull_subscribe` `durable=` or the second argument
and `stream=` or the third; `pull_subscribe_bind` `consumer=`, `durable=`, or `name=`,
or the first argument, and `stream=` or the second; `subscribe_bind` `consumer=` or the
third argument and `stream=` or the first; `subscribe` its `durable=` and `stream=`
keywords only. A call that names no stream is compared by its durable's name alone
(nats-py then finds the stream from the subject).

Limits. The scan reads source; it does not execute anything:

- not seen: whether a declaration is reached (a call in a function nothing calls, or
  under `if False`); a declaration in a file outside `services/*/app/` (the shared
  runtime itself, in `herd_common`, is driven by the services' `DurableSubscription`
  values and declares none of its own); a durable created another way (`add_consumer`
  called directly, the `nats` CLI); a helper or a nats-py method reached through an
  assigned alias (`make = DurableSubscription`, `bind = js.pull_subscribe`) or
  `getattr`; a `subscribe` whose durable is given by position (its fourth argument)
  or inside `*args` or `**kwargs` rather than as a `durable=` keyword; a
  `replace(obj, **changes)` whose changes are a `**` mapping, and a namedtuple's
  `_replace`; a binding call that names no stream, compared by the
  durable's name only, so one bound on another stream than its declaration's passes;
  and an `ack_wait` a stack takes from an environment variable or `.env` rather than
  the compose default;
- read conservatively (refused though it may be sound): a stream or durable that is
  built (an f-string, a concatenation, a call), imported from another module, an
  attribute, or a name bound more than once; a declaring call with `*args` or
  `**kwargs`; a binding call whose stream the scan cannot read; a `pull_subscribe` or
  `pull_subscribe_bind` given no durable (an ephemeral consumer); a local function or
  class that shares a helper's name is read as the helper, and any `replace(...)`
  given a `durable=` or `stream=` keyword is refused whatever it replaces (each a false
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
# The nats-py calls that bind a consumer, each with where its durable and its stream
# are given: (keywords naming the durable, its position or None, the stream's
# keyword, its position or None, whether the call always binds a named consumer).
# `subscribe` binds a durable only when it is given one, by keyword.
BINDING_CALLS = {
    "pull_subscribe": (("durable",), 1, "stream", 2, True),
    "pull_subscribe_bind": (("consumer", "durable", "name"), 0, "stream", 1, True),
    "subscribe": (("durable",), None, "stream", None, False),
    "subscribe_bind": (("consumer",), 2, "stream", 0, True),
}
# The calls that derive a new value from a declared one (`dataclasses.replace`,
# `copy.replace`); one that changes a durable or a stream is refused.
DERIVING_CALLS = ("replace",)
DERIVED_FIELDS = ("durable", "stream")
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
    imported for it, from any module (a re-export such as `herd_common`'s counts)."""
    names = {helper: helper for helper in DECLARING_HELPERS}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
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


def _argument(
    call: ast.Call, keyword: str | tuple[str, ...], position: int | None
) -> ast.expr | None:
    keywords = (keyword,) if isinstance(keyword, str) else keyword
    for kw in call.keywords:
        if kw.arg in keywords:
            return kw.value
    if position is not None and position < len(call.args):
        return call.args[position]
    return None


def scan_module(source: str) -> tuple[set[tuple[str, str]], list[str]]:
    """The `(stream, durable)` pairs one module declares, and every problem the scan
    found: a declaring call whose stream or durable it cannot read, a `replace(...)`
    that changes a durable or a stream, and a consumer bound to a durable the module
    does not declare (or on another stream than the one it declares it on)."""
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

    bindings: list[ast.Call] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _callee(node.func, {}, tuple(BINDING_CALLS)):
            bindings.append(node)
            continue
        deriving = isinstance(node.func, ast.Name) and node.func.id in DERIVING_CALLS
        if deriving or _callee(node.func, {}, DERIVING_CALLS):
            changed = sorted(kw.arg for kw in node.keywords if kw.arg in DERIVED_FIELDS)
            if changed:
                problems.append(
                    f"line {node.lineno}: replace(...) changes {', '.join(changed)}, which"
                    " the scan cannot follow; declare the durable with its own"
                    " DurableSubscription(...) or ensure_consumer(...)"
                )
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
    for call in bindings:
        name = call.func.attr
        durable_keywords, durable_at, stream_keyword, stream_at, always = BINDING_CALLS[name]
        durable_node = _argument(call, durable_keywords, durable_at)
        if durable_node is None and not always:
            continue  # a `subscribe` given no durable binds none
        where = f"line {call.lineno}: {name}(...)"
        durable = value_of(durable_node)
        stream_node = _argument(call, stream_keyword, stream_at)
        stream = value_of(stream_node)
        if durable is None or durable not in durables:
            problems.append(
                f"{where} binds a durable the scan cannot read, or one this module does"
                " not declare with DurableSubscription or ensure_consumer"
            )
        elif stream_node is not None and (stream is None or (stream, durable) not in declared):
            problems.append(
                f"{where} binds {durable!r} on a stream this module does not declare it on"
            )
    return declared, problems


def declared_durables(services: Path) -> tuple[set[tuple[str, str, str]], list[str]]:
    """Every `(stream, service, durable)` the services declare, and the scan's problems."""
    found: set[tuple[str, str, str]] = set()
    problems: list[str] = []
    for path in sorted(services.glob("*/app/**/*.py")):
        source = path.read_text()
        if not any(name in source for name in (*DECLARING_HELPERS, "subscribe", "replace")):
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


def load_compose_documents(repo: Path, files: list[str]) -> list[dict]:
    """The compose documents `files` names, each of which must exist."""
    for name in files:
        assert (repo / name).is_file(), (
            f"the Makefile's TEST_STACK_COMPOSE_FILE names {name}, which does not exist"
        )
    return [yaml.safe_load((repo / name).read_text()) for name in files]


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


_LIVE_LIST = "_DURABLES of tests/integration/test_nats_consumer_configs_live.py"
_LIVE_WAITS = "_EXPECTED_ACK_WAIT of tests/integration/test_nats_consumer_configs_live.py"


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
        problems.append(f"declared but not in {_LIVE_LIST}: {entry}")
    for entry in sorted(live_set - declared):
        problems.append(f"in {_LIVE_LIST} but declared by no service: {entry}")
    services = {service for _stream, service, _durable in live_set}
    for service in sorted(services - expected_ack_wait.keys()):
        problems.append(f"{_LIVE_WAITS} has no entry for {service}")
    for service in sorted(expected_ack_wait.keys() - services):
        problems.append(f"{_LIVE_WAITS} names {service}, which has no durable in the list")
    for service in sorted(services & expected_ack_wait.keys()):
        if service not in stack_ack_wait:
            problems.append(
                f"the test stack's compose files set no {ACK_WAIT_VARIABLE} for {service}"
            )
        elif stack_ack_wait[service] != expected_ack_wait[service]:
            problems.append(
                f"{_LIVE_WAITS}[{service!r}] is {expected_ack_wait[service]}, the test"
                f" stack's {ACK_WAIT_VARIABLE} is {stack_ack_wait[service]}"
            )
    return problems


# --- The real tree --------------------------------------------------------------------


def _real_tree() -> tuple[set, list, dict, dict, list[str]]:
    declared, problems = declared_durables(REPO / "services")
    live, expected = live_check_lists(LIVE_CHECK.read_text())
    files = stack_compose_files(MAKEFILE.read_text())
    waits, compose_problems = compose_ack_waits(load_compose_documents(REPO, files))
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
        "from herd_common import DurableSubscription as Sub\n"
        "S = Sub(stream='HERD_D', subject='d', durable='d-c', dlq_subject='x', task_attr='t')\n",
        "from .runtime import ensure_consumer as ensure\n"
        "async def go(js, c):\n"
        "    await ensure(js, stream='HERD_D', subject='d', durable='d-c', config=c)\n",
        "from herd_common.jetstream import ensure_consumer as ensure\n"
        "async def go(js, c):\n"
        "    await ensure(js, stream='HERD_D', subject='d', durable='d-c', config=c)\n",
        "from herd_common import jetstream\n"
        "async def go(js, c):\n"
        "    await jetstream.ensure_consumer(js, stream='HERD_D', subject='d',"
        " durable='d-c', config=c)\n",
    ],
    ids=[
        "module-attribute",
        "import-alias",
        "re-export-alias",
        "relative-alias",
        "ensure-alias",
        "ensure-attribute",
    ],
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
        "    await js.pull_subscribe_bind(consumer='third', stream='S')\n"
        "    await js.subscribe_bind('S', c, 'fourth')\n"
        "    await js.pull_subscribe('s')\n"
    )
    declared, problems = scan_module(source)
    assert declared == set()
    assert [p.split(":")[0] for p in problems] == [f"line {n}" for n in (2, 3, 4, 5, 6)], problems


def test_a_consumer_bound_to_a_declared_durable_is_not_refused():
    source = _DIRECT_SHAPE + (
        "async def bind(js, c):\n"
        "    await js.pull_subscribe_bind('c-consumer', 'HERD_C')\n"
        "    await js.pull_subscribe_bind(consumer=DURABLE, stream=STREAM)\n"
        "    await js.pull_subscribe_bind(durable='c-consumer')\n"
        "    await js.subscribe_bind('HERD_C', c, 'c-consumer')\n"
        "    await js.subscribe('c.*', durable=DURABLE, stream='HERD_C')\n"
        "    await js.pull_subscribe('c.*', 'c-consumer', 'HERD_C')\n"
    )
    assert scan_module(source) == ({("HERD_C", "c-consumer")}, [])


def test_a_push_consumer_on_an_undeclared_durable_is_refused():
    source = (
        "async def go(js, nc, c):\n"
        "    await js.subscribe('herd.x.*', durable='hidden', stream='HERD_X')\n"
        "    await js.subscribe('herd.x.*', cb=c)\n"
        "    await nc.subscribe('herd.x.*', cb=c)\n"
    )
    declared, problems = scan_module(source)
    assert declared == set()
    assert [p.split(":")[0] for p in problems] == ["line 2"], problems


def test_a_consumer_on_another_stream_than_its_declaration_is_refused():
    for call in (
        "js.pull_subscribe('c.*', durable=DURABLE, stream='OTHER')",
        "js.pull_subscribe_bind('c-consumer', 'OTHER')",
        "js.subscribe('c.*', durable=DURABLE, stream='OTHER')",
        "js.subscribe_bind('OTHER', c, DURABLE)",
        "js.pull_subscribe('c.*', durable=DURABLE, stream=cfg.stream)",
    ):
        source = _DIRECT_SHAPE + f"async def bind(js, c, cfg):\n    await {call}\n"
        declared, problems = scan_module(source)
        assert declared == {("HERD_C", "c-consumer")}, call
        assert len(problems) == 1 and "on a stream" in problems[0], (call, problems)


def test_a_replace_that_changes_a_durable_or_stream_is_refused():
    source = (
        "import dataclasses\n"
        "from dataclasses import replace\n"
        "A = dataclasses.replace(SUBSCRIPTIONS[0], durable='hidden')\n"
        "B = replace(SUBSCRIPTIONS[0], stream='HERD_OTHER', task_attr='t')\n"
        "C = dataclasses.replace(SUBSCRIPTIONS[0], task_attr='t')\n"
        "D = 'a-b'.replace('-', '_')\n"
        "E = when.replace(hour=0)\n"
    )
    declared, problems = scan_module(source)
    assert declared == set()
    assert [p.split(":")[0] for p in problems] == ["line 3", "line 4"], problems


def test_the_real_tree_holds_no_replace_of_a_durable_or_stream():
    """The refusal above makes no false red on the services as they are."""
    _declared, problems = declared_durables(REPO / "services")
    assert not [p for p in problems if "replace(...)" in p], problems


def test_the_service_walk_reports_a_module_that_only_binds_a_consumer(tmp_path):
    module = tmp_path / "svc" / "app" / "services" / "orphan.py"
    module.parent.mkdir(parents=True)
    module.write_text("async def go(js):\n    await js.pull_subscribe('s', durable='orphan')\n")
    (tmp_path / "svc" / "app" / "services" / "push.py").write_text(
        "async def go(js):\n    await js.subscribe('s', durable='hidden')\n"
    )
    found, problems = declared_durables(tmp_path)
    assert found == set()
    assert [p.split(" line")[0] for p in problems] == [
        f"{tmp_path.name}/svc/app/services/orphan.py",
        f"{tmp_path.name}/svc/app/services/push.py",
    ], problems


# The live check's path, spelled out here so a failure message is held to name it.
LIVE = "tests/integration/test_nats_consumer_configs_live.py"


def test_the_live_lists_are_compared_both_ways():
    declared = {("HERD_A", "svc", "a"), ("HERD_B", "svc", "b")}
    assert live_list_problems(declared, sorted(declared), {"svc": 30}, {"svc": 30}) == []
    assert live_list_problems(declared, [("HERD_A", "svc", "a")], {"svc": 30}, {"svc": 30}) == [
        f"declared but not in _DURABLES of {LIVE}: ('HERD_B', 'svc', 'b')"
    ]
    stale = [("HERD_A", "svc", "a"), ("HERD_B", "svc", "b"), ("HERD_B", "svc", "old")]
    assert live_list_problems(declared, stale, {"svc": 30}, {"svc": 30}) == [
        f"in _DURABLES of {LIVE} but declared by no service: ('HERD_B', 'svc', 'old')"
    ]
    twice = sorted(declared) + [("HERD_A", "svc", "a")]
    assert live_list_problems(declared, twice, {"svc": 30}, {"svc": 30})[0].startswith(
        "_DURABLES lists an entry twice"
    )


def test_the_expected_ack_wait_is_held_to_the_services_and_the_stack():
    declared = {("HERD_A", "one", "a"), ("HERD_B", "two", "b")}
    live = sorted(declared)
    assert live_list_problems(declared, live, {"one": 30}, {"one": 30, "two": 30}) == [
        f"_EXPECTED_ACK_WAIT of {LIVE} has no entry for two"
    ]
    assert live_list_problems(
        declared, live, {"one": 30, "two": 30, "three": 30}, {"one": 30, "two": 30}
    ) == [f"_EXPECTED_ACK_WAIT of {LIVE} names three, which has no durable in the list"]
    assert live_list_problems(declared, live, {"one": 30, "two": 4}, {"one": 30, "two": 30}) == [
        f"_EXPECTED_ACK_WAIT of {LIVE}['two'] is 4, the test stack's NATS_ACK_WAIT_SECONDS is 30"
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


def test_a_missing_stack_compose_file_names_the_makefile_variable(tmp_path):
    (tmp_path / "a.yml").write_text("services: {}\n")
    assert load_compose_documents(tmp_path, ["a.yml"]) == [{"services": {}}]
    with pytest.raises(AssertionError, match="TEST_STACK_COMPOSE_FILE names b.yml"):
        load_compose_documents(tmp_path, ["a.yml", "b.yml"])


def test_the_live_lists_must_be_module_literals():
    source = "_DURABLES = [('S', 'svc', 'd')]\n_EXPECTED_ACK_WAIT = {'svc': 3}\n"
    assert live_check_lists(source) == ([("S", "svc", "d")], {"svc": 3})
    with pytest.raises(AssertionError, match="_EXPECTED_ACK_WAIT exactly once"):
        live_check_lists("_DURABLES = []\n")
    with pytest.raises(AssertionError, match="_DURABLES exactly once"):
        live_check_lists("_DURABLES = []\n_DURABLES = []\n_EXPECTED_ACK_WAIT = {}\n")
