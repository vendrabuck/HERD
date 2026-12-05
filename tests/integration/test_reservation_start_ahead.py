"""Integration tests for the start-ahead bound on create (issue #1556, RES-CREATE-19).

Run against the stack through the gateway: the reservations service refuses a
`start_time` later than now plus `RESERVATION_MAX_START_AHEAD_SECONDS`, which reaches
the container only through its `docker-compose.yml` line, so these tests prove the
wiring as well as the rule. The bound is read the way compose resolves it: the
environment (with the repo-root `.env` conftest loads), else the compose default.

The stack's clock is not this host's, so the exact boundary is pinned by the unit and
functional tests in `services/reservations/tests/test_start_ahead_bound.py`; here a
start an hour past the bound is refused and one an hour inside it is booked. Each
booking is cancelled before the `fresh_device` fixture deletes the device (the
teardown contract).
"""

import os
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.asyncio

COMPOSE_DEFAULT = "31536000"


def _stack_bound() -> int:
    bound = int(os.getenv("RESERVATION_MAX_START_AHEAD_SECONDS") or COMPOSE_DEFAULT)
    if bound == 0:
        pytest.skip("RESERVATION_MAX_START_AHEAD_SECONDS is 0 on this stack: no bound")
    return bound


def _expected_msg(bound: int) -> str:
    days, rest = divmod(bound, 86400)
    text = f"{bound}s" if rest else ("1 day" if days == 1 else f"{days} days")
    return f"Value error, start_time is too far in the future (more than {text} after now)"


def _body(device_id: str, start: datetime) -> dict:
    return {
        "device_ids": [device_id],
        "purpose": "start-ahead bound integration",
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(minutes=30)).isoformat(),
    }


@pytest.mark.parametrize("path", ["/reservations/", "/v1/reservations"])
async def test_a_start_past_the_bound_is_refused_and_one_inside_is_booked(
    admin_client, fresh_device, path
):
    """The interactive create and the v1 facade, which relays reservations' 422."""
    bound = _stack_bound()
    edge = datetime.now(timezone.utc) + timedelta(seconds=bound)

    refused = await admin_client.post(
        path, json=_body(fresh_device["id"], edge + timedelta(hours=1))
    )
    assert refused.status_code == 422, refused.text
    assert refused.json() == {
        "detail": [{"type": "value_error", "loc": ["body"], "msg": _expected_msg(bound)}]
    }

    booked = await admin_client.post(
        path, json=_body(fresh_device["id"], edge - timedelta(hours=1))
    )
    try:
        assert booked.status_code == 201, booked.text
        assert booked.json()["status"] == "PENDING", booked.json()
    finally:
        if booked.status_code == 201:
            cancel = await admin_client.delete(f"/reservations/{booked.json()['id']}")
            assert cancel.status_code == 204, cancel.text

    # The caller's own list, newest first: this test's rows are the newest the admin owns.
    listed = await admin_client.get("/reservations/", params={"limit": 50})
    assert listed.status_code == 200, listed.text
    mine = [r for r in listed.json()["items"] if fresh_device["id"] in r["device_ids"]]
    assert [r["status"] for r in mine] == ["CANCELLED"], mine
