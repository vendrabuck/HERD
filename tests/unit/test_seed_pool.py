"""Pins for the seed's bounded pool and its polite requests (issue #1307).

Stack-free: `run_bounded` runs plain callables, and `send_with_retry` and
`create_users` run against `httpx.MockTransport` (through
`tests/unit/seed_fake_stack.py` where a whole population is needed). No test
reads the wall clock for its verdict: the bound is judged by the worker threads
the pool starts while every call is held, and a 429 or 503 wait goes through
`seedtools.pool._sleep`, which the tests replace with a recorder.
"""

from __future__ import annotations

import ast
import threading
from pathlib import Path

import httpx
import pytest

from seedtools import pool
from seedtools.pool import (
    USER_POOL_SIZE,
    BackgroundJob,
    PoolStopped,
    SeedRequestError,
    retry_after_seconds,
    run_bounded,
    send_with_retry,
)
from seedtools.users import create_users

from .seed_fake_stack import FakeStack

REPO_ROOT = Path(__file__).resolve().parents[2]
PASSWORDS = REPO_ROOT / "services" / "auth" / "app" / "services" / "passwords.py"
HOLD_SECONDS = 10
# How long a test holds one request for another that, when the code is right,
# never comes; the test passes after it either way.
HOLD_SHORT = 1


def _pool_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("seed-pool-")]


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(pool, "_sleep", recorded.append)
    return recorded


# --- run_bounded ------------------------------------------------------------------


@pytest.mark.parametrize("workers", [1, 2, USER_POOL_SIZE])
def test_the_pool_never_runs_more_calls_at_once_than_its_workers(workers: int):
    """Every call is held until the test releases it, so all the calls the pool
    lets run at once are running together: there must be exactly `workers`. Once
    `workers` calls run, the test waits HOLD_SHORT seconds for one more before it
    releases them; a pool that allows one more starts it in that time."""
    active = 0
    peak = 0
    lock = threading.Lock()
    all_started = threading.Event()
    over_bound = threading.Event()
    release = threading.Event()

    def work(item: int) -> int:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == workers:
                all_started.set()
            if active > workers:
                over_bound.set()
        release.wait(HOLD_SECONDS)
        with lock:
            active -= 1
        return item * 2

    results: list[int] = []
    runner = threading.Thread(
        target=lambda: results.extend(run_bounded(list(range(40)), work, workers=workers))
    )
    runner.start()
    try:
        assert all_started.wait(HOLD_SECONDS), "the pool never ran its workers at once"
        assert not over_bound.wait(HOLD_SHORT), "the pool ran more calls than its workers"
        assert len(_pool_threads()) == workers
        with lock:
            assert active == workers
    finally:
        release.set()
        runner.join(HOLD_SECONDS)
    assert peak == workers
    assert results == [i * 2 for i in range(40)]
    assert not _pool_threads()


def test_results_come_back_in_input_order_whatever_order_the_calls_end_in():
    gates = {i: threading.Event() for i in range(8)}

    def work(item: int) -> str:
        # Each call waits for the one after it, so the last item ends first.
        if item < 7:
            gates[item + 1].wait(HOLD_SECONDS)
        gates[item].set()
        return f"r{item}"

    assert run_bounded(list(range(8)), work, workers=8) == [f"r{i}" for i in range(8)]


def test_the_first_failure_stops_the_pool_and_is_raised_after_every_worker_ends():
    taken: list[int] = []
    lock = threading.Lock()

    def work(item: int) -> int:
        with lock:
            taken.append(item)
        if item == 3:
            raise SeedRequestError("POST", "/api/auth/register", 500, "boom")
        return item

    with pytest.raises(SeedRequestError) as raised:
        run_bounded(list(range(200)), work, workers=2)
    assert (raised.value.route, raised.value.status) == ("/api/auth/register", 500)
    assert len(taken) < 200, "the pool kept handing out work after a failure"
    assert not _pool_threads()


def test_a_stop_from_outside_ends_the_pool_with_no_worker_left_running():
    stop = threading.Event()
    started = threading.Event()
    outcome: list[BaseException] = []

    def work(item: int) -> int:
        started.set()
        stop.wait(HOLD_SECONDS)
        return item

    def run() -> None:
        try:
            run_bounded(list(range(100)), work, workers=3, stop=stop)
        except BaseException as exc:  # noqa: BLE001 - inspected below
            outcome.append(exc)

    runner = threading.Thread(target=run)
    runner.start()
    assert started.wait(HOLD_SECONDS)
    stop.set()
    runner.join(HOLD_SECONDS)
    assert not runner.is_alive()
    assert len(outcome) == 1 and isinstance(outcome[0], PoolStopped)
    assert "of 100 items" in str(outcome[0])
    assert not _pool_threads()


def test_a_pool_needs_a_worker():
    with pytest.raises(ValueError):
        run_bounded([1], lambda item: item, workers=0)


def test_a_cancelled_background_job_leaves_no_thread_running():
    started = threading.Event()

    def target(stop: threading.Event) -> list[int]:
        def work(item: int) -> int:
            started.set()
            stop.wait(HOLD_SECONDS)
            return item

        return run_bounded(list(range(50)), work, workers=4, stop=stop)

    job = BackgroundJob(target, name="seed-test-job")
    assert started.wait(HOLD_SECONDS)
    job.cancel()
    assert not job.is_alive()
    assert not _pool_threads()
    with pytest.raises(PoolStopped):
        job.result()


def test_a_failed_background_job_is_raised_at_the_next_check():
    job = BackgroundJob(
        lambda stop: (_ for _ in ()).throw(SeedRequestError("GET", "/x", 500)), name="seed-test-job"
    )
    with pytest.raises(SeedRequestError):
        job.result()
    with pytest.raises(SeedRequestError):
        job.raise_if_failed()


# --- send_with_retry ----------------------------------------------------------------


def _client(answers: list[httpx.Response], seen: list[httpx.Request]) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answers.pop(0)

    return httpx.Client(transport=httpx.MockTransport(handle))


@pytest.mark.parametrize(
    ("status", "retry_after", "waited"),
    [(429, "1", 1), (429, "7", 7), (503, "5", 5), (429, "", 1), (429, "soon", 1), (503, "0", 1)],
)
def test_a_429_or_503_waits_its_retry_after_once_then_asks_again(
    sleeps, status: int, retry_after: str, waited: int
):
    seen: list[httpx.Request] = []
    headers = {"Retry-After": retry_after} if retry_after else {}
    client = _client([httpx.Response(status, headers=headers), httpx.Response(201)], seen)
    response = send_with_retry(
        client, "POST", "https://stack/api/auth/register", accept=frozenset({201, 409})
    )
    assert response.status_code == 201
    assert sleeps == [waited]
    assert len(seen) == 2


def test_waiting_stops_at_the_bound_and_then_fails_with_the_route_and_status(sleeps):
    seen: list[httpx.Request] = []
    client = _client([httpx.Response(429, headers={"Retry-After": "1"})] * 4, seen)
    with pytest.raises(SeedRequestError) as raised:
        send_with_retry(
            client,
            "POST",
            "https://stack/api/auth/register",
            accept=frozenset({201}),
            max_waits=3,
        )
    assert sleeps == [1, 1, 1]
    assert len(seen) == 4
    assert str(raised.value) == "POST /api/auth/register answered 429"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 500, 502])
def test_any_other_unexpected_status_fails_at_once_naming_the_route(sleeps, status: int):
    seen: list[httpx.Request] = []
    client = _client([httpx.Response(status, json={"detail": "nope"})], seen)
    with pytest.raises(SeedRequestError) as raised:
        send_with_retry(
            client,
            "PUT",
            "https://stack/api/auth/users/u1/role",
            accept=frozenset({200}),
            json={"role": "admin"},
        )
    assert str(raised.value) == f"PUT /api/auth/users/u1/role answered {status}: nope"
    assert (raised.value.method, raised.value.status) == ("PUT", status)
    assert sleeps == []
    assert len(seen) == 1


def test_retry_after_reads_whole_seconds_and_never_less_than_one():
    def answer(value: str | None) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": value} if value is not None else {})

    assert [retry_after_seconds(answer(v)) for v in ("3", " 12 ", "0", "-4", "x", None)] == [
        3,
        12,
        1,
        1,
        1,
        1,
    ]


# --- create_users ------------------------------------------------------------------


def _specs(admins: int, users: int) -> list[dict]:
    return [
        {"username": f"admin{i}", "email": f"admin{i}@t", "password": "p", "role": "admin"}
        for i in range(1, admins + 1)
    ] + [
        {"username": f"user{i}", "email": f"user{i}@t", "password": "p", "role": "user"}
        for i in range(1, users + 1)
    ]


def test_the_pooled_path_creates_exactly_what_the_serial_path_creates():
    specs = _specs(9, 30)
    serial, pooled = FakeStack(), FakeStack()
    assert create_users(serial.client(), specs, workers=1) == {
        "created": 39,
        "existed": 0,
        "roles_restored": 0,
    }
    assert create_users(pooled.client(), specs, workers=USER_POOL_SIZE)["created"] == 39
    assert pooled.state() == serial.state()
    assert serial.peak_in_flight == 1
    assert 1 <= pooled.peak_in_flight <= USER_POOL_SIZE


def test_every_admin_is_created_before_every_user():
    """Auth lists accounts oldest first; the admins stay ahead of the users.

    The last admin's registration is held until the first user's arrives, or for
    HOLD_SHORT seconds when it never does: a pool that let a user start before the
    last admin ended would register that user first."""
    stack = FakeStack()
    first_user_seen = threading.Event()

    def hold_the_last_admin(request: httpx.Request):
        if request.url.path.endswith("/auth/register"):
            if b'"user1"' in request.content:
                first_user_seen.set()
            elif b'"admin10"' in request.content:
                first_user_seen.wait(HOLD_SHORT)
        return None

    stack.on_request = hold_the_last_admin
    create_users(stack.client(), _specs(10, 40), workers=USER_POOL_SIZE)
    order = [name for name in stack.users if name != "admin"]
    assert {n for n in order[:10]} == {f"admin{i}" for i in range(1, 11)}


def test_a_429_on_a_registration_waits_and_the_account_is_created_once(sleeps):
    stack = FakeStack()
    refused = {"n": 0}

    def limit(request: httpx.Request):
        if request.url.path.endswith("/auth/register") and b'"user2"' in request.content:
            if refused["n"] < 2:
                refused["n"] += 1
                return httpx.Response(429, headers={"Retry-After": "1"})
        return None

    stack.on_request = limit
    counts = create_users(stack.client(), _specs(1, 5), workers=USER_POOL_SIZE)
    assert counts["created"] == 6
    assert sleeps == [1, 1]
    assert [u for u in stack.users].count("user2") == 1


def test_a_failed_registration_fails_the_seed_with_the_route_and_status(sleeps):
    stack = FakeStack()
    stack.fail_on = ("POST", "/auth/register", 7, 500)
    with pytest.raises(SeedRequestError) as raised:
        create_users(stack.client(), _specs(2, 30), workers=USER_POOL_SIZE)
    assert (raised.value.route, raised.value.status) == ("/api/auth/register", 500)
    assert "injected failure" in str(raised.value)
    assert not _pool_threads()
    assert len(stack.users) <= 1 + 6  # the superadmin and the six registrations before it


def test_a_failed_role_write_fails_the_seed(sleeps):
    stack = FakeStack()
    stack.fail_on = ("PUT", r"/auth/users/[^/]+/role", 2, 403)
    with pytest.raises(SeedRequestError) as raised:
        create_users(stack.client(), _specs(4, 0), workers=1)
    assert raised.value.status == 403 and raised.value.method == "PUT"


def test_a_second_run_creates_nothing_and_writes_no_role():
    stack = FakeStack()
    specs = _specs(5, 20)
    create_users(stack.client(), specs)
    before = stack.state()
    stack.requests.clear()
    assert create_users(stack.client(), specs) == {
        "created": 0,
        "existed": 25,
        "roles_restored": 0,
    }
    assert stack.state() == before
    assert not [r for r in stack.requests if r[0] == "PUT"]


def test_an_admin_left_without_its_role_by_an_interrupted_run_gets_it_back():
    """A run stopped between an admin's registration and its role write used to
    leave that account a plain user for good: the rerun's 409 skipped it."""
    clean, interrupted = FakeStack(), FakeStack()
    specs = _specs(6, 4)
    create_users(clean.client(), specs, workers=1)
    interrupted.fail_on = ("PUT", r"/auth/users/[^/]+/role", 3, 500)
    with pytest.raises(SeedRequestError):
        create_users(interrupted.client(), specs, workers=1)
    interrupted.fail_on = None
    counts = create_users(interrupted.client(), specs, workers=1)
    assert counts["roles_restored"] == 1
    assert interrupted.state() == clean.state()


# --- the bound's reasoning ------------------------------------------------------------


def _auth_constant(name: str) -> int:
    tree = ast.parse(PASSWORDS.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} is not a module constant of {PASSWORDS}")


def test_the_user_pool_is_as_wide_as_auths_most_hashing_threads():
    """More workers than auth's hashing threads add only queueing (IAM-HASH-7)."""
    assert USER_POOL_SIZE == _auth_constant("MAX_AUTO_HASH_THREADS")


def test_the_user_pool_never_reaches_auths_waiting_bound():
    """Auth answers 503 once 25 requests per hashing thread wait for a slot; the
    pool's requests in flight stay below that bound with one hashing thread."""
    assert USER_POOL_SIZE < _auth_constant("HASH_MAX_WAITING_PER_THREAD")
