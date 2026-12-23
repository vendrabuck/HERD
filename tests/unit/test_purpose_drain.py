"""Unit tests for scripts/purpose_drain.py, the gate's purpose drain, check, and report
(issue #2076).

No stack: every request goes to `FakeStack`, an httpx.MockTransport handler that keeps
reservations as the reservations service does for the routes the script uses (the
admin list with its status filter and paging, Classify now with its 409 words and its
outcome, dismiss, sign-in, and the ai-orchestrator's status). The clock is a counter the
fake advances on every request and on every pause, so the bound is tested without
waiting.

What they pin: a full drain classifies and dismisses every ended row with no suggestion
and prints its one line; it drains to a fixed point, so a row that ends while it runs is
drained too, while a row with a suggestion before the step saw it, a live row, and an
unstamped row are never dismissed; the passes are bounded, so a row that never gains a
suggestion, or rows that keep ending, fail the step instead of spinning; the bound, the
pause between passes, and each request's timeout stay inside `--seconds`; every
unexpected answer (a refused sign-in, an expired token, a non-admin's 403, a 5xx, a 503
with or without the classification-off marker, a transport error, a stack not exactly
on the mock) stops it with the exact line and sends nothing after it; the check never
writes and fails on one waiting row; the report never writes and never fails. The
wiring: the script's mock model is the mock's, and the script is in ROOT_PY and both
ruff steps.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "purpose_drain.py"


def _load():
    spec = importlib.util.spec_from_file_location("purpose_drain", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


pd = _load()

BASE = "https://gate.test/api"
REVIEW = "/api/reservations/admin/purpose-review"
SUGGESTION = {"distribution": [{"category": "other", "probability": 0.8}], "top_category": "other"}
DISABLED = {"detail": {"error": "purpose_classification_disabled"}}


def _id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


class FakeStack:
    """The routes the script calls, over a dict of rows kept in creation order."""

    def __init__(self, model: object = pd.MOCK_MODEL, step: float = 0.0):
        self.rows: dict[str, dict] = {}
        self.outcomes: dict[str, list[object]] = {}
        self.model = model
        self.classification = True
        self.admin = True
        self.login_status = 200
        self.fail: dict[tuple[str, str], tuple[int, object]] = {}
        self.broken: set[tuple[str, str]] = set()
        self.requests: list[tuple[str, str]] = []
        self.timeouts: list[float] = []
        self.logins: list[dict] = []
        self.sleeps: list[float] = []
        self.on_list: list = []
        self.now = 0.0
        self.step = step

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def add(self, n: int, status: str = "CANCELLED", *, suggestion=None, stamped=True) -> str:
        rid = _id(n)
        self.rows[rid] = {
            "status": status,
            "suggestion": suggestion,
            "stamped": stamped and status in pd.TERMINAL_STATUSES,
            "dismissed": False,
        }
        return rid

    def end(self, rid: str, status: str = "COMPLETED", suggestion=None) -> None:
        """A live row ends (and is stamped), as the expiration sweep or a release does."""
        self.rows[rid].update(status=status, stamped=True, suggestion=suggestion)

    def client(self) -> httpx.Client:
        return httpx.Client(base_url=BASE, transport=httpx.MockTransport(self.handle))

    def signed_in(self) -> httpx.Client:
        client = self.client()
        pd.sign_in(pd.Api(client), "admin@example.com", "pw")
        self.requests.clear()
        self.timeouts.clear()
        return client

    def posts(self, kind: str) -> list[str]:
        return [path.split("/")[-2] for method, path in self.requests if path.endswith(kind)]

    def lists(self) -> int:
        return sum(1 for _, path in self.requests if path == "/api/reservations/")

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.requests.append((method, path))
        self.timeouts.append(request.extensions["timeout"]["read"])
        self.now += self.step
        if (method, path) in self.broken:
            raise httpx.ConnectError("refused", request=request)
        if (method, path) in self.fail:
            status, body = self.fail[(method, path)]
            return httpx.Response(status, json=body)
        if path == "/api/auth/login":
            self.logins.append(json.loads(request.content))
            if self.login_status != 200:
                return httpx.Response(self.login_status, json={"detail": "no"})
            return httpx.Response(200, json={"access_token": "tok"})
        if path == "/api/ai/status":
            return httpx.Response(
                200, json={"model": self.model, "purpose_classification": self.classification}
            )
        assert request.headers.get("Authorization") == "Bearer tok", path
        if not self.admin:
            return httpx.Response(403, json={"detail": "Admin access required"})
        if path == "/api/reservations/" and method == "GET":
            for hook in self.on_list:
                hook(self)
            return self._list(request)
        if path.startswith(REVIEW + "/") and method == "POST":
            rid, action = path[len(REVIEW) + 1 :].split("/")
            row = self.rows.get(rid)
            if row is None:
                return httpx.Response(404, json={"detail": "Reservation not found"})
            return self._classify(rid, row) if action == "classify" else self._dismiss(row)
        return httpx.Response(404, json={"detail": "Not Found"})

    def _list(self, request: httpx.Request) -> httpx.Response:
        query = parse_qs(request.url.query.decode())
        assert query["all"] == ["true"]
        statuses = set(query["status"])
        matching = [
            {"id": rid, "status": row["status"], "purpose_suggestion": row["suggestion"]}
            for rid, row in self.rows.items()
            if row["status"] in statuses
        ]
        if query.get("sort_dir") == ["desc"]:
            matching.reverse()
        skip, limit = int(query.get("skip", ["0"])[0]), int(query["limit"][0])
        return httpx.Response(
            200,
            json={
                "items": matching[skip : skip + limit],
                "total": len(matching),
                "skip": skip,
                "limit": limit,
            },
        )

    def _classify(self, rid: str, row: dict) -> httpx.Response:
        if not row["stamped"]:
            return httpx.Response(409, json={"detail": {"error": "not_eligible"}})
        if row["suggestion"] is not None:
            return httpx.Response(409, json={"detail": {"error": "already_suggested"}})
        script = self.outcomes.get(rid) or ["ok"]
        outcome = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(outcome, int):
            return httpx.Response(outcome, json={"detail": {"error": "x"}})
        if outcome == "ok":
            row["suggestion"] = SUGGESTION
        return httpx.Response(
            200,
            json={
                "reservation_id": rid,
                "outcome": outcome,
                "purpose_suggestion": row["suggestion"],
            },
        )

    def _dismiss(self, row: dict) -> httpx.Response:
        if row["suggestion"] is None:
            return httpx.Response(409, json={"detail": "Reservation has no suggestion to accept"})
        row["dismissed"] = True
        return httpx.Response(200, json={"purpose_suggestion_dismissed_at": "now"})


def _drain(stack: FakeStack, seconds: float = 900.0, client: httpx.Client | None = None) -> int:
    client = client or stack.signed_in()
    stack.now = 0.0
    return pd.drain(client, seconds, stack.clock, stack.sleep)


def _err(capsys) -> str:
    captured = capsys.readouterr()
    assert captured.out == ""
    return captured.err.strip()


def _line(passes=0, seen=0, classified=0, dismissed=0, not_requested=0, remaining=0) -> str:
    return (
        f"passes {passes}, pending seen {seen}, classified {classified}, dismissed "
        f"{dismissed}, not requested {not_requested}, remaining {remaining}"
    )


# --- The drain ----------------------------------------------------------------------


def test_every_ended_row_with_no_suggestion_is_classified_and_dismissed(capsys):
    stack = FakeStack()
    ended = [stack.add(1, "CANCELLED"), stack.add(2, "COMPLETED"), stack.add(3, "FAILED")]
    live = [stack.add(4, "ACTIVE"), stack.add(5, "PENDING"), stack.add(6, "PENDING_PROVISION")]
    assert _drain(stack) == 0
    assert capsys.readouterr().out == f"purpose drain: {_line(1, 3, 3, 3)}\n"
    assert stack.posts("classify") == ended
    assert stack.posts("dismiss") == ended
    assert all(stack.rows[r]["dismissed"] for r in ended)
    assert not any(stack.rows[r]["dismissed"] or stack.rows[r]["suggestion"] for r in live)
    # The second listing found nothing to do: that is the fixed point.
    assert stack.lists() == 2
    assert stack.sleeps == []


def test_no_pending_row_classifies_nothing(capsys):
    stack = FakeStack()
    stack.add(1, "ACTIVE")
    stack.add(2, "COMPLETED", suggestion=SUGGESTION)
    assert _drain(stack) == 0
    assert capsys.readouterr().out == f"purpose drain: {_line()}\n"
    assert [m for m, _ in stack.requests] == ["GET", "GET"]


def test_a_suggestion_from_before_the_step_is_never_touched(capsys):
    stack = FakeStack()
    before = stack.add(1, "COMPLETED", suggestion={"top_category": "training"})
    pending = stack.add(2, "COMPLETED")
    assert _drain(stack) == 0
    assert stack.posts("classify") == [pending]
    assert stack.posts("dismiss") == [pending]
    assert stack.rows[before] == {
        "status": "COMPLETED",
        "suggestion": {"top_category": "training"},
        "stamped": True,
        "dismissed": False,
    }


def test_a_row_that_ends_during_the_drain_is_drained_but_one_that_ends_suggested_is_not(capsys):
    # The rule that survives the fixed point: a row is touched only once this step has
    # seen it ended with no suggestion. Two live rows end after the first listing: one
    # with no suggestion (drained by the second pass), one already holding a suggestion
    # when the step first sees it (never classified, never dismissed).
    stack = FakeStack()
    first = stack.add(1, "CANCELLED")
    late = stack.add(2, "ACTIVE")
    late_suggested = stack.add(3, "ACTIVE")
    calls = []

    def end_two_after_the_first_listing(s: FakeStack) -> None:
        calls.append(1)
        if len(calls) == 2:
            s.end(late)
            s.end(late_suggested, suggestion={"top_category": "training"})

    stack.on_list.append(end_two_after_the_first_listing)
    assert _drain(stack) == 0
    assert capsys.readouterr().out == f"purpose drain: {_line(2, 2, 2, 2)}\n"
    assert stack.posts("classify") == [first, late]
    assert stack.posts("dismiss") == [first, late]
    assert stack.rows[late_suggested]["dismissed"] is False
    assert stack.rows[late_suggested]["suggestion"] == {"top_category": "training"}
    assert stack.lists() == 3


def test_an_unstamped_row_fails_the_drain_is_sent_once_and_never_dismissed(capsys):
    stack = FakeStack()
    old = stack.add(1, "COMPLETED", stamped=False)
    stack.add(2, "CANCELLED")
    assert _drain(stack) == 1
    assert _err(capsys) == (
        "purpose drain: FAILED: 1 ended reservation(s) were never requested for "
        "classification (Classify now answered not_eligible), so the drain cannot give "
        f"them a suggestion and the check would fail on them ({_line(1, 2, 1, 1, 1, 0)})"
    )
    assert old not in stack.posts("dismiss")
    assert stack.posts("classify").count(old) == 1
    assert stack.lists() == 2


def test_a_row_the_sweep_classified_after_the_listing_is_dismissed(capsys):
    stack = FakeStack()
    rid = stack.add(1, "CANCELLED")
    client = stack.signed_in()
    real = stack.handle

    def sweep_first(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/classify"):
            stack.rows[rid]["suggestion"] = SUGGESTION
        return real(request)

    client._transport = httpx.MockTransport(sweep_first)
    assert _drain(stack, client=client) == 0
    assert stack.rows[rid]["dismissed"]
    assert "classified 1, dismissed 1" in capsys.readouterr().out


def test_a_retried_row_the_sweep_classified_between_passes_is_dismissed(capsys):
    # Seen with no suggestion, given none by Classify now, then classified by another
    # writer before the next pass: the next listing does not show it, but the step saw
    # it without one, so it is still taken and its suggestion dismissed.
    stack = FakeStack()
    rid = stack.add(1, "CANCELLED")
    stack.outcomes[rid] = ["transient"]
    calls = []

    def sweep_writes_before_the_second_listing(s: FakeStack) -> None:
        calls.append(1)
        if len(calls) == 2:
            s.rows[rid]["suggestion"] = SUGGESTION

    stack.on_list.append(sweep_writes_before_the_second_listing)
    assert _drain(stack) == 0
    assert stack.posts("classify") == [rid, rid]
    assert stack.rows[rid]["dismissed"]
    assert capsys.readouterr().out == f"purpose drain: {_line(2, 1, 1, 1)}\n"


def test_a_row_given_no_suggestion_is_retried_after_a_pause(capsys):
    stack = FakeStack()
    rid = stack.add(1, "CANCELLED")
    stack.outcomes[rid] = ["failed", "timeout", "ok"]
    assert _drain(stack) == 0
    assert stack.posts("classify") == [rid, rid, rid]
    assert stack.rows[rid]["dismissed"]
    assert stack.sleeps == [pd.PAUSE_SECONDS, pd.PAUSE_SECONDS]
    assert capsys.readouterr().out == f"purpose drain: {_line(3, 1, 1, 1)}\n"


def test_a_row_that_never_gains_a_suggestion_fails_the_step_after_the_passes(capsys):
    stack = FakeStack()
    stuck = stack.add(1, "CANCELLED")
    fine = stack.add(2, "COMPLETED")
    stack.outcomes[stuck] = ["failed"]
    assert _drain(stack) == 1
    assert _err(capsys) == (
        "purpose drain: FAILED: 1 reservation(s) still wait for purpose classification: "
        f"{pd.PASSES} passes ran out and the last listing still found rows (the last "
        "Classify now that stored nothing: outcome failed) "
        f"({_line(pd.PASSES, 2, 1, 1, 0, 1)})"
    )
    assert stack.posts("classify") == [stuck, fine] + [stuck] * (pd.PASSES - 1)
    assert stack.posts("dismiss") == [fine]
    assert stack.lists() == pd.PASSES + 1


def test_rows_that_keep_ending_end_the_step_after_the_passes(capsys):
    stack = FakeStack()
    stack.add(1, "CANCELLED")
    numbers = iter(range(100, 200))

    def another_row_ends(s: FakeStack) -> None:
        s.add(next(numbers), "COMPLETED")

    stack.on_list.append(another_row_ends)
    assert _drain(stack) == 1
    seen = pd.PASSES + 2
    assert _err(capsys) == (
        "purpose drain: FAILED: 1 reservation(s) still wait for purpose classification: "
        f"{pd.PASSES} passes ran out and the last listing still found rows "
        f"({_line(pd.PASSES, seen, seen - 1, seen - 1, 0, 1)})"
    )
    assert stack.lists() == pd.PASSES + 1


def test_the_bound_ends_the_drain_with_the_rows_left(capsys):
    # Every request takes 3 s on the fake clock: the status read ends at 3, the list at
    # 6, the first Classify now at 9, its dismiss at 12; the bound of 10 then stops it.
    stack = FakeStack(step=3.0)
    rids = [stack.add(n, "CANCELLED") for n in range(1, 4)]
    assert _drain(stack, 10.0) == 1
    assert _err(capsys) == (
        "purpose drain: FAILED: 2 reservation(s) still wait for purpose classification: "
        f"the 10 s bound ran out ({_line(1, 3, 1, 1, 0, 2)})"
    )
    assert stack.posts("classify") == rids[:1]
    # Each request's timeout is the time left, at most REQUEST_SECONDS.
    assert stack.timeouts == [10.0, 7.0, 4.0, 1.0]


def test_a_request_with_under_a_second_left_gets_a_one_second_timeout(capsys):
    stack = FakeStack(step=3.0)
    stack.add(1, "CANCELLED")
    stack.add(2, "CANCELLED")
    assert _drain(stack, 9.5) == 1
    assert stack.timeouts == [9.5, 6.5, 3.5, 1.0]


def test_the_bound_running_out_before_the_last_listing_fails_the_step(capsys):
    # The status read ends at 3, the list at 6, Classify now at 9, the dismiss at 12:
    # the work is done, but no listing has yet found nothing to do.
    stack = FakeStack(step=3.0)
    stack.add(1, "CANCELLED")
    assert _drain(stack, 12.0) == 1
    assert _err(capsys) == (
        "purpose drain: FAILED: the 12 s bound ran out before a listing found no row to "
        f"work on ({_line(1, 1, 1, 1)})"
    )


def test_the_pause_between_passes_never_runs_past_the_bound(capsys):
    stack = FakeStack()
    rid = stack.add(1, "CANCELLED")
    stack.outcomes[rid] = ["failed", "ok"]
    assert _drain(stack, 3.0) == 1
    assert stack.sleeps == [3.0]
    assert _err(capsys) == (
        "purpose drain: FAILED: 1 reservation(s) still wait for purpose classification: "
        f"the 3 s bound ran out ({_line(1, 1, 0, 0, 0, 1)})"
    )
    assert stack.posts("classify") == [rid]


def test_a_dismiss_past_the_bound_is_not_sent_and_fails_the_step(capsys):
    stack = FakeStack(step=5.0)
    rid = stack.add(1, "CANCELLED")
    stack.add(2, "CANCELLED")
    assert _drain(stack, 14.0) == 1
    assert _err(capsys) == (
        f"purpose drain: FAILED: the bound ran out before POST {REVIEW}/{rid}/dismiss "
        f"({_line(1, 2, 1, 0, 0, 1)})"
    )
    assert stack.posts("dismiss") == []


@pytest.mark.parametrize("model", ["claude-sonnet", "herd-ai-mock-2", "x-herd-ai-mock", "", None])
def test_a_stack_not_exactly_on_the_mock_is_refused_before_any_read(capsys, model):
    stack = FakeStack(model=model)
    stack.add(1, "CANCELLED")
    assert _drain(stack) == 1
    assert _err(capsys) == (
        "purpose drain: FAILED: the ai-orchestrator is not on the AI mock (its model is "
        "not herd-ai-mock), so nothing was classified; `make gate-purpose-drain` puts it "
        f"on the mock first ({_line()})"
    )
    assert stack.requests == [("GET", "/api/ai/status")]


def test_a_mock_with_classification_off_is_refused(capsys):
    stack = FakeStack()
    stack.classification = False
    stack.add(1, "CANCELLED")
    assert _drain(stack) == 1
    assert "purpose classification off" in _err(capsys)
    assert stack.posts("classify") == []


@pytest.mark.parametrize(
    ("kind", "status", "body", "reason"),
    [
        ("classify", 500, {"detail": "boom"}, "Classify now, POST {path} answered HTTP 500"),
        ("classify", 404, {"detail": "boom"}, "Classify now, POST {path} answered HTTP 404"),
        (
            "classify",
            503,
            DISABLED,
            "Classify now on {rid} answered HTTP 503: purpose classification is off on "
            "the ai-orchestrator",
        ),
        # A 503 without the router's marker (the gateway with no healthy backend) is
        # not read as classification off.
        ("classify", 503, {"detail": "no"}, "Classify now, POST {path} answered HTTP 503"),
        (
            "dismiss",
            500,
            {"detail": "boom"},
            "dismissing a suggestion, POST {path} answered HTTP 500",
        ),
    ],
    ids=["classify-500", "classify-404", "classify-503-off", "classify-503-gateway", "dismiss-500"],
)
def test_an_error_answer_stops_the_drain_and_names_the_route(capsys, kind, status, body, reason):
    stack = FakeStack()
    rid = stack.add(1, "CANCELLED")
    later = stack.add(2, "CANCELLED")
    path = f"{REVIEW}/{rid}/{kind}"
    stack.fail[("POST", path)] = (status, body)
    assert _drain(stack) == 1
    classified = 1 if kind == "dismiss" else 0
    assert _err(capsys) == (
        f"purpose drain: FAILED: {reason.format(path=path, rid=rid)} "
        f"({_line(1, 2, classified, 0, 0, 2 - classified)})"
    )
    assert later not in stack.posts("classify")


def test_a_409_with_another_word_stops_the_drain(capsys):
    stack = FakeStack()
    rid = stack.add(1, "CANCELLED")
    stack.outcomes[rid] = [409]
    assert _drain(stack) == 1
    assert f"Classify now, POST {REVIEW}/{rid}/classify answered HTTP 409" in _err(capsys)


def test_a_transport_error_names_the_request(capsys):
    stack = FakeStack()
    rid = stack.add(1, "CANCELLED")
    stack.broken.add(("POST", f"{REVIEW}/{rid}/classify"))
    assert _drain(stack) == 1
    assert _err(capsys).startswith(
        f"purpose drain: FAILED: POST {REVIEW}/{rid}/classify failed: ConnectError ("
    )


def test_a_non_admin_is_refused_at_the_list(capsys):
    stack = FakeStack()
    stack.add(1, "CANCELLED")
    stack.admin = False
    assert _drain(stack) == 1
    assert _err(capsys) == (
        "purpose drain: FAILED: listing reservations, GET /api/reservations/ answered HTTP "
        f"403 (the step signs in as the seed's admin: SUPERADMIN_EMAIL in .env) ({_line()})"
    )
    assert stack.posts("classify") == []


def test_a_401_after_the_sign_in_names_token_expiry(capsys):
    stack = FakeStack()
    stack.add(1, "CANCELLED")
    stack.fail[("GET", "/api/reservations/")] = (401, {"detail": "expired"})
    assert _drain(stack) == 1
    assert _err(capsys) == (
        "purpose drain: FAILED: listing reservations, GET /api/reservations/ answered HTTP "
        "401 (the step signs in once; its access token may have expired: "
        f"AUTH_ACCESS_TOKEN_EXPIRE_MINUTES) ({_line()})"
    )


def test_every_page_of_the_list_is_read():
    stack = FakeStack()
    rids = [stack.add(n, "COMPLETED") for n in range(1, pd.PAGE_SIZE + 3)]
    assert _drain(stack) == 0
    assert stack.posts("dismiss") == rids
    # Two pages for the pass that works, two for the listing that finds nothing.
    assert stack.lists() == 4


def _listing(answer) -> tuple[pd.Api, list[int]]:
    """An `Api` whose reservation list is `answer(skip)`, and the skips it was asked."""
    skips: list[int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        skips.append(int(request.url.params["skip"]))
        assert len(skips) <= pd.MAX_PAGES, "the walk passed its page bound"
        return httpx.Response(200, json=answer(skips[-1]))

    client = httpx.Client(transport=httpx.MockTransport(handle), base_url="https://stack/api")
    return pd.Api(client), skips


FIRST_PAGE = [{"id": f"r{i}"} for i in range(pd.PAGE_SIZE)]


@pytest.mark.parametrize("total", [True, False, -1, None, "500", 500.0, "absent"])
def test_a_list_page_without_a_usable_total_fails_the_step(total):
    """Issue #2021: `true` or a negative `total` on a full page used to end the walk, so
    rows on later pages were never drained and the step reported a finished drain."""
    body = {"items": FIRST_PAGE, "total": total}
    if total == "absent":
        del body["total"]
    api, skips = _listing(lambda skip: body)
    with pytest.raises(pd.StepFailed, match="^the reservation list answered no usable total$"):
        pd.list_reservations(api, ["COMPLETED"])
    assert skips == [0]


def test_a_stack_that_repeats_its_first_page_fails_the_step():
    """Repeats are dropped (a reservation that ends during the walk repeats a row) and
    never counted, so a stack that ignores `skip` fails at the page bound instead of
    ending with later pages unread."""
    api, skips = _listing(lambda skip: {"items": FIRST_PAGE, "total": 2 * pd.PAGE_SIZE})
    with pytest.raises(pd.StepFailed, match="did not end within 200 pages"):
        pd.list_reservations(api, ["COMPLETED"])
    assert len(skips) == pd.MAX_PAGES


def test_a_row_listed_twice_is_classified_once():
    stack = FakeStack()
    rid = stack.add(1, "COMPLETED")
    client = stack.signed_in()
    real = stack.handle

    def twice(request: httpx.Request) -> httpx.Response:
        response = real(request)
        if request.url.path == "/api/reservations/":
            body = response.json()
            body["items"] = body["items"] * 2
            return httpx.Response(200, json=body)
        return response

    client._transport = httpx.MockTransport(twice)
    assert _drain(stack, client=client) == 0
    assert stack.posts("classify") == [rid]


# --- The check ----------------------------------------------------------------------


def test_the_check_passes_with_no_waiting_row_and_writes_nothing(capsys):
    stack = FakeStack()
    stack.add(1, "COMPLETED", suggestion=SUGGESTION)
    stack.add(2, "ACTIVE")
    stack.add(3, "PENDING")
    assert pd.check(stack.signed_in()) == 0
    assert capsys.readouterr().out == (
        "purpose check: 0 ended reservations wait for purpose classification\n"
    )
    assert {m for m, _ in stack.requests} == {"GET"}


def test_the_check_fails_on_one_waiting_row(capsys):
    stack = FakeStack()
    stack.add(1, "COMPLETED", suggestion=SUGGESTION)
    stack.add(2, "FAILED")
    assert pd.check(stack.signed_in()) == 1
    assert _err(capsys) == (
        "purpose check: FAILED: 1 ended reservation(s) have no purpose suggestion after "
        "the drain; once the stack leaves the AI mock the purpose sweep can send them to "
        ".env's provider"
    )
    assert {m for m, _ in stack.requests} == {"GET"}


def test_the_check_fails_when_the_list_is_refused(capsys):
    stack = FakeStack()
    stack.admin = False
    assert pd.check(stack.signed_in()) == 1
    assert _err(capsys).startswith(
        "purpose check: FAILED: listing reservations, GET /api/reservations/ answered HTTP 403"
    )


# --- The report ---------------------------------------------------------------------


def test_the_report_prints_the_counts_and_writes_nothing(capsys):
    stack = FakeStack()
    stack.add(1, "COMPLETED", suggestion=SUGGESTION)
    stack.add(2, "CANCELLED")
    stack.add(3, "ACTIVE")
    stack.add(4, "ACTIVE")
    stack.add(5, "PENDING")
    assert pd.report(stack.signed_in()) == 0
    assert capsys.readouterr().out == (
        "purpose report: at this reading, 1 ended reservation(s) without a purpose "
        "suggestion and 3 not ended (PENDING 1, PENDING_PROVISION 0, ACTIVE 2); .env's "
        "provider may classify each of them (a reading, not a check)\n"
    )
    assert {m for m, _ in stack.requests} == {"GET"}


@pytest.mark.parametrize(
    ("broken", "reason"),
    [
        (
            "refused",
            "listing reservations, GET /api/reservations/ answered HTTP 403 (the step "
            "signs in as the seed's admin: SUPERADMIN_EMAIL in .env)",
        ),
        ("transport", "GET /api/reservations/ failed: ConnectError"),
        ("unreadable", "JSONDecodeError"),
    ],
)
def test_the_report_never_fails(capsys, broken, reason):
    stack = FakeStack()
    stack.add(1, "CANCELLED")
    client = stack.signed_in()
    if broken == "refused":
        stack.admin = False
    elif broken == "transport":
        stack.broken.add(("GET", "/api/reservations/"))
    else:
        client._transport = httpx.MockTransport(lambda request: httpx.Response(200, text="<"))
    assert pd.report(client) == 0
    assert capsys.readouterr().out == (
        f"purpose report: no counts read ({reason}); a report only, the gate goes on\n"
    )


def test_main_s_report_exits_0_on_an_error_outside_the_reads(capsys, through_main, monkeypatch):
    def broken_client(base_url):
        raise httpx.InvalidURL("no")

    monkeypatch.setattr(pd, "_client", broken_client)
    assert pd.main(["report"]) == 0
    assert capsys.readouterr().out == (
        "purpose report: no counts read (InvalidURL); a report only, the gate goes on\n"
    )


# --- main: the sign-in and the arguments --------------------------------------------


@pytest.fixture
def through_main(monkeypatch):
    stack = FakeStack()
    monkeypatch.setenv("SEED_EMAIL", "gate-admin@example.com")
    monkeypatch.setenv("SEED_PASSWORD", "fixed-test-value")
    monkeypatch.setattr(pd, "_client", lambda base_url: stack.client())
    return stack


@pytest.mark.parametrize(("mode", "step"), [("drain", "purpose drain"), ("check", "purpose check")])
def test_a_refused_sign_in_stops_the_step(capsys, through_main, mode, step):
    through_main.login_status = 401
    through_main.add(1, "CANCELLED")
    assert pd.main([mode]) == 1
    assert _err(capsys) == (
        f"{step}: FAILED: signing in as gate-admin@example.com answered HTTP 401 (the step "
        "signs in as the seed's admin: SUPERADMIN_EMAIL in .env)"
    )
    assert through_main.requests == [("POST", "/api/auth/login")]


def test_a_refused_sign_in_does_not_fail_the_report(capsys, through_main):
    through_main.login_status = 401
    assert pd.main(["report"]) == 0
    assert capsys.readouterr().out == (
        "purpose report: no counts read (signing in as gate-admin@example.com answered "
        "HTTP 401 (the step signs in as the seed's admin: SUPERADMIN_EMAIL in .env)); a "
        "report only, the gate goes on\n"
    )


def test_main_signs_in_once_with_the_seed_credentials_and_drains(capsys, through_main):
    through_main.add(1, "CANCELLED")
    assert pd.main(["drain"]) == 0
    assert through_main.logins == [
        {"email": "gate-admin@example.com", "password": "fixed-test-value"}
    ]
    assert "remaining 0" in capsys.readouterr().out


def test_main_runs_the_report(capsys, through_main):
    through_main.add(1, "ACTIVE")
    assert pd.main(["report"]) == 0
    assert "0 ended reservation(s) without a purpose suggestion and 1 not ended" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize("seconds", ["0", "-5", "nan", "inf"])
def test_main_refuses_a_bound_that_is_not_a_positive_number(capsys, through_main, seconds):
    with pytest.raises(SystemExit) as exit_info:
        pd.main(["drain", "--seconds", seconds])
    assert exit_info.value.code == 2
    assert "--seconds must be a finite number above 0" in capsys.readouterr().err
    assert through_main.requests == []


# --- Wiring -------------------------------------------------------------------------


def test_the_mock_model_is_the_ai_mocks():
    tree = ast.parse((REPO_ROOT / "infra" / "ai-mock" / "ai_mock.py").read_text())
    models = [
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "MODEL" for t in node.targets)
    ]
    assert models == [pd.MOCK_MODEL]


def test_the_script_is_linted_by_make_and_ci():
    makefile = (REPO_ROOT / "Makefile").read_text().splitlines()
    root_py = [line for line in makefile if line.startswith("ROOT_PY :=")]
    assert len(root_py) == 1 and "scripts/purpose_drain.py" in root_py[0].split()
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text().splitlines()
    ruff_steps = [line for line in ci if "uv run ruff" in line]
    assert len(ruff_steps) == 2
    assert all("scripts/purpose_drain.py" in line.split() for line in ruff_steps)
