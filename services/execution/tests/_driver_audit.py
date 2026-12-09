"""One way to capture a whole driver sandbox call and to read the audit rows back.

Shared by the tests that pin the driver-action audit invariant: every driver action
the service runs writes one `ExecutionRun` row whose status, output, error,
started_at and completed_at match what the sandbox returned, and the sandbox is
called with the exact arguments the specification names (WIRE-DRIVER-5 in
`docs/specs/provisioning-and-wiring.md`; CFG-RUNSTATE-3 and CFG-RUNSTATE-4 in
`docs/specs/device-configuration.md`; OPS-POLL-7 in
`docs/specs/operations-and-observability.md`).

`SandboxRecorder` stands in for `driver_sandbox.execute_driver_method`. It binds every
call to the real function's signature, so a call missing a required argument raises
TypeError exactly as the real one would, and it keeps every parameter with its
default applied. `assert_sandbox_call` takes every parameter of the signature, written
out by the test, so a dropped, added, or changed keyword fails. Each answer names its
own call number: a success answers an output naming its action and call number (or an
empty output when the recorder is built with `empty_output=True`), and a failure
answers an error naming the call number, so a row that stored another attempt's output
or error, or none, cannot match. A raise is a `SandboxCallRaised` whose message holds
`RAISED_MARKER` and the call number; a row stores only its class name, so
`assert_text_stored_nowhere` reads every row the path could have written for the
marker.

`assert_runs_audit_calls` pairs each row with the sandbox calls made inside its
[started_at, completed_at] window for the same action and device, and checks the row
against the last of them (the wiring path retries a failed action, and the row
records the final attempt). It also checks that every sandbox call of an audited
action falls inside exactly one row's window: one row per action, none missing. Two
rows of one action whose windows touch at the same microsecond would read as one call
audited twice; no tie rule is taken, since a call can share either edge of its own
row's window at that resolution.

`record_extras` returns the `extra` fields of a log record, so a test can check that
an exception's text is in the record's message and not in those fields.

`FirstAttemptFails` wraps another stand-in so the first attempt of every driver call a
wiring path makes answers a sandbox failure and its retry gets the wrapped answer;
`failed_attempt_lines` reads back the `wiring_driver_call_failed` lines those failed
attempts log (WIRE-DRIVER-10), so a layer's test can check the device each line names.
"""

from __future__ import annotations

import copy
import inspect
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from unittest.mock import patch

from app.database import Base
from app.models.execution_run import ExecutionRun
from app.services.driver_sandbox import execute_driver_method
from sqlalchemy import select

# The acting user of every consumer and health-poll run, written out rather than read
# from the module under test.
NIL_USER = uuid.UUID("00000000-0000-0000-0000-000000000000")

# A template with one password-typed field, so the sandbox's password_keys and the
# row's redaction are both observable. The value is only ever a test literal.
SECRET_VALUE = "pw-literal-never-stored"
TEMPLATE_WITH_SECRET = {
    "id": "tmpl-1",
    "name": "Switch Template",
    "sections": [
        {
            "name": "Access",
            "fields": [
                {"key": "ip", "type": "string"},
                {"key": "password", "type": "password"},
            ],
        }
    ],
}
SECRET_KEYS = {"HERD_password"}

_SIGNATURE = inspect.signature(execute_driver_method)


def no_retry_backoff():
    """Patch the wiring retry's first sleep to zero (every later sleep is a multiple of
    it), so a failing action's three attempts take no wall-clock time. The attempt
    count is unchanged."""
    return patch("app.services.nats_consumer.WIRING_DRIVER_INITIAL_DELAY", 0.0)


def failure_error(action: str, call_number: int) -> str:
    """The error text the `call_number`-th sandbox call answers when it fails, so each
    attempt of a retried action answers a different error."""
    return f"{action} refused by the device on call {call_number}"


# A string no product code writes, carried in the message of every exception the
# recorder raises: it must reach no row, payload, or response.
RAISED_MARKER = "raised-message-marker-6d1f0b"


class SandboxCallRaised(Exception):
    """What the recorder raises: a class name no product code uses, so the class name a
    row stores can only have come from this raise."""


def raised_text(call_number: int) -> str:
    """The message of the exception the `call_number`-th sandbox call raises."""
    return f"{RAISED_MARKER} on call {call_number}"


# The error of a run whose sandbox call raised, written out: the wiring retry's
# (`_run_driver_with_retry`, WIRE-DRIVER-5) and a recipe step's (`_run_recipe_step`,
# DYN-CREATE-14), then the manual and health path's
# (`execution_service._fail_run_unexpected`, CFG-RUNSTATE-5).
DRIVER_RAISED_ERROR = "driver raised SandboxCallRaised"
RUN_RAISED_ERROR = "execution failed: SandboxCallRaised"


@dataclass
class SandboxCall:
    args: dict
    result: dict | None
    at: datetime
    raised: str | None = None

    @property
    def action(self) -> str:
        return self.args["action"]

    @property
    def device_id(self) -> str | None:
        return (self.args["context"] or {}).get("HERD_device_id")


def _matcher(spec):
    """None matches nothing, a callable is the predicate, else a set of actions."""
    if spec is None:
        return lambda args: False
    if callable(spec):
        return spec
    actions = set(spec)
    return lambda args: args["action"] in actions


class SandboxRecorder:
    """A stand-in for execute_driver_method that keeps every call whole.

    `fail` and `raises` each name the actions whose calls answer a sandbox failure or
    raise `SandboxCallRaised`, or are predicates over the bound arguments. `transcript` is
    added to every successful result. With `empty_output`, a success answers the
    output None. `outputs` maps an action to the output its successful calls answer
    in place of the default.
    """

    def __init__(
        self, fail=None, transcript=None, *, raises=None, empty_output=False, outputs=None
    ):
        self._fail = _matcher(fail)
        self._raises = _matcher(raises)
        self._transcript = transcript
        self._empty_output = empty_output
        self._outputs = dict(outputs or {})
        self.calls: list[SandboxCall] = []

    def __call__(self, *args, **kwargs):
        bound = _SIGNATURE.bind(*args, **kwargs)
        bound.apply_defaults()
        recorded = copy.deepcopy(dict(bound.arguments))
        at = datetime.now(timezone.utc)
        n = len(self.calls) + 1
        action = recorded["action"]
        if self._raises(recorded):
            self.calls.append(SandboxCall(recorded, None, at, raised_text(n)))
            raise SandboxCallRaised(raised_text(n))
        if self._fail(recorded):
            result = {
                "success": False,
                "output": None,
                "error": failure_error(action, n),
                "duration_ms": 100 + n,
            }
        else:
            result = {
                "success": True,
                "output": None if self._empty_output else {"action": action, "call": n},
                "error": None,
                "duration_ms": 100 + n,
            }
            if action in self._outputs:
                result["output"] = copy.deepcopy(self._outputs[action])
            if self._transcript is not None:
                result["transcript"] = copy.deepcopy(self._transcript)
        self.calls.append(SandboxCall(recorded, result, at))
        return copy.deepcopy(result)

    def of(self, action: str) -> list[SandboxCall]:
        return [c for c in self.calls if c.action == action]


def utc(value: datetime | None) -> datetime | None:
    """SQLite drops tzinfo on read; tag UTC for the comparison."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


async def read_runs(session_factory) -> list[ExecutionRun]:
    """Every ExecutionRun row, read back in a fresh session."""
    async with session_factory() as s:
        return list((await s.execute(select(ExecutionRun))).scalars().all())


def calls_within(run: ExecutionRun, recorder: SandboxRecorder) -> list[SandboxCall]:
    """The sandbox calls of the run's action on the run's device inside its window."""
    started, completed = utc(run.started_at), utc(run.completed_at)
    assert started is not None, f"{run.action} run has no started_at"
    assert completed is not None, f"{run.action} run has no completed_at"
    assert started <= completed, f"{run.action} run ends before it starts"
    return [
        c
        for c in recorder.calls
        if c.action == run.action
        and c.device_id == str(run.device_id)
        and started <= c.at <= completed
    ]


def assert_run_matches_call(
    run: ExecutionRun,
    call: SandboxCall,
    *,
    duration: bool = False,
    drops_empty_output: bool = False,
    raised_error: str = DRIVER_RAISED_ERROR,
):
    """The row's outcome is the call's: SUCCESS with the JSON of its output and no
    error (no output at all when the output is empty and the path drops an empty
    output), FAILED with its error and no output, or, for a call that raised, FAILED
    with `raised_error`, the class name of what was raised
    (`driver raised SandboxCallRaised` unless the path says otherwise)."""
    if call.raised is not None:
        expected = ("FAILED", None, raised_error)
    elif call.result["success"]:
        output = call.result["output"]
        stored = None if drops_empty_output and not output else json.dumps(output)
        expected = ("SUCCESS", stored, None)
    else:
        expected = ("FAILED", None, call.result["error"])
    assert (run.status, run.output, run.error) == expected, run.action
    if duration:
        expected_ms = None if call.raised is not None else call.result["duration_ms"]
        assert run.duration_ms == expected_ms, run.action


def assert_runs_audit_calls(
    runs: list[ExecutionRun],
    recorder: SandboxRecorder,
    *,
    audited: set[str] | None = None,
    duration: bool = False,
    drops_empty_output: frozenset[str] = frozenset(),
    raised_error: str = DRIVER_RAISED_ERROR,
) -> dict[uuid.UUID, list[SandboxCall]]:
    """Every row audits the calls in its window, and every call of an `audited` action
    (all actions when None) is audited by exactly one row. `drops_empty_output` names
    the actions whose path stores no output for an empty one; `raised_error` is the
    error the path stores for a call that raised. Returns the pairing."""
    pairing: dict[uuid.UUID, list[SandboxCall]] = {}
    for run in runs:
        calls = calls_within(run, recorder)
        assert calls, f"{run.action} run has no sandbox call inside its window"
        assert_run_matches_call(
            run,
            calls[-1],
            duration=duration,
            drops_empty_output=run.action in drops_empty_output,
            raised_error=raised_error,
        )
        pairing[run.id] = calls
    for call in recorder.calls:
        if audited is not None and call.action not in audited:
            continue
        owners = [rid for rid, calls in pairing.items() if any(c is call for c in calls)]
        assert len(owners) == 1, f"{call.action} call audited by {len(owners)} rows"
    return pairing


SANDBOX_PARAMETERS = frozenset(_SIGNATURE.parameters)


def assert_sandbox_call(call: SandboxCall, **expected):
    """One sandbox call is exactly `expected`, which names every parameter of
    execute_driver_method, defaults included, so any keyword the product drops, adds,
    or changes fails."""
    assert set(expected) == SANDBOX_PARAMETERS, sorted(SANDBOX_PARAMETERS ^ set(expected))
    assert call.args == expected, call.action


def redacted(context: dict) -> dict:
    """The context as an audit row stores it: the password field masked."""
    return {k: ("***REDACTED***" if k in SECRET_KEYS else v) for k, v in context.items()}


def run_input_params(
    context: dict, method_kwargs: dict | None = None, *, dry_run: bool = False
) -> dict:
    """A run's input_params: the redacted context, the arguments as sent (no test
    argument here is a credential, so nothing is masked), and the dry_run record."""
    params = redacted(context)
    if method_kwargs:
        params["method_kwargs"] = method_kwargs
        params["method_kwargs_redacted"] = False
    params["dry_run"] = dry_run
    return params


async def assert_text_stored_nowhere(session_factory, *bodies, text: str = RAISED_MARKER):
    """`text` is in no column of any row of any table the service owns (every run,
    command, wiring ledger, VLAN allocation, dynamic-instance, health, and outbox row:
    `Base.metadata`, read in a fresh session), nor in any of `bodies` (response bodies
    or results, compared as their JSON). The callers also check the rows the path wrote
    carry the class name, so the scan is not read over an empty database."""
    async with session_factory() as s:
        for table in Base.metadata.sorted_tables:
            for row in (await s.execute(select(table))).mappings().all():
                for column, value in row.items():
                    assert text not in json.dumps(value, default=str), f"{table.name}.{column}"
    for body in bodies:
        assert text not in json.dumps(body, default=str), body


# The attributes every LogRecord carries, plus the two a formatter adds; anything else
# on a record came from the log call's `extra`.
_STANDARD = set(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime"}


def record_extras(record: logging.LogRecord) -> dict:
    """The `extra` fields of a log record: every attribute a plain record lacks."""
    return {k: v for k, v in vars(record).items() if k not in _STANDARD}


class FirstAttemptFails:
    """A stand-in for execute_driver_method over `inner`, another stand-in.

    Calls are keyed by (action, `HERD_device_id` of the context, method kwargs). A
    call whose key has no failed attempt pending answers a sandbox failure, is appended
    to `failed` as (action, that device id), and leaves its key pending; the next call
    with that key, which is the wiring retry's next attempt, is answered by `inner` and
    clears it. So every driver call a wiring path makes, a second login of the same
    switch included, fails once and then gets `inner`'s answer, and the path goes on
    as `inner` alone would drive it. The device id kept is the context's, which the
    wiring paths build from the switch's id (`execution_service.build_context`); a
    test compares it with its own constants.
    """

    def __init__(self, inner):
        self._inner = inner
        self._pending: set = set()
        self.failed: list[tuple[str, str | None]] = []

    def __call__(self, driver_path, action, context, **kwargs):
        device_id = (context or {}).get("HERD_device_id")
        key = (action, device_id, json.dumps(kwargs.get("method_kwargs"), sort_keys=True))
        if key in self._pending:
            self._pending.discard(key)
        else:
            self._pending.add(key)
            self.failed.append((action, device_id))
            return {
                "success": False,
                "output": None,
                "error": f"{action} first attempt failed",
                "duration_ms": 1,
            }
        return self._inner(driver_path, action, context, **kwargs)


def failed_attempt_lines(records) -> list[tuple[str, object, int]]:
    """(driver_action, device_id, attempt) of every `wiring_driver_call_failed` record
    of the consumer's logger, in the order logged."""
    return [
        (r.driver_action, r.device_id, r.attempt)
        for r in records
        if r.name == "app.services.nats_consumer"
        and getattr(r, "action", None) == "wiring_driver_call_failed"
    ]
