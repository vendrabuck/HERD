"""Every wiring driver attempt that returns failure without raising logs one WARNING
(issue #1791, WIRE-DRIVER-10).

`_run_driver_with_retry` runs a wiring driver action up to WIRING_DRIVER_ATTEMPTS
times, and the action's run records only the last attempt. An attempt that raised has
always logged `wiring_driver_call_raised`; an attempt that returned failure (a sandbox
failure such as a timeout, or a driver result that reports failure) logged nothing, so
a `create_vlan` that landed on a timed-out first attempt and answered `created: false`
on its retry looked exactly like a VLAN the site owned. These tests drive the helper
with a scripted sandbox and enumerate the space: every sequence of attempt outcomes the
helper can run (a success, a returned failure of either kind, a raise), every action
the wiring paths retry, the device id taken from the caller's `device_id` argument and
never from the context, and a hostile failure result whose text must reach no part of
any log record. The reproduction through the VLAN definition path is in
`test_nats_consumer_vlan_definitions.py`; each layer's own test checks that the id its
call sites pass is the switch's (the L1, L2, L3, VLAN definition, and lost-join undo
tests that name WIRE-DRIVER-10 in their docstrings).
"""

import copy
import inspect
import itertools
import json
import logging
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.services.driver_sandbox import DriverContext
from app.services.execution_service import build_context
from app.services.nats_consumer import WIRING_DRIVER_ATTEMPTS, _run_driver_with_retry
from herd_common.logging import JSONFormatter

from tests._driver_audit import (
    DRIVER_RAISED_ERROR,
    SandboxCallRaised,
    no_retry_backoff,
    raised_text,
    record_extras,
)
from tests._port_clearance import cleared, under_a_step

LOGGER = "app.services.nats_consumer"
DEVICE_ID = uuid.UUID("5a5a5a5a-1111-4222-8333-444444444444")
RES_ID = uuid.UUID("6b6b6b6b-1111-4222-8333-444444444444")
USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")

# Every action a wiring path runs through `_run_driver_with_retry`.
RETRIED_ACTIONS = [
    "login",
    "connect_ports",
    "disconnect_ports",
    "create_vlan",
    "delete_vlan",
    "add_to_vlan",
    "remove_from_vlan",
    "configure_route",
    "remove_route",
    "logout",
]

OK = "ok"
SANDBOX_FAIL = "sandbox_fail"  # the sandbox's own success is false (a timeout, a signal)
RESULT_FAIL = "result_fail"  # the sandbox succeeded, the driver's output reports failure
RAISE = "raise"
NOT_OK = (SANDBOX_FAIL, RESULT_FAIL, RAISE)
RETURNED_FAILURE = (SANDBOX_FAIL, RESULT_FAIL)


def _all_sequences() -> list[tuple[str, ...]]:
    """Every sequence of attempt outcomes the helper can run: any not-ok outcomes, then
    a success that ends the call early, or WIRING_DRIVER_ATTEMPTS not-ok outcomes."""
    sequences = []
    for length in range(1, WIRING_DRIVER_ATTEMPTS + 1):
        for head in itertools.product(NOT_OK, repeat=length - 1):
            sequences.append((*head, OK))
    sequences.extend(itertools.product(NOT_OK, repeat=WIRING_DRIVER_ATTEMPTS))
    return sequences


SEQUENCES = _all_sequences()


def _result(kind: str, n: int) -> dict:
    if kind == OK:
        return {"success": True, "output": {"result": True}, "error": None, "duration_ms": n}
    if kind == SANDBOX_FAIL:
        return {
            "success": False,
            "output": None,
            "error": f"Execution timed out after 30s on call {n}",
            "duration_ms": n,
        }
    return {
        "success": True,
        "output": {"success": False, "error": f"refused on call {n}"},
        "error": None,
        "duration_ms": n,
    }


class ScriptedSandbox:
    """A stand-in for `execute_driver_method` that answers its n-th call with the n-th
    outcome of the script, or with `results[n]` when given."""

    def __init__(self, script, results=None):
        self.script = list(script)
        self.results = results
        self.calls = 0

    def __call__(self, driver_path, action, context, **kwargs):
        self.calls += 1
        n = self.calls
        kind = self.script[n - 1]
        if kind == RAISE:
            raise SandboxCallRaised(raised_text(n))
        if self.results is not None:
            return copy.deepcopy(self.results[n - 1])
        return _result(kind, n)


def _context(**field_data) -> DriverContext:
    device = {"name": "switch-a", "connection_type": "Layer 2 Switch", "field_data": field_data}
    return build_context(device, DEVICE_ID, USER_ID, RES_ID)


async def _run(
    sandbox, action="create_vlan", context=None, password_keys=frozenset(), device_id=DEVICE_ID
):
    with (
        no_retry_backoff(),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=sandbox),
        patch(
            "app.services.nats_consumer._prepare_driver_dependencies",
            new=AsyncMock(return_value="disabled"),
        ),
    ):
        return await _run_driver_with_retry(
            "/tmp/driver",
            action,
            _context() if context is None else context,
            set(password_keys),
            method_kwargs={"vlan_id": 100},
            device_id=device_id,
            # The ports these calls name: none, so a port action is cleared for none.
            clearance=cleared(action, device_id),
            step=under_a_step(action, device_id),
        )


def _records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER]


def _expected_lines(sequence, action, device_id=str(DEVICE_ID)):
    """(level, message, extras) of every record the sequence must log, in order."""
    lines = []
    for n, kind in enumerate(sequence, start=1):
        if kind in RETURNED_FAILURE:
            lines.append(
                (
                    logging.WARNING,
                    f"Wiring driver call {action} on device {device_id} returned failure"
                    f" on attempt {n} of {WIRING_DRIVER_ATTEMPTS}",
                    {
                        "action": "wiring_driver_call_failed",
                        "driver_action": action,
                        "device_id": device_id,
                        "attempt": n,
                    },
                )
            )
        elif kind == RAISE:
            # The line an attempt that raised has always logged, with the device id
            # added (issue #1791); nothing else of it changed.
            lines.append(
                (
                    logging.WARNING,
                    f"Wiring driver call {action} raised SandboxCallRaised on attempt {n}"
                    f" of {WIRING_DRIVER_ATTEMPTS}: {raised_text(n)}",
                    {
                        "action": "wiring_driver_call_raised",
                        "driver_action": action,
                        "device_id": device_id,
                        "attempt": n,
                        "error_class": "SandboxCallRaised",
                    },
                )
            )
    return lines


def _observed_lines(caplog):
    return [(r.levelno, r.getMessage(), record_extras(r)) for r in _records(caplog)]


@pytest.mark.parametrize("sequence", SEQUENCES, ids=["-".join(s) for s in SEQUENCES])
async def test_each_attempt_that_returned_failure_logs_one_warning(sequence, caplog):
    """Over every sequence of attempt outcomes: each attempt that returned failure, of
    either kind and the last attempt included, logs exactly one
    `wiring_driver_call_failed` WARNING; each attempt that raised logs the unchanged
    `wiring_driver_call_raised` line and no second one; a successful attempt logs
    nothing. The helper's answer is unchanged."""
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        ok, attempts, err, result = await _run(ScriptedSandbox(sequence))

    assert _observed_lines(caplog) == _expected_lines(sequence, "create_vlan")
    raised = [r for r in _records(caplog) if r.action == "wiring_driver_call_raised"]
    assert all(r.exc_info and r.exc_info[0] is SandboxCallRaised for r in raised)
    failed = [r for r in _records(caplog) if r.action == "wiring_driver_call_failed"]
    assert all(r.exc_info is None for r in failed)

    last = sequence[-1]
    assert (ok, attempts) == (last == OK, len(sequence))
    if last == OK:
        assert (err, result) == (None, _result(OK, len(sequence)))
    elif last == RAISE:
        assert (err, result) == (DRIVER_RAISED_ERROR, None)
    else:
        assert result == _result(last, len(sequence))
        assert err == (result["error"] if last == SANDBOX_FAIL else result["output"]["error"])


@pytest.mark.parametrize("action", RETRIED_ACTIONS)
async def test_every_retried_action_logs_its_returned_failures(action, caplog):
    """The line names the action it was logged for, whichever wiring action ran: a
    returned failure of each kind and a raise, the last attempt failing too."""
    sequence = (RESULT_FAIL, RAISE, SANDBOX_FAIL)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        ok, attempts, _err, _last = await _run(ScriptedSandbox(sequence), action=action)

    assert (ok, attempts) == (False, WIRING_DRIVER_ATTEMPTS)
    assert _observed_lines(caplog) == _expected_lines(sequence, action)


def test_the_device_id_is_a_required_keyword_only_argument():
    """A call site cannot leave the device id out or pass it by position: the parameter
    is keyword-only with no default, so a call without it raises TypeError before any
    attempt runs."""
    param = inspect.signature(_run_driver_with_retry).parameters["device_id"]
    assert (param.kind, param.default, param.annotation) == (
        inspect.Parameter.KEYWORD_ONLY,
        inspect.Parameter.empty,
        uuid.UUID,
    )


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(
            lambda: _run_driver_with_retry("/tmp/driver", "login", {}, set()), id="left_out"
        ),
        pytest.param(
            lambda: _run_driver_with_retry("/tmp/driver", "login", {}, set(), None, DEVICE_ID),
            id="by_position",
        ),
    ],
)
async def test_a_call_without_the_device_id_keyword_runs_no_attempt(call):
    """Left out, or given by position, the device id fails the call with TypeError
    before the sandbox is reached."""
    sandbox = ScriptedSandbox((OK,))
    with (
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=sandbox),
        pytest.raises(TypeError, match="device_id|positional"),
    ):
        await call()
    assert sandbox.calls == 0


# A context entry under the device id key that is not the switch's id, with a newline
# so a forged second log line would show.
FORGED_ID = "forged-device-id-3e9a\nWARNING forged line"


def _forged_written() -> DriverContext:
    """The builder's context with its own entry replaced by a forged one that is still
    listed in `written`, as a builder that wrote a wrong value would leave it."""
    built = _context()
    return DriverContext({**built, "HERD_device_id": FORGED_ID}, written=built.written)


def _forged_after_build() -> DriverContext:
    context = _context()
    context["HERD_device_id"] = FORGED_ID
    return context


HOSTILE_CONTEXTS = [
    pytest.param(_forged_written, id="forged_written"),
    pytest.param(_forged_after_build, id="forged_after_build"),
    pytest.param(lambda: {**_context(), "HERD_device_id": FORGED_ID}, id="forged_plain_dict"),
    pytest.param(lambda: _context().copy(), id="copied_plain_dict"),
    pytest.param(lambda: {"HERD_ip": "10.0.0.1"}, id="no_device_id_entry"),
]


@pytest.mark.parametrize("make_context", HOSTILE_CONTEXTS)
async def test_the_context_changes_nothing_in_either_line(make_context, caplog):
    """The device id is the caller's argument alone: whatever the context holds under
    `HERD_device_id` (a forged value with a newline, listed in `written` or not, in a
    `DriverContext` or a plain dict, a copied context, or no entry at all), both lines
    are exactly the lines the builder's own context gives, naming the device passed."""
    sequence = (RESULT_FAIL, RAISE, SANDBOX_FAIL)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await _run(ScriptedSandbox(sequence))
    baseline = _observed_lines(caplog)
    caplog.clear()

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await _run(ScriptedSandbox(sequence), context=make_context())

    assert _observed_lines(caplog) == baseline == _expected_lines(sequence, "create_vlan")
    formatter = JSONFormatter("execution")
    for record in _records(caplog):
        assert record.device_id == str(DEVICE_ID)
        assert "forged" not in json.dumps(record.args, default=str)
        assert "forged" not in json.dumps(record_extras(record), default=str)
        assert "forged" not in formatter.format(record)


HOSTILE = "hostile-driver-text-91d4"
HOSTILE_SECRET = "hostile-credential-value-91d4"


def _hostile(kind: str) -> dict:
    """A failure result with the marker in every field, nested ones included."""
    text = {"error": HOSTILE, "detail": HOSTILE, "created": HOSTILE, HOSTILE: HOSTILE}
    if kind == SANDBOX_FAIL:
        return {
            "success": False,
            "output": dict(text),
            "error": HOSTILE,
            "duration_ms": HOSTILE,
            "transcript": [HOSTILE],
            HOSTILE: HOSTILE,
        }
    return {
        "success": True,
        "output": {"success": False, **text},
        "error": HOSTILE,
        "duration_ms": HOSTILE,
        "transcript": [HOSTILE],
        HOSTILE: HOSTILE,
    }


@pytest.mark.parametrize("kind", RETURNED_FAILURE)
@pytest.mark.parametrize("finally_ok", [False, True], ids=["all_fail", "then_ok"])
async def test_no_driver_or_device_text_reaches_the_log_record(kind, finally_ok, caplog):
    """A failure result carrying driver text in every field, and a context carrying
    device text in its name and fields and a credential, reach no part of any log
    record: not its message, its arguments, any extra attribute, nor the JSON line the
    service formatter writes. The helper did read the result (its error is the
    marker), so the scan is not read over text the product never saw."""
    script = [kind] * WIRING_DRIVER_ATTEMPTS
    if finally_ok:
        script[-1] = OK
    results = [_hostile(kind)] * WIRING_DRIVER_ATTEMPTS
    results[-1] = _result(OK, WIRING_DRIVER_ATTEMPTS) if finally_ok else results[-1]
    device = {
        "name": HOSTILE,
        "connection_type": "Layer 2 Switch",
        "field_data": {"ip": HOSTILE, "password": HOSTILE_SECRET},
    }
    context = build_context(device, DEVICE_ID, USER_ID, RES_ID)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        ok, _attempts, err, _last = await _run(
            ScriptedSandbox(script, results), context=context, password_keys={"HERD_password"}
        )

    assert ok is finally_ok
    if not finally_ok:
        assert err == HOSTILE, "the helper read the hostile result"
    records = _records(caplog)
    expected = WIRING_DRIVER_ATTEMPTS - 1 if finally_ok else WIRING_DRIVER_ATTEMPTS
    assert [r.action for r in records] == ["wiring_driver_call_failed"] * expected
    formatter = JSONFormatter("execution")
    for record in records:
        for text in (HOSTILE, HOSTILE_SECRET):
            assert text not in record.getMessage()
            assert text not in json.dumps(record.args, default=str)
            assert text not in json.dumps(record_extras(record), default=str)
            assert text not in formatter.format(record)
        assert record.exc_info is None
        assert set(record_extras(record)) == {"action", "driver_action", "device_id", "attempt"}
