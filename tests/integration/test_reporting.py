"""Integration tests for the utilization report endpoints against a running HERD stack."""

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

pytestmark = pytest.mark.asyncio


async def _create_short_reservation(client, device_id: str, hours: int = 1) -> dict:
    now = datetime.now(timezone.utc)
    body = {
        "device_ids": [device_id],
        "purpose": "reporting integration test",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=hours)).isoformat(),
    }
    resp = await client.post("/reservations/", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_utilization_report_reflects_reservation(admin_client, fresh_device):
    reservation = await _create_short_reservation(admin_client, fresh_device["id"])
    try:
        now = datetime.now(timezone.utc)
        resp = await admin_client.get(
            "/reservations/reports/utilization",
            params={
                "start": (now - timedelta(hours=1)).isoformat(),
                "end": (now + timedelta(hours=2)).isoformat(),
                "status": "ACTIVE",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_reservations"] >= 1
        device_ids = {b["device_id"] for b in data["by_device"]}
        assert fresh_device["id"] in device_ids
        # by_topology_type populated from the Reservation model
        topology_types = {b["topology_type"] for b in data["by_topology_type"]}
        assert "PHYSICAL" in topology_types
        # execution_run_count is populated from the execution service; may be 0
        # but must be a non-null integer once the service is reachable with auth.
        assert isinstance(data["execution_run_count"], int)
        # by_day covers at least one calendar day in the window.
        assert len(data["by_day"]) >= 1
        assert all("day" in b and "hours" in b for b in data["by_day"])
        # by_group rolls up the admin's group membership (at least one bucket
        # must exist once the report has any users).
        assert len(data["by_group"]) >= 1
        assert all("group_name" in b and "hours" in b for b in data["by_group"])
    finally:
        await admin_client.delete(f"/reservations/{reservation['id']}")


async def test_an_early_release_counts_to_its_real_end_in_the_report(admin_client, fresh_device):
    """Issue #1938, RES-STATUS-4 and OPS-REPORT-2: a three-hour booking released at once
    records its real end and counts only up to it, not for the booked three hours."""
    reservation = await _create_short_reservation(admin_client, fresh_device["id"], hours=3)
    try:
        released = await admin_client.put(f"/reservations/{reservation['id']}/release")
        assert released.status_code == 200, released.text
        body = released.json()
        assert body["status"] == "COMPLETED"
        assert body["ended_at"] is not None
        ended_at = datetime.fromisoformat(body["ended_at"])
        assert ended_at < datetime.fromisoformat(reservation["end_time"])

        read_back = await admin_client.get(f"/reservations/{reservation['id']}")
        assert read_back.status_code == 200
        assert datetime.fromisoformat(read_back.json()["ended_at"]) == ended_at

        start = datetime.fromisoformat(reservation["start_time"])
        resp = await admin_client.get(
            "/reservations/reports/utilization",
            params={
                "start": (start - timedelta(hours=1)).isoformat(),
                "end": (start + timedelta(hours=4)).isoformat(),
                "status": "COMPLETED",
                "include_transit": "false",
            },
        )
        assert resp.status_code == 200, resp.text
        hours = {b["device_id"]: b["hours"] for b in resp.json()["by_device"]}
        # The booking ended within seconds of its start: far below the booked 3 hours. A
        # release in the same second as the start counts no hours and has no bucket.
        assert hours.get(fresh_device["id"], 0.0) < 0.05
    finally:
        # A no-op on a row the release already ended; it ends the booking when an
        # assertion above failed first, before the device fixture's teardown.
        await admin_client.delete(f"/reservations/{reservation['id']}")


# Each offset with the UTC hours at which a start written in it has a local date that
# is not its UTC date: -12:00 puts it on the day before while the UTC hour is under 12,
# +14:00 on the day after from 10:00 UTC on. Both are real zones.
_OFFSET_WINDOWS = ((timedelta(hours=-12), range(0, 12)), (timedelta(hours=14), range(10, 24)))


def _next_start_in_utc_hours(after: datetime, utc_hours: range) -> datetime:
    """The first instant at least 10 minutes after `after` whose UTC hour is in `utc_hours`.

    It steps to 10 minutes past the next hour until the hour fits, so the answer is
    always less than 24 hours and 10 minutes after `after`.
    """
    candidate = after + timedelta(minutes=10)
    while candidate.hour not in utc_hours:
        candidate = candidate.replace(minute=10, second=0, microsecond=0) + timedelta(hours=1)
    return candidate


async def test_utilization_report_by_day_sums_to_total_with_an_offset_start(
    admin_client, fresh_device
):
    """Issue #1523, OPS-REPORT-4: a start whose local date is not its UTC date.

    One window per offset, -12:00 and +14:00, on every run whatever the hour: each
    starts at the next instant within a day of now whose local date differs from its
    UTC date, and lasts an hour. The reservation runs 26 hours from now, so it covers
    both windows and is clipped to each window's start, the bound the day split used
    to read local date fields from. Other tests' ACTIVE rows may share a window; the
    invariant holds for all of them.
    """
    reservation = await _create_short_reservation(admin_client, fresh_device["id"], hours=26)
    try:
        now = datetime.now(timezone.utc)
        for offset, utc_hours in _OFFSET_WINDOWS:
            start_utc = _next_start_in_utc_hours(now, utc_hours)
            end_utc = start_utc + timedelta(hours=1)
            start = start_utc.astimezone(timezone(offset))
            assert start.date() != start_utc.date(), start.isoformat()
            resp = await admin_client.get(
                "/reservations/reports/utilization",
                params={"start": start.isoformat(), "end": end_utc.isoformat(), "status": "ACTIVE"},
            )
            assert resp.status_code == 200, (start.isoformat(), resp.text)
            data = resp.json()
            echoed = datetime.fromisoformat(data["window_start"].replace("Z", "+00:00"))
            assert echoed == start_utc
            assert echoed.utcoffset() == timedelta(0)
            # This test's reservation covers the whole hour.
            assert data["total_hours"] >= 1.0 - 1e-4, (start.isoformat(), data["total_hours"])
            utc_days = {start_utc.date().isoformat(), end_utc.date().isoformat()}
            assert {b["day"] for b in data["by_day"]} <= utc_days, start.isoformat()
            assert all(b["hours"] > 0 for b in data["by_day"])
            # Each bucket and the total are rounded to four places on their own.
            assert sum(b["hours"] for b in data["by_day"]) == pytest.approx(
                data["total_hours"], abs=1e-4 * (len(data["by_day"]) + 1)
            ), start.isoformat()
    finally:
        await admin_client.delete(f"/reservations/{reservation['id']}")


async def test_utilization_report_non_admin_forbidden(user_client):
    now = datetime.now(timezone.utc)
    resp = await user_client.get(
        "/reservations/reports/utilization",
        params={
            "start": (now - timedelta(days=1)).isoformat(),
            "end": now.isoformat(),
        },
    )
    assert resp.status_code == 403


async def test_utilization_report_csv_download(admin_client, fresh_device):
    reservation = await _create_short_reservation(admin_client, fresh_device["id"])
    try:
        now = datetime.now(timezone.utc)
        params = {
            "start": (now - timedelta(hours=1)).isoformat(),
            "end": (now + timedelta(hours=2)).isoformat(),
            "status": "ACTIVE",
        }

        user_resp = await admin_client.get(
            "/reservations/reports/utilization.csv",
            params={**params, "section": "user"},
        )
        assert user_resp.status_code == 200
        assert user_resp.headers["content-type"].startswith("text/csv")
        assert "attachment" in user_resp.headers["content-disposition"]
        assert user_resp.text.splitlines()[0] == "user_id,owner_name,hours,reservation_count"

        device_resp = await admin_client.get(
            "/reservations/reports/utilization.csv",
            params={**params, "section": "device"},
        )
        assert device_resp.status_code == 200
        assert (
            device_resp.text.splitlines()[0]
            == "device_id,hours,reservation_count,transit_reservations,transit_hours,device_name"
        )
        assert fresh_device["id"] in device_resp.text
    finally:
        await admin_client.delete(f"/reservations/{reservation['id']}")


async def test_fleet_section_counts_active_and_lists_idle_devices(admin_client, fresh_device):
    reservation = await _create_short_reservation(admin_client, fresh_device["id"])
    try:
        now = datetime.now(timezone.utc)
        resp = await admin_client.get(
            "/reservations/reports/utilization",
            params={
                "start": (now - timedelta(hours=1)).isoformat(),
                "end": (now + timedelta(hours=2)).isoformat(),
                # No status param: legacy sections default to COMPLETED,
                # the fleet section defaults to ACTIVE+COMPLETED.
            },
        )
        assert resp.status_code == 200
        data = resp.json()

        fleet = data["fleet"]
        assert fleet is not None, "fleet must be populated when inventory is reachable"
        assert fleet["device_count"] >= 1
        assert fleet["window_hours"] == pytest.approx(3.0, abs=0.01)

        by_id = {d["device_id"]: d for d in fleet["devices"]}
        assert fresh_device["id"] in by_id
        mine = by_id[fresh_device["id"]]
        # The ACTIVE reservation counts toward fleet utilization...
        assert mine["hours"] > 0
        assert mine["utilization_pct"] > 0
        assert mine["reservation_count"] >= 1
        assert mine["name"] == fresh_device["name"]
        # ...but stays invisible to the legacy COMPLETED-only default.
        legacy_ids = {b["device_id"] for b in data["by_device"]}
        assert fresh_device["id"] not in legacy_ids

        # Idle accounting is consistent with the device rows.
        idle_rows = [d for d in fleet["devices"] if d["reservation_count"] == 0]
        assert fleet["idle_device_count"] == len(idle_rows)
    finally:
        await admin_client.delete(f"/reservations/{reservation['id']}")


async def test_utilization_report_csv_fleet_section(admin_client, fresh_device):
    reservation = await _create_short_reservation(admin_client, fresh_device["id"])
    try:
        now = datetime.now(timezone.utc)
        resp = await admin_client.get(
            "/reservations/reports/utilization.csv",
            params={
                "start": (now - timedelta(hours=1)).isoformat(),
                "end": (now + timedelta(hours=2)).isoformat(),
                "section": "fleet",
            },
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/csv")
        lines = resp.text.splitlines()
        assert lines[0] == "device_id,name,status,hours,utilization_pct,reservation_count"
        assert fresh_device["id"] in resp.text
    finally:
        await admin_client.delete(f"/reservations/{reservation['id']}")


async def test_utilization_report_csv_rejects_unknown_section(admin_client):
    now = datetime.now(timezone.utc)
    resp = await admin_client.get(
        "/reservations/reports/utilization.csv",
        params={
            "start": (now - timedelta(hours=1)).isoformat(),
            "end": now.isoformat(),
            "section": "template",
        },
    )
    assert resp.status_code == 422


async def _run_total(client, start: str, end: str, **filters) -> int:
    resp = await client.get(
        "/execution/runs",
        params={"created_after": start, "created_before": end, "limit": 500, **filters},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["total"]


async def test_the_run_count_leaves_out_health_polls(admin_client, fresh_device, base_url):
    """Issue #1937, OPS-REPORT-12, CFG-RUN-10, CFG-RUN-2: a manual execute is recorded
    as `user` and a device check as `device_check`; over a window that holds them, the
    report's `execution_run_count` is every run of the window but the health polls' and
    the device checks', and `health_poll_run_count` the polls'. The window is closed in
    the past before the report is read, but a run's `created_at` is execution's clock
    read before the transaction that writes it commits (issue #1944, CFG-RUN-11), so a
    health poll that read it inside the window can commit after the reads start. Every
    count and the report are therefore read in passes until two passes in a row agree
    (at most ten, a second apart), and the comparison is made on that pass."""
    internal_token = os.getenv("INTERNAL_API_TOKEN")
    if not internal_token:
        pytest.skip("INTERNAL_API_TOKEN not set in the test environment")
    start = datetime.now(timezone.utc).isoformat()
    execute = await admin_client.post(
        "/execution/execute",
        json={"device_id": fresh_device["id"], "action": "status", "user_id": str(uuid.uuid4())},
    )
    assert execute.status_code == 201, execute.text
    assert (execute.json()["initiator"], execute.json()["retried_by"]) == ("user", None)
    me = await admin_client.get("/auth/me")
    me.raise_for_status()
    async with httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        headers={"X-Internal-Token": internal_token},
        timeout=30.0,
    ) as internal_client:
        check = await internal_client.post(
            "/execution/device-check",
            json={"device_id": fresh_device["id"], "user_id": me.json()["id"]},
        )
    assert check.status_code == 200, check.text
    end = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
    await asyncio.sleep(1.5)

    on_device = await admin_client.get(
        "/execution/runs", params={"device_id": fresh_device["id"], "limit": 500}
    )
    assert on_device.status_code == 200, on_device.text
    by_initiator: dict[str, int] = {}
    for item in on_device.json()["items"]:
        by_initiator[item["initiator"]] = by_initiator.get(item["initiator"], 0) + 1
    assert by_initiator.get("user") == 1
    assert by_initiator.get("device_check", 0) >= 1

    polls = await admin_client.get(
        "/execution/runs", params={"initiator": "health_poll", "limit": 500}
    )
    assert polls.status_code == 200, polls.text
    assert {i["initiator"] for i in polls.json()["items"]} <= {"health_poll"}
    refused = await admin_client.get("/execution/runs", params={"initiator": "operator"})
    assert refused.status_code == 422, refused.text

    async def one_pass() -> tuple[int, int, int, int, int | None, int | None]:
        every = await _run_total(admin_client, start, end)
        poll_total = await _run_total(admin_client, start, end, initiator="health_poll")
        check_total = await _run_total(admin_client, start, end, initiator="device_check")
        kept = await _run_total(
            admin_client, start, end, exclude_initiator=["health_poll", "device_check"]
        )
        report = await admin_client.get(
            "/reservations/reports/utilization", params={"start": start, "end": end}
        )
        assert report.status_code == 200, report.text
        data = report.json()
        return (
            every,
            poll_total,
            check_total,
            kept,
            data["execution_run_count"],
            data["health_poll_run_count"],
        )

    previous = await one_pass()
    for _ in range(10):
        await asyncio.sleep(1.0)
        current = await one_pass()
        if current == previous:
            break
        previous = current
    else:
        pytest.fail(f"the window's run counts did not settle in ten passes: {current}")
    every, poll_total, check_total, kept, report_kept, report_polls = current
    assert check_total >= 1
    assert kept == every - poll_total - check_total >= 1
    assert report_kept == kept
    assert report_polls == poll_total
