"""The key layouts the settle step of migration 0030 must handle (issue #2029).

Shared by the SQLite suite (test_ledger_one_live_row_per_key.py) and the Postgres-live
suite (test_ledger_one_live_row_per_key_live_pg.py), so one table is judged on both
databases. Each case is one L1 key (reservation, switch, canonical pair) or one L2 key
(reservation, switch, port, allocation) of its own, seeded on the ledgers as they stood
before #2029 (the ACTIVE-only indexes), with the values the kept row must hold after the
upgrade written out by hand, never computed by the code under test. A case whose `kept`
is None must come out of the upgrade byte for byte as it went in: a key with one live
row, a key with only RELEASED rows, one L2 port with one live row on each of two
allocations (legal by the owner's decision, not a duplicate), and the rows of another
reservation on the very switch and pair, or switch and port, of a settled key.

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
    / "0030_one_live_l1_l2_row_per_key.py"
)
_spec = importlib.util.spec_from_file_location("one_live_l1_l2_row_per_key", _MIGRATION_PATH)
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
T1 = T0 + timedelta(minutes=1)
T2 = T0 + timedelta(minutes=2)
LOW = uuid.UUID("00000000-0000-4000-8000-000000000001")
MID = uuid.UUID("88888888-8888-4888-8888-888888888888")
HIGH = uuid.UUID("ffffffff-ffff-4fff-bfff-fffffffffffe")
NIL = uuid.UUID(int=0)
PHYS = uuid.UUID("12345678-1234-4234-8234-123456789abc")
PAIR = ("1/1", "1/2")
PORT = "0/0/9"
JOIN_UNDO = migration.JOIN_UNDO_PENDING_REMOVAL
FROZEN_JOIN = migration.FROZEN_JOIN_PENDING_REMOVAL

# Each row: (name, status, intended, attempts, last_error, created_at, id), insertion
# order, plus an optional dict of other columns (L1 `physical_connection_id`, L2
# `allocation`, one of the case's allocation names "a1" or "a2", or "nil").
CASES: dict[str, dict] = {
    # --- L1 -------------------------------------------------------------------------
    "l1-active-beside-a-pending-build": {
        "layer": "l1",
        "rows": [
            ("active", "ACTIVE", "ACTIVE", 0, None, T1, HIGH),
            ("build", "FAILED", "ACTIVE", 4, "connect failed", T0, LOW),
        ],
        "kept": "active",
        "expect": ("ACTIVE", "ACTIVE", 0, None),
    },
    "l1-active-beside-a-pending-removal": {
        "layer": "l1",
        "rows": [
            ("removal", "FAILED", "RELEASED", 2, "disconnect failed", T0, LOW),
            ("active", "ACTIVE", "ACTIVE", 0, None, T1, HIGH),
        ],
        "kept": "removal",
        "expect": ("FAILED", "RELEASED", 2, "disconnect failed"),
    },
    "l1-a-build-and-a-removal": {
        "layer": "l1",
        "rows": [
            ("removal", "FAILED", "RELEASED", 1, "disconnect failed", T1, LOW),
            ("build", "FAILED", "ACTIVE", 7, "connect failed", T0, HIGH),
        ],
        "kept": "removal",
        # The largest attempts among the pending removals, not the build's.
        "expect": ("FAILED", "RELEASED", 1, "disconnect failed"),
    },
    "l1-two-builds": {
        "layer": "l1",
        "rows": [
            ("newer", "FAILED", "ACTIVE", 9, "newer failure", T1, LOW),
            ("older", "FAILED", "ACTIVE", 3, "older failure", T0, HIGH),
        ],
        "kept": "older",
        "expect": ("FAILED", "ACTIVE", 9, "older failure"),
    },
    "l1-two-removals-of-one-time-smaller-id-written-second": {
        "layer": "l1",
        "rows": [
            ("larger-id", "FAILED", "RELEASED", 5, "larger id", T0, HIGH),
            ("smaller-id", "FAILED", "RELEASED", 2, "smaller id", T0, LOW),
        ],
        "kept": "smaller-id",
        "expect": ("FAILED", "RELEASED", 5, "smaller id"),
    },
    "l1-three-rows": {
        "layer": "l1",
        "rows": [
            ("removal", "FAILED", "RELEASED", 6, "disconnect failed", T2, LOW),
            ("build", "FAILED", "ACTIVE", 8, "connect failed", T0, MID),
            ("active", "ACTIVE", "ACTIVE", 0, None, T1, HIGH),
        ],
        "kept": "removal",
        "expect": ("FAILED", "RELEASED", 6, "disconnect failed"),
    },
    "l1-an-unset-physical-connection-is-carried": {
        "layer": "l1",
        "rows": [
            ("removal", "FAILED", "RELEASED", 1, "disconnect failed", T0, HIGH),
            ("build", "FAILED", "ACTIVE", 2, "connect failed", T1, LOW, {"phys": PHYS}),
        ],
        "kept": "removal",
        "expect": ("FAILED", "RELEASED", 1, "disconnect failed"),
        "phys": PHYS,
    },
    "l1-frozen-two-builds-are-not-parked": {
        "layer": "l1",
        "frozen": True,
        "rows": [
            ("older", "FAILED", "ACTIVE", 1, "older failure", T0, HIGH),
            ("newer", "FAILED", "ACTIVE", 4, "newer failure", T1, LOW),
        ],
        "kept": "older",
        "expect": ("FAILED", "ACTIVE", 4, "older failure"),
    },
    # L1, left as they are.
    "l1-one-live-row-beside-released-ones": {
        "layer": "l1",
        "rows": [
            ("released", "RELEASED", "RELEASED", 1, None, T0, LOW),
            ("live", "FAILED", "ACTIVE", 2, "connect failed", T1, HIGH),
            ("released-later", "RELEASED", "RELEASED", 0, None, T2, MID),
        ],
        "kept": None,
    },
    "l1-only-released-rows": {
        "layer": "l1",
        "rows": [
            ("first", "RELEASED", "RELEASED", 0, None, T0, LOW),
            ("second", "RELEASED", "RELEASED", 3, "old", T1, HIGH),
        ],
        "kept": None,
    },
    "l1-another-reservation-on-a-settled-pair": {
        "layer": "l1",
        "switch_of": "l1-active-beside-a-pending-build",
        "rows": [
            ("live", "FAILED", "RELEASED", 3, "disconnect failed", T0, LOW),
            ("released", "RELEASED", "RELEASED", 0, None, T1, HIGH),
        ],
        "kept": None,
    },
    # --- L2 -------------------------------------------------------------------------
    "l2-active-beside-a-pending-build": {
        "layer": "l2",
        "rows": [
            ("active", "ACTIVE", "ACTIVE", 0, None, T1, HIGH),
            ("build", "FAILED", "ACTIVE", 4, "add failed", T0, LOW),
        ],
        "kept": "active",
        "expect": ("ACTIVE", "ACTIVE", 0, None),
    },
    "l2-active-beside-a-pending-removal": {
        "layer": "l2",
        "rows": [
            ("removal", "FAILED", "RELEASED", 2, "remove failed", T0, LOW),
            ("active", "ACTIVE", "ACTIVE", 0, None, T1, HIGH),
        ],
        "kept": "removal",
        "expect": ("FAILED", "RELEASED", 2, "remove failed"),
    },
    "l2-a-build-and-a-removal": {
        "layer": "l2",
        "rows": [
            ("removal", "FAILED", "RELEASED", 1, "remove failed", T1, LOW),
            ("build", "FAILED", "ACTIVE", 7, "add failed", T0, HIGH),
        ],
        "kept": "removal",
        "expect": ("FAILED", "RELEASED", 1, "remove failed"),
    },
    "l2-two-builds": {
        "layer": "l2",
        "rows": [
            ("newer", "FAILED", "ACTIVE", 9, "newer failure", T1, LOW),
            ("older", "FAILED", "ACTIVE", 3, "older failure", T0, HIGH),
        ],
        "kept": "older",
        "expect": ("FAILED", "ACTIVE", 9, "older failure"),
    },
    "l2-an-owed-undo-beats-an-older-plain-removal": {
        "layer": "l2",
        "rows": [
            ("plain", "FAILED", "RELEASED", 4, "remove failed", T0, LOW),
            ("owed", "FAILED", "RELEASED", 1, JOIN_UNDO, T1, HIGH),
        ],
        "kept": "owed",
        "expect": ("FAILED", "RELEASED", 4, JOIN_UNDO),
    },
    "l2-a-frozen-join-beats-an-older-plain-removal": {
        "layer": "l2",
        "rows": [
            ("plain", "FAILED", "RELEASED", 1, "remove failed", T0, LOW),
            ("frozen-join", "FAILED", "RELEASED", 0, FROZEN_JOIN, T1, HIGH),
        ],
        "kept": "frozen-join",
        "expect": ("FAILED", "RELEASED", 1, FROZEN_JOIN),
    },
    "l2-an-owed-undo-beats-an-older-frozen-join": {
        "layer": "l2",
        "rows": [
            ("frozen-join", "FAILED", "RELEASED", 3, FROZEN_JOIN, T0, LOW),
            ("owed", "FAILED", "RELEASED", 2, JOIN_UNDO, T1, HIGH),
        ],
        "kept": "owed",
        "expect": ("FAILED", "RELEASED", 3, JOIN_UNDO),
    },
    "l2-active-beside-an-owed-undo": {
        "layer": "l2",
        "rows": [
            ("active", "ACTIVE", "ACTIVE", 0, None, T0, LOW),
            ("owed", "FAILED", "RELEASED", 1, JOIN_UNDO, T1, HIGH),
        ],
        "kept": "owed",
        "expect": ("FAILED", "RELEASED", 1, JOIN_UNDO),
    },
    "l2-two-builds-on-the-nil-allocation": {
        "layer": "l2",
        "rows": [
            ("newer", "FAILED", "ACTIVE", 2, "no allocation", T1, LOW, {"allocation": "nil"}),
            ("older", "FAILED", "ACTIVE", 1, "no allocation", T0, HIGH, {"allocation": "nil"}),
        ],
        "kept": "older",
        "expect": ("FAILED", "ACTIVE", 2, "no allocation"),
    },
    # L2, left as they are.
    "l2-one-port-with-one-live-row-on-each-of-two-allocations": {
        "layer": "l2",
        "rows": [
            ("on-a1", "ACTIVE", "ACTIVE", 0, None, T1, HIGH),
            ("on-a2", "FAILED", "RELEASED", 1, JOIN_UNDO, T0, LOW, {"allocation": "a2"}),
        ],
        "kept": None,
    },
    "l2-one-live-row-beside-released-ones": {
        "layer": "l2",
        "rows": [
            ("released", "RELEASED", "RELEASED", 1, None, T0, LOW),
            ("live", "FAILED", "RELEASED", 2, "remove failed", T1, HIGH),
        ],
        "kept": None,
    },
    "l2-another-reservation-on-a-settled-port": {
        "layer": "l2",
        "switch_of": "l2-active-beside-a-pending-removal",
        "rows": [
            ("live", "ACTIVE", "ACTIVE", 0, None, T0, LOW, {"allocation": "a2"}),
            ("released", "RELEASED", "RELEASED", 0, None, T1, HIGH),
        ],
        "kept": None,
    },
}

TABLES = {"l1": migration._l1_table, "l2": migration._l2_table}


def _name(case: str, part: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"herd-2029/{case}/{part}")


def key_of(case: str) -> dict:
    """The case's key columns, fixed per case name; a case with `switch_of` shares the
    switch (and so the pair or port) of that case, under a reservation of its own."""
    spec = CASES[case]
    switch_case = spec.get("switch_of", case)
    cols = {
        "reservation_id": _name(case, "reservation"),
        "switch_device_id": _name(switch_case, "switch"),
    }
    if spec["layer"] == "l1":
        return cols | {"port_a": PAIR[0], "port_b": PAIR[1]}
    return cols | {"port": PORT, "vlan_assignment_id": _name(case, "a1")}


def row_id(case: str, row_id_part: uuid.UUID) -> uuid.UUID:
    """A row id unique across cases that keeps the case's id ORDER (the low and high
    ids differ in their first byte, which this keeps)."""
    digest = uuid.uuid5(uuid.NAMESPACE_URL, f"herd-2029/{case}").bytes
    return uuid.UUID(bytes=row_id_part.bytes[:8] + digest[8:])


def seed(conn) -> dict[str, dict[str, uuid.UUID]]:
    """Insert every case's rows (and the frozen state of the frozen cases) on a sync
    connection; answer {case: {row name: id}}."""
    state = sa.table(
        "reservation_wiring_state",
        sa.column("reservation_id", sa.Uuid()),
        sa.column("frozen", sa.Boolean()),
        schema=migration._schema,
    )
    ids: dict[str, dict[str, uuid.UUID]] = {}
    for case, spec in CASES.items():
        table = TABLES[spec["layer"]]()
        key = key_of(case)
        if spec.get("frozen"):
            conn.execute(sa.insert(state).values(reservation_id=key["reservation_id"], frozen=True))
        ids[case] = {}
        for name, status, intended, attempts, last_error, at, rid, *more in spec["rows"]:
            extra = more[0] if more else {}
            values = dict(key)
            if spec["layer"] == "l1":
                values["physical_connection_id"] = extra.get("phys")
            elif extra.get("allocation") == "nil":
                values["vlan_assignment_id"] = NIL
            elif extra.get("allocation") == "a2":
                values["vlan_assignment_id"] = _name(case, "a2")
            ids[case][name] = row_id(case, rid)
            conn.execute(
                sa.insert(table).values(
                    id=ids[case][name],
                    status=status,
                    intended=intended,
                    attempts=attempts,
                    last_error=last_error,
                    created_at=at,
                    released_at=T2 if status == "RELEASED" else None,
                    claimed_until=T2 + timedelta(hours=1) if status != "RELEASED" else None,
                    **values,
                )
            )
    return ids


def read(conn) -> dict[uuid.UUID, dict]:
    """Every row of both ledgers, keyed by id, every column."""
    rows: dict[uuid.UUID, dict] = {}
    for make in TABLES.values():
        table = make()
        rows |= {r.id: dict(r._mapping) for r in conn.execute(sa.select(table)).all()}
    return rows


def check(before: dict, after: dict, ids: dict) -> None:
    """Assert `after` is what the settle step leaves of `before` for every case: the
    kept row's values as written out above, every other column of it unchanged but its
    claim (cleared) and, on L1, an unset physical connection (`phys`); the others
    RELEASED with their own attempts, allocation, and creation time; every row of a case
    with no `kept` unchanged."""
    assert set(after) == set(before)
    for case, spec in CASES.items():
        names = ids[case]
        if spec["kept"] is None:
            for rid in names.values():
                assert after[rid] == before[rid], (case, rid)
            continue
        kept = names[spec["kept"]]
        got = after[kept]
        assert (got["status"], got["intended"], got["attempts"], got["last_error"]) == spec[
            "expect"
        ], case
        assert got["claimed_until"] is None, case
        changed = {"attempts", "claimed_until", "physical_connection_id"}
        assert {c: v for c, v in got.items() if c not in changed} == {
            c: v for c, v in before[kept].items() if c not in changed
        }, case
        if spec["layer"] == "l1":
            assert got["physical_connection_id"] == spec.get(
                "phys", before[kept]["physical_connection_id"]
            ), case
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
            kept_columns = ["attempts", "created_at", "reservation_id", "switch_device_id"]
            kept_columns += (
                ["port_a", "port_b", "physical_connection_id"]
                if spec["layer"] == "l1"
                else ["port", "vlan_assignment_id"]
            )
            for column in kept_columns:
                assert row[column] == before[rid][column], (case, name, column)
