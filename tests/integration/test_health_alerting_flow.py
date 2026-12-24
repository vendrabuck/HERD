"""End-to-end integration: a device.health_transition NATS event
produces in-app notifications for both admins and active reservation
holders via the notifications consumer.

The full scheduler pipeline (poll a device until it fails N times,
then watch for the publish) requires minutes of wall-clock waiting
against a live driver, so most tests here instead publish the NATS event
directly. The producer (health scheduler) is exhaustively covered by
unit tests; these tests validate the consumer + recipient
resolver end-to-end against real auth, reservations, and notifications
services. The last test goes through the real scheduler (issue #2329): it sets
its own two rows due in Postgres instead of waiting for their interval.

Assumes a running HERD stack (make up) with NATS, notifications, auth,
reservations, and inventory services reachable through Traefik.

Every published payload carries a fresh event_id, and the publish sets
the matching Nats-Msg-Id header (issue #611). The notifications consumer
dedupes on herd_common.outbox.event_dedupe_key, which falls back to
`<stream>:<sequence>` when a payload has no event_id. The dev/test NATS
container has no volume, so a container recreate resets stream sequences
to 1 while Postgres keeps the notification rows a prior run persisted
under those same `<stream>:<sequence>` keys; on a reused stack the next
run's inserts then collide on the (user_id, dedupe_key) unique constraint
and are silently dropped as redeliveries, and the test flickers with no
code-level cause. Stamping event_id (and the header) mirrors what the real
outbox producer always does and gives every run its own dedupe key.
"""

import asyncio
import io
import json
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone

import httpx
import nats
import pytest

from ._device_teardown import delete_devices_checked
from ._nats_helpers import NATS_URL_HOST
from .conftest import _psql

pytestmark = pytest.mark.asyncio


HEALTH_NATS_SUBJECT = "herd.health.status_changed"

# herd_common is not on the integration test environment's import path (no
# tests/integration file imports it), so these mirror
# herd_common.outbox.NATS_MSG_ID_HEADER and herd_common.outbox.EVENT_ID_FIELD
# rather than importing them.
_NATS_MSG_ID_HEADER = "Nats-Msg-Id"
_EVENT_ID_FIELD = "event_id"


async def _publish_health_event(payload: dict) -> None:
    """Connect to NATS, publish to herd.health.status_changed, close.

    The broker is NATS_URL_HOST (_nats_helpers.py), the port the stack publishes
    on this host. Tests that can't reach NATS skip rather than fail.

    The caller must have stamped payload["event_id"]; the publish sets the
    matching Nats-Msg-Id header so the outbox relay's contract is mirrored
    exactly (see the module docstring and issue #611 for why).
    """
    nc = await nats.connect(NATS_URL_HOST, connect_timeout=5)
    try:
        js = nc.jetstream()
        # Confirm the stream exists rather than re-declaring it: the stream is
        # created by execution's lifespan, and add_stream against an existing
        # stream with a different config (e.g. a configured max_age, issue
        # #620) raises instead of returning it. stream_info raises
        # nats.js.errors.NotFoundError if this test runs before execution
        # boots, which is still the clean fail we want.
        await js.stream_info("HERD_HEALTH")
        await js.publish(
            HEALTH_NATS_SUBJECT,
            json.dumps(payload).encode(),
            headers={_NATS_MSG_ID_HEADER: payload[_EVENT_ID_FIELD]},
        )
    finally:
        await nc.close()


async def _poll_for_notification(
    client: httpx.AsyncClient,
    event_type: str,
    device_id: str,
    *,
    timeout: float = 15.0,
    interval: float = 0.5,
) -> dict | None:
    """Poll the caller's notification list until a matching entry lands."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get("/notifications/notifications", params={"limit": 50, "offset": 0})
        if resp.status_code == 200:
            for item in resp.json().get("items", []):
                if item.get("event_type") != event_type:
                    continue
                data = item.get("data") or {}
                if data.get("device_id") == device_id:
                    return item
        await asyncio.sleep(interval)
    return None


def _bad_news_event(device_id: str, device_name: str = "int-device") -> dict:
    return {
        "event": "device.health_transition",
        "event_id": str(uuid.uuid4()),
        "device_id": device_id,
        "device_name": device_name,
        "old_status": "HEALTHY",
        "new_status": "UNREACHABLE",
        "transition_kind": "bad_news",
        "consecutive_failures": 3,
        "last_run_id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def _recovery_event(device_id: str, device_name: str = "int-device") -> dict:
    return {
        "event": "device.health_transition",
        "event_id": str(uuid.uuid4()),
        "device_id": device_id,
        "device_name": device_name,
        "old_status": "UNREACHABLE",
        "new_status": "HEALTHY",
        "transition_kind": "recovery",
        "consecutive_failures": 0,
        "last_run_id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


async def test_bad_news_event_reaches_admin_in_app(admin_client):
    """Publishing a bad-news event lands a notification for the admin caller."""
    device_id = str(uuid.uuid4())
    try:
        await _publish_health_event(_bad_news_event(device_id, device_name="int-bad-news"))
    except Exception as exc:
        pytest.skip(f"NATS unreachable from test host: {exc}")

    matched = await _poll_for_notification(admin_client, "device.health_transition", device_id)
    assert matched is not None, "bad_news notification did not arrive for admin"
    assert matched["data"]["transition_kind"] == "bad_news"
    assert matched["data"]["device_name"] == "int-bad-news"
    assert "unhealthy" in matched["title"].lower()


async def test_recovery_event_reaches_admin_in_app(admin_client):
    """Recovery events use a different renderer."""
    device_id = str(uuid.uuid4())
    try:
        await _publish_health_event(_recovery_event(device_id, device_name="int-recovery"))
    except Exception as exc:
        pytest.skip(f"NATS unreachable from test host: {exc}")

    matched = await _poll_for_notification(admin_client, "device.health_transition", device_id)
    assert matched is not None, "recovery notification did not arrive for admin"
    assert matched["data"]["transition_kind"] == "recovery"
    assert "recovered" in matched["title"].lower()


async def test_active_reservation_holder_also_receives(user_client, visible_fresh_device):
    """A non-admin user with an active reservation on the device gets notified.

    The device is exposed via `visible_fresh_device` so the non-admin caller
    passes the reservations create-route visibility check.
    """
    fresh_device = visible_fresh_device
    device_id = fresh_device["id"]

    # Book an active reservation in the caller's name so the recipient
    # resolver picks them up via reservations /internal/active-users.
    now = datetime.now(timezone.utc)
    res_body = {
        "device_ids": [device_id],
        "purpose": "health-alerting integration",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
    }
    res_resp = await user_client.post("/reservations/", json=res_body)
    res_resp.raise_for_status()
    reservation = res_resp.json()
    try:
        try:
            await _publish_health_event(
                _bad_news_event(device_id, device_name=fresh_device.get("name", "int-device"))
            )
        except Exception as exc:
            pytest.skip(f"NATS unreachable from test host: {exc}")

        matched = await _poll_for_notification(user_client, "device.health_transition", device_id)
        assert matched is not None, "reservation holder did not receive health transition"
        assert matched["data"]["transition_kind"] == "bad_news"
    finally:
        await user_client.delete(f"/reservations/{reservation['id']}")


async def test_event_with_no_recipients_drops_silently(admin_client, user_client):
    """A device with no holders and a non-admin caller results in no notification.

    The caller is a regular user (not admin), and the random device_id has no
    active reservation. Recipient resolver returns admins (which the caller is
    not in) and an empty holder list, so the user_client sees nothing.

    The absence is read after the event is proven consumed (issue #1147), never
    after a window: the admin receives this same event (the positive control that
    the fan-out ran), and a SECOND event published after it reaches the admin too.
    The notifications consumer handles the health stream one message at a time,
    in order, so once the second event's row exists the first is fully handled.
    """
    device_id = str(uuid.uuid4())
    anchor_device_id = str(uuid.uuid4())
    try:
        await _publish_health_event(_bad_news_event(device_id, device_name="int-no-recipients"))
        await _publish_health_event(
            _bad_news_event(anchor_device_id, device_name="int-no-recipients-anchor")
        )
    except Exception as exc:
        pytest.skip(f"NATS unreachable from test host: {exc}")

    admin_row = await _poll_for_notification(admin_client, "device.health_transition", device_id)
    assert admin_row is not None, "the admin never received the event; the fan-out did not run"
    anchor_row = await _poll_for_notification(
        admin_client, "device.health_transition", anchor_device_id
    )
    assert anchor_row is not None, (
        "the anchor event never reached the admin; cannot prove the first was fully handled"
    )

    matched = await _poll_for_notification(
        user_client, "device.health_transition", device_id, timeout=0.5
    )
    assert matched is None


# --- Through the real scheduler (issue #2329) ---

# A Management driver whose login answers what the device's own `answers` field says, so
# a device is broken and repaired by editing it.
_SWITCHED_DRIVER = b"""\
class Driver:
    def __init__(self, context):
        self.up = context.get("HERD_answers") == "yes"

    def login(self):
        return {"success": self.up}

    def logout(self):
        return {"success": True}

    def configure(self, **kwargs):
        return {"success": True}

    def backup(self):
        return {"success": True}

    def status(self):
        return {"reachable": True}
"""

_SWITCHED_DRIVER_METADATA = (
    b'{"supports_dry_run": false, "version": "1.0", "vendor": "integration"}'
)

# The reservation event's trip to execution: relay tick 5 s plus the consumer's fetch
# wait 5 s, with room for a busy stack.
EVENT_WAIT_SECONDS = 30
# One 30 s scheduler tick, after the tick that may be running, which awaits its polls.
TICK_WAIT_SECONDS = 120
# Longer than the test: no poll runs but those the test asks for.
POLL_INTERVAL_SECONDS = 3600


def _switched_driver_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", _SWITCHED_DRIVER)
        zf.writestr("driver_metadata.json", _SWITCHED_DRIVER_METADATA)
    return buf.getvalue()


async def _wait_for_health(client, device_id: str, seconds: float, holds) -> dict:
    """The device's health row once `holds(row)`, or as it is when the bound runs out."""
    deadline = time.monotonic() + seconds
    while True:
        resp = await client.get(f"/execution/device-health/{device_id}")
        assert resp.status_code == 200, resp.text
        row = resp.json()
        if holds(row) or time.monotonic() >= deadline:
            return row
        await asyncio.sleep(1)


async def _poll_once(client, expected: dict[str, tuple[str, int]]) -> None:
    """Set the devices' rows due and wait until a tick has polled each of them once and
    left it with the (status, failed polls in a row) given."""
    before = {}
    for device_id in expected:
        row = await _wait_for_health(client, device_id, 0, lambda _: True)
        before[device_id] = row["last_polled_at"]
    ids = ", ".join(f"'{device_id}'" for device_id in expected)
    due = _psql(
        "UPDATE execution.device_health_status SET next_poll_at = 'epoch' "
        f"WHERE device_id IN ({ids})"
    )
    assert due.returncode == 0, due.stderr
    assert due.stdout.strip() == f"UPDATE {len(expected)}"
    for device_id, wanted in expected.items():
        row = await _wait_for_health(
            client,
            device_id,
            TICK_WAIT_SECONDS,
            lambda row, was=before[device_id]: row["last_polled_at"] != was,
        )
        assert (row["last_status"], row["consecutive_failures"]) == wanted, row


async def _health_notices(client, device_id: str) -> list[str]:
    """The `transition_kind` of every health notification the caller has for the device."""
    kinds, offset = [], 0
    while True:
        resp = await client.get(
            "/notifications/notifications", params={"limit": 50, "offset": offset}
        )
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        kinds += [
            item["data"]["transition_kind"]
            for item in items
            if item["event_type"] == "device.health_transition"
            and (item.get("data") or {}).get("device_id") == device_id
        ]
        if len(items) < 50:
            return kinds
        offset += 50


@pytest.mark.timeout(EVENT_WAIT_SECONDS + 5 * TICK_WAIT_SECONDS + 120)
async def test_a_device_that_fails_once_and_recovers_sends_no_notification(admin_client):
    """Two devices are polled by the real scheduler. One fails once and is repaired; the
    other fails three times (`HEALTH_POLL_MAX_CONSECUTIVE_FAILURES`, 3 by default) and is
    repaired. The admin is told that the second went bad and recovered, and nothing of
    the first.

    The absence is read after it is proven (issue #1147): the second device's recovery is
    staged two polls after the first device's, and the relay and the consumer keep the
    order, so once it has arrived nothing of the first is still on its way.

    A booking inserts the two health rows, due at once, and the next tick's poll is each
    device's first failure. The booking is released then, so the devices are free to edit
    and to delete.
    """
    suffix = uuid.uuid4().hex[:8]
    driver_id = template_id = None
    devices: list[str] = []
    try:
        resp = await admin_client.post(
            "/inventory/drivers",
            files={"file": ("driver.zip", _switched_driver_zip(), "application/zip")},
            data={
                "name": f"int-recovery-driver-{suffix}",
                "connection_type": "Management",
                "description": "health recovery notice",
            },
        )
        assert resp.status_code == 201, resp.text
        driver_id = resp.json()["id"]
        field = {"key": "answers", "label": "Answers", "type": "string", "required": True}
        resp = await admin_client.post(
            "/inventory/templates",
            json={
                "name": f"int-recovery-tmpl-{suffix}",
                "template_type": "device",
                "driver_id": driver_id,
                "vendor": "IntegrationVendor",
                "model": "IntegrationModel",
                "poll_interval_seconds": POLL_INTERVAL_SECONDS,
                "sections": [{"name": "Test", "fields": [field]}],
            },
        )
        assert resp.status_code == 201, resp.text
        template_id = resp.json()["id"]
        for name in ("once", "outage"):
            resp = await admin_client.post(
                "/inventory/devices",
                json={
                    "name": f"int-recovery-{name}-{suffix}",
                    "template_id": template_id,
                    "topology_type": "PHYSICAL",
                    "field_data": {"answers": "no"},
                },
            )
            assert resp.status_code == 201, resp.text
            devices.append(resp.json()["id"])
        once, outage = devices

        async def _repair(device_id: str) -> None:
            put = await admin_client.put(
                f"/inventory/devices/{device_id}", json={"field_data": {"answers": "yes"}}
            )
            assert put.status_code == 200, put.text

        now = datetime.now(timezone.utc)
        booking = await admin_client.post(
            "/reservations/",
            json={
                "device_ids": devices,
                "purpose": f"health recovery notice {suffix}",
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        )
        assert booking.status_code == 201, booking.text
        try:
            # The rows are due when the booking inserts them, so the next tick polls both.
            for device_id in devices:
                row = await _wait_for_health(
                    admin_client,
                    device_id,
                    EVENT_WAIT_SECONDS + TICK_WAIT_SECONDS,
                    lambda row: row["last_polled_at"],
                )
                assert (row["last_status"], row["consecutive_failures"]) == ("UNREACHABLE", 1), row
        finally:
            release = await admin_client.put(f"/reservations/{booking.json()['id']}/release")
            assert release.status_code == 200, release.text

        await _repair(once)
        await _poll_once(admin_client, {once: ("HEALTHY", 0), outage: ("UNREACHABLE", 2)})
        await _poll_once(admin_client, {outage: ("UNREACHABLE", 3)})
        await _repair(outage)
        await _poll_once(admin_client, {outage: ("HEALTHY", 0)})

        deadline = time.monotonic() + 30
        while "recovery" not in await _health_notices(admin_client, outage):
            assert time.monotonic() < deadline, "the outage's recovery never arrived"
            await asyncio.sleep(0.5)
        assert sorted(await _health_notices(admin_client, outage)) == ["bad_news", "recovery"]
        assert await _health_notices(admin_client, once) == []
    finally:
        # The rest of the cleanup runs even when the checked delete raises.
        try:
            await delete_devices_checked(admin_client, devices)
        finally:
            if template_id:
                await admin_client.delete(f"/inventory/templates/{template_id}")
            if driver_id:
                await admin_client.delete(f"/inventory/drivers/{driver_id}")
