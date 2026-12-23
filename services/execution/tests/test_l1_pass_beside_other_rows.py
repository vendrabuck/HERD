"""What the Layer 1 pass leaves to another pass or another reservation (issue #2283).

The wiring_changed reconcile compares the fork's whole intended set with the ledger at every
new version, so it meets rows the version did not change. Three bounds hold it:

- a pair whose FAILED row a retry channel is driving at that moment is driven by one of the
  two (WIRE-CLAIM-11): the reconcile leaves it, and when the retry drives it the other way
  the version is not stamped, so the event is applied again;
- a failed pair the fork still asks for, whose attempts reached the retry cap, waits for a
  manual retry (WIRE-STALE-5);
- of two rows on one port the newer one decides (WIRE-LEDGER-16).

In-memory SQLite; the same bounds against Postgres, with the two passes really overlapping,
are in test_wiring_retry_claim_race_live_pg.py.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.services.l1_assignment_service import (
    due_failed_rows,
    freeze_reservation_wiring,
    record_l1_connect,
    supersede_release_if_reclaimed,
)
from app.services.nats_consumer import (
    WIRING_UNRESOLVABLE_REASON,
    WiringPairHeld,
    _teardown_from_ledgers,
    handle_wiring_changed,
)
from app.services.wiring_claim import WiringRowClaims
from app.services.wiring_retry_service import reattempt_reservation
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._upstream_stub import StubUpstreamReader, always

pytestmark = pytest.mark.asyncio

engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Session = async_sessionmaker(engine, expire_on_commit=False)

RES, OTHER, SWITCH, OTHER_SWITCH, VLAN_SWITCH = (uuid.uuid4() for _ in range(5))
PAIR, BESIDE = ("p1", "p2"), ("p7", "p8")
CAP = settings.wiring_retry_max_attempts
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
async def ledger():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _sessions():
    return Session()


def _wires(*pairs) -> list[dict]:
    """A line for each pair of switch ports, from one device to another."""
    wires = []
    for port_a, port_b in pairs:
        for port in (port_a, port_b):
            wires.append(
                {
                    "device_a_id": str(uuid.uuid4()),
                    "port_a": "e0",
                    "device_b_id": str(SWITCH),
                    "port_b": port,
                    "layer": "L1",
                    "edge_key": f"{port_a}-{port_b}",
                }
            )
    return wires


def _join(port) -> dict:
    """A cable from a device to a port of the Layer 2 switch, which joins that port."""
    return {
        "device_a_id": str(uuid.uuid4()),
        "port_a": "e0",
        "device_b_id": str(VLAN_SWITCH),
        "port_b": port,
        "layer": "L2",
        "edge_key": f"join-{port}",
    }


async def _seed(status, pair=PAIR, *, intended="ACTIVE", res=RES, switch=SWITCH, **values):
    row = L1ConnectionAssignment(
        reservation_id=res,
        switch_device_id=switch,
        port_a=pair[0],
        port_b=pair[1],
        status=status,
        intended=intended,
        **{"created_at": T0, "attempts": 3 if status == "FAILED" else 0, **values},
    )
    async with Session() as db:
        db.add(row)
        await db.commit()
    return row.id


async def _row(row_id) -> L1ConnectionAssignment:
    async with Session() as db:
        return await db.get(L1ConnectionAssignment, row_id)


async def _state(row_id) -> tuple[str, str]:
    row = await _row(row_id)
    return row.status, row.intended


async def _applied() -> int | None:
    async with Session() as db:
        return await db.scalar(
            select(ReservationWiringState.last_applied_fork_version).where(
                ReservationWiringState.reservation_id == RES
            )
        )


async def _device(device_id):
    if device_id not in (str(SWITCH), str(OTHER_SWITCH), str(VLAN_SWITCH)):
        return {"id": device_id, "name": "dut", "connection_type": "Server", "field_data": {}}
    return {
        "id": device_id,
        "name": "switch",
        "template_id": "t",
        "driver_id": str(uuid.uuid4()),
        "driver_sha256": "sha",
        "driver_filename": "d.zip",
        "connection_type": f"Layer {2 if device_id == str(VLAN_SWITCH) else 1} Switch",
        "field_data": {},
    }


class _Switch:
    """The switch the passes drive: `calls` is what it was asked, `trouble` why it cannot be
    driven, `failing` the actions it refuses, and `during` runs inside each port call. `joined`
    is the ports a Layer 2 switch, under the same trouble, was asked to join."""

    def __init__(self, trouble=None, failing=(), during=None):
        self.calls: list[tuple] = []
        self.joined: list[str] = []
        self.trouble, self.failing, self.during = trouble, failing, during

    async def _drive(self, _path, action, _context, _keys, method_kwargs=None, **_kwargs):
        if action == "login" and self.trouble == "login":
            return False, 3, "login refused", None
        if action in ("login", "logout", "create_vlan"):
            return True, 1, None, {"output": None}
        if action == "add_to_vlan":
            self.joined.append(method_kwargs["port"])
            return True, 1, None, {"output": None}
        self.calls.append((action, method_kwargs["port_a"], method_kwargs["port_b"]))
        if self.during is not None:
            await self.during()
        if action in self.failing:
            return False, 3, "refused", None
        return True, 1, None, {"output": None}

    async def _run(self, coroutine_of):
        load = AsyncMock(return_value="/tmp/d")
        if self.trouble == "driver":
            load.side_effect = RuntimeError("no such package")
        with (
            patch("app.services.driver_loader.load_driver", new=load),
            patch("app.services.driver_loader.get_driver_metadata", new=AsyncMock(return_value={})),
            patch(
                "app.services.vlan_service.fetch_fabric_id",
                new=AsyncMock(return_value=uuid.uuid4()),
            ),
            patch("app.services.nats_consumer._run_driver_with_retry", side_effect=self._drive),
        ):
            return await coroutine_of()

    def _reader(self, wires):
        return StubUpstreamReader(
            devices=_device,
            templates=always({"id": "t", "name": "t", "sections": []}),
            protected_ports=always(frozenset()),
            fork_intents=always(wires),
        )

    async def commit(self, version, *pairs, joins=()):
        """Apply a fork version that asks for `pairs`, and for the Layer 2 ports `joins`."""
        reader = self._reader([*_wires(*pairs), *(_join(port) for port in joins)])
        event = {"reservation_id": str(RES), "fork_version": version, "released": [], "built": []}
        return await self._run(lambda: handle_wiring_changed(event, _sessions, reader=reader))

    async def end(self):
        await self._run(lambda: _teardown_from_ledgers(str(RES), self._reader([]), _sessions))

    async def retry(self, *pairs) -> list[str]:
        reader = self._reader(_wires(*pairs))
        done = await self._run(lambda: reattempt_reservation(RES, _sessions, reader=reader))
        return [result["outcome"] for result in done["results"]]


async def _claimed(row_id, direction) -> datetime:
    """A retry pass takes the row, as it does right before its driver call."""
    claims = WiringRowClaims()
    async with Session() as db:
        assert await claims.claim(db, L1ConnectionAssignment, row_id, intended=direction)
    return (await _row(row_id)).claimed_until


# --- A pair a retry channel is driving --------------------------------------------------

TROUBLES = [None, "login", "driver"]


@pytest.mark.parametrize("trouble", TROUBLES)
async def test_a_wanted_pair_a_retry_is_connecting_is_left_to_it(trouble):
    """The other pair of the version is applied and the version is stamped: the holder does
    what the fork asks for."""
    row_id = await _seed("FAILED", last_error="timeout")
    stamp = await _claimed(row_id, "ACTIVE")
    switch = _Switch(trouble)
    await switch.commit(1, PAIR, BESIDE)
    assert switch.calls == ([] if trouble else [("connect_ports", *BESIDE)])
    row = await _row(row_id)
    assert (row.status, row.intended, row.attempts, row.last_error, row.claimed_until) == (
        "FAILED",
        "ACTIVE",
        3,
        "timeout",
        stamp,
    )
    assert await _applied() == 1


@pytest.mark.parametrize("trouble", TROUBLES)
@pytest.mark.parametrize(
    "held, wanted, ends, then",
    [
        ("RELEASED", [PAIR, BESIDE], "RELEASED", "connect_ports"),
        ("ACTIVE", [BESIDE], "ACTIVE", "disconnect_ports"),
    ],
    ids=["disconnecting_a_wanted_pair", "connecting_an_unwanted_pair"],
)
async def test_a_pair_a_retry_drives_the_other_way_defers_the_version(
    held, wanted, ends, then, trouble
):
    """The pass drives nothing for the pair, does the rest, a VLAN membership included, and
    stamps nothing. Once the holder is done the redelivered event undoes it: the switch ends
    as the fork asks."""
    row_id = await _seed("FAILED", intended=held)
    stamp = await _claimed(row_id, held)
    switch = _Switch(trouble)
    with pytest.raises(WiringPairHeld):
        await switch.commit(1, *wanted, joins=("q1",))
    assert switch.calls == ([] if trouble else [("connect_ports", *BESIDE)])
    assert switch.joined == ([] if trouble else ["q1"])
    async with Session() as db:
        membership = (await db.scalars(select(L2PortAssignment))).one()
    assert (membership.port, membership.status) == ("q1", "FAILED" if trouble else "ACTIVE")
    row = await _row(row_id)
    assert (row.status, row.intended, row.attempts, row.claimed_until) == ("FAILED", held, 3, stamp)
    assert await _applied() is None

    async with Session() as db:
        row = await db.get(L1ConnectionAssignment, row_id)
        row.status, row.intended, row.claimed_until = ends, ends, None
        await db.commit()
    again = _Switch()
    await again.commit(1, *wanted, joins=("q1",))
    assert [call for call in again.calls if call[1:] == PAIR] == [(then, *PAIR)]
    assert await _applied() == 1


@pytest.mark.parametrize("intended", ["ACTIVE", "RELEASED"])
@pytest.mark.parametrize("failing", [(), ("connect_ports",)], ids=["connects", "refuses"])
async def test_a_pair_the_pass_connects_is_held_from_the_retry_channels(intended, failing):
    row_id = await _seed("FAILED", intended=intended)
    seen = {}

    async def during():
        async with Session() as db:
            seen["due"] = [row.id for row in await due_failed_rows(db, 20, CAP)]
            await db.rollback()
        claims = WiringRowClaims()
        async with Session() as db:
            seen["claimed"] = await claims.claim(
                db, L1ConnectionAssignment, row_id, intended=intended
            )

    switch = _Switch(failing=failing, during=during)
    await switch.commit(1, PAIR)
    assert switch.calls == [("connect_ports", *PAIR)]
    assert seen == {"due": [], "claimed": False}
    row = await _row(row_id)
    assert (row.status, row.intended) == ("FAILED" if failing else "ACTIVE", "ACTIVE")
    assert row.claimed_until is None


async def test_a_hold_is_cleared_when_the_pass_ends_inside_the_connect():
    row_id = await _seed("FAILED")

    async def during():
        assert (await _row(row_id)).claimed_until is not None
        raise RuntimeError("the pass ends here")

    with pytest.raises(RuntimeError, match="the pass ends here"):
        await _Switch(during=during).commit(1, PAIR)
    row = await _row(row_id)
    assert (row.status, row.intended, row.claimed_until) == ("FAILED", "ACTIVE", None)
    assert await _applied() is None


# --- A failed pair past the retry cap ---------------------------------------------------


async def test_a_wanted_pair_past_the_retry_cap_waits_for_a_manual_retry():
    row_id = await _seed("FAILED", attempts=CAP, last_error="timeout")
    switch = _Switch()
    for version in (1, 2, 3):
        await switch.commit(version, PAIR)
    assert switch.calls == []
    row = await _row(row_id)
    assert (row.status, row.intended, row.attempts) == ("FAILED", "ACTIVE", CAP)
    assert await _applied() == 3
    assert await switch.retry(PAIR) == ["reconnected"]
    assert switch.calls == [("connect_ports", *PAIR)]


@pytest.mark.parametrize(
    "values",
    [
        {"attempts": CAP - 1},
        {"attempts": CAP, "last_error": f"{WIRING_UNRESOLVABLE_REASON}: no package"},
        {"attempts": CAP, "intended": "RELEASED"},
    ],
    ids=["under_the_cap", "a_reason_a_save_recovers", "a_disconnect_that_failed"],
)
async def test_a_wanted_pair_the_cap_does_not_hold_is_connected(values):
    row_id = await _seed("FAILED", **values)
    switch = _Switch()
    await switch.commit(1, PAIR)
    assert switch.calls == [("connect_ports", *PAIR)]
    assert await _state(row_id) == ("ACTIVE", "ACTIVE")


async def test_a_line_moved_off_a_pair_past_the_cap_is_driven():
    """The old pair is settled and the new one connected, whatever the old one's attempts."""
    row_id = await _seed("FAILED", attempts=CAP)
    switch = _Switch()
    await switch.commit(1, ("p1", "p3"))
    assert switch.calls == [("disconnect_ports", *PAIR), ("connect_ports", "p1", "p3")]
    assert await _state(row_id) == ("RELEASED", "RELEASED")


async def test_commits_over_a_failing_pair_stop_at_the_cap():
    switch = _Switch(failing=("connect_ports",))
    for version in range(1, 8):
        await switch.commit(version, PAIR)
    driven = len(switch.calls)
    assert driven == -(-CAP // 3), "three attempts a Commit, until the cap"


# --- Two rows on one port -----------------------------------------------------------------

NEWER, OLDER = T0 + timedelta(hours=1), T0 - timedelta(hours=1)
HOLDERS = {
    "newer on the first port": ({"pair": ("p1", "p9"), "created_at": NEWER}, True),
    "newer on the second port": ({"pair": ("p2", "p9"), "created_at": NEWER}, True),
    "of the same time": ({"pair": ("p2", "p9"), "created_at": T0}, True),
    "older": ({"pair": ("p2", "p9"), "created_at": OLDER}, False),
    "older and newer": ({"pair": ("p2", "p9"), "created_at": OLDER, "and_newer": True}, True),
    "failed": ({"pair": ("p2", "p9"), "created_at": NEWER, "status": "FAILED"}, False),
    "released": ({"pair": ("p2", "p9"), "created_at": NEWER, "status": "RELEASED"}, False),
    "on other ports": ({"pair": ("p3", "p9"), "created_at": NEWER}, False),
    "on another switch": (
        {"pair": ("p2", "p9"), "created_at": NEWER, "switch": OTHER_SWITCH},
        False,
    ),
}


@pytest.mark.parametrize("trouble", TROUBLES)
@pytest.mark.parametrize("row", ["ACTIVE", "FAILED"])
@pytest.mark.parametrize("step", ["commit", "end"])
@pytest.mark.parametrize("holder, held", HOLDERS.values(), ids=HOLDERS.keys())
async def test_of_two_rows_on_a_port_the_newer_one_decides(holder, held, step, row, trouble):
    """The row is settled with no call. Every other row of the port changes nothing: the
    disconnect is asked for, or recorded as owed on a switch that cannot be driven."""
    holder = dict(holder)
    if holder.pop("and_newer", False):
        await _seed("ACTIVE", ("p1", "p8"), res=OTHER, created_at=NEWER)
    other_id = await _seed(holder.pop("status", "ACTIVE"), res=OTHER, **holder)
    before = await _state(other_id)
    row_id = await _seed(row)
    switch = _Switch(trouble)
    await (switch.commit(1) if step == "commit" else switch.end())
    assert switch.calls == ([] if held or trouble else [("disconnect_ports", *PAIR)])
    settled = held or not trouble
    assert await _state(row_id) == ("RELEASED" if settled else "FAILED", "RELEASED")
    assert await _state(other_id) == before


async def test_the_newer_of_two_rows_on_a_port_is_the_one_disconnected():
    """Whichever reservation lets go first: the older pair is gone from the switch since the
    newer one was made over it, and the newer one is taken off when its own row goes."""
    older = await _seed("ACTIVE", ("p2", "p9"), res=OTHER, created_at=OLDER)
    newer = await _seed("ACTIVE")
    switch = _Switch()
    await switch.end()
    assert switch.calls == [("disconnect_ports", *PAIR)]
    assert (await _state(newer))[0] == "RELEASED"
    assert (await _state(older))[0] == "ACTIVE"


async def test_a_failed_row_takes_the_time_of_its_connect():
    """`created_at` orders two rows on a port, so a connect renews it on a FAILED row."""
    row_id = await _seed("FAILED")
    await _Switch().commit(1, PAIR)
    row = await _row(row_id)
    assert row.status == "ACTIVE"
    assert row.created_at.replace(tzinfo=timezone.utc) > T0


async def test_an_active_row_keeps_its_time_when_its_connect_is_recorded_again():
    row_id = await _seed("ACTIVE")
    async with Session() as db:
        await record_l1_connect(db, RES, SWITCH, *PAIR)
    row = await _row(row_id)
    assert (row.status, row.created_at.replace(tzinfo=timezone.utc)) == ("ACTIVE", T0)


async def test_a_connect_recorded_after_the_freeze_renews_the_time_of_its_row():
    """The row is parked for release, and its order on the port is that of its connect: a
    row of the port recorded before the connect does not settle it."""
    row_id = await _seed("FAILED")
    await _seed("ACTIVE", (PAIR[1], "p3"), res=OTHER, created_at=T0 + timedelta(hours=1))
    async with Session() as db:
        await freeze_reservation_wiring(db, RES)
        await record_l1_connect(db, RES, SWITCH, *PAIR)
        parked = await db.get(L1ConnectionAssignment, row_id)
        assert (parked.status, parked.intended) == ("FAILED", "RELEASED")
        assert not await supersede_release_if_reclaimed(db, parked)
