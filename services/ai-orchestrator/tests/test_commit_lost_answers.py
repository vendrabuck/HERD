"""What a commit makes of every way one of its requests can end (issues #2395 and #2430):
AI-COMMIT-23.

One judgment, `outcome_of`, reads the end of each request: a success, a refusal (nothing
was done), a request that never left, or an outcome that is not known. The table goes through
the real route, each end tried on each request a commit sends, the other services faked.
"""

import ast
from pathlib import Path

import httpx
import pytest
from app.services import committer
from app.services.committer import Outcome, outcome_of

from tests._commit_route import RESERVATION_ID, RUN_ID, TOPOLOGY_ID, commit

READS = ["devices", "ports"]
TO_THE_CHECK = [*READS, "create", "save", "validate"]
TO_THE_BOOKING = [*TO_THE_CHECK, "book"]
STEPS = ["devices", "ports", "create", "save", "validate", "book", "push"]

_SENTENCE = "a sentence"
_INTERNAL = "http://internal-host:8000 went away"
_BODY = {"detail": _SENTENCE}

REFUSED = {str(status): (status, _BODY) for status in (400, 401, 403, 404, 409, 413, 422, 429)}
# A server error with a sentence, with a page, and with nothing; a proxy's own; and a
# redirect, which httpx does not follow and which can come after the work was done (303).
SERVER_ERRORS = {
    "500 with a sentence": (500, _BODY),
    "500 with a page": (500, b"<html>marker-7731</html>"),
    "501": (501, None),
    "502": (502, b"<html>marker-7731</html>"),
    "504": (504, None),
    "599": (599, None),
}
REDIRECTS = {"303": (303, None), "307": (307, None)}
UNAVAILABLE = {"503": (503, _BODY)}
LOST = {
    error.__name__: error(_INTERNAL)
    for error in (
        httpx.ReadTimeout,
        httpx.WriteTimeout,
        httpx.ReadError,
        httpx.WriteError,
        httpx.RemoteProtocolError,
        RuntimeError,
    )
}
NOT_SENT = {
    error.__name__: error(_INTERNAL)
    for error in (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.PoolTimeout,
        httpx.UnsupportedProtocol,
    )
}
MISSHAPEN = {
    "an empty 200": (200, None),
    "an empty 204": (204, None),
    "a page": (200, b"<html>marker-7731</html>"),
    "a list of numbers": (200, [1]),
    "an object of something else": (200, {"colour": "red"}),
}

_CREATE = "Failed to create topology: "
_MAY_BE_LEFT = (
    'Nothing was booked; an empty topology named "AI proposal test" may be left in your topologies.'
)
_MAY_BE_RUNNING = "The reservation may have been booked: no clear answer came from reservations"
_CHECK = "the configure may have been applied; check the device"


def _ids(table):
    return {"argvalues": list(table.values()), "ids": list(table)}


# --- The judgment ------------------------------------------------------------------


def test_only_a_4xx_is_a_refusal_of_its_own():
    said = {status: outcome_of(httpx.Response(status)) for status in range(200, 600)}
    assert {s for s, v in said.items() if v is Outcome.DONE} == set(range(200, 300))
    assert {s for s, v in said.items() if v is Outcome.REFUSED} == set(range(400, 500))
    assert {s for s, v in said.items() if v is Outcome.NOT_KNOWN} == {
        *range(300, 400),
        *range(500, 600),
    }


def test_a_server_error_is_a_refusal_only_where_that_service_promises_it():
    for status in range(200, 600):
        plain = outcome_of(httpx.Response(status))
        promised = outcome_of(httpx.Response(status), refuses_with=frozenset({503}))
        assert promised is (Outcome.REFUSED if status == 503 else plain)


@pytest.mark.parametrize("error", [*LOST.values(), ValueError("x")], ids=lambda e: type(e).__name__)
def test_an_error_after_the_request_may_have_left_is_not_known(error):
    assert outcome_of(error) is Outcome.NOT_KNOWN


@pytest.mark.parametrize("error", NOT_SENT.values(), ids=lambda e: type(e).__name__)
def test_an_error_before_the_request_left_is_not_sent(error):
    assert outcome_of(error) is Outcome.NOT_SENT


# --- Each end on each request --------------------------------------------------------


async def _ended(step, end):
    """(status, detail or the pushed device's result, the steps called)."""
    resp, called = await commit({step: end})
    assert "internal-host" not in resp.text and "marker-7731" not in resp.text
    body = resp.json()
    if resp.status_code != 200:
        return resp.status_code, body["detail"], called
    assert (body["topology_id"], body["reservation_id"]) == (TOPOLOGY_ID, RESERVATION_ID)
    pushed, other = body["config_results"]
    assert (other["role"], other["status"], other["error"]) == ("fw-b", "skipped", None)
    return 200, (pushed["status"], pushed["error"], pushed["run_id"]), called


APPLIED = ("success", None, RUN_ID)

REFUSED_WHAT = {
    "devices": ("Failed to fetch devices: a sentence", READS[:1]),
    "create": (_CREATE + _SENTENCE, [*READS, "create"]),
    "save": ("Failed to save canvas: a sentence", [*READS, "create", "save", "rollback"]),
    "validate": ("Failed to validate topology: a sentence", [*TO_THE_CHECK, "rollback"]),
    "book": ("Failed to create reservation: a sentence", [*TO_THE_BOOKING, "rollback"]),
}


@pytest.mark.parametrize("end", **_ids(REFUSED))
@pytest.mark.parametrize("step", STEPS)
async def test_a_refusal_is_told_as_one_with_its_status_and_sentence(step, end):
    status, said, called = await _ended(step, end)
    if step == "ports":
        # A device with no ports to offer: the attachment is dropped and the commit goes on.
        assert (status, said, called) == (200, APPLIED, [*TO_THE_BOOKING, "push"])
    elif step == "push":
        assert (status, said, called) == (
            200,
            ("failed", _SENTENCE, None),
            [*TO_THE_BOOKING, "push"],
        )
    else:
        assert (status, said, called) == (end[0], *REFUSED_WHAT[step])


@pytest.mark.parametrize("end", **_ids({**SERVER_ERRORS, **UNAVAILABLE, **REDIRECTS}))
async def test_a_topology_create_answered_with_no_refusal_says_what_may_be_left(caplog, end):
    with caplog.at_level("WARNING"):
        status, said, called = await _ended("create", end)
    assert status == 502
    assert said == f"{_CREATE}cabling answered HTTP {end[0]}. {_MAY_BE_LEFT}"
    assert called == [*READS, "create"]
    [record] = [r for r in caplog.records if r.msg == "ai_commit_topology_no_answer"]
    assert (record.levelname, record.status_code) == ("WARNING", end[0])
    assert "marker-7731" not in str(vars(record))


@pytest.mark.parametrize("end", **_ids({**SERVER_ERRORS, **REDIRECTS}))
async def test_a_push_answered_with_no_refusal_is_not_called_failed(caplog, end):
    with caplog.at_level("WARNING"):
        status, said, called = await _ended("push", end)
    text = f"not confirmed: execution answered HTTP {end[0]}, and {_CHECK}"
    assert (status, said) == (200, ("unknown", text, None))
    assert called == [*TO_THE_BOOKING, "push"]
    [record] = [r for r in caplog.records if r.msg == "ai_commit_config_push_no_answer"]
    assert (record.levelname, record.status_code) == ("WARNING", end[0])
    assert "marker-7731" not in str(vars(record))


async def test_the_commits_own_line_counts_such_a_push_as_unknown(caplog):
    with caplog.at_level("INFO"):
        await _ended("push", (500, None))
    [record] = [r for r in caplog.records if r.msg == "ai_proposal_committed"]
    assert (record.config_failures, record.config_unknown) == (0, 1)


async def test_a_push_execution_could_not_start_is_failed_with_its_sentence():
    """Execution's 503s are all answered before a run is written (CFG-EXEC-5)."""
    status, said, _called = await _ended("push", UNAVAILABLE["503"])
    assert (status, said) == (200, ("failed", _SENTENCE, None))


@pytest.mark.parametrize("end", **_ids({**SERVER_ERRORS, **REDIRECTS}))
async def test_a_booking_answered_with_no_refusal_is_never_told_as_one(end):
    status, said, called = await _ended("book", end)
    assert status == 502
    if end[0] == 500:
        # Reservations' own: the create has ended, so the delete's answer tells.
        assert said.startswith("Failed to create reservation: reservations answered with an error")
        assert called == [*TO_THE_BOOKING, "rollback"]
    else:
        assert said.startswith(_MAY_BE_RUNNING)
        assert called == TO_THE_BOOKING


async def test_a_booking_reservations_could_not_make_is_a_refusal():
    status, said, called = await _ended("book", UNAVAILABLE["503"])
    assert (status, said, called) == (503, *REFUSED_WHAT["book"])


READ_FAILED = {
    "devices": ("Failed to fetch devices: inventory answered HTTP {}", READS[:1]),
    "ports": ("Failed to fetch ports for fw-a: inventory answered HTTP {}", READS),
    "validate": (
        "Failed to validate topology wireability: cabling answered HTTP {}",
        [*TO_THE_CHECK, "rollback"],
    ),
}


@pytest.mark.parametrize("end", **_ids({**SERVER_ERRORS, **UNAVAILABLE, **REDIRECTS}))
@pytest.mark.parametrize("step", READ_FAILED)
async def test_a_read_answered_with_no_refusal_is_a_503_that_names_the_status(step, end):
    text, called = READ_FAILED[step]
    assert await _ended(step, end) == (503, text.format(end[0]), called)


@pytest.mark.parametrize("end", **_ids({**SERVER_ERRORS, **UNAVAILABLE, **REDIRECTS}))
async def test_a_save_answered_with_no_success_is_undone(end):
    """Whether the canvas was stored does not matter: its topology is deleted."""
    status, said, called = await _ended("save", end)
    assert status == (502 if end[0] < 400 else end[0])
    assert said.startswith("Failed to save canvas: ")
    assert called == [*READS, "create", "save", "rollback"]


@pytest.mark.parametrize("end", **_ids({**LOST, **NOT_SENT}))
@pytest.mark.parametrize("step", STEPS)
async def test_a_request_with_no_answer_is_failed_only_when_it_never_left(step, end):
    status, said, _called = await _ended(step, end)
    sent = type(end).__name__ in LOST
    if step == "push":
        assert (status, said[0]) == (200, "unknown" if sent else "failed")
    elif step == "create":
        assert status == 502
        assert ("may be left" in said) is sent
        assert ("Nothing was created" in said) is not sent
    elif step == "book":
        assert status == 502
        assert ("may have been booked" in said) is sent
        assert ("Nothing was booked" in said) is not sent
    else:
        assert status in (502, 503)


@pytest.mark.parametrize("end", **_ids(MISSHAPEN))
@pytest.mark.parametrize("step", STEPS)
async def test_a_success_in_the_wrong_shape_is_neither_a_success_nor_a_failure(step, end):
    status, said, called = await _ended(step, end)
    if step == "save":
        # Judged by its status alone.
        assert (status, said) == (200, APPLIED)
    elif step == "push":
        assert (status, said) == (
            200,
            ("unknown", f"not confirmed: execution's answer could not be read, and {_CHECK}", None),
        )
    elif step == "create":
        assert (status, said) == (
            502,
            f"{_CREATE}cabling's answer could not be read. {_MAY_BE_LEFT}",
        )
        assert called == [*READS, "create"]
    elif step == "book":
        # The delete was answered with its success, so no reservation holds the topology.
        assert (status, called) == (502, [*TO_THE_BOOKING, "rollback"])
        assert "reservations' answer could not be read" in said
    else:
        assert status == 503
        assert "book" not in called


@pytest.mark.parametrize(
    "end",
    **_ids({**REFUSED, **SERVER_ERRORS, **UNAVAILABLE, **REDIRECTS, **LOST, **NOT_SENT}),
)
async def test_a_rollback_with_any_end_but_its_success_names_the_topology(end):
    resp, _called = await commit({"book": (409, _BODY), "rollback": end})
    assert resp.status_code == 409
    assert resp.json() == {
        "detail": (
            'Failed to create reservation: a sentence. The new topology "AI proposal test" could '
            "not be deleted and may be left in your topologies; you can delete it there."
        )
    }


# --- A second actor: the create that goes on after its answer ------------------------


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "not stored"])
@pytest.mark.parametrize("end", **_ids({**SERVER_ERRORS, **REDIRECTS, **LOST, **MISSHAPEN}))
async def test_a_topology_that_may_exist_is_always_named(end, stored):
    """Cabling stores the topology before its answer is lost, or never does: the commit
    cannot tell, so its answer names the topology in both."""
    topologies = []

    def _create():
        if stored:
            topologies.append("AI proposal test")
        if isinstance(end, Exception):
            raise end
        return end

    resp, _called = await commit({"create": _create})
    said = resp.json()["detail"]
    assert resp.status_code == 502
    assert all(name in said for name in topologies)
    assert "may be left in your topologies" in said


# --- The one owner --------------------------------------------------------------------

_STATUS_WORDS = {
    "is_informational",
    "is_success",
    "is_error",
    "is_client_error",
    "is_server_error",
    "is_redirect",
    "has_redirect_location",
    "raise_for_status",
}
_NOT_SENT_NAMES = {"PUSH_NOT_SENT_ERRORS", *(e.__name__ for e in committer.PUSH_NOT_SENT_ERRORS)}
# Which status a refusal is relayed with is no judgment of what was done.
_NOT_A_JUDGMENT = {"outcome_of", "_refused"}


def _own_judgments(source: str) -> list[str]:
    """`<function>:<line>` for each place in a function outside the owner that reads what an
    answer says from its status: a comparison of a `status_code` by order or by `in`, a
    division or a `match` of one, a status class of httpx or its `raise_for_status`, or the
    name of an error that means not sent."""
    found = []
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if function.name in _NOT_A_JUDGMENT:
            continue
        for node in ast.walk(function):
            compared = isinstance(node, ast.Compare) and any(
                isinstance(op, ast.Lt | ast.LtE | ast.Gt | ast.GtE | ast.In | ast.NotIn)
                for op in node.ops
            )
            divided = isinstance(node, ast.BinOp) and isinstance(node.op, ast.FloorDiv | ast.Div)
            matched = isinstance(node, ast.Match) and "status_code" in ast.unparse(node.subject)
            named = getattr(node, "attr", None) or getattr(node, "id", None)
            own = (
                ((compared or divided) and "status_code" in ast.unparse(node))
                or matched
                or (isinstance(node, ast.Attribute) and node.attr in _STATUS_WORDS)
                or (isinstance(node, ast.Name | ast.Attribute) and named in _NOT_SENT_NAMES)
            )
            if own:
                found.append(f"{function.name}:{node.lineno}")
    return found


def test_no_other_function_of_the_committer_judges_a_status():
    assert _own_judgments(Path(committer.__file__).read_text()) == []


@pytest.mark.parametrize(
    "line",
    [
        "if resp.status_code >= 400: pass",
        "if 500 <= resp.status_code < 600: pass",
        "if resp.is_success: pass",
        "return not resp.is_error",
        "resp.raise_for_status()",
        "if resp.status_code in (500, 502, 504): pass",
        "if resp.status_code not in range(200, 300): pass",
        "if resp.status_code // 100 == 5: pass",
        "if int(resp.status_code / 100) == 5: pass",
        "match resp.status_code:\n        case 500 | 502: pass",
        "try: pass\n    except PUSH_NOT_SENT_ERRORS: pass",
        "try: pass\n    except httpx.ConnectError: pass",
        "try: pass\n    except (httpx.ReadTimeout, ConnectTimeout): pass",
    ],
)
def test_the_scan_finds_a_second_judgment(line):
    assert _own_judgments(f"def f(resp):\n    {line}\n")


@pytest.mark.parametrize(
    "line",
    [
        "return outcome_of(resp) is Outcome.DONE",
        "return resp.status_code == 409",
        "log(resp.status_code)",
        "return size > limit",
        "return size // 2",
        "return 'HTTP %d' % resp.status_code",
        "try: pass\n    except httpx.HTTPStatusError as exc: raise outcome(exc.response)",
        "return exc.role in roles",
    ],
)
def test_the_scan_leaves_an_honest_place_alone(line):
    assert _own_judgments(f"def f(resp):\n    {line}\n") == []
