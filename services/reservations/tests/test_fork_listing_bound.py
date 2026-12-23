"""The sweep's active-fork listing ends by itself (issue #1991, RES-FORK-15).

`_fetch_active_forks` asks cabling for at most `LIST_WALK_MAX_PAGES` (200) pages, and
`_run_fork_archive_reconcile` waits at most `ACTIVE_FORK_LISTING_DEADLINE_SECONDS`
for it. Either limit reached is a failed listing: the tick's fork reconcile is
skipped and logged with `action` `fork_reconcile_fetch_failed`, never run against
part of the ACTIVE set, and the sweep's next step still runs.

Nothing between the background function and the network is patched: respx answers
cabling's `GET /internal/forks`. Every fake cabling has a hard stop (a request past
the bound, or a wait past a few seconds, raises `_PeerHardStop`, which is not an
`Exception` and so is caught by nothing in the sweep), so a missing limit fails the
test instead of hanging it.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from app.config import settings
from app.database import Base, engine
from app.models.fork_wiring_ledger import ForkWiringLedger
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.tasks import expiration
from app.tasks.expiration import _run_fork_archive_reconcile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

CAB = settings.cabling_service_url
BOUND = 200  # RES-FORK-15's page bound, written out so a change of it fails here.
LIMIT = 200
HARD_STOP_SECONDS = 10.0


class _PeerHardStop(BaseException):
    """Raised by a fake cabling past its hard stop; no handler in the sweep catches it."""


class _StopLoop(BaseException):
    """Raised by the patched sleep to end `expiration_loop` after one tick."""


def _full_page(skip: int = 0) -> dict:
    return {
        "forks": [
            {"reservation_id": f"00000000-0000-0000-0000-{i:012d}", "latest_fork_version": 1}
            for i in range(skip, skip + LIMIT)
        ]
    }


@pytest.fixture
async def app_tables():
    """The service's tables on app.database's engine, for the one test whose listing
    is read and so reaches the reservation lookup."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
def network(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "internal-token-1991")
    with respx.mock(assert_all_called=False) as router:
        yield router


def _endless_cabling(network) -> list[httpx.Request]:
    """A cabling that answers a full page of forks not listed before, with no `total`,
    forever; request BOUND + 1 raises _PeerHardStop."""
    seen: list[httpx.Request] = []

    def page(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) > BOUND:
            raise _PeerHardStop(f"request {len(seen)} for the active forks")
        return httpx.Response(200, json=_full_page(int(request.url.params["skip"])))

    network.get(url__startswith=f"{CAB}/internal/forks").mock(side_effect=page)
    return seen


def _fetch_failures(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.__dict__.get("action") == "fork_reconcile_fetch_failed"]


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_an_endless_listing_skips_the_tick_reconcile_after_the_bound(network, caplog):
    """RES-FORK-15: a cabling whose listing never ends gets exactly BOUND requests;
    the tick then logs `fork_reconcile_fetch_failed` for the `list_unended` refusal
    and archives, heals, and creates nothing (no POST reaches cabling)."""
    seen = _endless_cabling(network)
    writes = network.route(method="POST").mock(return_value=httpx.Response(200, json={}))
    caplog.set_level(logging.ERROR, logger="app.tasks.expiration")

    await _run_fork_archive_reconcile()

    assert len(seen) == BOUND
    assert [int(r.url.params["skip"]) for r in seen] == [p * LIMIT for p in range(BOUND)]
    assert writes.call_count == 0
    [failure] = _fetch_failures(caplog)
    assert failure.exc_info[1].reason == "list_unended"


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_listing_past_its_deadline_skips_the_tick_reconcile(network, caplog):
    """Issue #1991: the page bound caps requests, not time. A cabling that does not
    answer within the tick's deadline (shortened here to 0.2 seconds) is cancelled
    and logged as a failed listing (`TimeoutError`), and nothing is written. With the
    deadline removed, the fake's wait ends in _PeerHardStop after HARD_STOP_SECONDS."""

    async def stalled(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(HARD_STOP_SECONDS)
        raise _PeerHardStop("the listing was awaited past its deadline")

    network.get(url__startswith=f"{CAB}/internal/forks").mock(side_effect=stalled)
    writes = network.route(method="POST").mock(return_value=httpx.Response(200, json={}))
    caplog.set_level(logging.ERROR, logger="app.tasks.expiration")

    with patch.object(expiration, "ACTIVE_FORK_LISTING_DEADLINE_SECONDS", 0.2):
        await _run_fork_archive_reconcile()

    assert writes.call_count == 0
    [failure] = _fetch_failures(caplog)
    assert isinstance(failure.exc_info[1], TimeoutError)
    assert "TimeoutError" in failure.getMessage()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_listing_inside_its_deadline_is_read(network, caplog, app_tables):
    """The control: a listing that answers inside the deadline is read whole and no
    failure is logged; the one fork listed is unknown here, so it is only warned
    about."""

    async def prompt(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        return httpx.Response(
            200,
            json={
                "forks": [
                    {
                        "reservation_id": "00000000-0000-0000-0000-000000000001",
                        "latest_fork_version": 1,
                    }
                ],
                "total": 1,
            },
        )

    listing = network.get(url__startswith=f"{CAB}/internal/forks").mock(side_effect=prompt)
    caplog.set_level(logging.INFO, logger="app.tasks.expiration")
    expiration._unknown_reservation_warned.clear()
    try:
        await _run_fork_archive_reconcile()
    finally:
        expiration._unknown_reservation_warned.clear()

    assert listing.call_count == 1
    assert _fetch_failures(caplog) == []
    assert "fork_reconcile_unknown_reservation" in [
        r.__dict__.get("action") for r in caplog.records
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_the_sweep_tick_runs_its_next_step_after_an_endless_listing(network, caplog):
    """RES-FORK-15 through `expiration_loop`: one tick whose fork reconcile meets the
    endless cabling still runs the pending-prune step after it, and reaches its sleep;
    the other steps are faked (they need a database), the reconcile is the real one."""
    seen = _endless_cabling(network)
    ran: list[str] = []

    def step(name):
        async def run():
            ran.append(name)

        return run

    caplog.set_level(logging.ERROR, logger="app.tasks.expiration")
    with (
        patch.object(expiration, "_run_expiration_cycle", new=step("expiration")),
        patch.object(expiration, "_run_reminder_cycle", new=step("reminder")),
        patch.object(expiration, "_run_pending_prune_reconcile", new=step("prune")),
        patch.object(expiration.asyncio, "sleep", new=AsyncMock(side_effect=_StopLoop())),
    ):
        with pytest.raises(_StopLoop):
            await expiration.expiration_loop(interval_seconds=7)

    assert len(seen) == BOUND
    assert sorted(ran) == ["expiration", "prune", "reminder"]
    assert len(_fetch_failures(caplog)) == 1


def test_the_listing_deadline_is_60_seconds():
    """RES-FORK-15 states the deadline: 60 seconds, the default tick interval."""
    assert expiration.ACTIVE_FORK_LISTING_DEADLINE_SECONDS == 60.0


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_listing_that_repeats_its_first_page_skips_the_tick_reconcile(network, caplog):
    """RES-FORK-15 (issue #2021): a cabling that answers its first page for every `skip`
    with a `total` of two pages. The tick logs `fork_reconcile_fetch_failed` for the
    `list_repeated` refusal after two requests and archives, heals, and creates nothing;
    it used to run all three against the first page's forks as the whole ACTIVE set."""
    listing = network.get(url__startswith=f"{CAB}/internal/forks").mock(
        return_value=httpx.Response(200, json={**_full_page(), "total": 2 * LIMIT})
    )
    writes = network.route(method="POST").mock(return_value=httpx.Response(200, json={}))
    caplog.set_level(logging.ERROR, logger="app.tasks.expiration")

    await _run_fork_archive_reconcile()

    assert listing.call_count == 2
    assert writes.call_count == 0
    [failure] = _fetch_failures(caplog)
    assert failure.exc_info[1].reason == "list_repeated"


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_page_without_the_forks_key_does_nothing_this_tick_and_the_next_tick_runs(
    network, caplog, app_tables
):
    """RES-FORK-15 (issue #2021): page 1 lists an ended reservation's fork and an ACTIVE
    one behind its ledger; page 2, which holds a second ACTIVE reservation's fork, comes
    without its `forks` key. That tick archives, heals, and creates nothing: read as an
    empty page it would have archived and healed off page 1 and asked cabling to create
    the fork page 2 holds. The next tick reads both pages and does the owed work."""
    now = datetime.now(timezone.utc)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    ended, behind, on_page_2 = (uuid.uuid4() for _ in range(3))
    async with sessions() as db:
        for rid, status in (
            (ended, ReservationStatus.COMPLETED),
            (behind, ReservationStatus.ACTIVE),
            (on_page_2, ReservationStatus.ACTIVE),
        ):
            db.add(
                Reservation(
                    id=rid,
                    user_id=uuid.uuid4(),
                    owner_name="owner",
                    device_ids=[str(uuid.uuid4())],
                    topology_id=uuid.uuid4(),
                    topology_type=TopologyType.PHYSICAL,
                    purpose="t",
                    start_time=now - timedelta(hours=1),
                    end_time=now + timedelta(hours=2),
                    status=status,
                )
            )
        await db.commit()

    async def staged() -> set[uuid.UUID]:
        async with sessions() as db:
            return set((await db.execute(select(ForkWiringLedger.reservation_id))).scalars())

    def entry(rid: uuid.UUID) -> dict:
        return {"reservation_id": str(rid), "latest_fork_version": 1}

    page_1 = {
        "forks": [entry(ended), entry(behind), *_full_page()["forks"][2:]],
        "total": LIMIT + 1,
    }
    page_2: dict = {"total": LIMIT + 1}
    network.get(url__startswith=f"{CAB}/internal/forks").mock(
        side_effect=lambda request: httpx.Response(
            200, json=page_1 if request.url.params["skip"] == "0" else page_2
        )
    )
    writes = network.route(method="POST").mock(return_value=httpx.Response(200, json={}))
    caplog.set_level(logging.ERROR, logger="app.tasks.expiration")

    try:
        await _run_fork_archive_reconcile()
        assert writes.call_count == 0
        assert await staged() == set()
        [failure] = _fetch_failures(caplog)
        assert failure.exc_info[1].reason == "wrong_field"

        page_2["forks"] = [entry(on_page_2)]
        await _run_fork_archive_reconcile()
    finally:
        expiration._unknown_reservation_warned.clear()

    assert [str(c.request.url) for c in writes.calls] == [f"{CAB}/internal/forks/{ended}/archive"]
    assert await staged() == {behind, on_page_2}
    assert len(_fetch_failures(caplog)) == 1
