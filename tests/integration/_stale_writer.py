"""The decisions of the stale-writer integration test, kept free of I/O (#1238, #1754).

`test_wiring_changed_reconcile.py::test_stale_wiring_writer_does_not_clobber_concurrent_winner`
needs a running stack and runs only in the CI integration job, so the choices it makes
from what it reads are made here, as plain functions over plain values, and its two
polling loops (`watch_for_armed_login`, step 2; `run_winner`, step 3) take every read,
send, clock reading, and sleep as arguments. All of it is pinned stack-free in
`tests/unit/test_stale_writer_steps.py`, the loops against scripted stacks:

- `LoginWatch.observe`: whether an in-flight per-switch `login` run belongs to a writer
  that fetched the ARMED context. The armed mock driver sleeps `mock_sleep_ms` (4000)
  in every call, its login included, while an unarmed login ends well inside one
  second (in CI run 47584451157 the background tick's whole unarmed pass, login and
  three failing `connect_ports` attempts, took 0.77 s). So a login counts as armed only
  when the same run is still non-terminal on a poll at least `ARMED_LOGIN_PROOF_SECONDS`
  after it was first seen. Seeing a login is not enough: in that run step 2 took the
  tick's unarmed login, still PENDING at the first poll, for the armed writer (#1754).
- `stale_step`: what step 2 does after each poll: accept the proven login, re-fire the
  stale retry (the #1238 rule: no login in flight and the latest call answered
  `in_progress`, inside the re-fire window), wait, or give up.
- `winner_step`: what step 3 does after each winner call. `in_progress` is the
  documented "another channel holds the row, try again" answer (WIRE-RETRY-11), so the
  winner is re-fired while it gets that answer, inside `WINNER_REFIRE_WINDOW`, and
  never once the row has been seen ACTIVE or the winner answered anything else.
- `retry_answer_text`, `answer_row`, `format_runs`, `Timeline`: the text the failure
  messages carry, so the next failure can be read from the job log alone.
"""

# The text `retry_answer_text` gives for a call that drove nothing because another
# channel held the row's claim (issue #817).
IN_PROGRESS_ANSWER = "200 in_progress"

# How long an in-flight login must stay non-terminal, from its first sighting, before
# step 2 takes it for the armed writer. The armed login sleeps 4 s; an unarmed one ends
# far inside 1 s (see the module docstring), so 1 s separates the two with margin on
# both sides and still leaves the armed writer about 2.5 s of its login for step 3.
ARMED_LOGIN_PROOF_SECONDS = 1.0

# Issue #1238: how long after the first stale-writer retry a re-fire may still be
# sent. It covers one claim window of a background tick that fetched the switch
# before the arming PUT: an instant login, then three fast failing connect_ports
# attempts. In the 600-run soak of 2026-11-09 that claim was released 0.25 to 0.6 s
# after the manual retry answered, and in CI run 47584451157 0.71 s after it, so
# 10 s is wide margin, not a measured bound.
STALE_REFIRE_WINDOW = 10.0

# Issue #1754: how long after the first winner call it may be re-fired while it
# answers in_progress. The same bound as above, for the same holder: a tick that
# held the row with the fast context when the winner landed.
WINNER_REFIRE_WINDOW = 10.0

# What `LoginWatch.observe` says about one poll.
NO_LOGIN = "none"
UNPROVEN_LOGIN = "unproven"
ARMED_LOGIN = "armed"

# What `stale_step` tells step 2 to do.
ACCEPT = "accept"
REFIRE = "refire"
WAIT = "wait"
GIVE_UP = "give_up"

# What `winner_step` tells step 3 to do (REFIRE and GIVE_UP above, or this).
DONE = "done"


def matching_rows(status_code: int, body, row_id: str) -> list[dict]:
    """The result rows of a wiring retry answer whose id is `row_id`; empty unless a
    200 whose body is an object."""
    if status_code != 200 or not isinstance(body, dict):
        return []
    return [row for row in body.get("results", []) if str(row.get("id")) == str(row_id)]


def retry_answer_text(status_code: int, body, row_id: str) -> str:
    """One retry call's answer for one ledger row, as short text: the HTTP status and
    the outcomes the answer reports for the row with id `row_id`, comma-joined, or "-"
    when the answer does not name the row (any non-200 answer included)."""
    outcomes = ",".join(str(row.get("outcome")) for row in matching_rows(status_code, body, row_id))
    return f"{status_code} {outcomes or '-'}"


def answer_row(status_code: int, body, row_id: str) -> dict | None:
    """The row with id `row_id` in a retry answer, or None; its `attempts` and
    `last_error` go into the failure message."""
    rows = matching_rows(status_code, body, row_id)
    return rows[0] if rows else None


def answer_detail(status_code: int, body, row_id: str) -> str:
    """`retry_answer_text` plus the named row's `attempts` and `last_error` as the
    answer reports them, for the winner's lines in a failure message."""
    text = retry_answer_text(status_code, body, row_id)
    row = answer_row(status_code, body, row_id)
    if row is None:
        return text
    return f"{text} (attempts {row.get('attempts')}, last_error {row.get('last_error')!r})"


class LoginWatch:
    """Remembers when each in-flight login run was first seen, and says whether a poll
    proves an armed writer is inside its login.

    `observe(runs, sent, answered)` takes every non-terminal `login` run one poll
    returned, with the clock readings taken just before the poll's request was sent
    and just after its answer arrived. A run is first seen at the `answered` reading
    of the first poll that lists it, and proven when a later poll sent at least
    `proof_seconds` after that still lists it. A run is non-terminal over one unbroken
    span (PENDING from its creation until its terminal write, which is final), so a
    proven run was in flight for at least `proof_seconds`, however long each request
    took. A run that has finished is never listed again, so it is never proven
    afterwards.
    """

    def __init__(self, proof_seconds: float = ARMED_LOGIN_PROOF_SECONDS):
        self.proof_seconds = proof_seconds
        self.first_seen: dict[str, float] = {}
        self.proven: dict | None = None

    def observe(self, runs: list[dict], sent: float, answered: float) -> str:
        """NO_LOGIN when `runs` is empty, ARMED_LOGIN when one of them is proven (it is
        kept in `self.proven`), else UNPROVEN_LOGIN."""
        if not runs:
            return NO_LOGIN
        verdict = UNPROVEN_LOGIN
        for run in runs:
            first = self.first_seen.setdefault(str(run["id"]), answered)
            if verdict == UNPROVEN_LOGIN and sent - first >= self.proof_seconds:
                self.proven = run
                verdict = ARMED_LOGIN
        return verdict


def stale_step(
    verdict: str,
    latest_answer: str,
    now: float,
    *,
    refire_deadline: float,
    login_deadline: float,
    proof_seconds: float = ARMED_LOGIN_PROOF_SECONDS,
) -> str:
    """Step 2's next move after one poll.

    - ACCEPT: the poll proved an armed writer inside its login.
    - WAIT while a login is in flight but not yet proven: it is proven or gone within
      `proof_seconds` plus one poll. No re-fire is sent meanwhile, since a call that
      found the row free would become a second writer. Past `login_deadline` plus
      `proof_seconds` the poll gives up even then, so step 2 always ends.
    - REFIRE when no login is in flight, the latest stale retry answered
      `in_progress` (a pending call never does, so at most one call is unanswered),
      and `now` is before `refire_deadline` (the #1238 rule).
    - GIVE_UP when no login is in flight and `login_deadline` has passed; else WAIT.
    """
    if verdict == ARMED_LOGIN:
        return ACCEPT
    if verdict == UNPROVEN_LOGIN:
        return GIVE_UP if now >= login_deadline + proof_seconds else WAIT
    if now < refire_deadline and latest_answer == IN_PROGRESS_ANSWER:
        return REFIRE
    if now >= login_deadline:
        return GIVE_UP
    return WAIT


def winner_step(answer: str, row_status: str | None, now: float, *, deadline: float) -> str:
    """Step 3's next move after one winner call and one wiring-status read of the row.

    - DONE once the row reads ACTIVE, whichever channel flipped it: no winner call is
      sent after that, so a re-fire can never drive the row a second time after it
      converged. A stale FAILED write over the ACTIVE row is left for the later
      assertions to catch.
    - DONE when the winner answered anything but `in_progress`: it drove (or the row
      is no longer FAILED for it to drive), and the later assertions judge the result.
    - REFIRE while it answers `in_progress` and `now` is before `deadline`.
    - GIVE_UP when it still answers `in_progress` at `deadline`.
    """
    if row_status == "ACTIVE" or answer != IN_PROGRESS_ANSWER:
        return DONE
    return REFIRE if now < deadline else GIVE_UP


def format_runs(items: list[dict]) -> str:
    """Execution runs as one line each, oldest first by `created_at` (a PENDING run has
    no `started_at` yet): id, action, status, created, started, completed."""
    ordered = sorted(items, key=lambda run: str(run.get("created_at") or ""))
    lines = [
        f"{run.get('id')} {run.get('action')} {run.get('status')} "
        f"created={run.get('created_at')} started={run.get('started_at')} "
        f"completed={run.get('completed_at')}"
        for run in ordered
    ]
    return "\n".join(lines) or "(no runs)"


class Timeline:
    """Labelled clock readings for a failure message: one line each, in clock order
    (a mark from a task's done callback can be recorded after a later one), as seconds
    from the earliest."""

    def __init__(self):
        self.marks: list[tuple[float, str]] = []

    def mark(self, now: float, label: str) -> None:
        self.marks.append((now, label))

    def render(self) -> str:
        if not self.marks:
            return "(no steps recorded)"
        ordered = sorted(self.marks, key=lambda item: item[0])
        start = ordered[0][0]
        return "\n".join(f"+{now - start:7.3f}s {label}" for now, label in ordered)


async def watch_for_armed_login(
    list_logins,
    latest_answer,
    refire,
    *,
    clock,
    sleep,
    timeline: Timeline,
    login_timeout: float = 6.0,
    refire_window: float = STALE_REFIRE_WINDOW,
    interval: float = 0.25,
    proof_seconds: float = ARMED_LOGIN_PROOF_SECONDS,
) -> dict | None:
    """Step 2's poll: the login run proven to be an armed writer's, or None.

    `list_logins()` (awaited) returns every non-terminal `login` run of the switch for
    the reservation; `latest_answer()` is the latest stale retry's answer text
    (`retry_answer_text`, or "pending"); `refire()` sends one more stale retry,
    unawaited. `clock()` and `sleep(seconds)` are the event loop's. Each poll is read
    with `LoginWatch.observe` and acted on by `stale_step`: a re-fire restarts the
    login watch, which then ends `login_timeout` after it. The poll returns None no
    later than `refire_window + login_timeout + proof_seconds` after it starts, plus
    one `interval` and one request.
    """
    start = clock()
    refire_deadline = start + refire_window
    login_deadline = start + login_timeout
    watch = LoginWatch(proof_seconds)
    while True:
        sent = clock()
        runs = await list_logins()
        answered = clock()
        for run in runs:
            if str(run["id"]) not in watch.first_seen:
                timeline.mark(answered, f"login run {run['id']} first seen in flight")
        verdict = watch.observe(runs, sent, answered)
        step = stale_step(
            verdict,
            latest_answer(),
            answered,
            refire_deadline=refire_deadline,
            login_deadline=login_deadline,
            proof_seconds=proof_seconds,
        )
        if step == ACCEPT:
            timeline.mark(answered, f"login run {watch.proven['id']} proven armed")
            return watch.proven
        if step == GIVE_UP:
            timeline.mark(answered, f"step 2 gave up ({verdict} login)")
            return None
        if step == REFIRE:
            refire()
            login_deadline = answered + login_timeout
        await sleep(interval)


async def run_winner(
    call_winner,
    read_row_status,
    row_id: str,
    *,
    clock,
    sleep,
    timeline: Timeline,
    answers: list[str],
    window: float = WINNER_REFIRE_WINDOW,
    interval: float = 0.25,
):
    """Step 3's winner: call it, and call it again while `winner_step` says so.

    `call_winner()` (awaited) sends one winner retry and returns its HTTP response;
    `read_row_status()` (awaited) returns the row's status on wiring-status, or None.
    Each answer goes into `answers` (`answer_detail`) and onto `timeline`. Returns
    `(step, response)`: DONE or GIVE_UP, and the last call's response.
    """
    deadline = clock() + window
    while True:
        timeline.mark(clock(), f"winner call {len(answers) + 1} sent")
        resp = await call_winner()
        body = resp.json() if resp.status_code == 200 else None
        answers.append(answer_detail(resp.status_code, body, row_id))
        timeline.mark(clock(), f"winner call {len(answers)} answered: {answers[-1]}")
        row_status = await read_row_status()
        timeline.mark(clock(), f"row reads {row_status}")
        answer = retry_answer_text(resp.status_code, body, row_id)
        step = winner_step(answer, row_status, clock(), deadline=deadline)
        if step != REFIRE:
            return step, resp
        await sleep(interval)
