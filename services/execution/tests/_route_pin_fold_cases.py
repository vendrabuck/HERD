"""The key layouts the settle step of migration 0029 must handle (issue #2007).

Shared by the SQLite suite (test_route_pin_one_live_per_key.py) and the Postgres-live
suite (test_route_pin_one_live_per_key_live_pg.py), so one table is judged on both
databases. Each case is one (reservation, switch) key of its own, seeded on the ledger
as it stood before #2007 (the ACTIVE-only index), with the values the kept pin must hold
after the upgrade written out by hand, never computed by the code under test. A case
whose `kept` is None must come out of the upgrade byte for byte as it went in: a key
with one live pin, a key with only RELEASED pins, and the foreign keys beside them.

Each layout is written so that the order the rows were inserted in, their creation
times, and their ids, read alone, point at another row than the kept one in at least
one case.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sqlalchemy as sa

_MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "migrations"
    / "versions"
    / "0029_one_live_route_pin_per_key.py"
)
_spec = importlib.util.spec_from_file_location("one_live_route_pin_per_key", _MIGRATION_PATH)
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
T1 = T0 + timedelta(minutes=1)
T2 = T0 + timedelta(minutes=2)
LOW = uuid.UUID("00000000-0000-4000-8000-000000000001")
MID = uuid.UUID("88888888-8888-4888-8888-888888888888")
HIGH = uuid.UUID("ffffffff-ffff-4fff-bfff-fffffffffffe")


def route(n: int, **extra) -> dict:
    return {
        "destination": f"10.{n}.0.0/24",
        "next_hop": f"192.0.2.{n}",
        "interface": f"eth{n}",
    } | extra


R1, R2, R3, R4 = route(1), route(2), route(3), route(4)
# R1 again, spelled another way: a host address in the network, so the canonical
# destination is the same and the identity is R1's (the first spelling is kept).
R1_AGAIN = {"destination": "10.1.0.7/24", "next_hop": "192.0.2.1", "interface": "eth1"}
# R1 in a virtual router: another identity.
R1_VRF = route(1, virtual_router="blue")
# An entry that is not a route object, kept verbatim and compared by its JSON text.
ODD = ["not", "a", "route"]

# (name, status, intended, attempts, last_error, routes, created_at, id), insertion order.
CASES: dict[str, dict] = {
    "active-beside-a-failed-build": {
        "rows": [
            ("active", "ACTIVE", "ACTIVE", 0, None, [R1], T1, HIGH),
            ("build", "FAILED", "ACTIVE", 4, "configure failed", [R2, R1_AGAIN], T0, LOW),
        ],
        "kept": "active",
        "expect": ("FAILED", "ACTIVE", 4, "configure failed", [R1, R2]),
    },
    "active-beside-a-failed-removal": {
        "rows": [
            ("removal", "FAILED", "RELEASED", 2, "remove failed", [R2], T0, LOW),
            ("active", "ACTIVE", "ACTIVE", 0, None, [R1], T1, HIGH),
        ],
        "kept": "active",
        "expect": ("FAILED", "RELEASED", 2, "remove failed", [R1, R2]),
    },
    "a-build-and-a-removal": {
        "rows": [
            ("removal", "FAILED", "RELEASED", 1, "remove failed", [R2, R3], T1, LOW),
            ("build", "FAILED", "ACTIVE", 7, "configure failed", [R1, R2], T0, HIGH),
        ],
        "kept": "build",
        "expect": ("FAILED", "RELEASED", 1, "remove failed", [R1, R2, R3]),
    },
    "two-builds": {
        "rows": [
            ("newer", "FAILED", "ACTIVE", 9, "newer failure", [R2], T1, LOW),
            ("older", "FAILED", "ACTIVE", 3, "older failure", [R1, R1_VRF], T0, HIGH),
        ],
        "kept": "older",
        "expect": ("FAILED", "ACTIVE", 9, "older failure", [R1, R1_VRF, R2]),
    },
    "two-removals-of-one-time-smaller-id-written-second": {
        "rows": [
            ("larger-id", "FAILED", "RELEASED", 5, "larger id", [R2, ODD], T0, HIGH),
            ("smaller-id", "FAILED", "RELEASED", 2, "smaller id", [], T0, LOW),
        ],
        "kept": "smaller-id",
        "expect": ("FAILED", "RELEASED", 5, "smaller id", [R2, ODD]),
    },
    "three-pins": {
        "rows": [
            ("removal", "FAILED", "RELEASED", 6, "remove failed", [R3, R4], T2, LOW),
            ("build", "FAILED", "ACTIVE", 8, "configure failed", [R2], T0, MID),
            ("active", "ACTIVE", "ACTIVE", 0, None, [R1, R2], T1, HIGH),
        ],
        "kept": "active",
        "expect": ("FAILED", "RELEASED", 6, "remove failed", [R1, R2, R3, R4]),
    },
    "frozen-active-beside-a-failed-build": {
        "frozen": True,
        "rows": [
            ("build", "FAILED", "ACTIVE", 4, "configure failed", [R2], T0, LOW),
            ("active", "ACTIVE", "ACTIVE", 0, None, [R1], T1, HIGH),
        ],
        "kept": "active",
        "expect": ("FAILED", "RELEASED", 0, migration.TEARDOWN_PENDING_REMOVAL, [R1, R2]),
    },
    "frozen-two-removals": {
        "frozen": True,
        "rows": [
            ("older", "FAILED", "RELEASED", 2, "older removal", [R1], T0, HIGH),
            ("newer", "FAILED", "RELEASED", 4, "newer removal", [R2], T1, LOW),
        ],
        "kept": "older",
        "expect": ("FAILED", "RELEASED", 4, "older removal", [R1, R2]),
    },
    # Left as they are.
    "one-live-pin-beside-released-ones": {
        "rows": [
            ("released", "RELEASED", "RELEASED", 1, None, [R2], T0, LOW),
            ("live", "FAILED", "ACTIVE", 2, "configure failed", [R1], T1, HIGH),
        ],
        "kept": None,
    },
    "only-released-pins": {
        "rows": [
            ("first", "RELEASED", "RELEASED", 0, None, [R1], T0, LOW),
            ("second", "RELEASED", "RELEASED", 3, "old", [R2], T1, HIGH),
        ],
        "kept": None,
    },
    "one-active-pin": {
        "rows": [("active", "ACTIVE", "ACTIVE", 0, None, [R1], T0, LOW)],
        "kept": None,
    },
}


def key_of(case: str) -> tuple[uuid.UUID, uuid.UUID]:
    """The case's (reservation, switch), fixed per case name."""
    return (
        uuid.uuid5(uuid.NAMESPACE_URL, f"herd-2007/{case}/reservation"),
        uuid.uuid5(uuid.NAMESPACE_URL, f"herd-2007/{case}/switch"),
    )


def row_id(case: str, row_id_part: uuid.UUID) -> uuid.UUID:
    """A row id unique across cases that keeps the case's id ORDER (the low and high
    ids differ in their first byte, which this keeps)."""
    digest = uuid.uuid5(uuid.NAMESPACE_URL, f"herd-2007/{case}").bytes
    return uuid.UUID(bytes=row_id_part.bytes[:8] + digest[8:])


def seed(conn) -> dict[str, dict[str, uuid.UUID]]:
    """Insert every case's rows (and the frozen state of the frozen cases) on a sync
    connection; answer {case: {row name: id}}."""
    pins = migration._pins()
    state = migration._wiring_state()
    ids: dict[str, dict[str, uuid.UUID]] = {}
    for case, spec in CASES.items():
        res, sw = key_of(case)
        if spec.get("frozen"):
            conn.execute(sa.insert(state).values(reservation_id=res, frozen=True))
        ids[case] = {}
        for name, status, intended, attempts, last_error, routes, at, rid in spec["rows"]:
            ids[case][name] = row_id(case, rid)
            conn.execute(
                sa.insert(pins).values(
                    id=ids[case][name],
                    reservation_id=res,
                    device_id=sw,
                    routes=routes,
                    status=status,
                    intended=intended,
                    attempts=attempts,
                    last_error=last_error,
                    created_at=at,
                    released_at=T2 if status == "RELEASED" else None,
                    claimed_until=T2 + timedelta(hours=1) if status == "FAILED" else None,
                )
            )
    return ids


def read(conn) -> dict[uuid.UUID, dict]:
    """Every pin, keyed by id, every column."""
    pins = migration._pins()
    return {r.id: dict(r._mapping) for r in conn.execute(sa.select(pins)).all()}


def check(before: dict, after: dict, ids: dict) -> None:
    """Assert `after` is what the settle step leaves of `before` for every case: the
    kept pin's values as written out above, the others RELEASED with their own routes,
    attempts, and creation time, and every pin of a case with no `kept` unchanged."""
    assert set(after) == set(before)
    for case, spec in CASES.items():
        names = ids[case]
        if spec["kept"] is None:
            for rid in names.values():
                assert after[rid] == before[rid], (case, rid)
            continue
        kept = names[spec["kept"]]
        got = after[kept]
        assert (
            got["status"],
            got["intended"],
            got["attempts"],
            got["last_error"],
            got["routes"],
        ) == spec["expect"], case
        assert got["claimed_until"] is None, case
        unchanged = ("id", "reservation_id", "device_id", "created_at", "released_at")
        assert {c: got[c] for c in unchanged} == {c: before[kept][c] for c in unchanged}, case
        for name, rid in names.items():
            if rid == kept:
                continue
            row = after[rid]
            assert (row["status"], row["intended"], row["claimed_until"]) == (
                "RELEASED",
                "RELEASED",
                None,
            ), (case, name)
            assert row["last_error"] == migration.FOLDED_REASON.format(kept=kept), (case, name)
            assert row["released_at"] is not None, (case, name)
            for column in ("routes", "attempts", "created_at", "reservation_id", "device_id"):
                assert row[column] == before[rid][column], (case, name, column)
