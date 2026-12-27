"""An exception raised while the L2 retry applies one reservation stops that reservation
alone, and the allocations of superseded rows are released all the same (issue #2232,
WIRE-RETRY-26).

Before, any exception but a TransientUpstreamError ended the tick's L2 batch at the row it
met: the reservations after it were not driven, and the allocation of a row the pass had
settled as superseded stayed ACTIVE with no member, on a row no later tick selects.

The staged batch lives in _raised_apply_stage.py, which the live-Postgres suite runs too.
"""

import asyncio
import functools
from unittest.mock import patch

import pytest
from app.database import Base
from app.services import nats_consumer
from app.services.wiring.upstream import TransientUpstreamError
from app.services.wiring_retry_service import (
    RESERVATION_APPLY_FAILED_ACTION,
    RESERVATION_UPSTREAM_FAILED_ACTION,
)
from herd_common.logging import JSONFormatter
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._raised_apply_stage import FAULTS, RaisedApplyStage

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture
async def stage():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    staged = RaisedApplyStage(TestSessionLocal)
    await staged.seed_batch()
    yield staged
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.mark.parametrize("fault", FAULTS)
async def test_a_tick_applies_the_other_reservations_past_a_raised_apply(stage, fault):
    with stage.raising(fault):
        stats = await stage.tick(*stage.wired)

    await stage.check_the_row_that_raised(fault)
    await stage.check_a_s_other_rows()
    await stage.check_the_rest_of_the_batch()
    counts = ("rows_due", "rows_retried", "released", "reconnected", "superseded", "still_failed")
    assert [stats[k] for k in counts] == [6, 6, 1, 1, 2, 2]
    # A row its own record wrote is not one left as loaded.
    assert stats["skipped_error"] == {"lost_rounds": 2, "undo_error": 1}[fault]
    assert stats["skipped_upstream"] == 0


@pytest.mark.parametrize("fault", FAULTS)
async def test_the_raised_apply_is_logged_once_by_class_name(stage, fault, caplog):
    with stage.raising(fault):
        stats = await stage.tick(*stage.wired)
    lines = [r for r in caplog.records if "wiring retry tick" in r.getMessage()]
    (record,) = lines
    assert (record.action, record.reservation_id, record.layer, record.error_class) == (
        RESERVATION_APPLY_FAILED_ACTION,
        stage.a,
        "l2",
        FAULTS[fault],
    )
    assert record.rows_unchanged == stats["skipped_error"]
    formatted = JSONFormatter("execution").format(record)
    assert "hunter2" not in formatted and "concurrent writer" not in formatted


async def test_the_next_tick_leaves_the_claimed_row_and_drives_the_reservation_s_others(stage):
    """The row whose record raised keeps the pass's drive claim until it expires."""
    with stage.raising("lost_rounds"):
        await stage.tick(*stage.wired)
    before = await stage.written(stage.raised)
    stats = await stage.tick(*stage.wired)
    assert (stats["rows_due"], stats["reconnected"], stats["skipped_error"]) == (1, 1, 0)
    assert (await stage.get(stage.a_next)).status == "ACTIVE"
    assert await stage.written(stage.raised) == before


async def test_an_exception_from_a_frozen_reservation_s_check_is_contained_too(stage, caplog):
    """The reservation-wide allocation check runs after a frozen reservation's apply
    (WIRE-RETRY-10); what it raises is that reservation's as well."""
    port = "0/0/6"
    owed = await stage.failed_row(stage.a, stage.s1, port, "RELEASED", stage.va_x, age=0)
    await stage.freeze()

    async def _broken(*_args):
        raise RuntimeError("check")

    with patch.object(nats_consumer, "_release_reservation_orphaned_allocations", new=_broken):
        await stage.tick(*stage.wired)
    assert (await stage.get(owed)).status == "RELEASED"
    await stage.check_the_rest_of_the_batch()
    assert await stage.va_status(stage.va_a2) == "RELEASED"
    (record,) = [
        r for r in caplog.records if getattr(r, "action", None) == RESERVATION_APPLY_FAILED_ACTION
    ]
    assert (record.reservation_id, record.error_class) == (stage.a, "RuntimeError")


async def test_a_cancellation_during_an_apply_ends_the_tick(stage):
    before = [await stage.written(row) for row in (stage.b_owed, stage.b_join)]
    with stage._undo_error(asyncio.CancelledError()):
        with pytest.raises(asyncio.CancelledError):
            await stage.tick(*stage.wired)
    assert [await stage.written(row) for row in (stage.b_owed, stage.b_join)] == before


# --- the manual retry ---


async def _post_retry(stage, monkeypatch):
    from app.main import app
    from app.routers import executions as ex_router
    from app.services.wiring_retry_service import reattempt_reservation
    from httpx import ASGITransport, AsyncClient

    answers = []

    async def _call(reader):
        monkeypatch.setattr(ex_router, "make_session_ctx_factory", stage.factory)
        monkeypatch.setattr(
            ex_router,
            "reattempt_reservation",
            functools.partial(reattempt_reservation, reader=reader),
        )
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            answers.append(
                await c.post(
                    f"/internal/reservations/{stage.a}/wiring/retry",
                    headers={"X-Internal-Token": "test-token"},
                )
            )

    await stage._run(stage.wires(*stage.wired), _call)
    return answers[0]


async def _check_only_a_was_touched(stage) -> None:
    """The manual retry of A drives no row of B or C and releases none of their
    allocations."""
    for row in (stage.b_owed, stage.b_join, stage.c_owed):
        assert (await stage.get(row)).status == "FAILED"
    for va in (stage.va_b, stage.va_c, stage.va_d, stage.va_d2):
        assert await stage.va_status(va) == "ACTIVE"


@pytest.mark.parametrize("fault", FAULTS)
async def test_the_manual_retry_route_answers_500_with_the_superseded_allocation_released(
    stage, fault, monkeypatch
):
    """Functional, through POST /internal/reservations/{id}/wiring/retry."""
    with stage.raising(fault):
        resp = await _post_retry(stage, monkeypatch)
    assert (resp.status_code, resp.text) == (500, "Internal Server Error")
    await stage.check_the_row_that_raised(fault)
    await stage.check_a_s_other_rows()
    await _check_only_a_was_touched(stage)


async def test_the_manual_retry_route_answers_503_with_the_superseded_allocation_released(
    stage, monkeypatch
):
    """A failed upstream read in the apply: the answer is as before, and the superseded
    row's allocation is released first here too."""

    async def _down(_template_id):
        raise TransientUpstreamError("inventory answered 500")

    with patch.object(stage, "_template", new=_down):
        resp = await _post_retry(stage, monkeypatch)
    assert (resp.status_code, resp.json()) == (503, {"detail": "Upstream service unavailable"})
    await stage.check_a_s_other_rows()
    await _check_only_a_was_touched(stage)


async def test_the_tick_counts_a_failed_upstream_read_apart_from_a_raised_apply(stage, caplog):
    """Beside A's raised apply, B's fails on an upstream read: each has its own line and
    its own counter."""
    apply = nats_consumer._apply_l2_memberships

    async def _apply(res_str, *args, **kwargs):
        if res_str == stage.b:
            raise TransientUpstreamError("inventory answered 500")
        return await apply(res_str, *args, **kwargs)

    with stage.raising("lost_rounds"), patch.object(nats_consumer, "_apply_l2_memberships", _apply):
        stats = await stage.tick(*stage.wired)
    assert (stats["skipped_error"], stats["skipped_upstream"], stats["still_failed"]) == (2, 2, 4)
    actions = {
        (r.reservation_id, r.action)
        for r in caplog.records
        if "wiring retry tick" in r.getMessage()
    }
    assert actions == {
        (stage.a, RESERVATION_APPLY_FAILED_ACTION),
        (stage.b, RESERVATION_UPSTREAM_FAILED_ACTION),
    }
