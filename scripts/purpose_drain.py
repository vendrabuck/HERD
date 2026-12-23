"""Hand `.env`'s provider no purpose-classification backlog at a gate's end (issue #2076).

Usage, from the repo root (the Makefile targets run it this way):

    uv run python scripts/purpose_drain.py drain [--seconds N]   # _gate-purpose-drain
    uv run python scripts/purpose_drain.py check                 # _gate-purpose-check
    uv run python scripts/purpose_drain.py report                # _gate-purpose-report

During the stack phase of `make everything` the reservations service runs its purpose
sweep once a day (`PURPOSE_CLASSIFY_INTERVAL_SECONDS=86400` in
docker-compose.ai-mock.yml), while every cancel, release, auto-complete, and failure
stamps the reservation for classification (RES-PURPOSE-4). So at the gate's end a few
hundred ended reservations wait for a suggestion, and once `_gate-ai-mock-off` puts the
stack back on `.env`'s provider, whose override sweep wakes every 5 seconds (and once at
startup), that provider would classify every one of them. The three modes work through
the product's own routes only: no SQL and no route of their own. `everything` runs
`drain` and `check` while the ai-orchestrator still answers from the scripted AI mock,
then `_gate-ai-mock-off`, then `report`.

`drain`:

1. Signs in once as the admin the seed signs in as (`seedtools.client`'s credential
   ladder: SEED_EMAIL and SEED_PASSWORD, then SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD
   from the environment, then from the repo-root `.env`), at the seed's base URL
   (SEED_BASE_URL, then HERD_BASE_URL, which the Makefile exports). One sign-in per run,
   so the run spends one attempt of the per-source sign-in allowance (IAM-LOGIN-7).
2. Reads `GET /ai/status` and stops, having classified nothing, unless its `model` is
   exactly the AI mock's (`MOCK_MODEL`, equal to `MODEL` in infra/ai-mock/ai_mock.py)
   and its `purpose_classification` is true. The route reports the model, not the base
   URL: a config-UI save (config.json outranks the mock file's literals) that points
   AI_BASE_URL elsewhere while the model still reads `herd-ai-mock` passes this
   refusal, and Classify now then goes to that URL.
3. Works in passes until a pass finds nothing to do. Each pass lists every ended
   reservation (`GET /reservations/?all=true` with the three terminal statuses, oldest
   first, every page) and takes the ones with no `purpose_suggestion`, plus the rows an
   earlier pass left without one. A row this step never listed without a suggestion is
   never touched, so a suggestion that existed before the step saw the row is never
   dismissed. A reservation that ends while the drain runs is listed by the next pass.
4. For each row taken, calls Classify now (`POST
   /reservations/admin/purpose-review/{id}/classify`), which runs the sweep's own
   single-row classifier against the mock and ignores the attempt cap
   (RES-PURPOSE-13). A row that holds a suggestion afterwards (from this call, or a 409
   `already_suggested` because another writer, such as the sweep, classified it after
   this step listed it without one) is dismissed at once through `POST
   /reservations/admin/purpose-review/{id}/dismiss`, which sets only its dismissal time
   (RES-PURPOSE-11), so the Purpose Review page does not list it (RES-PURPOSE-9). A 409
   `not_eligible` is an ended row that was never stamped, which the sweep never
   selects (an ended row from before the stamp existed): it is counted as not
   requested, never sent again, and fails the step, because the check below would
   fail on it. A 200 whose outcome stored nothing (the mock's answer was unusable, or
   the call to it failed or timed out) leaves the row for the next pass, which starts
   `PAUSE_SECONDS` later (never past the bound).
5. Prints one line: `purpose drain: passes P, pending seen S, classified C, dismissed
   D, not requested N, remaining R`. P counts the passes that found a row to work on
   (the last listing, which finds none, is not one); S counts every row the step
   listed ended with no suggestion; R counts those that still have none and were not
   found unrequested. The step fails (exit 1) with a line that names the step, the
   count, and why when R or N is above 0 (R: the bound ran out, or `PASSES` passes
   ran out and a listing still found rows), and when the bound runs out before a
   listing finds no row to work on. The bound is `--seconds` (default
   `DEFAULT_SECONDS`) from the start of the drain, after the sign-in: no request is
   sent past it, each request's timeout is the time left (at least one second, at
   most `REQUEST_SECONDS`), and a dismiss it stops fails the run too.

`check` changes nothing. It lists the ended reservations and fails (exit 1) when one
has no suggestion. Run right after the drain, on the mock, it reads what the drain
left: a row can fail it only by ending in the seconds between the drain's last listing
and the check's own. It cannot tell a stamped row from an unstamped one (the list
does not say), so it counts both; the drain fails on an unstamped row first.

`report` changes nothing and never fails: any error it meets (a refused sign-in, an
error answer, a transport error, an answer it cannot read) ends it with exit 0 and a
line saying why it read no counts; otherwise it prints `purpose report: ...` with the
counts. It runs
after the switch, so its counts are a reading at that moment, not proof of anything:
the ended reservations with no suggestion (the recreated reservations sweeps once at
startup, so the provider may already be classifying those), and the reservations
that have not ended, by status. Each of those is classified by `.env`'s provider when
it ends: a seeded demo reservation (`SEED_FRR=1` books one for 8 hours), and a load
reservation of a locust that was killed before it released it (5 to 9 minutes long).

Any answer the steps above do not expect (a refused sign-in, a non-admin account's 403,
a 5xx, another 4xx) stops `drain` and `check` with exit 1 and a line that names the
request and its status, and a transport error stops them with a line that names the
request and the error's class; never a response body. The drain prints its counts so
far with it.

What a dismissed row means later: the sweep selects only rows with no suggestion
(RES-PURPOSE-5), and an admin backfill (`POST /admin/purpose/backfill`) touches only
rows with no suggestion (RES-PURPOSE-12), so neither ever sends a drained row to a
provider again. Its mock suggestion stays on the row: dismissal keeps it.
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]

# The AI mock's model name (infra/ai-mock/ai_mock.py's MODEL, which
# docker-compose.ai-mock.yml sets as the ai-orchestrator's AI_MODEL);
# tests/unit/test_purpose_drain.py fails when the two differ.
MOCK_MODEL = "herd-ai-mock"
TERMINAL_STATUSES = ("COMPLETED", "CANCELLED", "FAILED")
LIVE_STATUSES = ("PENDING", "PENDING_PROVISION", "ACTIVE")
# The list route's cap on `limit`, and the most pages one walk asks for (the services'
# shared LIST_WALK_MAX_PAGES, as seedtools.client's LISTING_MAX_PAGES).
PAGE_SIZE = 500
MAX_PAGES = 200
# The bound, sized for a full `make everything`. Its 2026-12-13 run left 259 ended rows
# with no suggestion (issue #2076), about 15 of them from the load phase. Drained by
# hand on the mock through the 5-second sweep, those 259 took about 90 seconds, about
# 65 of them the sweep's sleeps between 13 ticks, so a mock classification costs about
# 0.1 s; a dismiss is one indexed write. At 0.3 s a row, 900 seconds covers 3,000 rows,
# more than ten times that run's count. Each request's own timeout is at most
# REQUEST_SECONDS and never past the bound.
DEFAULT_SECONDS = 900.0
REQUEST_SECONDS = 60.0
# The most passes that find a row to work on. A row whose Classify now stores nothing
# is retried once a pass, so it fails the step after PASSES tries; a reservation that
# ends during the drain adds a pass.
PASSES = 5
PAUSE_SECONDS = 5.0
DRAIN = "purpose drain"
CHECK = "purpose check"
REPORT = "purpose report"


class StepFailed(Exception):
    """A request the step does not expect an answer to; the message is the reason."""


@dataclass
class Counts:
    passes: int = 0
    seen: set[str] = field(default_factory=set)
    classified: set[str] = field(default_factory=set)
    dismissed: int = 0
    not_requested: set[str] = field(default_factory=set)

    @property
    def remaining(self) -> int:
        return len(self.seen - self.classified - self.not_requested)

    def line(self) -> str:
        return (
            f"passes {self.passes}, pending seen {len(self.seen)}, "
            f"classified {len(self.classified)}, dismissed {self.dismissed}, "
            f"not requested {len(self.not_requested)}, remaining {self.remaining}"
        )


def _refused(response: httpx.Response, what: str) -> StepFailed:
    hint = ""
    if response.status_code == 401:
        hint = (
            " (the step signs in once; its access token may have expired: "
            "AUTH_ACCESS_TOKEN_EXPIRE_MINUTES)"
        )
    elif response.status_code == 403:
        hint = " (the step signs in as the seed's admin: SUPERADMIN_EMAIL in .env)"
    return StepFailed(
        f"{what} {response.request.method} {response.request.url.path} answered "
        f"HTTP {response.status_code}{hint}"
    )


class Api:
    """The stack's API through one signed-in client, under an optional bound: past
    `deadline` (a `clock()` reading) no request is sent, and each request's timeout is
    REQUEST_SECONDS or the time left, whichever is less, at least one second."""

    def __init__(
        self,
        client: httpx.Client,
        deadline: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.client = client
        self.deadline = deadline
        self.clock = clock

    def past_deadline(self) -> bool:
        return self.deadline is not None and self.clock() >= self.deadline

    def time_left(self) -> float | None:
        return None if self.deadline is None else self.deadline - self.clock()

    def send(self, method: str, path: str, **kw) -> httpx.Response:
        # The path as the stack sees it (with the base URL's `/api`), as _refused names it.
        shown = self.client.base_url.path.rstrip("/") + path
        timeout = REQUEST_SECONDS
        if self.deadline is not None:
            left = self.deadline - self.clock()
            if left <= 0:
                raise StepFailed(f"the bound ran out before {method} {shown}")
            timeout = max(1.0, min(REQUEST_SECONDS, left))
        try:
            return self.client.request(method, path, timeout=timeout, **kw)
        except httpx.HTTPError as exc:
            raise StepFailed(f"{method} {shown} failed: {type(exc).__name__}") from None


def sign_in(api: Api, email: str, credential: str) -> None:
    """Sign in once and send the token on every later request of the client."""
    response = api.send("POST", "/auth/login", json={"email": email, "password": credential})
    if response.status_code != 200:
        raise StepFailed(
            f"signing in as {email} answered HTTP {response.status_code} "
            "(the step signs in as the seed's admin: SUPERADMIN_EMAIL in .env)"
        )
    token = response.json()["access_token"]
    api.client.headers["Authorization"] = f"Bearer {token}"


def require_the_mock(api: Api) -> None:
    response = api.send("GET", "/ai/status")
    if response.status_code != 200:
        raise _refused(response, "reading the AI status,")
    body = response.json()
    if body.get("model") != MOCK_MODEL:
        raise StepFailed(
            f"the ai-orchestrator is not on the AI mock (its model is not {MOCK_MODEL}), "
            "so nothing was classified; `make gate-purpose-drain` puts it on the mock first"
        )
    if body.get("purpose_classification") is not True:
        raise StepFailed("the ai-orchestrator reports purpose classification off")


def list_reservations(api: Api, statuses: Iterable[str]) -> list[dict]:
    """Every reservation in `statuses`, oldest first, each id once. Over
    `TERMINAL_STATUSES`, a reservation that ends during the walk joins the list, so it can
    only repeat a row, never hide one. Over `LIVE_STATUSES` it leaves the list and can hide
    the next row; only the count the report prints reads that list. The walk ends on a short
    page, or once the distinct rows read reach a `total` that is a JSON integer at or above
    0 and no boolean; any other `total` fails the step (issue #2021, the seed's
    `walk_listing` rule)."""
    params: list[tuple[str, str | int]] = [
        ("all", "true"),
        ("sort_by", "created_at"),
        ("sort_dir", "asc"),
        ("limit", PAGE_SIZE),
    ]
    params += [("status", s) for s in statuses]
    seen: dict[str, dict] = {}
    skip = 0
    for _page in range(MAX_PAGES):
        response = api.send("GET", "/reservations/", params=[*params, ("skip", skip)])
        if response.status_code != 200:
            raise _refused(response, "listing reservations,")
        data = response.json()
        for item in data["items"]:
            seen.setdefault(str(item["id"]), item)
        total = data.get("total")
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            raise StepFailed("the reservation list answered no usable total")
        if len(data["items"]) < PAGE_SIZE or len(seen) >= total:
            return list(seen.values())
        skip += PAGE_SIZE
    raise StepFailed(f"the reservation list did not end within {MAX_PAGES} pages")


def unsuggested(api: Api) -> list[str]:
    """The ids of the ended reservations with no suggestion, oldest first."""
    return [
        str(r["id"])
        for r in list_reservations(api, TERMINAL_STATUSES)
        if r.get("purpose_suggestion") is None
    ]


def _error_word(response: httpx.Response) -> object:
    try:
        body = response.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail.get("error") if isinstance(detail, dict) else None


def classify(api: Api, rid: str) -> tuple[str, str | None]:
    """Classify now on one row: (`suggested`, None) when the row holds a suggestion
    afterwards, (`not_requested`, None) when it was never stamped, and (`none`, the
    200's outcome) when the call stored nothing."""
    response = api.send("POST", f"/reservations/admin/purpose-review/{rid}/classify")
    if response.status_code == 200:
        body = response.json()
        if body.get("purpose_suggestion") is not None:
            return "suggested", None
        return "none", str(body.get("outcome"))
    word = _error_word(response)
    if response.status_code == 409:
        if word == "already_suggested":
            return "suggested", None
        if word == "not_eligible":
            return "not_requested", None
    if response.status_code == 503 and word == "purpose_classification_disabled":
        raise StepFailed(
            f"Classify now on {rid} answered HTTP 503: purpose classification is off on "
            "the ai-orchestrator"
        )
    raise _refused(response, "Classify now,")


def dismiss(api: Api, rid: str) -> None:
    response = api.send("POST", f"/reservations/admin/purpose-review/{rid}/dismiss")
    if response.status_code != 200:
        raise _refused(response, "dismissing a suggestion,")


def drain(
    client: httpx.Client,
    seconds: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """The drain (module docstring, `drain`) on a signed-in client; returns the exit
    status."""
    api = Api(client, clock() + seconds, clock)
    counts = Counts()
    retry: list[str] = []
    last_outcome: str | None = None
    why = ""
    try:
        require_the_mock(api)
        while not why:
            if retry:
                left = api.time_left() or 0.0
                sleep(max(0.0, min(PAUSE_SECONDS, left)))
            if api.past_deadline():
                why = f"the {seconds:g} s bound ran out"
                break
            listed = unsuggested(api)
            listed_now = set(listed)
            todo = listed + [rid for rid in retry if rid not in listed_now]
            # A row is taken only once this step has seen it ended with no suggestion
            # (listed now, or by an earlier pass, which `retry` holds); an unrequested
            # row is never sent again.
            todo = [rid for rid in todo if rid not in counts.not_requested]
            counts.seen.update(todo)
            if not todo:
                break
            if counts.passes == PASSES:
                why = f"{PASSES} passes ran out and the last listing still found rows"
                if last_outcome is not None:
                    why += f" (the last Classify now that stored nothing: outcome {last_outcome})"
                break
            counts.passes += 1
            retry = []
            for rid in todo:
                if api.past_deadline():
                    why = f"the {seconds:g} s bound ran out"
                    break
                outcome, detail = classify(api, rid)
                if outcome == "suggested":
                    counts.classified.add(rid)
                    dismiss(api, rid)
                    counts.dismissed += 1
                elif outcome == "not_requested":
                    counts.not_requested.add(rid)
                else:
                    last_outcome = detail
                    retry.append(rid)
    except StepFailed as exc:
        print(f"{DRAIN}: FAILED: {exc} ({counts.line()})", file=sys.stderr)
        return 1
    if counts.remaining:
        print(
            f"{DRAIN}: FAILED: {counts.remaining} reservation(s) still wait for purpose "
            f"classification: {why} ({counts.line()})",
            file=sys.stderr,
        )
        return 1
    if why:
        print(
            f"{DRAIN}: FAILED: {why} before a listing found no row to work on ({counts.line()})",
            file=sys.stderr,
        )
        return 1
    if counts.not_requested:
        print(
            f"{DRAIN}: FAILED: {len(counts.not_requested)} ended reservation(s) were never "
            "requested for classification (Classify now answered not_eligible), so the "
            f"drain cannot give them a suggestion and the check would fail on them "
            f"({counts.line()})",
            file=sys.stderr,
        )
        return 1
    print(f"{DRAIN}: {counts.line()}")
    return 0


def check(client: httpx.Client) -> int:
    """The check (module docstring, `check`) on a signed-in client; returns the exit
    status."""
    try:
        waiting = len(unsuggested(Api(client)))
    except StepFailed as exc:
        print(f"{CHECK}: FAILED: {exc}", file=sys.stderr)
        return 1
    if waiting:
        print(
            f"{CHECK}: FAILED: {waiting} ended reservation(s) have no purpose suggestion "
            "after the drain; once the stack leaves the AI mock the purpose sweep can send "
            "them to .env's provider",
            file=sys.stderr,
        )
        return 1
    print(f"{CHECK}: 0 ended reservations wait for purpose classification")
    return 0


def _no_report(exc: Exception) -> int:
    reason = str(exc) if isinstance(exc, StepFailed) else type(exc).__name__
    print(f"{REPORT}: no counts read ({reason}); a report only, the gate goes on")
    return 0


def report(client: httpx.Client) -> int:
    """The report (module docstring, `report`) on a signed-in client; always 0."""
    api = Api(client)
    try:
        waiting = len(unsuggested(api))
        live = Counter(str(r.get("status")) for r in list_reservations(api, LIVE_STATUSES))
    except Exception as exc:  # a reading only: no error of its own fails the gate
        return _no_report(exc)
    by_status = ", ".join(f"{s} {live[s]}" for s in LIVE_STATUSES)
    print(
        f"{REPORT}: at this reading, {waiting} ended reservation(s) without a purpose "
        f"suggestion and {sum(live.values())} not ended ({by_status}); .env's provider "
        "may classify each of them (a reading, not a check)"
    )
    return 0


def _client(base_url: str) -> httpx.Client:
    # The stack's certificate is self-signed; seedtools.client does not verify it either.
    return httpx.Client(base_url=base_url.rstrip("/"), verify=False, timeout=REQUEST_SECONDS)


STEPS = {"drain": DRAIN, "check": CHECK, "report": REPORT}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=tuple(STEPS))
    parser.add_argument("--seconds", type=float, default=DEFAULT_SECONDS)
    parser.add_argument("--base-url", default=None)
    args = parser.parse_args(argv)
    if not (math.isfinite(args.seconds) and args.seconds > 0):
        parser.error("--seconds must be a finite number above 0")

    if args.mode != "report":
        return _run(args)
    try:
        return _run(args)
    except Exception as exc:  # a reading only: no error of its own fails the gate
        return _no_report(exc)


def _run(args: argparse.Namespace) -> int:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from seedtools import client as seed_client

    email, credential = seed_client.resolve_credentials()
    with _client(args.base_url or seed_client.BASE) as client:
        try:
            sign_in(Api(client), email, credential)
        except StepFailed as exc:
            if args.mode == "report":
                return _no_report(exc)
            print(f"{STEPS[args.mode]}: FAILED: {exc}", file=sys.stderr)
            return 1
        if args.mode == "drain":
            return drain(client, args.seconds)
        if args.mode == "check":
            return check(client)
        return report(client)


if __name__ == "__main__":
    sys.exit(main())
