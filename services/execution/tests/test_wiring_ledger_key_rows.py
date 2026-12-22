"""The row a key-based read or write of an L1, L2, or L3 ledger takes, and what its write
may change (issues #2008 and #2009).

Two invariants, each run on every ledger:

1. Issue #2009: every read or key-based write that takes ONE row of an L1 key
   (reservation, switch, canonical port pair) or an L2 key (reservation, switch, port)
   takes the same row on every run, by one explicit order per ledger
   (`l1_assignment_service.KEY_ROW_ORDER`, `l2_membership_service.KEY_ROW_ORDER`, the
   shape of `route_service.KEY_PIN_ORDER`): the ACTIVE row, then the oldest FAILED row,
   then the smaller id. Before #2029 the active-row indexes covered ACTIVE rows only, so
   a key could hold an ACTIVE and a FAILED row, or two FAILED rows; since #2029 the
   one-live-row indexes refuse that (on L2 for rows of one port on one allocation, the
   layouts here), so each layout of two live rows is seeded below the guard, on the
   ledger as it stood before (tests/_ledger_live_key_index.py), and the order is kept: it
   decides which row is meant should a key ever hold more than one. Each layout below is
   written so that
   the order the rows were inserted in, their creation times, and their ids, read alone,
   point at the OTHER row in at least one case; "meant" is the row the order takes.
   SQLite answers an unordered SELECT in insertion order, so the layouts that insert the
   meant row second fail with the order removed.

2. Issue #2008: a key-based write changes a row only when the row is still in the status
   the write was decided on. Every key-based writer reads its row `FOR UPDATE` (held to
   its commit; nothing on SQLite), and a key-based FAILURE write is one UPDATE matching
   the row's id and the status it read. SQLite takes no row lock, so here the other
   writer is run to completion right after the writer's locked read (the read is
   recognized by its FOR UPDATE, so a writer that reads with no lock never reaches the
   interleaving and fails the test); the compare then refuses the write. The lock itself
   is proven on PostgreSQL in test_wiring_ledger_key_writes_live_pg.py.

Foreign rows (another reservation on the same switch, the same reservation on another
switch) are seeded in every test and asserted unchanged.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l1_assignment_service as l1
from app.services import l2_membership_service as l2
from app.services import route_service as l3
from app.services.l1_assignment_service import freeze_reservation_wiring
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._ledger_live_key_index import drop_live_key_indexes

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


RES = uuid.uuid4()
RES_2 = uuid.uuid4()
RES_3 = uuid.uuid4()
SW = uuid.uuid4()
SW_2 = uuid.uuid4()
SW_3 = uuid.uuid4()
CA, CB = "1/1", "1/2"
PORT = "0/0/1"
ROUTES = [{"destination": "10.1.0.0/24", "next_hop": "192.0.2.1", "interface": "eth1"}]
WIN_ROUTES = [{"destination": "10.9.0.0/24", "next_hop": "192.0.2.9", "interface": "eth9"}]
FAILED_ROUTES = [{"destination": "10.5.0.0/24", "next_hop": "192.0.2.5", "interface": "eth5"}]
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
LATER = T0 + timedelta(minutes=1)
LOW_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
HIGH_ID = uuid.UUID("ffffffff-ffff-4fff-bfff-fffffffffffe")

MODELS = {"l1": L1ConnectionAssignment, "l2": L2PortAssignment, "l3": RouteAssignment}

# (name, status, created_at, id) in the order the rows are written.
ACTIVE_AND_FAILED = {
    "active-written-first": [("meant", "ACTIVE", T0, LOW_ID), ("other", "FAILED", LATER, HIGH_ID)],
    "failed-written-first-older-smaller-id": [
        ("other", "FAILED", T0, LOW_ID),
        ("meant", "ACTIVE", LATER, HIGH_ID),
    ],
}
TWO_FAILED = {
    "older-written-second-larger-id": [
        ("other", "FAILED", LATER, LOW_ID),
        ("meant", "FAILED", T0, HIGH_ID),
    ],
    "same-time-smaller-id-written-second": [
        ("other", "FAILED", T0, HIGH_ID),
        ("meant", "FAILED", T0, LOW_ID),
    ],
}
# A status outside ACTIVE and FAILED ranks after both, whatever its name sorts as
# ("ABANDONED" sorts before both as text).
WITH_ANOTHER_STATUS = {
    "active-beside-abandoned": [
        ("other", "ABANDONED", T0, LOW_ID),
        ("meant", "ACTIVE", LATER, HIGH_ID),
    ],
    "failed-beside-abandoned": [
        ("other", "ABANDONED", T0, LOW_ID),
        ("meant", "FAILED", LATER, HIGH_ID),
    ],
}


def _layouts(*tables):
    merged = {}
    for table in tables:
        merged |= table
    return pytest.mark.parametrize("layout", list(merged.values()), ids=list(merged))


async def _allocation(reservation=RES, vlan_id=100) -> uuid.UUID:
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=reservation,
            fabric_id=uuid.uuid4(),
            vlan_id=vlan_id,
            switch_device_ids=[str(SW), str(SW_2)],
            defined_switch_ids=[str(SW), str(SW_2)],
            status="ACTIVE",
        )
        s.add(va)
        await s.commit()
        return va.id


class _Ledger:
    """One layer's key, the rows a test seeds on it, and the foreign rows beside it."""

    def __init__(self, layer: str):
        self.layer = layer
        self.model = MODELS[layer]
        self.ids: dict[str, uuid.UUID] = {}
        self.foreign: list[uuid.UUID] = []
        self.va: uuid.UUID | None = None

    def _cols(self, res, sw) -> dict:
        if self.layer == "l1":
            return {"reservation_id": res, "switch_device_id": sw, "port_a": CA, "port_b": CB}
        if self.layer == "l2":
            return {
                "reservation_id": res,
                "switch_device_id": sw,
                "port": PORT,
                "vlan_assignment_id": self.va,
            }
        return {"reservation_id": res, "device_id": sw, "routes": ROUTES}

    async def insert(self, res, sw, status, *, intended=None, last_error=None, at=None, id_=None):
        async with TestSessionLocal() as s:
            row = self.model(
                id=id_ or uuid.uuid4(),
                status=status,
                intended=intended or ("RELEASED" if status == "RELEASED" else "ACTIVE"),
                attempts=1 if status == "FAILED" else 0,
                last_error=last_error
                if last_error is not None
                else ("seeded" if status == "FAILED" else None),
                **self._cols(res, sw),
            )
            if at is not None:
                row.created_at = at
            s.add(row)
            await s.commit()
            return row.id

    async def seed(self, layout, *, intended=None, last_error=None):
        if self.layer == "l2":
            self.va = await _allocation()
        if self.layer != "l3" and sum(status != "RELEASED" for _n, status, *_ in layout) > 1:
            # Issue #2029: the one-live-row index refuses a second live row of the key,
            # so a layout of two is seeded on the ledger as it stood before #2029.
            await drop_live_key_indexes(test_engine)
        # Foreign rows: another reservation on the same switch on another pair or
        # allocation, and the same reservation on another switch.
        for res, sw in ((RES_2, SW), (RES, SW_2)):
            for status in ("ACTIVE", "FAILED"):
                self.foreign.append(await self._foreign(res, sw, status))
        for name, status, at, row_id in layout:
            self.ids[name] = await self.insert(
                RES,
                SW,
                status,
                intended=(intended or {}).get(name),
                last_error=(last_error or {}).get(name),
                at=at,
                id_=row_id,
            )

    async def _foreign(self, res, sw, status):
        if status == "FAILED":
            # One key holds one live row on every ledger (issue #2007,
            # `uq_route_live_per_res_device`; issue #2029, `uq_l1_live_per_res_switch_pair`
            # and `uq_l2_live_per_res_switch_port_vlan`): the FAILED foreign row goes on a
            # key of its own, still another reservation on the same switch, or the same
            # reservation on another switch.
            res, sw = (RES_3, sw) if res == RES_2 else (res, SW_3)
        if self.layer == "l1" and res in (RES_2, RES_3):
            # Another reservation's ACTIVE row on the key's own pair would share its
            # active-pair slot: give it another pair on the same switch.
            async with TestSessionLocal() as s:
                row = L1ConnectionAssignment(
                    reservation_id=res,
                    switch_device_id=sw,
                    port_a="1/0",
                    port_b=CB,
                    status=status,
                    intended="ACTIVE",
                    attempts=1,
                )
                s.add(row)
                await s.commit()
                return row.id
        if self.layer == "l2" and res in (RES_2, RES_3):
            saved, self.va = self.va, await _allocation(res, 200)
            try:
                return await self.insert(res, sw, status)
            finally:
                self.va = saved
        return await self.insert(res, sw, status)

    async def row(self, name_or_id) -> tuple:
        row_id = self.ids.get(name_or_id, name_or_id)
        async with TestSessionLocal() as s:
            r = await s.get(self.model, row_id)
            out = (r.status, r.intended, r.attempts, r.last_error)
            return out + ((r.routes,) if self.layer == "l3" else ())

    async def foreign_snapshot(self) -> dict:
        return {row_id: await self.row(row_id) for row_id in self.foreign}

    async def live_rows_of_key(self) -> list:
        async with TestSessionLocal() as s:
            rows = (await s.execute(select(self.model))).scalars().all()
        return [
            r
            for r in rows
            if r.reservation_id == RES and self._on_key(r) and r.status != "RELEASED"
        ]

    def _on_key(self, r) -> bool:
        if self.layer == "l1":
            return (r.switch_device_id, r.port_a, r.port_b) == (SW, CA, CB)
        if self.layer == "l2":
            return (r.switch_device_id, r.port) == (SW, PORT)
        return r.device_id == SW


# --- issue #2009: one order per ledger ------------------------------------------------


async def _gate(layer, s):
    if layer == "l1":
        return await l1.pair_needs_release(s, RES, SW, CB, CA)
    return await l2.membership_needs_remove(s, RES, SW, PORT)


@pytest.mark.parametrize("layer", ["l1", "l2"])
@_layouts(ACTIVE_AND_FAILED, TWO_FAILED, WITH_ANOTHER_STATUS)
async def test_the_release_gate_judges_the_first_row_in_the_key_order(layer, layout):
    """The meant row is ACTIVE or a pending removal (True); the other row, a FAILED build
    or a status the gate does not count, alone answers False (pair_needs_release with
    the pair given reversed, membership_needs_remove)."""
    led = _Ledger(layer)
    await led.seed(
        layout, intended={"meant": "RELEASED"} if _meant_status(layout) == "FAILED" else {}
    )
    before = await led.foreign_snapshot()
    async with TestSessionLocal() as s:
        assert await _gate(layer, s) is True
    assert await led.foreign_snapshot() == before


def _meant_status(layout):
    return next(status for name, status, _at, _id in layout if name == "meant")


async def _fail_by_key(led, intended, *, attempts=3, err="driver failed", db=None):
    async def _run(s):
        if led.layer == "l1":
            return await l1.record_l1_failed(s, RES, SW, CA, CB, attempts, err, intended=intended)
        if led.layer == "l2":
            return await l2.record_l2_failed(
                s, RES, led.va, SW, PORT, attempts, err, intended=intended
            )
        return await l3.record_route_failed(
            s,
            RES,
            SW,
            FAILED_ROUTES if intended == "ACTIVE" else None,
            attempts,
            err,
            intended=intended,
        )

    if db is not None:
        return await _run(db)
    async with TestSessionLocal() as s:
        return await _run(s)


@pytest.mark.parametrize("layer", ["l1", "l2"])
@_layouts(ACTIVE_AND_FAILED, TWO_FAILED)
async def test_a_release_failure_by_key_is_written_on_the_first_row_in_the_key_order(layer, layout):
    led = _Ledger(layer)
    await led.seed(layout)
    before = await led.foreign_snapshot()
    meant_attempts = (await led.row("meant"))[2]
    other = await led.row("other")
    row = await _fail_by_key(led, "RELEASED")
    assert row.id == led.ids["meant"]
    assert (await led.row("meant"))[:4] == (
        "FAILED",
        "RELEASED",
        meant_attempts + 3,
        "driver failed",
    )
    assert await led.row("other") == other
    assert await led.foreign_snapshot() == before


@pytest.mark.parametrize("layer", ["l1", "l2"])
@_layouts(ACTIVE_AND_FAILED)
async def test_a_build_failure_by_key_changes_neither_row_of_a_key_with_an_active_row(
    layer, layout
):
    """The ACTIVE row is the one taken, and a build failure never changes an ACTIVE row
    (WIRE-LEDGER-7), so the FAILED row beside it is not written either."""
    led = _Ledger(layer)
    await led.seed(layout)
    before = await led.foreign_snapshot()
    rows = {name: await led.row(name) for name in ("meant", "other")}
    row = await _fail_by_key(led, "ACTIVE")
    assert row.id == led.ids["meant"]
    assert {name: await led.row(name) for name in ("meant", "other")} == rows
    assert await led.foreign_snapshot() == before


async def _build_success(led, s):
    if led.layer == "l1":
        return await l1.record_l1_connect(s, RES, SW, CA, CB)
    if led.layer == "l2":
        return await l2.record_l2_membership_active(s, RES, led.va, SW, PORT)
    return await l3.record_route_active(s, RES, SW, WIN_ROUTES)


@pytest.mark.parametrize("layer", ["l1", "l2"])
@_layouts(TWO_FAILED)
async def test_a_build_over_two_failed_rows_flips_the_oldest_active(layer, layout):
    led = _Ledger(layer)
    await led.seed(layout)
    before = await led.foreign_snapshot()
    other = await led.row("other")
    async with TestSessionLocal() as s:
        row = await _build_success(led, s)
    assert row.id == led.ids["meant"]
    assert (await led.row("meant"))[:2] == ("ACTIVE", "ACTIVE")
    assert await led.row("other") == other
    assert await led.foreign_snapshot() == before


@_layouts(TWO_FAILED)
async def test_an_l1_connect_on_a_frozen_reservation_parks_the_oldest_of_two_failed_rows(layout):
    led = _Ledger("l1")
    await led.seed(layout)
    before = await led.foreign_snapshot()
    other = await led.row("other")
    async with TestSessionLocal() as s:
        await freeze_reservation_wiring(s, RES)
    async with TestSessionLocal() as s:
        row = await l1.record_l1_connect(s, RES, SW, CA, CB)
    assert row.id == led.ids["meant"]
    assert (await led.row("meant"))[:4] == (
        "FAILED",
        "RELEASED",
        1,
        l1.FROZEN_BUILD_PENDING_RELEASE,
    )
    assert await led.row("other") == other
    assert await led.foreign_snapshot() == before


@_layouts(ACTIVE_AND_FAILED, TWO_FAILED)
async def test_an_l2_release_by_key_releases_the_first_row_in_the_key_order(layout):
    led = _Ledger("l2")
    await led.seed(layout)
    before = await led.foreign_snapshot()
    other = await led.row("other")
    async with TestSessionLocal() as s:
        row = await l2.release_l2_membership(s, RES, SW, PORT, expected_vlan_assignment_id=led.va)
    assert row is not None and row.id == led.ids["meant"]
    assert (await led.row("meant"))[:2] == ("RELEASED", "RELEASED")
    assert await led.row("other") == other
    assert await led.foreign_snapshot() == before


@_layouts(ACTIVE_AND_FAILED, TWO_FAILED)
async def test_an_l1_release_by_key_releases_the_first_row_in_the_key_order(layout):
    """release_l1_connection on a key holding an ACTIVE row and a FAILED twin, or two
    FAILED rows, releases the first row in the key order and leaves the other as it is.
    Before, it read the key's one live row and raised MultipleResultsFound, which stopped
    the terminal teardown before L2 and L3."""
    led = _Ledger("l1")
    await led.seed(layout)
    before = await led.foreign_snapshot()
    other = await led.row("other")
    async with TestSessionLocal() as s:
        row = await l1.release_l1_connection(s, RES, SW, CB, CA)
    assert row is not None and row.id == led.ids["meant"]
    assert (await led.row("meant"))[:2] == ("RELEASED", "RELEASED")
    assert await led.row("other") == other
    assert [r.id for r in await led.live_rows_of_key()] == [led.ids["other"]]
    assert await led.foreign_snapshot() == before


FROZEN_LANDED = {
    # The ACTIVE row and a row parked for an add that landed on its number: the frozen
    # join's FAILED flip refuses the parked row, and the re-read takes the ACTIVE one.
    **ACTIVE_AND_FAILED,
    # Two rows parked so: the flip refuses the first FAILED row, and the re-read takes
    # the same, the oldest.
    **TWO_FAILED,
}


@_layouts(FROZEN_LANDED)
async def test_a_frozen_l2_join_that_cannot_park_re_reads_the_first_row_in_the_key_order(
    layout, caplog
):
    """record_l2_membership_active on a frozen reservation, whose one-UPDATE park of the
    key's FAILED row matches nothing (that row is parked for an add that landed on its
    number), re-reads the key's live row and leaves it as it is: that re-read takes the
    first row in the key order, and its action names that row's state. Since #2132 a
    row on another allocation that owes a removal is never the frozen park's row, so
    the park and its re-read meet such rows only on the join's allocation: a layout of
    FAILED rows takes the join on the key's own allocation. A layout with an ACTIVE row
    would answer that join from the existing-ACTIVE short-circuit, so there the join
    lands on another allocation, as it did before #2132, and now parks a row of its own
    there with no line logged, leaving both rows of the key as they were."""
    led = _Ledger("l2")
    parked = [name for name, status, _at, _id in layout if status == "FAILED"]
    await led.seed(
        layout,
        intended=dict.fromkeys(parked, "RELEASED"),
        last_error=dict.fromkeys(parked, l2.FROZEN_JOIN_PENDING_REMOVAL),
    )
    before = await led.foreign_snapshot()
    rows = {name: await led.row(name) for name in ("meant", "other")}
    active = _meant_status(layout) == "ACTIVE"
    join_va = await _allocation(RES, 300) if active else led.va
    async with TestSessionLocal() as s:
        await freeze_reservation_wiring(s, RES)
    caplog.set_level("WARNING", logger=l2.logger.name)
    async with TestSessionLocal() as s:
        row = await l2.record_l2_membership_active(s, RES, join_va, SW, PORT)
    actions = [r.action for r in caplog.records if hasattr(r, "action")]
    if active:
        assert row.id not in led.ids.values()
        assert (row.status, row.intended, row.vlan_assignment_id, row.last_error) == (
            "FAILED",
            "RELEASED",
            join_va,
            l2.FROZEN_JOIN_PENDING_REMOVAL,
        )
        assert actions == []
    else:
        assert row.id == led.ids["meant"]
        assert actions == ["l2_frozen_join_left_owed_row"]
    assert {name: await led.row(name) for name in ("meant", "other")} == rows
    assert await led.foreign_snapshot() == before


# --- issue #2008: a key-based write lands only on the row as it was read --------------


class _AfterLockedRead:
    """Wrap a session's `execute`: right after the first SELECT of `model`'s table taken
    FOR UPDATE, run `other` (another writer, in its own session) to completion."""

    def __init__(self, session, model, other):
        self.session, self.model, self.other = session, model, other
        self.real = session.execute
        self.fired = False
        self.locked_reads = 0

    async def __call__(self, statement, *args, **kwargs):
        result = await self.real(statement, *args, **kwargs)
        reads_model = getattr(statement, "is_select", False) and any(
            getattr(f, "name", None) == self.model.__tablename__
            for f in statement.get_final_froms()
        )
        if reads_model and getattr(statement, "_for_update_arg", None) is not None:
            self.locked_reads += 1
            if not self.fired:
                self.fired = True
                await self.other()
        return result


async def _release(led, s):
    if led.layer == "l1":
        return await l1.release_l1_connection(s, RES, SW, CA, CB)
    if led.layer == "l2":
        return await l2.release_l2_membership(s, RES, SW, PORT)
    return await l3.release_route_membership(s, RES, SW)


async def _run_with_other(led, writer, other):
    async def _other():
        async with TestSessionLocal() as s2:
            await other(led, s2)

    async with TestSessionLocal() as s:
        hook = _AfterLockedRead(s, led.model, _other)
        with patch.object(s, "execute", new=hook):
            row = await writer(s)
    assert hook.fired, "the writer never read its row FOR UPDATE"
    return row


def _stale_writer_message(led, direction, status_read):
    """The fixed text each layer logs for a key-based failure write whose row moved
    after its read (the row-id path's wording)."""
    row_id = led.ids["meant"]
    if led.layer == "l1":
        where = f"switch {SW} pair ({CA}, {CB})"
    elif led.layer == "l2":
        where = f"switch {SW} port {PORT}"
    else:
        where = f"switch {SW}"
    return (
        f"Ignoring stale {led.layer.upper()} {direction} failure for {where}, reservation "
        f"{RES}: row {row_id} is no longer {status_read} (a concurrent writer won)"
    )


def _stale_writer_records(led, caplog):
    logger_name = {"l1": l1.logger.name, "l2": l2.logger.name, "l3": l3.logger.name}[led.layer]
    return [
        (r.levelname, r.getMessage())
        for r in caplog.records
        if r.name == logger_name and r.getMessage().startswith("Ignoring stale")
    ]


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_a_build_failure_by_key_whose_row_is_flipped_active_after_its_read_leaves_it_active(
    layer, caplog
):
    """The key's FAILED build row is read; another writer (a retry's successful build)
    flips it ACTIVE before the failure is written: the failure writes nothing, the row
    stays ACTIVE with the winner's values (L3: the winner's routes), and the failure's
    attempts and reason are not added (L3: the failed pass's routes are recorded on no
    row, one of the two windows #1481 tracks, WIRE-CLAIM-1). The stale writer is
    logged once at WARNING, and the row answered is the row as it stands. Before #2008
    the write matched the id only and put the failure's reason, attempts, and routes on
    the ACTIVE row."""
    led = _Ledger(layer)
    await led.seed([("meant", "FAILED", T0, LOW_ID)])
    before = await led.foreign_snapshot()
    caplog.set_level("WARNING")
    row = await _run_with_other(led, lambda s: _fail_by_key(led, "ACTIVE", db=s), _build_success)
    assert row is not None and row.id == led.ids["meant"]
    expected = ("ACTIVE", "ACTIVE", 1, None) + ((WIN_ROUTES,) if layer == "l3" else ())
    assert await led.row("meant") == expected
    assert (row.status, row.intended, row.attempts, row.last_error) == expected[:4]
    assert _stale_writer_records(led, caplog) == [
        ("WARNING", _stale_writer_message(led, "build", "FAILED"))
    ]
    assert [r.id for r in await led.live_rows_of_key()] == [led.ids["meant"]]
    assert await led.foreign_snapshot() == before


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_a_release_failure_by_key_whose_row_is_released_after_its_read_writes_nothing(
    layer, caplog
):
    """The key's ACTIVE row is read for a failed removal; another writer (a successful
    removal) releases it before the failure is written: the row stays RELEASED and no
    live row is written for the key. The stale writer is logged once at WARNING, and the
    row answered is the row as it stands. Before #2008 the released row was written back
    FAILED intended RELEASED."""
    led = _Ledger(layer)
    await led.seed([("meant", "ACTIVE", T0, LOW_ID)])
    before = await led.foreign_snapshot()
    caplog.set_level("WARNING")
    row = await _run_with_other(led, lambda s: _fail_by_key(led, "RELEASED", db=s), _release)
    assert row is not None and row.id == led.ids["meant"]
    assert (await led.row("meant"))[:4] == ("RELEASED", "RELEASED", 0, None)
    assert (row.status, row.intended, row.attempts, row.last_error) == (
        "RELEASED",
        "RELEASED",
        0,
        None,
    )
    assert _stale_writer_records(led, caplog) == [
        ("WARNING", _stale_writer_message(led, "release", "ACTIVE"))
    ]
    assert await led.live_rows_of_key() == []
    assert await led.foreign_snapshot() == before


async def _frozen_build(led, s):
    return await _build_success(led, s)


WRITERS = {
    # (layer, the rows seeded, whether the reservation is frozen, the writer)
    "l3-failure-by-key": (
        "l3",
        "FAILED",
        False,
        lambda led, s: _fail_by_key(led, "RELEASED", db=s),
    ),
    "l3-frozen-park": ("l3", "FAILED", True, _frozen_build),
    "l3-release-by-key": ("l3", "ACTIVE", False, _release),
    "l1-failure-by-key": (
        "l1",
        "FAILED",
        False,
        lambda led, s: _fail_by_key(led, "RELEASED", db=s),
    ),
    "l1-frozen-park": ("l1", "FAILED", True, _frozen_build),
    "l1-release-by-key": ("l1", "ACTIVE", False, _release),
    "l2-failure-by-key": (
        "l2",
        "FAILED",
        False,
        lambda led, s: _fail_by_key(led, "RELEASED", db=s),
    ),
    "l2-release-by-key": ("l2", "ACTIVE", False, _release),
}


@pytest.mark.parametrize(("layer", "status", "frozen", "writer"), WRITERS.values(), ids=WRITERS)
async def test_every_key_based_writer_reads_the_row_it_writes_for_update(
    layer, status, frozen, writer
):
    """Each key-based writer takes its row with exactly one SELECT ... FOR UPDATE of its
    ledger, and writes that row (the lock is what holds the row as read on PostgreSQL,
    where the live suite shows another writer waiting on it)."""
    led = _Ledger(layer)
    await led.seed([("meant", status, T0, LOW_ID)])
    before = await led.foreign_snapshot()
    if frozen:
        async with TestSessionLocal() as s:
            await freeze_reservation_wiring(s, RES)

    async def _nothing():
        return None

    async with TestSessionLocal() as s:
        hook = _AfterLockedRead(s, led.model, _nothing)
        with patch.object(s, "execute", new=hook):
            row = await writer(led, s)
    assert hook.locked_reads == 1
    assert row is not None and row.id == led.ids["meant"]
    assert (await led.row("meant"))[0] in ("FAILED", "RELEASED")
    assert await led.foreign_snapshot() == before
