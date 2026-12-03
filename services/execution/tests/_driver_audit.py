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
default applied, so a dropped keyword shows up as its default. Each success answers an
output naming its own action and call number, so a row that stored another call's
output, or none, cannot match.

`assert_runs_audit_calls` pairs each row with the sandbox calls made inside its
[started_at, completed_at] window for the same action and device, and checks the row
against the last of them (the wiring path retries a failed action, and the row
records the final attempt). It also checks that every sandbox call of an audited
action falls inside exactly one row's window: one row per action, none missing.
"""

from __future__ import annotations

import copy
import inspect
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from unittest.mock import patch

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


def failure_error(action: str) -> str:
    """The error text a failing call of `action` answers (the same on every attempt)."""
    return f"{action} refused by the device"


@dataclass
class SandboxCall:
    args: dict
    result: dict
    at: datetime

    @property
    def action(self) -> str:
        return self.args["action"]

    @property
    def device_id(self) -> str | None:
        return (self.args["context"] or {}).get("HERD_device_id")


class SandboxRecorder:
    """A stand-in for execute_driver_method that keeps every call whole.

    `fail` names the actions whose calls answer a sandbox failure, or is a predicate
    over the bound arguments. `transcript` is added to every successful result.
    """

    def __init__(self, fail=None, transcript=None):
        if fail is None:
            self._fail = lambda args: False
        elif callable(fail):
            self._fail = fail
        else:
            actions = set(fail)
            self._fail = lambda args: args["action"] in actions
        self._transcript = transcript
        self.calls: list[SandboxCall] = []

    def __call__(self, *args, **kwargs):
        bound = _SIGNATURE.bind(*args, **kwargs)
        bound.apply_defaults()
        recorded = copy.deepcopy(dict(bound.arguments))
        at = datetime.now(timezone.utc)
        n = len(self.calls) + 1
        action = recorded["action"]
        if self._fail(recorded):
            result = {
                "success": False,
                "output": None,
                "error": failure_error(action),
                "duration_ms": 100 + n,
            }
        else:
            result = {
                "success": True,
                "output": {"action": action, "call": n},
                "error": None,
                "duration_ms": 100 + n,
            }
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


def assert_run_matches_result(run: ExecutionRun, result: dict, *, duration: bool = False):
    """The row's outcome is the sandbox result's: SUCCESS with the JSON of its output
    and no error, or FAILED with its error and no output."""
    if result["success"]:
        expected = ("SUCCESS", json.dumps(result["output"]), None)
    else:
        expected = ("FAILED", None, result["error"])
    assert (run.status, run.output, run.error) == expected, run.action
    if duration:
        assert run.duration_ms == result["duration_ms"], run.action


def assert_runs_audit_calls(
    runs: list[ExecutionRun],
    recorder: SandboxRecorder,
    *,
    audited: set[str] | None = None,
    duration: bool = False,
) -> dict[uuid.UUID, list[SandboxCall]]:
    """Every row audits the calls in its window, and every call of an `audited` action
    (all actions when None) is audited by exactly one row. Returns the pairing."""
    pairing: dict[uuid.UUID, list[SandboxCall]] = {}
    for run in runs:
        calls = calls_within(run, recorder)
        assert calls, f"{run.action} run has no sandbox call inside its window"
        assert_run_matches_result(run, calls[-1].result, duration=duration)
        pairing[run.id] = calls
    for call in recorder.calls:
        if audited is not None and call.action not in audited:
            continue
        owners = [rid for rid, calls in pairing.items() if any(c is call for c in calls)]
        assert len(owners) == 1, f"{call.action} call audited by {len(owners)} rows"
    return pairing


def assert_sandbox_call(call: SandboxCall, **expected):
    """The named parameters of one sandbox call are exactly `expected`."""
    assert {k: call.args[k] for k in expected} == expected, call.action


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
