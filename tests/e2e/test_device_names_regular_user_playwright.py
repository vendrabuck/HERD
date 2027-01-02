"""Playwright e2e: a regular user reads device NAMES on their reservation (issue #2141).

Before #2141 a regular user's reservation screens named devices from the walk of
`GET /inventory/devices`, which gives a non-admin visible DUTs only (INV-VIS-4), so a
switch granted to their group was shown as the first 8 characters of its id on the
calendar's row, on a Routes tab hop and route card, and on the Inventory tab's
`Connected To` column. The screens now complete the walk with one batch read of the
ids it lacks (RES-VIEW-5, RES-VIEW-8, RES-CAL-6).

The far end of a cable is named by the cable itself (issue #2154, TOPO-CONN-15): the
cable list answers the name of each end of the cables it returns, so the device page's
Ports table, the Inventory list's expanded row, and the reservation's Inventory tab all
name the switch the user may not see, as plain text and not as a link to a page they
could not open, while the granted switch stays a link. On the granted switch's own page
and Inventory tab row, the devices behind it that the user may not see read `Hidden
device`: a shared switch does not name them. No part of any id is shown. A
second regular user in the same group reads the same names on the reservation they do not
own, since they may read the same cables.

Self-seeds, as the admin: a mock L1 driver and template with two switches, a bare
Management driver and template with three DUTs and a port template, ports on DUTs A and B
and the granted switch, cables (DUTs A, B, and C eth0 and the other switch p4 to the
granted switch, DUT A eth1 to the other switch), a
fresh role="user" account and a second one (self-registered; auth has no user delete,
so the marker-named accounts persist), and a user group holding both and a device group
granting it DUTs A and B and the first switch (the `names_lab` fixture). One test reads
the Inventory list and the device page, one the granted switch's page. The other books
all three for the coming hour, with no topology, and reads the calendar, then the
reservation's Routes and Inventory tabs, and the second user reads the Inventory tab.
Teardown follows the contract: cancel the reservation, then delete the cables, the
devices, and the rest.
"""

import io
import re
import tarfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login

_MOCK_L1_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l1"

# The words a screen shows where a device has no name to show
# (frontend/src/lib/deviceLabels.ts): never beside a cable whose name was read.
NO_NAME_WORDS = ("Hidden device", "Unknown device", "Unnamed device")


def _mock_l1_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_MOCK_L1_DIR / name, arcname=name)
    return buf.getvalue()


def _dut_driver_tarball() -> bytes:
    body = b"class Driver:\n    pass\n"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(body)
        tf.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def _register_regular_user(suffix: str) -> tuple[str, str]:
    email = f"e2e-names-{suffix}@example.com"
    password = f"e2e-names-{suffix}-pw1!"
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.post(
            f"{HOST_BASE_URL}/api/auth/register",
            json={"email": email, "username": f"e2e-names-{suffix}", "password": password},
        )
    if resp.status_code == 409:
        pytest.skip("local registration disabled (AUTH_METHOD=ldap); cannot provision a user")
    assert resp.status_code == 201, resp.text
    return email, password


def _template(admin, name: str, driver_id: str | None, model: str, kind: str = "device") -> dict:
    body: dict = {
        "name": name,
        "template_type": kind,
        "sections": [{"name": "General", "fields": []}],
    }
    if kind == "device":
        body.update(
            {
                "driver_id": driver_id,
                "vendor": "PlaywrightVendor",
                "model": model,
                "sections": [
                    {
                        "name": "General",
                        "fields": [{"key": "model", "label": "Model", "type": "string"}],
                    }
                ],
            }
        )
    return pw_api(admin, "POST", "/inventory/templates", json=body).json()


def _device(admin, name: str, template_id: str) -> dict:
    return pw_api(
        admin,
        "POST",
        "/inventory/devices",
        json={
            "name": name,
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "test"},
        },
    ).json()


def _delete_device_when_free(admin, device_id: str, *, timeout: float = 20.0) -> None:
    """Delete a device, again while the cancelled booking still holds it (409)."""
    deadline = time.monotonic() + timeout
    while True:
        resp = pw_api(admin, "DELETE", f"/inventory/devices/{device_id}", allow_errors=True)
        if resp.status_code != 409 or time.monotonic() > deadline:
            assert resp.status_code in (204, 404), resp.text
            return
        time.sleep(0.5)


def _is_batch(response) -> bool:
    return (
        response.request.method == "POST"
        and response.url.endswith("/api/inventory/devices/batch")
        and response.status == 200
    )


def _expect_far_ends(place, lab) -> None:
    """`place` names both far ends of DUT A's cables: the granted switch as a link to its
    page, the one the user may not see as text and no link; no words for a missing name,
    and no part of any id."""
    link = place.get_by_role("link", name=f"{lab.granted['name']}, p1", exact=True)
    expect(link).to_be_visible()
    expect(link).to_have_attribute("href", f"/inventory/{lab.granted['id']}")
    expect(place.get_by_text(f"{lab.ungranted['name']}, p1", exact=True)).to_be_visible()
    expect(
        place.get_by_role("link", name=re.compile(re.escape(lab.ungranted["name"])))
    ).to_have_count(0)
    expect(place.locator(f"a[href*='{lab.ungranted['id']}']")).to_have_count(0)
    for words in NO_NAME_WORDS:
        expect(place).not_to_contain_text(words)
    for short in lab.short_ids:
        expect(place).not_to_contain_text(short)


def _expect_hidden_behind_the_switch(place, lab) -> None:
    """`place` names what the granted switch is cabled to: the user's two DUTs as links,
    the two devices they may not see in words, with the cable's port and no link."""
    for dut, port in ((lab.dut_a, "eth0"), (lab.dut_b, "eth0")):
        expect(place.get_by_role("link", name=f"{dut['name']}, {port}", exact=True)).to_be_visible()
    for port in ("eth0", "p4"):
        expect(place.get_by_text(f"Hidden device, {port}", exact=True)).to_have_count(1)
    expect(place.get_by_role("link", name=re.compile("Hidden device"))).to_have_count(0)
    for hidden in (lab.dut_c, lab.ungranted):
        expect(place).not_to_contain_text(hidden["name"])
        expect(place.locator(f"a[href*='{hidden['id']}']")).to_have_count(0)
    for short in lab.short_ids:
        expect(place).not_to_contain_text(short)


@pytest.fixture
def names_lab(pw_page, pw_contexts):
    """The devices, cables, groups, and two signed-in regular users of the module
    docstring; a test appends each reservation it books to `reservations`."""
    admin = pw_page
    pw_login(admin)
    suffix = uuid.uuid4().hex[:8]
    email, password = _register_regular_user(suffix)
    other_email, other_password = _register_regular_user(f"{suffix}-b")

    created: dict = {"devices": [], "connections": [], "templates": [], "drivers": []}
    user = stranger = None
    reservations: list[str] = []
    try:
        # --- Seed, as the admin ---
        files = {"file": ("mock_l1.tar.gz", _mock_l1_tarball(), "application/gzip")}
        l1_driver = pw_api(
            admin,
            "POST",
            "/inventory/drivers",
            files=files,
            data={
                "name": f"pw-2141-l1-{suffix}",
                "connection_type": "Layer 1 Switch",
                "description": "device names e2e L1 driver",
            },
        ).json()["id"]
        created["drivers"].append(l1_driver)
        files = {"file": ("dut.tar.gz", _dut_driver_tarball(), "application/gzip")}
        dut_driver = pw_api(
            admin,
            "POST",
            "/inventory/drivers",
            files=files,
            data={
                "name": f"pw-2141-dut-{suffix}",
                "connection_type": "Management",
                "description": "device names e2e DUT driver",
            },
        ).json()["id"]
        created["drivers"].append(dut_driver)
        l1_template = _template(admin, f"pw-2141-l1-tmpl-{suffix}", l1_driver, "MockL1")["id"]
        dut_template = _template(admin, f"pw-2141-dut-tmpl-{suffix}", dut_driver, "DUT")["id"]
        port_template = _template(admin, f"pw-2141-port-{suffix}", None, "", kind="port")["id"]
        created["templates"] += [l1_template, dut_template, port_template]

        granted = _device(admin, f"pw-2141-granted-sw-{suffix}", l1_template)
        ungranted = _device(admin, f"pw-2141-other-sw-{suffix}", l1_template)
        dut_a = _device(admin, f"pw-2141-dut-a-{suffix}", dut_template)
        dut_b = _device(admin, f"pw-2141-dut-b-{suffix}", dut_template)
        dut_c = _device(admin, f"pw-2141-dut-c-{suffix}", dut_template)
        created["devices"] += [d["id"] for d in (granted, ungranted, dut_a, dut_b, dut_c)]
        for dut, ports in (
            (dut_a, ("eth0", "eth1")),
            (dut_b, ("eth0",)),
            (granted, ("p1", "p2", "p3", "p4")),
        ):
            for port in ports:
                pw_api(
                    admin,
                    "POST",
                    f"/inventory/devices/{dut['id']}/ports",
                    json={"name": port, "template_id": port_template},
                )
        for a, a_port, b, b_port in (
            (dut_a, "eth0", granted, "p1"),
            (dut_b, "eth0", granted, "p2"),
            (dut_a, "eth1", ungranted, "p1"),
            (dut_c, "eth0", granted, "p3"),
            (granted, "p4", ungranted, "p4"),
        ):
            created["connections"].append(
                pw_api(
                    admin,
                    "POST",
                    "/cabling/connections",
                    json={
                        "device_a_id": a["id"],
                        "port_a": a_port,
                        "device_b_id": b["id"],
                        "port_b": b_port,
                        "connection_type": "L1",
                    },
                ).json()["id"]
            )

        # --- The regular user, shown the two DUTs and the granted switch ---
        user = pw_contexts.new(ignore_https_errors=True).new_page()
        pw_login(user, email, password)
        me = pw_api(user, "GET", "/auth/me").json()
        assert me["role"] == "user"
        stranger = pw_contexts.new(ignore_https_errors=True).new_page()
        pw_login(stranger, other_email, other_password)
        other = pw_api(stranger, "GET", "/auth/me").json()
        assert other["role"] == "user"
        created["user_group"] = pw_api(
            admin,
            "POST",
            "/auth/groups",
            json={"name": f"pw-2141-ug-{suffix}", "description": "e2e"},
        ).json()["id"]
        pw_api(
            admin,
            "POST",
            f"/auth/groups/{created['user_group']}/members/bulk",
            json={"user_ids": [me["id"], other["id"]]},
        )
        created["device_group"] = pw_api(
            admin,
            "POST",
            "/inventory/device-groups",
            json={"name": f"pw-2141-dg-{suffix}", "description": "e2e"},
        ).json()["id"]
        pw_api(
            admin,
            "POST",
            f"/inventory/device-groups/{created['device_group']}/devices/bulk",
            json={"device_ids": [dut_a["id"], dut_b["id"], granted["id"]]},
        )
        pw_api(
            admin,
            "POST",
            f"/inventory/device-groups/{created['device_group']}/permissions/bulk",
            json={"user_group_ids": [created["user_group"]]},
        )
        # The list the screens walk holds the DUTs and never the switch.
        listed = pw_api(user, "GET", "/inventory/devices?limit=500").json()["items"]
        assert granted["id"] not in {d["id"] for d in listed}

        yield SimpleNamespace(
            admin=admin,
            user=user,
            stranger=stranger,
            granted=granted,
            ungranted=ungranted,
            dut_a=dut_a,
            dut_b=dut_b,
            dut_c=dut_c,
            short_ids=[d["id"][:8] for d in (granted, ungranted, dut_a, dut_b, dut_c)],
            suffix=suffix,
            reservations=reservations,
        )
    finally:
        for reservation_id in reservations:
            pw_api(user, "DELETE", f"/reservations/{reservation_id}", allow_errors=True)
        for connection_id in created["connections"]:
            pw_api(admin, "DELETE", f"/cabling/connections/{connection_id}", allow_errors=True)
        for device_id in created["devices"]:
            _delete_device_when_free(admin, device_id)
        for template_id in created["templates"]:
            pw_api(admin, "DELETE", f"/inventory/templates/{template_id}", allow_errors=True)
        for driver_id in created["drivers"]:
            pw_api(admin, "DELETE", f"/inventory/drivers/{driver_id}", allow_errors=True)
        if created.get("device_group"):
            pw_api(
                admin,
                "DELETE",
                f"/inventory/device-groups/{created['device_group']}",
                allow_errors=True,
            )
        if created.get("user_group"):
            pw_api(admin, "DELETE", f"/auth/groups/{created['user_group']}", allow_errors=True)


def test_a_regular_user_reads_the_far_end_of_a_cable_by_name_on_the_inventory_list_and_device_page(
    names_lab,
):
    """Issue #2154: both places used to show the first 8 characters of the switch's id,
    as a link to a page the user cannot open."""
    lab = names_lab
    user = lab.user
    device_lists: list[str] = []
    user.on(
        "request",
        lambda request: (
            device_lists.append(request.url)
            if request.method == "GET" and "/api/inventory/devices?" in request.url
            else None
        ),
    )

    # --- The Inventory list's expanded row ---
    user.goto(f"{HOST_BASE_URL}/inventory")
    row = user.locator("tbody tr", has_text=lab.dut_a["name"])
    expect(row).to_be_visible()
    row.get_by_role("button", name=re.compile("^Expand")).click()
    ports = user.locator("table table", has_text="Connected To")
    expect(ports).to_be_visible()
    _expect_far_ends(ports, lab)

    # --- The device page's Ports table ---
    device_lists.clear()
    user.goto(f"{HOST_BASE_URL}/inventory/{lab.dut_a['id']}")
    ports = user.locator("table", has_text="Connected To")
    expect(ports).to_be_visible()
    _expect_far_ends(ports, lab)
    # The names came with the cables: the page walked no device list for them.
    assert device_lists == []

    # The name is all they got: the switch itself is still not theirs to read.
    hidden = pw_api(user, "GET", f"/inventory/devices/{lab.ungranted['id']}", allow_errors=True)
    assert hidden.status_code == 404

    # The granted switch's link opens its page.
    ports.get_by_role("link", name=f"{lab.granted['name']}, p1", exact=True).click()
    expect(user.get_by_role("heading", name=lab.granted["name"])).to_be_visible()


def test_a_shared_switch_does_not_name_the_hidden_devices_behind_it(names_lab):
    """Issue #2154: the user may open the granted switch, and what else is cabled to it
    stays unnamed, in the page and in the answer the page read."""
    lab = names_lab
    user = lab.user
    with user.expect_response(
        lambda r: "/api/cabling/connections?" in r.url and lab.granted["id"] in r.url
    ) as read:
        user.goto(f"{HOST_BASE_URL}/inventory/{lab.granted['id']}")
    expect(user.get_by_role("heading", name=lab.granted["name"])).to_be_visible()
    _expect_hidden_behind_the_switch(user.locator("table", has_text="Connected To"), lab)
    answer = read.value.text()
    assert lab.dut_a["name"] in answer
    for hidden in (lab.dut_c, lab.ungranted):
        assert hidden["name"] not in answer


def test_a_regular_user_reads_device_names_on_the_calendar_routes_and_inventory_tabs(names_lab):
    lab = names_lab
    user, stranger = lab.user, lab.stranger
    granted, dut_a, dut_b = lab.granted, lab.dut_a, lab.dut_b
    now = datetime.now(timezone.utc)
    purpose = f"pw-device-names-{lab.suffix}"
    lab.reservations.append(
        pw_api(
            user,
            "POST",
            "/reservations/",
            json={
                "device_ids": [dut_a["id"], dut_b["id"], granted["id"]],
                "purpose": purpose,
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        ).json()["id"]
    )

    # --- The calendar: the granted switch's row carries its name ---
    with user.expect_response(_is_batch):
        user.goto(f"{HOST_BASE_URL}/reservations/calendar")
    timeline = user.locator(".min-w-\\[800px\\]")
    expect(timeline.get_by_text(granted["name"], exact=True)).to_be_visible()
    expect(timeline.get_by_title(granted["name"], exact=True)).to_have_count(1)
    for short in lab.short_ids:
        expect(timeline).not_to_contain_text(short)

    # --- The reservation's Routes tab: the hop through the granted switch ---
    user.goto(f"{HOST_BASE_URL}/reservations")
    row = user.locator("tr", has_text=purpose)
    expect(row).to_be_visible()
    row.click()
    dialog = user.locator("dialog[open]")
    expect(dialog).to_have_accessible_name("Reservation")
    # The Devices list and the Activity table both name the switch.
    expect(dialog.get_by_role("listitem").filter(has_text=granted["name"])).to_have_count(1)
    expect(dialog.get_by_role("cell", name=granted["name"], exact=True)).to_be_visible()
    # The dialog links each device its one batch read answered (RES-VIEW-12).
    for device in (dut_a, dut_b, granted):
        link = dialog.get_by_role("link", name=device["name"], exact=True)
        expect(link).to_have_attribute("href", f"/inventory/{device['id']}")
    # The Routes tab asks the shared source, which sends at most one batch read, for the
    # ids the device list leaves out: the switch alone (RES-VIEW-8).
    batch_posts: list[list[str]] = []
    user.on(
        "request",
        lambda request: (
            batch_posts.append(request.post_data_json["device_ids"])
            if request.method == "POST" and request.url.endswith("/api/inventory/devices/batch")
            else None
        ),
    )
    dialog.get_by_role("button", name="Routes", exact=True).click()
    expect(dialog.get_by_text("Possible routes between these devices")).to_be_visible()
    # The switch heads the cards of its pairs and is the hop between the DUTs.
    expect(dialog.get_by_text(granted["name"], exact=True).first).to_be_visible()
    assert dialog.get_by_text(granted["name"], exact=True).count() >= 2
    assert batch_posts == [[granted["id"]]]
    for short in lab.short_ids:
        expect(dialog).not_to_contain_text(short)

    # --- The Inventory tab: the far ends as the device page names them ---
    dialog.get_by_role("button", name="Inventory", exact=True).click()
    dialog.get_by_role("button", name=re.compile(re.escape(dut_a["name"]))).click()
    _expect_far_ends(dialog, lab)

    # The granted switch's row: what is behind it and not theirs to see stays unnamed.
    dialog.get_by_role("button", name=re.compile(re.escape(dut_a["name"]))).click()
    dialog.get_by_role("button", name=re.compile("^" + re.escape(granted["name"]))).click()
    _expect_hidden_behind_the_switch(dialog, lab)

    # --- The second user, who does not own the reservation, opens it from the calendar
    # and reads the same cables of a device they may see, so the same names ---
    with stranger.expect_response(_is_batch):
        stranger.goto(f"{HOST_BASE_URL}/reservations/calendar")
    stranger_timeline = stranger.locator(".min-w-\\[800px\\]")
    stranger_timeline.get_by_title(re.compile(re.escape(f": {purpose}") + "$")).first.click()
    stranger_dialog = stranger.locator("dialog[open]")
    expect(stranger_dialog).to_have_accessible_name("Reservation")
    stranger_dialog.get_by_role("button", name="Inventory", exact=True).click()
    stranger_dialog.get_by_role("button", name=re.compile(re.escape(dut_a["name"]))).click()
    _expect_far_ends(stranger_dialog, lab)
