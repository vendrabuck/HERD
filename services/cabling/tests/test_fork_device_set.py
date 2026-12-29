"""Cabling keeps the highest number of a reservation's device set it was told, and refuses a
fork write that carries a lower one (TOPO-ORDER-3).

Through the real routes on SQLite. What waits for whom between two connections is
`test_fork_device_set_live_pg.py`; the prune's own cases are in `test_fork_prune.py`.
"""

import itertools
import uuid

import pytest
from app.models.fork import ForkConnection, ForkDeviceSet, ReservationFork
from app.schemas import fork as fork_schemas
from app.services import fork_save_service, fork_service
from app.services.fork_device_set import take_device_set
from fastapi import HTTPException
from herd_common.fork_device_set import FORK_DEVICE_SET_CHANGED_ERROR, MAX_DEVICE_SET_NUMBER
from pydantic import BaseModel
from sqlalchemy import func, select

from tests.test_fork_versions import (  # noqa: F401
    TestSessionLocal,
    _canvas,
    _hdr,
    _internal_token,
    _make_physical,
    _make_topology_with_version,
    client,
    setup_db,
)

MESSAGE = "The reservation's devices changed, so this was not stored."


def _refusal(told: int) -> dict:
    return {"error": FORK_DEVICE_SET_CHANGED_ERROR, "message": MESSAGE, "number": told}


async def _told(reservation_id: uuid.UUID) -> int | None:
    async with TestSessionLocal() as db:
        return await db.scalar(
            select(ForkDeviceSet.number).where(ForkDeviceSet.reservation_id == reservation_id)
        )


async def _take(reservation_id: uuid.UUID, number: int | None) -> None:
    async with TestSessionLocal() as db:
        await take_device_set(db, reservation_id, number)
        await db.commit()


# --- the comparison ---


@pytest.mark.parametrize(
    ("told", "number", "kept"),
    [(None, 0, 0), (None, 7, 7), (5, 5, 5), (5, 6, 6), (5, 9, 9), (5, None, 5), (None, None, None)],
)
async def test_the_highest_number_is_kept(told, number, kept):
    rid, other = uuid.uuid4(), uuid.uuid4()
    await _take(other, 3)
    if told is not None:
        await _take(rid, told)
    await _take(rid, number)
    assert (await _told(rid), await _told(other)) == (kept, 3)


@pytest.mark.parametrize("number", [0, 4])
async def test_a_lower_number_is_refused_and_the_highest_named(number):
    rid = uuid.uuid4()
    await _take(uuid.uuid4(), 9)
    await _take(rid, 5)
    with pytest.raises(HTTPException) as refused:
        await _take(rid, number)
    assert (refused.value.status_code, refused.value.detail) == (409, _refusal(5))
    assert await _told(rid) == 5


async def test_the_numbers_come_in_any_order_and_the_highest_stays():
    for order in itertools.permutations((1, 2, 3, 3)):
        rid, highest = uuid.uuid4(), 0
        for number in order:
            if number < highest:
                with pytest.raises(HTTPException):
                    await _take(rid, number)
            else:
                await _take(rid, number)
            highest = max(highest, number)
            assert await _told(rid) == highest


async def test_a_number_belongs_to_the_transaction_that_took_it():
    rid = uuid.uuid4()
    await _take(rid, 1)
    async with TestSessionLocal() as db:
        await take_device_set(db, rid, 8)
        await db.rollback()
    assert await _told(rid) == 1


# --- the edit's call ---


async def test_an_edit_tells_the_number_with_or_without_a_fork(client):  # noqa: F811
    rid = uuid.uuid4()
    path = f"/internal/forks/{rid}/device-set"
    for number, status in ((2, 204), (2, 204), (3, 204), (1, 409)):
        resp = await client.put(path, json={"device_set_number": number}, headers=_hdr())
        assert resp.status_code == status, resp.text
    assert resp.json() == {"detail": _refusal(3)}
    assert await _told(rid) == 3
    assert (await client.get(f"/internal/forks/{rid}", headers=_hdr())).status_code == 404


async def test_an_edits_call_needs_the_token(client):  # noqa: F811
    rid = uuid.uuid4()
    resp = await client.put(
        f"/internal/forks/{rid}/device-set",
        json={"device_set_number": 2},
        headers={"X-Internal-Token": "wrong"},
    )
    assert resp.status_code == 403
    assert await _told(rid) is None


@pytest.mark.parametrize("body", [{}, {"device_set_number": None}, {"device_set_number": -1}])
async def test_an_edits_call_that_names_no_number_is_refused(client, body):  # noqa: F811
    resp = await client.put(f"/internal/forks/{uuid.uuid4()}/device-set", json=body, headers=_hdr())
    assert resp.status_code == 422


# --- the writes ---


class Fork:
    """Three devices, a cable from A to each of the others, and a fork made for set 1."""

    async def make(self, client):  # noqa: F811
        self.client, self.rid = client, uuid.uuid4()
        self.devices = [uuid.uuid4() for _ in range(3)]
        a, b, c = self.devices
        await _make_physical(a, "a0", b, "b0")
        await _make_physical(a, "a1", c, "c0")
        self.canvas = _canvas(self.devices, [(0, 1), (0, 2)])
        made = await self.create(1)
        assert made.status_code == 201, made.text
        return self

    async def create(self, number, rid=None, members=None, **extra):
        body = {
            "reservation_id": str(rid or self.rid),
            "member_device_ids": [str(d) for d in members or self.devices],
            "device_set_number": number,
            **extra,
        }
        return await self.client.post("/internal/forks", json=body, headers=_hdr())

    async def save(self, number, members=None, **extra):
        body = {
            "canvas_data": self.canvas,
            "member_device_ids": [str(d) for d in members or self.devices],
            "device_set_number": number,
            **extra,
        }
        return await self.client.post(f"/internal/forks/{self.rid}/save", json=body, headers=_hdr())

    async def state(self):
        read = await self.client.get(f"/internal/forks/{self.rid}", headers=_hdr())
        return read.json()


@pytest.fixture
async def fork(client):  # noqa: F811
    return await Fork().make(client)


async def test_a_save_for_an_older_device_set_stores_nothing(fork):
    await _take(fork.rid, 4)
    before = await fork.state()
    order = {"write_order": {"session_id": str(uuid.uuid4()), "number": 5}}
    refused = await fork.save(3, **order)
    assert (refused.status_code, refused.json()) == (409, {"detail": _refusal(4)})
    assert await fork.state() == before
    # Its place among its session's canvases was not used up either.
    order["write_order"]["number"] = 1
    assert (await fork.save(4, **order)).status_code == 200


@pytest.mark.parametrize("number", [4, 6, None])
async def test_a_save_for_the_newest_device_set_or_that_names_none_is_stored(fork, number):
    await _take(fork.rid, 4)
    saved = await fork.save(number)
    assert saved.status_code == 200, saved.text
    assert len(saved.json()["built"]) == 2
    assert await _told(fork.rid) == (number or 4)


async def test_a_save_that_fails_leaves_the_number_as_it_was(fork, monkeypatch):
    async def refuse(*_args, **_kwargs):
        raise HTTPException(status_code=409, detail="a port is taken")

    monkeypatch.setattr(fork_save_service, "check_claims_after_choice", refuse)
    assert (await fork.save(6)).json() == {"detail": "a port is taken"}
    assert await _told(fork.rid) == 1


async def test_the_first_fork_is_judged_by_a_number_told_before_there_was_one(fork):
    rid = uuid.uuid4()
    await _take(rid, 4)
    refused = await fork.create(3, rid)
    assert (refused.status_code, refused.json()) == (409, {"detail": _refusal(4)})
    async with TestSessionLocal() as db:
        found = await db.scalar(
            select(ReservationFork.id).where(ReservationFork.reservation_id == rid)
        )
    assert found is None
    made = await fork.create(4, rid)
    again = await fork.create(4, rid)
    assert (made.status_code, again.json()) == (201, made.json())


async def test_a_create_that_chooses_its_paths_again_takes_the_number_again(fork, monkeypatch):
    """The first round's rollback gives the number up, and an edit tells a higher one."""
    rid, rounds, real = uuid.uuid4(), [], fork_service.check_claims_after_choice

    async def once(db, *args, **kwargs):
        rounds.append(1)
        if len(rounds) > 1:
            return await real(db, *args, **kwargs)
        await db.rollback()
        await _take(rid, 4)
        raise fork_save_service.RestartPathChoice(HTTPException(status_code=409))

    monkeypatch.setattr(fork_service, "check_claims_after_choice", once)
    refused = await fork.create(3, rid)
    assert (refused.status_code, refused.json()) == (409, {"detail": _refusal(4)})
    assert (await fork.create(4, rid)).status_code == 201


async def test_a_create_asked_for_again_answers_the_fork_there_is(fork):
    """Whatever its number: it writes nothing."""
    await _take(fork.rid, 4)
    before = await fork.state()
    again = await fork.create(3)
    assert (again.status_code, again.json()["fork_id"]) == (201, before["id"])
    assert await fork.state() == before


def test_every_body_that_is_judged_by_the_device_set_carries_its_number():
    """A body with the member devices, or with the devices that left, is a call made for one
    device set. Validation only reads, and judges a set that is not committed yet."""
    bodies = {
        name: model
        for name, model in vars(fork_schemas).items()
        if isinstance(model, type)
        and issubclass(model, BaseModel)
        and {"member_device_ids", "device_ids"} & set(model.model_fields)
        and name.endswith(("Request", "Create"))
    }
    only_read = {"ForkValidateRequest", "ForkDevicesBatchRequest"}
    judged = {n for n, m in bodies.items() if "device_set_number" in m.model_fields}
    assert judged == {"ForkCreate", "ForkSaveRequest", "ForkPruneRequest"}
    assert set(bodies) - judged == only_read & set(bodies)


@pytest.mark.parametrize("number", [-1, MAX_DEVICE_SET_NUMBER + 1])
async def test_a_number_no_column_holds_is_refused(fork, number):
    before = await fork.state()
    assert (await fork.save(number)).status_code == 422
    assert await fork.state() == before


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("number", [3, 4, 5])
@pytest.mark.parametrize("call", ["save", "create"])
async def test_a_number_is_judged_before_the_devices_and_both_before_the_write(
    fork, call, number, held
):
    """Under an older number the answer is that the set changed, whatever the canvas draws:
    the devices are judged for the newest set alone. A refusal for them keeps no number."""
    rid = fork.rid if call == "save" else uuid.uuid4()
    await _take(rid, 4)
    members = fork.devices if held else fork.devices[:2]
    if call == "save":
        answer = await fork.save(number, members=members)
    else:
        topology, _version = await _make_topology_with_version(fork.canvas)
        answer = await fork.create(number, rid, members=members, parent_topology_id=str(topology))
    missing = {"error": "fork_device_not_member", "device_ids": [str(fork.devices[2])]}
    if number == 3:
        assert (answer.status_code, answer.json()) == (409, {"detail": _refusal(4)})
    elif held:
        assert answer.status_code == (200 if call == "save" else 201), answer.text
    else:
        assert (answer.status_code, answer.json()) == (409, {"detail": missing})
    stored = number > 3 and held
    assert await _told(rid) == (number if stored else 4)
    async with TestSessionLocal() as db:
        wires = await db.scalar(
            select(func.count())
            .select_from(ForkConnection)
            .join(ReservationFork)
            .where(ReservationFork.reservation_id == rid)
        )
    assert wires == (2 if stored else 0)
