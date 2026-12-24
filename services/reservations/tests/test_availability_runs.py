"""The run and free_at arithmetic of the shared window-conflict helper (issue #1939).

`held_runs` joins one device's holding windows into runs on half-open windows;
`device_holds` answers per device through the conflict predicate
`_overlapping_device_ids` and then, for the devices it names, the span read
`_holding_windows` over `holding_read_range`, [start - H, end + H) with H the duration
cap, and `_check_conflicts` names exactly the devices it answers busy. The first block
pins the arithmetic case by case and a 20,000-window run; the next pins the read span,
the statements (the predicate alone for a device it does not name, at most two for 1
device and for 200), a device whose windows are gone by the span read, and the
lower-bound flag at its edge, microsecond by microsecond; the property block compares
the helper, on the SQLite test database, against a brute-force reading of random
ledgers under several caps (the cap disabled, the default, and caps shorter than the
bookings): every status, back-to-back chains on both sides of the window, excluded
reservations, and non-exclusive devices.
"""

import random
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.config import settings
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.services.reservation_service import (
    HeldRun,
    HoldingWindow,
    WindowConflict,
    _assert_no_window_conflicts,
    _check_conflicts,
    _holding_windows,
    device_holds,
    held_runs,
    holding_read_range,
)
from sqlalchemy import event

from tests._harness import TestSessionLocal, engine

T0 = datetime(2030, 1, 7, 0, 0, tzinfo=timezone.utc)
H = timedelta(hours=1)
US = timedelta(microseconds=1)
DEV = uuid.uuid4()
SVC = "app.services.reservation_service"
HOLDING = {
    ReservationStatus.PENDING,
    ReservationStatus.PENDING_PROVISION,
    ReservationStatus.ACTIVE,
}


def _w(start_h: float, end_h: float, rid: uuid.UUID | None = None) -> HoldingWindow:
    return HoldingWindow(DEV, rid or uuid.uuid4(), T0 + start_h * H, T0 + end_h * H)


def _spans(runs: list[HeldRun]) -> list[tuple[float, float]]:
    return [((r.start_time - T0) / H, (r.end_time - T0) / H) for r in runs]


# (holding windows in hours, requested window in hours, expected runs in hours)
CASES = {
    "no-booking": ([], (2, 4), []),
    "ends-exactly-at-the-start": ([(0, 2)], (2, 4), []),
    "starts-exactly-at-the-end": ([(4, 6)], (2, 4), []),
    "inside": ([(2.5, 3)], (2, 4), [(2.5, 3)]),
    "contains-the-window-unclipped": ([(1, 5)], (2, 4), [(1, 5)]),
    "back-to-back-merge": ([(1, 2.5), (2.5, 3)], (2, 4), [(1, 3)]),
    "overlapping-merge": ([(1, 3), (2, 5)], (2, 4), [(1, 5)]),
    "gap-then-second-inside": ([(2, 2.5), (3, 3.5)], (2, 4), [(2, 2.5), (3, 3.5)]),
    "run-past-the-end": ([(3, 9)], (2, 4), [(3, 9)]),
    "chain-past-the-end": ([(3, 5), (5, 7), (7, 8)], (2, 4), [(3, 8)]),
    "chain-before-the-start": ([(-3, 0), (0, 3)], (2, 4), [(-3, 3)]),
    "touching-run-is-not-kept": ([(0, 1), (1, 2)], (2, 4), []),
    "unsorted-input": ([(5, 7), (3, 5), (0, 1)], (2, 4), [(3, 7)]),
    "nested": ([(1, 6), (2, 3)], (2, 4), [(1, 6)]),
}


@pytest.mark.parametrize("case", list(CASES))
def test_held_runs_case_by_case(case):
    windows, (start, end), expected = CASES[case]
    runs = held_runs([_w(s, e) for s, e in windows], T0 + start * H, T0 + end * H)
    assert _spans(runs) == expected


def test_a_run_names_its_reservations_in_the_order_their_windows_start():
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    runs = held_runs([_w(5, 6, c), _w(1, 3, a), _w(3, 5, b)], T0 + 2 * H, T0 + 4 * H)
    assert [r.reservation_ids for r in runs] == [(a, b, c)]


def test_a_run_of_twenty_thousand_windows_merges_whole_in_start_order():
    """A chain of 20,000 back-to-back one-minute windows, given shuffled, then a gap and
    one more window: two runs, the first naming every one of its 20,000 reservations
    once, in the order their windows start. The merge appends each id to its run in
    place (issue #1939), so this costs the sort and one pass, not a copy of the run's
    id list per window."""
    n = 20_000
    minute = timedelta(minutes=1)
    chain = [uuid.uuid4() for _ in range(n)]
    after_gap = uuid.uuid4()
    windows = [
        HoldingWindow(DEV, rid, T0 + i * minute, T0 + (i + 1) * minute)
        for i, rid in enumerate(chain)
    ]
    windows.append(HoldingWindow(DEV, after_gap, T0 + (n + 10) * minute, T0 + (n + 11) * minute))
    random.Random(1939).shuffle(windows)
    runs = held_runs(windows, T0, T0 + (n + 20) * minute)
    assert runs == [
        HeldRun(T0, T0 + n * minute, tuple(chain)),
        HeldRun(T0 + (n + 10) * minute, T0 + (n + 11) * minute, (after_gap,)),
    ]


# --- the read span and its lower-bound flag ------------------------------------------


def _cap(seconds: int):
    return patch.object(settings, "reservation_max_duration_seconds", seconds)


async def _book(device, start, end, status=ReservationStatus.PENDING) -> uuid.UUID:
    rid = uuid.uuid4()
    async with TestSessionLocal() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=uuid.uuid4(),
                device_ids=[str(device)],
                topology_type=TopologyType.PHYSICAL,
                start_time=start,
                end_time=end,
                status=status,
            )
        )
        await s.commit()
    return rid


async def _holds(device, start, end, **kwargs):
    async with TestSessionLocal() as s:
        [h] = await device_holds(s, [device], start, end, exclusive_device_ids=None, **kwargs)
    return h


def test_the_read_span_is_the_window_widened_by_the_cap_on_each_side():
    with _cap(7200):
        assert holding_read_range(T0, T0 + H) == (T0 - 2 * H, T0 + 3 * H)
    with _cap(1):
        assert holding_read_range(T0, T0 + H) == (
            T0 - timedelta(seconds=1),
            T0 + H + timedelta(seconds=1),
        )


def test_the_read_span_is_unbounded_when_the_cap_is_disabled_or_beyond_a_timedelta():
    with _cap(0):
        assert holding_read_range(T0, T0 + H) == (None, None)
    with _cap(10**15):
        assert holding_read_range(T0, T0 + H) == (None, None)


def test_a_side_past_the_datetime_range_is_unbounded_never_an_error():
    top = datetime.max.replace(tzinfo=timezone.utc)
    bottom = datetime.min.replace(tzinfo=timezone.utc)
    with _cap(7200):
        assert holding_read_range(top - 3 * H, top - 2 * H) == (top - 5 * H, top)
        assert holding_read_range(top - 3 * H, top - 2 * H + US) == (top - 5 * H, None)
        assert holding_read_range(bottom + 2 * H, bottom + 3 * H) == (bottom, bottom + 5 * H)
        assert holding_read_range(bottom + 2 * H - US, bottom + 3 * H) == (
            None,
            bottom + 5 * H,
        )


async def test_the_range_read_returns_the_holding_windows_that_intersect_the_span():
    """Every window that intersects [read_from, read_until), of a holding status, not
    the excluded one; nothing that only touches a bound, nothing else."""
    dev, other = uuid.uuid4(), uuid.uuid4()
    lo, hi = T0, T0 + 4 * H
    inside = await _book(dev, T0 + H, T0 + 2 * H)
    across_lo = await _book(dev, T0 - H, T0 + US)
    across_hi = await _book(dev, hi - US, hi + H)
    covering = await _book(dev, T0 - 5 * H, T0 + 9 * H, ReservationStatus.ACTIVE)
    provisioning = await _book(dev, T0 + 2 * H, T0 + 3 * H, ReservationStatus.PENDING_PROVISION)
    excluded = await _book(dev, T0 + H, T0 + 3 * H)
    await _book(dev, T0 - H, T0)  # ends exactly at read_from
    await _book(dev, hi, hi + H)  # starts exactly at read_until
    await _book(other, T0 + H, T0 + 2 * H)  # another device
    for status in (
        ReservationStatus.COMPLETED,
        ReservationStatus.CANCELLED,
        ReservationStatus.FAILED,
    ):
        await _book(dev, T0 + H, T0 + 2 * H, status)
    async with TestSessionLocal() as s:
        found = await _holding_windows(s, [dev], lo, hi, exclude_id=excluded)
        unbounded = await _holding_windows(s, [dev], None, None, exclude_id=excluded)
    assert {w.reservation_id for w in found} == {
        inside,
        across_lo,
        across_hi,
        covering,
        provisioning,
    }
    assert all(w.device_id == dev for w in found)
    assert len(unbounded) == 7


async def _read(devices, start, end, *, exclusive_device_ids=None, exclude_id=None):
    """device_holds for `devices`, with every statement it sent and the devices each
    call of the span read was asked about."""
    seen: list[str] = []
    span_asked: list[set[uuid.UUID]] = []

    def record(conn, cursor, statement, params, context, executemany):
        seen.append(statement)

    async def spy(db, device_ids, *args, **kwargs):
        device_ids = list(device_ids)
        span_asked.append(set(device_ids))
        return await _holding_windows(db, device_ids, *args, **kwargs)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        with patch(f"{SVC}._holding_windows", new=spy):
            async with TestSessionLocal() as s:
                holds = await device_holds(
                    s,
                    devices,
                    start,
                    end,
                    exclusive_device_ids=exclusive_device_ids,
                    exclude_id=exclude_id,
                )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    return holds, seen, span_asked


# A booking of the one device against the window [T0, T0 + 1h) that the conflict
# predicate does not name: (start, end, status, excluded, judged exclusive).
UNNAMED = {
    "ends-exactly-at-the-start": (T0 - H, T0, ReservationStatus.ACTIVE, False, True),
    "starts-exactly-at-the-end": (T0 + H, T0 + 2 * H, ReservationStatus.PENDING, False, True),
    "the-excluded-reservation": (T0, T0 + H, ReservationStatus.PENDING, True, True),
    "completed": (T0, T0 + H, ReservationStatus.COMPLETED, False, True),
    "cancelled": (T0, T0 + H, ReservationStatus.CANCELLED, False, True),
    "failed": (T0, T0 + H, ReservationStatus.FAILED, False, True),
    "non-exclusive-device": (T0, T0 + H, ReservationStatus.ACTIVE, False, False),
}


@pytest.mark.parametrize("case", list(UNNAMED))
async def test_a_device_the_conflict_predicate_does_not_name_costs_the_predicate_alone(case):
    """The first statement is exactly the conflict predicate: a device it does not name
    (a window that only touches, the excluded reservation, a terminal status, a
    non-exclusive device) is free, and nothing but that one statement is read for it,
    whatever the span would hold (a chain on both sides of the window here)."""
    start, end, status, excluded, exclusive = UNNAMED[case]
    dev = uuid.uuid4()
    rid = await _book(dev, start, end, status)
    await _book(dev, T0 - 3 * H, T0 - H)
    await _book(dev, T0 + 2 * H, T0 + 4 * H)
    holds, seen, span_asked = await _read(
        [dev],
        T0,
        T0 + H,
        exclusive_device_ids={str(dev)} if exclusive else set(),
        exclude_id=rid if excluded else None,
    )
    assert [(h.device_id, h.exclusive, h.free, h.busy) for h in holds] == [
        (dev, exclusive, True, ())
    ]
    assert span_asked == []
    assert len(seen) == (1 if exclusive else 0), seen


@pytest.mark.parametrize("busy", [False, True], ids=["all-free", "some-busy"])
async def test_at_most_two_statements_read_the_devices_however_many_are_asked(busy):
    """One device or 200, the same count: the overlap predicate alone when every device
    is free, so a free device costs what the conflict check cost before #1939; the
    predicate and then the span read when some are busy. Neither is recursive, and the
    span read is asked about the busy devices only."""
    devices = [uuid.uuid4() for _ in range(200)]
    if busy:
        for i, d in enumerate(devices[:20]):
            await _book(d, T0 + i * H, T0 + (i + 1) * H)
    counts = []
    for asked in (devices[:1], devices):
        holds, seen, span_asked = await _read(asked, T0, T0 + 30 * H)
        expected_busy = set(asked[:20]) if busy else set()
        assert {h.device_id for h in holds if not h.free} == expected_busy
        assert not any("RECURSIVE" in st.upper() for st in seen), seen
        assert all("reservation_devices" in st for st in seen), seen
        # The first statement is the plain predicate: distinct device ids, no windows.
        assert seen[0].upper().startswith("SELECT DISTINCT RESERVATION_DEVICES.DEVICE_ID"), seen
        assert "reservations.start_time," not in seen[0], seen
        assert span_asked == ([expected_busy] if busy else [])
        counts.append(len(seen))
    assert counts == ([2, 2] if busy else [1, 1])


async def test_a_device_named_busy_whose_windows_are_gone_by_the_span_read_is_free():
    """Between the two statements a holding reservation can be cancelled or end (and
    the availability route and the PATCH extension hold no device lock at all): a
    device the overlap read named but whose span read finds no window meeting the
    window is answered free, with no runs, by every reader of the helper."""
    gone, moved, held = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for d in (gone, moved):
        await _book(d, T0, T0 + 2 * H)
    held_by = await _book(held, T0, T0 + 2 * H)
    real = _holding_windows

    async def changed_meanwhile(db, device_ids, *args, **kwargs):
        windows = await real(db, device_ids, *args, **kwargs)
        out = []
        for w in windows:
            if w.device_id == gone:
                continue  # cancelled between the two statements
            if w.device_id == moved:
                # Now a window that only touches the requested window's end.
                w = HoldingWindow(w.device_id, w.reservation_id, T0 + H, T0 + 3 * H)
            out.append(w)
        return out

    with patch(f"{SVC}._holding_windows", new=changed_meanwhile):
        async with TestSessionLocal() as s:
            holds = await device_holds(
                s, [gone, moved, held], T0, T0 + H, exclusive_device_ids=None
            )
            conflicts = await _check_conflicts(s, [gone, moved, held], T0, T0 + H)
            with pytest.raises(WindowConflict) as refused:
                await _assert_no_window_conflicts(
                    s,
                    [gone, moved, held],
                    T0,
                    T0 + H,
                    exclusive_device_ids=None,
                    answered_device_ids=set(),
                )
    answers = {h.device_id: (h.free, h.busy, h.free_at, h.free_at_is_lower_bound) for h in holds}
    assert answers == {
        gone: (True, (), None, False),
        moved: (True, (), None, False),
        held: (False, (HeldRun(T0, T0 + 2 * H, (held_by,)),), T0 + 2 * H, False),
    }
    assert conflicts == [held]
    assert [h.device_id for h in refused.value.conflicts] == [held]


# The cap is 2 hours and the window [T0, T0 + 1h), so the read reaches T0 + 3h. A chain
# of back-to-back bookings starts at T0 and its last booking ends at the edge, one
# microsecond before it, or one past it; a continuation, when there is one, starts
# where the chain ends.
EDGE = T0 + 3 * H
EDGE_CASES = {
    "ends-one-microsecond-before-the-edge": (EDGE - US, False),
    "ends-exactly-at-the-edge": (EDGE, True),
    "ends-one-microsecond-past-the-edge": (EDGE + US, True),
}


@pytest.mark.parametrize("case", list(EDGE_CASES))
async def test_free_at_is_a_lower_bound_exactly_when_the_last_run_reaches_the_edge(case):
    last_end, flagged = EDGE_CASES[case]
    dev = uuid.uuid4()
    await _book(dev, T0, T0 + 2 * H)
    await _book(dev, T0 + 2 * H, last_end)
    with _cap(7200):
        h = await _holds(dev, T0, T0 + H)
    assert (h.free, h.free_at, h.free_at_is_lower_bound) == (False, last_end, flagged)


@pytest.mark.parametrize("case", list(EDGE_CASES))
async def test_a_continuation_is_read_when_it_starts_before_the_edge_and_flagged_when_not(case):
    """The flag is not idle: a booking that continues the chain from the edge on is not
    read, and the answer says free_at may be later; one that starts before the edge is
    read and joined."""
    last_end, _ = EDGE_CASES[case]
    dev = uuid.uuid4()
    await _book(dev, T0, T0 + 2 * H)
    await _book(dev, T0 + 2 * H, last_end)
    await _book(dev, last_end, last_end + H)
    with _cap(7200):
        h = await _holds(dev, T0, T0 + H)
    if last_end < EDGE:
        assert (h.free_at, h.free_at_is_lower_bound) == (last_end + H, True)
    else:
        # The continuation is beyond the read: free_at is the chain's end, and the
        # device is truly held until last_end + H, which the flag admits.
        assert (h.free_at, h.free_at_is_lower_bound) == (last_end, True)
    with _cap(0):
        unbounded = await _holds(dev, T0, T0 + H)
    assert (unbounded.free_at, unbounded.free_at_is_lower_bound) == (last_end + H, False)


async def test_a_first_run_that_starts_at_or_before_the_read_start_may_have_begun_earlier():
    """Mirrored on the left: the read starts at T0 - 2h. A run whose start is after it
    is exact; one whose start the read reaches back to may have begun earlier, and
    nothing ever drops the busy verdict."""
    exact, cut = uuid.uuid4(), uuid.uuid4()
    await _book(exact, T0 - 2 * H + US, T0 + US)
    await _book(cut, T0 - 5 * H, T0 - 3 * H)
    await _book(cut, T0 - 3 * H, T0 - H)
    await _book(cut, T0 - H, T0 + US)
    with _cap(7200):
        e = await _holds(exact, T0, T0 + H)
        c = await _holds(cut, T0, T0 + H)
    assert [(r.start_time, r.end_time) for r in e.busy] == [(T0 - 2 * H + US, T0 + US)]
    assert [(r.start_time, r.end_time) for r in c.busy] == [(T0 - 3 * H, T0 + US)]
    assert (c.free, c.free_at, c.free_at_is_lower_bound) == (False, T0 + US, False)


async def test_a_free_device_is_never_flagged():
    dev = uuid.uuid4()
    await _book(dev, T0 + H, T0 + 9 * H)
    with _cap(7200):
        h = await _holds(dev, T0, T0 + H)
    assert (h.free, h.free_at, h.free_at_is_lower_bound) == (True, None, False)


# --- the helper against a brute-force reading of random ledgers -------------------

DEVICES = [uuid.uuid4() for _ in range(3)]
# None keeps the configured default (30 days, beyond every window here); 0 disables the
# cap; 1 to 3 hours are shorter than some bookings, so runs reach the read's edges.
CAPS = [None, 0, 3600, 7200, 10800]


async def _seed(rng: random.Random) -> list[dict]:
    """A random ledger on a whole-hour grid, so ends often equal starts."""
    rows = []
    async with TestSessionLocal() as s:
        for _ in range(rng.randint(0, 16)):
            start = rng.randint(0, 20)
            row = {
                "id": uuid.uuid4(),
                "devices": rng.sample(DEVICES, rng.randint(1, 2)),
                "start": T0 + start * H,
                "end": T0 + (start + rng.randint(1, 4)) * H,
                "status": rng.choice(list(ReservationStatus)),
            }
            rows.append(row)
            s.add(
                Reservation(
                    id=row["id"],
                    user_id=uuid.uuid4(),
                    device_ids=[str(d) for d in row["devices"]],
                    topology_type=TopologyType.PHYSICAL,
                    start_time=row["start"],
                    end_time=row["end"],
                    status=row["status"],
                )
            )
        await s.commit()
    return rows


def _brute_runs(rows, device, exclude, start, end):
    """Connected components of the device's live windows (touching joins), kept when
    they overlap [start, end): computed without sorting tricks, by repeated union."""
    spans = [
        [r["start"], r["end"], {r["id"]}]
        for r in rows
        if device in r["devices"] and r["status"] in HOLDING and r["id"] != exclude
    ]
    merged = True
    while merged:
        merged = False
        for i in range(len(spans)):
            for j in range(i + 1, len(spans)):
                a, b = spans[i], spans[j]
                if a[0] <= b[1] and b[0] <= a[1]:
                    spans[i] = [min(a[0], b[0]), max(a[1], b[1]), a[2] | b[2]]
                    del spans[j]
                    merged = True
                    break
            if merged:
                break
    return sorted((s, e, frozenset(ids)) for s, e, ids in spans if s < end and e > start)


def assert_runs_keep_the_promise(h, truth, read_from, read_until):
    """What `device_holds` promises against the true runs of the whole ledger: one run
    per true run, each exact where it lies inside the read span; a run's end at or past
    `read_until` is only a lower bound and is flagged, a run's start at or before
    `read_from` only an upper bound. Shared with the live-Postgres brute force."""
    assert len(h.busy) == len(truth)
    for i, (run, (t_start, t_end, t_ids)) in enumerate(zip(h.busy, truth, strict=True)):
        end_exact = read_until is None or run.end_time < read_until
        start_exact = read_from is None or run.start_time > read_from
        if end_exact:
            assert run.end_time == t_end
        else:
            assert i == len(truth) - 1 and t_end >= run.end_time
        if start_exact:
            assert run.start_time == t_start
        else:
            assert i == 0 and t_start <= run.start_time
        assert set(run.reservation_ids) <= t_ids
        if end_exact and start_exact:
            assert set(run.reservation_ids) == t_ids
    flagged = bool(truth) and read_until is not None and h.busy[-1].end_time >= read_until
    assert h.free_at_is_lower_bound is flagged
    if truth and not flagged:
        assert h.free_at == truth[-1][1]


@pytest.mark.parametrize("seed", range(40))
async def test_the_helper_equals_a_brute_force_reading_of_the_ledger(seed):
    rng = random.Random(seed)
    rows = await _seed(rng)
    for _ in range(12):
        start_h = rng.randint(-2, 22)
        start = T0 + start_h * H
        end = T0 + (start_h + rng.randint(1, 5)) * H
        exclude = rng.choice([None, None] + [r["id"] for r in rows])
        exclusive = {str(d) for d in DEVICES if rng.random() < 0.8}
        cap = rng.choice(CAPS)
        seconds = settings.reservation_max_duration_seconds if cap is None else cap
        # The span the promise is judged against, worked out here, not by the helper.
        read_from, read_until = (
            (start - timedelta(seconds=seconds), end + timedelta(seconds=seconds))
            if seconds
            else (None, None)
        )
        with _cap(seconds):
            async with TestSessionLocal() as s:
                holds = await device_holds(
                    s, DEVICES, start, end, exclusive_device_ids=exclusive, exclude_id=exclude
                )
                conflicts = await _check_conflicts(
                    s, DEVICES, start, end, exclude_id=exclude, exclusive_device_ids=exclusive
                )
                judged = [d for d in DEVICES if str(d) in exclusive]
                found = await _holding_windows(s, judged, read_from, read_until, exclude_id=exclude)
        # The read returns every holding window of a judged device that intersects the
        # span, and nothing else: no other status, not the excluded one.
        assert sorted((w.device_id, w.reservation_id) for w in found) == sorted(
            (d, r["id"])
            for r in rows
            for d in r["devices"]
            if d in judged
            and r["status"] in HOLDING
            and r["id"] != exclude
            and (read_until is None or r["start"] < read_until)
            and (read_from is None or r["end"] > read_from)
        )
        assert [h.device_id for h in holds] == DEVICES
        for h in holds:
            truth = (
                _brute_runs(rows, h.device_id, exclude, start, end)
                if str(h.device_id) in exclusive
                else []
            )
            assert_runs_keep_the_promise(h, truth, read_from, read_until)
            if cap == 0 or cap is None:
                got = sorted(
                    (r.start_time, r.end_time, frozenset(r.reservation_ids)) for r in h.busy
                )
                assert got == truth, (seed, h.device_id)
            overlapping = any(
                h.device_id in r["devices"]
                and r["status"] in HOLDING
                and r["id"] != exclude
                and r["start"] < end
                and r["end"] > start
                for r in rows
            )
            assert h.free is not (overlapping and str(h.device_id) in exclusive)
            assert (h.device_id in conflicts) is not h.free
            if h.free_at is not None and h.free_at < end:
                # From free_at to the window's end nothing holds the device.
                assert not any(
                    h.device_id in r["devices"]
                    and r["status"] in HOLDING
                    and r["id"] != exclude
                    and r["start"] < end
                    and r["end"] > h.free_at
                    for r in rows
                )
        assert conflicts == [h.device_id for h in holds if not h.free]
