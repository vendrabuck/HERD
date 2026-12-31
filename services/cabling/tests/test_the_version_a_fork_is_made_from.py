"""A fork create, or a validation, that names a version of the topology gets that version or
is refused, never another one's canvas (issue #2553; TOPO-FORK-2, TOPO-VAL-16).

Through the real routes. Reservations names the version a booking was judged by; everything
that can be written to the topology after that is a row of the first table.
"""

import uuid
from unittest.mock import patch

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.connection import Connection
from app.models.fork import ForkConnection, ForkVersion, ReservationFork
from app.models.topology import Topology, TopologyVersion
from app.services import fork_service
from herd_common.fork_parent import FORK_PARENT_VERSION_GONE_ERROR
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TOKEN = "token-2553"
HEADERS = {"X-Internal-Token": TOKEN}
A, B, C = (str(uuid.uuid4()) for _ in range(3))

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
Session = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client(monkeypatch):
    async def _get_db():
        async with Session() as session:
            yield session

    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    app.dependency_overrides[get_db] = _get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as made:
        yield made
    app.dependency_overrides.clear()


def _canvas(*device_ids: str) -> dict:
    return {
        "nodes": [{"id": f"n-{d}", "data": {"device": {"id": d}}} for d in device_ids],
        "edges": [],
    }


async def _topology(*canvases: dict, live: dict | None = None) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """A topology with one version for each canvas, the last one stored on it too unless
    `live` is. Returns its id and theirs."""
    async with Session() as db:
        owner = uuid.uuid4()
        topology = Topology(name="Lab", canvas_data=live or canvases[-1], created_by=owner)
        db.add(topology)
        await db.flush()
        versions = [
            TopologyVersion(
                topology_id=topology.id,
                version_number=number,
                canvas_data=canvas,
                name="Lab",
                created_by=owner,
            )
            for number, canvas in enumerate(canvases, start=1)
        ]
        db.add_all(versions)
        await db.commit()
        return topology.id, [version.id for version in versions]


async def _take_away(topology_id: uuid.UUID, version_id: uuid.UUID, what: str) -> None:
    """Delete the topology with its versions (the cascade, which SQLite does not run), or the
    one version."""
    gone = TopologyVersion.topology_id == topology_id
    if what == "version":
        gone = TopologyVersion.id == version_id
    async with Session() as db:
        await db.execute(delete(TopologyVersion).where(gone))
        if what == "topology":
            await db.execute(delete(Topology).where(Topology.id == topology_id))
        await db.commit()


async def _create(client, topology_id, version_id, *, reservation_id=None):
    return await client.post(
        "/internal/forks",
        json={
            "reservation_id": str(reservation_id or uuid.uuid4()),
            "parent_topology_id": str(topology_id),
            "parent_version_id": None if version_id is None else str(version_id),
            "member_device_ids": [A, B, C],
        },
        headers=HEADERS,
    )


@pytest.mark.parametrize(
    ("canvases", "named", "made_from"),
    [
        ([_canvas(A)], 0, 0),
        ([_canvas(A), _canvas(B)], 0, 0),
        ([_canvas(A), _canvas(B)], 1, 1),
        ([_canvas(A), _canvas(B), _canvas(A)], 1, 1),
        ([_canvas(A), _canvas(B), _canvas(C)], None, 2),
    ],
    ids=["the only one", "saved since", "the newest", "an older one restored since", "none named"],
)
async def test_the_fork_is_made_of_the_version_named_and_pins_it(
    client, canvases, named, made_from
):
    topology_id, versions = await _topology(*canvases)
    made = await _create(client, topology_id, None if named is None else versions[named])
    assert made.status_code == 201, made.text
    async with Session() as db:
        (fork,) = (await db.execute(select(ReservationFork))).scalars()
        assert fork.canvas_data == canvases[made_from]
        assert fork.parent_version_id == versions[made_from]


@pytest.mark.parametrize("what", ["version", "topology"])
async def test_a_version_that_is_gone_makes_no_fork_of_another(client, what):
    """The topology still has a newer version and a canvas of its own in the first row."""
    topology_id, versions = await _topology(_canvas(A), _canvas(B))
    await _take_away(topology_id, versions[0], what)
    refused = await _create(client, topology_id, versions[0])
    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        {
            "error": FORK_PARENT_VERSION_GONE_ERROR,
            "message": "The topology version this reservation was booked from is gone",
        },
    )
    async with Session() as db:
        for table in (ReservationFork, ForkVersion, ForkConnection):
            assert await db.scalar(select(func.count()).select_from(table)) == 0


async def test_a_create_sent_again_answers_the_fork_there_is_though_its_version_is_gone(client):
    topology_id, versions = await _topology(_canvas(A))
    rid = uuid.uuid4()
    first = await _create(client, topology_id, versions[0], reservation_id=rid)
    await _take_away(topology_id, versions[0], "topology")
    again = await _create(client, topology_id, versions[0], reservation_id=rid)
    assert (again.status_code, again.json()) == (201, first.json())


async def test_two_creates_of_one_reservation_at_once_make_one_fork_and_refuse_neither(client):
    """The second has read that there is no fork when the first commits one, which holds the
    ports the second is about to ask for. They are the reservation's own."""
    canvas = _canvas(A, B)
    canvas["edges"] = [{"id": "ab", "source": f"n-{A}", "target": f"n-{B}"}]
    topology_id, versions = await _topology(canvas)
    async with Session() as db:
        db.add(
            Connection(
                device_a_id=uuid.UUID(A),
                port_a="p1",
                device_b_id=uuid.UUID(B),
                port_b="p1",
                connection_type="ethernet",
                created_by="t",
            )
        )
        await db.commit()
    rid = uuid.uuid4()
    real, first = fork_service.take_device_set, []

    async def the_other_comes_first(*args):
        if not first:
            first.append(None)
            first[0] = await _create(client, topology_id, versions[0], reservation_id=rid)
        await real(*args)

    with patch.object(fork_service, "take_device_set", the_other_comes_first):
        second = await _create(client, topology_id, versions[0], reservation_id=rid)
    assert (first[0].status_code, second.status_code) == (201, 201), second.text
    assert first[0].json() == second.json()
    async with Session() as db:
        assert await db.scalar(select(func.count()).select_from(ForkConnection)) == 1


async def _judge(client, topology_id, **params):
    return await client.post(
        f"/topologies/{topology_id}/validate/internal", headers=HEADERS, params=params
    )


async def test_the_validation_judges_the_version_named_and_answers_no_revision_for_it(client):
    topology_id, versions = await _topology(_canvas(A), _canvas(B))
    for version_id, device in ((versions[0], A), (versions[1], B)):
        judged = await _judge(client, topology_id, version_id=str(version_id), l3="0")
        assert judged.status_code == 200, judged.text
        body = judged.json()
        assert body["device_ids"] == [device]
        assert (body["version_id"], body["revision"], body["name"]) == (
            str(version_id),
            None,
            "Lab",
        )
    newest = (await _judge(client, topology_id)).json()
    assert (newest["device_ids"], newest["revision"]) == ([B], 0)


@pytest.mark.parametrize("which", ["never stored", "another topology's", "gone"])
async def test_a_version_the_topology_does_not_have_is_a_404_not_the_newest(client, which):
    topology_id, versions = await _topology(_canvas(A), _canvas(B))
    _, others = await _topology(_canvas(C))
    await _take_away(topology_id, versions[0], "version")
    named = {"never stored": uuid.uuid4(), "another topology's": others[0], "gone": versions[0]}
    judged = await _judge(client, topology_id, version_id=str(named[which]))
    assert (judged.status_code, judged.json()) == (404, {"detail": "Topology not found"})
