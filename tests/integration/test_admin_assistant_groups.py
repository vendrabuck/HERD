"""New device groups for the devices of a plan, through the gateway, with the real inventory (ADR
0020, issue #2622): a template, its devices, and two groups for them are planned, confirmed once,
and read back in inventory; each group holds exactly its own devices; who sees the devices is
what docs/specs/ai-features.md says; and a group whose name was taken between the review and the
confirm gains no device.

The devices come from a table with its mapping or from the scripted answers of the AI mock
(docker-compose.ai-mock.yml, where the setting is on). Naming groups asks no model.
"""

import unicodedata
import uuid

import pytest

from .test_admin_assistant_templates import (
    PLANS,
    TYPED,
    _device,
    _named,
    _plan_of_both,
    needs_mock,
    template_name,  # noqa: F401 (a fixture)
)

pytestmark = [pytest.mark.asyncio, needs_mock]


@pytest.fixture
def mark() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
def device_names(mark) -> list[str]:
    return [f"int-grouped-{mark}-1", f"int-grouped-{mark}-2"]


async def _groups(client) -> dict[str, dict]:
    """Every device group by its name."""
    found, skip = {}, 0
    while True:
        resp = await client.get("/inventory/device-groups", params={"skip": skip, "limit": 500})
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        found |= {item["name"]: item for item in items}
        if len(items) < 500:
            return found
        skip += 500


async def _members(client, group_id: str) -> list[str]:
    resp = await client.get(f"/inventory/device-groups/{group_id}")
    assert resp.status_code == 200, resp.text
    return sorted(device["device_name"] for device in resp.json()["devices"])


@pytest.fixture
async def groups_of_this_run(admin_client, mark):
    """Deletes every device group this test left, by the mark in its name."""
    yield
    for name, group in (await _groups(admin_client)).items():
        if mark in name:
            gone = await admin_client.delete(f"/inventory/device-groups/{group['id']}")
            assert gone.status_code == 204, gone.text


async def _grouped(client, plan: dict, *groups: dict):
    return await client.post(
        f"{PLANS}/{plan['id']}/groups", json={"groups": list(groups)}, timeout=120
    )


async def _confirm(client, plan: dict, **body):
    devices = plan["devices"] - plan["refused"]
    writes = {"template": 1, "devices": devices, "groups": plan.get("groups", 0)}
    body = {
        "fingerprint": plan["fingerprint"],
        "writes": writes,
        "passwords": {"community": TYPED},
        **body,
    }
    return await client.post(f"{PLANS}/{plan['id']}/confirm", json=body, timeout=120)


def _ends(plan: dict) -> list:
    return [(g["result"], [m["result"] for m in g["members"]]) for g in plan["new_groups"]]


@pytest.fixture
async def sees_no_pool(admin_client, user_client, mark):
    """The regular user may see `No Pool`, and one device that is in it from before."""
    me = (await user_client.get("/auth/me")).json()["id"]
    made = await admin_client.post("/auth/groups", json={"name": f"int-no-pool-{mark}"})
    assert made.status_code == 201, made.text
    user_group = made.json()["id"]
    added = await admin_client.post(
        f"/auth/groups/{user_group}/members/bulk", json={"user_ids": [me]}
    )
    assert added.status_code == 200, added.text
    no_pool = (await _groups(admin_client))["No Pool"]["id"]
    grant = {"user_group_ids": [user_group]}
    path = f"/inventory/device-groups/{no_pool}/permissions"
    granted = await admin_client.post(f"{path}/bulk", json=grant)
    assert granted.status_code == 200, granted.text
    yield
    taken = await admin_client.post(f"{path}/bulk-remove", json=grant)
    assert taken.status_code == 200, taken.text
    assert (await admin_client.delete(f"/auth/groups/{user_group}")).status_code == 204


async def test_a_template_its_devices_and_two_groups_are_stored_after_one_confirm(
    admin_client,
    user_client,
    mgmt_driver,
    fresh_device,
    template_name,  # noqa: F811
    device_names,
    mark,
    groups_of_this_run,
    sees_no_pool,
):
    """The user, who may see `No Pool`, sees the device that is put in no group and the one that
    was there before, and neither of the two that are put in a new group."""
    both = await _plan_of_both(admin_client, mgmt_driver, template_name, device_names)
    extra = f"{device_names[0]}x"
    refined = await admin_client.post(
        f"{PLANS}/{both['from_plan_id']}/devices",
        json={
            "topology_type": "PHYSICAL",
            "text": f"{device_names[0]} 192.0.2.1\n{device_names[1]} 192.0.2.2\n{extra} 192.0.2.3",
        },
        timeout=120,
    )
    assert refined.status_code == 201, refined.text
    plan = refined.json()
    assert [row["name"] for row in plan["rows"]] == [*device_names, extra]
    first, second = f"int-first-{mark}", f"int-second-{mark}"
    resp = await _grouped(
        admin_client,
        plan,
        {"name": f"  {first} ", "devices": [1], "description": "From a plan"},
        {"name": second, "devices": [2]},
    )
    assert resp.status_code == 201, resp.text
    made = resp.json()
    assert [g["name"] for g in made["new_groups"]] == [first, second]
    assert not {first, second} & set(await _groups(admin_client))
    for writes in (None, {"template": 1, "devices": 3, "groups": 0}):
        blind = await _confirm(admin_client, made, writes=writes)
        assert (blind.status_code, blind.json()["detail"]["code"]) == (409, "not_all_shown")
    assert await _named(admin_client, template_name) == []
    before = await user_client.get(f"/inventory/devices/{fresh_device['id']}")
    assert before.status_code == 200, before.text

    resp = await _confirm(admin_client, made)
    assert resp.status_code == 200, resp.text
    done = resp.json()
    assert done["outcomes"] == {"created": 3} and done["problem"] is None, done
    assert _ends(done) == [("created", ["created"])] * 2
    stored = await _groups(admin_client)
    for group, name, device in zip(done["new_groups"], (first, second), device_names, strict=True):
        assert group["group_id"] == stored[name]["id"]
        assert await _members(admin_client, group["group_id"]) == [device]
        assert stored[name]["user_group_count"] == 0
    assert stored[first]["description"] == "From a plan"

    async def sees(device_id: str) -> bool:
        resp = await user_client.get(f"/inventory/devices/{device_id}")
        assert resp.status_code in (200, 404), resp.text
        return resp.status_code == 200

    ids = [(await _device(admin_client, name))[0]["id"] for name in (*device_names, extra)]
    assert [await sees(device_id) for device_id in ids] == [False, False, True]
    assert await sees(fresh_device["id"])
    # A second confirm and a later reader are told the same, and nothing is created again.
    assert (await _confirm(admin_client, made)).json() == done
    assert (await admin_client.get(f"{PLANS}/{made['id']}")).json() == done
    assert await _members(admin_client, done["new_groups"][0]["group_id"]) == [device_names[0]]
    listed = (await admin_client.get(PLANS)).json()["items"]
    assert [item["groups"] for item in listed if item["id"] == made["id"]] == [2]


async def test_a_group_name_taken_after_the_review_gains_no_device(
    admin_client,
    mgmt_driver,
    template_name,  # noqa: F811
    device_names,
    mark,
    groups_of_this_run,
):
    """The stored group stays as it was; the devices stay in `No Pool`; the other group goes on."""
    plan = await _plan_of_both(admin_client, mgmt_driver, template_name, device_names)
    taken, free = f"int-taken-{mark}", f"int-free-{mark}"
    groups = {"name": taken, "devices": [1]}, {"name": free, "devices": [2]}
    made = (await _grouped(admin_client, plan, *groups)).json()
    by_hand = await admin_client.post("/inventory/device-groups", json={"name": taken})
    assert by_hand.status_code == 201, by_hand.text
    before = (await _groups(admin_client))[taken]
    done = (await _confirm(admin_client, made)).json()
    assert done["outcomes"] == {"created": 2}
    assert _ends(done) == [("refused", ["not_tried"]), ("created", ["created"])]
    refused = done["new_groups"][0]
    assert refused["reason"].startswith(f"Device group '{taken}' already exists. ")
    assert "No Pool" in refused["reason"] and "Device Groups page" in refused["reason"]
    assert refused["group_id"] is None
    assert (await _groups(admin_client))[taken] == before
    assert await _members(admin_client, before["id"]) == []
    no_pool = (await _groups(admin_client))["No Pool"]["id"]
    in_no_pool = await _members(admin_client, no_pool)
    assert device_names[0] in in_no_pool and device_names[1] not in in_no_pool
    # Planned again now, the name is refused at once.
    again = await _grouped(admin_client, plan, *groups)
    assert again.status_code in (409, 422), again.text


async def test_the_check_of_a_name_is_what_inventory_does_with_it(
    admin_client,
    mgmt_driver,
    template_name,  # noqa: F811
    device_names,
    mark,
    groups_of_this_run,
):
    """Case, inner spaces, and the two Unicode forms of one letter, on PostgreSQL: a name the
    check calls free is created beside the stored one, and one it calls taken is a 409."""
    stored = f"int Caf\u00e9 {mark}"
    made = await admin_client.post("/inventory/device-groups", json={"name": stored})
    assert made.status_code == 201, made.text
    plan = await _plan_of_both(admin_client, mgmt_driver, template_name, device_names)
    same = [stored, f" {stored}\t", f"\u00a0{stored}"]
    others = [
        stored.upper(),
        stored.replace(" ", "  ", 1),
        unicodedata.normalize("NFD", stored),
        f"{stored}\u200b",
    ]
    for name in same:
        refused = await _grouped(admin_client, plan, {"name": name, "devices": "all"})
        assert refused.status_code == 409, (name, refused.text)
        assert refused.json()["detail"]["code"] == "group_name_taken"
        by_hand = await admin_client.post("/inventory/device-groups", json={"name": name.strip()})
        assert by_hand.status_code == 409, (name, by_hand.text)
    for name in others:
        free = await _grouped(admin_client, plan, {"name": name, "devices": "all"})
        assert free.status_code == 201, (name, free.text)
        by_hand = await admin_client.post("/inventory/device-groups", json={"name": name})
        assert by_hand.status_code == 201, (name, by_hand.text)
        assert by_hand.json()["name"] == free.json()["new_groups"][0]["name"] == name


async def test_a_user_names_no_group(
    user_client,
    admin_client,
    mgmt_driver,
    template_name,  # noqa: F811
    device_names,
):
    plan = await _plan_of_both(admin_client, mgmt_driver, template_name, device_names)
    resp = await _grouped(user_client, plan, {"name": "x", "devices": "all"})
    assert resp.status_code == 403, resp.text
