"""The topology save precondition (issue #1813, TOPO-EDIT-7).

`PUT /topologies/{id}` names the topology's `revision` as the caller read it
(`expected_revision`) and is written only while the stored row still holds it; a
canvas sent without one is accepted only onto a topology that has never stored a
canvas. Every writer of the row moves the revision, so a save built from a canvas
read before any of them is refused (409 `topology_changed`) instead of silently
replacing what they stored. These tests enumerate those writers, both refusals with
their exact bodies, the race between the route's check and its write, and how the
precondition's 409 is told apart from the edit lock's (TOPO-EDIT-4).
"""

import io
import json
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies import get_current_user_payload, require_admin
from app.main import app
from app.models.topology import Topology, TopologyVersion
from app.routes.topologies import REVISION_REQUIRED_MESSAGE, TOPOLOGY_CHANGED_MESSAGE
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, null, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

USER_ID = str(uuid.uuid4())
OTHER_USER_ID = str(uuid.uuid4())
USER_PAYLOAD = {"sub": USER_ID, "username": "owner", "role": "user"}
ADMIN_PAYLOAD = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)

CANVAS_1 = {"nodes": [{"id": "n1"}], "edges": []}
CANVAS_2 = {"nodes": [{"id": "n1"}, {"id": "n2"}], "edges": []}
CANVAS_3 = {"nodes": [{"id": "n3"}], "edges": []}


def _changed(current_revision: int) -> dict:
    return {
        "detail": {
            "error": "topology_changed",
            "message": TOPOLOGY_CHANGED_MESSAGE,
            "current_revision": current_revision,
        }
    }


REVISION_REQUIRED = {"detail": {"error": "revision_required", "message": REVISION_REQUIRED_MESSAGE}}


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _override_get_db() -> AsyncSession:
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture(autouse=True)
def _no_reservations():
    """No live reservation anywhere unless a test patches the lookup itself."""
    with (
        patch("app.routes.versions.find_blocking_reservations", AsyncMock(return_value=[])),
        patch("app.services.bulk_service.find_blocking_reservations", AsyncMock(return_value=[])),
        patch("app.services.bulk_service.resolve_caller_visibility", AsyncMock(return_value=None)),
    ):
        yield


@pytest.fixture
async def client():
    app.dependency_overrides[get_current_user_payload] = lambda: USER_PAYLOAD
    app.dependency_overrides[require_admin] = lambda: USER_PAYLOAD
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _as(payload: dict) -> None:
    app.dependency_overrides[get_current_user_payload] = lambda: payload


async def _create(client, name: str = "Lab") -> str:
    resp = await client.post("/topologies", json={"name": name})
    assert resp.status_code == 201, resp.text
    assert resp.json()["revision"] == 0
    return resp.json()["id"]


async def _put(client, topology_id: str, body: dict, **kwargs):
    return await client.put(f"/topologies/{topology_id}", json=body, **kwargs)


async def _stored(topology_id: str) -> tuple[int, dict | None, str, str | None, int]:
    """(revision, canvas, name, modified_by, version count) as stored."""
    async with TestSessionLocal() as session:
        row = (
            await session.execute(
                select(
                    Topology.revision, Topology.canvas_data, Topology.name, Topology.modified_by
                ).where(Topology.id == uuid.UUID(topology_id))
            )
        ).one()
        versions = (
            await session.execute(
                select(func.count())
                .select_from(TopologyVersion)
                .where(TopologyVersion.topology_id == uuid.UUID(topology_id))
            )
        ).scalar_one()
    modified_by = None if row.modified_by is None else str(row.modified_by)
    return row.revision, row.canvas_data, row.name, modified_by, versions


async def _saved_at_revision_1(client) -> str:
    topology_id = await _create(client)
    resp = await _put(client, topology_id, {"canvas_data": CANVAS_1, "expected_revision": 0})
    assert resp.status_code == 200, resp.text
    assert resp.json()["revision"] == 1
    return topology_id


# --- The revision: every writer of the row moves it ------------------------------


@pytest.mark.asyncio
async def test_every_read_answers_the_revision_and_every_write_adds_one(client):
    topology_id = await _create(client)
    assert (await client.get(f"/topologies/{topology_id}")).json()["revision"] == 0

    saved = await _put(client, topology_id, {"canvas_data": CANVAS_1, "expected_revision": 0})
    assert saved.json()["revision"] == 1
    renamed = await _put(client, topology_id, {"name": "Renamed"})
    assert renamed.json()["revision"] == 2
    saved = await _put(client, topology_id, {"canvas_data": CANVAS_2, "expected_revision": 2})
    assert saved.json()["revision"] == 3
    versions = (await client.get(f"/topologies/{topology_id}/versions")).json()["items"]
    oldest = versions[-1]["id"]
    restored = await client.post(f"/topologies/{topology_id}/versions/{oldest}/restore", json={})
    assert restored.status_code == 200, restored.text
    assert restored.json()["revision"] == 4

    assert (await client.get(f"/topologies/{topology_id}")).json()["revision"] == 4
    listed = (await client.get("/topologies")).json()["items"]
    assert [(t["id"], t["revision"]) for t in listed] == [(topology_id, 4)]
    assert (await _stored(topology_id))[:2] == (4, CANVAS_1)


@pytest.mark.asyncio
async def test_a_restore_that_changes_nothing_on_the_row_leaves_the_revision(client):
    """The revision counts writes of the row: restoring the version the row already
    holds, by the user who last wrote it, appends a version (TOPO-TVER-3) but
    updates no column, so a save naming the revision read before it is still
    built from the stored canvas and is written."""
    topology_id = await _saved_at_revision_1(client)
    version_id = (await client.get(f"/topologies/{topology_id}/versions")).json()["items"][0]["id"]
    restored = await client.post(
        f"/topologies/{topology_id}/versions/{version_id}/restore", json={}
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["revision"] == 1
    assert (await _stored(topology_id))[4] == 2
    resp = await _put(client, topology_id, {"canvas_data": CANVAS_2, "expected_revision": 1})
    assert resp.status_code == 200, resp.text


async def _read_by_the_editor_at_revision_2(client) -> str:
    """Two saved versions (CANVAS_3 then CANVAS_1); the editor read revision 2."""
    topology_id = await _create(client)
    for revision, canvas in ((0, CANVAS_3), (1, CANVAS_1)):
        resp = await _put(
            client, topology_id, {"canvas_data": canvas, "expected_revision": revision}
        )
        assert resp.status_code == 200, resp.text
    return topology_id


async def _another_tab_saves(client, topology_id: str) -> None:
    resp = await _put(client, topology_id, {"canvas_data": CANVAS_2, "expected_revision": 2})
    assert resp.status_code == 200, resp.text


async def _another_tab_restores(client, topology_id: str) -> None:
    versions = (await client.get(f"/topologies/{topology_id}/versions")).json()["items"]
    resp = await client.post(
        f"/topologies/{topology_id}/versions/{versions[-1]['id']}/restore", json={}
    )
    assert resp.status_code == 200, resp.text


async def _someone_renames(client, topology_id: str) -> None:
    resp = await _put(client, topology_id, {"name": "Renamed elsewhere"})
    assert resp.status_code == 200, resp.text


async def _an_import_updates(client, topology_id: str) -> None:
    _as(ADMIN_PAYLOAD)
    items = [{"name": "Lab", "canvas": CANVAS_2}]
    resp = await client.post(
        "/topologies/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    _as(USER_PAYLOAD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["rows"][0]["action"] == "update", resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "other_writer",
    [_another_tab_saves, _another_tab_restores, _someone_renames, _an_import_updates],
    ids=["a save from another tab", "a restore", "a rename", "an import update"],
)
async def test_a_save_built_before_another_write_is_409_and_writes_nothing(client, other_writer):
    """The editor read revision 2; any other writer of the row then moves it to 3,
    so the editor's save naming 2 is refused with the current revision and stores
    nothing: not its canvas, not its name, not a version, not its caller as
    modified_by."""
    topology_id = await _read_by_the_editor_at_revision_2(client)
    await other_writer(client, topology_id)
    before = await _stored(topology_id)
    assert before[0] == 3
    assert before[1] != CANVAS_1 or before[2] != "Lab"

    _as({"sub": OTHER_USER_ID, "username": "other", "role": "admin"})
    resp = await _put(
        client, topology_id, {"canvas_data": CANVAS_1, "expected_revision": 2, "name": "Mine"}
    )

    assert (resp.status_code, resp.json()) == (409, _changed(3))
    assert await _stored(topology_id) == before


@pytest.mark.asyncio
async def test_a_save_naming_the_stored_revision_is_written_once_and_moves_it(client):
    topology_id = await _saved_at_revision_1(client)
    resp = await _put(
        client, topology_id, {"canvas_data": CANVAS_2, "expected_revision": 1, "name": "Two"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["revision"] == 2
    assert await _stored(topology_id) == (2, CANVAS_2, "Two", USER_ID, 2)
    # The same revision named again is now stale.
    again = await _put(client, topology_id, {"canvas_data": CANVAS_3, "expected_revision": 1})
    assert (again.status_code, again.json()) == (409, _changed(2))


@pytest.mark.asyncio
async def test_a_revision_ahead_of_the_stored_one_is_409_too(client):
    topology_id = await _saved_at_revision_1(client)
    resp = await _put(client, topology_id, {"canvas_data": CANVAS_2, "expected_revision": 2})
    assert (resp.status_code, resp.json()) == (409, _changed(1))
    assert (await _stored(topology_id))[:2] == (1, CANVAS_1)


@pytest.mark.asyncio
async def test_a_no_op_save_naming_the_stored_revision_appends_no_version_and_moves_it(client):
    """TOPO-TVER-1 is unchanged: the same canvas appends no version; the write still
    happens (modified_by, the derived fields), so the revision moves."""
    topology_id = await _saved_at_revision_1(client)
    resp = await _put(client, topology_id, {"canvas_data": CANVAS_1, "expected_revision": 1})
    assert resp.status_code == 200, resp.text
    assert resp.json()["revision"] == 2
    assert (await _stored(topology_id))[4] == 1
    stale = await _put(client, topology_id, {"canvas_data": CANVAS_1, "expected_revision": 1})
    assert (stale.status_code, stale.json()) == (409, _changed(2))


# --- A save naming no revision ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_canvas_naming_no_revision_is_the_first_write_onto_a_new_topology(client):
    topology_id = await _create(client)
    resp = await _put(client, topology_id, {"canvas_data": CANVAS_1})
    assert resp.status_code == 200, resp.text
    assert resp.json()["revision"] == 1
    assert (await _stored(topology_id))[:2] == (1, CANVAS_1)


@pytest.mark.asyncio
async def test_a_canvas_naming_no_revision_is_the_first_write_onto_an_sql_null_canvas(client):
    """No stored canvas is the JSON value null (what `POST /topologies` leaves) or SQL
    NULL (a row written outside the ORM's JSON handling); the write's own precondition
    (`no_stored_canvas`) reads both as no canvas, as the route's check does."""
    topology_id = await _create(client)
    row_id = uuid.UUID(topology_id)
    async with TestSessionLocal() as session:
        await session.execute(
            update(Topology).where(Topology.id == row_id).values(canvas_data=null())
        )
        await session.commit()
        sql_null = (
            await session.execute(
                select(func.count())
                .select_from(Topology)
                .where(Topology.id == row_id, Topology.canvas_data.is_(None))
            )
        ).scalar_one()
    assert sql_null == 1
    revision = (await _stored(topology_id))[0]
    resp = await _put(client, topology_id, {"canvas_data": CANVAS_1})
    assert resp.status_code == 200, resp.text
    assert resp.json()["revision"] == revision + 1
    assert (await _stored(topology_id))[:2] == (revision + 1, CANVAS_1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored",
    [CANVAS_1, {"nodes": [], "edges": []}],
    ids=["a canvas with nodes", "an empty canvas"],
)
async def test_a_canvas_naming_no_revision_over_a_stored_canvas_is_428(client, stored):
    topology_id = await _create(client)
    first = await _put(client, topology_id, {"canvas_data": stored, "expected_revision": 0})
    assert first.status_code == 200, first.text
    before = await _stored(topology_id)

    with patch(
        "app.routes.topologies.find_blocking_reservations", AsyncMock(return_value=[])
    ) as lookup:
        resp = await _put(
            client,
            topology_id,
            {"canvas_data": CANVAS_3, "name": "Mine"},
            headers={"Authorization": "Bearer t"},
        )

    assert (resp.status_code, resp.json()) == (428, REVISION_REQUIRED)
    # Refused before the edit lock asks reservations.
    lookup.assert_not_called()
    assert await _stored(topology_id) == before


@pytest.mark.asyncio
async def test_a_rename_naming_no_revision_is_written_and_one_naming_a_stale_revision_is_409(
    client,
):
    topology_id = await _saved_at_revision_1(client)
    renamed = await _put(client, topology_id, {"name": "Renamed"})
    assert renamed.status_code == 200, renamed.text
    assert (await _stored(topology_id))[:3] == (2, CANVAS_1, "Renamed")

    stale = await _put(client, topology_id, {"name": "Again", "expected_revision": 1})
    assert (stale.status_code, stale.json()) == (409, _changed(2))
    assert (await _stored(topology_id))[2] == "Renamed"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [-1, 2_147_483_648, "one", 1.5, None])
async def test_an_expected_revision_outside_a_whole_number_from_0_is_422(client, value):
    topology_id = await _saved_at_revision_1(client)
    resp = await _put(client, topology_id, {"canvas_data": CANVAS_2, "expected_revision": value})
    if value is None:
        # An explicit null is the field left out: a canvas then needs the topology
        # to have none stored.
        assert (resp.status_code, resp.json()) == (428, REVISION_REQUIRED)
    else:
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"][0]["loc"] == ["body", "expected_revision"]
    assert (await _stored(topology_id))[:2] == (1, CANVAS_1)


@pytest.mark.asyncio
async def test_the_404_and_the_403_come_before_the_precondition(client):
    missing = await _put(
        client, str(uuid.uuid4()), {"canvas_data": CANVAS_1, "expected_revision": 9}
    )
    assert (missing.status_code, missing.json()) == (404, {"detail": "Topology not found"})

    topology_id = await _saved_at_revision_1(client)
    _as({"sub": OTHER_USER_ID, "username": "other", "role": "user"})
    forbidden = await _put(client, topology_id, {"canvas_data": CANVAS_2, "expected_revision": 9})
    assert (forbidden.status_code, forbidden.json()) == (
        403,
        {"detail": "Not authorized to update this topology"},
    )
    forbidden = await _put(client, topology_id, {"canvas_data": CANVAS_2})
    assert forbidden.status_code == 403


# --- The write itself is the arbiter: a writer between the check and the write ----


def _lock_lookup_that(action):
    """Patch the edit lock's reservations lookup, which a non-admin canvas change
    awaits between the route's precondition check and its write, to run `action`
    (a write from another session) and answer no reservation."""

    async def lookup(_topology_id):
        await action()
        return []

    return patch("app.routes.topologies.find_blocking_reservations", side_effect=lookup)


@pytest.mark.asyncio
async def test_a_write_committed_after_the_check_still_refuses_the_save(client):
    """The check passes on revision 1; another session then commits revision 2; the
    save's compare-and-swap matches no row, so the answer is 409 with revision 2 and
    the other session's canvas is kept, with no version of this save."""
    topology_id = await _saved_at_revision_1(client)

    async def other_session_saves():
        async with TestSessionLocal() as session:
            await session.execute(
                update(Topology)
                .where(Topology.id == uuid.UUID(topology_id))
                .values(canvas_data=CANVAS_2, revision=Topology.revision + 1)
            )
            await session.commit()

    with _lock_lookup_that(other_session_saves) as lookup:
        resp = await _put(
            client,
            topology_id,
            {"canvas_data": CANVAS_3, "expected_revision": 1},
            headers={"Authorization": "Bearer t"},
        )
    lookup.assert_awaited_once()
    assert (resp.status_code, resp.json()) == (409, _changed(2))
    assert (await _stored(topology_id))[:2] == (2, CANVAS_2)
    assert (await _stored(topology_id))[4] == 1


@pytest.mark.asyncio
async def test_a_canvas_stored_after_the_check_refuses_a_first_write_naming_no_revision(client):
    topology_id = await _create(client)

    async def other_session_saves():
        async with TestSessionLocal() as session:
            await session.execute(
                update(Topology)
                .where(Topology.id == uuid.UUID(topology_id))
                .values(canvas_data=CANVAS_2, revision=Topology.revision + 1)
            )
            await session.commit()

    with _lock_lookup_that(other_session_saves):
        resp = await _put(
            client, topology_id, {"canvas_data": CANVAS_3}, headers={"Authorization": "Bearer t"}
        )
    assert (resp.status_code, resp.json()) == (428, REVISION_REQUIRED)
    assert (await _stored(topology_id))[:2] == (1, CANVAS_2)


@pytest.mark.asyncio
async def test_a_topology_deleted_after_the_check_is_404(client):
    topology_id = await _saved_at_revision_1(client)

    async def other_session_deletes():
        async with TestSessionLocal() as session:
            await session.execute(delete(Topology).where(Topology.id == uuid.UUID(topology_id)))
            await session.commit()

    with _lock_lookup_that(other_session_deletes):
        resp = await _put(
            client,
            topology_id,
            {"canvas_data": CANVAS_3, "expected_revision": 1},
            headers={"Authorization": "Bearer t"},
        )
    assert (resp.status_code, resp.json()) == (404, {"detail": "Topology not found"})


# --- The precondition's 409 and the edit lock's ----------------------------------


@pytest.mark.asyncio
async def test_the_precondition_409_and_the_edit_lock_409_are_told_apart(client):
    """A stale save under another user's live reservation is refused by the
    precondition before reservations is asked; a save naming the stored revision is
    refused by the edit lock. Only the precondition's body has `error`."""
    topology_id = await _saved_at_revision_1(client)
    resp = await _put(client, topology_id, {"canvas_data": CANVAS_2, "expected_revision": 1})
    assert resp.status_code == 200, resp.text
    blocking = [{"id": "r1", "user_id": OTHER_USER_ID, "status": "ACTIVE", "end_time": None}]
    with patch(
        "app.routes.topologies.find_blocking_reservations", AsyncMock(return_value=blocking)
    ) as lookup:
        stale = await _put(
            client,
            topology_id,
            {"canvas_data": CANVAS_3, "expected_revision": 1},
            headers={"Authorization": "Bearer t"},
        )
        assert (stale.status_code, stale.json()) == (409, _changed(2))
        lookup.assert_not_called()

        locked = await _put(
            client,
            topology_id,
            {"canvas_data": CANVAS_3, "expected_revision": 2},
            headers={"Authorization": "Bearer t"},
        )
        lookup.assert_awaited_once()
    assert locked.status_code == 409
    assert "error" not in locked.json()["detail"]
    assert locked.json()["detail"]["reservations"] == [
        {"id": "r1", "status": "ACTIVE", "end_time": None}
    ]
    assert (await _stored(topology_id))[:2] == (2, CANVAS_2)
