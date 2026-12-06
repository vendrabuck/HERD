"""A bounded worker pool and a polite request helper for the seed (issue #1307).

User creation is the seed's bcrypt-bound phase: every `POST /auth/register`
hashes one password at cost 12, about a fifth of a second of one core. Auth runs
that work on `max(1, min(MAX_AUTO_HASH_THREADS, cpus // 2))` worker threads
unless an operator sets `AUTH_PASSWORD_HASH_THREADS` (IAM-HASH-7,
`services/auth/app/services/passwords.py`): 4 on a host where auth sees 8 or
more CPUs, 2 on the nightly's 4-vCPU runner. A serial seed leaves all but one of
them idle. `run_bounded` runs the creates on `USER_POOL_SIZE` (4) threads, never
more:

- The pool is as wide as auth's MAXIMUM automatic thread count, so on a host
  where auth runs 4 hashing threads every registration in flight has one, and
  more workers would only queue inside auth. Where auth runs fewer (2 on a 4-vCPU
  runner), the requests beyond its threads wait for a hashing slot inside auth:
  two at a time there, each for about one hash, a fifth of a second. Auth answers
  503 only when a request has waited `HASH_WAIT_SECONDS` (5) for a slot, or when
  `HASH_MAX_WAITING_PER_THREAD` (25) requests per thread already wait (50 with 2
  threads); two waiting for a fifth of a second is far under both.
- The seed registers as the superadmin, and a registration that carries an
  admin's token does not count against the per-source attempt allowance (60 at
  once, one more a second; IAM-LOGIN-7). Should a 429 come anyway (a token that
  no longer verifies), `send_with_retry` waits the answer's `Retry-After`, the
  time until the next attempt refills, and asks once more; it never sends again
  sooner. A 503 (the hashing pool at capacity, `Retry-After: 5`; or the bulk
  cabling route when inventory could not confirm a device's group) is waited out
  the same way. Every wait prints one `[seed-wait]` line (see `wait_line`), and
  `WAITS` counts the waits per route for the summary `run_full` prints at the
  end of the run, so a nightly log shows how often the real stack said "not
  now". A wait is slept in slices of `WAIT_SLICE_SECONDS` with `stop` checked
  before each, so a stop set from outside ends a waiting request within one
  slice.
- Every other unexpected answer fails the seed: `SeedRequestError` names the
  method, the route, and the status (never the response's body), and the pool
  stops handing out work, waits for the requests already in flight, and raises
  it. Nothing is skipped quietly. The seed's other requests, sent once with no
  wait, are judged the same way by `expect` (issue #1753), except the few
  best-effort ones `BEST_EFFORT_ROUTES` lists, which `best_effort` judges.

Every answer the seed receives goes to one of those three judges before the seed
reads its status (issue #1753). `on_judged` lets a test see each judgment;
`tests/unit/test_seed_failures.py` fails when a response reached the seed
without one, when its status was read before it, or when a judge was told to
accept a status that is neither a success nor 409.

The pool keeps no thread alive past its return: `run_bounded` joins every worker
before it returns or raises, on success, on a failure, and when `stop` is set
from outside (a seed interrupted while users are still being created).
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Collection, Sequence
from typing import TypeVar

import httpx

T = TypeVar("T")
R = TypeVar("R")

# Auth's MAX_AUTO_HASH_THREADS: the most hashing threads auth runs unless an
# operator sets AUTH_PASSWORD_HASH_THREADS (it runs fewer on a host with fewer
# than 8 CPUs). tests/unit/test_seed_pool.py pins the two equal and below auth's
# per-thread waiting bound.
USER_POOL_SIZE = 4

# Statuses that mean "not now, ask again after Retry-After": the attempt allowance
# (429, IAM-LOGIN-7), the hashing pool at capacity (503, IAM-HASH-7), and the bulk
# cabling route when it cannot confirm device-group membership (503).
RETRYABLE_STATUSES = frozenset({429, 503})
# How often one request may be told to wait before the seed gives up on it. At
# one second a refill and five seconds a busy pool, that is one to five minutes.
MAX_WAITS_PER_REQUEST = 60
# The wait when an answer names none, or names something that is not a number.
DEFAULT_RETRY_AFTER_SECONDS = 1
# The longest single sleep: a wait is slept in slices this long, with `stop`
# checked before each.
WAIT_SLICE_SECONDS = 1

# The one sleep the module calls, a module attribute so a test can replace it.
_sleep = time.sleep

_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class SeedRequestError(RuntimeError):
    """A seed request answered with a status the seed does not accept.

    The message names the method, the route, and the status, plus a `detail`
    the seed wrote itself; it never carries the response's body, which can echo
    what the request sent. `count` and `unit` say how much the failure left
    undone (one request unless the raiser knows more, such as the rows of a bulk
    cabling request), and `phase` is the seed phase it happened in, set by
    whoever knows it (`cli.run_full`, or `cli.main` for a subcommand), for
    `failure_line`.
    """

    def __init__(
        self,
        method: str,
        route: str,
        status: int,
        detail: str = "",
        *,
        count: int = 1,
        unit: str = "request",
    ) -> None:
        self.method = method
        self.route = route
        self.status = status
        self.detail = detail
        self.count = count
        self.unit = unit
        self.phase: str | None = None
        message = f"{method} {route} answered {status}"
        if detail:
            message += f": {detail}"
        super().__init__(message)


def failure_line(error: SeedRequestError) -> str:
    """The one line `python -m seedtools` prints when a request failed the seed."""
    unit = error.unit if error.count == 1 else f"{error.unit}s"
    return (
        f"Seed failed in phase {error.phase or 'unknown'!r}: "
        f"{error.count} {unit} not completed; {error}"
    )


def not_listed(response: httpx.Response, what: str) -> SeedRequestError:
    """The error for a create answered 409 ("already exists") whose row the
    listing read next does not hold: `<method> <route> answered 409: but no <what>
    is listed`."""
    return SeedRequestError(
        response.request.method,
        response.request.url.path,
        response.status_code,
        f"but no {what} is listed",
    )


# Called with every response a judge (`expect`, `send_with_retry`, `best_effort`)
# is handed, the statuses it accepts, and the judge's name, before the judge reads
# the status. None outside the tests, which set it to audit the judgments.
on_judged: Callable[[httpx.Response, frozenset[int], str], None] | None = None


def _judging(response: httpx.Response, accept: Collection[int], judge: str) -> None:
    hook = on_judged
    if hook is not None:
        hook(response, frozenset(accept), judge)


# The seed's best-effort requests, by method and route under the API root (an id
# as `{id}`), each with why it may fail without failing the seed. `best_effort`
# judges their answers; the list in seedtools/cli.py's docstring must equal this
# table, and tests/unit/test_seed_failures.py holds the two equal.
BEST_EFFORT_ROUTES = {
    "GET /reservations/": "the FRR demo's look for a live reservation to reuse",
    "DELETE /reservations/{id}": "the FRR demo's cancel of a stale reservation",
    "POST /reservations/": "the FRR demo's reservation",
    "GET /reservations/{id}": "the FRR demo's wait for its reservation to go ACTIVE",
}


def best_effort(response: httpx.Response, accept: Collection[int], consequence: str) -> bool:
    """Judge the answer to a best-effort request (`BEST_EFFORT_ROUTES`).

    True when its status is in `accept`. Otherwise prints one line,
    `  WARNING: <method> <route> answered <status>; <consequence>`, and returns
    False; it never raises and never quotes the body.
    """
    _judging(response, accept, "best_effort")
    if response.status_code in accept:
        return True
    print(
        f"  WARNING: {response.request.method} {response.request.url.path} answered "
        f"{response.status_code}; {consequence}"
    )
    return False


def expect(response: httpx.Response, accept: Collection[int], detail: str = "") -> httpx.Response:
    """Return `response` when its status is in `accept`, else raise SeedRequestError.

    For the requests the seed sends once, with no wait on a 429 or 503 (they
    never were waited on, and a wait would only lengthen a failing run). The
    error names the request's method, route, and status, and `detail` when given;
    never the body.
    """
    _judging(response, accept, "expect")
    if response.status_code in accept:
        return response
    raise SeedRequestError(
        response.request.method, response.request.url.path, response.status_code, detail
    )


class PoolStopped(RuntimeError):
    """The pool was stopped from outside before every item ran, or a request
    was stopped while it waited out a 429 or 503."""


def retry_after_seconds(response: httpx.Response) -> int:
    """The whole seconds a 429 or 503 asks the caller to wait, at least 1."""
    value = response.headers.get("Retry-After", "")
    try:
        seconds = int(value.strip())
    except ValueError:
        return DEFAULT_RETRY_AFTER_SECONDS
    return max(DEFAULT_RETRY_AFTER_SECONDS, seconds)


def route_of(method: str, path: str) -> str:
    """`<METHOD> <path>` with every id replaced by `{id}`: one key per route."""
    return f"{method} {_ID.sub('{id}', path)}"


class WaitTally:
    """How many times the requests to each route were told to wait (429 or 503).

    `send_with_retry` notes every route it sends to, so a route it sent to and
    never waited on counts zero. `summary()` is the closing block `run_full`
    prints; `reset()` starts a run's count.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waits: dict[str, int] = {}

    def reset(self) -> None:
        with self._lock:
            self._waits.clear()

    def sent(self, method: str, path: str) -> None:
        with self._lock:
            self._waits.setdefault(route_of(method, path), 0)

    def waited(self, method: str, path: str) -> None:
        key = route_of(method, path)
        with self._lock:
            self._waits[key] = self._waits.get(key, 0) + 1

    def counts(self) -> dict[str, int]:
        with self._lock:
            return dict(self._waits)

    def summary(self) -> str:
        """One line per route, in the order the run first sent to each."""
        lines = ["Seed waits on a 429 or 503, per route:"]
        counts = self.counts()
        if not counts:
            lines.append("  no request went through send_with_retry")
        lines.extend(f"  {route}: {count}" for route, count in counts.items())
        return "\n".join(lines)


# The run's tally: `send_with_retry` counts into it unless handed another.
WAITS = WaitTally()


def wait_line(method: str, path: str, status: int, attempt: int, seconds: int) -> str:
    """The line printed for one wait: which request, which attempt, how long."""
    return (
        f"    [seed-wait] {method} {path}: attempt {attempt} answered {status}, waiting {seconds} s"
    )


def _raise_if_stopped(stop: threading.Event | None, method: str, path: str) -> None:
    if stop is not None and stop.is_set():
        raise PoolStopped(f"{method} {path}: stopped while waiting to ask again")


def send_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    accept: frozenset[int],
    json: object | None = None,
    max_waits: int = MAX_WAITS_PER_REQUEST,
    stop: threading.Event | None = None,
    tally: WaitTally | None = None,
) -> httpx.Response:
    """Send one request; wait out a 429 or 503 by its Retry-After, then ask again.

    Returns the response when its status is in `accept`. Raises SeedRequestError
    for any other status, and for a 429 or 503 still answered after `max_waits`
    waits. Each wait prints `wait_line` and counts one in `tally` (`WAITS` by
    default), and is slept in slices of WAIT_SLICE_SECONDS; when `stop` is set
    before a slice, or once the wait is over, it raises PoolStopped instead of
    sleeping on or asking again.
    """
    tally = WAITS if tally is None else tally
    waits = 0
    while True:
        response = client.request(method, url, json=json)
        _judging(response, accept, "send_with_retry")
        path = response.request.url.path
        tally.sent(method, path)
        if response.status_code in accept:
            return response
        if response.status_code in RETRYABLE_STATUSES and waits < max_waits:
            waits += 1
            seconds = retry_after_seconds(response)
            print(wait_line(method, path, response.status_code, waits, seconds))
            tally.waited(method, path)
            remaining = seconds
            while remaining > 0:
                _raise_if_stopped(stop, method, path)
                piece = min(WAIT_SLICE_SECONDS, remaining)
                _sleep(piece)
                remaining -= piece
            _raise_if_stopped(stop, method, path)
            continue
        raise SeedRequestError(method, path, response.status_code)


def run_bounded(
    items: Sequence[T],
    work: Callable[[T], R],
    *,
    workers: int,
    stop: threading.Event | None = None,
) -> list[R]:
    """`[work(item) for item in items]`, on at most `workers` threads at once.

    Results come back in the order of `items`. The first exception any call
    raises stops the pool: no worker takes another item, the calls already
    running finish, every thread is joined, and that exception is raised. Setting
    `stop` from outside does the same and raises PoolStopped. No worker thread is
    alive once this returns or raises.
    """
    if workers < 1:
        raise ValueError("a pool needs at least one worker")
    stop = stop if stop is not None else threading.Event()
    results: list[R | None] = [None] * len(items)
    errors: list[BaseException] = []
    lock = threading.Lock()
    next_index = 0

    def worker() -> None:
        nonlocal next_index
        while True:
            with lock:
                if stop.is_set() or errors or next_index >= len(items):
                    return
                index = next_index
                next_index += 1
            try:
                results[index] = work(items[index])
            except BaseException as exc:  # noqa: BLE001 - re-raised by the caller below
                with lock:
                    errors.append(exc)
                return

    threads = [
        threading.Thread(target=worker, name=f"seed-pool-{n}", daemon=True)
        for n in range(min(workers, max(1, len(items))))
    ]
    for thread in threads:
        thread.start()
    try:
        for thread in threads:
            thread.join()
    except BaseException:
        # An interrupt (Ctrl-C) reached this thread while it waited: stop the
        # workers, let the requests in flight finish, and leave none running.
        stop.set()
        for thread in threads:
            thread.join()
        raise
    if errors:
        raise errors[0]
    if next_index < len(items):
        raise PoolStopped(f"stopped after {next_index} of {len(items)} items")
    return results  # type: ignore[return-value]


class BackgroundJob:
    """Run one callable on a thread of its own; `result()` joins it and re-raises.

    `stop` is handed to the callable's pool and to its requests so `cancel()` can
    stop it: the pool finishes the requests in flight, a request waiting out a
    429 or 503 stops within one WAIT_SLICE_SECONDS slice, and its thread ends.
    """

    def __init__(self, target: Callable[[threading.Event], R], name: str) -> None:
        self.stop = threading.Event()
        self._result: object = None
        self._error: BaseException | None = None

        def run() -> None:
            try:
                self._result = target(self.stop)
            except BaseException as exc:  # noqa: BLE001 - re-raised by result()
                self._error = exc

        self._thread = threading.Thread(target=run, name=name, daemon=True)
        self._thread.start()

    def result(self) -> object:
        self._thread.join()
        if self._error is not None:
            raise self._error
        return self._result

    def cancel(self) -> None:
        """Stop the job and wait for its thread to end; never raises."""
        self.stop.set()
        self._thread.join()

    def raise_if_failed(self) -> None:
        """Re-raise the job's error now if it has already failed; else nothing."""
        if not self._thread.is_alive() and self._error is not None:
            raise self._error

    def is_alive(self) -> bool:
        return self._thread.is_alive()
