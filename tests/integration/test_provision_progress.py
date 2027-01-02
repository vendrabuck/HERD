"""The provision timeout measures execution's silence, on a running stack (issue #2584,
RES-SWEEP-6, DYN-SIGN-1): signs go from execution's outbox over HERD_EXECUTION to the
reservations that wait, and the reservation says how many of its instances are made.

`drivers/mock_hypervisor` sleeps `mock_sleep_ms` in each of login, create_instance, and
logout. The first test runs on any stack. The others need a stack whose timeout is short,
and are skipped without it, since nothing tells a test what the stack was started with:

    PROVISION_TIMEOUT_SECONDS=45   in the environment of `make stack-up` (or in `.env`),
                                   and of this run
"""

import asyncio
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ._reservation_teardown import cancel_reservations_checked
from .conftest import _psql
from .test_dynamic_resources import (  # noqa: F401
    _dynamic_template_payload,
    hv_driver,
    hv_secret,
    hypervisor,
)
from .test_outbox_durability import _compose

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(600)]

TIMEOUT = int(os.getenv("PROVISION_TIMEOUT_SECONDS", "900"))
short_timeout = pytest.mark.skipif(
    TIMEOUT > 60, reason="needs a stack with PROVISION_TIMEOUT_SECONDS of 60 or less"
)
SWEEP = 60  # The longest pause of the expiration sweep on any stack this runs on.


@pytest.fixture
async def book(admin_client, hv_driver, hypervisor):  # noqa: F811
    """Book `count` instances, each of whose three recipe calls takes `seconds`."""
    templates: dict[float, str] = {}
    reservations: list[str] = []

    async def _book(count: int, seconds: float) -> str:
        if seconds not in templates:
            sleep = {
                "key": "mock_sleep_ms",
                "label": "Mock sleep ms",
                "type": "string",
                "default": str(int(seconds * 1000)),
            }
            payload = _dynamic_template_payload(hv_driver["id"], hypervisor["id"], [sleep])
            made = await admin_client.post("/inventory/templates", json=payload)
            made.raise_for_status()
            templates[seconds] = made.json()["id"]
        now = datetime.now(timezone.utc)
        booked = await admin_client.post(
            "/reservations/",
            json={
                "device_ids": [],
                "purpose": f"provision progress {uuid.uuid4().hex[:8]}",
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=2)).isoformat(),
                "dynamic_requests": [{"template_id": templates[seconds]}] * count,
            },
        )
        booked.raise_for_status()
        reservations.append(booked.json()["id"])
        return reservations[-1]

    yield _book
    await cancel_reservations_checked(admin_client, reservations)
    await _until(lambda: _live_instances(*reservations) == 0, 300, "the instances were not removed")
    for template_id in templates.values():
        await admin_client.delete(f"/inventory/templates/{template_id}")


async def _until(condition, seconds: float, otherwise: str) -> None:
    ends = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < ends, otherwise
        await asyncio.sleep(1)


def _value(sql: str) -> str:
    answer = _psql(sql, tuples_only=True)
    assert answer.returncode == 0, answer.stderr
    return answer.stdout.strip()


def _ids(reservations) -> str:
    return ", ".join(f"'{rid}'" for rid in reservations)


def _live_instances(*reservations: str) -> int:
    if not reservations:
        return 0
    return int(
        _value(
            "SELECT count(*) FROM execution.dynamic_instances WHERE status <> 'DESTROYED' "
            f"AND reservation_id IN ({_ids(reservations)})"
        )
    )


async def _follow(client, reservations: list[str], seconds: float) -> dict[str, list]:
    """Read every reservation once a second until each is ACTIVE or has ended; what each
    answered, each answer once: (status, its `provisioning` or None)."""
    seen: dict[str, list] = {rid: [] for rid in reservations}
    ends = time.monotonic() + seconds
    while True:
        for rid in reservations:
            row = (await client.get(f"/reservations/{rid}")).json()
            if not seen[rid] or seen[rid][-1] != (row["status"], row["provisioning"]):
                seen[rid].append((row["status"], row["provisioning"]))
        if all(answers[-1][0] != "PENDING_PROVISION" for answers in seen.values()):
            return seen
        assert time.monotonic() < ends, seen
        await asyncio.sleep(1)


async def test_a_waiting_reservation_says_how_many_of_its_instances_are_made(admin_client, book):
    first = await book(3, 1.5)
    behind = await book(1, 0)
    seen = await _follow(admin_client, [first, behind], 120)
    assert [answers[-1][0] for answers in seen.values()] == ["ACTIVE", "ACTIVE"]
    assert seen[first][-1] == ("ACTIVE", None)

    told = [provisioning for _, provisioning in seen[first][:-1]]
    counts = [p["made"] for p in told]
    assert counts == sorted(counts) and {1, 2} <= set(counts), told
    assert {p["wanted"] for p in told} == {3}
    assert "making" in {p["state"] for p in told}
    assert {p["state"] for p in told} <= {"waiting", "making", "finishing"}
    # The one behind waits until execution is done with the first.
    assert seen[behind][0][1] == {"state": "waiting", "made": 0, "wanted": 1, "failure": None}

    signs = _value(
        "SELECT string_agg((payload->>'stage') || (payload->>'made'), ',' ORDER BY "
        "payload->>'occurred_at') FROM execution.outbox WHERE "
        f"subject = 'herd.execution.provision_progress' AND payload->>'reservation_id' = '{first}'"
    ).split(",")
    assert signs[0] == "making0" and signs[-1] == "finished3"
    assert list(dict.fromkeys(signs)) == ["making0", "making1", "making2", "making3", "finished3"]


@short_timeout
async def test_a_booking_that_takes_longer_than_the_timeout_finishes(admin_client, book):
    """Four instances of 24 seconds each, twice the timeout and more."""
    started = time.monotonic()
    rid = await book(4, 8)
    seen = await _follow(admin_client, [rid], 400)
    took = time.monotonic() - started
    assert seen[rid][-1][0] == "ACTIVE", seen
    assert took > TIMEOUT, took


@short_timeout
async def test_bookings_that_wait_behind_others_longer_than_the_timeout_finish(admin_client, book):
    """Four bookings of one instance of 24 seconds at once: the last waits for three."""
    started = time.monotonic()
    booked = [await book(1, 8) for _ in range(4)]
    seen = await _follow(admin_client, booked, 400)
    took = time.monotonic() - started
    assert [answers[-1][0] for answers in seen.values()] == ["ACTIVE"] * 4, seen
    assert took > TIMEOUT + 24, took


@short_timeout
async def test_execution_stopped_partway_ends_the_reservations_and_their_instances(
    admin_client, book
):
    """Execution is stopped once the first of three instances is made. The reservation at
    work and the one behind it fail within the timeout and a sweep, each with its reason;
    when execution is back, the instances are destroyed."""
    working, behind = await book(3, 5), await book(1, 5)

    def made() -> int:
        return int(
            _value(f"SELECT provision_made FROM reservations.reservations WHERE id = '{working}'")
        )

    await _until(lambda: made() >= 1, 120, "no instance was made")
    stopped = await _compose("stop", "-t", "2", "execution", timeout=90.0)
    assert stopped is not None and stopped.returncode == 0, stopped
    silent_from = time.monotonic()
    try:
        seen = await _follow(admin_client, [working, behind], TIMEOUT + 2 * SWEEP)
        took = time.monotonic() - silent_from
    finally:
        back = await _compose("start", "execution", timeout=120.0)
        assert back is not None and back.returncode == 0, back
    (status, ended), (other_status, other) = (seen[rid][-1] for rid in (working, behind))
    assert (status, other_status) == ("FAILED", "FAILED")
    assert ended["failure"] == "stopped" and 1 <= ended["made"] < 3
    assert other == {"state": "failed", "made": 0, "wanted": 1, "failure": "not_started"}
    assert took <= TIMEOUT + SWEEP + 15, took
    await _until(
        lambda: _live_instances(working, behind) == 0, 240, "the instances were not destroyed"
    )
