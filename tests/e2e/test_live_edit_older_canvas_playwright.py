"""Playwright e2e: a dynamic instance another tab committed outlives an older canvas
(issue #2320, TOPO-UIFORK-17).

Tab 1 opens live edit on a canvas of two devices and the reservation's dynamic instance,
which the fork draws by itself (TOPO-INST-1). Tab 2 then commits a version with the instance
in a place of its own. After that the stored draft becomes a copy of an older canvas, in one
of the ways below, the page is loaded again and still draws the instance, and Commit is
pressed with nothing changed. The Commit sends the fork save and no PATCH, and the instance
is still booked. A PATCH that left it out would destroy it, and a reservation cannot ask for
another one (DYN-REQ-3).

- `restored`: tab 1, opened before that Commit, restores version 1.
- `edited, then restored`: tab 1 first stores an edit of its older canvas.
- `restored, then edited in a later visit`: the restored draft is edited before the Commit.
- `stored by a page of an older release`: a draft that names no version and lacks the
  instance, sent as that page sends it, and `the same, then edited in a later visit`.

The last step is the other direction on the same reservation: version 2 is restored, a
device it draws is deleted, and the Commit takes that device off and keeps the instance.

Self-seeds through the API: the two devices of `editor_lab.Lab`, and a dynamic template on
the hardware-free `drivers/mock_hypervisor` recipe. The instance is put on tab 2's canvas
through the stored draft, in the place the test gives it.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token, pw_tracked_page
from .editor_checks import pointer_target, wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi, device_node
from .test_deleted_device_names_playwright import _recipe_tarball
from .test_live_edit_removal_playwright import _commit
from .test_version_view_writes_playwright import _is_draft_put, _move_node, _version_row

pytestmark = pytest.mark.timeout(300)

WAIT_MS = 30_000
INSTANCE_SECONDS = 90


def _dynamic_template(lab: Lab, made: list[str], fields: tuple[dict, ...] = ()) -> str:
    """A dynamic template on the mock hypervisor, with `fields`; each path made is appended
    to `made`."""

    def make(path: str, **request) -> str:
        new_id = lab.api.call("POST", path, **request).json()["id"]
        made.append(f"{path}/{new_id}")
        return new_id

    secret = make(
        "/secrets/secrets",
        json={
            "name": lab.name("secret"),
            "type": "password",
            "data": {"username": "svc", "password": "e2e-older-canvas"},
        },
    )
    hypervisor = make(
        "/inventory/hypervisors",
        json={
            "name": lab.name("hv"),
            "endpoint": "https://mock-hv.example:8006",
            "hypervisor_type": "mock",
            "secret_id": secret,
        },
    )
    driver = make(
        "/inventory/drivers",
        files={"file": ("mock_hv.tar.gz", _recipe_tarball(), "application/gzip")},
        data={"name": lab.name("hvdrv"), "connection_type": "Hypervisor"},
    )
    return make(
        "/inventory/templates",
        json={
            "name": lab.name("dyntmpl"),
            "template_type": "dynamic",
            "driver_id": driver,
            "hypervisor_id": hypervisor,
            "vendor": "e2e-smoke",
            "model": "MockInstance",
            "sections": [{"name": "Instance", "fields": list(fields)}],
        },
    )


def _wait_until(done, what: str) -> None:
    deadline = time.monotonic() + INSTANCE_SECONDS
    while not done():
        assert time.monotonic() < deadline, what
        time.sleep(0.5)


def _instance_node(device_id: str) -> dict:
    return {
        "id": "n-instance",
        "type": "deviceNode",
        "position": {"x": 360, "y": 560},
        "data": {"device": {"id": device_id}},
    }


def _restore(page, number: int) -> None:
    """Restore a version from the history panel; returns with its canvas on screen."""
    page.get_by_role("button", name="History", exact=True).click()
    row = _version_row(page, number)
    row.get_by_role("button", name="Restore", exact=True).click()
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/restore"), timeout=WAIT_MS
    ) as restored:
        page.locator("dialog[open]").get_by_role("button", name="Restore", exact=True).click()
    assert restored.value.status == 200, restored.value.text()
    # The bar offers Commit again once the restored canvas is on screen.
    expect(page.get_by_role("button", name="Commit to reservation", exact=True)).to_be_enabled(
        timeout=WAIT_MS
    )
    page.get_by_role("button", name="History", exact=True).click()


def _edit(page) -> dict:
    """Move device B, the middle one, which no panel covers, and wait until the draft is
    stored; the canvas that was sent."""
    with page.expect_response(_is_draft_put, timeout=WAIT_MS) as stored:
        _move_node(page, "n-b", 0, 60)
    assert stored.value.status == 200, stored.value.text()
    return stored.value.request.post_data_json["canvas_data"]


def _open(page, url: str, nodes: int) -> None:
    """Load the editor from the server and wait for its canvas, and for the read of the
    version its draft is a copy of when the draft names none (TOPO-UIFORK-4)."""
    page.goto("about:blank")
    page.goto(url)
    wait_canvas_ready(page)
    expect(page.locator(".react-flow__node")).to_have_count(nodes, timeout=WAIT_MS)
    page.wait_for_load_state("networkidle")


WAYS = (
    "restored",
    "edited, then restored",
    "restored, then edited in a later visit",
    "stored by a page of an older release",
    "stored by a page of an older release, then edited in a later visit",
)


@pytest.mark.parametrize("way", WAYS)
def test_an_instance_committed_in_another_tab_stays_when_an_older_canvas_is_committed(pw_page, way):
    page = pw_page
    pw_login(page)
    token = pw_token(page)
    assert token, "no access token in localStorage after the sign-in"
    api = StackApi(token)
    lab = Lab(api, "oldercanvas")
    cleanup = Cleanup(api)
    made: list[str] = []
    instance = None

    def instance_gone() -> bool:
        with httpx.Client(verify=False, timeout=30.0, headers=api.headers) as client:
            read = client.get(f"{api.base_url}/inventory/devices/{instance}")
        return read.status_code == 404

    try:
        lab.build(cables=0)
        template = _dynamic_template(lab, made)
        older = {
            "nodes": [device_node("n-a", lab.a, 200, 240), device_node("n-b", lab.b, 560, 240)],
            "edges": [],
        }
        topology_id = cleanup.topology(lab.name("topo"), older)
        now = datetime.now(timezone.utc)
        rid = api.call(
            "POST",
            "/reservations/",
            json={
                "device_ids": [lab.a.id, lab.b.id],
                "dynamic_requests": [{"template_id": template}],
                "topology_id": topology_id,
                "purpose": lab.name("res"),
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        ).json()["id"]
        cleanup.reservation_ids.append(rid)

        def reservation() -> dict:
            return api.call("GET", f"/reservations/{rid}").json()

        _wait_until(lambda: reservation()["status"] == "ACTIVE", "never became ACTIVE")
        booked = set(reservation()["device_ids"])
        (instance,) = booked - {lab.a.id, lab.b.id}
        url = f"{HOST_BASE_URL}/topology/{topology_id}?reservationId={rid}"
        draft_path = f"/reservations/{rid}/fork/canvas"
        nodes = page.locator(".react-flow__node")

        _open(page, url, 3)
        with pw_tracked_page(page.context) as other:
            newer = {**older, "nodes": [*older["nodes"], _instance_node(instance)]}
            api.call("PUT", draft_path, json={"canvas_data": newer})
            _open(other, url, 3)
            assert _commit(other, rid) == (2, [])

        if way.startswith("stored by"):
            api.call("PUT", draft_path, json={"canvas_data": older})
        else:
            if way.startswith("edited"):
                assert _edit(page)["draftOfVersion"] == 1
                _open(page, url, 3)
            _restore(page, 1)
        _open(page, url, 3)
        if way.endswith("a later visit"):
            # A restored draft is a copy of version 1; the other has every device of version 2.
            assert _edit(page)["draftOfVersion"] == (1 if way.startswith("restored") else 2)
            _open(page, url, 3)

        version, patches = _commit(page, rid)
        assert (version, patches) == (3, [])
        assert set(reservation()["device_ids"]) == booked
        assert api.call("GET", f"/inventory/devices/{instance}").json()["status"] == "RESERVED"

        # The other direction: what the person deletes here leaves, and nothing else does.
        _restore(page, 2)
        expect(nodes).to_have_count(3, timeout=WAIT_MS)
        node_b = page.locator('.react-flow__node[data-id="n-b"]')
        page.mouse.click(*pointer_target(node_b))
        expect(node_b).to_have_class(re.compile(r"\bselected\b"))
        page.keyboard.press("Delete")
        expect(nodes).to_have_count(2)
        version, patches = _commit(page, rid)
        assert version == 4
        assert [set(sent) for sent in patches] == [{lab.a.id, instance}]
        assert set(reservation()["device_ids"]) == {lab.a.id, instance}
        assert api.call("GET", f"/inventory/devices/{instance}").json()["status"] == "RESERVED"
    finally:
        try:
            cleanup.close()
            if instance is not None:
                _wait_until(instance_gone, "the instance's device was not deleted")
        finally:
            try:
                refusals = [refusal for path in reversed(made) if (refusal := api.delete(path))]
                assert refusals == [], refusals
            finally:
                lab.teardown()
