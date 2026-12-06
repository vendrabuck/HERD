"""Unit tests for the stale-writer integration test's decisions (issues #1238, #1754).

`tests/integration/_stale_writer.py` holds every choice
`test_wiring_changed_reconcile.py::test_stale_wiring_writer_does_not_clobber_concurrent_winner`
makes from what it reads: whether an in-flight login is the armed writer's
(`LoginWatch`), what step 2 does after each poll (`stale_step`), and what step 3 does
after each winner call (`winner_step`), plus the text its failure messages carry. That
test needs a running stack and runs only in the CI integration job, so the decisions
are pinned here on plain values, with no stack and no clock.

Two timelines come from real runs:

- CI run 47584451157 (#1754), times in seconds after 00:01:17 UTC from the gateway and
  execution logs: the arming PUT answered at 17.402; step 2's first poll (sent about
  17.403) answered at 17.412 and listed the background tick's login, which the tick
  started with the unarmed context it read at 17.381; retry-1 answered `in_progress`
  at 17.439; by step 3's canary at 17.452 the tick was in its `connect_ports`
  attempts, so its login had ended; the tick released the row at 18.149. Step 2 took
  that login for the armed writer. It must be classified "not armed, keep polling".
- An armed writer: the armed mock driver sleeps 4 s in its login, so the same run
  stays listed for four seconds and is proven on the first poll sent a second or more
  after it was first seen.
"""

import asyncio
import json

import pytest

from tests.integration import _stale_writer as sw

ROW = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
TICK_LOGIN = {"id": "tick-login", "action": "login", "status": "PENDING"}
ARMED_LOGIN = {"id": "armed-login", "action": "login", "status": "PENDING"}

IN_PROGRESS = sw.IN_PROGRESS_ANSWER


def body(*rows):
    return {"reservation_id": "r1", "results": list(rows)}


def l1(outcome, row_id=ROW, status="FAILED", attempts=3, last_error="driver failed"):
    return {
        "id": row_id,
        "layer": "l1",
        "outcome": outcome,
        "status": status,
        "attempts": attempts,
        "last_error": last_error,
    }


# --- the answer text ------------------------------------------------------------


def test_answer_text_names_the_rows_outcomes_and_only_the_rows():
    assert sw.retry_answer_text(200, body(l1("in_progress")), ROW) == IN_PROGRESS
    assert sw.retry_answer_text(200, body(l1("reconnected")), ROW) == "200 reconnected"
    assert sw.retry_answer_text(200, body(l1("in_progress", row_id=OTHER)), ROW) == "200 -"
    assert sw.retry_answer_text(200, body(), ROW) == "200 -"
    # Two results for one id are both reported, in answer order.
    two = body(l1("in_progress"), l1("still_failed"))
    assert sw.retry_answer_text(200, two, ROW) == "200 in_progress,still_failed"
    # A non-200 answer, or a body that is not an object, names no row.
    assert sw.retry_answer_text(409, body(l1("in_progress")), ROW) == "409 -"
    assert sw.retry_answer_text(200, None, ROW) == "200 -"
    assert sw.retry_answer_text(200, [], ROW) == "200 -"


def test_answer_detail_adds_the_rows_attempts_and_last_error():
    answer = body(l1("in_progress", attempts=4, last_error="connect_ports failed"))
    assert (
        sw.answer_detail(200, answer, ROW)
        == "200 in_progress (attempts 4, last_error 'connect_ports failed')"
    )
    assert sw.answer_detail(200, body(l1("reconnected", row_id=OTHER)), ROW) == "200 -"
    assert sw.answer_detail(503, None, ROW) == "503 -"


# --- when a login counts as armed -------------------------------------------------


def test_no_login_in_flight_is_none():
    assert sw.LoginWatch().observe([], 0.0, 0.01) == sw.NO_LOGIN


def test_a_login_is_never_armed_on_the_poll_that_first_sees_it():
    watch = sw.LoginWatch()
    assert watch.observe([ARMED_LOGIN], 5.0, 5.01) == sw.UNPROVEN_LOGIN
    assert watch.proven is None


@pytest.mark.parametrize(
    ("later_sent", "expected"),
    [(1.2499, sw.UNPROVEN_LOGIN), (1.25, sw.ARMED_LOGIN), (3.5, sw.ARMED_LOGIN)],
)
def test_the_same_run_is_proven_by_a_poll_sent_one_second_after_it_was_first_seen(
    later_sent, expected
):
    """First seen when the first poll ANSWERED (0.25); proven only by a poll SENT at
    least 1 s after that, so the proof never leans on a slow request."""
    watch = sw.LoginWatch()
    watch.observe([ARMED_LOGIN], 0.0, 0.25)
    assert watch.observe([ARMED_LOGIN], later_sent, later_sent + 0.3) == expected
    assert watch.proven == (ARMED_LOGIN if expected == sw.ARMED_LOGIN else None)


def test_a_slow_answer_does_not_count_toward_the_proof():
    """Sent 0.9 s after the first sighting, answered 1.2 s after it: the run may have
    ended a moment after the poll was sent, so it is not proven."""
    watch = sw.LoginWatch()
    watch.observe([ARMED_LOGIN], 0.0, 0.0)
    assert watch.observe([ARMED_LOGIN], 0.9, 1.2) == sw.UNPROVEN_LOGIN


def test_a_new_run_does_not_inherit_an_earlier_runs_first_sighting():
    watch = sw.LoginWatch()
    watch.observe([TICK_LOGIN], 0.0, 0.0)
    assert watch.observe([ARMED_LOGIN], 1.5, 1.5) == sw.UNPROVEN_LOGIN
    assert watch.observe([ARMED_LOGIN], 2.5, 2.5) == sw.ARMED_LOGIN
    assert watch.proven == ARMED_LOGIN


def test_with_two_logins_in_flight_the_proven_one_is_returned():
    watch = sw.LoginWatch()
    watch.observe([TICK_LOGIN], 0.0, 0.0)
    assert watch.observe([ARMED_LOGIN, TICK_LOGIN], 0.5, 0.5) == sw.UNPROVEN_LOGIN
    assert watch.observe([ARMED_LOGIN, TICK_LOGIN], 1.0, 1.0) == sw.ARMED_LOGIN
    assert watch.proven == TICK_LOGIN
    # The newer run's first sighting was still recorded on the earlier poll.
    assert watch.first_seen == {"tick-login": 0.0, "armed-login": 0.5}


def test_the_proof_period_is_one_second_by_default():
    assert sw.ARMED_LOGIN_PROOF_SECONDS == 1.0
    assert sw.LoginWatch().proof_seconds == 1.0


# --- step 2's next move -----------------------------------------------------------

DEADLINES = {"refire_deadline": 10.0, "login_deadline": 6.0}


@pytest.mark.parametrize(
    ("verdict", "latest", "now", "expected"),
    [
        # A proven login is taken at once, whatever else holds.
        (sw.ARMED_LOGIN, "pending", 0.5, sw.ACCEPT),
        (sw.ARMED_LOGIN, IN_PROGRESS, 50.0, sw.ACCEPT),
        # A login in flight but unproven: wait, and send no re-fire meanwhile.
        (sw.UNPROVEN_LOGIN, IN_PROGRESS, 0.5, sw.WAIT),
        (sw.UNPROVEN_LOGIN, "pending", 6.99, sw.WAIT),
        # ... until the login deadline plus one proof period has passed.
        (sw.UNPROVEN_LOGIN, IN_PROGRESS, 7.0, sw.GIVE_UP),
        # No login: re-fire on in_progress inside the window (the #1238 rule).
        (sw.NO_LOGIN, IN_PROGRESS, 0.5, sw.REFIRE),
        (sw.NO_LOGIN, IN_PROGRESS, 9.99, sw.REFIRE),
        (sw.NO_LOGIN, IN_PROGRESS, 10.0, sw.GIVE_UP),
        # Never while the latest call is unanswered, or on any other answer.
        (sw.NO_LOGIN, "pending", 0.5, sw.WAIT),
        (sw.NO_LOGIN, "200 still_failed", 0.5, sw.WAIT),
        (sw.NO_LOGIN, "200 -", 0.5, sw.WAIT),
        (sw.NO_LOGIN, "503 -", 0.5, sw.WAIT),
        (sw.NO_LOGIN, "raised ReadTimeout", 0.5, sw.WAIT),
        # No login and no re-fire due: give up at the login deadline.
        (sw.NO_LOGIN, "pending", 5.99, sw.WAIT),
        (sw.NO_LOGIN, "pending", 6.0, sw.GIVE_UP),
        (sw.NO_LOGIN, "200 still_failed", 6.0, sw.GIVE_UP),
    ],
)
def test_stale_step(verdict, latest, now, expected):
    assert sw.stale_step(verdict, latest, now, **DEADLINES) == expected


def test_a_login_first_seen_before_the_deadline_is_proven_before_step_2_gives_up():
    """Waiting on an unproven login is bounded, and the bound never cuts off a login
    that was already in flight at the login deadline: by the time the wait gives up,
    such a run has been in flight for the whole proof period."""
    watch = sw.LoginWatch()
    first = DEADLINES["login_deadline"] - 0.01
    watch.observe([ARMED_LOGIN], first, first)
    give_up_at = DEADLINES["login_deadline"] + sw.ARMED_LOGIN_PROOF_SECONDS
    verdict = watch.observe([ARMED_LOGIN], give_up_at, give_up_at)
    assert sw.stale_step(verdict, "pending", give_up_at, **DEADLINES) == sw.ACCEPT


# Step 2 starts right after retry-1 is sent (17.403 in the failed run).
STEP_2_START = 17.403


def _replay(polls, watch=None):
    """Feed (sent, answered, logins in flight, latest retry-1 answer) polls through
    the step-2 decision; return the decisions."""
    watch = watch or sw.LoginWatch()
    steps = []
    for sent, answered, logins, latest in polls:
        verdict = watch.observe(logins, sent, answered)
        steps.append(
            sw.stale_step(
                verdict,
                latest,
                answered,
                refire_deadline=STEP_2_START + sw.STALE_REFIRE_WINDOW,
                login_deadline=STEP_2_START + 6.0,
            )
        )
    return steps


def test_failed_run_47584451157_the_ticks_login_is_not_armed_keep_polling():
    """The first poll listed the tick's unarmed login with retry-1 unanswered; the old
    step 2 returned on it. Now it waits, and on the next poll (the tick's login over,
    retry-1 answered in_progress at 17.439) it re-fires under the #1238 rule."""
    polls = [
        (17.403, 17.412, [TICK_LOGIN], "pending"),
        (17.662, 17.670, [], IN_PROGRESS),
    ]
    assert _replay(polls) == [sw.WAIT, sw.REFIRE]


def test_failed_run_47584451157_even_a_slow_tick_login_is_not_taken():
    """Had the tick's login been listed on every poll up to 0.99 s after its first
    sighting, it is still not taken for the armed writer."""
    polls = [
        (17.403, 17.412, [TICK_LOGIN], "pending"),
        (17.662, 17.670, [TICK_LOGIN], IN_PROGRESS),
        (17.920, 17.928, [TICK_LOGIN], IN_PROGRESS),
        (18.170, 18.178, [TICK_LOGIN], IN_PROGRESS),
        (18.401, 18.409, [TICK_LOGIN], IN_PROGRESS),
        (18.660, 18.668, [], IN_PROGRESS),
    ]
    assert _replay(polls) == [sw.WAIT] * 5 + [sw.REFIRE]


def test_an_armed_login_is_taken_on_the_first_poll_a_second_after_it_was_seen():
    """A re-fire sent once the tick released the row (18.149) drives with the armed
    context; its login is listed from 18.42 for four seconds."""
    polls = [
        (18.170, 18.178, [], IN_PROGRESS),
        (18.420, 18.428, [ARMED_LOGIN], "pending"),
        (18.670, 18.678, [ARMED_LOGIN], "pending"),
        (18.920, 18.928, [ARMED_LOGIN], "pending"),
        (19.170, 19.178, [ARMED_LOGIN], "pending"),
        (19.420, 19.428, [ARMED_LOGIN], "pending"),
        (19.670, 19.678, [ARMED_LOGIN], "pending"),
    ]
    # First seen when the 18.420 poll answered (18.428); the 19.420 poll was sent
    # 0.992 s after that, the 19.670 poll 1.242 s after it.
    assert _replay(polls) == [sw.REFIRE] + [sw.WAIT] * 5 + [sw.ACCEPT]


# --- step 3's next move -----------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "row_status", "now", "expected"),
    [
        # The failed run's winner: in_progress on a FAILED row, inside the window.
        (IN_PROGRESS, "FAILED", 0.0, sw.REFIRE),
        (IN_PROGRESS, "FAILED", 9.99, sw.REFIRE),
        (IN_PROGRESS, "FAILED", 10.0, sw.GIVE_UP),
        (IN_PROGRESS, None, 0.0, sw.REFIRE),
        # Never once the row reads ACTIVE, whatever the answer and the clock.
        (IN_PROGRESS, "ACTIVE", 0.0, sw.DONE),
        (IN_PROGRESS, "ACTIVE", 10.0, sw.DONE),
        # Never on any answer but in_progress: it drove, or the row is not FAILED.
        ("200 reconnected", "ACTIVE", 0.0, sw.DONE),
        ("200 reconnected", "FAILED", 0.0, sw.DONE),
        ("200 still_failed", "FAILED", 0.0, sw.DONE),
        ("200 -", "FAILED", 0.0, sw.DONE),
        ("200 in_progress,still_failed", "FAILED", 0.0, sw.DONE),
        ("503 -", "FAILED", 0.0, sw.DONE),
        ("409 -", "FAILED", 0.0, sw.DONE),
    ],
)
def test_winner_step(answer, row_status, now, expected):
    assert sw.winner_step(answer, row_status, now, deadline=10.0) == expected


def test_winner_windows():
    assert sw.WINNER_REFIRE_WINDOW == 10.0
    assert sw.STALE_REFIRE_WINDOW == 10.0


# --- the failure message ------------------------------------------------------------


def test_format_runs_lists_oldest_first_by_creation():
    runs = [
        {
            "id": "c",
            "action": "connect_ports",
            "status": "PENDING",
            "created_at": "2026-12-06T00:01:17.45",
            "started_at": None,
            "completed_at": None,
        },
        {
            "id": "a",
            "action": "login",
            "status": "SUCCESS",
            "created_at": "2026-12-06T00:01:17.39",
            "started_at": "2026-12-06T00:01:17.39",
            "completed_at": "2026-12-06T00:01:17.43",
        },
    ]
    assert sw.format_runs(runs) == (
        "a login SUCCESS created=2026-12-06T00:01:17.39 started=2026-12-06T00:01:17.39 "
        "completed=2026-12-06T00:01:17.43\n"
        "c connect_ports PENDING created=2026-12-06T00:01:17.45 started=None completed=None"
    )
    assert sw.format_runs([]) == "(no runs)"


def test_timeline_renders_in_clock_order_from_the_earliest_mark():
    timeline = sw.Timeline()
    assert timeline.render() == "(no steps recorded)"
    timeline.mark(17.402, "arming PUT answered")
    timeline.mark(17.670, "retry-1 call 2 sent")
    timeline.mark(17.439, "retry-1 call 1 answered: 200 in_progress")
    assert timeline.render() == (
        "+  0.000s arming PUT answered\n"
        "+  0.037s retry-1 call 1 answered: 200 in_progress\n"
        "+  0.268s retry-1 call 2 sent"
    )


# --- the two loops, against scripted stacks ----------------------------------------


class Clock:
    """The loop clock: reading it costs nothing, sleeping moves it."""

    def __init__(self, now: float):
        self.now = now
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class Step2Stack:
    """The failed run's stack as step 2 meets it, continued past what the log shows.

    Logins are (run, start, end) spans. The background tick's unarmed login spans
    17.391 to 17.425 and its claim on the row 17.425 to 18.149 (its end-of-pass log
    line). A stale retry sent while the claim is held answers `in_progress` 30 ms
    later, as retry-1 did at 17.439. One sent after the claim is released drives with
    the armed context: its login runs from 20 ms after it was sent for 4 s, and it
    has not answered by the time step 2 ends. A poll takes 8 ms and lists the runs in
    flight at its midpoint.
    """

    POLL_SECONDS = 0.008

    def __init__(self, clock: Clock, claim=(17.425, 18.149)):
        self.clock = clock
        self.claim = claim
        self.logins = [
            ({"id": "tick-login", "action": "login", "status": "PENDING"}, 17.391, 17.425)
        ]
        # (sent, answer time, answer) per stale retry, in firing order; retry-1 first.
        self.calls = [(17.403, 17.439, IN_PROGRESS)]

    async def list_logins(self) -> list[dict]:
        midpoint = self.clock.now + self.POLL_SECONDS / 2
        self.clock.now += self.POLL_SECONDS
        return [run for run, start, end in reversed(self.logins) if start <= midpoint < end]

    def latest_answer(self) -> str:
        _, answered, answer = self.calls[-1]
        return answer if self.clock.now >= answered else "pending"

    def refire(self) -> None:
        sent = self.clock.now
        held = self.claim[0] <= sent < self.claim[1]
        if held:
            self.calls.append((sent, sent + 0.03, IN_PROGRESS))
        else:
            run = {
                "id": f"armed-login-{len(self.calls) + 1}",
                "action": "login",
                "status": "PENDING",
            }
            self.logins.append((run, sent + 0.02, sent + 4.02))
            self.calls.append((sent, float("inf"), "never"))


async def _watch(stack: Step2Stack, clock: Clock, timeline=None) -> dict | None:
    return await sw.watch_for_armed_login(
        stack.list_logins,
        stack.latest_answer,
        stack.refire,
        clock=clock.time,
        sleep=clock.sleep,
        timeline=timeline or sw.Timeline(),
    )


async def test_step_2_on_the_failed_runs_stack_waits_out_the_tick_and_takes_the_armed_login():
    clock = Clock(STEP_2_START)
    stack = Step2Stack(clock)
    timeline = sw.Timeline()
    run = await _watch(stack, clock, timeline)
    # Every re-fire sent while the tick held the claim answered in_progress; the first
    # one sent after it was released is the armed writer, and its login is the one
    # taken, never the tick's.
    sent_times = [sent for sent, _, _ in stack.calls]
    assert all(t < 18.149 for t in sent_times[:-1]) and sent_times[-1] >= 18.149
    armed_run, armed_start, armed_end = stack.logins[-1]
    assert run == armed_run and run["id"] != "tick-login"
    # Taken at least a second into that login and with the login still running.
    assert armed_start + 1.0 <= clock.now < armed_end
    assert "proven armed" in timeline.render()


async def test_step_2_on_the_failed_runs_stack_never_takes_the_ticks_login_however_slow():
    """The tick's login stretched to 0.9 s, its claim from then on: still not taken."""
    clock = Clock(STEP_2_START)
    stack = Step2Stack(clock, claim=(18.291, 19.0))
    stack.logins = [({"id": "tick-login", "action": "login", "status": "PENDING"}, 17.391, 18.291)]
    stack.calls = [(17.403, 18.32, IN_PROGRESS)]
    run = await _watch(stack, clock)
    assert run is not None and run["id"] != "tick-login"


async def test_step_2_gives_up_when_the_claim_outlasts_the_refire_window():
    clock = Clock(STEP_2_START)
    stack = Step2Stack(clock, claim=(17.425, 100.0))
    timeline = sw.Timeline()
    assert await _watch(stack, clock, timeline) is None
    # Re-fires stop at the 10 s window and the login watch ends 6 s after the last.
    last_refire = max(sent for sent, _, _ in stack.calls)
    assert STEP_2_START + sw.STALE_REFIRE_WINDOW - 0.3 < last_refire
    assert last_refire < STEP_2_START + sw.STALE_REFIRE_WINDOW
    assert last_refire + 6.0 <= clock.now < last_refire + 6.0 + 0.3
    assert "step 2 gave up" in timeline.render()


async def test_step_2_sends_no_refire_while_an_unproven_login_is_in_flight():
    clock = Clock(STEP_2_START)
    stack = Step2Stack(clock)
    stack.logins = [({"id": "tick-login", "action": "login", "status": "PENDING"}, 17.391, 17.9)]
    stack.claim = (17.9, 18.149)
    await _watch(stack, clock)
    refires_during_login = [sent for sent, _, _ in stack.calls[1:] if sent < 17.9]
    assert refires_during_login == []


class Resp:
    def __init__(self, status_code: int, body=None):
        self.status_code = status_code
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body


class WinnerStack:
    """Scripted winner answers and row statuses; the last of each repeats. Each call
    and each read takes 20 ms."""

    def __init__(self, clock: Clock, answers, statuses):
        self.clock = clock
        self.answers = list(answers)
        self.statuses = list(statuses)
        self.calls = 0
        self.reads = 0

    async def call_winner(self):
        self.clock.now += 0.02
        answer = self.answers[min(self.calls, len(self.answers) - 1)]
        self.calls += 1
        return answer

    async def read_row_status(self):
        self.clock.now += 0.02
        status = self.statuses[min(self.reads, len(self.statuses) - 1)]
        self.reads += 1
        return status


async def _winner(stack: WinnerStack, clock: Clock, answers: list[str]):
    return await sw.run_winner(
        stack.call_winner,
        stack.read_row_status,
        ROW,
        clock=clock.time,
        sleep=clock.sleep,
        timeline=sw.Timeline(),
        answers=answers,
    )


WINNER_IN_PROGRESS = Resp(200, body(l1("in_progress")))
WINNER_RECONNECTED = Resp(200, body(l1("reconnected", status="ACTIVE", last_error=None)))


async def test_the_failed_runs_winner_is_refired_until_it_drives():
    """Its first call answered in_progress at 17.445 while the tick held the row; the
    tick released it at 18.149, and a call after that drives the row ACTIVE."""
    clock = Clock(17.425)
    stack = WinnerStack(
        clock,
        [WINNER_IN_PROGRESS, WINNER_IN_PROGRESS, WINNER_IN_PROGRESS, WINNER_RECONNECTED],
        ["FAILED", "FAILED", "FAILED", "ACTIVE"],
    )
    answers: list[str] = []
    step, resp = await _winner(stack, clock, answers)
    assert (step, resp, stack.calls) == (sw.DONE, WINNER_RECONNECTED, 4)
    assert answers[0] == "200 in_progress (attempts 3, last_error 'driver failed')"
    assert answers[-1] == "200 reconnected (attempts 3, last_error None)"
    assert clock.slept == [0.25, 0.25, 0.25]


async def test_the_winner_is_never_refired_after_the_row_reads_active():
    """The row read ACTIVE after the first call (another channel flipped it) and
    FAILED after that: the winner is not called again, so a stale FAILED write over
    the ACTIVE row is left standing for the test's later checks."""
    clock = Clock(0.0)
    stack = WinnerStack(clock, [WINNER_IN_PROGRESS], ["ACTIVE", "FAILED"])
    step, _ = await _winner(stack, clock, [])
    assert (step, stack.calls, stack.reads, clock.slept) == (sw.DONE, 1, 1, [])


async def test_a_winner_that_drove_is_not_refired_whatever_it_reports():
    for answer in (
        Resp(200, body(l1("still_failed"))),
        Resp(200, body()),
        Resp(503, {"detail": "upstream"}),
    ):
        clock = Clock(0.0)
        stack = WinnerStack(clock, [answer], ["FAILED"])
        step, resp = await _winner(stack, clock, [])
        assert (step, resp, stack.calls) == (sw.DONE, answer, 1)


async def test_a_winner_held_off_for_the_whole_window_gives_up():
    clock = Clock(0.0)
    stack = WinnerStack(clock, [WINNER_IN_PROGRESS], ["FAILED"])
    answers: list[str] = []
    step, _ = await _winner(stack, clock, answers)
    assert step == sw.GIVE_UP
    # Each round is a 20 ms call, a 20 ms read, then the decision, then a 0.25 s
    # sleep: decision k falls at 0.04 + 0.29 (k - 1) s, so decisions 1 to 35 fall
    # inside the 10 s window and re-fire, and the 36th, at 10.19 s, gives up.
    assert stack.calls == len(answers) == 36
    assert sw.WINNER_REFIRE_WINDOW <= clock.now < sw.WINNER_REFIRE_WINDOW + 0.3


# --- the slow poll: the loop judges the proof by each poll's SEND time ----------------


class SlowLogins:
    """A login listed on every poll; each poll takes 0.5 s of the injected clock."""

    def __init__(self, clock: Clock):
        self.clock = clock
        self.polls: list[tuple[float, float]] = []

    async def list_logins(self) -> list[dict]:
        sent = self.clock.now
        self.clock.now += 0.5
        self.polls.append((sent, self.clock.now))
        return [ARMED_LOGIN]


async def test_step_2_judges_a_slow_poll_by_when_it_was_sent():
    """First seen when poll 1 answered (0.5). Poll 2 is sent 0.9 s after that and
    answers 1.4 s after it: the run may have ended just after the poll was sent, so
    it is not proven. Poll 3, sent 2.3 s after, proves it."""
    clock = Clock(0.0)
    stack = SlowLogins(clock)
    refires: list[float] = []
    run = await sw.watch_for_armed_login(
        stack.list_logins,
        lambda: "pending",
        lambda: refires.append(clock.now),
        clock=clock.time,
        sleep=clock.sleep,
        timeline=sw.Timeline(),
        interval=0.9,
    )
    assert run == ARMED_LOGIN
    assert stack.polls == [(0.0, 0.5), (1.4, 1.9), (2.8, 3.3)]
    assert refires == []


# --- answers that cannot be read never raise ----------------------------------------


class JsonResp:
    """An httpx-like response: `json()` parses `text`, raising as httpx does."""

    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text

    def json(self):
        return json.loads(self.text)


NOT_JSON_200 = JsonResp(200, "<html>bad gateway</html>")


async def _done_task(result=None, exc=None, cancel=False):
    async def call():
        if cancel:
            await asyncio.sleep(10)
        if exc is not None:
            raise exc
        return result

    task = asyncio.ensure_future(call())
    if cancel:
        await asyncio.sleep(0)
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return task


async def test_task_answer_text_reads_every_kind_of_answer():
    in_progress = JsonResp(200, json.dumps(body(l1("in_progress"))))
    assert sw.task_answer_text(await _done_task(in_progress), ROW) == IN_PROGRESS
    assert (
        sw.task_answer_text(await _done_task(NOT_JSON_200), ROW)
        == "200 unreadable body (JSONDecodeError)"
    )
    assert sw.task_answer_text(await _done_task(JsonResp(503, "not json")), ROW) == "503 -"
    assert sw.task_answer_text(await _done_task(cancel=True), ROW) == "cancelled"
    assert (
        sw.task_answer_text(await _done_task(exc=ConnectionError("x")), ROW)
        == "raised ConnectionError"
    )
    pending = asyncio.ensure_future(asyncio.sleep(10))
    try:
        assert sw.task_answer_text(pending, ROW) == "pending"
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    # Something that is not a response at all is named, not raised.
    assert sw.task_answer_text(await _done_task(object()), ROW).startswith("unreadable answer")


async def test_a_winner_answer_that_does_not_parse_ends_the_loop_as_an_answer():
    clock = Clock(0.0)
    stack = WinnerStack(clock, [NOT_JSON_200], ["FAILED"])
    answers: list[str] = []
    step, resp = await _winner(stack, clock, answers)
    assert (step, resp, answers) == (
        sw.DONE,
        NOT_JSON_200,
        ["200 unreadable body (JSONDecodeError)"],
    )


async def test_build_report_puts_the_failure_first_and_never_raises():
    async def read_raises():
        raise ConnectionError("refused")

    def parse_raises():
        return NOT_JSON_200.json()

    report = await sw.build_report(
        "the original failure",
        [
            ("sync part", lambda: "fine"),
            ("async part that raises", read_raises),
            ("parse that raises", parse_raises),
            ("async part", lambda: asyncio.sleep(0, result="also fine")),
        ],
    )
    assert report.splitlines() == [
        "the original failure",
        "sync part:",
        "fine",
        "async part that raises: unreadable (ConnectionError)",
        "parse that raises: unreadable (JSONDecodeError)",
        "async part:",
        "also fine",
    ]


class ReportClient:
    """What the integration report reads: wiring-status answers a body that does not
    parse, the runs read raises."""

    async def get(self, url, params=None):
        if url.endswith("/wiring-status"):
            return JsonResp(200, "not json")
        raise ConnectionError("runs read refused")


async def test_the_integration_report_survives_every_unreadable_part():
    """The report the stale-writer test fails with: a non-JSON 200 retry answer, a
    non-200 answer, a cancelled call, a wiring-status body that does not parse, and a
    runs read that raises. The failure text is first, every part is named."""
    tasks = [
        await _done_task(NOT_JSON_200),
        await _done_task(JsonResp(409, "{}")),
        await _done_task(cancel=True),
    ]
    timeline = sw.Timeline()
    timeline.mark(1.0, "arming PUT answered")
    report = await sw.stale_writer_report(
        "the original failure",
        ReportClient(),
        "r1",
        "sw1",
        ROW,
        timeline,
        tasks,
        ["200 in_progress"],
    )
    lines = report.splitlines()
    assert lines[0] == "the original failure"
    assert lines[1:3] == ["timeline (loop clock):", "+  0.000s arming PUT answered"]
    assert (
        f"retry-1 answers for row {ROW} in firing order:\n"
        "['200 unreadable body (JSONDecodeError)', '409 -', 'cancelled']"
    ) in report
    assert "winner answers in firing order:\n['200 in_progress']" in report
    assert "row now: unreadable (JSONDecodeError)" in lines
    assert "switch runs, oldest first: unreadable (ConnectionError)" in lines


# --- the canary ---------------------------------------------------------------------

PROVEN = "armed-login"


@pytest.mark.parametrize(
    ("in_flight", "holds"),
    [
        # The proven writer is still inside its login: it decides after the winner.
        ([{"id": PROVEN, "action": "login"}], True),
        ([{"id": "x", "action": "logout"}, {"id": PROVEN, "action": "login"}], True),
        # Only its armed logout is left: its decision was made before the winner
        # drove, so the race was not run.
        ([{"id": "its-logout", "action": "logout"}], False),
        # Its connect_ports: it claimed the row before the winner drove.
        ([{"id": "its-connect", "action": "connect_ports"}], False),
        # Another writer's login is not the writer step 2 proved armed.
        ([{"id": "another-login", "action": "login"}], False),
        ([], False),
    ],
    ids=[
        "proven-login",
        "proven-login-and-a-logout",
        "logout-only-collapsed",
        "own-connect-ports",
        "another-writers-login",
        "nothing",
    ],
)
def test_canary_holds_only_while_the_proven_login_is_in_flight(in_flight, holds):
    assert sw.canary_holds(PROVEN, in_flight) is holds


# --- the teardown wait --------------------------------------------------------------


def _runs_script(*answers):
    """Each call returns (or raises) the next answer; the last one repeats."""
    calls = []

    async def list_runs():
        answer = answers[min(len(calls), len(answers) - 1)]
        calls.append(answer)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return list_runs, calls


async def test_teardown_wait_ends_as_soon_as_no_run_is_in_flight():
    clock = Clock(0.0)
    in_flight = [{"id": "armed-login", "action": "login"}]
    list_runs, calls = _runs_script(in_flight, ConnectionError("x"), in_flight, [])
    assert await sw.wait_until_no_run_in_flight(list_runs, clock=clock.time, sleep=clock.sleep)
    # A read that raised counted as still in flight, not as done.
    assert len(calls) == 4 and clock.slept == [0.5, 0.5, 0.5]


async def test_teardown_wait_gives_up_at_its_budget_and_never_raises():
    clock = Clock(0.0)
    list_runs, calls = _runs_script(ConnectionError("x"))
    assert sw.TEARDOWN_DRIVE_WAIT == 25.0
    done = await sw.wait_until_no_run_in_flight(list_runs, clock=clock.time, sleep=clock.sleep)
    assert done is False
    assert clock.now == sw.TEARDOWN_DRIVE_WAIT and len(calls) == 51
