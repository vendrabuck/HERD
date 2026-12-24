"""What a refused commit says of the topology its rollback did not delete (issue #2322,
AI-COMMIT-13), through the real route.

The table is every way a commit ends once its topology exists, crossed with every outcome of
the topology's delete. The rule: unless the delete answered 204, the answer names the
topology, after the reason and never in its place.
"""

import json

import httpx
import pytest
from app.services.refusal_text import SENTENCE_MAX_LENGTH

from tests._commit_route import DEVICE_A, DEVICE_B, RESERVATION_ID, commit, commit_body

# A name with what a careless formatting step would trip over.
NAME = 'Lab {name} "%s" {0}'
LEFT = (
    f'The new topology "{NAME}" could not be deleted and may be left in your topologies; you '
    "can delete it there."
)

_INVALID = {
    "edge_id": "e1",
    "source_device_id": DEVICE_A,
    "target_device_id": DEVICE_B,
    "reason": "no_path",
}
_CONFLICT = {
    "device_id": DEVICE_A,
    "free_at": "2030-01-07T12:00:00+00:00",
    "free_at_is_lower_bound": False,
    "busy": [{"start_time": "2030-01-07T10:00:00+00:00", "end_time": "2030-01-07T12:00:00+00:00"}],
}

# Each first failure after which the commit sends the delete: the step, its answer, and the
# status and detail the commit answers when that delete succeeds.
REFUSALS = {
    "save refused": (
        "save",
        (409, {"detail": "a sentence"}),
        (409, "Failed to save canvas: a sentence"),
    ),
    "save failed": (
        "save",
        (500, None),
        (500, "Failed to save canvas: the reason cannot be shown here (HTTP 500)"),
    ),
    "save with no answer": (
        "save",
        httpx.ReadTimeout("t"),
        (502, "Unexpected upstream failure (ReadTimeout)"),
    ),
    "save never sent": (
        "save",
        httpx.ConnectError("t"),
        (502, "Unexpected upstream failure (ConnectError)"),
    ),
    "check failed": (
        "validate",
        (503, None),
        (503, "Failed to validate topology wireability: cabling answered HTTP 503"),
    ),
    "check with no answer": (
        "validate",
        httpx.ReadTimeout("t"),
        (503, "Failed to validate topology wireability: cabling unreachable"),
    ),
    "check refused": (
        "validate",
        (404, {"detail": "Topology not found"}),
        (404, "Failed to validate topology: Topology not found"),
    ),
    "check unreadable": (
        "validate",
        (200, b"<html>"),
        (503, "Failed to validate topology wireability: response body was not JSON"),
    ),
    "lines that cannot be wired": (
        "validate",
        (200, {"valid": False, "invalid_edges": [_INVALID]}),
        (
            422,
            {
                "error": "topology_unwireable",
                "invalid_edges": [
                    {
                        "edge_id": "e1",
                        "source_role": "fw-a",
                        "target_role": "fw-b",
                        "reason": "no_path",
                    }
                ],
                "message": (
                    "1 proposed connection cannot be wired with the current cabling; see "
                    "invalid_edges for which ones and why."
                ),
            },
        ),
    ),
    "booking refused": (
        "book",
        (403, {"detail": "a sentence!"}),
        (403, "Failed to create reservation: a sentence!"),
    ),
    "booking could not be made": (
        "book",
        (503, {"detail": "inventory is down"}),
        (503, "Failed to create reservation: inventory is down"),
    ),
    "window conflict": (
        "book",
        (409, {"detail": "Time conflict", "conflicts": [_CONFLICT]}),
        (
            409,
            {
                "error": "reservation_window_conflict",
                "message": "Failed to create reservation: Time conflict",
                "conflicts": [_CONFLICT],
            },
        ),
    ),
    "lines the booking cannot wire": (
        "book",
        (
            422,
            {
                "detail": "Topology has unreachable edges",
                "unreachable_edges": [{k: v for k, v in _INVALID.items() if k != "edge_id"}],
            },
        ),
        (
            422,
            {
                "error": "topology_unwireable",
                "invalid_edges": [
                    {
                        "edge_id": "",
                        "source_role": "fw-a",
                        "target_role": "fw-b",
                        "reason": "no_path",
                    }
                ],
                "message": (
                    "1 proposed connection cannot be wired with the current cabling; see "
                    "invalid_edges for which ones and why."
                ),
            },
        ),
    ),
    "a device the booking did not find": (
        "book",
        (422, {"detail": "not found", "missing_device_ids": [DEVICE_B]}),
        (422, "Failed to create reservation: fw-b not found in inventory"),
    ),
    "booking redirected": (
        "book",
        (302, None),
        (502, "Failed to create reservation: the reason cannot be shown here (HTTP 302)"),
    ),
    "booking never sent": (
        "book",
        httpx.ConnectError("t"),
        (
            502,
            "Failed to create reservation: reservations could not be reached. Nothing was "
            "booked; you can commit again.",
        ),
    ),
}

NOT_DELETED = {
    "a success that is not the delete's": (200, {}),
    "401": (401, {"detail": "Token has expired"}),
    "403": (403, {"detail": "not yours"}),
    "404": (404, {"detail": "Topology not found"}),
    "409": (
        409,
        {"detail": {"error": "topology_in_use", "reservation_ids": [RESERVATION_ID]}},
    ),
    "500": (500, None),
    "502": (502, None),
    "503": (503, {"detail": "Could not verify topology is not in use"}),
    "504": (504, None),
    "timeout": httpx.ReadTimeout("t"),
    "dropped": httpx.RemoteProtocolError("t"),
    "never sent": httpx.ConnectError("t"),
}


async def _ended(answers):
    resp, called = await commit(answers, body=commit_body(topology_name=NAME))
    return resp.status_code, resp.json()["detail"], called


@pytest.mark.parametrize("case", REFUSALS)
async def test_a_refusal_whose_topology_was_deleted_says_only_its_reason(case):
    step, answer, (status, detail) = REFUSALS[case]
    assert await _ended({step: answer}) == (
        status,
        detail,
        [*_up_to(step), "rollback"],
    )


def _up_to(step: str) -> list[str]:
    order = ["devices", "ports", "create", "save", "validate", "book"]
    return order[: order.index(step) + 1]


@pytest.mark.parametrize("deleted", NOT_DELETED)
@pytest.mark.parametrize("case", REFUSALS)
async def test_a_refusal_whose_topology_was_not_deleted_names_it_after_the_reason(case, deleted):
    """The status and every field of the refusal stay; a structured one gets the sentence
    beside its fields."""
    step, answer, (status, detail) = REFUSALS[case]
    got_status, got, _called = await _ended({step: answer, "rollback": NOT_DELETED[deleted]})
    assert got_status == status
    if isinstance(detail, dict):
        assert got == {**detail, "topology_left": LEFT}
    else:
        assert got == detail + ("" if detail[-1] in ".!" else ".") + " " + LEFT


# The endings after which the commit cannot promise the delete, whatever it sends: the answer
# names the topology too.
@pytest.mark.parametrize("deleted", NOT_DELETED)
@pytest.mark.parametrize(
    ("step", "answer"),
    [
        ("create", (201, b"<html>")),
        ("create", httpx.ReadTimeout("t")),
        ("book", httpx.ReadTimeout("t")),
        ("book", (504, None)),
        ("book", (500, None)),
        ("book", (201, b"<html>")),
    ],
    ids=[
        "an unreadable create",
        "a create with no answer",
        "a booking with no answer",
        "a 5xx reservations does not send",
        "a booking that ended in a 500",
        "an unreadable booking",
    ],
)
async def test_an_ending_that_may_leave_the_topology_names_it(step, answer, deleted):
    status, detail, _called = await _ended({step: answer, "rollback": NOT_DELETED[deleted]})
    assert status == 502
    assert f'"{NAME}"' in detail


async def test_a_long_reason_is_cut_and_never_the_statement():
    """The dialog shows at most the first 1000 characters of a text."""
    status, detail, _called = await _ended(
        {"book": (403, {"detail": "x" * 5000}), "rollback": (503, None)}
    )
    assert status == 403
    assert SENTENCE_MAX_LENGTH - 2 <= len(detail) <= SENTENCE_MAX_LENGTH
    assert detail.startswith("Failed to create reservation: xxx")
    assert detail.endswith(f"x... {LEFT}")


@pytest.mark.parametrize("over", [-1, 0, 1])
@pytest.mark.parametrize("end", ["x", "."])
async def test_the_limit_holds_for_a_reason_that_just_fits(over, end):
    """A reason one character short of the room beside the statement, one that fills it, and
    one too long, with and without a full stop of its own: the statement is whole and the
    two never pass the limit."""
    what = "Failed to create reservation: "
    room = SENTENCE_MAX_LENGTH - len(LEFT) - 2 - len(what)
    reason = "x" * (room + over - 1) + end
    _status, detail, _called = await _ended(
        {"book": (403, {"detail": reason}), "rollback": (503, None)}
    )
    assert len(detail) <= SENTENCE_MAX_LENGTH
    assert detail.endswith(f" {LEFT}")
    assert (reason in detail) == (over <= 0)


@pytest.mark.parametrize("end", [".", "!", "?"])
async def test_a_reason_that_ends_its_sentence_gets_no_other_stop(end):
    _status, detail, _called = await _ended(
        {"book": (403, {"detail": f"Not yours{end}"}), "rollback": (503, None)}
    )
    assert detail == f"Failed to create reservation: Not yours{end} {LEFT}"


async def test_the_topologys_name_is_not_logged(caplog):
    with caplog.at_level("DEBUG"):
        await _ended({"book": (403, {"detail": "no"}), "rollback": (503, None)})
    records = json.dumps([str(vars(r)) for r in caplog.records if r.name.startswith("app.")])
    assert "rollback_topology_delete_refused" in records
    assert "Lab {name}" not in records
