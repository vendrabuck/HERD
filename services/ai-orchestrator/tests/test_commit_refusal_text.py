"""What a person reads of a refusal the commit relays (issue #2224, AI-COMMIT-21).

A sentence is relayed, a validation list becomes sentences in the form the frontend gives
one (`detailText` in frontend/src/lib/errors.ts) without a location that names no field, an
object is its `message`, and anything
else is fixed words with the HTTP status. Every step that relays is driven through the
real route.
"""

import pytest

from tests._commit_route import DEVICE_A, DEVICE_B, commit, foreign_id

RELAYS = {
    "create": "Failed to create topology: ",
    "save": "Failed to save canvas: ",
    "validate": "Failed to validate topology: ",
    "book": "Failed to create reservation: ",
    "push": "",
}


async def _read(step: str, status: int, body) -> str:
    """What the person reads for `body` as the refusal of `step`, without its prefix."""
    resp, called = await commit({step: (status, body)})
    if step == "push":
        assert resp.status_code == 200, resp.text
        result = resp.json()["config_results"][0]
        assert result["status"] == "failed"
        return result["error"]
    assert resp.status_code == status, resp.text
    assert ("rollback" in called) is (step != "create")
    detail = resp.json()["detail"]
    assert detail.startswith(RELAYS[step])
    return detail.removeprefix(RELAYS[step])


def _item(msg="Field required", loc=("body", "name"), **more):
    return {"type": "missing", "loc": list(loc), "msg": msg, **more}


# The list reservations answers for a start past the grace, as its own handler renders it.
_PAST = "Value error, start_time is too far in the past (more than 300s before now)"

SHOWN = {
    "a sentence": ("Topology is locked", "Topology is locked"),
    "one entry with no field": ([_item(_PAST, loc=["body"])], _PAST),
    "one entry": ([_item()], "name: Field required"),
    "a nested field": (
        [_item("Input should be a valid UUID", loc=["body", "device_ids", 3])],
        "device_ids.3: Input should be a valid UUID",
    ),
    "a query field": ([_item(loc=["query", "limit"])], "limit: Field required"),
    "no loc": ([{"msg": "Field required"}], "Field required"),
    "a loc that is not a path": ([_item() | {"loc": [["x"]]}], "Field required"),
    "blank loc parts": ([_item(loc=["body", " "])], "Field required"),
    "three entries": (
        [_item(loc=["body", n]) for n in "abc"],
        "a: Field required; b: Field required; c: Field required",
    ),
    "five entries": (
        [_item(loc=["body", n]) for n in "abcde"],
        "a: Field required; b: Field required; c: Field required (and 2 more)",
    ),
    "a submitted value beside the message": (
        [_item(input="hunter2", ctx={"error": "hunter2"})],
        "name: Field required",
    ),
    "an object with a message": (
        {"error": "topology_changed", "message": "The topology was changed", "current_revision": 4},
        "The topology was changed",
    ),
}

NOT_SHOWN = {
    "no detail": {"error": "busy"},
    "a null detail": {"detail": None},
    "a number": {"detail": 7},
    "a blank sentence": {"detail": "  "},
    "an empty list": {"detail": []},
    "a list of text": {"detail": ["x"]},
    "an entry with no message": {"detail": [{"loc": ["body"], "type": "missing"}]},
    "a message that is not text": {"detail": [_item(msg={"k": "v"})]},
    "one good entry beside one bad": {"detail": [_item(), "x"]},
    "an object with no message": {"detail": {"error": "busy", "count": 2}},
    "an object whose message is not text": {"detail": {"error": "busy", "message": ["x"]}},
    "an object whose message is blank": {"detail": {"error": "busy", "message": ""}},
}


@pytest.mark.parametrize("step", list(RELAYS))
@pytest.mark.parametrize("case", sorted(SHOWN))
async def test_a_refusal_is_relayed_as_a_sentence(step, case):
    detail, shown = SHOWN[case]
    assert await _read(step, 422, {"detail": detail}) == shown


@pytest.mark.parametrize("step", list(RELAYS))
@pytest.mark.parametrize("case", sorted(NOT_SHOWN))
async def test_a_detail_of_no_known_form_is_fixed_words(caplog, step, case):
    """One warning with the status and a fixed code, and nothing of the body."""
    with caplog.at_level("WARNING"):
        shown = await _read(step, 409, NOT_SHOWN[case])
    assert shown == "the reason cannot be shown here (HTTP 409)"
    [record] = [r for r in caplog.records if r.msg == "ai_commit_refusal_unreadable"]
    assert (record.status_code, record.reason) == (409, "wrong_field")
    assert record.exc_info is None
    assert "busy" not in caplog.text


@pytest.mark.parametrize("step", list(RELAYS))
async def test_a_proxys_page_reaches_neither_the_person_nor_the_log(caplog, step):
    # The wiring check and the topology create answer a 5xx with fixed words of their own,
    # so they get a 4xx here.
    status = 404 if step in ("create", "validate") else 503
    page = b"<html><body>upstream marker-7731 refused</body></html>"
    with caplog.at_level("DEBUG"):
        shown = await _read(step, status, page)
    assert shown == f"the reason cannot be shown here (HTTP {status})"
    assert not [r for r in caplog.records if "marker-7731" in str(vars(r))]


@pytest.mark.parametrize("step", list(RELAYS))
@pytest.mark.parametrize(
    ("detail", "length"),
    [("s" * 1000, 1000), ("s" * 1001, 1000), ([_item("m" * 400)], 300)],
    ids=["a sentence at the limit", "a sentence over it", "a list over its own"],
)
async def test_a_relayed_text_has_a_length_limit(step, detail, length):
    shown = await _read(step, 422, {"detail": detail})
    assert len(shown) == length
    assert shown.endswith("...") is (detail != "s" * 1000)


async def test_an_id_is_named_or_withheld_before_the_text_is_cut():
    """A cut through an id would leave a part the id rule no longer sees."""
    prefix = "s" * 980
    assert await _read("book", 409, {"detail": f"{prefix} {DEVICE_A}"}) == f"{prefix} fw-a"
    assert await _read("book", 409, {"detail": f"{prefix} {foreign_id()}"}) == (
        "the reason cannot be shown here (HTTP 409)"
    )


async def test_the_id_rule_holds_for_a_validation_list_and_a_message():
    listed = {"detail": [_item(f"Device {DEVICE_B} is busy", loc=["body", "device_ids"])]}
    assert await _read("book", 422, listed) == "device_ids: Device fw-b is busy"
    other = {"detail": {"error": "busy", "message": f"Line {foreign_id()} is busy"}}
    assert await _read("book", 422, other) == "the reason cannot be shown here (HTTP 422)"


# --- The error of a run that ended, in a 2xx push answer -------------------------------


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        ("Login failed", "Login failed"),
        (f"Device {DEVICE_A} did not answer", "Device fw-a did not answer"),
        (f"Driver {foreign_id()} not found", "the reason cannot be shown here (HTTP 200)"),
        ("s" * 1001, "s" * 997 + "..."),
        (None, None),
    ],
    ids=["a sentence", "its device", "another id", "over the limit", "none"],
)
async def test_the_error_of_a_failed_run_is_shown_by_the_same_rule(error, shown):
    resp, _called = await commit(
        {
            "push": (
                200,
                {"id": "00000000-0000-4000-8000-000000000001", "status": "FAILED", "error": error},
            )
        }
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["config_results"][0]
    assert (result["status"], result["error"], result["run_id"]) == (
        "failed",
        shown,
        "00000000-0000-4000-8000-000000000001",
    )
