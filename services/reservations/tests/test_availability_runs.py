"""The run and free_at arithmetic of the shared window-conflict helper (issue #1939).

`held_runs` joins one device's holding windows into runs on half-open windows;
`device_holds` answers per device through the one query `_holding_windows`, and
`_check_conflicts` names exactly the devices it answers busy. The first block pins the
arithmetic case by case; the property block compares the helper, on the SQLite test
database, against a brute-force reading of random ledgers: every status, back-to-back
chains on both sides of the window, excluded reservations, and non-exclusive devices.
"""

import random
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.services.reservation_service import (
    HeldRun,
    HoldingWindow,
    _check_conflicts,
    _holding_windows,
    device_holds,
    held_runs,
)

from tests._harness import TestSessionLocal

T0 = datetime(2030, 1, 7, 0, 0, tzinfo=timezone.utc)
H = timedelta(hours=1)
DEV = uuid.uuid4()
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


# --- the helper against a brute-force reading of random ledgers -------------------

DEVICES = [uuid.uuid4() for _ in range(3)]


async def _seed(rng: random.Random) -> list[dict]:
    """A random ledger on a whole-hour grid, so ends often equal starts."""
    rows = []
    async with TestSessionLocal() as s:
        for _ in range(rng.randint(0, 9)):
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
        async with TestSessionLocal() as s:
            holds = await device_holds(
                s, DEVICES, start, end, exclusive_device_ids=exclusive, exclude_id=exclude
            )
            conflicts = await _check_conflicts(
                s, DEVICES, start, end, exclude_id=exclude, exclusive_device_ids=exclusive
            )
            judged = [d for d in DEVICES if str(d) in exclusive]
            found = await _holding_windows(s, judged, start, end, exclude_id=exclude)
        # The query reads exactly the windows of the runs that meet the window: nothing
        # for a device the predicate does not name, nothing outside those runs.
        assert sorted((w.device_id, w.reservation_id) for w in found) == sorted(
            (d, rid)
            for d in judged
            for _s, _e, ids in _brute_runs(rows, d, exclude, start, end)
            for rid in ids
        )
        assert [h.device_id for h in holds] == DEVICES
        for h in holds:
            expected = (
                _brute_runs(rows, h.device_id, exclude, start, end)
                if str(h.device_id) in exclusive
                else []
            )
            got = sorted((r.start_time, r.end_time, frozenset(r.reservation_ids)) for r in h.busy)
            assert got == expected, (seed, h.device_id)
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
