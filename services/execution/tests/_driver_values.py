"""The sinks of a driver-produced value and the value classes, shared by
`test_driver_values_storable.py` (SQLite) and `test_driver_text_nul_live_pg.py`
(PostgreSQL), issue #1804.

The sinks were found by grep of the execution service's `app/` for every write of
what a driver child returned or wrote (its answer's `error`, its transcript, a
recipe's `instance_ref`):

- `execution_runs.error`: `run_driver_action`, `_run_recipe_step`, and the wiring
  runs, from `driver_result_failed`;
- `l1_connection_assignments.last_error`, `l2_port_assignments.last_error`,
  `route_assignments.last_error`: the wiring record writers, from
  `driver_result_failed` through `_run_driver_with_retry`;
- `execution_command_log.command`, `.response`, `.duration_ms`, `.exit_status`:
  `insert_command_log`, each value;
- `dynamic_instances.instance_ref`: `set_instance_ref` and `mark_active`, from
  `created_instance_ref`, stored only unchanged;
- `dynamic_instances.error`: `mark_active` writes only null, never a driver value;
- `execution_runs.output`: every run writer, as `json.dumps`, whose ASCII escapes
  store every value.

`SINKS` is those columns but `output`, which is stored as JSON; each value class is
given with what a text column and an `integer` column store for it. A text value
longer than a `varchar` width is cut after the last whole character or escape that
fits, so `CUT_AT_WIDTH` gives, by hand, what each such class is in each width; the
classes that put an escape at the width (`x` * 19 and a NUL at 20, and the 255
analogue), and those that fill a width exactly or pass it by one, fail an escape
done after the cut and a cut that splits an escape.
"""

import math

from app.models.dynamic_instance import DynamicInstance
from app.models.execution_command import ExecutionCommand
from app.models.execution_run import ExecutionRun
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from app.services.driver_sandbox import INTEGER_COLUMN_MAX, INTEGER_COLUMN_MIN

SINKS = [
    ExecutionRun.error,
    L1ConnectionAssignment.last_error,
    L2PortAssignment.last_error,
    RouteAssignment.last_error,
    DynamicInstance.error,
    DynamicInstance.instance_ref,
    ExecutionCommand.command,
    ExecutionCommand.response,
    ExecutionCommand.duration_ms,
    ExecutionCommand.exit_status,
]

# Every other text or integer column of the execution service's models, with the
# reason no driver-produced value reaches it (or reaches it only as JSON text, whose
# ASCII escapes store every value). A column in neither table fails
# `test_the_sinks_are_every_text_and_integer_column_a_driver_value_reaches`.
_STATUS = "a status the service sets"
_COUNTER = "a count the service keeps"
_PORT = "a port name a request or the wiring intent names, never a driver"
_AS_JSON = (
    "stored as `json.dumps` of what the driver returned, whose ASCII escapes store every value"
)
NOT_SINKS = {
    "device_health_status.last_status": _STATUS,
    "device_health_status.consecutive_failures": _COUNTER,
    "device_health_status.poll_tier": "the poll tier the scheduler assigns",
    "driver_cache.sha256": "the archive's SHA-256 as inventory reports it",
    "driver_cache.local_path": "a path the service builds under its own cache directory",
    "driver_cache.metadata_json": "the package's driver_metadata.json, stored as `json.dumps`",
    "driver_cache.config_schema_json": _AS_JSON + " (`extract_config_schema_json`)",
    "dynamic_instances.status": _STATUS,
    "execution_command_log.seq": "the row's place, which the service counts",
    "execution_runs.driver_sha256": "the driver archive's SHA-256",
    "execution_runs.action": "the action a request or an event names (CFG-EXEC-16)",
    "execution_runs.status": _STATUS,
    "execution_runs.output": _AS_JSON,
    "execution_runs.port_a": _PORT,
    "execution_runs.port_b": _PORT,
    "execution_runs.dedupe_key": "the NATS event's dedupe key",
    "execution_runs.initiator": "what started the run, a RunInitiator value the writer names",
    "execution_runs.duration_ms": "the run's duration, which the service measures",
    "l1_connection_assignments.port_a": _PORT,
    "l1_connection_assignments.port_b": _PORT,
    "l1_connection_assignments.status": _STATUS,
    "l1_connection_assignments.intended": _STATUS,
    "l1_connection_assignments.attempts": _COUNTER,
    "l1_connection_assignments.revision": _COUNTER,
    "l2_port_assignments.port": _PORT,
    "l2_port_assignments.intended": _STATUS,
    "l2_port_assignments.status": _STATUS,
    "l2_port_assignments.attempts": _COUNTER,
    "l2_port_assignments.revision": _COUNTER,
    "outbox.subject": "a NATS subject the service names in its own code",
    "outbox.attempts": _COUNTER,
    "reservation_wiring_state.last_applied_fork_version": "the fork version cabling sends",
    "route_assignments.status": _STATUS,
    "route_assignments.attempts": _COUNTER,
    "route_assignments.revision": _COUNTER,
    "route_assignments.intended": _STATUS,
    "vlan_assignments.vlan_id": "a VLAN id the wiring intent names",
    "vlan_assignments.status": _STATUS,
}

# (id, value, as stored in a text column, as stored in an integer column)
VALUE_CLASSES = [
    ("str", "show version", "show version", None),
    ("str-empty", "", "", None),
    ("str-nul", "a\x00b", "a\\u0000b", None),
    ("str-lone-surrogate", "a\ud800b", "a\\ud800b", None),
    ("str-surrogate-halves", chr(0xD83D) + chr(0xDE00), "\\ud83d\\ude00", None),
    ("str-non-ascii", "caf" + chr(0xE9), "caf" + chr(0xE9), None),
    ("dict", {"code": 7, "text": "x\x00\ud800"}, '{"code": 7, "text": "x\\u0000\\ud800"}', None),
    ("list", ["a", "\ud800"], '["a", "\\ud800"]', None),
    ("int", 7, "7", 7),
    ("int-min", INTEGER_COLUMN_MIN, str(INTEGER_COLUMN_MIN), INTEGER_COLUMN_MIN),
    ("int-max", INTEGER_COLUMN_MAX, str(INTEGER_COLUMN_MAX), INTEGER_COLUMN_MAX),
    ("int-past-range", INTEGER_COLUMN_MAX + 1, str(INTEGER_COLUMN_MAX + 1), None),
    ("int-below-range", INTEGER_COLUMN_MIN - 1, str(INTEGER_COLUMN_MIN - 1), None),
    ("float", 12.6, "12.6", 13),
    ("float-past-range", 2.5e9, "2500000000.0", None),
    ("float-nan", math.nan, "NaN", None),
    ("float-inf", math.inf, "Infinity", None),
    ("bool", True, "true", None),
    ("none", None, None, None),
    ("text-past-width", "x" * 300, "x" * 300, None),
    ("str-nul-at-20", "x" * 19 + "\x00", "x" * 19 + "\\u0000", None),
    ("str-surrogate-at-20", "x" * 19 + "\ud800", "x" * 19 + "\\ud800", None),
    ("str-nul-at-255", "x" * 254 + "\x00", "x" * 254 + "\\u0000", None),
    ("str-surrogate-at-255", "x" * 254 + "\ud800", "x" * 254 + "\\ud800", None),
    ("str-escape-fills-20", "x" * 14 + "\x00", "x" * 14 + "\\u0000", None),
    ("str-escape-one-past-20", "x" * 15 + "\x00", "x" * 15 + "\\u0000", None),
    ("str-escape-fills-255", "x" * 249 + "\x00", "x" * 249 + "\\u0000", None),
    ("str-escape-one-past-255", "x" * 250 + "\x00", "x" * 250 + "\\u0000", None),
    ("list-escape-at-20", ["x" * 13 + "\ud800"], '["' + "x" * 13 + '\\ud800"]', None),
    ("dict-non-ascii", {"k": "caf" + chr(0xE9)}, '{"k": "caf\\u00e9"}', None),
]
IDS = [case[0] for case in VALUE_CLASSES]

# (class, varchar width): what the class's text is in a column of that width, for each
# class whose text is longer than the width.
CUT_AT_WIDTH = {
    ("dict", 20): '{"code": 7, "text": ',
    ("text-past-width", 20): "x" * 20,
    ("text-past-width", 255): "x" * 255,
    ("str-nul-at-20", 20): "x" * 19,
    ("str-surrogate-at-20", 20): "x" * 19,
    ("str-nul-at-255", 20): "x" * 20,
    ("str-nul-at-255", 255): "x" * 254,
    ("str-surrogate-at-255", 20): "x" * 20,
    ("str-surrogate-at-255", 255): "x" * 254,
    ("str-escape-one-past-20", 20): "x" * 15,
    ("str-escape-fills-255", 20): "x" * 20,
    ("str-escape-one-past-255", 20): "x" * 20,
    ("str-escape-one-past-255", 255): "x" * 250,
    ("list-escape-at-20", 20): '["' + "x" * 13,
}


def text_at_width(case: str, as_text: str | None, width: int | None) -> str | None:
    """What a text column of `width` (None for `Text`) stores for the class `case`
    whose whole text is `as_text`."""
    if as_text is None or width is None or len(as_text) <= width:
        return as_text
    return CUT_AT_WIDTH[(case, width)]
