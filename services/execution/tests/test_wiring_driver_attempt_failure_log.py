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
the wiring paths retry, the device id read only from the builder-written context
entry, and a hostile failure result whose text must reach no part of any log record.
The reproduction through the VLAN definition path is in
`test_nats_consumer_vlan_definitions.py`.
"""

import copy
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


async def _run(sandbox, action="create_vlan", context=None, password_keys=frozenset()):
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
            # The line an attempt that raised has always logged, unchanged.
            lines.append(
                (
                    logging.WARNING,
                    f"Wiring driver call {action} raised SandboxCallRaised on attempt {n}"
                    f" of {WIRING_DRIVER_ATTEMPTS}: {raised_text(n)}",
                    {
                        "action": "wiring_driver_call_raised",
                        "driver_action": action,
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


def _context_with_device_id_rewritten() -> DriverContext:
    context = _context()
    context["HERD_device_id"] = "rewritten-after-build-7c1e"
    return context


@pytest.mark.parametrize(
    "context",
    [
        pytest.param(
            {"HERD_device_id": "plain-dict-entry-7c1e", "HERD_ip": "10.0.0.1"}, id="plain_dict"
        ),
        pytest.param(_context_with_device_id_rewritten(), id="rewritten_after_build"),
        pytest.param(DriverContext({"HERD_device_id": "unwritten-entry-7c1e"}), id="not_written"),
    ],
)
async def test_the_device_id_is_logged_only_from_the_entry_the_builder_wrote(context, caplog):
    """A context with no builder-written `HERD_device_id` (a plain dict, an entry
    rewritten after the builder returned, an entry the builder never wrote) logs the
    device id None: whatever value sits under that key is never logged in its place."""
    assert "HERD_device_id" not in getattr(context, "written", frozenset())
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await _run(ScriptedSandbox((RESULT_FAIL, OK)), context=context)

    (record,) = _records(caplog)
    assert (record.action, record.device_id, record.attempt) == (
        "wiring_driver_call_failed",
        None,
        1,
    )
    assert "7c1e" not in record.getMessage()


async def test_a_field_named_like_the_device_id_is_not_what_is_logged(caplog):
    """A device field spelled `device_id` is overwritten by the builder's own entry
    (WIRE-DRIVER-6), so the logged id is the device's, never the field's value."""
    context = _context(device_id="field-value-7c1e")
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await _run(ScriptedSandbox((SANDBOX_FAIL, OK)), context=context)

    (record,) = _records(caplog)
    assert record.device_id == str(DEVICE_ID)
    assert "7c1e" not in record.getMessage()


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
