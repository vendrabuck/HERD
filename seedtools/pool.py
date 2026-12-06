"""A bounded worker pool and a polite request helper for the seed (issue #1307).

User creation is the seed's bcrypt-bound phase: every `POST /auth/register`
hashes one password at cost 12, about a fifth of a second of one core. Auth runs
that work on at most `MAX_AUTO_HASH_THREADS` (4) worker threads, half the CPUs it
may use (IAM-HASH-7, `services/auth/app/services/passwords.py`), so a serial seed
leaves all but one of them idle. `run_bounded` runs the creates on
`USER_POOL_SIZE` threads, never more:

- More workers than auth's hashing threads add no throughput. A request beyond
  them waits for a hashing slot inside auth, and at most 25 per thread may wait
  before auth answers 503 (`HASH_MAX_WAITING_PER_THREAD`); four in flight never
  comes near that bound on any host.
- The seed registers as the superadmin, and a registration that carries an
  admin's token does not count against the per-source attempt allowance (60 at
  once, one more a second; IAM-LOGIN-7). Should a 429 come anyway (a token that
  no longer verifies), `send_with_retry` waits the answer's `Retry-After`, the
  time until the next attempt refills, and asks once more; it never sends again
  sooner. A 503 from the hashing pool (`Retry-After: 5`) is waited out the same
  way.
- Every other unexpected answer fails the seed: `SeedRequestError` names the
  method, the route, and the status, and the pool stops handing out work, waits
  for the requests already in flight, and raises it. Nothing is skipped quietly.

The pool keeps no thread alive past its return: `run_bounded` joins every worker
before it returns or raises, on success, on a failure, and when `stop` is set
from outside (a seed interrupted while users are still being created).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from typing import TypeVar

import httpx

T = TypeVar("T")
R = TypeVar("R")

# Auth's MAX_AUTO_HASH_THREADS: the most hashing threads auth runs unless an
# operator raises AUTH_PASSWORD_HASH_THREADS. tests/unit/test_seed_pool.py pins
# the two equal and below auth's per-thread waiting bound.
USER_POOL_SIZE = 4

# Statuses that mean "not now, ask again after Retry-After": the attempt allowance
# (429, IAM-LOGIN-7) and the hashing pool at capacity (503, IAM-HASH-7).
RETRYABLE_STATUSES = frozenset({429, 503})
# How often one request may be told to wait before the seed gives up on it. At
# one second a refill and five seconds a busy pool, that is one to five minutes.
MAX_WAITS_PER_REQUEST = 60
# The wait when an answer names none, or names something that is not a number.
DEFAULT_RETRY_AFTER_SECONDS = 1

# The one sleep the module calls, a module attribute so a test can replace it.
_sleep = time.sleep


class SeedRequestError(RuntimeError):
    """A seed request answered with a status the seed does not accept."""

    def __init__(self, method: str, route: str, status: int, detail: str = "") -> None:
        self.method = method
        self.route = route
        self.status = status
        self.detail = detail
        message = f"{method} {route} answered {status}"
        if detail:
            message += f": {detail}"
        super().__init__(message)


class PoolStopped(RuntimeError):
    """The pool was stopped from outside before every item ran."""


def retry_after_seconds(response: httpx.Response) -> int:
    """The whole seconds a 429 or 503 asks the caller to wait, at least 1."""
    value = response.headers.get("Retry-After", "")
    try:
        seconds = int(value.strip())
    except ValueError:
        return DEFAULT_RETRY_AFTER_SECONDS
    return max(DEFAULT_RETRY_AFTER_SECONDS, seconds)


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(body, dict) and "detail" in body:
        return str(body["detail"])[:200]
    return response.text[:200]


def send_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    accept: frozenset[int],
    json: object | None = None,
    max_waits: int = MAX_WAITS_PER_REQUEST,
) -> httpx.Response:
    """Send one request; wait out a 429 or 503 by its Retry-After, then ask again.

    Returns the response when its status is in `accept`. Raises SeedRequestError
    for any other status, and for a 429 or 503 still answered after `max_waits`
    waits.
    """
    waits = 0
    while True:
        response = client.request(method, url, json=json)
        if response.status_code in accept:
            return response
        if response.status_code in RETRYABLE_STATUSES and waits < max_waits:
            waits += 1
            _sleep(retry_after_seconds(response))
            continue
        raise SeedRequestError(
            method, response.request.url.path, response.status_code, _detail(response)
        )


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

    `stop` is handed to the callable's pool so `cancel()` can stop it: the pool
    finishes the requests in flight and its thread ends.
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
