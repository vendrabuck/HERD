"""Consumer tests for reservation.wiring_changed (ADR 0007, issue #345 P3b phase 3).

Drives handle_wiring_changed / handle_reservation_event through the same in-memory
SQLite + mocked-sandbox pattern the phase-1 L1 tests use, and asserts the ordering
decision (Decision 4), release-before-build apply (Decision 4/6), verbatim-hop and
unresolvable handling (Decision 5), the frozen no-op (Decision 7), and the
upstream-vs-driver error split (Decision 7).
"""

import logging
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.execution_run import ExecutionRun
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.services.driver_loader import DriverPackageError
from app.services.nats_consumer import (
    WIRING_NOT_SIMPLE_CHAIN_REASON,
    WIRING_UNRESOLVABLE_REASON,
    handle_reservation_event,
)
from app.services.wiring.upstream import TransientUpstreamError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._driver_audit import (
    DRIVER_RAISED_ERROR,
    NIL_USER,
    SECRET_VALUE,
    TEMPLATE_WITH_SECRET,
    FirstAttemptFails,
    SandboxRecorder,
    assert_runs_audit_calls,
    assert_sandbox_call,
    assert_text_stored_nowhere,
    failed_attempt_lines,
    no_retry_backoff,
    read_runs,
    run_input_params,
)
from tests._upstream_stub import StubUpstreamReader, always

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


def _db_session_factory():
    class _Ctx:
        async def __aenter__(self):
            self._session = TestSessionLocal()
            return self._session

        async def __aexit__(self, *args):
            await self._session.close()

    def _get():
        return _Ctx()

    return _get


SWITCH_ID = str(uuid.uuid4())
SWITCH2_ID = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
DUT1 = str(uuid.uuid4())
DUT2 = str(uuid.uuid4())
DUT3 = str(uuid.uuid4())
DUT4 = str(uuid.uuid4())
GONE_ID = str(uuid.uuid4())


def _switch_data(switch_id: str, name: str) -> dict:
    return {
        "id": switch_id,
        "name": name,
        "template_id": "tmpl-1",
        "driver_id": DRIVER_ID,
        "driver_sha256": "sha256abc",
        "driver_filename": "driver.zip",
        "connection_type": "Layer 1 Switch",
        "field_data": {"ip": "10.0.0.1"},
    }


SWITCH_DATA = _switch_data(SWITCH_ID, "L1-Switch")
SWITCH2_DATA = _switch_data(SWITCH2_ID, "L1-Switch-2")
DUT_DATA = {"id": DUT1, "name": "server", "connection_type": "Server", "field_data": {}}
TEMPLATE_DATA = {
    "id": "tmpl-1",
    "name": "L1 Template",
    "sections": [{"name": "Net", "fields": [{"key": "ip", "type": "string"}]}],
}
SUCCESS_RESULT = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 5}


def _wire(device_a, port_a, device_b, port_b, phys=None, edge_key=None):
    return {
        "device_a_id": device_a,
        "port_a": port_a,
        "device_b_id": device_b,
        "port_b": port_b,
        "layer": "L1",
        "physical_connection_id": phys,
        "edge_key": edge_key,
    }


# A cross-connect between DUT1 and DUT2 through the switch is two recorded hops whose
# switch-side ports 0/0/1 and 0/0/2 form the pair.
PAIR_12 = [
    _wire(DUT1, "eth0", SWITCH_ID, "0/0/1", str(uuid.uuid4())),
    _wire(SWITCH_ID, "0/0/2", DUT2, "eth0", str(uuid.uuid4())),
]
# A second cross-connect (DUT1 to DUT3) on switch ports 0/0/1 and 0/0/3.
PAIR_13 = [
    _wire(DUT1, "eth1", SWITCH_ID, "0/0/1", str(uuid.uuid4())),
    _wire(SWITCH_ID, "0/0/3", DUT3, "eth0", str(uuid.uuid4())),
]
# A distinct cross-connect on ports 0/0/3 and 0/0/4 of the SAME switch: combined with
# PAIR_12 this is two edges through one switch. Ambiguous when the hops carry NO
# edge_key (legacy rows); exactly pairable when each hop carries its edge_key.
PAIR_34 = [
    _wire(DUT3, "eth0", SWITCH_ID, "0/0/3", str(uuid.uuid4())),
    _wire(SWITCH_ID, "0/0/4", DUT2, "eth1", str(uuid.uuid4())),
]
# The same two same-switch cross-connects, each hop tagged with its canvas edge_key
# (issue #345, PR #367). Grouping by edge_key makes the pairing exact regardless of
# wire order, even though both edges traverse SWITCH.
PAIR_12_E1 = [
    _wire(DUT1, "eth0", SWITCH_ID, "0/0/1", str(uuid.uuid4()), edge_key="edge-1"),
    _wire(SWITCH_ID, "0/0/2", DUT2, "eth0", str(uuid.uuid4()), edge_key="edge-1"),
]
PAIR_34_E2 = [
    _wire(DUT3, "eth0", SWITCH_ID, "0/0/3", str(uuid.uuid4()), edge_key="edge-2"),
    _wire(SWITCH_ID, "0/0/4", DUT4, "eth0", str(uuid.uuid4()), edge_key="edge-2"),
]
# A cross-connect on a SECOND switch (SWITCH2): a separate component from PAIR_12, so
# both are recoverable when applied together.
PAIR_SW2 = [
    _wire(DUT3, "eth0", SWITCH2_ID, "1/0/1", str(uuid.uuid4())),
    _wire(SWITCH2_ID, "1/0/2", DUT4, "eth0", str(uuid.uuid4())),
]
# A multi-switch chain DUT1 - SWITCH - SWITCH2 - DUT2: three hops that must yield one
# cross-connect per switch, (0/0/1, 0/0/2) and (1/0/1, 1/0/2), from any wire order.
CHAIN_SW1_SW2 = [
    _wire(DUT1, "eth0", SWITCH_ID, "0/0/1", str(uuid.uuid4())),
    _wire(SWITCH_ID, "0/0/2", SWITCH2_ID, "1/0/1", str(uuid.uuid4())),
    _wire(SWITCH2_ID, "1/0/2", DUT2, "eth0", str(uuid.uuid4())),
]
# A degree-3 branch at one switch (a Y): not a simple chain.
Y_BRANCH = [
    _wire(DUT1, "eth0", SWITCH_ID, "0/0/1", str(uuid.uuid4())),
    _wire(SWITCH_ID, "0/0/2", DUT2, "eth0", str(uuid.uuid4())),
    _wire(SWITCH_ID, "0/0/3", DUT3, "eth0", str(uuid.uuid4())),
]


def _device_lookup(**overrides):
    table = {
        SWITCH_ID: SWITCH_DATA,
        SWITCH2_ID: SWITCH2_DATA,
        DUT1: DUT_DATA,
        DUT2: DUT_DATA,
        DUT3: DUT_DATA,
        DUT4: DUT_DATA,
    }
    table.update(overrides)

    async def _fetch(device_id, client=None):
        return table.get(str(device_id))

    return _fetch


def _sandbox_recorder(fail_pairs=None, fail_actions=None):
    """Return (execute_fn, calls). calls records (action, port_a, port_b) in order.

    fail_pairs: set of frozenset({port_a, port_b}) whose port op fails.
    fail_actions: set of actions ("login"/"connect_ports"/...) that fail wholesale.
    """
    fail_pairs = fail_pairs or set()
    fail_actions = fail_actions or set()
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        pa, pb = mk.get("port_a"), mk.get("port_b")
        calls.append((action, pa, pb))
        if action in fail_actions:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        if pa is not None and frozenset({pa, pb}) in fail_pairs:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        return SUCCESS_RESULT

    return execute_fn, calls


def _patches(execute_fn):
    return [
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ]


def _reader(device_fetch, fork_wires=None, fork_raises=None, template=TEMPLATE_DATA):
    return StubUpstreamReader(
        devices=device_fetch,
        templates=always(template),
        fork_intents=fork_raises if fork_raises is not None else always(fork_wires or []),
    )


async def _seed_state(last_applied=None, frozen=False):
    async with TestSessionLocal() as s:
        s.add(
            ReservationWiringState(
                reservation_id=uuid.UUID(RES_ID),
                last_applied_fork_version=last_applied,
                frozen=frozen,
            )
        )
        await s.commit()


async def _seed_active(port_a, port_b):
    async with TestSessionLocal() as s:
        s.add(
            L1ConnectionAssignment(
                reservation_id=uuid.UUID(RES_ID),
                switch_device_id=uuid.UUID(SWITCH_ID),
                port_a=port_a,
                port_b=port_b,
                status="ACTIVE",
            )
        )
        await s.commit()


async def _assignments(status=None):
    async with TestSessionLocal() as s:
        rows = list((await s.execute(select(L1ConnectionAssignment))).scalars().all())
    return [r for r in rows if status is None or r.status == status]


async def _last_applied():
    async with TestSessionLocal() as s:
        row = (
            await s.execute(
                select(ReservationWiringState).where(
                    ReservationWiringState.reservation_id == uuid.UUID(RES_ID)
                )
            )
        ).scalar_one_or_none()
    return row.last_applied_fork_version if row else None


def _event(fork_version, released, built):
    return {
        "event": "reservation.wiring_changed",
        "reservation_id": RES_ID,
        "fork_version": fork_version,
        "released": released,
        "built": built,
    }


async def _run(
    event, execute_fn, device_fetch=None, fork_wires=None, fork_raises=None, template=TEMPLATE_DATA
):
    """Without ``fork_wires`` the fork holds exactly what the event says a save built."""
    device_fetch = device_fetch or _device_lookup()
    if fork_wires is None:
        fork_wires = event.get("built")
    reader = _reader(
        device_fetch, fork_wires=fork_wires, fork_raises=fork_raises, template=template
    )
    ps = _patches(execute_fn)
    for p in ps:
        p.start()
    try:
        await handle_reservation_event(event, _db_session_factory(), reader=reader)
    finally:
        for p in reversed(ps):
            p.stop()


# --- Ordering (Decision 4) ---------------------------------------------------


@pytest.mark.asyncio
async def test_the_next_version_builds_the_forks_pair():
    """version == last_applied + 1 builds the pair the fork holds."""
    await _seed_state(last_applied=0)
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(1, released=[], built=PAIR_12), execute_fn)

    active = await _assignments("ACTIVE")
    assert len(active) == 1
    assert (active[0].port_a, active[0].port_b) == ("0/0/1", "0/0/2")
    assert ("connect_ports", "0/0/1", "0/0/2") in calls
    assert await _last_applied() == 1


@pytest.mark.asyncio
async def test_stale_version_is_noop():
    """version <= last_applied is a stale/duplicate delivery: no driver call, no change.

    Cabling's intended set holds PAIR_12, so the reconcile would connect it; only the
    stale guard keeps the driver silent. The last_applied check alone proves nothing
    (stamp_last_applied never lowers the marker)."""
    await _seed_state(last_applied=5)
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(3, released=[], built=PAIR_12), execute_fn, fork_wires=PAIR_12)

    assert calls == []
    assert await _assignments() == []
    assert await _last_applied() == 5


@pytest.mark.asyncio
async def test_replay_after_success_is_noop():
    """Redelivering the same version after a successful apply does not re-drive."""
    await _seed_state(last_applied=0)
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(1, released=[], built=PAIR_12), execute_fn)
    first = len(calls)
    assert first > 0
    # Replay the identical event.
    await _run(_event(1, released=[], built=PAIR_12), execute_fn)
    assert len(calls) == first  # stale skip: no second driver call
    assert len(await _assignments("ACTIVE")) == 1


@pytest.mark.asyncio
async def test_gap_triggers_full_reconcile():
    """version > last_applied + 1 fetches the full intended set and converges."""
    await _seed_state(last_applied=0)
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(5, released=[], built=[]), execute_fn, fork_wires=PAIR_12)

    active = await _assignments("ACTIVE")
    assert len(active) == 1
    assert (active[0].port_a, active[0].port_b) == ("0/0/1", "0/0/2")
    assert ("connect_ports", "0/0/1", "0/0/2") in calls
    assert await _last_applied() == 5


@pytest.mark.asyncio
async def test_gap_full_reconcile_releases_active_row_no_longer_desired():
    """A gap's full-reconcile diffs the CURRENT ACTIVE set against the freshly
    fetched desired set: a pre-existing ACTIVE pair no longer in the fork's intended
    wiring is released, and a pinned non-retryable FAILED row is excluded from the
    stale-build widening (its recovery is a re-save, never a release here)."""
    await _seed_state(last_applied=0)
    await _seed_active("0/0/8", "0/0/9")
    await _seed_failed(
        "0/0/20",
        "0/0/21",
        intended="ACTIVE",
        attempts=0,
        last_error=f"{WIRING_UNRESOLVABLE_REASON}: switch {SWITCH_ID} not found",
    )
    # A release-direction FAILED row: excluded from the stale-build widening by the
    # intended-ACTIVE-only filter (only a build-direction failure needs settling
    # here), separately from the pinned-reason exclusion above.
    await _seed_failed("0/0/30", "0/0/31", intended="RELEASED", attempts=1, last_error="boom")
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(5, released=[], built=[]), execute_fn, fork_wires=PAIR_12)

    assert ("disconnect_ports", "0/0/8", "0/0/9") in calls, (
        "the stranded ACTIVE pair no longer desired must be released"
    )
    assert ("connect_ports", "0/0/1", "0/0/2") in calls
    released = await _assignments("RELEASED")
    assert [(r.port_a, r.port_b) for r in released] == [("0/0/8", "0/0/9")]

    # Both FAILED rows are excluded from the stale-build widening (each for a
    # different reason: the pinned reason on one, the RELEASED intended on the
    # other) and stay untouched, with no driver call for either.
    failed = await _assignments("FAILED")
    assert {(r.port_a, r.port_b, r.intended) for r in failed} == {
        ("0/0/20", "0/0/21", "ACTIVE"),
        ("0/0/30", "0/0/31", "RELEASED"),
    }
    assert not any(pa in ("0/0/20", "0/0/21", "0/0/30", "0/0/31") for _a, pa, _pb in calls)
    assert await _last_applied() == 5


@pytest.mark.asyncio
async def test_missing_state_is_gap_then_stamped():
    """No wiring_state row: full-reconcile (gap by definition), then stamp the version."""
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(3, released=[], built=PAIR_12), execute_fn, fork_wires=PAIR_12)

    assert len(await _assignments("ACTIVE")) == 1
    assert ("connect_ports", "0/0/1", "0/0/2") in calls
    assert await _last_applied() == 3


@pytest.mark.asyncio
async def test_heal_at_last_applied_plus_one_takes_full_reconcile():
    """REQUIRED (ADR 0007 Decision 2): a delta-less heal at exactly last_applied + 1
    applies the missed save: the intended set has a pair not yet ACTIVE."""
    await _seed_state(last_applied=0)
    execute_fn, calls = _sandbox_recorder()
    # released/built absent (None) is the heal marker; version 1 == last_applied + 1.
    await _run(_event(1, released=None, built=None), execute_fn, fork_wires=PAIR_12)

    active = await _assignments("ACTIVE")
    assert len(active) == 1, "heal must full-reconcile and build the missed pair"
    assert (active[0].port_a, active[0].port_b) == ("0/0/1", "0/0/2")
    assert ("connect_ports", "0/0/1", "0/0/2") in calls
    assert await _last_applied() == 1


# --- Frozen guard (Decision 7) ----------------------------------------------


@pytest.mark.asyncio
async def test_frozen_reservation_is_noop_zero_driver_calls():
    """A wiring_changed for a frozen reservation acks with zero driver calls."""
    await _seed_state(last_applied=0, frozen=True)
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(9, released=[], built=PAIR_12), execute_fn, fork_wires=PAIR_12)

    assert calls == []
    assert await _assignments() == []
    # Frozen no-op does not advance the marker.
    assert await _last_applied() == 0


@pytest.mark.asyncio
async def test_missing_reservation_id_warns_and_returns_without_raising(caplog):
    """A wiring_changed event with no reservation_id is a guarded no-op (issue #448
    item 2): it warns and returns cleanly before any DB read or driver call, so the
    NATS loop acks it rather than routing it through the exception/NAK/DLQ path."""
    execute_fn, calls = _sandbox_recorder()
    event = {
        "event": "reservation.wiring_changed",
        "reservation_id": None,
        "fork_version": 1,
        "released": [],
        "built": PAIR_12,
    }
    with caplog.at_level("WARNING"):
        await _run(event, execute_fn)

    assert calls == []
    assert await _assignments() == []
    assert any(
        "wiring_changed event missing reservation_id or fork_version" in rec.message
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_missing_fork_version_warns_and_returns_without_raising(caplog):
    """Same guard, the fork_version-missing half: also a warn-and-return no-op."""
    execute_fn, calls = _sandbox_recorder()
    event = {
        "event": "reservation.wiring_changed",
        "reservation_id": RES_ID,
        "fork_version": None,
        "released": [],
        "built": PAIR_12,
    }
    with caplog.at_level("WARNING"):
        await _run(event, execute_fn)

    assert calls == []
    assert await _assignments() == []
    assert any(
        "wiring_changed event missing reservation_id or fork_version" in rec.message
        for rec in caplog.records
    )


# --- Release-before-build (Decision 4/6) ------------------------------------


@pytest.mark.asyncio
async def test_move_a_wire_releases_before_builds():
    """A moved cable (0/0/1-0/0/2 to 0/0/1-0/0/3) disconnects the old pair before it
    connects the new one, so the shared port 0/0/1 is freed before the re-claim."""
    await _seed_state(last_applied=0)
    await _seed_active("0/0/1", "0/0/2")
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(1, released=PAIR_12, built=PAIR_13), execute_fn)

    port_calls = [c for c in calls if c[0] in ("connect_ports", "disconnect_ports")]
    dis_idx = next(i for i, c in enumerate(port_calls) if c[0] == "disconnect_ports")
    con_idx = next(i for i, c in enumerate(port_calls) if c[0] == "connect_ports")
    assert dis_idx < con_idx, "release must precede build"

    active = await _assignments("ACTIVE")
    released = await _assignments("RELEASED")
    assert len(active) == 1 and (active[0].port_a, active[0].port_b) == ("0/0/1", "0/0/3")
    assert len(released) == 1 and (released[0].port_a, released[0].port_b) == ("0/0/1", "0/0/2")
    assert await _last_applied() == 1


@pytest.mark.asyncio
async def test_release_of_absent_pair_is_noop():
    """A dropped pair with no ACTIVE row is an idempotent no-op: no disconnect call."""
    await _seed_state(last_applied=0)
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(1, released=PAIR_12, built=[]), execute_fn)

    assert [c for c in calls if c[0] == "disconnect_ports"] == []
    assert await _assignments() == []
    assert await _last_applied() == 1


# --- The fork's lines decide, never the event's delta (issue #2283) ----------
#
# A line is stored one row per cable, and a save sends only the rows it added and
# dropped. Each case: the pairs the ledger holds connected, the wires the fork holds after
# the step (as cabling answers them, each row under its line's present key), the delta the
# step's event carries, and the port calls the switch must get for it, in order.


def _line_wires(key, *ends):
    """The two hops of a line through SWITCH: ends are (device, its port, switch port)."""
    (dev_a, port_a, sw_a), (dev_b, port_b, sw_b) = ends
    return [
        _wire(dev_a, port_a, SWITCH_ID, sw_a, edge_key=key),
        _wire(SWITCH_ID, sw_b, dev_b, port_b, edge_key=key),
    ]


END_A, END_B, END_C = (DUT1, "eth0", "p1"), (DUT2, "eth0", "p2"), (DUT3, "eth0", "p3")
END_A2, END_B2 = (DUT1, "eth1", "p5"), (DUT2, "eth1", "p6")
A_TO_B, A_TO_C = _line_wires("e1", END_A, END_B), _line_wires("e2", END_A, END_C)
REDRAWN = _line_wires("e1x", END_A, END_B)
MOVED_AND_REPLACED = [*_line_wires("e1", END_A2, END_B2), *_line_wires("e2", END_A, END_B)]
CONNECTED, DISCONNECTED = "connect_ports", "disconnect_ports"

LINE_STEPS = {
    "a save of an unchanged line": ([("p1", "p2")], A_TO_B, ([], []), []),
    "a save of a line drawn again": ([("p1", "p2")], REDRAWN, ([], []), []),
    "a save that moves one end of a line": (
        [("p1", "p2")],
        A_TO_C,
        ([A_TO_B[1]], [A_TO_C[1]]),
        [(DISCONNECTED, "p1", "p2"), (CONNECTED, "p1", "p3")],
    ),
    "a save that moves a line and draws another on its old ports": (
        [("p1", "p2")],
        MOVED_AND_REPLACED,
        ([], MOVED_AND_REPLACED[:2]),
        [(CONNECTED, "p5", "p6")],
    ),
    "a save that adds a line": (
        [("p1", "p2")],
        [*A_TO_B, *_line_wires("e9", END_A2, END_B2)],
        ([], _line_wires("e9", END_A2, END_B2)),
        [(CONNECTED, "p5", "p6")],
    ),
    "a device of a line taken off": (
        [("p1", "p2")],
        [],
        (REDRAWN, []),
        [(DISCONNECTED, "p1", "p2")],
    ),
    "a device of a line taken off, one row reported": (
        [("p1", "p2")],
        [],
        ([A_TO_B[1]], []),
        [(DISCONNECTED, "p1", "p2")],
    ),
    "a version with no cable in it, after a move the switch never got": (
        [("p1", "p2")],
        A_TO_C,
        ([], []),
        [(DISCONNECTED, "p1", "p2"), (CONNECTED, "p1", "p3")],
    ),
    "a save after moves that left two pairs connected": (
        [("p1", "p2"), ("p4", "p3")],
        A_TO_C,
        ([], []),
        [(DISCONNECTED, "p1", "p2"), (DISCONNECTED, "p3", "p4"), (CONNECTED, "p1", "p3")],
    ),
    "a cable the fork stored twice": (
        [("p1", "p2")],
        [*A_TO_B, _wire(SWITCH_ID, "p1", DUT1, "eth0", edge_key="e1")],
        ([], []),
        [],
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("step", LINE_STEPS)
async def test_each_step_of_a_line_asks_the_switch_for_exactly_its_pairs(step):
    connected, fork_wires, (released, built), port_calls = LINE_STEPS[step]
    await _seed_state(last_applied=3)
    for pair in connected:
        await _seed_active(*sorted(pair))
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(4, released=released, built=built), execute_fn, fork_wires=fork_wires)

    asked = [c for c in calls if c[0] in (CONNECTED, DISCONNECTED)]
    removals = [c for c in asked if c[0] == DISCONNECTED]
    assert asked[: len(removals)] == removals, "every removal precedes every build"
    assert sorted(asked) == sorted(port_calls)
    # What the ledger, and so the wiring status, then says is connected is what the fork
    # draws.
    want = {pair for pair in map(tuple, map(sorted, connected))}
    want -= {(a, b) for action, a, b in port_calls if action == DISCONNECTED}
    want |= {(a, b) for action, a, b in port_calls if action == CONNECTED}
    assert {(r.port_a, r.port_b) for r in await _assignments("ACTIVE")} == want
    assert await _assignments("FAILED") == []
    assert await _last_applied() == 4


@pytest.mark.asyncio
async def test_wires_that_pair_with_nothing_on_one_switch_are_logged(caplog):
    """Two cables of one switch under two keys, as a fork whose lines cannot be told
    holds them: nothing is connected, and the log says so with the switch and the ports.
    A line that pairs is not logged, nor is one cable alone."""
    await _seed_state(last_applied=0)
    execute_fn, calls = _sandbox_recorder()
    wires = [
        _wire(DUT1, "eth0", SWITCH_ID, "p1", edge_key="e1"),
        _wire(SWITCH_ID, "p3", DUT3, "eth0", edge_key="e2"),
    ]
    with caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"):
        await _run(_event(1, released=[], built=wires), execute_fn)
        await _run(_event(2, released=[], built=A_TO_B), execute_fn)
        await _run(_event(3, released=[], built=[*A_TO_B, wires[1]]), execute_fn)
    (record,) = [
        r for r in caplog.records if getattr(r, "action", "") == "wiring_hops_pair_with_nothing"
    ]
    assert (record.device_id, record.ports) == (SWITCH_ID, ["p1", "p3"])
    assert [c for c in calls if c[0] == CONNECTED] == [(CONNECTED, "p1", "p2")]


# --- Per-connection failure (Decision 6) ------------------------------------


@pytest.mark.asyncio
async def test_per_connection_failure_does_not_abort_siblings():
    """One failing build lands FAILED; the sibling on another switch still builds; the
    version advances. Two switches keep the two cross-connects independently pairable."""
    await _seed_state(last_applied=0)
    # PAIR_12 on SWITCH (fails), PAIR_SW2 on SWITCH2 (succeeds).
    built = PAIR_12 + PAIR_SW2
    execute_fn, _calls = _sandbox_recorder(fail_pairs={frozenset({"0/0/1", "0/0/2"})})
    await _run(_event(1, released=[], built=built), execute_fn)

    active = await _assignments("ACTIVE")
    failed = await _assignments("FAILED")
    assert len(active) == 1 and (active[0].port_a, active[0].port_b) == ("1/0/1", "1/0/2")
    assert len(failed) == 1 and (failed[0].port_a, failed[0].port_b) == ("0/0/1", "0/0/2")
    assert failed[0].attempts >= 1 and failed[0].last_error
    # The version was processed, so the marker advances despite the FAILED row.
    assert await _last_applied() == 1


# --- Chain-walk pairing (order-independent) ---------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [0, 1, 2, 3, 4])
async def test_multi_switch_chain_pairs_both_switches(seed):
    """A multi-switch chain DUT-SW1-SW2-DUT yields one cross-connect per switch,
    correct under any wire order (chain walk is order-independent)."""
    import random

    wires = list(CHAIN_SW1_SW2)
    random.Random(seed).shuffle(wires)

    await _seed_state(last_applied=0)
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(1, released=[], built=wires), execute_fn)

    active = await _assignments("ACTIVE")
    pairs = {(str(r.switch_device_id), r.port_a, r.port_b) for r in active}
    assert pairs == {
        (SWITCH_ID, "0/0/1", "0/0/2"),
        (SWITCH2_ID, "1/0/1", "1/0/2"),
    }, f"chain mispaired under seed {seed}: {pairs}"
    assert await _assignments("FAILED") == []
    assert ("connect_ports", "0/0/1", "0/0/2") in calls
    assert ("connect_ports", "1/0/1", "1/0/2") in calls
    assert await _last_applied() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [0, 1, 2, 3, 4])
async def test_two_edges_one_switch_keyed_pairs_correctly(seed):
    """Two cross-connects on the SAME switch, each hop carrying its canvas edge_key
    (PR #367), pair EXACTLY under any wire order: grouping by edge_key first makes each
    edge's chain unambiguous even though both traverse the one switch."""
    import random

    wires = PAIR_12_E1 + PAIR_34_E2
    random.Random(seed).shuffle(wires)

    await _seed_state(last_applied=0)
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(1, released=[], built=wires), execute_fn)

    active = await _assignments("ACTIVE")
    pairs = {(str(r.switch_device_id), r.port_a, r.port_b) for r in active}
    assert pairs == {
        (SWITCH_ID, "0/0/1", "0/0/2"),
        (SWITCH_ID, "0/0/3", "0/0/4"),
    }, f"edge_key grouping mispaired under seed {seed}: {pairs}"
    assert await _assignments("FAILED") == []
    assert ("connect_ports", "0/0/1", "0/0/2") in calls
    assert ("connect_ports", "0/0/3", "0/0/4") in calls
    assert await _last_applied() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [0, 1, 2, 3, 4])
async def test_two_edges_one_switch_null_edge_key_fails_safe(seed):
    """The legacy posture: the same two same-switch cross-connects with NO edge_key
    (pre-migration rows) are ambiguous once flattened (the pairing lived in the canvas
    edge). Chain walk over the NULL remainder refuses to guess: every hop lands FAILED
    with the pinned reason and no driver port op fires. Positional pairing would
    silently mis-cross-connect the ports here."""
    import random

    wires = PAIR_12 + PAIR_34
    random.Random(seed).shuffle(wires)

    await _seed_state(last_applied=0)
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(1, released=[], built=wires), execute_fn)

    assert await _assignments("ACTIVE") == []
    failed = await _assignments("FAILED")
    assert len(failed) == 4, f"expected all 4 hops FAILED under seed {seed}"
    assert all(r.last_error == WIRING_NOT_SIMPLE_CHAIN_REASON for r in failed)
    # Fail-safe: no physical cross-connect attempted for an unrecoverable pairing.
    assert [c for c in calls if c[0] in ("connect_ports", "disconnect_ports")] == []
    assert await _last_applied() == 1


@pytest.mark.asyncio
async def test_mixed_keyed_and_null_edge_keys():
    """A mixed set: a keyed same-switch edge is paired exactly by its group, and the
    NULL remainder (a lone cross-connect here) pairs via the fallback. Both land ACTIVE."""
    await _seed_state(last_applied=0)
    execute_fn, _calls = _sandbox_recorder()
    # PAIR_12_E1 carries edge-1; PAIR_34 carries no edge_key. Both on SWITCH.
    await _run(_event(1, released=[], built=PAIR_12_E1 + PAIR_34), execute_fn)

    active = await _assignments("ACTIVE")
    pairs = {(str(r.switch_device_id), r.port_a, r.port_b) for r in active}
    assert pairs == {(SWITCH_ID, "0/0/1", "0/0/2"), (SWITCH_ID, "0/0/3", "0/0/4")}
    assert await _assignments("FAILED") == []
    assert await _last_applied() == 1


@pytest.mark.asyncio
async def test_branch_is_not_a_simple_chain_fails_safe():
    """A degree-3 branch at a switch (a Y) is not a simple chain: every hop lands
    FAILED with the pinned reason rather than a guessed pairing."""
    await _seed_state(last_applied=0)
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(1, released=[], built=Y_BRANCH), execute_fn)

    assert await _assignments("ACTIVE") == []
    failed = await _assignments("FAILED")
    assert len(failed) == 3
    assert all(r.last_error == WIRING_NOT_SIMPLE_CHAIN_REASON for r in failed)
    assert [c for c in calls if c[0] in ("connect_ports", "disconnect_ports")] == []
    assert await _last_applied() == 1


@pytest.mark.asyncio
async def test_two_edges_two_switches_both_pair():
    """Two cross-connects on DIFFERENT switches are separate components: both pair and
    build, no ambiguity."""
    await _seed_state(last_applied=0)
    execute_fn, _calls = _sandbox_recorder()
    await _run(_event(1, released=[], built=PAIR_12 + PAIR_SW2), execute_fn)

    active = await _assignments("ACTIVE")
    pairs = {(str(r.switch_device_id), r.port_a, r.port_b) for r in active}
    assert pairs == {(SWITCH_ID, "0/0/1", "0/0/2"), (SWITCH2_ID, "1/0/1", "1/0/2")}
    assert await _assignments("FAILED") == []
    assert await _last_applied() == 1


@pytest.mark.asyncio
async def test_driver_failure_acks_and_does_not_raise():
    """A driver failure lands a FAILED row and returns (acks); it never raises/NAKs."""
    await _seed_state(last_applied=0)
    execute_fn, _calls = _sandbox_recorder(fail_pairs={frozenset({"0/0/1", "0/0/2"})})
    # Should not raise.
    await _run(_event(1, released=[], built=PAIR_12), execute_fn)
    assert len(await _assignments("FAILED")) == 1
    assert await _last_applied() == 1


@pytest.mark.asyncio
async def test_each_failed_l1_attempt_line_names_the_switch_the_call_ran_on(caplog):
    """WIRE-DRIVER-10 through the L1 path: two cross-connects on two switches, every
    driver call failing once and succeeding on its retry. Each failed attempt (login,
    connect_ports, and logout on each switch) logs one `wiring_driver_call_failed`
    line whose device id is the id of the switch the call ran on, and the pass still
    builds both pairs."""
    await _seed_state(last_applied=0)
    inner, _calls = _sandbox_recorder()
    sandbox = FirstAttemptFails(inner)
    with (
        no_retry_backoff(),
        caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"),
    ):
        await _run(_event(1, released=[], built=PAIR_12 + PAIR_SW2), sandbox)

    assert sorted(sandbox.failed) == sorted(
        (action, switch)
        for switch in (SWITCH_ID, SWITCH2_ID)
        for action in ("login", "connect_ports", "logout")
    )
    assert failed_attempt_lines(caplog.records) == [
        (action, switch, 1) for action, switch in sandbox.failed
    ]
    active = await _assignments("ACTIVE")
    assert {(str(r.switch_device_id), r.port_a, r.port_b) for r in active} == {
        (SWITCH_ID, "0/0/1", "0/0/2"),
        (SWITCH2_ID, "1/0/1", "1/0/2"),
    }


@pytest.mark.asyncio
async def test_driver_result_failure_lands_failed_row():
    """A driver that RETURNS success=False without raising (sandbox transport success is
    True, the driver's own payload reports failure) is a per-connection failure on the
    wiring path too: a FAILED row, never a phantom ACTIVE (#345 phase-4 live-gate fix,
    _run_driver_with_retry gates on the driver result payload, not just transport)."""
    await _seed_state(last_applied=0)

    def execute_fn(driver_path, action, context, **kwargs):
        if action == "connect_ports":
            return {
                "success": True,
                "output": {"success": False, "error": "mock injected failure on connect_ports"},
                "error": None,
                "duration_ms": 1,
            }
        return SUCCESS_RESULT

    await _run(_event(1, released=[], built=PAIR_12), execute_fn)
    assert await _assignments("ACTIVE") == []
    failed = await _assignments("FAILED")
    assert len(failed) == 1
    assert failed[0].last_error == "mock injected failure on connect_ports"
    assert await _last_applied() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "last_error"),
    [
        ({"code": 7, "detail": "port down"}, '{"code": 7, "detail": "port down"}'),
        (["a", "\ud800"], '["a", "\\ud800"]'),
        ("port said \ud800 and \x00", "port said \\ud800 and \\u0000"),
        (7, "7"),
    ],
    ids=["dict", "list", "surrogate-and-nul", "number"],
)
async def test_a_driver_error_that_is_not_storable_text_lands_as_text_on_the_failed_row(
    error, last_error
):
    """Issue #1804: the error a driver returned reaches `last_error` as text the column
    stores (`driver_sandbox.storable_driver_value`), so the failure is recorded with the
    driver's own words, never lost to a write the database refuses."""
    await _seed_state(last_applied=0)

    def execute_fn(driver_path, action, context, **kwargs):
        if action == "connect_ports":
            return {
                "success": True,
                "output": {"success": False, "error": error},
                "error": None,
                "duration_ms": 1,
            }
        return SUCCESS_RESULT

    await _run(_event(1, released=[], built=PAIR_12), execute_fn)
    [failed] = await _assignments("FAILED")
    assert failed.last_error == last_error
    assert await _last_applied() == 1


@pytest.mark.asyncio
async def test_release_direction_driver_failure_lands_failed_row_intended_released():
    """Issue #369: a disconnect that fails on an ACTIVE pair lands a FAILED row
    tagged intended RELEASED, not the build-direction default, and is not
    downgraded-refused by the issue #412 guard (which only protects the build
    direction: an ACTIVE row failing to release is not a race, it is the
    expected starting state)."""
    await _seed_state(last_applied=0)
    await _seed_active("0/0/1", "0/0/2")
    execute_fn, _calls = _sandbox_recorder(fail_pairs={frozenset({"0/0/1", "0/0/2"})})

    await _run(_event(1, released=PAIR_12, built=[]), execute_fn)

    assert await _assignments("ACTIVE") == []
    failed = await _assignments("FAILED")
    assert len(failed) == 1
    assert failed[0].intended == "RELEASED"
    assert (failed[0].port_a, failed[0].port_b) == ("0/0/1", "0/0/2")
    # The version still stamps: a per-connection failure never blocks the
    # ordering marker (ADR 0007 Decision 6).
    assert await _last_applied() == 1


@pytest.mark.asyncio
async def test_login_failure_parks_pairs_failed_and_skips_port_ops():
    """A per-switch login failure parks every pair on that switch FAILED, tagged with
    its direction, without any port op or a NAK (Decision 7). Re-expresses the legacy
    device-set pin (test_handle_event_login_failure_skips_ports, retired with the
    resolvers in ADR 0009 phase 7) against the fork-driven apply."""
    await _seed_state(last_applied=0)
    await _seed_active("0/0/3", "0/0/4")
    execute_fn, calls = _sandbox_recorder(fail_actions={"login"})
    release = [
        _wire(DUT1, "eth0", SWITCH_ID, "0/0/3", str(uuid.uuid4())),
        _wire(SWITCH_ID, "0/0/4", DUT2, "eth0", str(uuid.uuid4())),
    ]

    await _run(_event(1, released=release, built=PAIR_12), execute_fn)

    # No port op fired; only the login attempt reached the driver.
    assert [c for c in calls if c[0] in ("connect_ports", "disconnect_ports")] == []
    failed = await _assignments("FAILED")
    assert {(r.port_a, r.port_b, r.intended) for r in failed} == {
        ("0/0/1", "0/0/2", "ACTIVE"),
        ("0/0/3", "0/0/4", "RELEASED"),
    }
    assert all("driver login failed" in r.last_error for r in failed)
    # A per-switch driver failure never blocks the ordering marker.
    assert await _last_applied() == 1


@pytest.mark.asyncio
async def test_logout_failure_does_not_fail_the_pass():
    """A logout failure after successful port ops neither fails the applied pairs nor
    blocks the version stamp (re-expresses the legacy test_handle_event_logout_failure
    pin on the fork-driven apply): the connect landed, the row is ACTIVE, and the
    FAILED logout run is only audit metadata."""
    await _seed_state(last_applied=0)
    execute_fn, calls = _sandbox_recorder(fail_actions={"logout"})

    await _run(_event(1, released=[], built=PAIR_12), execute_fn)

    assert ("connect_ports", "0/0/1", "0/0/2") in calls
    assert len(await _assignments("ACTIVE")) == 1
    assert await _last_applied() == 1


@pytest.mark.asyncio
async def test_port_action_runs_carry_timestamps():
    """Every port-action execution run records started_at and completed_at, with
    started_at captured no later than completion (the audit-duration contract the
    legacy started_at pins covered)."""
    await _seed_state(last_applied=0)
    execute_fn, _calls = _sandbox_recorder()

    await _run(_event(1, released=[], built=PAIR_12), execute_fn)

    async with TestSessionLocal() as s:
        runs = list((await s.execute(select(ExecutionRun))).scalars().all())
    port_runs = [r for r in runs if r.action == "connect_ports"]
    assert port_runs
    for run in port_runs:
        assert run.started_at is not None
        assert run.completed_at is not None
        assert run.started_at <= run.completed_at


# --- Every L1 driver action is audited and called exactly (WIRE-DRIVER-5) ----

# The switch as these tests serve it: a password-typed field, so the sandbox's
# password_keys and the row's redaction are both observable.
AUDIT_SWITCH = {**SWITCH_DATA, "field_data": {"ip": "10.0.0.1", "password": SECRET_VALUE}}
# The context the driver must receive, written out: the password as stored on the
# device, the reservation, and the nil UUID as the acting user.
AUDIT_CONTEXT = {
    "HERD_ip": "10.0.0.1",
    "HERD_password": SECRET_VALUE,
    "HERD_device_id": SWITCH_ID,
    "HERD_device_name": "L1-Switch",
    "HERD_connection_type": "Layer 1 Switch",
    "HERD_reservation_id": RES_ID,
    "HERD_user_id": "00000000-0000-0000-0000-000000000000",
}
RELEASE_34 = [
    _wire(DUT1, "eth0", SWITCH_ID, "0/0/3", str(uuid.uuid4())),
    _wire(SWITCH_ID, "0/0/4", DUT2, "eth0", str(uuid.uuid4())),
]
L1_ACTION_PORTS = {
    "login": (None, None),
    "disconnect_ports": ("0/0/3", "0/0/4"),
    "connect_ports": ("0/0/1", "0/0/2"),
    "logout": (None, None),
}


def _collapse(actions):
    """Consecutive repeats (one action's retried attempts) collapsed to one."""
    out = []
    for action in actions:
        if not out or out[-1] != action:
            out.append(action)
    return out


# Every keyword the wiring retry passes to the sandbox, written out: no timeout of its
# own, no dry run, no metadata, and no per-attempt dependency install (issue #1495).
WIRING_CALL = {
    "driver_path": "/tmp/driver",
    "context": AUDIT_CONTEXT,
    "port_a": None,
    "port_b": None,
    "timeout": None,
    "dry_run": False,
    "driver_metadata": None,
    "password_keys": {"HERD_password"},
    "install_dependencies": False,
}
# The L1 actions whose run stores no output when the sandbox answers an empty one.
L1_DROPS_EMPTY_OUTPUT = frozenset({"logout"})
# The FAILED cross-connect rows a pass leaves when the named action's sandbox call
# raises, as (port_a, port_b, intended, last_error): the class name only, behind the
# login prefix when the login raised.
L1_ROWS_AFTER_RAISE = {
    "login": {
        ("0/0/3", "0/0/4", "RELEASED", f"driver login failed: {DRIVER_RAISED_ERROR}"),
        ("0/0/1", "0/0/2", "ACTIVE", f"driver login failed: {DRIVER_RAISED_ERROR}"),
    },
    "disconnect_ports": {("0/0/3", "0/0/4", "RELEASED", DRIVER_RAISED_ERROR)},
    "connect_ports": {("0/0/1", "0/0/2", "ACTIVE", DRIVER_RAISED_ERROR)},
    "logout": set(),
}


@pytest.mark.parametrize(
    "recorder_kwargs",
    [
        {},
        {"empty_output": True},
        {"fail": ("login",)},
        {"fail": ("disconnect_ports",)},
        {"fail": ("connect_ports",)},
        {"fail": ("logout",)},
        {"raises": ("login",)},
        {"raises": ("disconnect_ports",)},
        {"raises": ("connect_ports",)},
        {"raises": ("logout",)},
    ],
    ids=[
        "all_succeed",
        "all_succeed_empty_output",
        "login_fails",
        "disconnect_fails",
        "connect_fails",
        "logout_fails",
        "login_raises",
        "disconnect_raises",
        "connect_raises",
        "logout_raises",
    ],
)
async def test_every_l1_driver_action_writes_one_run_matching_its_sandbox_call(recorder_kwargs):
    """One pass that releases one pair and builds another drives login, the
    disconnect, the connect, and logout, in that order, and each writes exactly one
    run whose status, output, error, and timestamps are the sandbox's answer to the
    action's last attempt, with the switch, driver, reservation, nil user, ports,
    redacted context, and arguments as WIRE-DRIVER-5 lists them; nothing else writes
    a run. A failure answers a different error on each attempt, so a row that kept an
    earlier attempt's error is seen. A raise is recorded by its class name,
    `driver raised SandboxCallRaised`, on the action's run and on the cross-connect
    rows it fails, and its message is stored in no row. An empty output is stored as
    JSON null, except on the logout run, which stores none. Each sandbox call carries
    exactly the wiring retry's keywords. A failing login drives nothing more; any other
    failure leaves the rest of the sequence to run."""
    await _seed_state(last_applied=0)
    await _seed_active("0/0/3", "0/0/4")
    recorder = SandboxRecorder(**recorder_kwargs)

    with no_retry_backoff():
        await _run(
            _event(1, released=RELEASE_34, built=PAIR_12),
            recorder,
            device_fetch=_device_lookup(**{SWITCH_ID: AUDIT_SWITCH}),
            template=TEMPLATE_WITH_SECRET,
        )

    login_down = ("login",) in (recorder_kwargs.get("fail"), recorder_kwargs.get("raises"))
    expected = ["login"] if login_down else list(L1_ACTION_PORTS)
    assert _collapse(c.action for c in recorder.calls) == expected
    runs = await read_runs(TestSessionLocal)
    assert sorted((r.action, r.port_a, r.port_b) for r in runs) == sorted(
        (action, *L1_ACTION_PORTS[action]) for action in expected
    ), "exactly one run per driven action, and no other run"
    assert_runs_audit_calls(runs, recorder, drops_empty_output=L1_DROPS_EMPTY_OUTPUT)
    for run in runs:
        port_a, port_b = L1_ACTION_PORTS[run.action]
        method_kwargs = {"port_a": port_a, "port_b": port_b} if port_a else None
        assert (
            run.device_id,
            run.driver_id,
            run.driver_sha256,
            run.user_id,
            run.initiator,
            run.retried_by,
            run.reservation_id,
            run.port_a,
            run.port_b,
        ) == (
            uuid.UUID(SWITCH_ID),
            uuid.UUID(DRIVER_ID),
            "sha256abc",
            NIL_USER,
            "wiring",
            None,
            uuid.UUID(RES_ID),
            port_a,
            port_b,
        )
        assert run.input_params == run_input_params(AUDIT_CONTEXT, method_kwargs)
    for call in recorder.calls:
        port_a, port_b = L1_ACTION_PORTS[call.action]
        assert_sandbox_call(
            call,
            **WIRING_CALL,
            action=call.action,
            method_kwargs={"port_a": port_a, "port_b": port_b} if port_a else None,
        )
    if "raises" in recorder_kwargs:
        (raised,) = recorder_kwargs["raises"]
        async with TestSessionLocal() as s:
            rows = (await s.execute(select(L1ConnectionAssignment))).scalars().all()
        failed = {
            (r.port_a, r.port_b, r.intended, r.last_error) for r in rows if r.status == "FAILED"
        }
        assert failed == L1_ROWS_AFTER_RAISE[raised]
    await assert_text_stored_nowhere(TestSessionLocal)


# --- Verbatim-hop / unresolvable (Decision 5) -------------------------------


def _download_failure() -> RuntimeError:
    """The exact shape load_driver raises when the package download fails."""
    import httpx

    try:
        raise httpx.ConnectError("inventory unreachable")
    except httpx.ConnectError as cause:
        exc = RuntimeError("Failed to download driver x: ConnectError")
        exc.__cause__ = cause
        return exc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "load_exc, expected_error, expected_attempts, retryable",
    [
        (
            DriverPackageError("Driver validation failed: missing Driver class"),
            f"{WIRING_UNRESOLVABLE_REASON}: driver load failed: DriverPackageError",
            0,
            False,
        ),
        (_download_failure(), "driver load failed: ConnectError", 1, True),
    ],
    ids=["broken-package-permanent", "download-failure-transient"],
)
async def test_driver_load_raise_parks_pairs_failed_without_nak(
    load_exc, expected_error, expected_attempts, retryable
):
    """A load_driver RAISE parks every pair on the switch FAILED, fires no driver call,
    never NAKs, and still stamps the version. The reason depends on the failure kind
    (issue #1002): a broken package carries the pinned non-retryable unresolvable
    reason, while a transient download failure carries the plain sanitized text, which
    both retry channels pick up. Neither stores the exception's own message."""
    from app.services.wiring_retry_service import is_retryable_failure

    await _seed_state(last_applied=0)
    execute_fn, calls = _sandbox_recorder()
    device_fetch = _device_lookup()

    reader = StubUpstreamReader(
        devices=device_fetch, templates=always(TEMPLATE_DATA), fork_intents=always(PAIR_12)
    )
    ps = [
        patch(
            "app.services.driver_loader.load_driver",
            new=AsyncMock(side_effect=load_exc),
        ),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ]
    for p in ps:
        p.start()
    try:
        # Should not raise (a load failure is a per-switch failure, not an upstream NAK).
        await handle_reservation_event(
            _event(1, released=[], built=PAIR_12), _db_session_factory(), reader=reader
        )
    finally:
        for p in reversed(ps):
            p.stop()

    assert calls == [], "no driver call may fire when the driver cannot be loaded"
    failed = await _assignments("FAILED")
    assert len(failed) == 1
    assert failed[0].intended == "ACTIVE"
    assert failed[0].last_error == expected_error
    assert failed[0].attempts == expected_attempts
    assert is_retryable_failure(failed[0].last_error) is retryable
    assert await _last_applied() == 1


@pytest.mark.asyncio
async def test_unresolvable_hop_lands_failed_with_pinned_reason():
    """A built hop whose switch endpoint is gone (404) is a FAILED row, never re-routed."""
    await _seed_state(last_applied=0)
    # A wire whose switch side (GONE_ID) no longer resolves in inventory.
    gone_wire = _wire(DUT1, "eth0", GONE_ID, "0/0/9", str(uuid.uuid4()))
    execute_fn, calls = _sandbox_recorder()
    fetch = _device_lookup(**{GONE_ID: None})
    await _run(_event(1, released=[], built=[gone_wire]), execute_fn, device_fetch=fetch)

    failed = await _assignments("FAILED")
    assert len(failed) == 1
    assert failed[0].last_error == WIRING_UNRESOLVABLE_REASON
    assert failed[0].intended == "ACTIVE"
    # Verbatim apply, no re-route: no driver port op fired for the stranded hop.
    assert [c for c in calls if c[0] in ("connect_ports", "disconnect_ports")] == []
    assert await _last_applied() == 1


# --- Error split (Decision 7) -----------------------------------------------


@pytest.mark.asyncio
async def test_upstream_error_raises_for_nak():
    """A transient UPSTREAM failure while resolving raises (NAK) and does not stamp."""
    await _seed_state(last_applied=0)
    execute_fn, _calls = _sandbox_recorder()

    async def boom(device_id, client=None):
        raise TransientUpstreamError("upstream 503")

    with pytest.raises(TransientUpstreamError):
        await _run(_event(1, released=[], built=PAIR_12), execute_fn, device_fetch=boom)

    # NAK path: the version marker must not have advanced.
    assert await _last_applied() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("resource", ["device", "template"])
async def test_inventory_auth_error_on_switch_read_raises_and_pins_nothing(resource, status):
    """Issue #1203: a 401 or 403 from inventory on the switch's device or template read
    (an INTERNAL_API_TOKEN rotation) raises TransientUpstreamError for a NAK, leaves
    last_applied_fork_version unstamped, writes no ledger row (in particular no FAILED
    row pinned with WIRING_UNRESOLVABLE_REASON), and drives no driver call; the
    redelivery, with inventory answering again, builds the pair and stamps the version.
    The REAL _fetch_device and _fetch_template run against an httpx MockTransport."""
    import httpx

    await _seed_state(last_applied=0)
    devices = {
        SWITCH_ID: SWITCH_DATA,
        DUT1: {**DUT_DATA, "id": DUT1},
        DUT2: {**DUT_DATA, "id": DUT2},
    }
    denied_path = (
        f"/devices/{SWITCH_ID}/internal"
        if resource == "device"
        else f"/templates/{SWITCH_DATA['template_id']}/internal"
    )
    denied = {denied_path: status}
    unexpected: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in denied:
            return httpx.Response(denied[path], json={"detail": "Invalid internal token"})
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[2] == "internal":
            if parts[0] == "devices" and parts[1] in devices:
                return httpx.Response(200, json=devices[parts[1]])
            if parts[0] == "templates" and parts[1] == SWITCH_DATA["template_id"]:
                return httpx.Response(200, json=TEMPLATE_DATA)
        unexpected.append((request.method, str(request.url)))
        return httpx.Response(404, json={"detail": "unexpected request"})

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def run_patches(execute_fn):
        return [
            patch(
                "app.services.nats_consumer.httpx.AsyncClient",
                new=lambda *a, **kw: real_client(transport=transport),
            ),
            patch(
                "app.services.driver_loader.load_driver",
                new=AsyncMock(return_value="/tmp/driver"),
            ),
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
        ]

    def run_reader():
        # The REAL device and template reads, over a client on the transport.
        return StubUpstreamReader(
            fork_intents=always(PAIR_12), client=real_client(transport=transport)
        )

    execute_fn, calls = _sandbox_recorder()
    ps = run_patches(execute_fn)
    for p in ps:
        p.start()
    try:
        with pytest.raises(TransientUpstreamError) as exc_info:
            await handle_reservation_event(
                _event(1, released=[], built=PAIR_12), _db_session_factory(), reader=run_reader()
            )
    finally:
        for p in reversed(ps):
            p.stop()

    what = (
        f"fetch device {SWITCH_ID}"
        if resource == "device"
        else f"fetch template {SWITCH_DATA['template_id']}"
    )
    assert str(exc_info.value) == f"{what}: upstream {status}"
    assert await _last_applied() == 0, "a NAK must not stamp the version"
    assert await _assignments() == [], "no row, so nothing is pinned not-retryable"
    assert calls == []

    denied.clear()
    ps = run_patches(execute_fn)
    for p in ps:
        p.start()
    try:
        await handle_reservation_event(
            _event(1, released=[], built=PAIR_12), _db_session_factory(), reader=run_reader()
        )
    finally:
        for p in reversed(ps):
            p.stop()

    active = await _assignments("ACTIVE")
    assert [(r.port_a, r.port_b) for r in active] == [("0/0/1", "0/0/2")]
    assert ("connect_ports", "0/0/1", "0/0/2") in calls
    assert await _last_applied() == 1
    assert unexpected == []


@pytest.mark.asyncio
async def test_upstream_error_on_fork_fetch_raises():
    """A 5xx from cabling's fork GET during a gap reconcile raises (NAK)."""
    await _seed_state(last_applied=0)
    execute_fn, _calls = _sandbox_recorder()

    async def boom(*a, **kw):
        raise TransientUpstreamError("cabling 503")

    with pytest.raises(TransientUpstreamError):
        await _run(_event(5, released=[], built=[]), execute_fn, fork_raises=boom)
    assert await _last_applied() == 0


# --- Fork fetch fail-closed on non-404 4xx (issue #460) ----------------------


class _StubResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self, **_kwargs):
        return self._payload


class _StubClient:
    """Minimal httpx.AsyncClient stand-in answering every GET with one response."""

    def __init__(self, status_code, payload=None):
        self._response = _StubResponse(status_code, payload)

    async def get(self, url, **kwargs):
        return self._response


@pytest.mark.asyncio
async def test_fork_fetch_403_raises_transient():
    """A 403 from cabling's fork GET (the INTERNAL_API_TOKEN rotation case) raises
    TransientUpstreamError, never an empty intended set (issue #460): an auth error
    from the wiring source of truth is not evidence that the wiring is empty."""
    from app.services.wiring.upstream import _fetch_fork_intended_wires

    with pytest.raises(TransientUpstreamError):
        await _fetch_fork_intended_wires(RES_ID, _StubClient(403))


@pytest.mark.asyncio
async def test_fork_fetch_422_raises_transient():
    """Any other non-200 non-404 (a shape error, 422) also fails closed (issue #460)."""
    from app.services.wiring.upstream import _fetch_fork_intended_wires

    with pytest.raises(TransientUpstreamError):
        await _fetch_fork_intended_wires(RES_ID, _StubClient(422))


@pytest.mark.asyncio
async def test_fork_fetch_404_still_means_empty():
    """Cabling's own 404 (no fork yet) still reads as the empty intended set: the ONLY
    non-200 the reconcile may converge toward empty from. Every other 404 is
    `test_fork_answer_that_is_not_the_forks.py`."""
    from app.services.wiring.upstream import _fetch_fork_intended_wires

    no_fork = _StubClient(404, {"detail": "Fork not found"})
    assert await _fetch_fork_intended_wires(RES_ID, no_fork) == []


@pytest.mark.asyncio
async def test_fork_fetch_403_naks_heal_and_preserves_wiring():
    """End to end through the handler at the real status-code level: a heal whose fork
    GET answers 403 raises (NAK), fires no driver action, leaves the ACTIVE ledger rows
    untouched, and does not stamp the version, so the heal re-stages after the token is
    fixed (issue #460: the pre-fix behavior tore down all live wiring and stamped)."""
    await _seed_state(last_applied=0)
    await _seed_active("0/0/1", "0/0/2")
    execute_fn, calls = _sandbox_recorder()
    device_fetch = _device_lookup()
    # The REAL fork read, over a client whose every GET answers 403.
    reader = StubUpstreamReader(
        devices=device_fetch, templates=always(TEMPLATE_DATA), client=_StubClient(403)
    )

    ps = [
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ]
    for p in ps:
        p.start()
    try:
        with pytest.raises(TransientUpstreamError):
            # Delta-less heal: always the full-reconcile path, whose first fetch is the fork.
            await handle_reservation_event(
                _event(5, released=None, built=None), _db_session_factory(), reader=reader
            )
    finally:
        for p in reversed(ps):
            p.stop()

    assert calls == [], "no driver action may fire when the intended set is unreadable"
    active = await _assignments("ACTIVE")
    assert [(r.port_a, r.port_b) for r in active] == [("0/0/1", "0/0/2")], (
        "the live wiring must survive an unreadable intended set"
    )
    assert await _last_applied() == 0, "the version must not stamp, so the heal re-stages"


@pytest.mark.asyncio
@pytest.mark.parametrize("respell", [str.upper, lambda i: uuid.UUID(i).hex, lambda i: f"{{{i}}}"])
async def test_a_fork_answer_with_respelled_ids_naks_and_makes_no_driver_call(respell):
    """An answer equal to the live state but for the spelling of its ids is refused as
    unusable (issue #2032): the reconcile compares ids as text. The same answer in the
    canonical spelling is taken, finds nothing to change, and stamps the version."""
    ids = ("device_a_id", "device_b_id")
    respelled = [{**hop, **{key: respell(hop[key]) for key in ids}} for hop in PAIR_12]
    await _seed_state(last_applied=0)
    await _seed_active("0/0/1", "0/0/2")
    execute_fn, calls = _sandbox_recorder()

    async def heal(connections):
        reader = StubUpstreamReader(
            devices=_device_lookup(),
            templates=always(TEMPLATE_DATA),
            protected_ports=always(frozenset()),
            client=_StubClient(200, {"wires_keyed_by_line": True, "connections": connections}),
        )
        load, sandbox = _patches(execute_fn)
        with load, sandbox:
            await handle_reservation_event(
                _event(5, released=None, built=None), _db_session_factory(), reader=reader
            )

    with pytest.raises(TransientUpstreamError, match="wrong_field"):
        await heal(respelled)
    assert calls == []
    assert [(r.port_a, r.port_b) for r in await _assignments("ACTIVE")] == [("0/0/1", "0/0/2")]
    assert await _last_applied() == 0

    await heal(PAIR_12)
    assert calls == []
    assert [(r.port_a, r.port_b) for r in await _assignments("ACTIVE")] == [("0/0/1", "0/0/2")]
    assert await _last_applied() == 5


# --- Stale-intent settlement in the full reconcile (issue #491) ---------------


async def _seed_failed(port_a, port_b, *, intended="ACTIVE", attempts=2, last_error="boom"):
    async with TestSessionLocal() as s:
        row = L1ConnectionAssignment(
            reservation_id=uuid.UUID(RES_ID),
            switch_device_id=uuid.UUID(SWITCH_ID),
            port_a=port_a,
            port_b=port_b,
            status="FAILED",
            intended=intended,
            attempts=attempts,
            last_error=last_error,
        )
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


@pytest.mark.asyncio
async def test_full_reconcile_settles_stale_failed_build_through_release():
    """A FAILED intended-ACTIVE row whose pair is NOT in the intended set (a fork
    re-save removed the wiring while the build sat FAILED) rides the release path: the
    idempotent disconnect is driven and the row lands RELEASED (issue #491)."""
    fid = await _seed_failed("0/0/1", "0/0/2")
    execute_fn, calls = _sandbox_recorder()
    # Delta-less heal at any version takes the full-reconcile path; the intended set is
    # empty, so the stale build must be settled, not rebuilt.
    await _run(_event(1, released=None, built=None), execute_fn, fork_wires=[])

    assert ("disconnect_ports", "0/0/1", "0/0/2") in calls
    assert not any(a == "connect_ports" for a, _pa, _pb in calls), (
        "a stale build must never be rebuilt"
    )
    released = await _assignments("RELEASED")
    assert [r.id for r in released] == [fid], "the same row settled RELEASED in place"
    assert released[0].intended == "RELEASED"
    assert await _assignments("FAILED") == []


@pytest.mark.asyncio
async def test_full_reconcile_still_rebuilds_failed_build_that_is_still_intended():
    """The asymmetry pin (issue #491): the release diff is widened with FAILED
    intended-ACTIVE rows, but the BUILD diff keeps comparing desired against ACTIVE
    rows only, so a failed build whose pair is STILL in the intended set is rebuilt by
    the full reconcile, never released."""
    fid = await _seed_failed("0/0/1", "0/0/2")
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(1, released=None, built=None), execute_fn, fork_wires=PAIR_12)

    assert ("connect_ports", "0/0/1", "0/0/2") in calls
    assert not any(a == "disconnect_ports" for a, _pa, _pb in calls)
    active = await _assignments("ACTIVE")
    assert [r.id for r in active] == [fid], "the FAILED row flipped ACTIVE in place"
    assert await _assignments("FAILED") == []


@pytest.mark.asyncio
async def test_stale_build_release_failure_parks_failed_intended_released_retryable():
    """When the settlement disconnect itself fails, the stale row parks FAILED intended
    RELEASED with a retryable reason, so the release-direction channels finish the job."""
    from app.services.wiring_retry_service import is_retryable_failure

    fid = await _seed_failed("0/0/1", "0/0/2")
    execute_fn, calls = _sandbox_recorder(fail_pairs={frozenset({"0/0/1", "0/0/2"})})
    await _run(_event(1, released=None, built=None), execute_fn, fork_wires=[])

    assert ("disconnect_ports", "0/0/1", "0/0/2") in calls
    failed = await _assignments("FAILED")
    assert [r.id for r in failed] == [fid]
    assert failed[0].intended == "RELEASED"
    assert is_retryable_failure(failed[0].last_error) is True


@pytest.mark.asyncio
async def test_a_build_row_with_a_pinned_reason_is_not_release_driven():
    """A FAILED intended-ACTIVE row parked with a pinned verbatim-apply reason is NOT
    widened into the release diff (issue #491 scoping). A pair whose switch could not be
    driven waits for a re-save; an unpaired hop the fork no longer holds never reached a
    driver, and is settled with no call (WIRE-RETRY-33)."""
    pinned = f"{WIRING_UNRESOLVABLE_REASON}: driver load failed: DriverPackageError"
    fid = await _seed_failed("0/0/1", "0/0/2", attempts=0, last_error=pinned)
    await _seed_failed("0/0/5", "0/0/6", attempts=0, last_error=WIRING_UNRESOLVABLE_REASON)
    execute_fn, calls = _sandbox_recorder()
    await _run(_event(1, released=None, built=None), execute_fn, fork_wires=[])

    assert calls == [], "no driver call for a pinned-reason row"
    failed = await _assignments("FAILED")
    assert [(r.id, r.intended, r.last_error) for r in failed] == [(fid, "ACTIVE", pinned)]
    assert [r.port_a for r in await _assignments("RELEASED")] == ["0/0/5"]
