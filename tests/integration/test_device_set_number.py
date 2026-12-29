"""The number of a reservation's device set on a running stack (RES-FORK-27, RES-FORK-28,
TOPO-ORDER-3): reservations and cabling with their own databases' rows, over the gateway.

- Every edit of an ACTIVE reservation's devices leaves both services with one number, and
  the writes between edits carry it.
- A Commit that is under way in cabling while an edit is made is judged by the devices
  after the edit. It is held by a lock on cabling's cable table, which a Commit reads
  before it takes the fork's row; the wait is read in `pg_locks`.
- A number cabling was told and the reservation never had holds nothing back.

The wires of these reservations are between fresh devices with no driver, so no switch is
asked for anything. Self-seeded, and cleaned up in the order of the teardown contract.
"""

import asyncio
import contextlib
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from .conftest import REPO_ROOT, _psql

pytestmark = pytest.mark.asyncio

WAIT_SECONDS = 30


def _sql(statement: str) -> str:
    done = _psql(statement, tuples_only=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _canvas(*lines: tuple[str, str]) -> dict:
    drawn = sorted({device for line in lines for device in line})
    return {
        "nodes": [{"id": d, "data": {"device": {"id": d}}} for d in drawn],
        "edges": [
            {"id": f"e{i}", "source": a, "target": b, "data": {"layer": "L1", "isProposal": False}}
            for i, (a, b) in enumerate(lines)
        ],
    }


class Bench:
    def __init__(self, client, reservation_id: str, devices: list[str]):
        self.client, self.id, self.devices = client, reservation_id, devices

    async def edit(self, *devices: str):
        return await self.client.patch(
            f"/reservations/{self.id}", json={"device_ids": list(devices)}
        )

    async def save(self, *lines):
        return await self.client.post(
            f"/reservations/{self.id}/fork/save", json={"canvas_data": _canvas(*lines)}
        )

    async def wires(self) -> set[frozenset[str]]:
        fork = await self.client.get(f"/reservations/{self.id}/fork")
        assert fork.status_code == 200, fork.text
        return {frozenset((c["device_a_id"], c["device_b_id"])) for c in fork.json()["connections"]}

    async def held(self) -> set[str]:
        found = await self.client.get(f"/reservations/{self.id}")
        return set(found.json()["device_ids"])

    def numbers(self) -> tuple[int, int]:
        """What the reservation has, and the highest cabling was told."""
        rid = uuid.UUID(self.id)
        return (
            int(
                _sql(f"SELECT device_set_number FROM reservations.reservations WHERE id = '{rid}'")
            ),
            int(
                _sql(f"SELECT number FROM cabling.fork_device_sets WHERE reservation_id = '{rid}'")
            ),
        )


@pytest.fixture
async def bench(admin_client, fresh_devices):
    """An ACTIVE reservation of A, B, and C with no topology, its fork wired A to B and A
    to C."""
    a, b, c = (d["id"] for d in await fresh_devices(3))
    now = datetime.now(timezone.utc)
    cables, reservation_id = [], None
    try:
        for x, y, port in ((a, b, "p1"), (a, c, "p2"), (b, c, "p3")):
            made = await admin_client.post(
                "/cabling/connections",
                json={
                    "device_a_id": x,
                    "port_a": port,
                    "device_b_id": y,
                    "port_b": port,
                    "connection_type": "L1",
                },
            )
            assert made.status_code == 201, made.text
            cables.append(made.json()["id"])
        booked = await admin_client.post(
            "/reservations/",
            json={
                "device_ids": [a, b, c],
                "purpose": "device set number",
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        )
        assert booked.status_code == 201, booked.text
        assert booked.json()["status"] == "ACTIVE"
        reservation_id = booked.json()["id"]
        made = Bench(admin_client, reservation_id, [a, b, c])
        assert await made.wires() == set()
        saved = await made.save((a, b), (a, c))
        assert saved.status_code == 200, saved.text
        yield made
    finally:
        if reservation_id is not None:
            await admin_client.delete(f"/reservations/{reservation_id}")
        for cable in cables:
            await admin_client.delete(f"/cabling/connections/{cable}")


async def test_both_services_have_one_number_after_every_edit(bench):
    a, b, c = bench.devices
    first, told = bench.numbers()
    assert first == told
    seen = [first]
    for devices in ([a, b], [a, b, c], [a, c], [a, b, c]):
        edited = await bench.edit(*devices)
        assert edited.status_code == 200, edited.text
        number, told = bench.numbers()
        assert number == told > seen[-1]
        seen.append(number)
        assert not {device for wire in await bench.wires() for device in wire} - set(devices)
        saved = await bench.save((a, devices[1]))
        assert saved.status_code == 200, saved.text
        assert bench.numbers() == (number, number)
    # An edit that leaves the devices as they are tells nothing.
    renamed = await bench.client.patch(f"/reservations/{bench.id}", json={"purpose": "renamed"})
    assert renamed.status_code == 200, renamed.text
    assert bench.numbers() == (seen[-1], seen[-1])


@contextlib.asynccontextmanager
async def _the_cable_table_locked():
    """Cabling's cable table is locked by a psql session of its own until the block ends."""
    session = subprocess.Popen(
        ["docker", "compose", "exec", "-T", "postgres", "sh", "-c"]
        + ['exec psql -q -U "${POSTGRES_USER}" -d "${POSTGRES_DB}"'],
        cwd=str(REPO_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        session.stdin.write("BEGIN; LOCK TABLE cabling.connections IN ACCESS EXCLUSIVE MODE;\n")
        session.stdin.flush()
        await _until_on_the_cable_table("AccessExclusiveLock", granted=True)
        yield
    finally:
        # The session ends with its input, and its transaction with it.
        session.stdin.close()
        await asyncio.to_thread(session.wait, 30)


async def _until_on_the_cable_table(mode: str, *, granted: bool) -> None:
    query = (
        "SELECT count(*) FROM pg_locks WHERE relation = 'cabling.connections'::regclass"
        f" AND mode = '{mode}' AND granted = {str(granted).lower()}"
    )
    deadline = time.monotonic() + WAIT_SECONDS
    while _sql(query) == "0":
        assert time.monotonic() < deadline, f"no {mode} with granted {granted} on the cable table"
        await asyncio.sleep(0.1)


@pytest.mark.timeout(120)
async def test_a_commit_under_way_during_an_edit_is_judged_by_the_devices_after_it(bench):
    a, b, c = bench.devices
    async with _the_cable_table_locked():
        commit = asyncio.create_task(bench.save((a, b), (a, c), (b, c)))
        await _until_on_the_cable_table("AccessShareLock", granted=False)
        edited = await bench.edit(a, b)
        assert edited.status_code == 200, edited.text
        assert not commit.done(), commit.result().text
    answer = await commit
    assert (answer.status_code, answer.json()) == (
        409,
        {"detail": {"error": "fork_device_not_member", "device_ids": [c]}},
    )
    assert (await bench.held(), await bench.wires()) == ({a, b}, {frozenset((a, b))})
    # A Commit of the devices there are now goes through.
    assert (await bench.save((a, b))).status_code == 200


async def test_a_number_the_reservation_never_had_holds_nothing_back(bench):
    a, b, c = bench.devices
    rid = uuid.UUID(bench.id)
    ahead = (
        f"UPDATE cabling.fork_device_sets SET number = number + 5 WHERE reservation_id = '{rid}'"
    )
    for write in (lambda: bench.save((a, b)), lambda: bench.edit(a, b)):
        before = bench.numbers()[0]
        _sql(ahead)
        answer = await write()
        assert answer.status_code == 200, answer.text
        number, told = bench.numbers()
        assert number == told > before + 5
    assert (await bench.held(), await bench.wires()) == ({a, b}, {frozenset((a, b))})
