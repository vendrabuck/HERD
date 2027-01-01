"""Rehearsals of one list of names at the same time, through the gateway (issue #2600,
INV-BULK-33): each says what it says alone, and a client that gives up does not keep the
turn. Two administrators' drafts of the same devices, which ai-orchestrator rehearses with
inventory's dry run, both end with a plan in which every device can be created.

The second list is always in the opposite order of the first: that is how two rehearsals
came to wait for each other.
"""

import asyncio
import json
import time
import uuid

import httpx
import pytest

from ._ai_helpers import AI_MOCK_REQUIRED_REASON, ai_mock_active

pytestmark = pytest.mark.asyncio

DEVICES = 50


@pytest.fixture
async def template(admin_client, mgmt_driver):
    field = {"key": "ip", "label": "IP Address", "type": "string", "required": True}
    payload = {
        "name": f"int-at-once-{uuid.uuid4().hex[:8]}",
        "template_type": "device",
        "driver_id": mgmt_driver["id"],
        "vendor": "IntegrationVendor",
        "model": "IntegrationModel",
        "sections": [{"name": "Login", "fields": [field]}],
    }
    resp = await admin_client.post("/inventory/templates", json=payload)
    assert resp.status_code == 201, resp.text
    yield resp.json()
    gone = await admin_client.delete(f"/inventory/templates/{resp.json()['id']}")
    assert gone.status_code in (200, 204), gone.text


@pytest.fixture
def names():
    mark = uuid.uuid4().hex[:8]
    return [f"int-at-once-{mark}-{n:02}" for n in range(DEVICES)]


def _device_rows(names, template_name: str) -> list[dict]:
    row = {"template_name": template_name, "topology_type": "PHYSICAL"}
    return [{**row, "name": name, "field_data": {"ip": "192.0.2.1"}} for name in names]


def _template_rows(names) -> list[dict]:
    row = {"template_type": "port", "vendor": "V", "model": "M"}
    section = {"name": "S", "fields": [{"key": "k", "label": "K", "type": "string"}]}
    return [{**row, "name": name, "sections": [section]} for name in names]


def _file(document) -> dict:
    return {"file": ("f.json", json.dumps(document).encode(), "application/json")}


async def _rehearsed(client, path: str, document, **params) -> list[dict]:
    """Every row the rehearsal judged."""
    resp = await client.post(f"/inventory{path}", params=params, files=_file(document), timeout=120)
    assert resp.status_code == 200, resp.text
    answer = resp.json()
    reports = [answer] if "rows" in answer else [answer["templates"], answer["devices"]]
    return [row for report in reports for row in report["rows"]]


async def test_every_kind_of_rehearsal_at_once_on_the_same_names(admin_client, template, names):
    back = names[::-1]
    dry = {"dry_run": "true"}
    used = template["name"]

    def both(order):
        return {"templates": _template_rows(order), "devices": _device_rows(order, used)}

    answers = await asyncio.gather(
        _rehearsed(admin_client, "/devices/import", _device_rows(names, used), **dry),
        _rehearsed(admin_client, "/devices/import", _device_rows(back, used), **dry),
        _rehearsed(admin_client, "/templates/import", _template_rows(names), **dry),
        _rehearsed(admin_client, "/templates/import", _template_rows(back), **dry),
        _rehearsed(admin_client, "/import/rehearsal", both(names)),
        _rehearsed(admin_client, "/import/rehearsal", both(back)),
    )
    assert [len(rows) for rows in answers] == [DEVICES] * 4 + [2 * DEVICES] * 2
    for rows in answers:
        assert {(row["action"], row["reason"]) for row in rows} == {("create", None)}


async def test_a_client_that_gives_up_does_not_keep_the_turn(admin_client, template, names):
    """A rehearsal of 1,500 devices takes seconds; a small one sent after its client has
    left does not wait for it."""
    many = [f"{names[0]}-{n}" for n in range(1500)]
    with pytest.raises(httpx.ReadTimeout):
        await admin_client.post(
            "/inventory/devices/import",
            params={"dry_run": "true"},
            files=_file(_device_rows(many, template["name"])),
            timeout=httpx.Timeout(30, read=1),
        )
    gave_up = time.monotonic()
    rows = _device_rows(names, template["name"])
    answer = await _rehearsed(admin_client, "/devices/import", rows, dry_run="true")
    small = time.monotonic() - gave_up
    whole = await _rehearsed(
        admin_client, "/devices/import", _device_rows(many, template["name"]), dry_run="true"
    )
    took = time.monotonic() - gave_up - small
    assert {row["action"] for row in [*answer, *whole]} == {"create"}
    assert small < took / 2, f"{small:.1f} s, and {took:.1f} s for the large one"


@pytest.mark.skipif(not ai_mock_active(), reason=AI_MOCK_REQUIRED_REASON)
async def test_two_drafts_of_the_same_devices_both_end_with_a_true_plan(
    admin_client, template, names
):
    async def drafted(order) -> dict:
        table = "name,ip\n" + "".join(f"{name},192.0.2.{n}\n" for n, name in enumerate(order))
        resp = await admin_client.post(
            "/ai/admin/plans/table",
            files={"file": ("devices.csv", table.encode(), "text/csv")},
            data={"template_id": template["id"], "topology_type": "PHYSICAL", "header_line": "1"},
            timeout=120,
        )
        assert resp.status_code == 201, resp.text
        return resp.json()

    plans = await asyncio.gather(drafted(names), drafted(names[::-1]))
    for plan, order in zip(plans, (names, names[::-1]), strict=True):
        assert [(row["name"], row["refused"]) for row in plan["rows"]] == [(n, None) for n in order]
