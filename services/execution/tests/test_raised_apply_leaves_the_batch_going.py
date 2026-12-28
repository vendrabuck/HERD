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
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from app.database import Base
from app.services import nats_consumer
from app.services.wiring.upstream import TransientUpstreamError
from app.services.wiring_claim import WiringRowClaims
from app.services.wiring_retry_service import (
    RESERVATION_APPLY_FAILED_ACTION,
    RESERVATION_UPSTREAM_FAILED_ACTION,
    SUPERSEDED_RELEASE_FAILED_ACTION,
    _unchanged_rows,
)
from herd_common.logging import JSONFormatter
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._raised_apply_stage import (
    A2_VLAN,
    B2_VLAN,
    FAULTS,
    P1,
    P4,
    V_VLAN,
    RaisedApplyStage,
)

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
    # A row the pass started a join on is not one left as loaded.
    assert stats["skipped_error"] == 1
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


async def _frozen_a_with_a_removal(stage) -> uuid.UUID:
    """A removal is all a pass drives for A, which is frozen."""
    owed = await stage.failed_row(stage.a, stage.s1, "0/0/6", "RELEASED", stage.va_x)
    await stage.freeze()
    return owed


async def test_when_the_apply_and_the_check_both_raise_the_apply_s_is_recorded(stage, caplog):
    await _frozen_a_with_a_removal(stage)
    real = nats_consumer._apply_l2_memberships

    async def _apply(res_str, *args, **kwargs):
        if res_str == stage.a:
            raise KeyError("apply")
        return await real(res_str, *args, **kwargs)

    async def _check(*_args):
        raise TransientUpstreamError("check")

    with (
        patch.object(nats_consumer, "_apply_l2_memberships", new=_apply),
        patch.object(nats_consumer, "_release_reservation_orphaned_allocations", new=_check),
    ):
        stats = await stage.tick(*stage.wired)
    assert (stats["skipped_error"], stats["skipped_upstream"]) == (1, 0)
    (record,) = [
        r for r in caplog.records if getattr(r, "action", None) == RESERVATION_APPLY_FAILED_ACTION
    ]
    assert (record.reservation_id, record.error_class) == (stage.a, "KeyError")


async def test_a_cancellation_during_a_frozen_reservation_s_check_ends_the_tick(stage):
    owed = await _frozen_a_with_a_removal(stage)

    async def _cancelled(*_args):
        raise asyncio.CancelledError

    with patch.object(nats_consumer, "_release_reservation_orphaned_allocations", new=_cancelled):
        with pytest.raises(asyncio.CancelledError):
            await stage.tick(*stage.wired)
    assert (await stage.get(owed)).status == "RELEASED"
    assert (await stage.get(stage.b_owed)).status == "FAILED"


@pytest.mark.parametrize(
    ("changed", "unchanged"),
    [
        ({}, True),
        ({"attempts": 3}, False),
        ({"last_error": "another"}, False),
        ({"status": "ACTIVE"}, False),
    ],
)
def test_a_row_is_left_as_loaded_only_with_its_status_attempts_and_reason(changed, unchanged):
    row_id, other_id, lost_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    loaded = {"status": "FAILED", "attempts": 2, "last_error": "boom"}
    snapshot = {row_id: ("a", 2, "boom"), other_id: ("b", 2, "boom"), lost_id: ("a", 2, "boom")}
    by_id = {
        row_id: SimpleNamespace(**{**loaded, **changed}),
        other_id: SimpleNamespace(**loaded),
        lost_id: SimpleNamespace(**loaded),
    }
    claims = WiringRowClaims()
    claims.lost.add(lost_id)
    assert _unchanged_rows("a", snapshot, by_id, claims) == ({row_id} if unchanged else set())


# --- a join that may have landed keeps its number ---


@pytest.mark.parametrize("freeze", [False, True], ids=["live", "frozen"])
@pytest.mark.parametrize("names", ["released", "none"])
async def test_a_tick_keeps_the_number_of_a_join_it_could_not_record(stage, names, freeze):
    """Another row of the same reservation left the allocation the join used in the same pass."""
    await stage.seed_landed_join(names)
    with stage.unrecorded_join(freeze=freeze):
        await stage.tick(*stage.wired)
    await stage.check_the_landed_join_keeps_its_number()
    await stage.check_the_rest_of_the_batch()


@pytest.mark.parametrize("freeze", [False, True], ids=["live", "frozen"])
@pytest.mark.parametrize("names", ["released", "none"])
async def test_a_manual_retry_keeps_the_number_of_a_join_it_could_not_record(
    stage, names, freeze, monkeypatch
):
    await stage.seed_landed_join(names)
    with stage.unrecorded_join(freeze=freeze):
        resp = await _post_retry(stage, monkeypatch)
    assert resp.status_code == 500
    await stage.check_the_landed_join_keeps_its_number()
    await _check_only_a_was_touched(stage)


async def test_every_reservation_whose_apply_raised_keeps_the_numbers_of_its_joins(stage):
    await stage.seed_landed_join("none")
    await stage.seed_second_raising_reservation()
    with stage.unrecorded_join(also=(stage.b,)):
        stats = await stage.tick(*stage.wired)
    assert stats["superseded"] == 2
    assert {("add_to_vlan", P1, V_VLAN), ("add_to_vlan", P4, B2_VLAN)} <= set(stage.drives)
    assert (await stage.get(stage.b2_owed)).status == "RELEASED"
    await stage.check_kept((stage.va_v, V_VLAN), (stage.va_b2, B2_VLAN))
    for va in (stage.va_a2, stage.va_c):
        assert await stage.va_status(va) == "RELEASED"


async def test_a_raised_apply_keeps_the_number_of_the_join_it_started_and_no_other(stage):
    """A joins on S1 and on S2; the record of the first one driven raises, and either
    switch may come first. The allocation of the join that was not started is held only by
    a row that names it."""
    await stage.seed_landed_join("none")
    await stage.seed_second_component()
    with stage.unrecorded_join():
        stats = await stage.tick(*stage.wired, (stage.s2, P1))
    assert stats["superseded"] == 2
    (add,) = [d for d in stage.drives if d[0] == "add_to_vlan" and d[1] == P1]
    if add[2] == V_VLAN:
        await stage.check_kept((stage.va_v, V_VLAN))
        assert await stage.va_status(stage.va_a2) == "RELEASED"
    else:
        await stage.check_kept((stage.va_a2, A2_VLAN))
        assert (await stage.get(stage.v_owed)).status == "FAILED"
        assert await stage.va_status(stage.va_v) == "ACTIVE"
    await stage.check_the_rest_of_the_batch()


async def test_a_frozen_reservation_s_check_keeps_the_number_of_an_unrecorded_join(stage):
    """Also when the join's claim has expired: the row names the allocation."""
    await stage.seed_landed_join("none")
    with stage.unrecorded_join(freeze=True, claim_expires=True):
        await stage.tick(*stage.wired)
    await stage.check_the_landed_join_keeps_its_number()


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


@pytest.mark.parametrize(
    ("in_the_apply", "in_the_release", "status"),
    [(TransientUpstreamError, RuntimeError, 503), (RuntimeError, TransientUpstreamError, 500)],
)
async def test_the_manual_retry_answers_the_apply_s_exception_when_the_release_raises_too(
    stage, in_the_apply, in_the_release, status, monkeypatch, caplog
):
    async def _apply(*_args, **_kwargs):
        raise in_the_apply("apply")

    async def _release(*_args, **_kwargs):
        raise in_the_release("release password=hunter2")

    with (
        patch.object(nats_consumer, "_apply_l2_memberships", new=_apply),
        patch.object(nats_consumer, "_release_orphaned_allocations", new=_release),
    ):
        resp = await _post_retry(stage, monkeypatch)
    assert resp.status_code == status
    (record,) = [
        r for r in caplog.records if getattr(r, "action", None) == SUPERSEDED_RELEASE_FAILED_ACTION
    ]
    assert (record.error_class, record.allocation_count) == (in_the_release.__name__, 1)
    assert "hunter2" not in JSONFormatter("execution").format(record)


async def test_a_failed_upstream_read_leaves_no_superseded_allocation_out(stage, monkeypatch):
    """It falls before any join is started, so no row but the owed one names V, and that one
    keeps it."""

    async def _down(_template_id):
        raise TransientUpstreamError("inventory answered 500")

    await stage.seed_landed_join("none")
    with patch.object(stage, "_template", new=_down):
        resp = await _post_retry(stage, monkeypatch)
    assert resp.status_code == 503
    assert not [d for d in stage.drives if d[0] == "add_to_vlan"]
    assert await stage.va_status(stage.va_a2) == "RELEASED"
    assert (await stage.get(stage.v_owed)).status == "FAILED"
    assert await stage.va_status(stage.va_v) == "ACTIVE"
    assert await stage.va_status(stage.va_d) == "ACTIVE"


async def test_a_cancellation_during_the_manual_retry_s_release_goes_on(stage):
    async def _apply(*_args, **_kwargs):
        raise RuntimeError("apply")

    async def _release(*_args, **_kwargs):
        raise asyncio.CancelledError

    with (
        patch.object(nats_consumer, "_apply_l2_memberships", new=_apply),
        patch.object(nats_consumer, "_release_orphaned_allocations", new=_release),
        pytest.raises(asyncio.CancelledError),
    ):
        await stage.manual_retry(*stage.wired)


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
    assert (stats["skipped_error"], stats["skipped_upstream"], stats["still_failed"]) == (1, 2, 4)
    actions = {
        (r.reservation_id, r.action)
        for r in caplog.records
        if "wiring retry tick" in r.getMessage()
    }
    assert actions == {
        (stage.a, RESERVATION_APPLY_FAILED_ACTION),
        (stage.b, RESERVATION_UPSTREAM_FAILED_ACTION),
    }
