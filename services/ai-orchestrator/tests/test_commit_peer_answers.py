"""What a commit does with an answer of another service it cannot use, step by step
(issue #2220): AI-COMMIT-6, AI-COMMIT-8, AI-COMMIT-9, AI-COMMIT-11, and AI-COMMIT-17.

Each case goes through the real route. The rule: before the booking an unusable answer is
that step's refusal, with fixed words, and the topology is deleted once its id is known;
after a booking whose answer was read the reservation stands. A booking whose answer cannot
be read is told by what became of the topology's delete.
"""

import httpx
import pytest

from tests._commit_route import RESERVATION_ID, RUN_ID, TOPOLOGY_ID, commit, commit_body, foreign_id
from tests._json_depth import deep_array, past_the_parser_here


def _deep() -> bytes:
    return b'{"detail": "x", "k": ' + past_the_parser_here(deep_array) + b"}"


# Each body no step can use, and its `herd_common.upstream_body` reason. Built when the
# test runs: the deep one is measured there.
UNUSABLE = {
    "not json": (lambda: b"<html>busy</html>", "not_json"),
    "empty": (lambda: b"", "not_json"),
    "not utf-8": (lambda: b'{"id": "\xff"}', "not_json"),
    "a lone surrogate": (lambda: b'{"id": "\\ud800", "status": "SUCCESS"}', "not_json"),
    "too deep": (_deep, "too_deep"),
    "a string": (lambda: b'"SUCCESS"', "wrong_type"),
    "null": (lambda: b"null", "wrong_type"),
}
AN_OBJECT_IS_NEEDED = {**UNUSABLE, "a list": (lambda: b"[]", "wrong_type")}


def _extra(caplog, event: str) -> dict:
    [record] = [r for r in caplog.records if r.msg == event]
    assert record.exc_info is None
    return {k: getattr(record, k) for k in ("status_code", "reason")}


# --- The port read, before anything is written -------------------------------------

BAD_PORTS = {
    **UNUSABLE,
    "an object": (lambda: {"items": []}, "wrong_type"),
    "a port that is not an object": (lambda: ["eth1"], "wrong_field"),
    "a port with no name": (
        lambda: [{"id": "00000000-0000-4000-8000-000000000001"}],
        "wrong_field",
    ),
    "a port whose name is not text": (
        lambda: [{"id": "00000000-0000-4000-8000-000000000001", "name": 7}],
        "wrong_field",
    ),
    "a port with no id": (lambda: [{"name": "eth1"}], "wrong_field"),
    "a port whose id is not one": (lambda: [{"id": "p-1", "name": "eth1"}], "wrong_field"),
}


@pytest.mark.parametrize("case", sorted(BAD_PORTS))
async def test_a_port_list_it_cannot_use_fails_the_commit_before_any_write(caplog, case):
    """Never read as "no ports", which would drop the attachment the person accepted."""
    body, reason = BAD_PORTS[case]
    with caplog.at_level("WARNING"):
        resp, called = await commit({"ports": (200, body())})
    assert resp.status_code == 503, resp.text
    assert resp.json() == {
        "detail": "Failed to fetch ports for fw-a: inventory's answer could not be read"
    }
    assert called == ["devices", "ports"]
    assert _extra(caplog, "ai_commit_device_ports_fetch_failed") == {
        "status_code": 200,
        "reason": reason,
    }


async def test_a_port_named_with_a_superscript_digit_is_still_ordered():
    """`"\u00b2".isdigit()` is true and `int("\u00b2")` raises: the sort reads decimal digits."""
    ports = [
        {"id": "00000000-0000-4000-8000-000000000001", "name": "\u00b2"},
        {"id": "00000000-0000-4000-8000-000000000002", "name": "1"},
    ]
    resp, _called = await commit({"ports": (200, ports)})
    assert resp.status_code == 200, resp.text


# --- The topology create -----------------------------------------------------------

BAD_IDS = {
    **AN_OBJECT_IS_NEEDED,
    "no id": (lambda: {}, "wrong_field"),
    "an id that is not text": (lambda: {"id": 7}, "wrong_field"),
    "an id that is not a uuid": (lambda: {"id": "../x"}, "wrong_field"),
}


@pytest.mark.parametrize("case", sorted(BAD_IDS))
async def test_a_topology_answer_it_cannot_read_is_a_502_that_says_what_may_be_left(caplog, case):
    body, reason = BAD_IDS[case]
    with caplog.at_level("WARNING"):
        resp, called = await commit({"create": (201, body())})
    assert resp.status_code == 502, resp.text
    assert resp.json() == {
        "detail": (
            "Failed to create topology: cabling's answer could not be read. Nothing was "
            'booked; an empty topology named "AI proposal test" may be left in your topologies.'
        )
    }
    assert called == ["devices", "ports", "create"]
    assert _extra(caplog, "ai_commit_topology_answer_unreadable") == {
        "status_code": 201,
        "reason": reason,
    }


# --- The save, whose answer is not read -------------------------------------------


@pytest.mark.parametrize("case", sorted(AN_OBJECT_IS_NEEDED))
async def test_a_save_is_judged_by_its_status_alone(case):
    body, _reason = AN_OBJECT_IS_NEEDED[case]
    resp, called = await commit({"save": (200, body())})
    assert resp.status_code == 200, resp.text
    assert "rollback" not in called


# --- The wiring check --------------------------------------------------------------

_EDGE = {"edge_id": "e", "source_device_id": None, "target_device_id": None, "reason": "no_path"}


def _invalid(**overrides):
    return lambda: {"valid": False, "invalid_edges": [{**_EDGE, **overrides}]}


_NOT_JSON = "response body was not JSON"
_NO_VALID = "response had no boolean 'valid' field"
_UNREADABLE = "response body could not be read"
BAD_CHECKS = {
    "not json": (lambda: b"<html>busy</html>", _NOT_JSON),
    "a lone surrogate": (lambda: b'{"valid": true, "k": "\\ud800"}', _NOT_JSON),
    "too deep": (_deep, _UNREADABLE),
    "a list": (lambda: [], _NO_VALID),
    "no valid": (lambda: {}, _NO_VALID),
    "valid that is not a boolean": (lambda: {"valid": "true"}, _NO_VALID),
    "no lines": (lambda: {"valid": False}, _UNREADABLE),
    "lines that are not a list": (lambda: {"valid": False, "invalid_edges": {}}, _UNREADABLE),
    "a line that is not an object": (
        lambda: {"valid": False, "invalid_edges": ["x"]},
        _UNREADABLE,
    ),
    "a device id that is not text": (_invalid(source_device_id=["x"]), _UNREADABLE),
    "a target id that is not text": (_invalid(target_device_id=7), _UNREADABLE),
    "no line id": (_invalid(edge_id=None), _UNREADABLE),
    "no reason": (_invalid(reason=None), _UNREADABLE),
    "a reason that holds an id": (_invalid(reason=f"{foreign_id()} is gone"), _UNREADABLE),
}


@pytest.mark.parametrize("case", sorted(BAD_CHECKS))
async def test_a_wiring_check_it_cannot_read_is_a_503_and_books_nothing(case):
    body, words = BAD_CHECKS[case]
    resp, called = await commit({"validate": (200, body())})
    assert resp.status_code == 503, resp.text
    assert resp.json() == {"detail": f"Failed to validate topology wireability: {words}"}
    assert called == ["devices", "ports", "create", "save", "validate", "rollback"]


# --- The booking ------------------------------------------------------------------

# What the commit says by what became of the topology's delete (AI-COMMIT-11).
_BOOKED = (
    "The reservation was booked, but reservations' answer could not be read. The "
    'reservation and its topology "AI proposal test" were kept; look for them on the '
    "Reservations page before you commit again."
)
_NOT_BOOKED = (
    "Failed to create reservation: reservations' answer could not be read. Nothing was "
    "booked and nothing was kept; you can commit again."
)
_MAYBE_BOOKED = (
    "The reservation may have been booked: reservations' answer could not be read, and "
    'HERD could not check. A topology named "AI proposal test" may be left; look on the '
    "Reservations page before you commit again."
)
_UNAPPLIED = " No device configuration was applied."
_HELD = {"detail": {"error": "topology_in_use", "reservation_ids": [RESERVATION_ID]}}

# Each answer of the delete: the outcome logged, the sentence, and whether that sentence is
# followed by the one about configurations when they were asked for.
DELETES = {
    "held by a reservation": ((409, _HELD), "booked", _BOOKED, True),
    "deleted": ((204, None), "not_booked", _NOT_BOOKED, False),
    "no answer": (httpx.ReadTimeout("slow"), "unknown", _MAYBE_BOOKED, True),
    "unreachable": (httpx.ConnectError("down"), "unknown", _MAYBE_BOOKED, True),
    "could not verify": (
        (503, {"detail": "Could not verify topology is not in use"}),
        "unknown",
        _MAYBE_BOOKED,
        True,
    ),
    "a 409 for another reason": ((409, {"detail": "busy"}), "unknown", _MAYBE_BOOKED, True),
    "a 409 of another error": (
        (409, {"detail": {"error": "topology_changed"}}),
        "unknown",
        _MAYBE_BOOKED,
        True,
    ),
    "a 409 that is not json": ((409, b"<html>busy</html>"), "unknown", _MAYBE_BOOKED, True),
    "the held body with another status": ((500, _HELD), "unknown", _MAYBE_BOOKED, True),
    "not found": ((404, {"detail": "Topology not found"}), "unknown", _MAYBE_BOOKED, True),
    "a 200 cabling does not send": ((200, b"<html>ok</html>"), "unknown", _MAYBE_BOOKED, True),
}


async def _unreadable_booking(caplog, booked, delete: str, applies: bool) -> None:
    """Commit with that booking answer and that delete answer, and check the whole outcome."""
    answered, outcome, text, says_unapplied = DELETES[delete]
    with caplog.at_level("WARNING"):
        resp, called = await commit(
            {"book": booked, "rollback": answered}, body=commit_body(apply_configs=applies)
        )
    assert resp.status_code == 502, resp.text
    assert resp.json() == {"detail": text + (_UNAPPLIED if applies and says_unapplied else "")}
    assert called == ["devices", "ports", "create", "save", "validate", "book", "rollback"]
    [record] = [r for r in caplog.records if r.msg == "ai_commit_booking_answer_unreadable"]
    assert (record.status_code, record.outcome) == (booked[0], outcome)


@pytest.mark.parametrize("applies", [True, False], ids=["with configs", "without configs"])
@pytest.mark.parametrize("delete", sorted(DELETES))
async def test_an_unreadable_booking_is_told_by_what_became_of_the_delete(caplog, delete, applies):
    """Cabling refuses the delete while a reservation holds the topology, so its answer says
    whether the booking exists; with no id to push for, no configuration is ever sent."""
    await _unreadable_booking(caplog, (201, b"<html>busy</html>"), delete, applies)


@pytest.mark.parametrize("delete", ["held by a reservation", "deleted", "could not verify"])
@pytest.mark.parametrize("status", [200, 201, 202, 204, 206])
async def test_every_success_status_with_no_usable_body_is_judged_by_the_delete(
    caplog, status, delete
):
    await _unreadable_booking(caplog, (status, None), delete, True)


@pytest.mark.parametrize("case", sorted(BAD_IDS))
async def test_a_booked_answer_it_cannot_read_keeps_the_booking_and_says_so(caplog, case):
    body, reason = BAD_IDS[case]
    await _unreadable_booking(caplog, (201, body()), "held by a reservation", True)
    assert _extra(caplog, "ai_commit_booking_answer_unreadable") == {
        "status_code": 201,
        "reason": reason,
    }


async def test_a_redirect_is_neither_a_success_nor_a_status_to_relay():
    """No service answers one. Whether the save was stored does not matter: its topology is
    deleted, and the commit answers 502."""
    resp, called = await commit({"save": (307, None)})
    assert resp.status_code == 502, resp.text
    assert resp.json() == {
        "detail": "Failed to save canvas: the reason cannot be shown here (HTTP 307)"
    }
    assert called == ["devices", "ports", "create", "save", "rollback"]


async def test_a_redirect_of_the_wiring_check_is_no_answer_to_it():
    resp, called = await commit({"validate": (307, None)})
    assert resp.status_code == 503, resp.text
    assert resp.json() == {
        "detail": "Failed to validate topology wireability: cabling answered HTTP 307"
    }
    assert called == ["devices", "ports", "create", "save", "validate", "rollback"]


# --- A refusal keeps its status whatever its body ----------------------------------


# A 5xx of the wiring check is answered with its own fixed words, its body unread, and one
# of the topology create is no refusal (test_commit_lost_answers.py).
_REFUSALS = [
    (step, prefix, status)
    for step, prefix in (
        ("create", "Failed to create topology"),
        ("save", "Failed to save canvas"),
        ("validate", "Failed to validate topology"),
        ("book", "Failed to create reservation"),
    )
    for status in (409, 422, 503)
    if status != 503 or step not in ("create", "validate")
]


@pytest.mark.parametrize("case", sorted(AN_OBJECT_IS_NEEDED))
@pytest.mark.parametrize(("step", "prefix", "status"), _REFUSALS)
async def test_a_refusal_it_cannot_read_keeps_its_status(caplog, step, prefix, status, case):
    body, reason = AN_OBJECT_IS_NEEDED[case]
    with caplog.at_level("WARNING"):
        resp, called = await commit({step: (status, body())})
    assert resp.status_code == status, resp.text
    assert resp.json() == {"detail": f"{prefix}: the reason cannot be shown here (HTTP {status})"}
    assert ("rollback" in called) is (step != "create")
    assert _extra(caplog, "ai_commit_refusal_unreadable") == {
        "status_code": status,
        "reason": reason,
    }


# --- The configuration push, after the booking --------------------------------------

BAD_RUNS = {
    **AN_OBJECT_IS_NEEDED,
    "no status": (lambda: {"id": RUN_ID}, "wrong_field"),
    "a status that is not text": (lambda: {"id": RUN_ID, "status": True}, "wrong_field"),
    "an error that is not text": (
        lambda: {"id": RUN_ID, "status": "FAILED", "error": {"k": "v"}},
        "wrong_field",
    ),
    "a run id that is not text": (lambda: {"id": 7, "status": "SUCCESS"}, "wrong_field"),
    "a run id that is not one": (lambda: {"id": "x", "status": "SUCCESS"}, "wrong_field"),
}


def _the_booking_stands(resp, called) -> dict:
    """The commit answered 200 with both ids; returns the pushed device's result."""
    assert resp.status_code == 200, resp.text
    answered = resp.json()
    assert (answered["topology_id"], answered["reservation_id"]) == (TOPOLOGY_ID, RESERVATION_ID)
    assert called == ["devices", "ports", "create", "save", "validate", "book", "push"]
    pushed, other = answered["config_results"]
    assert (other["role"], other["status"]) == ("fw-b", "skipped")
    return pushed


@pytest.mark.parametrize("case", sorted(BAD_RUNS))
async def test_a_push_answer_it_cannot_read_is_reported_as_not_confirmed(caplog, case):
    body, reason = BAD_RUNS[case]
    with caplog.at_level("WARNING"):
        resp, called = await commit({"push": (200, body())})
    pushed = _the_booking_stands(resp, called)
    assert (pushed["status"], pushed["run_id"]) == ("unknown", None)
    assert pushed["error"] == (
        "not confirmed: execution's answer could not be read, and the configure may have "
        "been applied; check the device"
    )
    assert _extra(caplog, "ai_commit_config_push_answer_unreadable") == {
        "status_code": 200,
        "reason": reason,
    }


@pytest.mark.parametrize("run", [{"status": "SUCCESS"}, {"status": "SUCCESS", "id": None}])
async def test_a_push_answer_with_a_status_and_no_run_id_is_its_outcome(run):
    resp, called = await commit({"push": (200, run)})
    pushed = _the_booking_stands(resp, called)
    assert (pushed["status"], pushed["run_id"], pushed["error"]) == ("success", None, None)


@pytest.mark.parametrize("case", sorted(AN_OBJECT_IS_NEEDED))
@pytest.mark.parametrize("status", [404, 409, 503])
async def test_a_refused_push_it_cannot_read_is_a_failed_result(caplog, status, case):
    body, reason = AN_OBJECT_IS_NEEDED[case]
    with caplog.at_level("WARNING"):
        resp, called = await commit({"push": (status, body())})
    pushed = _the_booking_stands(resp, called)
    assert (pushed["status"], pushed["run_id"]) == ("failed", None)
    assert pushed["error"] == f"the reason cannot be shown here (HTTP {status})"
    assert _extra(caplog, "ai_commit_refusal_unreadable") == {
        "status_code": status,
        "reason": reason,
    }
