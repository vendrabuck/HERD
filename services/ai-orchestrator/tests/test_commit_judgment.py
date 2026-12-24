"""When `POST /commit` judges a configuration, and what it answers for one the judgment
cannot finish (AI-COMMIT-3, AI-COMMIT-22, CFG-SCHEMA-17).

A configuration is judged only after every check that needs no judgment has passed: the
window, the connection types, the devices inventory answers the caller for, the ports,
and the canvas's size. Each test drives the real route with a real token and every other
service faked, and reads which of them were called.
"""

import asyncio
import json
import threading
import uuid

import httpx
import pytest
import respx
from app import config as config_module
from app.main import app
from app.services import committer
from herd_common import device_config
from herd_common.device_config import CONFIG_NOT_JUDGED_TEXT
from httpx import ASGITransport, AsyncClient

from tests._commit_route import DEVICE_A, DEVICE_B, commit, commit_body, headers

MARKER = "cfg-marker-5e1a"
NOT_JUDGED = {"detail": f"device 'fw-a': {CONFIG_NOT_JUDGED_TEXT}"}
NOT_FOUND = "Failed to create reservation: {} not found in inventory"
# How long a wait in a test may last before the test fails instead of hanging.
HANG_SECONDS = 20.0


@pytest.fixture
def judged(monkeypatch) -> list[dict]:
    """The configurations judged, in order; each is judged for real."""
    configs: list[dict] = []
    real = device_config._published_judgment

    def _recorded(config, *args, **kwargs):
        configs.append(config)
        return real(config, *args, **kwargs)

    monkeypatch.setattr(device_config, "_published_judgment", _recorded)
    return configs


def _configured(*configs: tuple[str | None, dict | None]) -> dict:
    """A commit whose devices carry `configs`, each a connection type and a config."""
    body = commit_body()
    for device, (connection_type, config) in zip(body["devices"], configs, strict=True):
        device["config"] = config
        device["connection_type"] = connection_type
    return body


# --- A configuration past a judgment's bounds ----------------------------------------------


@pytest.mark.parametrize("apply_configs", [True, False])
async def test_a_config_past_the_budget_is_a_422_that_quotes_nothing_and_writes_nothing(
    caplog, apply_configs
):
    config = {"vlan_assignments": {f"{MARKER}-{i}": 10 for i in range(30_000)}}
    body = _configured(("Layer 2 Switch", config), (None, None))
    with caplog.at_level("DEBUG"):
        resp, called = await commit(body={**body, "apply_configs": apply_configs})
    assert (resp.status_code, resp.json()) == (422, NOT_JUDGED)
    assert called == ["devices", "ports"]
    assert MARKER not in caplog.text


async def test_a_large_switch_is_committed(judged):
    config = {"vlan_assignments": {f"ge-0/0/{i}": 1 + i for i in range(4_094)}}
    resp, called = await commit(body=_configured(("Layer 2 Switch", config), (None, None)))
    assert resp.status_code == 200, resp.text
    assert called == ["devices", "ports", "create", "save", "validate", "book", "push"]
    assert judged == [config]


# --- The order of the checks ---------------------------------------------------------------


async def test_a_window_the_booking_refuses_is_refused_with_nothing_judged(judged):
    resp, called = await commit(
        body=commit_body(start_time="2020-01-01T00:00:00Z", end_time="2020-01-01T01:00:00Z")
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"].startswith("start_time is too far in the past")
    assert (called, judged) == ([], [])


@pytest.mark.parametrize(
    ("connection_type", "reason"),
    [
        (
            None,
            "config was provided but connection_type is missing; "
            "cannot validate against any driver schema",
        ),
        (
            "Layer 1 Switch",
            "connection_type 'Layer 1 Switch' does not accept a configure action; "
            "remove `config` from this device",
        ),
    ],
)
async def test_a_connection_type_with_no_schema_is_refused_before_any_config_is_judged(
    judged, connection_type, reason
):
    """Whichever device names it: the first device's configuration is one the registry
    refuses, and the second's connection type is the answer."""
    body = _configured(("Management", {"vlan": 0}), (connection_type, {"vlan": 1}))
    resp, called = await commit(body=body)
    assert (resp.status_code, resp.json()) == (422, {"detail": f"device 'fw-b': {reason}"})
    assert (called, judged) == ([], [])


@pytest.mark.parametrize(
    ("items", "roles"),
    [
        ([], "fw-a, fw-b"),
        ([{"id": DEVICE_A}], "fw-b"),
        ([{"id": DEVICE_B}, {"id": str(uuid.UUID(int=7))}], "fw-a"),
    ],
    ids=["neither", "one", "another-device"],
)
async def test_a_device_inventory_does_not_answer_is_refused_with_nothing_judged(
    judged, items, roles
):
    """A device that does not exist and one the caller may not see are one answer, the
    booking's own for it, and it comes before the configuration's refusal."""
    body = _configured(("Management", {"vlan": 0}), (None, None))
    resp, called = await commit({"devices": (200, {"items": items})}, body=body)
    assert (resp.status_code, resp.json()) == (422, {"detail": NOT_FOUND.format(roles)})
    assert (called, judged) == (["devices"], [])


async def test_the_commits_own_refusal_of_a_missing_device_is_the_bookings():
    """The same status and text whether the commit's read or the booking found it."""
    own, _ = await commit({"devices": (200, {"items": [{"id": DEVICE_A}]})})
    refusal = {"detail": f"Device {DEVICE_B} not found", "missing_device_ids": [DEVICE_B]}
    booked, called = await commit({"book": (422, refusal)})
    assert called[-2:] == ["book", "rollback"]
    assert (own.status_code, own.json()) == (booked.status_code, booked.json())


READ_FAILURES = {
    "transport": (httpx.ConnectError("http://inventory:8000"), 503, "Failed to fetch devices"),
    "server-error": (
        (500, {"detail": MARKER}),
        503,
        "Failed to fetch devices: inventory answered HTTP 500",
    ),
    "refused": (
        (403, {"detail": f"no access to {DEVICE_A}"}),
        403,
        "Failed to fetch devices: no access to fw-a",
    ),
    "redirect": (
        (302, None),
        502,
        "Failed to fetch devices: the reason cannot be shown here (HTTP 302)",
    ),
    "not-json": (
        (200, b"<html>"),
        503,
        "Failed to fetch devices: inventory's answer could not be read",
    ),
    "no-items": (
        (200, {"devices": []}),
        503,
        "Failed to fetch devices: inventory's answer could not be read",
    ),
    "an-item-with-no-id": (
        (200, {"items": [{"id": DEVICE_A}, {"name": MARKER}]}),
        503,
        "Failed to fetch devices: inventory's answer could not be read",
    ),
}


@pytest.mark.parametrize("name", list(READ_FAILURES))
async def test_a_device_read_that_gives_no_answer_ends_the_commit(judged, caplog, name):
    answered, status, detail = READ_FAILURES[name]
    with caplog.at_level("DEBUG"):
        resp, called = await commit({"devices": answered})
    assert (resp.status_code, resp.json()) == (status, {"detail": detail})
    assert (called, judged) == (["devices"], [])
    [record] = [r for r in caplog.records if r.getMessage() == "ai_commit_devices_fetch_failed"]
    assert (record.levelname, record.device_count) == ("WARNING", 2)
    assert MARKER not in caplog.text


async def test_a_port_read_that_fails_ends_the_commit_with_nothing_judged(judged):
    resp, called = await commit({"ports": (500, {})})
    assert resp.status_code == 503, resp.text
    assert (called, judged) == (["devices", "ports"], [])


async def test_a_canvas_too_large_to_save_is_refused_with_nothing_judged(judged, monkeypatch):
    monkeypatch.setattr(committer, "canvas_put_limit", lambda: 10)
    resp, called = await commit()
    assert resp.status_code == 413, resp.text
    assert (called, judged) == (["devices", "ports"], [])


async def test_each_config_is_judged_before_the_first_write_and_the_first_refusal_answers(judged):
    body = _configured(("Management", {"vlan": 10}), ("Management", {"vlan": 0}))
    resp, called = await commit(body=body)
    assert (resp.status_code, resp.json()) == (
        422,
        {"detail": "device 'fw-b': config failed schema validation at vlan: must be at least 1"},
    )
    assert called == ["devices", "ports"]
    assert judged == [{"vlan": 10}, {"vlan": 0}]


@pytest.mark.parametrize("config", [None, {}])
async def test_a_commit_with_no_configuration_reads_no_device_and_judges_nothing(judged, config):
    """The booking judges its devices, as it did; an empty configuration is none."""
    body = _configured((None, config), ("Layer 1 Switch", config))
    resp, called = await commit(body=body)
    assert resp.status_code == 200, resp.text
    assert "devices" not in called
    assert judged == []


async def test_the_devices_are_read_once_with_the_callers_token_whatever_the_spelling():
    """Every device of the commit, not only the configured one, in one read."""
    body = _configured(("Management", {"vlan": 0}), (None, None))
    body["devices"][0]["device_id"] = f"urn:uuid:{DEVICE_A.upper()}"
    body = {**body, "elements": [], "edges": []}
    inventory = config_module.settings.inventory_service_url.rstrip("/")
    with respx.mock(assert_all_called=True) as mock:
        read = mock.post(f"{inventory}/devices/batch").respond(
            200, json={"items": [{"id": DEVICE_A}, {"id": DEVICE_B}]}
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/commit", json=body, headers=headers())
    assert resp.status_code == 422
    assert "at vlan" in resp.json()["detail"]
    [call] = read.calls
    assert json.loads(call.request.content) == {"device_ids": [DEVICE_A, DEVICE_B]}
    assert call.request.headers["authorization"] == headers()["Authorization"]


# --- While a configuration is judged ---------------------------------------------------------


async def test_a_commit_judges_its_config_on_a_worker_thread(monkeypatch):
    """The judgment is held at its first clock reading until another request has been
    answered."""
    begun, let_go = threading.Event(), threading.Event()
    released: list[bool] = []

    def held_clock() -> float:
        begun.set()
        released.append(let_go.wait(HANG_SECONDS))
        return 0.0

    monkeypatch.setattr(device_config, "_cpu_clock", held_clock)
    committing = asyncio.create_task(commit())
    async with asyncio.timeout(HANG_SECONDS):
        while not begun.is_set():
            await asyncio.sleep(0.01)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        health = await client.get("/health")
    judged_meanwhile = not committing.done()
    let_go.set()
    resp, _called = await committing
    assert health.status_code == 200, health.text
    assert judged_meanwhile
    assert released == [True]
    assert resp.status_code == 200, resp.text
