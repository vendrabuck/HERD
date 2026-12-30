"""A retry pass never writes its judgment on a wiring row that was written since it read the
row (WIRE-CLAIM-12, issue #2577), on each layer.

The pass reads its rows, then the fork. A save made in between read a newer fork: when the
link it asks for failed again, its row is the only record that the link is wanted, and it can
hold the very values it had. So the pass compares the row's revision.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.services import wiring_retry_service
from app.services.wiring_claim import WiringRowClaims, settle_guard
from app.services.wiring_settle import SETTLE_MODELS
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._older_fork_stage import BUILD, LAYERS, LayerStage
from tests._one_pass_stage import RETRY

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Sessions = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(params=LAYERS)
async def stage(request):
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield LayerStage(Sessions, request.param)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


# --- through the real passes ---


@pytest.mark.parametrize("by_hand", [False, True], ids=["a_tick", "a_manual_retry"])
@pytest.mark.parametrize("saves", [(True,), (False, True)], ids=["kept", "dropped_and_put_back"])
async def test_a_build_a_newer_save_still_wants_stays_a_build(stage, saves, by_hand):
    """Dropped and put back, the row holds the same status, direction, attempts, and reason
    again; only its revision tells."""
    with stage.switches():
        row = await stage.two_failed_builds()
        before = await stage.read(row)
        await stage.retry_beside(*saves, by_hand=by_hand)
        after = await stage.read(row)
        assert (after.status, after.intended) == ("FAILED", "ACTIVE")
        assert after.revision > before.revision
        if saves == (False, True):
            assert stage.values(after) == stage.values(before)
        assert await stage.stamped()

        stage.answers = {}
        await stage.retry()
        (built,) = await stage.live()
        assert (built.id, built.status) == (row, "ACTIVE")
        assert stage.builds() == [BUILD[stage.layer]]


@pytest.mark.parametrize("by_hand", [False, True], ids=["a_tick", "a_manual_retry"])
async def test_a_build_no_newer_save_wrote_is_settled(stage, by_hand):
    """As before: the pass turns it into a removal, or releases it when no switch was asked."""
    with stage.switches():
        row = await stage.two_failed_builds()
        await stage.retry_beside(by_hand=by_hand)
        after = await stage.read(row)
        assert after.intended == "RELEASED"
        stage.answers, stage.wanted = {}, ()
        await stage.retry()
        assert await stage.live() == []
        assert stage.builds() == []


async def test_a_pin_with_no_routes_a_newer_save_wrote_is_not_released():
    """The fork has the switch and its configuration names no route, so the pass would release
    a pin that never applied one (WIRE-L3-4); a save has recorded a failure on it since."""
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    stage = LayerStage(Sessions, "l3")
    try:
        with stage.switches():
            model = SETTLE_MODELS["l3"]
            async with Sessions() as s:
                pin = model(
                    reservation_id=uuid.UUID(stage.a),
                    device_id=uuid.UUID(stage.s1),
                    routes=[],
                    status="FAILED",
                    intended="ACTIVE",
                    attempts=1,
                    last_error="refused",
                )
                s.add(pin)
                await s.commit()
            for written in (True, False):
                stage.configured = None
                stage.wanted = ("the link",)
                real = stage._reader

                def _reader(written=written, real=real):
                    async def _config(_device):
                        if written:
                            async with Sessions() as s:
                                await s.execute(update(model).values(last_error="refused"))
                                await s.commit()
                        return None

                    reader = real()
                    reader._tables["latest_config"] = _config
                    return reader

                stage._reader = _reader
                await stage.retry()
                stage._reader = real
                assert (await stage.read(pin.id)).status == ("FAILED" if written else "RELEASED")
    finally:
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)


@pytest.mark.parametrize("written", [True, False])
@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_removal_written_since_is_not_judged_superseded(layer, written):
    """The rule of WIRE-LEDGER-16 is asked only of a row that is as the pass loaded it."""
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    stage = LayerStage(Sessions, layer)
    model, judge, reattempt = {
        "l1": (SETTLE_MODELS["l1"], "supersede_release_if_reclaimed", "_reattempt_rows"),
        "l2": (SETTLE_MODELS["l2"], "supersede_l2_release_if_reclaimed", "_reattempt_l2_rows"),
    }[layer]
    where = {
        "l1": {"port_a": "p1", "port_b": "p2"},
        "l2": {"port": "p1", "vlan_assignment_id": uuid.uuid4()},
    }[layer]
    try:
        async with Sessions() as s:
            row = model(
                reservation_id=uuid.UUID(stage.a),
                switch_device_id=uuid.UUID(stage.s1),
                status="FAILED",
                intended="RELEASED",
                attempts=1,
                last_error="refused",
                **where,
            )
            s.add(row)
            await s.commit()
        if written:
            async with Sessions() as s:
                await s.execute(update(model).values(last_error="refused"))
                await s.commit()
        asked = AsyncMock(return_value=False)
        stage.answers = {(RETRY, "login"): "refused"}
        with stage.switches(), patch.object(wiring_retry_service, judge, new=asked):
            await getattr(wiring_retry_service, reattempt)(
                [row], stage.factory(), ctx=stage._reader()
            )
        assert asked.await_count == (0 if written else 1)
    finally:
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)


# --- the guard ---


async def _by_statement(stage, s, row):
    await s.execute(update(type(row)).where(type(row).id == row.id).values(status="FAILED"))


async def _by_the_session(stage, s, row):
    loaded = await s.get(type(row), row.id)
    loaded.attempts += 1
    await s.flush()
    assert loaded.revision == row.revision + 1  # read back, not left to be loaded later
    loaded.attempts -= 1


async def _by_a_claim_given_back(stage, s, row):
    claims = WiringRowClaims()
    assert await claims.claim(s, type(row), row.id, intended="ACTIVE")
    await claims.give_back(s, type(row), row.id)


@pytest.mark.parametrize("write", [_by_statement, _by_the_session, _by_a_claim_given_back, None])
async def test_a_settle_is_refused_after_any_write(stage, write, caplog):
    """Each leaves every other value as it was. The row joins no list of the pass: nobody holds
    it, so it reads back by its status."""
    caplog.set_level("INFO")
    with stage.switches():
        row = await stage.read(await stage.two_failed_builds())
    if write is not None:
        async with Sessions() as s:
            await write(stage, s, row)
            await s.commit()
    assert stage.values(await stage.read(row.id)) == stage.values(row)
    claims = WiringRowClaims()
    async with Sessions() as s, settle_guard(s, row, claims) as writable:
        assert writable == (write is None)
    assert claims.lost == set()
    lines = [
        r for r in caplog.records if getattr(r, "action", "") == "wiring_row_written_since_read"
    ]
    assert len(lines) == (write is not None)


async def test_a_row_another_pass_holds_is_lost_as_before(stage):
    with stage.switches():
        row = await stage.read(await stage.two_failed_builds())
    async with Sessions() as s:
        until = datetime.now(timezone.utc) + timedelta(minutes=1)
        await s.execute(update(type(row)).values(claimed_until=until))
        await s.commit()
    claims = WiringRowClaims()
    async with Sessions() as s, settle_guard(s, row, claims) as writable:
        assert not writable
    assert claims.lost == {row.id}


def test_no_answer_of_the_service_shows_the_revision():
    from app.main import app

    assert "revision" not in str(app.openapi()["components"]["schemas"])
