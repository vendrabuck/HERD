"""What a commit does when a step's request ends with no answer, or the booking's answer does
not say whether it booked (issues #2259 and #2260): AI-COMMIT-8, AI-COMMIT-11, AI-COMMIT-12.

Each case goes through the real route. The rule: the topology is deleted only when no
reservation was or will be made with it. A booking that may still be running keeps it, since
cabling's delete guard cannot see a reservation that is not committed yet.
"""

import asyncio

import httpx
import pytest
from app.services import committer

from tests._commit_route import RESERVATION_ID, STEPS, TOPOLOGY_ID, commit, commit_body

# A commit's calls up to its booking, in order: the two reads, which come before the first
# write so that a refusal there has nothing to undo (AI-COMMIT-22), then AI-COMMIT-8's steps.
TO_THE_BOOKING = ["devices", "ports", "create", "save", "validate", "book"]

# The errors that say the request never left, written out: a class added to the product's
# list has to be added here.
NOT_SENT = {"ConnectError", "ConnectTimeout", "PoolTimeout", "UnsupportedProtocol"}


def _request_errors(base: type[Exception] = httpx.RequestError) -> list[type[Exception]]:
    """Every error class httpx has for a request that got no usable answer."""
    found = [base]
    for sub in base.__subclasses__():
        if sub.__module__.startswith("httpx"):
            found += _request_errors(sub)
    return found


# `InvalidURL` stands outside httpx's tree and RuntimeError for anything else: neither proves
# that nothing was sent.
ERRORS = sorted({*_request_errors(), httpx.InvalidURL, RuntimeError}, key=lambda e: e.__name__)
SENT = [e for e in ERRORS if e.__name__ not in NOT_SENT]
UNSENT = [e for e in ERRORS if e.__name__ in NOT_SENT]

_INTERNAL = "http://internal-host:8000 went away"
_UNAPPLIED = " No device configuration was applied."
_MAY_BE_RUNNING = (
    "The reservation may have been booked: no clear answer came from reservations, and the "
    'booking may still be running. The topology "AI proposal test" was kept. Wait a minute, '
    "then look on the Reservations page before you commit again; if the reservation is not "
    "there, you can delete the topology."
)


def _one_record(caplog, event: str) -> dict:
    """The fields of the one record of that event, which holds nothing of the error's text."""
    [record] = [r for r in caplog.records if r.msg == event]
    assert record.exc_info is None
    assert "internal-host" not in caplog.text
    # The service's log lines carry a record's extra fields, which `caplog.text` leaves out.
    assert "internal-host" not in str(vars(record))
    return vars(record)


def test_the_errors_cover_both_kinds():
    assert {e.__name__ for e in UNSENT} == NOT_SENT
    assert {"ReadTimeout", "WriteTimeout", "ReadError", "RemoteProtocolError"} <= {
        e.__name__ for e in SENT
    }


# --- The booking -------------------------------------------------------------------


@pytest.mark.parametrize("applies", [True, False], ids=["with configs", "without configs"])
@pytest.mark.parametrize("error", SENT, ids=lambda e: e.__name__)
async def test_a_booking_that_may_still_be_running_keeps_the_topology_and_says_so(
    caplog, error, applies
):
    with caplog.at_level("WARNING"):
        resp, called = await commit(
            {"book": error(_INTERNAL)}, body=commit_body(apply_configs=applies)
        )
    assert resp.status_code == 502, resp.text
    assert resp.json() == {"detail": _MAY_BE_RUNNING + (_UNAPPLIED if applies else "")}
    assert called == TO_THE_BOOKING
    record = _one_record(caplog, "ai_commit_booking_no_answer")
    assert (record["topology_id"], record["error_class"]) == (TOPOLOGY_ID, error.__name__)


async def test_a_commit_cancelled_while_it_books_sends_no_delete():
    """A service that stops cancels its requests; the booking may still be running."""
    deletes: list[str] = []

    def _cancelled():
        raise asyncio.CancelledError

    def _delete():
        deletes.append("rollback")
        return 204, None

    # The logging middleware raises RuntimeError for a request that ends with no answer.
    with pytest.raises(RuntimeError, match="No response returned"):
        await commit({"book": _cancelled, "rollback": _delete})
    assert deletes == []


@pytest.mark.parametrize("step", ["devices", "ports", "judgment", "create", "save", "validate"])
async def test_a_commit_cancelled_before_it_books_sends_nothing_more(monkeypatch, step):
    """The reads and the judgment of the configuration come before the create, so a commit
    cancelled in one of them has written nothing; one cancelled later sends no delete."""
    order = ["devices", "ports", "judgment", "create", "save", "validate"]
    reached: list[str] = []

    def _reach(name: str) -> None:
        reached.append(name)
        if name == step:
            raise asyncio.CancelledError

    def _answered(name: str):
        def _answer():
            _reach(name)
            return STEPS[name][2:]

        return _answer

    async def _judge(*_args, **_kwargs) -> None:
        _reach("judgment")

    monkeypatch.setattr(committer, "judge_on_a_worker", _judge)
    with pytest.raises(RuntimeError, match="No response returned"):
        await commit({name: _answered(name) for name in STEPS})
    assert reached == order[: order.index(step) + 1]


# Cabling asks reservations before it deletes (TOPO-DEL-3), so with reservations down the
# rollback of a booking that was never sent is itself refused.
_UNCHECKED = (503, {"detail": "Could not verify topology is not in use"})


@pytest.mark.parametrize(
    ("deleted", "left"),
    [((204, None), False), (_UNCHECKED, True), (httpx.ReadTimeout(_INTERNAL), True)],
    ids=["deleted", "refused", "no answer"],
)
@pytest.mark.parametrize("error", UNSENT, ids=lambda e: e.__name__)
async def test_a_booking_that_was_never_sent_is_rolled_back(caplog, error, deleted, left):
    with caplog.at_level("WARNING"):
        resp, called = await commit({"book": error(_INTERNAL), "rollback": deleted})
    assert resp.status_code == 502, resp.text
    assert resp.json() == {
        "detail": (
            "Failed to create reservation: reservations could not be reached. Nothing was "
            "booked; you can commit again."
        )
        + (
            ' The new topology "AI proposal test" could not be deleted and may be left in '
            "your topologies; you can delete it there."
            if left
            else ""
        )
    }
    assert called == [*TO_THE_BOOKING, "rollback"]
    [record] = [vars(r) for r in caplog.records if r.msg == "ai_commit_booking_not_sent"]
    assert "internal-host" not in resp.text
    assert (record["topology_id"], record["error_class"]) == (TOPOLOGY_ID, error.__name__)


@pytest.mark.parametrize(
    ("answer", "undone"),
    [
        (httpx.ReadTimeout(_INTERNAL), False),
        ((504, None), False),
        (httpx.ConnectError(_INTERNAL), True),
        ((500, None), True),
        ((409, {"detail": "a sentence"}), True),
    ],
    ids=["no answer", "a 5xx it does not send", "never sent", "a 500", "refused"],
)
async def test_a_commit_that_carries_no_configuration_ends_by_the_same_rule(answer, undone):
    """It reads no device (AI-COMMIT-22); what becomes of its topology follows from the
    booking alone."""
    body = commit_body()
    del body["devices"][0]["config"]
    resp, called = await commit({"book": answer}, body=body)
    assert resp.is_error
    assert called == [*TO_THE_BOOKING[1:], *(["rollback"] if undone else [])]


@pytest.mark.parametrize("status", [501, 502, 504, 599])
async def test_a_5xx_reservations_does_not_send_is_no_answer(caplog, status):
    """Something between the two services spoke, so the create may still be running."""
    with caplog.at_level("WARNING"):
        resp, called = await commit({"book": (status, {"detail": "upstream timed out"})})
    assert resp.status_code == 502, resp.text
    assert resp.json() == {"detail": _MAY_BE_RUNNING + _UNAPPLIED}
    assert called[-1] == "book"
    assert _one_record(caplog, "ai_commit_booking_no_answer")["status_code"] == status


_HELD = (409, {"detail": {"error": "topology_in_use", "reservation_ids": [RESERVATION_ID]}})
AFTER_A_500 = {
    "booked": (
        _HELD,
        "The reservation was booked, but reservations answered with an error (HTTP 500). The "
        'reservation and its topology "AI proposal test" were kept; look for them on the '
        "Reservations page before you commit again." + _UNAPPLIED,
    ),
    "not_booked": (
        (204, None),
        "Failed to create reservation: reservations answered with an error (HTTP 500). "
        "Nothing was booked and nothing was kept; you can commit again.",
    ),
    "unknown": (
        (503, {"detail": "Could not verify topology is not in use"}),
        "The reservation may have been booked: reservations answered with an error (HTTP "
        '500), and HERD could not check. A topology named "AI proposal test" may be left; '
        "look on the Reservations page before you commit again." + _UNAPPLIED,
    ),
}


@pytest.mark.parametrize("outcome", sorted(AFTER_A_500))
@pytest.mark.parametrize("body", [b"Internal Server Error", {"id": RESERVATION_ID}])
async def test_a_booking_that_ended_in_a_500_is_told_by_what_became_of_the_delete(
    caplog, body, outcome
):
    """The create has ended and may have committed before it failed; an id in the body of an
    error is not a booking."""
    deleted, text = AFTER_A_500[outcome]
    with caplog.at_level("WARNING"):
        resp, called = await commit({"book": (500, body), "rollback": deleted})
    assert resp.status_code == 502, resp.text
    assert resp.json() == {"detail": text}
    assert called == [*TO_THE_BOOKING, "rollback"]
    record = _one_record(caplog, "ai_commit_booking_answer_unreadable")
    assert (record["status_code"], record["reason"], record["outcome"]) == (
        500,
        "server_error",
        outcome,
    )


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 429, 503])
async def test_a_refused_booking_is_rolled_back_with_its_own_status(status):
    resp, called = await commit({"book": (status, {"detail": "a sentence"})})
    assert resp.status_code == status, resp.text
    assert resp.json() == {"detail": "Failed to create reservation: a sentence"}
    assert called[-1] == "rollback"


# --- The state both services are left in ---------------------------------------------


class _Lab:
    """Reservations and cabling as far as a commit's end state goes: a create that commits
    before its answer is due, after the commit gave up on it, or never, and a delete cabling
    refuses only for a reservation that is committed when it asks (TOPO-DEL-2)."""

    def __init__(self, commits: str, answer) -> None:
        self.commits, self.answer = commits, answer
        # A connection reservations refused the commit is refused to cabling's guard too.
        self.reservations_is_up = not isinstance(answer, httpx.ConnectError)
        self.topology_exists, self.reservation_exists = True, False

    def book(self):
        self.reservation_exists = self.commits == "before the answer"
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def delete(self):
        if not self.reservations_is_up:
            return _UNCHECKED
        if self.reservation_exists:
            return _HELD
        self.topology_exists = False
        return 204, None

    def finish(self) -> None:
        self.reservation_exists |= self.commits == "after the commit gave up"


@pytest.mark.parametrize(
    ("commits", "answer"),
    [
        (commits, error("lost"))
        for error in (httpx.ReadTimeout, httpx.RemoteProtocolError)
        for commits in ("before the answer", "after the commit gave up", "never")
    ]
    + [
        ("after the commit gave up", (504, None)),
        ("before the answer", (500, None)),
        ("never", (500, None)),
        ("before the answer", (201, b"<html>")),
        ("never", (503, {"detail": "inventory is down"})),
        ("never", httpx.ConnectError("refused")),
    ],
    ids=lambda v: v if isinstance(v, str) else type(v).__name__ + str(getattr(v, "args", v)),
)
async def test_no_order_of_events_leaves_a_reservation_whose_topology_is_gone(commits, answer):
    lab = _Lab(commits, answer)
    resp, _called = await commit({"book": lab.book, "rollback": lab.delete})
    lab.finish()
    assert resp.is_error
    assert lab.topology_exists or not lab.reservation_exists
    said = resp.json()["detail"]
    if lab.reservation_exists:
        assert "was booked" in said or "may have been booked" in said
        assert "Reservations page" in said
    elif not lab.topology_exists:
        assert said.startswith("Failed to create reservation: ")
    if lab.topology_exists:
        assert "topology" in said


# --- The topology create (issue #2259) ----------------------------------------------


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: e.__name__)
async def test_a_topology_create_with_no_answer_is_a_worded_502(caplog, error):
    """The reads come before the create, nothing later is called, and with no id there is no
    delete to send."""
    with caplog.at_level("WARNING"):
        resp, called = await commit({"create": error(_INTERNAL)})
    assert resp.status_code == 502, resp.text
    assert resp.json() == {
        "detail": (
            "Failed to create topology: cabling could not be reached. Nothing was created "
            "and nothing was booked; you can commit again."
            if error in UNSENT
            else "Failed to create topology: no answer came from cabling. Nothing was booked; "
            'an empty topology named "AI proposal test" may be left in your topologies.'
        )
    }
    assert called == ["devices", "ports", "create"]
    assert _one_record(caplog, "ai_commit_topology_no_answer")["error_class"] == error.__name__


# --- No step's transport error is a 500 ----------------------------------------------


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: e.__name__)
@pytest.mark.parametrize("step", TO_THE_BOOKING)
async def test_no_step_with_no_answer_leaves_the_route_as_a_500(step, error):
    """The commit ends at that step. A read with no answer comes before the first write, so
    there is nothing to undo; after the create the topology is deleted, unless the booking may
    have been sent."""
    resp, called = await commit({step: error(_INTERNAL)})
    assert resp.status_code in (502, 503), resp.text
    assert "internal-host" not in resp.text
    kept = step == "book" and error in SENT
    undone = step not in ("devices", "ports", "create") and not kept
    ended_at = TO_THE_BOOKING[: TO_THE_BOOKING.index(step) + 1]
    assert called == ended_at + (["rollback"] if undone else [])


@pytest.mark.parametrize("error", [*ERRORS, ValueError], ids=lambda e: e.__name__)
async def test_a_device_read_with_no_answer_is_a_worded_503(caplog, error):
    """Whatever the error's class, the ValueError `fetch_devices_batch` raises for an id
    included; the record holds the class and no text of the error."""
    with caplog.at_level("WARNING"):
        resp, called = await commit({"devices": error(_INTERNAL)})
    assert (resp.status_code, resp.json()) == (503, {"detail": "Failed to fetch devices"})
    assert called == ["devices"]
    record = _one_record(caplog, "ai_commit_devices_fetch_failed")
    assert (record["device_count"], record["error_class"]) == (2, error.__name__)
