"""Unit tests for the fork-on-activation models and POST /internal/forks (issue #25)."""

import asyncio
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.connection import Connection
from app.models.fork import (
    ForkConnection,
    ForkStatus_ACTIVE,
    ForkStatus_ARCHIVED,
    ForkVersion,
    ReservationFork,
)
from app.models.topology import Topology, TopologyVersion
from app.services.fork_save_service import resolve_canvas_wiring
from app.services.fork_save_service import save_fork as _real_save_fork
from app.services.fork_service import create_fork
from app.services.l3_intent import parse_l3_intent
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

INTERNAL_TOKEN = "test-internal-token"

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


async def save_fork(db, fork, canvas_data, member_device_ids, **kwargs):
    """Test convenience wrapper (R3 review fix on 2ade362c changed save_fork's
    signature to take an already-resolved wiring and already-parsed intent,
    since the real caller now resolves and gates BEFORE taking the fork row
    lock). None of the tests in this file exercise L3 intent, so this always
    resolves fresh and parses an always-empty intent."""
    wiring_resolution = await resolve_canvas_wiring(db, canvas_data)
    intended_routes = parse_l3_intent(canvas_data)
    return await _real_save_fork(
        db,
        fork,
        canvas_data=canvas_data,
        member_device_ids=member_device_ids,
        wiring_resolution=wiring_resolution,
        intended_routes=intended_routes,
        **kwargs,
    )


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _internal_token(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", INTERNAL_TOKEN)
    yield


async def _override_get_db() -> AsyncSession:
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _hdr() -> dict:
    return {"X-Internal-Token": INTERNAL_TOKEN}


def test_fork_mutating_routes_load_the_fork_row_for_update():
    """Issue #626: pins that every fork-mutating route loads under FOR UPDATE.

    A code-shape guard, not a behavior test. SQLite (this suite's dialect) never
    emits FOR UPDATE regardless of the flag, so no test in this file can prove the
    row lock actually blocks a concurrent writer; see
    test_fork_restore_save_race_live_pg.py for that proof against real Postgres.
    That live test drives _load_fork directly with for_update=True to control the
    hold window, so it would keep passing even if a future edit quietly dropped
    for_update=True from one of the routes below. This test closes that gap by
    reading each route function's own source and pinning the exact call shape:
    restore, the loose canvas PUT, save, prune-permit, and prune-devices must all load locked,
    while the two GET routes must stay unlocked since they only ever read.
    """
    import inspect

    import app.routes.forks as forks_module

    for fn_name in (
        "restore_fork_version_internal",
        "update_fork_canvas_internal",
        "save_fork_internal",
        "issue_fork_prune_permit_internal",
        "prune_fork_devices_internal",
    ):
        source = inspect.getsource(getattr(forks_module, fn_name))
        assert "for_update=True" in source, (
            f"{fn_name} must load the fork under FOR UPDATE (issue #626)"
        )

    for fn_name in ("get_fork_internal", "get_fork_version_internal"):
        source = inspect.getsource(getattr(forks_module, fn_name))
        assert "for_update=True" not in source, (
            f"{fn_name} is read-only and must not take the row lock"
        )


# --- Model-level tests (Phase 1 schema) ---


@pytest.mark.asyncio
async def test_fork_models_persist():
    """A fork plus its connections and versions round-trip through the models.

    The fork_id FKs declare ondelete=CASCADE, but SQLite does not enforce foreign
    keys without PRAGMA foreign_keys=ON, so the cascade itself is a Postgres-level
    guarantee verified by the migration/integration tests rather than here.
    """
    async with TestSessionLocal() as db:
        reservation_id = uuid.uuid4()
        fork = ReservationFork(
            reservation_id=reservation_id,
            parent_topology_id=uuid.uuid4(),
            parent_version_id=uuid.uuid4(),
            canvas_data={"nodes": [], "edges": []},
            status=ForkStatus_ACTIVE,
        )
        db.add(fork)
        await db.flush()
        db.add(
            ForkConnection(
                fork_id=fork.id,
                device_a_id=uuid.uuid4(),
                port_a="eth0",
                device_b_id=uuid.uuid4(),
                port_b="eth1",
                layer="L1",
                physical_connection_id=uuid.uuid4(),
                created_by="system",
            )
        )
        db.add(ForkVersion(fork_id=fork.id, version_number=1, canvas_data={"nodes": []}))
        await db.commit()

        reloaded = await db.get(ReservationFork, fork.id)
        assert reloaded.reservation_id == reservation_id
        assert reloaded.status == ForkStatus_ACTIVE
        conns = (
            (await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork.id)))
            .scalars()
            .all()
        )
        versions = (
            (await db.execute(select(ForkVersion).where(ForkVersion.fork_id == fork.id)))
            .scalars()
            .all()
        )
        assert len(conns) == 1
        assert conns[0].physical_connection_id is not None
        assert len(versions) == 1
        assert versions[0].version_number == 1


@pytest.mark.asyncio
async def test_fork_connections_unique_endpoints():
    """The (fork, endpoints, layer) unique constraint rejects a duplicate wire."""
    from sqlalchemy.exc import IntegrityError

    async with TestSessionLocal() as db:
        fork = ReservationFork(reservation_id=uuid.uuid4())
        db.add(fork)
        await db.flush()
        da, dbid = uuid.uuid4(), uuid.uuid4()
        for _ in range(2):
            db.add(
                ForkConnection(
                    fork_id=fork.id,
                    device_a_id=da,
                    port_a="p0",
                    device_b_id=dbid,
                    port_b="p1",
                    layer="L1",
                    created_by="system",
                )
            )
        with pytest.raises(IntegrityError):
            await db.commit()


@pytest.mark.asyncio
async def test_fork_versions_unique_number():
    """fork_versions enforces unique (fork_id, version_number)."""
    from sqlalchemy.exc import IntegrityError

    async with TestSessionLocal() as db:
        fork = ReservationFork(reservation_id=uuid.uuid4())
        db.add(fork)
        await db.flush()
        db.add(ForkVersion(fork_id=fork.id, version_number=1))
        db.add(ForkVersion(fork_id=fork.id, version_number=1))
        with pytest.raises(IntegrityError):
            await db.commit()


@pytest.mark.asyncio
async def test_reservation_fork_unique_reservation():
    """Only one fork per reservation_id (the idempotency invariant at the DB level)."""
    from sqlalchemy.exc import IntegrityError

    async with TestSessionLocal() as db:
        rid = uuid.uuid4()
        db.add(ReservationFork(reservation_id=rid))
        db.add(ReservationFork(reservation_id=rid))
        with pytest.raises(IntegrityError):
            await db.commit()


# --- Endpoint tests (Phase 2 fork-on-activation) ---


async def _make_topology_with_version(canvas: dict) -> tuple[uuid.UUID, uuid.UUID]:
    async with TestSessionLocal() as db:
        topo = Topology(name="parent", created_by=uuid.uuid4(), canvas_data=canvas)
        db.add(topo)
        await db.flush()
        version = TopologyVersion(
            topology_id=topo.id,
            version_number=1,
            canvas_data=canvas,
            name="parent",
            created_by=uuid.uuid4(),
        )
        db.add(version)
        await db.commit()
        return topo.id, version.id


@pytest.mark.asyncio
async def test_create_fork_requires_internal_token(client):
    resp = await client.post(
        "/internal/forks",
        json={"reservation_id": str(uuid.uuid4()), "member_device_ids": []},
        headers={"X-Internal-Token": "wrong"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_create_fork_deep_copies_canvas_and_pins_version(client):
    canvas = {"nodes": [{"id": "n1"}], "edges": []}
    topo_id, version_id = await _make_topology_with_version(canvas)
    rid = uuid.uuid4()

    resp = await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": _members(canvas),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["version_number"] == 1

    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        assert fork.canvas_data == canvas
        # Pinned to the parent's current max TopologyVersion (Decision 3 Case B).
        assert fork.parent_version_id == version_id
        assert fork.status == ForkStatus_ACTIVE
        versions = (
            (await db.execute(select(ForkVersion).where(ForkVersion.fork_id == fork.id)))
            .scalars()
            .all()
        )
        assert len(versions) == 1
        assert versions[0].version_number == 1
        assert versions[0].canvas_data == canvas


@pytest.mark.asyncio
async def test_create_fork_is_idempotent(client):
    canvas = {"nodes": [], "edges": []}
    topo_id, _ = await _make_topology_with_version(canvas)
    rid = uuid.uuid4()

    first = await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": _members(canvas),
        },
        headers=_hdr(),
    )
    second = await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": _members(canvas),
        },
        headers=_hdr(),
    )
    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["fork_id"] == second.json()["fork_id"]

    async with TestSessionLocal() as db:
        forks = (
            (await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid)))
            .scalars()
            .all()
        )
        assert len(forks) == 1


@pytest.mark.asyncio
async def test_create_fork_no_topology_creates_empty_fork(client):
    """A fork with no parent topology (explicit POST) gets a null canvas and v1."""
    rid = uuid.uuid4()
    resp = await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "parent_topology_id": None, "member_device_ids": []},
        headers=_hdr(),
    )
    assert resp.status_code == 201
    assert resp.json()["version_number"] == 1
    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        assert fork.canvas_data is None
        assert fork.parent_version_id is None


@pytest.mark.asyncio
async def test_create_fork_snapshots_physical_path(client):
    """A canvas edge between two devices is snapshotted as L1 fork_connections
    along the shortest physical path, each carrying its backing connection id."""
    dev_a, dev_b = uuid.uuid4(), uuid.uuid4()
    async with TestSessionLocal() as db:
        physical = Connection(
            device_a_id=dev_a,
            port_a="eth0",
            device_b_id=dev_b,
            port_b="eth1",
            created_by="admin",
        )
        db.add(physical)
        await db.commit()
        physical_id = physical.id

    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": str(dev_a)}}},
            {"id": "n2", "data": {"device": {"id": str(dev_b)}}},
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
    }
    async with TestSessionLocal() as db:
        topo = Topology(name="t", created_by=uuid.uuid4(), canvas_data=canvas)
        db.add(topo)
        await db.flush()
        db.add(
            TopologyVersion(
                topology_id=topo.id,
                version_number=1,
                canvas_data=canvas,
                name="t",
                created_by=uuid.uuid4(),
            )
        )
        await db.commit()
        topo_id = topo.id

    rid = uuid.uuid4()
    resp = await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": _members(canvas),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 201, resp.text

    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        conns = (
            (await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork.id)))
            .scalars()
            .all()
        )
        assert len(conns) == 1
        c = conns[0]
        assert c.layer == "L1"
        assert {c.device_a_id, c.device_b_id} == {dev_a, dev_b}
        assert c.physical_connection_id == physical_id
        # created_by omitted from the body falls back to the "system" sentinel.
        assert c.created_by == "system"


@pytest.mark.asyncio
async def test_create_fork_threads_created_by(client):
    """The booking user passed as created_by is stamped onto every snapshotted
    fork_connection, instead of the "system" default (issue #134)."""
    dev_a, dev_b = uuid.uuid4(), uuid.uuid4()
    booking_user = str(uuid.uuid4())
    async with TestSessionLocal() as db:
        db.add(
            Connection(
                device_a_id=dev_a,
                port_a="eth0",
                device_b_id=dev_b,
                port_b="eth1",
                created_by="admin",
            )
        )
        await db.commit()

    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": str(dev_a)}}},
            {"id": "n2", "data": {"device": {"id": str(dev_b)}}},
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
    }
    async with TestSessionLocal() as db:
        topo = Topology(name="t", created_by=uuid.uuid4(), canvas_data=canvas)
        db.add(topo)
        await db.flush()
        db.add(
            TopologyVersion(
                topology_id=topo.id,
                version_number=1,
                canvas_data=canvas,
                name="t",
                created_by=uuid.uuid4(),
            )
        )
        await db.commit()
        topo_id = topo.id

    rid = uuid.uuid4()
    resp = await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "created_by": booking_user,
            "member_device_ids": _members(canvas),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 201, resp.text

    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        conns = (
            (await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork.id)))
            .scalars()
            .all()
        )
        assert len(conns) == 1
        assert conns[0].created_by == booking_user


@pytest.mark.asyncio
async def test_create_fork_skips_unreachable_edge(client):
    """An edge whose endpoints have no physical path leaves no fork_connection."""
    dev_a, dev_b = uuid.uuid4(), uuid.uuid4()
    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": str(dev_a)}}},
            {"id": "n2", "data": {"device": {"id": str(dev_b)}}},
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
    }
    async with TestSessionLocal() as db:
        topo = Topology(name="t", created_by=uuid.uuid4(), canvas_data=canvas)
        db.add(topo)
        await db.flush()
        db.add(
            TopologyVersion(
                topology_id=topo.id,
                version_number=1,
                canvas_data=canvas,
                name="t",
                created_by=uuid.uuid4(),
            )
        )
        await db.commit()
        topo_id = topo.id

    rid = uuid.uuid4()
    resp = await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": _members(canvas),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 201
    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        conns = (
            (await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork.id)))
            .scalars()
            .all()
        )
        assert conns == []


# --- IntegrityError-on-commit race (concurrent activation, DB-level idempotency) ---


@pytest.mark.asyncio
async def test_create_fork_returns_winner_on_commit_integrity_error():
    """Two concurrent activations both pass the pre-check and race the insert.

    The unique constraint on reservation_id serializes them: the loser's commit
    raises IntegrityError, and the handler must roll back the loser's partial rows
    (fork, fork_connections, fork_versions) and return the winner's fork, so the
    contract stays idempotent. Simulated deterministically by wrapping the loser's
    commit: the winner lands through an independent session only after the loser's
    pre-check has already run, then the commit raises IntegrityError.
    """
    # Parent topology with one committed edge over a real physical connection, so
    # the loser flushes fork_connections and fork_versions rows that must vanish.
    dev_a, dev_b = uuid.uuid4(), uuid.uuid4()
    async with TestSessionLocal() as db:
        db.add(
            Connection(
                device_a_id=dev_a,
                port_a="eth0",
                device_b_id=dev_b,
                port_b="eth1",
                created_by="admin",
            )
        )
        await db.commit()

    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": str(dev_a)}}},
            {"id": "n2", "data": {"device": {"id": str(dev_b)}}},
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
    }
    topo_id, _ = await _make_topology_with_version(canvas)

    rid = uuid.uuid4()
    state: dict = {"attempts": 0, "winner_id": None}

    async with TestSessionLocal() as db:

        async def racing_commit():
            state["attempts"] += 1
            # The DB aborts the loser's transaction on the constraint violation:
            # its flushed fork/connection/version rows never persist.
            await db.rollback()
            # The concurrent winner commits its fork through an independent
            # session, after the loser's pre-check already found nothing.
            async with TestSessionLocal() as other:
                winner = ReservationFork(reservation_id=rid)
                other.add(winner)
                await other.flush()
                other.add(ForkVersion(fork_id=winner.id, version_number=1))
                await other.commit()
                state["winner_id"] = winner.id
            raise IntegrityError("INSERT", {}, Exception("uq reservation_fork.reservation_id"))

        with patch.object(db, "commit", side_effect=racing_commit):
            fork = await create_fork(
                db,
                reservation_id=rid,
                parent_topology_id=topo_id,
                parent_version_id=None,
                member_device_ids={dev_a, dev_b},
            )

        # The loser returned the winner's row, after exactly one commit attempt
        # (the handler re-queries; it does not retry the insert).
        assert state["attempts"] == 1
        assert fork.id == state["winner_id"]
        assert fork.reservation_id == rid

    async with TestSessionLocal() as db:
        forks = (
            (await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid)))
            .scalars()
            .all()
        )
        assert len(forks) == 1
        assert forks[0].id == state["winner_id"]
        # No partial loser rows: every surviving version belongs to the winner,
        # and the loser's snapshotted fork_connections were rolled back.
        versions = (await db.execute(select(ForkVersion))).scalars().all()
        assert [v.fork_id for v in versions] == [state["winner_id"]]
        conns = (await db.execute(select(ForkConnection))).scalars().all()
        assert conns == []


@pytest.mark.asyncio
async def test_create_fork_reraises_integrity_error_when_no_winner_exists():
    """An IntegrityError with no winning fork row re-raises after rollback.

    The commit can fail on a constraint other than the reservation_id unique (the
    fork_connections or fork_versions uniques share the transaction); then the
    re-query finds nothing and the handler must propagate the original error
    rather than return None or loop.
    """
    rid = uuid.uuid4()
    err = IntegrityError("INSERT", {}, Exception("uq_fork_versions_fork_version"))

    async with TestSessionLocal() as db:

        async def failing_commit():
            raise err

        with patch.object(db, "commit", side_effect=failing_commit):
            with pytest.raises(IntegrityError) as excinfo:
                await create_fork(
                    db,
                    reservation_id=rid,
                    parent_topology_id=None,
                    parent_version_id=None,
                    member_device_ids=set(),
                )
        # The bare raise propagates the original exception instance.
        assert excinfo.value is err

    async with TestSessionLocal() as db:
        forks = (
            (await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid)))
            .scalars()
            .all()
        )
        assert forks == []


@pytest.mark.asyncio
async def test_create_fork_returns_winner_on_flush_integrity_error():
    """A flush-time reservation_id collision is caught and returns the winner (issue #304).

    Postgres checks the reservation_id unique constraint at INSERT (flush), not at
    commit, so on the real concurrent-activation race the loser's IntegrityError
    surfaces at db.flush(), before commit is ever reached. The guarded region must
    cover the flush: the handler rolls back and returns the winner, keeping the
    contract idempotent even when the error never reaches the commit line. Regression
    for the pre-#304 code that wrapped only db.commit() and let this flush error
    escape unhandled.
    """
    rid = uuid.uuid4()
    state: dict = {"attempts": 0, "winner_id": None}

    async with TestSessionLocal() as db:

        async def racing_flush():
            state["attempts"] += 1
            # The DB aborts the loser's transaction on the constraint violation.
            await db.rollback()
            # The concurrent winner commits its fork through an independent session,
            # after the loser's pre-check already found nothing.
            async with TestSessionLocal() as other:
                winner = ReservationFork(reservation_id=rid)
                other.add(winner)
                await other.flush()
                other.add(ForkVersion(fork_id=winner.id, version_number=1))
                await other.commit()
                state["winner_id"] = winner.id
            raise IntegrityError("INSERT", {}, Exception("uq reservation_fork.reservation_id"))

        # No parent topology: create_fork issues no queries before its explicit
        # db.flush(), so the patched flush intercepts only that INSERT, and internal
        # autoflush (which runs on the underlying sync session) is untouched.
        with patch.object(db, "flush", side_effect=racing_flush):
            fork = await create_fork(
                db,
                reservation_id=rid,
                parent_topology_id=None,
                parent_version_id=None,
                member_device_ids=set(),
            )

        # One flush attempt, then the handler re-queries and returns the winner; it
        # does not retry the insert.
        assert state["attempts"] == 1
        assert fork.id == state["winner_id"]
        assert fork.reservation_id == rid

    async with TestSessionLocal() as db:
        forks = (
            (await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid)))
            .scalars()
            .all()
        )
        assert len(forks) == 1
        assert forks[0].id == state["winner_id"]
        # No partial loser rows survived the rollback.
        versions = (await db.execute(select(ForkVersion))).scalars().all()
        assert [v.fork_id for v in versions] == [state["winner_id"]]


# --- GET /internal/forks/{reservation_id} (issue #25 P3a read) ---


@pytest.mark.asyncio
async def test_get_fork_requires_internal_token(client):
    resp = await client.get(
        f"/internal/forks/{uuid.uuid4()}", headers={"X-Internal-Token": "wrong"}
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_get_fork_404_when_absent(client):
    resp = await client.get(f"/internal/forks/{uuid.uuid4()}", headers=_hdr())
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Fork not found"


@pytest.mark.asyncio
async def test_get_fork_returns_metadata_canvas_connections_versions(client):
    """GET returns the fork row, its canvas, its wiring, and its version list."""
    dev_a, dev_b = uuid.uuid4(), uuid.uuid4()
    async with TestSessionLocal() as db:
        physical = Connection(
            device_a_id=dev_a,
            port_a="eth0",
            device_b_id=dev_b,
            port_b="eth1",
            created_by="admin",
        )
        db.add(physical)
        await db.commit()
        physical_id = physical.id

    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": str(dev_a)}}},
            {"id": "n2", "data": {"device": {"id": str(dev_b)}}},
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
    }
    topo_id, version_id = await _make_topology_with_version(canvas)
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": _members(canvas),
        },
        headers=_hdr(),
    )

    resp = await client.get(f"/internal/forks/{rid}", headers=_hdr())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reservation_id"] == str(rid)
    assert body["parent_topology_id"] == str(topo_id)
    assert body["parent_version_id"] == str(version_id)
    assert body["status"] == ForkStatus_ACTIVE
    assert body["canvas_data"] == canvas
    assert len(body["connections"]) == 1
    conn = body["connections"][0]
    assert conn["layer"] == "L1"
    assert {conn["device_a_id"], conn["device_b_id"]} == {str(dev_a), str(dev_b)}
    assert conn["physical_connection_id"] == str(physical_id)
    assert len(body["versions"]) == 1
    assert body["versions"][0]["version_number"] == 1
    # The version list is a summary: no canvas payload leaks through it.
    assert "canvas_data" not in body["versions"][0]


@pytest.mark.asyncio
async def test_get_fork_empty_fork_has_no_connections(client):
    """A fork with no parent topology returns a null canvas and no wiring."""
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    resp = await client.get(f"/internal/forks/{rid}", headers=_hdr())
    assert resp.status_code == 200
    body = resp.json()
    assert body["canvas_data"] is None
    assert body["parent_topology_id"] is None
    assert body["connections"] == []
    assert len(body["versions"]) == 1


# --- PUT /internal/forks/{reservation_id}/canvas (issue #25 P3a loose edit) ---


@pytest.mark.asyncio
async def test_update_fork_canvas_requires_internal_token(client):
    resp = await client.put(
        f"/internal/forks/{uuid.uuid4()}/canvas",
        json={"canvas_data": {"nodes": [], "edges": []}},
        headers={"X-Internal-Token": "wrong"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_update_fork_canvas_404_when_absent(client):
    resp = await client.put(
        f"/internal/forks/{uuid.uuid4()}/canvas",
        json={"canvas_data": {"nodes": [], "edges": []}},
        headers=_hdr(),
    )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Fork not found"


@pytest.mark.asyncio
async def test_update_fork_canvas_stores_draft_without_reconcile_or_version(client):
    """A loose edit stores the canvas, validates it valid, but adds no wiring or version.

    The reachable-edge draft passes route validation (valid True), yet the loose PUT
    must NOT reconcile fork_connections (still zero) and must NOT append a fork_version
    (still just create's v1). That is the phase-1 contract: drafts are cheap.
    """
    dev_a, dev_b = uuid.uuid4(), uuid.uuid4()
    async with TestSessionLocal() as db:
        db.add(
            Connection(
                device_a_id=dev_a,
                port_a="eth0",
                device_b_id=dev_b,
                port_b="eth1",
                created_by="admin",
            )
        )
        await db.commit()

    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    draft = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": str(dev_a)}}},
            {"id": "n2", "data": {"device": {"id": str(dev_b)}}},
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
    }
    resp = await client.put(
        f"/internal/forks/{rid}/canvas", json={"canvas_data": draft}, headers=_hdr()
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["valid"] is True
    assert body["invalid_edges"] == []

    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        assert fork.canvas_data == draft
        conns = (
            (await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork.id)))
            .scalars()
            .all()
        )
        assert conns == []  # loose edit does not reconcile wiring
        versions = (
            (await db.execute(select(ForkVersion).where(ForkVersion.fork_id == fork.id)))
            .scalars()
            .all()
        )
        assert len(versions) == 1  # loose edit appends no version
        assert versions[0].version_number == 1


@pytest.mark.asyncio
async def test_update_fork_canvas_reports_invalid_without_gating(client):
    """An unreachable edge is reported (valid False, no_path) but the draft still stores."""
    dev_a, dev_b = uuid.uuid4(), uuid.uuid4()
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    draft = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": str(dev_a)}}},
            {"id": "n2", "data": {"device": {"id": str(dev_b)}}},
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
    }
    resp = await client.put(
        f"/internal/forks/{rid}/canvas", json={"canvas_data": draft}, headers=_hdr()
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["valid"] is False
    assert len(body["invalid_edges"]) == 1
    assert body["invalid_edges"][0]["edge_id"] == "e1"
    assert body["invalid_edges"][0]["reason"] == "no_path"

    # Stored anyway: the loose edit does not gate on route validity.
    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        assert fork.canvas_data == draft


@pytest.mark.asyncio
async def test_update_fork_canvas_refuses_archived(client):
    """A frozen (ARCHIVED) fork refuses the loose edit with 409 and stays unchanged."""
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )
    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        fork.status = ForkStatus_ARCHIVED
        await db.commit()

    draft = {"nodes": [{"id": "n1"}], "edges": []}
    resp = await client.put(
        f"/internal/forks/{rid}/canvas", json={"canvas_data": draft}, headers=_hdr()
    )
    assert resp.status_code == 409
    assert "archived" in resp.json()["detail"].lower()

    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        assert fork.canvas_data is None  # the draft was refused, not applied


# --- version_service generalization: commit_fork_with_new_version (issue #25 P3a) ---


async def _make_active_fork(reservation_id: uuid.UUID) -> uuid.UUID:
    """Persist a bare ACTIVE fork with a v1 snapshot; return its fork id."""
    async with TestSessionLocal() as db:
        fork = ReservationFork(reservation_id=reservation_id)
        db.add(fork)
        await db.flush()
        db.add(ForkVersion(fork_id=fork.id, version_number=1))
        await db.commit()
        return fork.id


@pytest.mark.asyncio
async def test_commit_fork_with_new_version_allocates_next_number():
    """The fork helper numbers each save max+1 under uq_fork_versions_fork_version."""
    from app.services.version_service import commit_fork_with_new_version

    fork_id = await _make_active_fork(uuid.uuid4())

    async with TestSessionLocal() as db:
        fork = await db.get(ReservationFork, fork_id)
        fork.canvas_data = {"nodes": [{"id": "n2"}], "edges": []}
        snapshot = ForkVersion(fork_id=fork.id, canvas_data=fork.canvas_data)
        await commit_fork_with_new_version(db, fork, snapshot)
        assert snapshot.version_number == 2

    async with TestSessionLocal() as db:
        fork = await db.get(ReservationFork, fork_id)
        fork.canvas_data = {"nodes": [{"id": "n3"}], "edges": []}
        snapshot = ForkVersion(fork_id=fork.id, canvas_data=fork.canvas_data)
        await commit_fork_with_new_version(db, fork, snapshot)
        assert snapshot.version_number == 3

    async with TestSessionLocal() as db:
        numbers = sorted(
            v.version_number
            for v in (await db.execute(select(ForkVersion).where(ForkVersion.fork_id == fork_id)))
            .scalars()
            .all()
        )
        assert numbers == [1, 2, 3]


@pytest.mark.asyncio
async def test_commit_fork_with_new_version_retries_on_conflict():
    """A concurrent writer grabbing the next number forces a retry onto max+2, not a 500.

    Mirrors test_topology_versions' race pin against the fork version model: the same
    rollback-recompute-retry loop backs both, so the fork save recovers to a
    contiguous, duplicate-free sequence instead of surfacing a raw IntegrityError.
    """
    from app.services.version_service import commit_fork_with_new_version

    fork_id = await _make_active_fork(uuid.uuid4())

    async with TestSessionLocal() as db:
        fork = await db.get(ReservationFork, fork_id)
        fork.canvas_data = {"nodes": [{"id": "n2"}], "edges": []}
        snapshot = ForkVersion(fork_id=fork.id, canvas_data=fork.canvas_data)

        real_commit = db.commit
        state = {"raced": False}

        async def racing_commit():
            if not state["raced"]:
                state["raced"] = True
                # A concurrent save grabs version 2 (the number this call allocated)
                # before our commit lands.
                async with TestSessionLocal() as other:
                    other.add(ForkVersion(fork_id=fork_id, version_number=2))
                    await other.commit()
            return await real_commit()

        with patch.object(db, "commit", side_effect=racing_commit):
            await commit_fork_with_new_version(db, fork, snapshot)

        # Retried onto 3 after the constraint rejected 2.
        assert snapshot.version_number == 3

    async with TestSessionLocal() as db:
        numbers = sorted(
            v.version_number
            for v in (await db.execute(select(ForkVersion).where(ForkVersion.fork_id == fork_id)))
            .scalars()
            .all()
        )
        assert numbers == [1, 2, 3]
        assert len(numbers) == len(set(numbers))


@pytest.mark.asyncio
async def test_commit_fork_with_new_version_reapplies_restore_marker_on_retry():
    """A version-race retry must not drop the restore-to-draft marker clear (issue #622).

    Mirrors test_commit_fork_with_new_version_retries_on_conflict's race mechanics,
    but exercises save_fork's marker discipline: capture fork.draft_restored_from_id
    into a local, clear the fork row's copy, and pass the captured id as the new
    snapshot's restored_from_id. The concurrent writer that forces the retry ALSO
    resets the fork row's marker (to a second version, simulating a genuinely
    concurrent restore-to-draft landing in between): a rollback that only re-runs
    the max+1 query, without reapplying fork.draft_restored_from_id, would leave the
    concurrent writer's marker value in place instead of the intended clear. Only a
    correct reapply of BOTH pending fields drives the fork row back to None.
    """
    from app.services.version_service import commit_fork_with_new_version

    fork_id = await _make_active_fork(uuid.uuid4())

    async with TestSessionLocal() as db:
        fork = await db.get(ReservationFork, fork_id)
        v1 = (
            await db.execute(select(ForkVersion).where(ForkVersion.fork_id == fork_id))
        ).scalar_one()
        marker_target_id = v1.id

        distinct_canvas = {"nodes": [{"id": "restored-draft"}], "edges": []}
        fork.canvas_data = distinct_canvas
        fork.draft_restored_from_id = marker_target_id
        await db.commit()

        # Re-read so the marker and canvas_data are the committed baseline that
        # save_fork's discipline captures before clearing, mirroring
        # fork_save_service.save_fork's exact capture-then-clear sequence.
        fork = await db.get(ReservationFork, fork_id)
        restored_from_id = fork.draft_restored_from_id
        fork.draft_restored_from_id = None
        assert restored_from_id == marker_target_id

        snapshot = ForkVersion(
            fork_id=fork.id, canvas_data=fork.canvas_data, restored_from_id=restored_from_id
        )

        real_commit = db.commit
        state = {"raced": False}

        async def racing_commit():
            if not state["raced"]:
                state["raced"] = True
                # A concurrent save grabs version 2 (the number this call allocated)
                # AND sets its own restore-to-draft marker on the fork row, before
                # our commit lands.
                async with TestSessionLocal() as other:
                    other.add(ForkVersion(fork_id=fork_id, version_number=2))
                    other_fork = await other.get(ReservationFork, fork_id)
                    other_fork.draft_restored_from_id = v1.id
                    await other.commit()
            return await real_commit()

        with patch.object(db, "commit", side_effect=racing_commit):
            await commit_fork_with_new_version(db, fork, snapshot)

        # Retried onto 3 after the constraint rejected 2, same as the plain race test.
        assert snapshot.version_number == 3
        assert snapshot.restored_from_id == marker_target_id

    async with TestSessionLocal() as db:
        versions = (
            (await db.execute(select(ForkVersion).where(ForkVersion.fork_id == fork_id)))
            .scalars()
            .all()
        )
        assert len(versions) == 3
        appended = next(v for v in versions if v.version_number == 3)
        assert appended.restored_from_id == marker_target_id

        fork = await db.get(ReservationFork, fork_id)
        assert fork.draft_restored_from_id is None
        assert fork.canvas_data == distinct_canvas


@pytest.mark.asyncio
async def test_commit_fork_with_new_version_exhausts_retries_and_raises():
    """Persistent contention past the cap re-raises IntegrityError rather than looping.

    The fork analogue of test_commit_with_new_version_exhausts_retries_and_raises: every
    commit is forced to conflict, so the bounded loop gives up after _MAX_ALLOCATE_RETRIES
    attempts and the error propagates.
    """
    import app.services.version_service as vs
    from app.services.version_service import commit_fork_with_new_version

    fork_id = await _make_active_fork(uuid.uuid4())

    async with TestSessionLocal() as db:
        fork = await db.get(ReservationFork, fork_id)
        fork.canvas_data = {"nodes": [{"id": "n2"}], "edges": []}
        snapshot = ForkVersion(fork_id=fork.id, canvas_data=fork.canvas_data)

        attempts = {"n": 0}

        async def always_conflict():
            attempts["n"] += 1
            raise IntegrityError("INSERT", {}, Exception("uq conflict"))

        async def noop_rollback():
            return None

        with (
            patch.object(db, "commit", side_effect=always_conflict),
            patch.object(db, "rollback", side_effect=noop_rollback),
        ):
            with pytest.raises(IntegrityError):
                await commit_fork_with_new_version(db, fork, snapshot)

        assert attempts["n"] == vs._MAX_ALLOCATE_RETRIES


# --- Set-arithmetic pure functions (issue #25 P3a, ADR 0006 Decision 3) ---


def _spec(da, pa, db_dev, pb, layer="L1"):
    from app.services.fork_save_service import WireSpec

    return WireSpec(device_a_id=da, port_a=pa, device_b_id=db_dev, port_b=pb, layer=layer)


class _FakeRow:
    """A stand-in for a ForkConnection row for the pure set-arithmetic tests."""

    def __init__(self, da, pa, db_dev, pb, layer="L1"):
        self.device_a_id = da
        self.port_a = pa
        self.device_b_id = db_dev
        self.port_b = pb
        self.layer = layer
        self.physical_connection_id = None


def test_connection_identity_normalizes_orientation():
    """A wire and its reverse share one canonical identity; layer participates."""
    from app.services.fork_save_service import connection_identity

    a, b = uuid.uuid4(), uuid.uuid4()
    forward = connection_identity(a, "p0", b, "p1", "L1")
    reverse = connection_identity(b, "p1", a, "p0", "L1")
    assert forward == reverse
    # A different layer over the same ports is a different identity.
    assert connection_identity(a, "p0", b, "p1", "L2") != forward


def test_reconcile_sets_release_build_unchanged():
    """old MINUS new releases, new MINUS old builds, the intersection is untouched."""
    from app.services.fork_save_service import reconcile_connection_sets

    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    kept = _FakeRow(a, "p0", b, "p1")  # in both
    gone = _FakeRow(a, "p2", c, "p3")  # old only
    old = [kept, gone]
    new = [
        _spec(b, "p1", a, "p0"),  # same identity as kept, reversed orientation
        _spec(a, "p4", c, "p5"),  # new only
    ]
    to_release, to_build, unchanged = reconcile_connection_sets(old, new)
    assert to_release == [gone]
    assert len(to_build) == 1
    assert (to_build[0].device_a_id, to_build[0].port_a) == (a, "p4")
    assert unchanged == 1


def test_reconcile_sets_move_wire_across_layers():
    """Moving a wire's layer over the same port pair is one release plus one build.

    The ADR's move-a-wire case: release and build touch the same physical port pair,
    differing only in layer, so it is never an in-place mutation.
    """
    from app.services.fork_save_service import reconcile_connection_sets

    a, b = uuid.uuid4(), uuid.uuid4()
    old = [_FakeRow(a, "p0", b, "p1", layer="L1")]
    new = [_spec(a, "p0", b, "p1", layer="L2")]
    to_release, to_build, unchanged = reconcile_connection_sets(old, new)
    assert len(to_release) == 1 and to_release[0].layer == "L1"
    assert len(to_build) == 1 and to_build[0].layer == "L2"
    assert unchanged == 0


# --- POST /internal/forks/{reservation_id}/save (issue #25 P3a reconcile) ---


async def _make_physical(da, pa, db_dev, pb) -> uuid.UUID:
    async with TestSessionLocal() as db:
        conn = Connection(
            device_a_id=da, port_a=pa, device_b_id=db_dev, port_b=pb, created_by="admin"
        )
        db.add(conn)
        await db.commit()
        return conn.id


def _canvas(nodes: list[uuid.UUID], edges: list[tuple[int, int]]) -> dict:
    return {
        "nodes": [{"id": f"n{i}", "data": {"device": {"id": str(d)}}} for i, d in enumerate(nodes)],
        "edges": [
            {"id": f"e{k}", "source": f"n{s}", "target": f"n{t}"} for k, (s, t) in enumerate(edges)
        ],
    }


def _canvas_with_edge_data(nodes: list[uuid.UUID], edges: list[tuple[int, int, dict]]) -> dict:
    """Like ``_canvas``, but each edge tuple also carries a ``data`` dict.

    Used for the per-edge port-name tests (issue #531): ``data`` is where the
    multi-port wiring dialog stamps ``source_port_name``/``target_port_name``.
    """
    return {
        "nodes": [{"id": f"n{i}", "data": {"device": {"id": str(d)}}} for i, d in enumerate(nodes)],
        "edges": [
            {"id": f"e{k}", "source": f"n{s}", "target": f"n{t}", "data": data}
            for k, (s, t, data) in enumerate(edges)
        ],
    }


def _members(canvas: dict) -> list[str]:
    """Device ids referenced by a canvas's nodes (2026-09-04 fork endpoint-membership
    fix): the default ``member_device_ids`` for tests that are not exercising the
    membership check itself, so a save or create succeeds with no restriction."""
    ids = []
    for node in canvas.get("nodes") or []:
        device_id = ((node.get("data") or {}).get("device") or {}).get("id")
        if device_id:
            ids.append(device_id)
    return ids


def _endpoint_set(delta: dict) -> frozenset:
    return frozenset(
        {
            (delta["device_a_id"], delta["port_a"]),
            (delta["device_b_id"], delta["port_b"]),
        }
    )


async def _fork_connections(fork_id: uuid.UUID) -> list[ForkConnection]:
    async with TestSessionLocal() as db:
        return (
            (await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork_id)))
            .scalars()
            .all()
        )


@pytest.mark.asyncio
async def test_save_fork_requires_internal_token(client):
    resp = await client.post(
        f"/internal/forks/{uuid.uuid4()}/save",
        json={"canvas_data": {"nodes": [], "edges": []}, "member_device_ids": []},
        headers={"X-Internal-Token": "wrong"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_save_fork_404_when_absent(client):
    resp = await client.post(
        f"/internal/forks/{uuid.uuid4()}/save",
        json={"canvas_data": {"nodes": [], "edges": []}, "member_device_ids": []},
        headers=_hdr(),
    )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Fork not found"


@pytest.mark.asyncio
async def test_save_fork_refuses_archived(client):
    """An ARCHIVED fork refuses a save with 409, the same wording as the loose PUT."""
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )
    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        fork.status = ForkStatus_ARCHIVED
        await db.commit()

    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": {"nodes": [], "edges": []}, "member_device_ids": []},
        headers=_hdr(),
    )
    assert resp.status_code == 409
    assert "archived" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_save_fork_builds_new_wire(client):
    """Saving a canvas onto an empty fork builds its wiring and appends version 2."""
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, b], [(0, 1)]),
            "member_device_ids": _members(_canvas([a, b], [(0, 1)])),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["version_number"] == 2
    assert body["released"] == []
    assert body["unchanged_count"] == 0
    assert len(body["built"]) == 1
    assert _endpoint_set(body["built"][0]) == frozenset({(str(a), "a0"), (str(b), "b0")})

    conns = await _fork_connections(uuid.UUID(body["fork_id"]))
    assert len(conns) == 1


@pytest.mark.asyncio
async def test_save_fork_moves_wire(client):
    """A fork wired A-B, re-saved as A-C, releases A-B and builds A-C in one version."""
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    await _make_physical(a, "a1", c, "c0")
    # Parent topology wires A-B, so the created fork starts with that connection.
    parent_canvas = _canvas([a, b], [(0, 1)])
    topo_id, _ = await _make_topology_with_version(parent_canvas)
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": _members(parent_canvas),
        },
        headers=_hdr(),
    )

    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, c], [(0, 1)]),
            "member_device_ids": _members(_canvas([a, c], [(0, 1)])),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["version_number"] == 2
    assert body["unchanged_count"] == 0
    assert len(body["released"]) == 1
    assert _endpoint_set(body["released"][0]) == frozenset({(str(a), "a0"), (str(b), "b0")})
    assert len(body["built"]) == 1
    assert _endpoint_set(body["built"][0]) == frozenset({(str(a), "a1"), (str(c), "c0")})

    conns = await _fork_connections(uuid.UUID(body["fork_id"]))
    assert len(conns) == 1
    assert {conns[0].device_a_id, conns[0].device_b_id} == {a, c}


@pytest.mark.asyncio
async def test_save_fork_unchanged_wire_is_not_rewritten(client):
    """Re-saving an identical canvas leaves the wire untouched but still versions."""
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    parent_canvas = _canvas([a, b], [(0, 1)])
    topo_id, _ = await _make_topology_with_version(parent_canvas)
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": _members(parent_canvas),
        },
        headers=_hdr(),
    )

    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": parent_canvas, "member_device_ids": _members(parent_canvas)},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["released"] == []
    assert body["built"] == []
    assert body["unchanged_count"] == 1
    assert body["version_number"] == 2


@pytest.mark.asyncio
async def test_save_fork_removes_all_wiring(client):
    """Saving an empty canvas releases every wire and builds nothing."""
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    parent_canvas = _canvas([a, b], [(0, 1)])
    topo_id, _ = await _make_topology_with_version(parent_canvas)
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": _members(parent_canvas),
        },
        headers=_hdr(),
    )

    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": {"nodes": [], "edges": []}, "member_device_ids": []},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["released"]) == 1
    assert body["built"] == []
    assert body["unchanged_count"] == 0
    assert await _fork_connections(uuid.UUID(body["fork_id"])) == []


# --- Multi-hop physical path + shared-hop dedup at save (P3 audit gaps) ---


@pytest.mark.asyncio
async def test_save_fork_resolves_multi_hop_path(client):
    """A canvas edge across an off-canvas patch panel builds one wire per physical hop."""
    a, p, b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", p, "p1")
    await _make_physical(p, "p2", b, "b0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    # Canvas edge A-B has no direct cable; it resolves over the two-hop path A-P-B.
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, b], [(0, 1)]),
            "member_device_ids": _members(_canvas([a, b], [(0, 1)])),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    built = resp.json()["built"]
    assert len(built) == 2
    got = {_endpoint_set(d) for d in built}
    assert frozenset({(str(a), "a0"), (str(p), "p1")}) in got
    assert frozenset({(str(p), "p2"), (str(b), "b0")}) in got


@pytest.mark.asyncio
async def test_save_fork_dedups_shared_hop(client, monkeypatch):
    """Two canvas edges sharing the A-P hop build that cable once, not twice.

    A and P have no Layer 1 switch, so BB-PATH-3 lets the two pairs share the cable;
    it reads their types from inventory, stood in for here."""
    from app.services import fork_save_service

    async def _no_layer1(device_ids):
        return {device_id: None for device_id in device_ids}

    monkeypatch.setattr(fork_save_service, "fetch_device_types", _no_layer1)
    a, p, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", p, "p1")  # shared first hop
    await _make_physical(p, "p2", b, "b0")
    await _make_physical(p, "p3", c, "c0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    # Edges A-B and A-C both route A-P-* and share the A-P cable.
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, b, c], [(0, 1), (0, 2)]),
            "member_device_ids": _members(_canvas([a, b, c], [(0, 1), (0, 2)])),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    built = resp.json()["built"]
    assert len(built) == 3
    shared = frozenset({(str(a), "a0"), (str(p), "p1")})
    assert sum(1 for d in built if _endpoint_set(d) == shared) == 1


# --- Per-edge port-name resolution (issue #531 ports half) ---


@pytest.mark.asyncio
async def test_save_fork_two_same_pair_edges_with_ports_resolve_to_two_wires(client):
    """Two canvas edges between the same devices, distinct ports, build two wires.

    This is the regression the issue reports: before the fix, both edges called
    the pathfinder with identical (device_a, device_b) arguments, took the same
    ``paths[0]``, and the second edge's hop hit the ``seen`` dedupe and
    contributed nothing. With per-edge ports threaded into the pathfind call,
    each edge resolves its own cable and its own edge_key.
    """
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    await _make_physical(a, "a1", b, "b1")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    canvas = _canvas_with_edge_data(
        [a, b],
        [
            (0, 1, {"source_port_name": "a0", "target_port_name": "b0"}),
            (0, 1, {"source_port_name": "a1", "target_port_name": "b1"}),
        ],
    )
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": canvas, "member_device_ids": _members(canvas)},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    built = resp.json()["built"]
    assert len(built) == 2
    by_key = {w["edge_key"]: w for w in built}
    assert set(by_key) == {"e0", "e1"}
    assert _endpoint_set(by_key["e0"]) == frozenset({(str(a), "a0"), (str(b), "b0")})
    assert _endpoint_set(by_key["e1"]) == frozenset({(str(a), "a1"), (str(b), "b1")})

    conns = await _fork_connections(uuid.UUID(resp.json()["fork_id"]))
    assert len(conns) == 2


@pytest.mark.asyncio
async def test_save_fork_two_same_pair_edges_without_ports_resolve_to_one_wire(client):
    """Same physical setup, but neither edge carries port data: today's behavior.

    Pinned as the compatibility contract (older exports, bulk import, the
    /api/v1 facade never send port names): with no port constraint both edges
    resolve to the same device-pair path and the second hits the ``seen``
    dedupe, exactly as before this fix.
    """
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    await _make_physical(a, "a1", b, "b1")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, b], [(0, 1), (0, 1)]),
            "member_device_ids": _members(_canvas([a, b], [(0, 1), (0, 1)])),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    built = resp.json()["built"]
    assert len(built) == 1


@pytest.mark.asyncio
async def test_save_fork_unresolvable_port_pair_does_not_fall_back(client):
    """An edge whose port pair has no cable contributes nothing; no fallback.

    A resolvable sibling edge between the same devices still resolves. The
    unresolvable edge must NOT fall back to the unconstrained device-pair
    path, which would silently wire a different port than the user chose.
    """
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    canvas = _canvas_with_edge_data(
        [a, b],
        [
            (0, 1, {"source_port_name": "a0", "target_port_name": "b0"}),
            (0, 1, {"source_port_name": "a9", "target_port_name": "b9"}),
        ],
    )
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": canvas, "member_device_ids": _members(canvas)},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    built = resp.json()["built"]
    assert len(built) == 1
    assert built[0]["edge_key"] == "e0"
    assert _endpoint_set(built[0]) == frozenset({(str(a), "a0"), (str(b), "b0")})
    # Issue #1007: the save names the edge it built nothing for, exactly.
    assert resp.json()["constrained_edges_skipped"] == [
        {
            "edge_id": "e1",
            "source_device_id": str(a),
            "target_device_id": str(b),
            "source_port_name": "a9",
            "target_port_name": "b9",
        }
    ]


@pytest.mark.asyncio
async def test_save_fork_constrained_edges_skipped_scope(client):
    """Issue #1007: only port-constrained edges with no path are listed.

    e0 is cabled and built; e1 is constrained on one side to an uncabled port
    (listed, the unconstrained side reported as None); e2 has no chosen ports and
    no path at all (not listed: validation reports it as no_path, and nothing
    about the user's port choice was dropped); e3 has no chosen ports and a path
    (built). A fully resolvable save answers an empty list.
    """
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )
    canvas = _canvas_with_edge_data(
        [a, b, c],
        [
            (0, 1, {"source_port_name": "a0", "target_port_name": "b0"}),
            (0, 1, {"source_port_name": "a7", "target_port_name": ""}),
            (0, 2, {}),
            (0, 1, {}),
        ],
    )
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": canvas, "member_device_ids": _members(canvas)},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["constrained_edges_skipped"] == [
        {
            "edge_id": "e1",
            "source_device_id": str(a),
            "target_device_id": str(b),
            "source_port_name": "a7",
            "target_port_name": None,
        }
    ]

    ok_canvas = _canvas_with_edge_data(
        [a, b], [(0, 1, {"source_port_name": "a0", "target_port_name": "b0"})]
    )
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": ok_canvas, "member_device_ids": _members(ok_canvas)},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["constrained_edges_skipped"] == []


@pytest.mark.asyncio
async def test_resolve_canvas_wiring_lists_skipped_constrained_edges_in_edge_order(client):
    """The resolver returns skipped constrained edges in canvas edge order (issue #1007)."""
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    canvas = _canvas_with_edge_data(
        [a, b],
        [
            (0, 1, {"source_port_name": "a9", "target_port_name": "b9"}),
            (0, 1, {"source_port_name": "a0", "target_port_name": "b0"}),
            (0, 1, {"source_port_name": "", "target_port_name": "b8"}),
        ],
    )
    async with TestSessionLocal() as db:
        resolution = await resolve_canvas_wiring(db, canvas)
    assert len(resolution.specs) == 1
    assert [
        (s.edge_id, s.source_port_name, s.target_port_name)
        for s in resolution.constrained_edges_skipped
    ] == [("e0", "a9", "b9"), ("e2", None, "b8")]


@pytest.mark.asyncio
async def test_validator_and_save_judge_port_constrained_edges_alike(client):
    """Issue #1007: the pre-check judges by the same rule as the save it pre-empts.

    One fixture through both judges: e0 on cabled ports (built), e1 on ports with
    no cable (the save builds nothing and never falls back), e2 with no chosen
    ports (unconstrained, today's device-pair search), e3 constrained on the source
    side only to a cabled port. Every edge the validator accepts must be built, and
    every edge it rejects must build nothing.
    """
    from app.services.topology_validation import validate_canvas_edges

    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    canvas = _canvas_with_edge_data(
        [a, b],
        [
            (0, 1, {"source_port_name": "a0", "target_port_name": "b0"}),
            (0, 1, {"source_port_name": "a9", "target_port_name": "b9"}),
            (0, 1, {}),
            (0, 1, {"source_port_name": "a0", "target_port_name": ""}),
        ],
    )

    async with TestSessionLocal() as db:
        validation = await validate_canvas_edges(canvas, db)
    assert [(e.edge_id, e.reason) for e in validation.invalid_edges] == [("e1", "no_port_path")]

    # The save's judge, edge by edge, on the same fixture.
    built_by_edge: dict[str, bool] = {}
    for edge in canvas["edges"]:
        single = {"nodes": canvas["nodes"], "edges": [edge]}
        async with TestSessionLocal() as db:
            built_by_edge[edge["id"]] = bool((await resolve_canvas_wiring(db, single)).specs)
    rejected = {e.edge_id for e in validation.invalid_edges}
    assert built_by_edge == {eid: eid not in rejected for eid in built_by_edge}

    # The loose canvas PUT (the editor's draft write) reports it the same way.
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )
    put = await client.put(
        f"/internal/forks/{rid}/canvas", json={"canvas_data": canvas}, headers=_hdr()
    )
    assert put.status_code == 200, put.text
    assert put.json()["valid"] is False
    assert [(e["edge_id"], e["reason"]) for e in put.json()["invalid_edges"]] == [
        ("e1", "no_port_path")
    ]


@pytest.mark.asyncio
async def test_save_fork_distinct_source_ports_share_common_final_hop(client):
    """Two edges with distinct source ports but the same target port share a hop.

    Both edges route through a shared patch panel to the same final cable
    (panel to B on port b0); the dedupe must still collapse that shared final
    hop to one WireSpec even though the two edges are now port-constrained.
    """
    a, panel, b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", panel, "pin0")
    await _make_physical(a, "a1", panel, "pin1")
    await _make_physical(panel, "pout", b, "b0")  # shared final hop
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    canvas = _canvas_with_edge_data(
        [a, b],
        [
            (0, 1, {"source_port_name": "a0", "target_port_name": "b0"}),
            (0, 1, {"source_port_name": "a1", "target_port_name": "b0"}),
        ],
    )
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": canvas, "member_device_ids": _members(canvas)},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    built = resp.json()["built"]
    # cable1 (A-panel via a0), cable2 (A-panel via a1), and the shared final hop
    # (panel-B) once, not twice.
    assert len(built) == 3
    shared_hop = frozenset({(str(panel), "pout"), (str(b), "b0")})
    assert sum(1 for d in built if _endpoint_set(d) == shared_hop) == 1


@pytest.mark.asyncio
async def test_save_fork_empty_string_port_names_treated_as_absent(client):
    """Blank port-name strings behave exactly like missing keys: collapse as before."""
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    canvas = _canvas_with_edge_data(
        [a, b],
        [
            (0, 1, {"source_port_name": "", "target_port_name": ""}),
            (0, 1, {}),
        ],
    )
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": canvas, "member_device_ids": _members(canvas)},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    built = resp.json()["built"]
    assert len(built) == 1


@pytest.mark.asyncio
async def test_save_fork_port_distinct_edges_resave_with_new_edge_ids_unchanged(client):
    """Two port-distinct same-pair wires persist; changing only edge ids no-ops.

    First save with edges e0/e1 builds two fork_connections rows. A re-save
    carrying the same devices and ports under DIFFERENT edge ids reconciles as
    fully unchanged, pinning that edge_key stays outside connection identity
    even in the two-wires-per-pair case this issue fixes.
    """
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    await _make_physical(a, "a1", b, "b1")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    first_canvas = _canvas_with_edge_data(
        [a, b],
        [
            (0, 1, {"source_port_name": "a0", "target_port_name": "b0"}),
            (0, 1, {"source_port_name": "a1", "target_port_name": "b1"}),
        ],
    )
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": first_canvas, "member_device_ids": _members(first_canvas)},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["built"]) == 2
    fork_id = uuid.UUID(resp.json()["fork_id"])
    assert len(await _fork_connections(fork_id)) == 2

    renamed_canvas = {
        "nodes": first_canvas["nodes"],
        "edges": [
            {
                "id": "renamed-0",
                "source": "n0",
                "target": "n1",
                "data": {"source_port_name": "a0", "target_port_name": "b0"},
            },
            {
                "id": "renamed-1",
                "source": "n0",
                "target": "n1",
                "data": {"source_port_name": "a1", "target_port_name": "b1"},
            },
        ],
    }
    resp2 = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": renamed_canvas, "member_device_ids": _members(renamed_canvas)},
        headers=_hdr(),
    )
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["released"] == []
    assert body2["built"] == []
    assert body2["unchanged_count"] == 2
    assert len(await _fork_connections(fork_id)) == 2


# --- Transactional rollback: no half-apply, no orphan version ---


@pytest.mark.asyncio
async def test_save_fork_rolls_back_between_release_and_build():
    """A failure after the release, before the build, leaves the fork byte-for-byte.

    The release-before-build delta and the version append share one transaction: an
    injected error mid-reconcile must persist nothing (no half-applied wiring, no
    orphan fork_versions row).
    """
    from unittest.mock import patch

    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    await _make_physical(a, "a1", c, "c0")
    parent_canvas = _canvas([a, b], [(0, 1)])
    topo_id, _ = await _make_topology_with_version(parent_canvas)
    rid = uuid.uuid4()

    # Create the fork with its A-B wiring through an independent session.
    async with TestSessionLocal() as db:
        fork = await create_fork(
            db,
            reservation_id=rid,
            parent_topology_id=topo_id,
            parent_version_id=None,
            member_device_ids={a, b, c},
        )
        fork_id = fork.id

    async with TestSessionLocal() as db:
        fork = await db.get(ReservationFork, fork_id)
        # The first db.add in a save is the first build insert; the releases are already
        # deleted-and-flushed by then, so raising here is squarely between the release
        # and the build.
        with patch.object(db, "add", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError):
                await save_fork(
                    db,
                    fork,
                    canvas_data=_canvas([a, c], [(0, 1)]),
                    member_device_ids={a, b, c},
                )
        await db.rollback()

    # The original A-B wiring survives and no version 2 was written.
    conns = await _fork_connections(fork_id)
    assert len(conns) == 1
    assert {conns[0].device_a_id, conns[0].device_b_id} == {a, b}
    async with TestSessionLocal() as db:
        versions = (
            (await db.execute(select(ForkVersion).where(ForkVersion.fork_id == fork_id)))
            .scalars()
            .all()
        )
        assert [v.version_number for v in versions] == [1]


# --- Cross-reservation port-claim enforcement (ADR 0006 Decision 4) ---


async def _make_active_fork_claiming(rid: uuid.UUID, da, pa, db_dev, pb, status_=None) -> uuid.UUID:
    """Persist an ACTIVE (or given-status) fork holding one fork_connection."""
    async with TestSessionLocal() as db:
        fork = ReservationFork(reservation_id=rid)
        if status_ is not None:
            fork.status = status_
        db.add(fork)
        await db.flush()
        db.add(ForkVersion(fork_id=fork.id, version_number=1))
        db.add(
            ForkConnection(
                fork_id=fork.id,
                device_a_id=da,
                port_a=pa,
                device_b_id=db_dev,
                port_b=pb,
                layer="L1",
                created_by="system",
            )
        )
        await db.commit()
        return fork.id


@pytest.mark.asyncio
async def test_save_fork_409_on_cross_reservation_port_claim(client):
    """Building a wire on a port another ACTIVE fork holds fails 409, naming its reservation."""
    a, b, z = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    # Another ACTIVE reservation's fork already claims (a, a0).
    other_rid = uuid.uuid4()
    await _make_active_fork_claiming(other_rid, a, "a0", z, "z0")

    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, b], [(0, 1)]),
            "member_device_ids": _members(_canvas([a, b], [(0, 1)])),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["message"] == (
        "One or more ports are already claimed by another active reservation"
    )
    assert detail["conflicts"] == [
        {"reservation_id": str(other_rid), "device_id": str(a), "port": "a0"}
    ]
    # The save was refused wholesale: no wiring, still just version 1.
    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        assert await _fork_connections(fork.id) == []
        versions = (
            (await db.execute(select(ForkVersion).where(ForkVersion.fork_id == fork.id)))
            .scalars()
            .all()
        )
        assert [v.version_number for v in versions] == [1]


@pytest.mark.asyncio
async def test_save_fork_archived_other_fork_does_not_block(client):
    """An ARCHIVED fork's wiring is history, not a claim, so it never blocks a save."""
    a, b, z = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    other_rid = uuid.uuid4()
    await _make_active_fork_claiming(other_rid, a, "a0", z, "z0", status_=ForkStatus_ARCHIVED)

    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, b], [(0, 1)]),
            "member_device_ids": _members(_canvas([a, b], [(0, 1)])),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["built"]) == 1


# --- create_fork port-claim enforcement (ADR 0006 amendment, issue #721) ---


async def _make_parent_topology(db, canvas: dict) -> uuid.UUID:
    """Persist a parent Topology with the given canvas, no TopologyVersion.

    ``_resolve_parent_canvas`` falls back to the live topology canvas when the
    parent has no versions yet, which is all this file's create_fork tests need.
    """
    topo = Topology(name="parent", created_by=uuid.uuid4(), canvas_data=canvas)
    db.add(topo)
    await db.commit()
    return topo.id


@pytest.mark.asyncio
async def test_create_fork_409_on_cross_reservation_port_claim():
    """Fork-on-activation (create_fork) runs the SAME cross-reservation port-claim
    check save_fork runs, before any fork_connections row is written: the parent
    canvas's resolved wiring claims a port another ACTIVE fork already holds, so
    zero concurrency is needed to hit this, exactly the ADR 0006 amendment's
    "activation snapshots never run the check at all" gap (issue #721)."""
    from fastapi import HTTPException

    a, b, z = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    other_rid = uuid.uuid4()
    await _make_active_fork_claiming(other_rid, a, "a0", z, "z0")

    rid = uuid.uuid4()
    canvas = _canvas([a, b], [(0, 1)])
    async with TestSessionLocal() as db:
        topo_id = await _make_parent_topology(db, canvas)

    async with TestSessionLocal() as db:
        with pytest.raises(HTTPException) as excinfo:
            await create_fork(
                db,
                reservation_id=rid,
                parent_topology_id=topo_id,
                parent_version_id=None,
                member_device_ids={a, b},
            )

    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["conflicts"] == [
        {"reservation_id": str(other_rid), "device_id": str(a), "port": "a0"}
    ]
    # The refused create wrote no reservation_fork, fork_connections, or
    # fork_versions row for `rid` (mirrors the membership-check refusal posture).
    async with TestSessionLocal() as db:
        existing = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one_or_none()
        assert existing is None


@pytest.mark.asyncio
async def test_create_fork_archived_other_fork_does_not_block():
    """Mirrors test_save_fork_archived_other_fork_does_not_block for create_fork:
    an ARCHIVED fork's wiring is history, not a claim."""
    a, b, z = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    other_rid = uuid.uuid4()
    await _make_active_fork_claiming(other_rid, a, "a0", z, "z0", status_=ForkStatus_ARCHIVED)

    rid = uuid.uuid4()
    canvas = _canvas([a, b], [(0, 1)])
    async with TestSessionLocal() as db:
        topo_id = await _make_parent_topology(db, canvas)

    async with TestSessionLocal() as db:
        fork = await create_fork(
            db,
            reservation_id=rid,
            parent_topology_id=topo_id,
            parent_version_id=None,
            member_device_ids={a, b},
        )
    conns = await _fork_connections(fork.id)
    assert len(conns) == 1


@pytest.mark.asyncio
async def test_lock_port_claims_locks_sorted_deduped_canonical_keys(monkeypatch):
    """The lock helper (issue #721) acquires one xact_lock per DISTINCT claimed
    (device, port) endpoint across every to_build spec, keyed by the canonical
    ``forkport:{device_id}:{port}`` string, in SORTED order (stable ordering avoids
    deadlocks between two writers claiming overlapping port sets in different
    orders), hashed via advisory_key_from_string exactly like reservations'
    _acquire_device_locks. Device `a`'s port `p0` is shared by both specs below to
    also pin de-duplication: three distinct keys, not four."""
    from app.services.fork_save_service import WireSpec, lock_port_claims
    from herd_common import advisory_lock

    calls: list[int] = []

    async def fake_xact_lock(db, key):
        calls.append(key)

    monkeypatch.setattr(advisory_lock, "xact_lock", fake_xact_lock)

    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    specs = [
        WireSpec(device_a_id=b, port_a="p1", device_b_id=a, port_b="p0", layer="L1"),
        WireSpec(device_a_id=c, port_a="p2", device_b_id=a, port_b="p0", layer="L1"),
    ]
    async with TestSessionLocal() as db:
        await lock_port_claims(db, specs)

    expected_keys = sorted({f"forkport:{a}:p0", f"forkport:{b}:p1", f"forkport:{c}:p2"})
    assert calls == [advisory_lock.advisory_key_from_string(k) for k in expected_keys]


@pytest.mark.asyncio
async def test_lock_port_claims_noop_on_empty_to_build(monkeypatch):
    """An empty to_build (e.g. a pure release) acquires no locks at all."""
    from app.services.fork_save_service import lock_port_claims
    from herd_common import advisory_lock

    calls: list[int] = []

    async def fake_xact_lock(db, key):
        calls.append(key)

    monkeypatch.setattr(advisory_lock, "xact_lock", fake_xact_lock)

    async with TestSessionLocal() as db:
        await lock_port_claims(db, [])

    assert calls == []


# --- Concurrent conflicting saves (ADR open risk 2, REQUIRED) ---


@pytest.mark.asyncio
async def test_save_fork_retries_on_version_conflict():
    """A competing save of the same fork grabs version 2; our save retries onto 3.

    Mirrors test_topology_versions' concurrent-writer pin against the fork save path:
    the version-allocation retry loop serializes the two saves onto a contiguous,
    duplicate-free sequence instead of a raw 500, and our wiring still lands.
    """
    from unittest.mock import patch

    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    rid = uuid.uuid4()
    async with TestSessionLocal() as db:
        fork = await create_fork(
            db,
            reservation_id=rid,
            parent_topology_id=None,
            parent_version_id=None,
            member_device_ids=set(),
        )
        fork_id = fork.id

    async with TestSessionLocal() as db:
        fork = await db.get(ReservationFork, fork_id)
        real_commit = db.commit
        state = {"raced": False}

        async def racing_commit():
            if not state["raced"]:
                state["raced"] = True
                # Discard our in-flight save (mirrors the winner-race pattern used by
                # test_create_fork_returns_winner_on_commit_integrity_error), then let a
                # competing save of the same fork commit version 2 through an independent
                # session and force our version-allocation IntegrityError. The retry then
                # re-runs the reconcile and commits our wiring for real.
                await db.rollback()
                async with TestSessionLocal() as other:
                    other.add(ForkVersion(fork_id=fork_id, version_number=2))
                    await other.commit()
                raise IntegrityError("INSERT", {}, Exception("uq_fork_versions_fork_version"))
            return await real_commit()

        with patch.object(db, "commit", side_effect=racing_commit):
            result = await save_fork(
                db, fork, canvas_data=_canvas([a, b], [(0, 1)]), member_device_ids={a, b}
            )

        # Retried onto version 3 after the constraint rejected 2, and our wiring landed.
        assert result.version_number == 3
        assert len(result.built) == 1

    # Contiguous, duplicate-free sequence and the wiring persisted.
    async with TestSessionLocal() as db:
        numbers = sorted(
            v.version_number
            for v in (await db.execute(select(ForkVersion).where(ForkVersion.fork_id == fork_id)))
            .scalars()
            .all()
        )
        assert numbers == [1, 2, 3]
    conns = await _fork_connections(fork_id)
    assert len(conns) == 1


@pytest.mark.asyncio
async def test_save_fork_port_claim_query_reruns_on_retry():
    """The port-claim query re-runs inside the version-retry loop (ADR open risk 2).

    The conflict does not exist on the first pass; a competing writer both grabs the
    next version (forcing a retry) and plants a conflicting claim in another ACTIVE
    fork. The retry's re-executed port-claim query must catch it and fail the save 409,
    proving the check is inside the retry loop, not evaluated only once.
    """
    from unittest.mock import patch

    from fastapi import HTTPException

    a, b, z = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    rid = uuid.uuid4()
    async with TestSessionLocal() as db:
        fork = await create_fork(
            db,
            reservation_id=rid,
            parent_topology_id=None,
            parent_version_id=None,
            member_device_ids=set(),
        )
        fork_id = fork.id

    competitor_rid = uuid.uuid4()

    async with TestSessionLocal() as db:
        fork = await db.get(ReservationFork, fork_id)
        state = {"raced": False}

        async def racing_commit():
            if not state["raced"]:
                state["raced"] = True
                # Discard our in-flight save, then a competing writer takes version 2
                # (forcing our IntegrityError retry) AND plants a conflicting claim on
                # (a, a0) in a second ACTIVE fork. On the retry the reconcile re-runs and
                # its re-executed port-claim query must now catch that claim.
                await db.rollback()
                async with TestSessionLocal() as other:
                    other.add(ForkVersion(fork_id=fork_id, version_number=2))
                    competitor = ReservationFork(reservation_id=competitor_rid)
                    other.add(competitor)
                    await other.flush()
                    other.add(ForkVersion(fork_id=competitor.id, version_number=1))
                    other.add(
                        ForkConnection(
                            fork_id=competitor.id,
                            device_a_id=a,
                            port_a="a0",
                            device_b_id=z,
                            port_b="z0",
                            layer="L1",
                            created_by="system",
                        )
                    )
                    await other.commit()
                raise IntegrityError("INSERT", {}, Exception("uq_fork_versions_fork_version"))
            return None  # pragma: no cover - the retry raises 409 before committing

        with patch.object(db, "commit", side_effect=racing_commit):
            with pytest.raises(HTTPException) as excinfo:
                await save_fork(
                    db, fork, canvas_data=_canvas([a, b], [(0, 1)]), member_device_ids={a, b}
                )
        await db.rollback()

    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["conflicts"] == [
        {"reservation_id": str(competitor_rid), "device_id": str(a), "port": "a0"}
    ]
    # Our save lost: no wiring for our fork, and no version we authored.
    assert await _fork_connections(fork_id) == []


# --- POST /internal/forks/{reservation_id}/archive (ADR 0006 Decision 5) ---


@pytest.mark.asyncio
async def test_archive_fork_requires_internal_token(client):
    resp = await client.post(
        f"/internal/forks/{uuid.uuid4()}/archive", headers={"X-Internal-Token": "wrong"}
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_archive_fork_absent_returns_204(client):
    """Archiving a nonexistent fork is a no-op 204 (nothing to freeze)."""
    resp = await client.post(f"/internal/forks/{uuid.uuid4()}/archive", headers=_hdr())
    assert resp.status_code == 204


@pytest.mark.asyncio
async def test_archive_fork_freezes_and_is_idempotent(client):
    """Archive flips status to ARCHIVED; a second call is a no-op 200, same state."""
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    first = await client.post(f"/internal/forks/{rid}/archive", headers=_hdr())
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["status"] == ForkStatus_ARCHIVED
    assert body["reservation_id"] == str(rid)

    second = await client.post(f"/internal/forks/{rid}/archive", headers=_hdr())
    assert second.status_code == 200
    assert second.json()["status"] == ForkStatus_ARCHIVED

    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        assert fork.status == ForkStatus_ARCHIVED


@pytest.mark.asyncio
async def test_archive_fork_appends_no_version(client):
    """Archive retains versions read-only and appends no new one (Decision 5)."""
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )
    await client.post(f"/internal/forks/{rid}/archive", headers=_hdr())

    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        versions = (
            (await db.execute(select(ForkVersion).where(ForkVersion.fork_id == fork.id)))
            .scalars()
            .all()
        )
        assert [v.version_number for v in versions] == [1]


# --- GET /internal/forks: list ACTIVE forks for the archive reconciler (phase 3) ---


@pytest.mark.asyncio
async def test_list_active_forks_requires_internal_token(client):
    resp = await client.get("/internal/forks", headers={"X-Internal-Token": "wrong"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_list_active_forks_missing_token(client):
    resp = await client.get("/internal/forks")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_list_active_forks_empty(client):
    resp = await client.get("/internal/forks", headers=_hdr())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reservation_ids"] == []
    assert body["total"] == 0


@pytest.mark.asyncio
async def test_list_active_forks_excludes_archived(client):
    active_a = uuid.uuid4()
    active_b = uuid.uuid4()
    archived = uuid.uuid4()
    for rid in (active_a, active_b, archived):
        await client.post(
            "/internal/forks",
            json={"reservation_id": str(rid), "member_device_ids": []},
            headers=_hdr(),
        )
    # Freeze one so it drops out of the ACTIVE listing.
    await client.post(f"/internal/forks/{archived}/archive", headers=_hdr())

    resp = await client.get("/internal/forks", headers=_hdr())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 2
    ids = set(body["reservation_ids"])
    assert ids == {str(active_a), str(active_b)}
    assert str(archived) not in ids


@pytest.mark.asyncio
async def test_list_active_forks_pagination(client):
    rids = [uuid.uuid4() for _ in range(3)]
    for rid in rids:
        await client.post(
            "/internal/forks",
            json={"reservation_id": str(rid), "member_device_ids": []},
            headers=_hdr(),
        )

    first = await client.get("/internal/forks", params={"skip": 0, "limit": 2}, headers=_hdr())
    assert first.status_code == 200, first.text
    fb = first.json()
    assert fb["total"] == 3
    assert len(fb["reservation_ids"]) == 2

    second = await client.get("/internal/forks", params={"skip": 2, "limit": 2}, headers=_hdr())
    sb = second.json()
    assert sb["total"] == 3
    assert len(sb["reservation_ids"]) == 1

    # The two pages together cover every ACTIVE fork with no overlap.
    combined = set(fb["reservation_ids"]) | set(sb["reservation_ids"])
    assert combined == {str(r) for r in rids}


@pytest.mark.asyncio
async def test_list_active_forks_reports_latest_fork_version(client):
    """The additive `forks` array pairs each ACTIVE reservation with its latest version.

    ADR 0007 Decision 2: reservations' wiring-staging heal compares this per-reservation
    latest fork_version against its ledger. A freshly created fork sits at v1; a save
    appends v2, and the listing must report the newest, not v1. reservation_ids stays in
    lockstep as the backward-compatible view the archive reconciler reads.
    """
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    saved = uuid.uuid4()  # fork gets a save, advancing to v2
    fresh = uuid.uuid4()  # fork stays at v1
    for rid in (saved, fresh):
        await client.post(
            "/internal/forks",
            json={"reservation_id": str(rid), "member_device_ids": []},
            headers=_hdr(),
        )
    save_resp = await client.post(
        f"/internal/forks/{saved}/save",
        json={
            "canvas_data": _canvas([a, b], [(0, 1)]),
            "member_device_ids": _members(_canvas([a, b], [(0, 1)])),
        },
        headers=_hdr(),
    )
    assert save_resp.status_code == 200, save_resp.text
    assert save_resp.json()["version_number"] == 2

    resp = await client.get("/internal/forks", headers=_hdr())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    version_by_rid = {e["reservation_id"]: e["latest_fork_version"] for e in body["forks"]}
    assert version_by_rid[str(saved)] == 2
    assert version_by_rid[str(fresh)] == 1
    # forks and reservation_ids describe the same page.
    assert set(version_by_rid) == set(body["reservation_ids"])


@pytest.mark.asyncio
async def test_save_fork_delta_carries_physical_connection_id(client):
    """A built wire in the save delta carries its backing physical_connection_id.

    ADR 0007 Decision 3: reservations relays this wire shape verbatim into
    reservation.wiring_changed so execution applies the recorded hop verbatim
    (Decision 5). The built wire's physical_connection_id must equal the id of the
    physical Connection backing that hop.
    """
    a, b = uuid.uuid4(), uuid.uuid4()
    physical_id = await _make_physical(a, "a0", b, "b0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, b], [(0, 1)]),
            "member_device_ids": _members(_canvas([a, b], [(0, 1)])),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    built = resp.json()["built"]
    assert len(built) == 1
    assert built[0]["physical_connection_id"] == str(physical_id)


# --- edge_key: per-edge hop grouping (issue #345 P3b) ---


@pytest.mark.asyncio
async def test_create_fork_snapshot_persists_edge_key(client):
    """The activation snapshot stamps each hop with its originating canvas edge id."""
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    canvas = {
        "nodes": [
            {"id": "n0", "data": {"device": {"id": str(a)}}},
            {"id": "n1", "data": {"device": {"id": str(b)}}},
        ],
        "edges": [{"id": "edge-xyz", "source": "n0", "target": "n1"}],
    }
    topo_id, _ = await _make_topology_with_version(canvas)
    rid = uuid.uuid4()
    resp = await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": _members(canvas),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 201, resp.text
    conns = await _fork_connections(uuid.UUID(resp.json()["fork_id"]))
    assert len(conns) == 1
    assert conns[0].edge_key == "edge-xyz"


@pytest.mark.asyncio
async def test_save_persists_edge_key_on_built_wire(client):
    """The save insert path stamps the built row and its delta with the canvas edge id."""
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, b], [(0, 1)]),
            "member_device_ids": _members(_canvas([a, b], [(0, 1)])),
        },  # _canvas numbers edges "e0"
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    built = resp.json()["built"]
    assert len(built) == 1
    assert built[0]["edge_key"] == "e0"

    conns = await _fork_connections(uuid.UUID(resp.json()["fork_id"]))
    assert len(conns) == 1
    assert conns[0].edge_key == "e0"


@pytest.mark.asyncio
async def test_save_groups_hops_per_edge(client):
    """A multi-hop edge's hops share one edge_key; a second edge's hop carries another.

    The core P3b need (issue #345): the execution consumer groups switch-touching hops
    by the canvas edge they came from. Edge e0 (A-B) resolves over an off-canvas patch
    panel into two hops; edge e1 (C-D) resolves to one. Both e0 hops carry "e0", the e1
    hop carries "e1", so the flattened hop list stays regroupable per edge.
    """
    a, p, b, c, d = (uuid.uuid4() for _ in range(5))
    await _make_physical(a, "a0", p, "p1")
    await _make_physical(p, "p2", b, "b0")
    await _make_physical(c, "c0", d, "d0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    # nodes n0..n3 -> a,b,c,d; edges e0 = A-B (multi-hop via P), e1 = C-D (single hop).
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, b, c, d], [(0, 1), (2, 3)]),
            "member_device_ids": _members(_canvas([a, b, c, d], [(0, 1), (2, 3)])),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    built = resp.json()["built"]
    by_key: dict = {}
    for wire in built:
        by_key.setdefault(wire["edge_key"], []).append(wire)
    assert set(by_key) == {"e0", "e1"}
    assert len(by_key["e0"]) == 2  # both hops of the A-B edge share its id
    assert len(by_key["e1"]) == 1


@pytest.mark.asyncio
async def test_save_edge_id_only_change_reconciles_as_unchanged(client):
    """CRITICAL invariant: edge_key is NOT part of connection identity (ADR 0006 D3).

    A re-save that changes ONLY the canvas edge id, over the same physical hop, must
    reconcile as unchanged (no release, no build). If edge_key joined the identity this
    would churn as a release plus build. The row takes the line's present id (#2283).
    """
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    parent_canvas = _canvas([a, b], [(0, 1)])  # snapshotted with edge id "e0"
    topo_id, _ = await _make_topology_with_version(parent_canvas)
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": _members(parent_canvas),
        },
        headers=_hdr(),
    )

    # Same devices and ports, DIFFERENT edge id.
    renamed = {
        "nodes": [
            {"id": "n0", "data": {"device": {"id": str(a)}}},
            {"id": "n1", "data": {"device": {"id": str(b)}}},
        ],
        "edges": [{"id": "renamed-edge", "source": "n0", "target": "n1"}],
    }
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": renamed, "member_device_ids": _members(renamed)},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["unchanged_count"] == 1
    assert body["released"] == []
    assert body["built"] == []

    conns = await _fork_connections(uuid.UUID(body["fork_id"]))
    assert [c.edge_key for c in conns] == ["renamed-edge"]


@pytest.mark.asyncio
async def test_save_tolerates_edge_without_id(client):
    """The hops of a canvas edge carrying no id share a key made from the line, end to
    end, so execution groups them as it groups any line's (TOPO-FORK-27)."""
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    no_id_canvas = {
        "nodes": [
            {"id": "n0", "data": {"device": {"id": str(a)}}},
            {"id": "n1", "data": {"device": {"id": str(b)}}},
        ],
        "edges": [{"source": "n0", "target": "n1"}],  # no "id" key
    }
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": no_id_canvas, "member_device_ids": _members(no_id_canvas)},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    built = resp.json()["built"]
    assert len(built) == 1
    made = built[0]["edge_key"]
    assert made.startswith("line:")

    conns = await _fork_connections(uuid.UUID(resp.json()["fork_id"]))
    assert conns[0].edge_key == made

    # The GET surface reports the same one.
    get = await client.get(f"/internal/forks/{rid}", headers=_hdr())
    assert get.status_code == 200
    assert get.json()["connections"][0]["edge_key"] == made


@pytest.mark.asyncio
async def test_get_fork_connections_carry_edge_key(client):
    """The internal fork GET exposes edge_key on each fork_connections entry."""
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )
    await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, b], [(0, 1)]),
            "member_device_ids": _members(_canvas([a, b], [(0, 1)])),
        },  # edge id "e0"
        headers=_hdr(),
    )

    get = await client.get(f"/internal/forks/{rid}", headers=_hdr())
    assert get.status_code == 200, get.text
    conns = get.json()["connections"]
    assert len(conns) == 1
    assert conns[0]["edge_key"] == "e0"


# --- Network element attachments (ADR 0012 phase 1, issue #22) ---


def _element_node(node_id: str, element_id: str | None) -> dict:
    data = {"element_type": "vlan_segment", "label": "Segment"}
    if element_id is not None:
        data["id"] = element_id
    return {"id": node_id, "type": "networkElementNode", "data": {"element": data}}


def _attachment_canvas(
    device_id: uuid.UUID,
    *,
    element_id: str | None = "elem-1",
    source_port_name: str | None = "eth0",
    device_is_source: bool = True,
) -> dict:
    device_node = {"id": "nDev", "data": {"device": {"id": str(device_id)}}}
    element_node = _element_node("nElem", element_id)
    source = "nDev" if device_is_source else "nElem"
    target = "nElem" if device_is_source else "nDev"
    edge_data = (
        {"source_port_name": source_port_name}
        if device_is_source
        else {"target_port_name": source_port_name}
    )
    return {
        "nodes": [device_node, element_node],
        "edges": [{"id": "attach-1", "source": source, "target": target, "data": edge_data}],
    }


def test_node_to_element_map_reads_element_id():
    from app.services.fork_save_service import node_to_element_map

    canvas = {
        "nodes": [
            {"id": "n0", "data": {"device": {"id": str(uuid.uuid4())}}},
            _element_node("n1", "elem-abc"),
        ]
    }
    mapping = node_to_element_map(canvas)
    assert mapping == {"n1": "elem-abc"}


def test_node_to_element_map_falls_back_to_node_id_when_element_id_absent():
    from app.services.fork_save_service import node_to_element_map

    canvas = {"nodes": [_element_node("n1", None)]}
    mapping = node_to_element_map(canvas)
    assert mapping == {"n1": "n1"}


def test_node_to_element_map_ignores_non_element_nodes():
    from app.services.fork_save_service import node_to_element_map

    canvas = {
        "nodes": [
            {"id": "n0", "data": {"device": {"id": str(uuid.uuid4())}}},
            {"id": "n1", "type": "dynamicPlaceholderNode", "data": {}},
        ]
    }
    assert node_to_element_map(canvas) == {}


@pytest.mark.asyncio
async def test_resolve_canvas_wiring_element_edge_yields_no_specs_and_reports_count():
    """An element attachment edge contributes zero WireSpecs and is counted."""
    from app.services.fork_save_service import resolve_canvas_wiring

    device_id = uuid.uuid4()
    canvas = _attachment_canvas(device_id)
    async with TestSessionLocal() as db:
        resolution = await resolve_canvas_wiring(db, canvas)
    assert resolution.specs == []
    assert resolution.element_attachments_skipped == 1


@pytest.mark.asyncio
async def test_resolve_canvas_wiring_element_edge_either_direction_skipped():
    """Element-first canvases skip identically to device-first ones."""
    from app.services.fork_save_service import resolve_canvas_wiring

    device_id = uuid.uuid4()
    canvas = _attachment_canvas(device_id, device_is_source=False, source_port_name="eth0")
    async with TestSessionLocal() as db:
        resolution = await resolve_canvas_wiring(db, canvas)
    assert resolution.specs == []
    assert resolution.element_attachments_skipped == 1


@pytest.mark.asyncio
async def test_resolve_canvas_wiring_broken_non_element_edge_still_skips_silently():
    """A genuinely broken (non-element) edge keeps the old silent continue: skipped,
    but NOT counted as an element attachment.
    """
    from app.services.fork_save_service import resolve_canvas_wiring

    canvas = {
        "nodes": [{"id": "n0", "data": {"device": {"id": str(uuid.uuid4())}}}],
        "edges": [{"id": "broken", "source": "n0", "target": "does-not-exist"}],
    }
    async with TestSessionLocal() as db:
        resolution = await resolve_canvas_wiring(db, canvas)
    assert resolution.specs == []
    assert resolution.element_attachments_skipped == 0


@pytest.mark.asyncio
async def test_resolve_canvas_wiring_mixed_canvas_one_device_wire_three_attachments():
    """One device-to-device edge plus three element attachments yields exactly the
    device-to-device WireSpec and a count of 3.
    """
    from app.services.fork_save_service import resolve_canvas_wiring

    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")

    canvas = {
        "nodes": [
            {"id": "nA", "data": {"device": {"id": str(a)}}},
            {"id": "nB", "data": {"device": {"id": str(b)}}},
            _element_node("nE1", "elem-1"),
            _element_node("nE2", "elem-2"),
            _element_node("nE3", "elem-3"),
        ],
        "edges": [
            {"id": "wire", "source": "nA", "target": "nB"},
            {
                "id": "attach-1",
                "source": "nA",
                "target": "nE1",
                "data": {"source_port_name": "a1"},
            },
            {
                "id": "attach-2",
                "source": "nB",
                "target": "nE2",
                "data": {"source_port_name": "b1"},
            },
            {
                "id": "attach-3",
                "source": "nA",
                "target": "nE3",
                "data": {"source_port_name": "a2"},
            },
        ],
    }
    async with TestSessionLocal() as db:
        resolution = await resolve_canvas_wiring(db, canvas)
    assert resolution.element_attachments_skipped == 3
    assert len(resolution.specs) == 1
    assert _endpoint_set(
        {
            "device_a_id": str(resolution.specs[0].device_a_id),
            "port_a": resolution.specs[0].port_a,
            "device_b_id": str(resolution.specs[0].device_b_id),
            "port_b": resolution.specs[0].port_b,
        }
    ) == frozenset({(str(a), "a0"), (str(b), "b0")})


@pytest.mark.asyncio
async def test_resolve_canvas_wiring_element_to_element_not_counted():
    """An element-to-element edge is a shape the validator rejects, so the resolver
    must not count it as an attachment: no WireSpec, and no increment of
    element_attachments_skipped either.
    """
    from app.services.fork_save_service import resolve_canvas_wiring

    canvas = {
        "nodes": [_element_node("nE1", "elem-1"), _element_node("nE2", "elem-2")],
        "edges": [{"id": "e2e", "source": "nE1", "target": "nE2", "data": {}}],
    }
    async with TestSessionLocal() as db:
        resolution = await resolve_canvas_wiring(db, canvas)
    assert resolution.specs == []
    assert resolution.element_attachments_skipped == 0


@pytest.mark.asyncio
async def test_resolve_canvas_wiring_element_edge_no_port_not_counted():
    """An element edge with an empty device-side port name is a shape the validator
    rejects (element_edge_no_port), so the resolver must not count it: no WireSpec,
    and no increment of element_attachments_skipped either.
    """
    from app.services.fork_save_service import resolve_canvas_wiring

    device_id = uuid.uuid4()
    canvas = _attachment_canvas(device_id, source_port_name=None)
    async with TestSessionLocal() as db:
        resolution = await resolve_canvas_wiring(db, canvas)
    assert resolution.specs == []
    assert resolution.element_attachments_skipped == 0


@pytest.mark.asyncio
async def test_resolve_canvas_wiring_valid_attachment_still_counted():
    """A genuine valid attachment (the validator-accepted shape) still counts 1,
    guarding against an overcorrection that stops counting anything.
    """
    from app.services.fork_save_service import resolve_canvas_wiring

    device_id = uuid.uuid4()
    canvas = _attachment_canvas(device_id)
    async with TestSessionLocal() as db:
        resolution = await resolve_canvas_wiring(db, canvas)
    assert resolution.specs == []
    assert resolution.element_attachments_skipped == 1


@pytest.mark.asyncio
async def test_resolve_canvas_wiring_without_a_fork_chooses_in_one_thread_hop():
    """S11 review fix, round 2, kept by BB-PATH-4: with no fork context (validation)
    a 3-edge canvas leaves the event loop exactly once for all its path choices,
    not once per edge, and still resolves all three hops."""
    from unittest.mock import patch

    from app.services import fork_save_service

    a, b, c, d = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    await _make_physical(b, "b1", c, "c0")
    await _make_physical(c, "c1", d, "d0")
    canvas = _canvas([a, b, c, d], [(0, 1), (1, 2), (2, 3)])

    real_to_thread = asyncio.to_thread
    hops: list[object] = []

    async def _counting_to_thread(func, /, *args, **kwargs):
        hops.append(func)
        return await real_to_thread(func, *args, **kwargs)

    async with TestSessionLocal() as db:
        with patch.object(fork_save_service.asyncio, "to_thread", new=_counting_to_thread):
            resolution = await resolve_canvas_wiring(db, canvas)
    assert len(hops) == 1
    assert len(resolution.specs) == 3


@pytest.mark.asyncio
async def test_resolve_canvas_wiring_accepts_a_prebuilt_graph():
    """S11: an optional prebuilt `graph` skips resolve_canvas_wiring's own
    build_adjacency_graph load entirely."""
    from unittest.mock import AsyncMock, patch

    from app.services import fork_save_service

    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    canvas = _canvas([a, b], [(0, 1)])

    async with TestSessionLocal() as db:
        real_graph = await fork_save_service.build_adjacency_graph(db, device_ids={a, b})
        with patch.object(
            fork_save_service, "build_adjacency_graph", new=AsyncMock()
        ) as build_mock:
            resolution = await resolve_canvas_wiring(db, canvas, graph=real_graph)
    build_mock.assert_not_called()
    assert len(resolution.specs) == 1


@pytest.mark.asyncio
async def test_save_fork_element_attachment_reports_skip_count_and_builds_nothing(client):
    """Saving a fork over a canvas with two element attachments builds zero
    fork_connections and reports element_attachments_skipped=2.
    """
    device_id = uuid.uuid4()
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    canvas = {
        "nodes": [
            {"id": "nDev", "data": {"device": {"id": str(device_id)}}},
            _element_node("nE1", "elem-1"),
            _element_node("nE2", "elem-2"),
        ],
        "edges": [
            {
                "id": "attach-1",
                "source": "nDev",
                "target": "nE1",
                "data": {"source_port_name": "eth0"},
            },
            {
                "id": "attach-2",
                "source": "nDev",
                "target": "nE2",
                "data": {"source_port_name": "eth1"},
            },
        ],
    }
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": canvas, "member_device_ids": _members(canvas)},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["built"] == []
    assert body["released"] == []
    assert body["unchanged_count"] == 0
    assert body["element_attachments_skipped"] == 2

    conns = await _fork_connections(uuid.UUID(body["fork_id"]))
    assert conns == []


@pytest.mark.asyncio
async def test_save_fork_mixed_canvas_wire_plus_attachments(client):
    """A save with one device-to-device wire and three attachments builds exactly
    the one wire and reports element_attachments_skipped=3.
    """
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )

    canvas = {
        "nodes": [
            {"id": "nA", "data": {"device": {"id": str(a)}}},
            {"id": "nB", "data": {"device": {"id": str(b)}}},
            _element_node("nE1", "elem-1"),
            _element_node("nE2", "elem-2"),
            _element_node("nE3", "elem-3"),
        ],
        "edges": [
            {"id": "wire", "source": "nA", "target": "nB"},
            {
                "id": "attach-1",
                "source": "nA",
                "target": "nE1",
                "data": {"source_port_name": "a1"},
            },
            {
                "id": "attach-2",
                "source": "nB",
                "target": "nE2",
                "data": {"source_port_name": "b1"},
            },
            {
                "id": "attach-3",
                "source": "nA",
                "target": "nE3",
                "data": {"source_port_name": "a2"},
            },
        ],
    }
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": canvas, "member_device_ids": _members(canvas)},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["built"]) == 1
    assert _endpoint_set(body["built"][0]) == frozenset({(str(a), "a0"), (str(b), "b0")})
    assert body["element_attachments_skipped"] == 3

    conns = await _fork_connections(uuid.UUID(body["fork_id"]))
    assert len(conns) == 1


def test_fork_save_response_element_attachments_skipped_defaults_to_zero():
    """ForkSaveResponse's new field defaults to 0 for a client that never sees it
    populated (e.g. constructed without the kwarg)."""
    from app.schemas.fork import ForkSaveResponse

    resp = ForkSaveResponse(
        fork_id=str(uuid.uuid4()),
        version_number=1,
        released=[],
        built=[],
        unchanged_count=0,
    )
    assert resp.element_attachments_skipped == 0


def test_fork_save_result_element_attachments_skipped_defaults_to_zero():
    """ForkSaveResult (the service-layer dataclass) defaults the field to 0 too, so
    the prune path and other construction sites are unaffected."""
    from app.services.fork_save_service import ForkSaveResult

    result = ForkSaveResult(
        fork_id=uuid.uuid4(),
        version_number=1,
        released=[],
        built=[],
        unchanged_count=0,
    )
    assert result.element_attachments_skipped == 0


@pytest.mark.asyncio
async def test_create_fork_skips_element_attachment_in_parent_canvas(client):
    """Fork-on-activation snapshotting (_snapshot_connections) also skips an element
    attachment edge in the parent canvas: it contributes zero fork_connections and
    does not error, sharing resolve_canvas_wiring with the save path.
    """
    dev_a = uuid.uuid4()
    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": str(dev_a)}}},
            _element_node("n2", "elem-1"),
        ],
        "edges": [
            {
                "id": "attach-1",
                "source": "n1",
                "target": "n2",
                "data": {"source_port_name": "eth0"},
            }
        ],
    }
    async with TestSessionLocal() as db:
        topo = Topology(name="t", created_by=uuid.uuid4(), canvas_data=canvas)
        db.add(topo)
        await db.flush()
        db.add(
            TopologyVersion(
                topology_id=topo.id,
                version_number=1,
                canvas_data=canvas,
                name="t",
                created_by=uuid.uuid4(),
            )
        )
        await db.commit()
        topo_id = topo.id

    rid = uuid.uuid4()
    resp = await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": _members(canvas),
        },
        headers=_hdr(),
    )
    assert resp.status_code == 201, resp.text

    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        conns = (
            (await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork.id)))
            .scalars()
            .all()
        )
        assert conns == []


# --- Endpoint-membership enforcement (2026-09-04 sweep finding, D2) -------------
#
# Fork saves and activation snapshots must check the canvas's endpoint devices
# against the reservation's membership, or a user can drive provisioning onto
# devices they do not hold. assert_endpoints_are_members checks canvas ENDPOINT
# nodes only (node_to_device_map), never WireSpec/hop devices: transit gear on a
# resolved path is legitimately non-member, and a network element node is not a
# device at all.


@pytest.mark.asyncio
async def test_save_fork_non_member_endpoint_409(client):
    """A canvas naming a device outside member_device_ids is refused with 409 and
    leaves fork_connections and fork_versions untouched."""
    a, b, foreign = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", foreign, "f0")
    rid = uuid.uuid4()
    create_resp = await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": [str(a), str(b)]},
        headers=_hdr(),
    )
    fork_id = uuid.UUID(create_resp.json()["fork_id"])

    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, foreign], [(0, 1)]),
            "member_device_ids": [str(a), str(b)],
        },
        headers=_hdr(),
    )
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "fork_device_not_member",
        "device_ids": [str(foreign)],
    }

    # No wiring and no new version: the refused save touched nothing.
    assert await _fork_connections(fork_id) == []
    async with TestSessionLocal() as db:
        versions = (
            (await db.execute(select(ForkVersion).where(ForkVersion.fork_id == fork_id)))
            .scalars()
            .all()
        )
        assert len(versions) == 1
        assert versions[0].version_number == 1


@pytest.mark.asyncio
async def test_save_fork_transit_device_need_not_be_member(client):
    """A resolved path's transit device need not be a reservation member: only
    canvas ENDPOINT nodes are checked, never a resolved hop's interior devices.

    Mirrors test_save_fork_resolves_multi_hop_path, but member_device_ids is
    deliberately narrowed to just the two canvas endpoints, proving the asymmetry:
    widening the check to WireSpec/hop devices would break this legitimate case.
    """
    a, transit, b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", transit, "t1")
    await _make_physical(transit, "t2", b, "b0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": [str(a), str(b)]},
        headers=_hdr(),
    )

    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={
            "canvas_data": _canvas([a, b], [(0, 1)]),
            "member_device_ids": [str(a), str(b)],
        },
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    built = resp.json()["built"]
    assert len(built) == 2
    got = {_endpoint_set(d) for d in built}
    assert frozenset({(str(a), "a0"), (str(transit), "t1")}) in got
    assert frozenset({(str(transit), "t2"), (str(b), "b0")}) in got


@pytest.mark.asyncio
async def test_create_fork_non_member_endpoint_409_writes_nothing(client):
    """create_fork refuses a parent canvas naming a foreign device before the fork
    row is even added: no reservation_fork, fork_connections, or fork_versions row
    survives."""
    a, foreign = uuid.uuid4(), uuid.uuid4()
    canvas = _canvas([a, foreign], [(0, 1)])
    topo_id, _ = await _make_topology_with_version(canvas)
    rid = uuid.uuid4()

    resp = await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(rid),
            "parent_topology_id": str(topo_id),
            "member_device_ids": [str(a)],
        },
        headers=_hdr(),
    )
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "fork_device_not_member",
        "device_ids": [str(foreign)],
    }

    async with TestSessionLocal() as db:
        forks = (
            (await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid)))
            .scalars()
            .all()
        )
        assert forks == []
        assert (await db.execute(select(ForkConnection))).scalars().all() == []
        assert (await db.execute(select(ForkVersion))).scalars().all() == []


@pytest.mark.asyncio
async def test_create_fork_missing_member_device_ids_422(client):
    """member_device_ids is required, not optional: omitting it fails closed."""
    resp = await client.post(
        "/internal/forks",
        json={"reservation_id": str(uuid.uuid4())},
        headers=_hdr(),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_save_fork_missing_member_device_ids_422(client):
    """member_device_ids is required, not optional: omitting it fails closed."""
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": {"nodes": [], "edges": []}},
        headers=_hdr(),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_save_fork_element_node_ignored_by_membership_check(client):
    """A network element node is not a device (node_to_device_map never includes
    one), so it is never checked against member_device_ids even though its own id
    is never itself a reservation member."""
    a, b = uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", b, "b0")
    rid = uuid.uuid4()
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": [str(a), str(b)]},
        headers=_hdr(),
    )

    canvas = {
        "nodes": [
            {"id": "n0", "data": {"device": {"id": str(a)}}},
            {"id": "n1", "data": {"device": {"id": str(b)}}},
            {
                "id": "elem",
                "type": "networkElementNode",
                "data": {"element": {"id": "some-element-id"}},
            },
        ],
        "edges": [
            {"id": "e0", "source": "n0", "target": "n1"},
            {
                "id": "e1",
                "source": "n0",
                "target": "elem",
                "data": {"source_port_name": "a0"},
            },
        ],
    }
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": canvas, "member_device_ids": [str(a), str(b)]},
        headers=_hdr(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["element_attachments_skipped"] == 1


# --- GET /internal/forks/{reservation_id} on behalf of a user (issue #1008) ---


def _bearer(role: str, sub: uuid.UUID | None = None) -> str:
    import jwt

    token = jwt.encode(
        {"sub": str(sub or uuid.uuid4()), "username": "owner", "role": role},
        settings.secret_key,
        algorithm=settings.algorithm,
    )
    return f"Bearer {token}"


async def _fork_through_hidden_transit(client) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """A fork whose one canvas edge A to B resolves through an off-canvas transit
    device T (two cables, two fork hops). Returns (reservation_id, a, t, b)."""
    a, t, b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _make_physical(a, "a0", t, "t-in")
    await _make_physical(t, "t-out", b, "b0")
    rid = uuid.uuid4()
    canvas = _canvas([a, b], [(0, 1)])
    await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": []},
        headers=_hdr(),
    )
    saved = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": canvas, "member_device_ids": _members(canvas)},
        headers=_hdr(),
    )
    assert saved.status_code == 200, saved.text
    assert len(saved.json()["built"]) == 2
    return rid, a, t, b


def _ends(row: dict) -> set[tuple]:
    return {(row["device_a_id"], row["port_a"]), (row["device_b_id"], row["port_b"])}


@pytest.mark.asyncio
async def test_get_fork_on_behalf_of_non_admin_redacts_hidden_transit(client):
    rid, a, t, b = await _fork_through_hidden_transit(client)
    fetch = AsyncMock(return_value={a, b})
    with patch("app.services.visible_devices.fetch_visible_device_ids", fetch):
        resp = await client.get(
            f"/internal/forks/{rid}",
            headers={**_hdr(), "Authorization": _bearer("user")},
        )
    assert resp.status_code == 200, resp.text
    rows = resp.json()["connections"]
    assert len(rows) == 2
    assert all(r["hidden"] is True for r in rows)
    assert all(r["physical_connection_id"] is None for r in rows)
    assert {frozenset(_ends(r)) for r in rows} == {
        frozenset({(str(a), "a0"), (None, None)}),
        frozenset({(None, None), (str(b), "b0")}),
    }
    assert str(t) not in resp.text
    assert "t-in" not in resp.text and "t-out" not in resp.text
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_fork_on_behalf_of_admin_and_service_callers_unredacted(client):
    rid, a, t, b = await _fork_through_hidden_transit(client)
    fetch = AsyncMock(return_value=set())
    with patch("app.services.visible_devices.fetch_visible_device_ids", fetch):
        admin = await client.get(
            f"/internal/forks/{rid}",
            headers={**_hdr(), "Authorization": _bearer("admin")},
        )
        service = await client.get(f"/internal/forks/{rid}", headers=_hdr())
    fetch.assert_not_awaited()
    for resp in (admin, service):
        assert resp.status_code == 200, resp.text
        rows = resp.json()["connections"]
        assert all(r["hidden"] is False for r in rows)
        assert all(r["physical_connection_id"] is not None for r in rows)
        ends = set().union(*(_ends(r) for r in rows))
        assert ends == {(str(a), "a0"), (str(t), "t-in"), (str(t), "t-out"), (str(b), "b0")}


@pytest.mark.asyncio
async def test_get_fork_on_behalf_of_visibility_unavailable_is_503(client):
    from app.services.visible_devices import VisibleDevicesUnavailableError

    rid, *_ = await _fork_through_hidden_transit(client)
    fetch = AsyncMock(side_effect=VisibleDevicesUnavailableError("boom"))
    with patch("app.services.visible_devices.fetch_visible_device_ids", fetch):
        resp = await client.get(
            f"/internal/forks/{rid}",
            headers={**_hdr(), "Authorization": _bearer("user")},
        )
    assert resp.status_code == 503
    assert resp.json() == {
        "detail": "Could not verify device visibility; the fork was not returned. "
        "Retry the request."
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("authorization", ["Bearer not-a-jwt", "Basic abc", "Bearer "])
async def test_get_fork_on_behalf_of_bad_bearer_is_401(client, authorization):
    """A forwarded identity that does not verify never degrades to the service view."""
    rid, *_ = await _fork_through_hidden_transit(client)
    resp = await client.get(
        f"/internal/forks/{rid}", headers={**_hdr(), "Authorization": authorization}
    )
    assert resp.status_code == 401
    assert resp.json() == {"detail": "Could not validate credentials"}


@pytest.mark.asyncio
async def test_get_fork_on_behalf_of_still_requires_internal_token(client):
    rid, *_ = await _fork_through_hidden_transit(client)
    resp = await client.get(
        f"/internal/forks/{rid}",
        headers={"X-Internal-Token": "wrong", "Authorization": _bearer("admin")},
    )
    assert resp.status_code == 403
