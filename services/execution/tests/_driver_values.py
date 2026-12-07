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
given with what a text column and an `integer` column store for it.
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
]
IDS = [case[0] for case in VALUE_CLASSES]
