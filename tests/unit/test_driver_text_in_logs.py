"""No log call of execution is handed a driver's text (CFG-SBX-13).

A log record of the execution service holds the class and the length of what a driver, its
process, or its package wrote, never the text. `services/execution/app/services/
driver_text.py` words both. This scan reads every module of execution's app that runs in the
service and judges each argument of each log call, `extra` and its values included:

1. an argument is fine by its shape when it is a literal, a constant named in capitals, a
   field of `settings`, `type(x).__name__`, a `len(...)`, a call of a function of `TELLERS`,
   the `told` of a problem, or a name that the function binds only from such values;
2. it is fine by its name when it is an id (`id`, `uuid`, `ids`, or a name ending in one of
   them after an underscore) or one of `PLAIN` (a port, a status, a count), unless it is a
   bare name that the function binds from a driver's result (rule 4);
3. anything else, an exception and a traceback (`exc_info`, `logger.exception`) included, is
   refused unless `REVIEWED` names it with its module, its function, how many log calls of
   that function hold it, and where the value comes from;
4. a value read from a driver's result is one under a key of `RESULT_KEYS`, an attribute
   `stdout` or `stderr`, or the answer of a function of `DRIVER_CALLS`, and a name bound from
   one in the same function, through any number of names.

The texts that a call of a function of `FORWARDERS` hands on to its log call are judged as a
log call's arguments. So are those of a `raise`, by rule 4 alone: the message of an exception is
in every traceback above it. Any other use of the name `logger` than a log call is refused or
listed in `LOGGER_PASSED`. `print`, `traceback.print_*`, `warnings.warn`, a write to
`sys.stdout` or `sys.stderr`, and a logger bound to another name than `logger` or `log` are
refused. An entry of a table that matches nothing is refused too.

What it does not see. It goes by names and does not follow a value from one function into
another: an id-like or plain name that a caller filled with a driver's text passes. It
believes the reasons of `REVIEWED`. Of a `raise` it reads the arguments of the call it raises,
by rule 4 alone: it does not see the text of a caught exception in them (`str(exc)`), a value
under a key `RESULT_KEYS` does not list, an exception that a name holds, or one raised from
another (`raise ... from exc`). It does not see what a library or the interpreter writes by
itself. `services/execution/tests/test_no_driver_text_in_logs.py` covers these by running
drivers and reading every record. It reads execution alone.
"""

import ast
from collections import Counter
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
APP = REPO / "services" / "execution" / "app"

# These run in the driver's child process, which has no log of the service.
IN_THE_CHILD = {"services/_runner.py", "services/_rlimits.py", "services/driver_transcript.py"}

LOGGERS = {"logger", "log", "logging"}
LEVELS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log"}
TRACEBACK = "a traceback"

TELLERS = {
    "length_told",
    "failure_told",
    "returned_failure_told",
    "extraction_failure_told",
    "load_failure_class",
    "_call_ids",
}

# Functions that log a text they are given, and which of their arguments it is.
FORWARDERS = {
    "_left_live": slice(1, None),
    "_log_definition_failed": slice(3, 4),
    "_log_keyed_destroy_failed": slice(2, 3),
    "log_refused_join": slice(3, 4),
    "record_route_reconcile_failed": slice(4, 5),
}

RESULT_KEYS = {
    "stdout",
    "stderr",
    "output",
    "error",
    "exception_message",
    "transcript",
    "instance_ref",
    "field_data",
}
DRIVER_CALLS = {
    "execute_driver_method",
    "extract_config_schema",
    "_run_sandbox",
    "_run_child",
    "_run_recipe_step",
    "_run_driver_with_retry",
    "driver_result_failed",
    "created_instance_ref",
    "_created_instance_ref",
    "_read_transcript",
    "_parse_failure_answer",
}

ID_ENDINGS = ("id", "ids", "uuid")
PLAIN = {
    # ids under another name
    "ca",
    "cb",
    "dev",
    "device",
    "did",
    "res_str",
    "existing.id",
    "parked_on",
    "taken",
    "winner",
    # the ports and switches of HERD's own rows
    "port",
    "port_a",
    "port_b",
    "ports",
    "row.port",
    "row.port_a",
    "row.port_b",
    "left_in_place",
    "not_defined",
    "not_reached",
    "targets",
    # statuses, versions, and names of HERD's own
    "action",
    "driver_action",
    "error_class",
    "event_data.get('event')",
    "event_data.get('reservation_id')",
    "event_type",
    "payload.get('sub')",
    "expected_status",
    "fork.version",
    "fork_version",
    "intended",
    "last_applied",
    "last_status",
    "layer",
    "model.__tablename__",
    "resp.status_code",
    "row.status",
    "run.action",
    "run.status",
    "state.last_applied",
    "status",
    "status_read",
    "stored.status",
    # the fixed words of `UpstreamBodyUnusable` and of an event's corroboration
    "exc.reason",
    "verification.reason",
    "verification.reported_status",
    "still_pending.reported_status",
    # numbers
    "allocation.vlan_id",
    "attempt",
    "attempt.failures",
    "base_interval",
    "delay",
    "duration_ms",
    "executor_cap",
    "found.reservations",
    "nproc",
    "num_delivered",
    "number",
    "pgid",
    "pids_limit",
    "place",
    "preferred",
    "result.returncode",
    "result.rowcount",
    "run.duration_ms",
    "skipped",
    "threshold",
    "wait",
}

_LOADER = "services/driver_loader.py"
_SANDBOX = "services/driver_sandbox.py"
_FROZEN = "services/frozen_wiring.py"
_RUNS = "services/execution_service.py"
_CONSUMER = "services/nats_consumer.py"
_RETRY = "services/wiring_retry_service.py"
_POLL = "services/health_scheduler.py"

_LOAD_TEXT = "load_driver's own text: a class name, an id, or its list of fixed sentences"
_AROUND_A_CALL = (
    "what the service raised around a sandbox call: a driver's raise is a result, and an "
    "answer that does not decode is raised without its bytes (driver_sandbox._decode)"
)
_UPSTREAM = "the text of a failed read of another service: its name, a status, or a class"
_EVENT = (
    "what the event's handler raised: an upstream's text, load_driver's, or the consumer's "
    "own, none of them chained from a reader of a driver's text"
)
_INFRASTRUCTURE = "a database, broker, or HTTP error; the engine hides statement parameters"
_WORDS = "fixed words of the service"
_PATH = "a path the service made"
_COUNTS = "counts, by fixed keys"

# (module, function, argument): (how many log calls of the function hold it, what it is).
REVIEWED: dict[tuple[str, str, str], tuple[int, str]] = {
    ("main.py", "_surface_crash", "exc"): (1, _INFRASTRUCTURE),
    ("routers/executions.py", "get_driver_config_schema_endpoint", "exc"): (1, _LOAD_TEXT),
    ("routers/executions.py", "redrive_pinned_release_rows", "outcomes"): (1, _COUNTS),
    ("services/device_absence.py", "ask_inventory_about", "reason"): (2, _UPSTREAM),
    ("services/device_names.py", "fetch_device_names", "reason"): (2, _UPSTREAM),
    (_LOADER, "_record_cache_row", "existing.local_path"): (1, _PATH),
    (_LOADER, "_record_cache_row", "ours"): (1, _PATH),
    (_LOADER, "_stored_schema_past_a_bound", "problem"): (1, "a bound's fixed text"),
    (_LOADER, "extract_config_schema_json", "driver_dir"): (3, _PATH),
    (_LOADER, "extract_config_schema_json", "exc"): (1, _AROUND_A_CALL),
    (_LOADER, "extract_config_schema_json", "problem"): (1, "a bound's fixed text"),
    (_LOADER, "extract_config_schema_json", "result.get('error')"): (
        1,
        "the sandbox's own error: fixed text, a class name, or a status",
    ),
    (_LOADER, "load_driver", "downloaded_sha256"): (1, "a digest the service computed"),
    (_LOADER, "load_driver", "e"): (1, "the download's HTTP error"),
    (_LOADER, "load_driver", "local_path"): (1, _PATH),
    (_LOADER, "read_driver_metadata", "metadata_path"): (2, _PATH),
    (_LOADER, "validate_driver", "driver_dir"): (1, _PATH),
    (_SANDBOX, "_read_transcript", "exc"): (1, "an OSError of opening a file of the service"),
    (_SANDBOX, "_read_transcript", "path"): (1, _PATH),
    (_SANDBOX, "prepare_driver_dependencies", "e"): (
        1,
        "the install child's timeout or a failed start, which name the service's own command",
    ),
    (_RUNS, "_drive_run", "e"): (1, _LOAD_TEXT),
    (_RUNS, "_drive_run", "exc"): (1, "a PublishedSchemaError, whose text is fixed"),
    (_RUNS, "_fail_run_unexpected", "exc"): (1, _AROUND_A_CALL),
    (_RUNS, "_fail_run_unexpected", TRACEBACK): (1, _INFRASTRUCTURE),
    (_RUNS, "_fetch_inventory_internal", "exc"): (1, _UPSTREAM),
    (_RUNS, "_fetch_inventory_internal", "what"): (1, _WORDS),
    (_RUNS, "_log_failed_call", "error_msg"): (1, "the sandbox's own error: fixed text"),
    (_RUNS, "_log_failed_call", "exception_class"): (
        2,
        "the class name a run records (driver_sandbox.is_recordable_class_name)",
    ),
    (_RUNS, "run_driver_action", "method_kwargs"): (1, "the names of the arguments"),
    (_RUNS, "run_driver_action", "redacted"): (1, "the names of the context's keys"),
    (_FROZEN, "log_frozen_unsettled", "found.rows[layer]"): (2, _COUNTS),
    (_POLL, "_claim_and_fire", TRACEBACK): (1, _AROUND_A_CALL),
    (_POLL, "_seed_missing_status_rows", TRACEBACK): (1, _INFRASTRUCTURE),
    (_POLL, "_surface_crash", "exc"): (1, _INFRASTRUCTURE),
    (_POLL, "fire_poll", "exc"): (1, _UPSTREAM),
    (_POLL, "run_health_scheduler_loop", TRACEBACK): (1, _INFRASTRUCTURE),
    (_POLL, "run_tick", "stats['polls_deferred']"): (1, _COUNTS),
    (_POLL, "run_tick", "stats['polls_fired']"): (1, _COUNTS),
    (_POLL, "run_tick", "stats['rows_claimed']"): (1, _COUNTS),
    (_POLL, "run_tick", "stats['rows_due']"): (1, _COUNTS),
    (_POLL, "run_tick", "stats['rows_unregistered']"): (1, _COUNTS),
    ("services/l2_join_numbers.py", "drivable_joins", "reason"): (1, _WORDS),
    ("services/l2_join_numbers.py", "log_refused_join", "reason"): (1, _WORDS),
    ("services/l2_membership_service.py", "record_l2_failed", "left"): (1, _WORDS),
    ("services/ledger_live_key.py", "insert_live_row", "what"): (1, _WORDS),
    (_CONSUMER, "_apply_l3_adjacency", "load_error"): (1, _LOAD_TEXT),
    (_CONSUMER, "_consumer_loop", TRACEBACK): (1, _INFRASTRUCTURE),
    (_CONSUMER, "_hold_recipe", "retired"): (1, "true or false"),
    (_CONSUMER, "_l3_driver_supports_vrf", "exc"): (2, _LOAD_TEXT),
    (_CONSUMER, "_left_live", "args"): (1, "judged at each call"),
    (_CONSUMER, "_left_live", "message"): (1, "judged at each call"),
    (_CONSUMER, "_left_live", "reason"): (1, "judged at each call"),
    (_CONSUMER, "_log_definition_failed", "told"): (1, "judged at each call"),
    (_CONSUMER, "_log_keyed_destroy_failed", "reason"): (1, "judged at each call"),
    (_CONSUMER, "_maybe_post_provision_failure", TRACEBACK): (1, _INFRASTRUCTURE),
    (_CONSUMER, "_post_provision_result_best_effort", TRACEBACK): (1, _INFRASTRUCTURE),
    (_CONSUMER, "_provision_one_instance", "device_id"): (1, "the id inventory answered"),
    (_CONSUMER, "_provision_one_instance", "raise create.get('error')"): (
        1,
        "the sandbox's own error; a failure the recipe returned is not under this key",
    ),
    (_CONSUMER, "_publish_to_dlq", TRACEBACK): (1, _INFRASTRUCTURE),
    (_CONSUMER, "_reconcile_l3_adjacency", "reason"): (1, "the route gate's fixed reason"),
    (_CONSUMER, "_delete_freed_vlan", "exc"): (1, _UPSTREAM),
    (_CONSUMER, "_run_driver_with_retry", "exc"): (1, _AROUND_A_CALL),
    (_CONSUMER, "_run_driver_with_retry", TRACEBACK): (1, _AROUND_A_CALL),
    (_CONSUMER, "_run_recipe_step", "exc"): (1, _AROUND_A_CALL),
    (_CONSUMER, "_run_recipe_step", TRACEBACK): (1, _AROUND_A_CALL),
    (_CONSUMER, "_run_vlan_definition_op", "read_failure"): (1, "a pinned reason"),
    (_CONSUMER, "_run_vlan_definition_op", "reason"): (2, "a pinned reason, or " + _LOAD_TEXT),
    (_CONSUMER, "_teardown_attempt", "e"): (1, _LOAD_TEXT),
    (_CONSUMER, "_wiring_load_failure", "exc"): (1, _LOAD_TEXT),
    (_CONSUMER, "ensure_held", "step"): (1, _WORDS),
    (_CONSUMER, "handle_reservation_event", TRACEBACK): (1, _INFRASTRUCTURE),
    (_CONSUMER, "process_reservation_message", TRACEBACK): (3, _EVENT),
    (_CONSUMER, "stop_nats_consumer", TRACEBACK): (1, _INFRASTRUCTURE),
    ("services/owes_nothing.py", "_log_failed", "what"): (1, _WORDS),
    ("services/owes_nothing.py", "_settle", "because"): (1, _WORDS),
    ("services/owes_nothing.py", "record_unpaired_hops", "reason"): (1, "a pinned reason"),
    ("services/process_bound.py", "log_process_bound", "gap"): (2, _WORDS),
    ("services/process_bound.py", "log_process_bound", "shown"): (2, "a number, or its absence"),
    ("services/route_service.py", "record_route_reconcile_failed", "last_error"): (
        1,
        "judged at each call",
    ),
    ("services/wiring_lag_sweep.py", "run_wiring_lag_sweep", "stats"): (1, _COUNTS),
    (_RETRY, "_reattempt_l2_rows", "exc"): (1, _UPSTREAM),
    (_RETRY, "_reattempt_l3_rows", "exc"): (3, _UPSTREAM),
    (_RETRY, "_reattempt_rows", "exc"): (1, _UPSTREAM),
    (_RETRY, "_record_refusal", "reason"): (1, _WORDS),
    (_RETRY, "_standing_counts", TRACEBACK): (2, _INFRASTRUCTURE),
    (_RETRY, "_surface_crash", "exc"): (1, _INFRASTRUCTURE),
    (_RETRY, "run_wiring_retry_loop", TRACEBACK): (1, _INFRASTRUCTURE),
    (_RETRY, "run_wiring_retry_tick", TRACEBACK): (3, _EVENT),
    (_RETRY, "run_wiring_retry_tick", "stats"): (1, _COUNTS),
    ("services/wiring_settle.py", "settle_wiring_row", "outcome"): (2, _WORDS),
}

# Where the name `logger` is used for anything but a log call, and how often.
LOGGER_PASSED: dict[tuple[str, str], int] = {
    # to herd_common: the relay, the consumer's start, and the depth bound's one line
    ("main.py", "lifespan"): 2,
    (_CONSUMER, "start_nats_consumer"): 3,
    ("schemas/execution.py", "withhold_too_deep_input_params"): 1,
    # to frozen_wiring.log_frozen_unsettled, whose own log call is judged here
    (_RETRY, "_standing_counts"): 1,
}


def _last(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else None


def _called(node: ast.AST) -> str | None:
    return _last(node.func) if isinstance(node, ast.Call) else None


# An argument is named in a table as `ast.unparse` writes it, which is the same on every
# interpreter for a name, an attribute, and a subscript or a call of one. A formatted
# string, which two interpreters may write differently, is always taken apart by `_leaves`.


def _is_id(text: str) -> bool:
    last = text.rsplit(".", 1)[-1]
    if not text.replace(".", "").replace("_", "").isalnum():
        return False
    return last in ID_ENDINGS or last.endswith(tuple(f"_{end}" for end in ID_ENDINGS))


def _from_a_driver(node: ast.AST) -> bool:
    """Rule 4, for one node."""
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        return node.slice.value in RESULT_KEYS
    if isinstance(node, ast.Call):
        if _called(node) == "get" and node.args and isinstance(node.args[0], ast.Constant):
            return node.args[0].value in RESULT_KEYS
        return _called(node) in DRIVER_CALLS
    return isinstance(node, ast.Attribute) and node.attr in ("stdout", "stderr")


# What a value is built from without changing what it holds.
_WRAPPERS = {"str", "repr", "sorted", "list", "tuple", "set", "dict", "int", "join", "format"}
_BUILT = (
    ast.JoinedStr,
    ast.FormattedValue,
    ast.Dict,
    ast.List,
    ast.Tuple,
    ast.Set,
    ast.BoolOp,
    ast.BinOp,
    ast.Starred,
    ast.Await,
)


def _leaves(node: ast.expr):
    """The values `node` is built from that rule 1 does not pass."""
    if isinstance(node, ast.Constant):
        return
    if isinstance(node, ast.Name) and node.id.isupper():
        return
    if isinstance(node, ast.Attribute):
        if node.attr == "told" or _last(node.value) == "settings":
            return
        if node.attr == "__name__" and _called(node.value) == "type":
            return
    if isinstance(node, ast.Subscript) and _last(node.value) and _last(node.value).isupper():
        return
    called = _called(node)
    if called in TELLERS or called == "len":
        return
    if called in _WRAPPERS:
        inner = [*node.args, *(keyword.value for keyword in node.keywords)]
        if isinstance(node.func, ast.Attribute):
            inner.append(node.func.value)
    elif isinstance(node, ast.IfExp):
        inner = [node.body, node.orelse]
    elif isinstance(node, ast.NamedExpr):
        inner = [node.value]
    elif isinstance(node, ast.DictComp):
        inner = [node.key, node.value]
    elif isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp):
        inner = [node.elt]
    elif isinstance(node, _BUILT):
        inner = [kid for kid in ast.iter_child_nodes(node) if isinstance(kid, ast.expr)]
    else:
        yield node
        return
    for kid in inner:
        yield from _leaves(kid)


# A call of one of these on a name puts its arguments into what the name holds.
_FILLERS = {"append", "add", "extend", "insert", "update", "setdefault"}


def _bindings(function: ast.AST) -> dict[str, list[ast.expr | None]]:
    """Each name the function binds, with the values it binds it from; None is a binding
    whose value is not an expression this scan reads (a parameter, an exception)."""
    found: dict[str, list[ast.expr | None]] = {}

    def bind(target: ast.AST, value: ast.expr | None) -> None:
        for node in ast.walk(target):
            if isinstance(node, ast.Name):
                found.setdefault(node.id, []).append(value)

    for node in ast.walk(function):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                bind(target, node.value)
        elif isinstance(node, ast.AnnAssign | ast.AugAssign | ast.NamedExpr):
            bind(node.target, node.value)
        elif isinstance(node, ast.For | ast.AsyncFor | ast.comprehension):
            bind(node.target, node.iter)
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            bind(node.optional_vars, None)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            found.setdefault(node.name, []).append(None)
        elif isinstance(node, ast.arg):
            found.setdefault(node.arg, []).append(None)
        elif isinstance(node, ast.Call) and _called(node) in _FILLERS:
            if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                for value in [*node.args, *(keyword.value for keyword in node.keywords)]:
                    bind(node.func.value, value)
    return found


def _holds_driver_text(node: ast.expr, tainted: set[str]) -> bool:
    """Whether a value of `node` that rule 1 does not pass is read from a driver's result."""
    return any(
        _from_a_driver(inner) or (isinstance(inner, ast.Name) and inner.id in tainted)
        for leaf in _leaves(node)
        for inner in ast.walk(leaf)
    )


def _tainted(bindings: dict[str, list[ast.expr | None]]) -> set[str]:
    tainted: set[str] = set()
    while True:
        more = {
            name
            for name, values in bindings.items()
            if name not in tainted
            and any(value is not None and _holds_driver_text(value, tainted) for value in values)
        }
        if not more:
            return tainted
        tainted |= more


class _Function:
    def __init__(self, node: ast.AST, name: str):
        self.node, self.name = node, name
        self.bindings = _bindings(node)
        self.tainted = _tainted(self.bindings)

    def fine(self, leaf: ast.expr, seen: frozenset[str] = frozenset()) -> bool:
        text = ast.unparse(leaf)
        named = text in PLAIN or _is_id(text)
        if named and not isinstance(leaf, ast.Name):
            return True
        if _holds_driver_text(leaf, self.tainted):
            return False
        if named:
            return True
        if not isinstance(leaf, ast.Name) or leaf.id in seen:
            return False
        values = self.bindings.get(leaf.id)
        return bool(values) and all(
            value is not None
            and all(self.fine(inner, seen | {leaf.id}) for inner in _leaves(value))
            for value in values
        )


def _functions(tree: ast.Module):
    """Every function with the nodes that are its own, a nested function's left to it."""
    found = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
    for node in found:
        nested = {
            id(inner)
            for other in ast.walk(node)
            if other is not node and isinstance(other, ast.FunctionDef | ast.AsyncFunctionDef)
            for inner in ast.walk(other)
        }
        yield _Function(node, node.name), [n for n in ast.walk(node) if id(n) not in nested]
    inside = {id(inner) for node in found for inner in ast.walk(node)}
    yield _Function(tree, "<module>"), [n for n in ast.walk(tree) if id(n) not in inside]


def _is_log_call(node: ast.AST, aliases: set[str]) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Name):
        return node.func.id in aliases
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr in LEVELS
        and (_last(node.func.value) in LOGGERS or _called(node.func.value) == "getLogger")
    )


def _aliases(function: _Function) -> set[str]:
    """Names bound to a logger's method: `log = logger.info if rows else logger.debug`."""
    return {
        name
        for name, values in function.bindings.items()
        if any(
            isinstance(inner, ast.Attribute)
            and inner.attr in LEVELS
            and _last(inner.value) in LOGGERS
            for value in values
            if value is not None and not isinstance(value, ast.Call)
            for inner in ast.walk(value)
        )
    }


def _arguments(call: ast.Call):
    """What a log call is handed: its arguments, and TRACEBACK when it prints one."""
    yield from call.args
    for keyword in call.keywords:
        if keyword.arg != "exc_info":
            yield keyword.value
        elif not (isinstance(keyword.value, ast.Constant) and not keyword.value.value):
            yield TRACEBACK
    if _called(call) == "exception":
        yield TRACEBACK


_OTHER_OUTPUT = {"print", "print_exc", "print_exception", "print_stack", "print_tb", "warn"}


def _other_output(node: ast.AST, aliases: set[str]) -> bool:
    if not isinstance(node, ast.Call) or _is_log_call(node, aliases):
        return False
    if _called(node) in _OTHER_OUTPUT:
        return True
    return _called(node) == "write" and _last(getattr(node.func, "value", node)) in (
        "stdout",
        "stderr",
    )


def _other_logger(node: ast.AST) -> bool:
    """Whether `node` binds a logger to a name this scan does not follow."""
    if not isinstance(node, ast.Assign | ast.AnnAssign) or _called(node.value) != "getLogger":
        return False
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return any(_last(target) not in ("logger", "log") for target in targets)


def scan(source: str, module: str) -> tuple[Counter, Counter, list[str]]:
    """(the arguments rules 1 and 2 do not pass, by function; the other uses of `logger`, by
    function; what no table can allow)."""
    handed: Counter = Counter()
    passed: Counter = Counter()
    refused: list[str] = []
    for function, nodes in _functions(ast.parse(source)):
        aliases = _aliases(function)
        used = set()
        for node in nodes:
            if _is_log_call(node, aliases) or _called(node) in FORWARDERS:
                used.update(id(inner) for inner in ast.walk(node.func))
                forwarded = FORWARDERS.get(_called(node))
                for argument in node.args[forwarded] if forwarded else _arguments(node):
                    if argument is TRACEBACK:
                        handed[module, function.name, TRACEBACK] += 1
                        continue
                    held = {
                        ast.unparse(leaf) for leaf in _leaves(argument) if not function.fine(leaf)
                    }
                    handed.update((module, function.name, text) for text in held)
            elif isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                for argument in _arguments(node.exc):
                    for leaf in _leaves(argument) if argument is not TRACEBACK else ():
                        if _holds_driver_text(leaf, function.tainted):
                            handed[module, function.name, f"raise {ast.unparse(leaf)}"] += 1
            elif _other_output(node, aliases):
                refused.append(f"{module}:{node.lineno} writes past the logger")
            elif _other_logger(node):
                refused.append(f"{module}:{node.lineno} names a logger `logger` is not")
        for node in nodes:
            if not isinstance(node, ast.Name) or node.id != "logger" or id(node) in used:
                continue
            if isinstance(node.ctx, ast.Load) and not aliases:
                passed[module, function.name] += 1
    return handed, passed, refused


def _problems(found: Counter, allowed: dict, what: str) -> list[str]:
    problems = []
    for key in sorted({*found, *allowed}):
        expected = allowed.get(key, 0)
        if found[key] != expected:
            problems.append(f"{key}: {what} {found[key]} time(s), the table says {expected}")
    return problems


def _app_scan() -> tuple[Counter, Counter, list[str]]:
    handed: Counter = Counter()
    passed: Counter = Counter()
    refused: list[str] = []
    for path in sorted(APP.rglob("*.py")):
        module = path.relative_to(APP).as_posix()
        if module in IN_THE_CHILD:
            continue
        one = scan(path.read_text(encoding="utf-8"), module)
        handed, passed, refused = handed + one[0], passed + one[1], refused + one[2]
    return handed, passed, refused


def test_every_log_call_of_execution_is_handed_a_class_a_length_or_a_reviewed_value():
    handed, passed, refused = _app_scan()
    allowed = {key: count for key, (count, _why) in REVIEWED.items()}
    problems = [
        *_problems(handed, allowed, "a log call is handed it"),
        *_problems(passed, LOGGER_PASSED, "the logger is used for something else"),
        *refused,
    ]
    assert not problems, "\n".join(
        [
            "A log call of execution may hold a driver's class and length, never its text "
            "(CFG-SBX-13): pass the value through app/services/driver_text.py, or, when it "
            "is the service's own text, add it to REVIEWED with where it comes from.",
            *problems,
        ]
    )


def test_the_scan_reads_the_service_and_its_log_calls():
    """The floor under the scan: it finds the log calls a plain search finds."""
    calls = 0
    for path in APP.rglob("*.py"):
        if path.relative_to(APP).as_posix() in IN_THE_CHILD:
            continue
        for function, nodes in _functions(ast.parse(path.read_text(encoding="utf-8"))):
            calls += sum(_is_log_call(node, _aliases(function)) for node in nodes)
    assert calls > 250


def test_every_teller_and_forwarder_exists():
    defined = {
        node.name
        for path in APP.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    assert {*TELLERS, *FORWARDERS, *DRIVER_CALLS} <= defined | {"_created_instance_ref"}


def _handed(body: str) -> set[str]:
    source = "async def f(run, device_id, result, exc):\n" + "".join(
        f"    {line}\n" for line in body.splitlines()
    )
    handed, passed, refused = scan(source, "m.py")
    return {key[2] for key in handed} | {f"logger in {k[1]}" for k in passed} | set(refused)


@pytest.mark.parametrize(
    "body",
    [
        'logger.error("%s", result["stderr"])',
        'logger.error("%s", result.get("stderr"))',
        "logger.debug(f\"failed: {result['stdout']}\")",
        'logger.error("failed: " + done.stdout)',
        'logger.error("failed %r" % result["output"])',
        'logger.error("failed {}".format(result["output"]))',
        'logger.info("failed", extra={"output": result["output"]})',
        'logger.info("failed", extra={"seen": str(result)[:200]})',
        'logger.info("failed", extra={**result})',
        'logger.info("failed", extra={k: v for k, v in result.items()})',
        'logger.info("%s", [line for line in result["output"]])',
        'logger.error("%s", exc)',
        'logger.error("%s", str(exc))',
        'logger.error("%r", repr(exc))',
        'logger.error("failed", exc_info=True)',
        'logger.error("failed", exc_info=exc)',
        'logger.exception("failed")',
        'logger.log(40, "%s", result["output"])',
        'status = result["stderr"]\nlogger.error("%s", status)',
        'first = result["stderr"]\nport = first[:80]\nlogger.error("%s", port)',
        'run_id = (await _run_sandbox(device_id))\nlogger.error("%s", run_id)',
        'ok, attempt, err, last = await _run_driver_with_retry(run)\nlogger.error("%s", err)',
        'for port in result["output"]:\n    logger.error("%s", port)',
        'if port := result["output"]:\n    logger.error("%s", port)',
        'log = logger.info if run else logger.debug\nlog("%s", result["output"])',
        '_log_definition_failed("a", device_id, run, result["output"])',
        "raise RuntimeError(f\"failed: {result['output']}\")",
        'print(result["output"])',
        'sys.stderr.write(result["output"])',
        "traceback.print_exc()",
        'say = getattr(logger, "error")\nsay(result["output"])',
        'tell(logger, result["output"])',
        'seen = []\nseen.append(result["output"])\nlogger.error("%s", seen)',
        'extra = {}\nextra.update(result)\nlogger.error("failed", extra=extra)',
        'logging.error("%s", result["output"])',
        'logging.getLogger("x").error("%s", result["output"])',
        'say = logging.getLogger("x")\nsay.error("%s", result["output"])',
    ],
)
def test_a_log_call_handed_driver_text_is_found(body):
    assert _handed(body)


@pytest.mark.parametrize(
    "body",
    [
        'logger.error("run %s on %s", run.id, device_id)',
        'logger.error("%s", type(exc).__name__)',
        'logger.error("%s", failure_told(exc))',
        'logger.error("%s", length_told(result["stderr"]))',
        'logger.error("%d", len(result["stdout"]))',
        'logger.error("%s", field_data_problem(result).told)',
        'told = f"login failed: {returned_failure_told(result, None)}"\nlogger.error(told)',
        'logger.info("done", extra={"run_id": str(run.id), "port": port, "action": "done"})',
        'logger.info("done after %ss", settings.status_check_timeout_seconds)',
        'logger.info("%s", "left" if run else "gone")',
        'logger.error("failed", exc_info=False)',
        'log = logger.info if run else logger.debug\nlog("tick")',
        'run = await store(run, result["output"])\nlogger.info("stored %s", run.id)',
        'rows = []\nrows.append(run.id)\nlogger.info("%s", rows)',
        'log = logging.getLogger("x")\nlog.info("%s", run.id)',
        'raise RuntimeError(f"no run {run.id}") from exc',
        "task.exception()",
        'await resp.write(result["output"])',
    ],
)
def test_an_honest_log_call_is_left_alone(body):
    assert not _handed(body)


def test_a_call_added_beside_a_reviewed_one_and_an_entry_left_behind_are_both_named():
    found = Counter({("m.py", "f", "exc"): 2})
    assert _problems(found, {("m.py", "f", "exc"): 1}, "held")
    assert _problems(Counter(), {("m.py", "f", "exc"): 1}, "held")
    assert not _problems(found, {("m.py", "f", "exc"): 2}, "held")
