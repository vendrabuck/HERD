"""LIVE integration: what an AI commit answers when a service behind it is slow or gone
(issues #2322 and #2358; AI-COMMIT-12, AI-COMMIT-13).

Both tests make the booking wait on purpose: a psql session holds the advisory lock of the
proposed device, which reservations takes before it checks the window (RES-CONFLICT-4), so
the commit's create stands still at a known point, seen as a waiter in `pg_locks`, until
the test lets the lock go.

They need `docker compose` on this host for the running stack, and skip without it, as
tests/integration/test_outbox_durability.py does.
"""

import asyncio
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from herd_common.advisory_lock import advisory_key_from_string

from ._topology_teardown import delete_topology_checked
from .conftest import _psql
from .test_outbox_durability import REPO_ROOT, _compose

pytestmark = pytest.mark.asyncio

# What the commit waited for a booking before issue #2358, and still waits for each of its
# other requests (`HTTP_TIMEOUT` in services/ai-orchestrator/app/services/committer.py).
OLD_BOOKING_WAIT_S = 15.0


class _DeviceLock:
    """The advisory lock of one device, held by a psql session of its own."""

    def __init__(self, device_id: str) -> None:
        self.key = advisory_key_from_string(device_id)
        self._session: subprocess.Popen[str] | None = None

    def _count(self, granted: bool) -> int:
        """How many sessions hold, or wait for, this lock. A bigint key is stored in
        `pg_locks` as its two halves."""
        found = _psql(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objsubid = 1 "
            f"AND classid = {(self.key >> 32) & 0xFFFFFFFF} "
            f"AND objid = {self.key & 0xFFFFFFFF} AND granted = {str(granted).lower()}",
            tuples_only=True,
        )
        assert found.returncode == 0, found.stderr
        return int(found.stdout.strip())

    async def _until(self, granted: bool, what: str) -> None:
        deadline = time.monotonic() + 30
        while not await asyncio.to_thread(self._count, granted):
            assert time.monotonic() < deadline, f"no session {what} the device's lock in 30 s"
            await asyncio.sleep(0.2)

    async def take(self) -> None:
        user, database = "${POSTGRES_USER}", "${POSTGRES_DB}"
        self._session = subprocess.Popen(
            ["docker", "compose", "exec", "-T", "postgres", "sh", "-c"]
            + [f'exec psql -q -U "{user}" -d "{database}"'],
            cwd=str(REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self._session.stdin.write(f"SELECT pg_advisory_lock({self.key});\n")
        self._session.stdin.flush()
        await self._until(True, "holds")

    async def a_create_waits(self) -> None:
        await self._until(False, "waits for")

    def let_go(self) -> None:
        """End the session, which releases its lock; again is nothing."""
        if self._session is not None:
            self._session.stdin.close()
            self._session.wait(timeout=30)
            self._session = None


@asynccontextmanager
async def _held(device_id: str):
    ready = await _compose("exec", "-T", "postgres", "true")
    if ready is None or ready.returncode != 0:
        pytest.skip("docker compose exec is not usable from this host")
    lock = _DeviceLock(device_id)
    try:
        await lock.take()
        yield lock
    finally:
        await asyncio.to_thread(lock.let_go)


def _body(name: str, device_id: str, start: datetime) -> dict:
    return {
        "topology_name": name,
        "purpose": "commit outcome integration",
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(hours=1)).isoformat(),
        "devices": [{"role": "dut", "device_id": device_id}],
        "edges": [],
        "apply_configs": False,
    }


@asynccontextmanager
async def _user(base_url: str, user_token: str):
    async with httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        headers={"Authorization": f"Bearer {user_token}"},
        timeout=180.0,
    ) as client:
        yield client


async def _topology_ids(client: httpx.AsyncClient, name: str) -> list[str]:
    found = await client.get("/cabling/topologies", params={"search": name})
    assert found.status_code == 200, found.text
    return [item["id"] for item in found.json()["items"]]


@pytest.mark.timeout(120)
async def test_a_booking_that_takes_longer_than_fifteen_seconds_is_a_booking_that_worked(
    admin_client, base_url, user_token, visible_fresh_device
):
    """Issue #2358: a window that starts now, whose create waits for the device's lock past
    the 15 seconds the commit used to give it, answers 200 with the reservation's id."""
    device_id = visible_fresh_device["id"]
    name = f"int-commit-slow-{uuid.uuid4().hex[:8]}"
    async with _user(base_url, user_token) as client:
        try:
            async with _held(device_id) as lock:
                sent = time.monotonic()
                commit = asyncio.create_task(
                    client.post(
                        "/ai/commit", json=_body(name, device_id, datetime.now(timezone.utc))
                    )
                )
                await lock.a_create_waits()
                # The booking was asked for before now, so this is past the old wait.
                done, _pending = await asyncio.wait({commit}, timeout=OLD_BOOKING_WAIT_S + 2)
                assert not done, f"the commit gave up on its booking: {commit.result().text}"
            resp = await commit
            assert time.monotonic() - sent > OLD_BOOKING_WAIT_S
            assert resp.status_code == 200, resp.text
            booked = await client.get(f"/reservations/{resp.json()['reservation_id']}")
            assert booked.status_code == 200, booked.text
            assert booked.json()["status"] == "ACTIVE", booked.json()
            assert booked.json()["topology_id"] == resp.json()["topology_id"]
        finally:
            listed = await client.get("/reservations/", params={"limit": 500})
            left = await _topology_ids(client, name)
            for item in listed.json()["items"]:
                if item["topology_id"] in left:
                    await admin_client.delete(f"/reservations/{item['id']}")
            for topology_id in left:
                await delete_topology_checked(admin_client, topology_id)


@pytest.mark.timeout(240)
async def test_a_refused_booking_whose_topology_cannot_be_deleted_names_what_is_left(
    admin_client, base_url, user_token, visible_fresh_device
):
    """Issue #2322: the window is taken, so the booking is refused, and cabling is stopped
    before the commit sends the topology's delete. The conflict keeps its fields, and beside
    them the answer names the topology, which is there once cabling is back."""
    device_id = visible_fresh_device["id"]
    name = f"int-commit-left-{uuid.uuid4().hex[:8]}"
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)
    async with _user(base_url, user_token) as client:
        window = _body(name, device_id, start)
        holds = await client.post(
            "/reservations/",
            json={
                "device_ids": [device_id],
                "purpose": "holds the window",
                "start_time": window["start_time"],
                "end_time": window["end_time"],
            },
        )
        assert holds.status_code == 201, holds.text
        try:
            async with _held(device_id) as lock:
                commit = asyncio.create_task(client.post("/ai/commit", json=window))
                await lock.a_create_waits()
                stopped = await _compose("stop", "-t", "5", "cabling")
                if stopped is None or stopped.returncode != 0:
                    pytest.skip("could not stop cabling")
            resp = await commit
            assert resp.status_code == 409, resp.text
            detail = resp.json()["detail"]
            assert detail["error"] == "reservation_window_conflict", detail
            assert [c["device_id"] for c in detail["conflicts"]] == [device_id], detail
            assert detail["topology_left"] == (
                f'The new topology "{name}" could not be deleted and may be left in your '
                "topologies; you can delete it there."
            )
        finally:
            await _compose("start", "cabling")
            await _cabling_answers(client)
            await admin_client.delete(f"/reservations/{holds.json()['id']}")
            left = await _topology_ids(client, name)
            for topology_id in left:
                await delete_topology_checked(admin_client, topology_id)
        assert len(left) == 1, "the topology the answer named was not there"


async def _cabling_answers(client: httpx.AsyncClient) -> None:
    deadline = time.monotonic() + 120
    while True:
        resp = await client.get("/cabling/topologies")
        if resp.status_code == 200:
            return
        assert time.monotonic() < deadline, f"cabling did not come back: {resp.status_code}"
        await asyncio.sleep(1)
