"""LIVE integration: a consumer service that started while NATS was down starts
its consumers once NATS is back, with no second restart (issue #1350, the #1593
decision).

The scenario: NATS is stopped, the notifications and integration services are
restarted, so the bounded first connect of each fails at boot and logs `NATS
connect failed (<class>); not running: ...`, and the shared durable-consumer
runtime keeps retrying in the background. NATS is started again and a
reservation is created. The notification row (the notifications consumer) and
the delivered webhook ledger row (the integration consumer) for that
reservation's `reservation.created` event prove both consumers started, and the
containers' start times prove neither was restarted again.

Assumes a running HERD stack (make up) with a host that can reach NATS
(NATS_URL_HOST) and drive `docker compose` (bare, so COMPOSE_FILE and
COMPOSE_PROJECT_NAME from the environment pick the stack); a precondition that
does not hold skips. `nats_restart_guard` starts NATS again whatever happens and,
when the test got as far as restarting the consumer services, waits (bounded)
until each of them has logged its consumers-started line since that restart, so
a test file that runs after this one, also after a failure here, does not find
those consumers still in the retry's backoff.
"""

import asyncio
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import nats
import pytest
from _nats_helpers import fetch_reservation_event

pytestmark = pytest.mark.asyncio

REPO_ROOT = Path(__file__).resolve().parents[2]
NATS_URL_HOST = os.getenv("NATS_URL_HOST", "nats://localhost:4222")
ECHO_TARGET = "http://integration:8000/webhooks/echo"
CONSUMER_SERVICES = ("notifications", "integration")
# The tail both services' started lines share: notifications logs "NATS
# consumers started (reservations + health)", integration "Integration webhook
# NATS consumers started (reservations + health)".
STARTED_LINE_TAIL = "consumers started (reservations + health)"
# The runtime's retry waits double up to 60 s, and each retried connect is
# itself bounded at about 10 s; the relay ticks every few seconds on top.
RECOVERY_TIMEOUT_SECONDS = 150.0


def _run_compose(*args: str, timeout: float = 60.0) -> subprocess.CompletedProcess | None:
    """`docker compose <args>` from the repo root; None when docker compose
    cannot be invoked at all (callers skip on None or a non-zero return code)."""
    try:
        return subprocess.run(
            ["docker", "compose", *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return None


async def _compose(*args: str, timeout: float = 60.0) -> subprocess.CompletedProcess | None:
    return await asyncio.to_thread(_run_compose, *args, timeout=timeout)


async def _nats_reachable(timeout: float = 3.0) -> bool:
    try:
        nc = await nats.connect(NATS_URL_HOST, connect_timeout=timeout)
    except Exception:  # noqa: BLE001 - any failure means "not reachable right now"
        return False
    await nc.close()
    return True


async def _wait_nats(up: bool, *, timeout: float = 60.0) -> bool:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if await _nats_reachable() == up:
            return True
        await asyncio.sleep(1.0)
    return await _nats_reachable() == up


async def _started_at(service: str) -> str:
    """The container's start time; it changes on any restart."""
    ps = await _compose("ps", "-q", service, timeout=30.0)
    assert ps is not None and ps.returncode == 0 and ps.stdout.strip(), ps
    inspect = await asyncio.to_thread(
        subprocess.run,
        ["docker", "inspect", "-f", "{{.State.StartedAt}}", ps.stdout.strip()],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert inspect.returncode == 0, inspect.stderr
    return inspect.stdout.strip()


async def _wait_for_log(service: str, since: str, needle: str, *, timeout: float) -> bool:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        logs = await _compose("logs", "--no-color", "--since", since, service, timeout=30.0)
        if logs is not None and needle in logs.stdout:
            return True
        await asyncio.sleep(2.0)
    return False


async def _poll(fetch, *, timeout: float):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        found = await fetch()
        if found:
            return found
        await asyncio.sleep(2.0)
    return await fetch()


@pytest.fixture
async def nats_restart_guard():
    """NATS is running and reachable after the test, whatever happened in it, and
    so are the consumers of every service the test restarted.

    The test stores the UTC time it took just before `docker compose restart` in
    `guard["restarted_since"]`. When that is set, the teardown waits, up to
    RECOVERY_TIMEOUT_SECONDS for each service, for the service to log its
    consumers-started line since then; a service that does not is an error of
    this test's teardown, which names it."""
    guard: dict[str, str | None] = {"restarted_since": None}
    try:
        yield guard
    finally:
        await _compose("start", "nats")
        nats_up = await _wait_nats(True, timeout=60.0)
        since = guard["restarted_since"]
        if since is not None:
            not_started = [
                service
                for service in CONSUMER_SERVICES
                if not await _wait_for_log(
                    service, since, STARTED_LINE_TAIL, timeout=RECOVERY_TIMEOUT_SECONDS
                )
            ]
            assert nats_up and not not_started, (
                f"after the test, nats reachable: {nats_up}; services whose consumers "
                f"never started since the restart: {not_started}"
            )


@pytest.mark.timeout(600)
async def test_consumers_started_while_nats_was_down_start_when_it_returns(
    admin_client: httpx.AsyncClient,
    user_client: httpx.AsyncClient,
    visible_fresh_device,
    nats_restart_guard,
):
    ver = await _compose("version", timeout=20.0)
    if ver is None or ver.returncode != 0:
        pytest.skip("docker compose is not usable from the test host")
    if not await _nats_reachable():
        pytest.skip("NATS is not reachable from the test host (NATS_URL_HOST)")

    hook = await admin_client.post(
        "/v1/webhooks",
        json={
            "target_url": ECHO_TARGET,
            "event_types": ["reservation.created"],
            "description": "consumer start retry integration test",
        },
    )
    assert hook.status_code == 201, hook.text
    webhook_id = hook.json()["id"]
    reservation_id = None
    try:
        stop = await _compose("stop", "nats", timeout=60.0)
        if stop is None or stop.returncode != 0:
            pytest.skip("could not stop the nats container")
        assert await _wait_nats(False, timeout=30.0), "nats did not go down after stop"

        since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        nats_restart_guard["restarted_since"] = since
        restart = await _compose("restart", *CONSUMER_SERVICES, timeout=180.0)
        assert restart is not None and restart.returncode == 0, restart
        for service in CONSUMER_SERVICES:
            assert await _wait_for_log(service, since, "NATS connect failed (", timeout=90.0), (
                f"{service} did not log its failed boot-time connect"
            )
        booted = {service: await _started_at(service) for service in CONSUMER_SERVICES}

        start = await _compose("start", "nats", timeout=60.0)
        assert start is not None and start.returncode == 0, start
        assert await _wait_nats(True, timeout=60.0), "nats did not come back up"

        now = datetime.now(timezone.utc)
        create = await user_client.post(
            "/reservations/",
            json={
                "device_ids": [visible_fresh_device["id"]],
                "purpose": "consumer start retry integration",
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        )
        assert create.status_code == 201, create.text
        reservation_id = create.json()["id"]

        async def _notified():
            resp = await user_client.get("/notifications/notifications", params={"limit": 100})
            if resp.status_code != 200:
                return []
            return [
                item
                for item in resp.json().get("items", [])
                if item.get("event_type") == "reservation.created"
                and (item.get("data") or {}).get("reservation_id") == reservation_id
            ]

        assert await _poll(_notified, timeout=RECOVERY_TIMEOUT_SECONDS), (
            "the notifications consumer never handled the event after NATS returned"
        )

        raw = await fetch_reservation_event(reservation_id, "reservation.created", timeout=60.0)
        assert raw is not None, "reservation.created never appeared on the stream"
        event_id = json.loads(raw)["event_id"]

        async def _delivered():
            resp = await admin_client.get(f"/v1/webhooks/{webhook_id}/deliveries")
            assert resp.status_code == 200, resp.text
            return [
                r for r in resp.json() if r["event_id"] == event_id and r["status"] == "delivered"
            ]

        assert await _poll(_delivered, timeout=RECOVERY_TIMEOUT_SECONDS), (
            "the integration consumer never delivered the event after NATS returned"
        )
        # Neither service was restarted again: the retry did it in the process.
        assert {service: await _started_at(service) for service in CONSUMER_SERVICES} == booted
    finally:
        if reservation_id is not None:
            try:
                await user_client.delete(f"/reservations/{reservation_id}")
            except Exception:  # noqa: BLE001 - cleanup must never mask the result
                pass
        await admin_client.delete(f"/v1/webhooks/{webhook_id}")
