"""Leave no purpose-classification backlog behind a gate (issue #2076).

Usage, from the repo root (the Makefile targets run it this way):

    uv run python scripts/purpose_drain.py drain [--seconds N]   # _gate-purpose-drain
    uv run python scripts/purpose_drain.py check                 # _gate-purpose-check

During the stack phase of `make everything` the reservations service runs its purpose
sweep once a day (`PURPOSE_CLASSIFY_INTERVAL_SECONDS=86400` in
docker-compose.ai-mock.yml), while every cancel, release, auto-complete, and failure
stamps the reservation for classification (RES-PURPOSE-4). So at the gate's end a few
hundred ended reservations wait for a suggestion, and once `_gate-ai-mock-off` puts the
stack back on `.env`'s provider, whose override sweep wakes every 5 seconds, that
provider would classify every one of them. The two modes keep that from happening,
through the product's own routes only: no SQL and no route of their own.

`drain` runs while the ai-orchestrator still answers from the scripted AI mock:

1. Signs in once as the admin the seed signs in as (`seedtools.client`'s credential
   ladder: SEED_EMAIL and SEED_PASSWORD, then SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD
   from the environment, then from the repo-root `.env`), at the seed's base URL
   (SEED_BASE_URL, then HERD_BASE_URL, which the Makefile exports). One sign-in per run,
   so the run spends one attempt of the per-source sign-in allowance (IAM-LOGIN-7).
2. Reads `GET /ai/status` and stops, having classified nothing, unless its `model` is
   the AI mock's (`MOCK_MODEL`, equal to `MODEL` in infra/ai-mock/ai_mock.py) and its
   `purpose_classification` is true. So the drain never sends a row to a real model.
3. Lists every ended reservation (`GET /reservations/?all=true` with the three terminal
   statuses, oldest first, every page) and keeps those with no `purpose_suggestion`:
   the rows pending at the start. A row that already has a suggestion is never touched.
4. For each pending row, calls Classify now (`POST
   /reservations/admin/purpose-review/{id}/classify`), which runs the sweep's own
   single-row classifier against the mock and ignores the attempt cap
   (RES-PURPOSE-13). A row that holds a suggestion afterwards (from this call, or a
   409 `already_suggested` because another writer, such as the sweep, classified it
   first) is dismissed at once
   through `POST /reservations/admin/purpose-review/{id}/dismiss`, which sets only its
   dismissal time (RES-PURPOSE-11), so the Purpose Review page does not list it
   (RES-PURPOSE-9). A 409 `not_eligible` is a row that was never stamped, which the
   sweep never selects (an ended row from before the stamp existed): it is counted as
   not requested and left alone. A 200 whose outcome stored nothing (the mock's answer
   was unusable, or the call to it failed or timed out) leaves the row for the next
   pass; there are at most `PASSES` passes.
5. Prints one line: `purpose drain: pending at start P, classified C, dismissed D, not
   requested N, remaining R`. R is the rows pending at the start that still have no
   suggestion and were not found unrequested. R above 0 fails the run (exit 1) with a
   line that names the step, the count, and why: the bound ran out, or the passes did.
   The bound is `--seconds` (default `DEFAULT_SECONDS`) from the start of the drain,
   after the sign-in: no request is sent past it, each request's timeout is the time
   left (at least one second, at most `REQUEST_SECONDS`), and a dismiss it stops fails
   the run too.

`check` runs after the switch and changes nothing. It counts the ended reservations
with no suggestion and fails (exit 1) when there is one. Every ended reservation is
stamped (RES-PURPOSE-4), so that count includes every row the sweep can select under
any `PURPOSE_CLASSIFY_MAX_ATTEMPTS`; it also counts a row capped under the running cap,
and an ended row from before the stamp existed, which the sweep does not select. It
also prints how many reservations have not ended: none of those is pending now, and
each is classified by the provider the stack runs when it ends.

Any answer the steps above do not expect (a refused sign-in, a non-admin account's 403,
a 5xx, another 4xx) stops the run with exit 1 and a line that names the request and its
status, and a transport error stops it with a line that names the request and the
error's class; never a response body. The drain prints its counts so far with it.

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
from collections.abc import Callable, Iterable
from dataclasses import dataclass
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
# with no suggestion (issue #2076), and its load phase cannot end more reservations
# than it sends requests (798 in the recorded run of tests/unit/fixtures/gate_summary/
# green.txt). Drained by hand on the mock through the 5-second sweep, those 259 took
# about 90 seconds, about 65 of them the sweep's sleeps between 13 ticks, so a mock
# classification costs about 0.1 s; a dismiss is one indexed write. At 0.3 s a row,
# 900 seconds covers 3,000 rows, more than both figures together. Each request's own
# timeout is at most REQUEST_SECONDS and never past the bound.
DEFAULT_SECONDS = 900.0
REQUEST_SECONDS = 60.0
PASSES = 3
DRAIN = "purpose drain"
CHECK = "purpose check"


class StepFailed(Exception):
    """A request the step does not expect an answer to; the message is the reason."""


@dataclass
class Counts:
    pending_at_start: int = 0
    classified: int = 0
    dismissed: int = 0
    not_requested: int = 0

    @property
    def remaining(self) -> int:
        return self.pending_at_start - self.classified - self.not_requested

    def line(self) -> str:
        return (
            f"pending at start {self.pending_at_start}, classified {self.classified}, "
            f"dismissed {self.dismissed}, not requested {self.not_requested}, "
            f"remaining {self.remaining}"
        )


def _refused(response: httpx.Response, what: str) -> StepFailed:
    hint = ""
    if response.status_code in (401, 403):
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
    """Every reservation in `statuses`, oldest first, each id once. Oldest first, so a
    reservation that ends during the walk can only repeat a row, never hide one."""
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
        if len(data["items"]) < PAGE_SIZE or skip + PAGE_SIZE >= data["total"]:
            return list(seen.values())
        skip += PAGE_SIZE
    raise StepFailed(f"the reservation list did not end within {MAX_PAGES} pages")


def count_live(api: Api) -> int:
    params: list[tuple[str, str | int]] = [("all", "true"), ("limit", 1)]
    params += [("status", s) for s in LIVE_STATUSES]
    response = api.send("GET", "/reservations/", params=params)
    if response.status_code != 200:
        raise _refused(response, "counting live reservations,")
    return int(response.json()["total"])


def _error_word(response: httpx.Response) -> object:
    try:
        body = response.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail.get("error") if isinstance(detail, dict) else None


def classify(api: Api, rid: str) -> str:
    """Classify now on one row: `suggested` when the row holds a suggestion afterwards,
    `not_requested` when it was never stamped, `none` when the call stored nothing."""
    response = api.send("POST", f"/reservations/admin/purpose-review/{rid}/classify")
    if response.status_code == 200:
        return "suggested" if response.json().get("purpose_suggestion") is not None else "none"
    if response.status_code == 409:
        word = _error_word(response)
        if word == "already_suggested":
            return "suggested"
        if word == "not_eligible":
            return "not_requested"
    if response.status_code == 503:
        raise StepFailed(
            f"Classify now on {rid} answered HTTP 503: purpose classification is off on "
            "the ai-orchestrator"
        )
    raise _refused(response, "Classify now,")


def dismiss(api: Api, rid: str) -> None:
    response = api.send("POST", f"/reservations/admin/purpose-review/{rid}/dismiss")
    if response.status_code != 200:
        raise _refused(response, "dismissing a suggestion,")


def drain(client: httpx.Client, seconds: float, clock: Callable[[], float] = time.monotonic) -> int:
    """The drain (module docstring, `drain`) on a signed-in client; returns the exit
    status."""
    api = Api(client, clock() + seconds, clock)
    counts = Counts()
    ran_out = False
    try:
        require_the_mock(api)
        todo = [
            str(r["id"])
            for r in list_reservations(api, TERMINAL_STATUSES)
            if r.get("purpose_suggestion") is None
        ]
        counts.pending_at_start = len(todo)
        for _pass in range(PASSES):
            left: list[str] = []
            for index, rid in enumerate(todo):
                if api.past_deadline():
                    ran_out = True
                    left.extend(todo[index:])
                    break
                outcome = classify(api, rid)
                if outcome == "suggested":
                    counts.classified += 1
                    dismiss(api, rid)
                    counts.dismissed += 1
                elif outcome == "not_requested":
                    counts.not_requested += 1
                else:
                    left.append(rid)
            todo = left
            if not todo or ran_out:
                break
    except StepFailed as exc:
        print(f"{DRAIN}: FAILED: {exc} ({counts.line()})", file=sys.stderr)
        return 1
    if counts.remaining:
        why = (
            f"the {seconds:g} s bound ran out"
            if ran_out
            else f"{PASSES} passes of Classify now on the AI mock stored no suggestion for them"
        )
        print(
            f"{DRAIN}: FAILED: {counts.remaining} reservation(s) still wait for purpose "
            f"classification: {why} ({counts.line()})",
            file=sys.stderr,
        )
        return 1
    print(f"{DRAIN}: {counts.line()}")
    return 0


def check(client: httpx.Client) -> int:
    """The check (module docstring, `check`) on a signed-in client; returns the exit
    status."""
    api = Api(client)
    try:
        waiting = sum(
            1
            for r in list_reservations(api, TERMINAL_STATUSES)
            if r.get("purpose_suggestion") is None
        )
        live = count_live(api)
    except StepFailed as exc:
        print(f"{CHECK}: FAILED: {exc}", file=sys.stderr)
        return 1
    later = f"{live} reservation(s) have not ended; each is classified when it ends"
    if waiting:
        print(
            f"{CHECK}: FAILED: {waiting} ended reservation(s) have no purpose suggestion, "
            "so the purpose sweep can send them to the provider the stack now runs; "
            f"`make gate-purpose-drain` classifies them on the AI mock ({later})",
            file=sys.stderr,
        )
        return 1
    print(f"{CHECK}: 0 ended reservations wait for purpose classification ({later})")
    return 0


def _client(base_url: str) -> httpx.Client:
    # The stack's certificate is self-signed; seedtools.client does not verify it either.
    return httpx.Client(base_url=base_url.rstrip("/"), verify=False, timeout=REQUEST_SECONDS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=("drain", "check"))
    parser.add_argument("--seconds", type=float, default=DEFAULT_SECONDS)
    parser.add_argument("--base-url", default=None)
    args = parser.parse_args(argv)
    if not (math.isfinite(args.seconds) and args.seconds > 0):
        parser.error("--seconds must be a finite number above 0")

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from seedtools import client as seed_client

    email, credential = seed_client.resolve_credentials()
    step = DRAIN if args.mode == "drain" else CHECK
    with _client(args.base_url or seed_client.BASE) as client:
        try:
            sign_in(Api(client), email, credential)
        except StepFailed as exc:
            print(f"{step}: FAILED: {exc}", file=sys.stderr)
            return 1
        if args.mode == "drain":
            return drain(client, args.seconds)
        return check(client)


if __name__ == "__main__":
    sys.exit(main())
