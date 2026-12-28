"""Postgres-live proof of the admin settle of one wiring row (issues #2177 and #2191,
WIRE-RETRY-28 to WIRE-RETRY-30).

The three kinds of row of _settle_stage.py through execution's route on PostgreSQL 16, which
allocations a settle releases in every case of `require_checked_vlans`, and the races SQLite
cannot stage, each with the second writer SEEN waiting on the row's lock in pg_stat_activity
before the first one commits:

- two admins settle one row at once: it is written once, its number is released once, and
  the second call answers `already_settled`;
- a retry pass claims the row first: the settle is refused and writes nothing;
- the settle has the row first: the retry pass's claim finds a row that is not FAILED, so
  the pass drives nothing.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of
its own (`herd_common.pg_live_suite.scratch_schema`), whose tables are built from the models
and which is dropped after. It holds another reservation's rows on every layer and its
allocations, asserted unchanged after every test.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.schemas.wiring_settle import WiringRowSettleRequest
from app.services import wiring_settle
from app.services.wiring_claim import WiringRowClaims
from app.services.wiring_settle import CLAIMED, SettleRefused, settle_token, settle_wiring_row
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._settle_stage import KINDS, REASON, SettleStage

_PG = pg_live_target()
PG_DSN = _PG.dsn
VLAN = 300

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def stage():
    async with scratch_schema(PG_DSN, Base.metadata, "wiring_settle") as schema:
        engine = create_async_engine(
            PG_DSN,
            connect_args={
                "server_settings": {
                    "search_path": schema,
                    "lock_timeout": "15s",
                    "application_name": schema,
                }
            },
        )
        try:
            await assert_connected_schema(engine, schema)
            live = SettleStage(async_sessionmaker(engine, expire_on_commit=False), VLAN)
            live.app_name = schema
            await live.seed_n1()
            await live.seed_foreign()
            yield live
            assert len(live.foreign_before) == 5
            assert await live.foreign() == live.foreign_before
        finally:
            await engine.dispose()


async def _seen_waiting(stage, task) -> None:
    """Returns once a connection of this test waits on a lock; bounded at 10 seconds."""
    query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
        "AND datname = current_database() AND application_name = :app"
    )
    for _ in range(500):
        async with stage.sessions() as s:
            if await s.scalar(query, {"app": stage.app_name}):
                return
        assert not task.done(), "the second writer ended without waiting for the first"
        await asyncio.sleep(0.02)
    raise AssertionError("the second writer was never seen waiting")


async def _body(stage, rid) -> WiringRowSettleRequest:
    token = settle_token("l2", await stage.read("l2", rid))
    return WiringRowSettleRequest(reason=REASON, settle_token=token)


async def _settle(stage, rid, body, reader, admin=None):
    return await settle_wiring_row(
        uuid.UUID(stage.a), "l2", rid, admin or uuid.uuid4(), body, stage.factory(), reader=reader
    )


def _holding_the_row(locked: asyncio.Event, go_on: asyncio.Event):
    """The first settle to reach its write stops there, with the row locked."""
    real = wiring_settle._write_settled

    async def _write(db, *args):
        if not locked.is_set():
            locked.set()
            await asyncio.wait_for(go_on.wait(), 15)
        await real(db, *args)

    return patch.object(wiring_settle, "_write_settled", _write)


@pytest.mark.parametrize("kind", KINDS)
async def test_an_l2_row_no_channel_drives_is_settled_and_its_number_freed(stage, kind):
    rid, _ = await KINDS[kind](stage)
    await stage.check(held=True)
    resp = await stage.settle("l2", rid)
    assert (resp.status_code, resp.json()["outcome"]) == (200, "settled")
    assert await stage.row(rid) == ("RELEASED", "RELEASED", stage.n1)
    await stage.check(held=False)


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_a_row_with_no_error_is_settled_on_every_layer(stage, layer):
    """`last_error` NULL is compared as a value in the write's own WHERE."""
    await stage.end()
    rid = await stage.layer_row(layer, last_error=None)
    assert (await stage.settle(layer, rid)).status_code == 200
    assert (await stage.read(layer, rid)).status == "RELEASED"


# The row being settled, whether another join that names no number is pending, the numbers
# sent, and what comes of it: the numbers asked for, or the numbers released.
EVERY = [VLAN, VLAN + 1, VLAN + 2, VLAN + 3]
RELEASES = {
    "no_row_names_a_number": ("owed", False, [], {"asked": [VLAN + 1]}),
    "it_is_confirmed": ("owed", False, [VLAN + 1], {"released": EVERY[:2]}),
    "named_numbers_are_confirmed_too": ("owed", False, EVERY[1:], {"released": EVERY[:2]}),
    "the_row_is_such_a_join": ("join", False, [VLAN + 1], {"asked": [VLAN, VLAN + 2, VLAN + 3]}),
    "all_is_confirmed_for_it": ("join", False, EVERY, {"released": EVERY[:2]}),
    "such_a_join_is_beside_it": ("owed", True, [VLAN + 1], {"asked": [VLAN]}),
    "its_own_is_confirmed": ("owed", True, EVERY[:2], {"released": EVERY[:2]}),
}


@pytest.mark.parametrize("case", RELEASES)
async def test_a_settle_releases_its_own_and_the_confirmed_numbers_and_no_other(stage, case):
    """Every case of require_checked_vlans. The reservation holds N1, the next number, which
    no row names, one a FAILED row names, and one an ACTIVE row names."""
    settled, join_beside, sent, expected = RELEASES[case]
    await stage.end()
    held = {VLAN: stage.n1}
    for vlan in EVERY[1:]:
        held[vlan] = await stage.allocation(stage.a, vlan)
    await stage.layer_row("l2", port="owed", vlan_assignment_id=held[VLAN + 2])
    member = {"status": "ACTIVE", "intended": "ACTIVE", "last_error": None}
    await stage.layer_row("l2", port="member", vlan_assignment_id=held[VLAN + 3], **member)
    pending = {"intended": "ACTIVE", "vlan_assignment_id": uuid.UUID(int=0)}
    if join_beside:
        await stage.layer_row("l2", port="joining", **pending)
    rid = await stage.layer_row("l2", **(pending if settled == "join" else {}))

    resp = await stage.settle("l2", rid, checked_vlan_ids=sent)

    if "asked" in expected:
        assert (resp.status_code, resp.json()["detail"]["vlan_ids"]) == (409, expected["asked"])
        assert (await stage.read("l2", rid)).status == "FAILED"
    else:
        assert resp.status_code == 200, resp.text
    released = [vlan for vlan in EVERY if await stage.va_status(held[vlan]) == "RELEASED"]
    assert released == expected.get("released", [])
    assert {vlan for _, _, vlan in stage.driven} == set(released)


async def test_two_admins_at_once_settle_a_row_once(stage):
    await stage.end()
    rid = await stage.layer_row("l2")
    first_admin, second_admin = uuid.uuid4(), uuid.uuid4()
    locked, go_on = asyncio.Event(), asyncio.Event()
    answers = []

    async def _both(reader):
        body = await _body(stage, rid)
        with _holding_the_row(locked, go_on):
            first = asyncio.create_task(_settle(stage, rid, body, reader, first_admin))
            await asyncio.wait_for(locked.wait(), 10)
            second = asyncio.create_task(_settle(stage, rid, body, reader, second_admin))
            await _seen_waiting(stage, second)
            go_on.set()
            answers.extend(await asyncio.gather(first, second))

    with patch.object(stage, "_execute", _counting(stage)):
        await stage._run([], _both)
    assert [a["outcome"] for a in answers] == ["settled", "already_settled"]
    text_stored = await stage.last_error(rid)
    assert str(first_admin) in text_stored and str(second_admin) not in text_stored
    assert stage.deletes == 2, "one delete_vlan per switch N1 was created on"
    await stage.check(held=False)


def _counting(stage):
    real, stage.deletes = stage._execute, 0

    def _execute(driver_path, action, context, **kwargs):
        stage.deletes += action == "delete_vlan"
        return real(driver_path, action, context, **kwargs)

    return _execute


async def test_a_settle_that_waits_for_a_claim_is_refused(stage):
    """The claim's stamp is written and not yet committed when the settle asks for the row."""
    await stage.end()
    rid = await stage.layer_row("l2")
    until = datetime.now(timezone.utc) + timedelta(minutes=5)
    before = await stage.read("l2", rid)

    async def _claim_then_settle(reader):
        body = await _body(stage, rid)
        async with stage.sessions() as holder:
            row = await holder.get(L2PortAssignment, rid)
            row.claimed_until = until
            await holder.flush()
            settle = asyncio.create_task(_settle(stage, rid, body, reader))
            await _seen_waiting(stage, settle)
            await holder.commit()
        with pytest.raises(SettleRefused) as refused:
            await settle
        assert (refused.value.status_code, refused.value.detail) == (409, CLAIMED)

    assert await stage._run([], _claim_then_settle) == []
    row = await stage.read("l2", rid)
    assert (row.status, row.last_error, row.claimed_until) == ("FAILED", before.last_error, until)
    assert await stage.n1_status() == "ACTIVE"


async def test_a_claim_that_waits_for_a_settle_finds_nothing_to_drive(stage):
    await stage.end()
    rid = await stage.layer_row("l2")
    locked, go_on = asyncio.Event(), asyncio.Event()
    claims = WiringRowClaims()

    async def _claim():
        async with stage.sessions() as db:
            return await claims.claim(db, L2PortAssignment, rid, intended="RELEASED")

    async def _settle_then_claim(reader):
        with _holding_the_row(locked, go_on):
            settle = asyncio.create_task(_settle(stage, rid, await _body(stage, rid), reader))
            await asyncio.wait_for(locked.wait(), 10)
            claim = asyncio.create_task(_claim())
            await _seen_waiting(stage, claim)
            go_on.set()
            assert (await settle)["outcome"] == "settled"
            assert await claim is False

    await stage._run([], _settle_then_claim)
    assert claims.lost == {rid} and not claims.held
    row = await stage.read("l2", rid)
    assert (row.status, row.claimed_until) == ("RELEASED", None)
