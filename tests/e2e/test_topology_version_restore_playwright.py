"""Playwright e2e: a plain topology's version Restore and a Save that changes nothing
(issues #1653 and #1655).

Restore (#1653): a version stored with a device node that carries no `type` and a
device name since changed in inventory is restored from History. The editor must
put on screen the canvas a reload would show, without a reload: the node renders
as a device (its accessible name is `Device <name>`, which only a node typed
`deviceNode` gets) under the device's current inventory name. The effect is read
back through the API: Restore appended one version carrying `restored_from_id`
(TOPO-TVER-3) and the stored canvas is the restored one.

No-change Save (#1655): after one Save, a click that only selects a node and a
second Save append no version (the canvas sent carries no React Flow view state,
so cabling's `update_topology` finds it unchanged, TOPO-TVER-1), and the stored
canvas holds no view field. Each Save is anchored on its own PUT response, then
the version list is read back through the API.

Save after an inventory rename (#1658): the second Save sends the device's new
name, which cabling's save projection does not count as a change, so it appends
no version and the stored canvas carries the new name.

An inventory batch that never answers (#1659): every inventory batch call is
held with `page.route` and never answered. The editor aborts it at its own bound
(`HYDRATION_TIMEOUT_MS`, 15 s) and goes on with the stored data, so the first
load clears "Loading canvas..." and a Restore puts the restored canvas on screen
and frees the next Restore dialog, each once the bound has passed. The test waits
out the real bound twice (about 30 s): Playwright's `page.clock` is used nowhere
in this suite, and faking every timer of the page would also move the timers of
React, React Flow, and TanStack Query that the rest of the flow depends on.

A Restore whose answer is lost (#1813, TOPO-UI-11): the restore POST is intercepted
with `page.route`; the handler either lets cabling take it (`route.fetch()`) and then
drops the answer (`route.abort()`), or drops the request before cabling sees it. The
editor reads the topology and the version again: when the restore was stored, the
restored canvas goes on screen with `Restored v1` and the next Save, anchored on its
own PUT, names the revision the API reads back (TOPO-UI-37); when it was not, the
toast says the restore was not stored when the topology was read again and may
still be applied, the canvas stays, and the API shows no new version.

The tests create what they need through the API (`tests/e2e/editor_lab.py`: two
fresh palette devices, no cables) and tear it down with the teardown contract's
checked helpers: the topology through `Cleanup`, then the lab.
"""

import re
import time

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_checks import wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi, device_node

pytestmark = [pytest.mark.timeout(120)]

WAIT_MS = 15_000
# The editor's own limit on the inventory batch (HYDRATION_TIMEOUT_MS in
# frontend/src/api/inventory.ts), and a wait that outlasts it.
HYDRATION_TIMEOUT_MS = 15_000
PAST_THE_BOUND_MS = HYDRATION_TIMEOUT_MS + WAIT_MS
BATCH_ROUTE = re.compile(r".*/api/inventory/devices/batch$")
NODE_VIEW_FIELDS = {"selected", "dragging", "resizing", "measured", "width", "height"}


@pytest.fixture
def device_pair(pw_page):
    """Sign in, then two fresh palette devices with three ports each, torn down
    after the test."""
    pw_login(pw_page)
    lab = Lab(StackApi(pw_token(pw_page)), "restore")
    try:
        yield lab.build(cables=0)
    finally:
        lab.teardown()


def _versions(api: StackApi, topology_id: str) -> list[dict]:
    body = api.call("GET", f"/cabling/topologies/{topology_id}/versions?limit=200").json()
    return body["items"]


def _save_through_api(api: StackApi, topology_id: str, canvas: dict) -> dict:
    """Read the topology, then save `canvas` naming the revision read (TOPO-EDIT-7)."""
    revision = api.call("GET", f"/cabling/topologies/{topology_id}").json()["revision"]
    return api.call(
        "PUT",
        f"/cabling/topologies/{topology_id}",
        json={"canvas_data": canvas, "expected_revision": revision},
    ).json()


def _save(page, topology_id: str) -> None:
    """Press Save and wait for its own PUT to answer 200."""
    with page.expect_response(
        lambda r: (
            r.request.method == "PUT" and r.url.endswith(f"/api/cabling/topologies/{topology_id}")
        ),
        timeout=WAIT_MS,
    ) as saved:
        page.get_by_role("button", name="Save", exact=True).click()
    assert saved.value.status == 200, saved.value.status


def test_restore_shows_the_canvas_a_reload_shows_without_a_reload(pw_page, device_pair):
    api = device_pair.api
    a, b = device_pair.a, device_pair.b
    # Version 1: node A as an older save or an import left it, with no `type` and
    # the device name it had then.
    untyped_a = {
        "id": "n-a",
        "position": {"x": 0, "y": 0},
        "data": {"device": {"id": a.id, "name": "stale-name"}, "label": "stale-name"},
    }
    version_1 = {"nodes": [untyped_a, device_node("n-b", b, 400, 0)], "edges": []}
    # Version 2 drops B, so B coming back shows the restored canvas is on screen.
    version_2 = {"nodes": [device_node("n-a", a, 0, 200)], "edges": []}

    cleanup = Cleanup(api)
    try:
        topology_id = cleanup.topology(
            f"e2e-pw-restore-{int(time.time() * 1000)}", canvas=version_1
        )
        _save_through_api(api, topology_id, version_2)
        versions = _versions(api, topology_id)
        assert [v["version_number"] for v in versions] == [2, 1], versions
        v1_id = versions[1]["id"]
        new_name = f"{a.name}-renamed"
        api.call("PUT", f"/inventory/devices/{a.id}", json={"name": new_name})

        pw_page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
        wait_canvas_ready(pw_page)
        expect(pw_page.get_by_role("group", name=f"Device {new_name}", exact=True)).to_be_visible(
            timeout=WAIT_MS
        )
        device_b = pw_page.get_by_role("group", name=f"Device {b.name}", exact=True)
        expect(device_b).to_have_count(0)

        pw_page.get_by_role("button", name="History", exact=True).click()
        panel = pw_page.get_by_role("complementary", name="Version history panel")
        row = panel.locator("div.px-4.py-3").filter(
            has=pw_page.get_by_role("checkbox", name="Select version 1", exact=True)
        )
        row.get_by_role("button", name="Restore", exact=True).click()
        dialog = pw_page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name("Restore version v1", timeout=WAIT_MS)
        dialog.get_by_role("button", name="Restore", exact=True).click()
        expect(pw_page.get_by_text("Restored v1", exact=True)).to_be_visible(timeout=WAIT_MS)

        # On screen, without a reload: version 1's canvas (B is back), with node A
        # a device node under its current inventory name, where version 1 stored
        # no type and the old name.
        expect(device_b).to_be_visible(timeout=WAIT_MS)
        expect(pw_page.get_by_role("group", name=f"Device {new_name}", exact=True)).to_be_visible(
            timeout=WAIT_MS
        )
        expect(pw_page.get_by_text("stale-name", exact=True)).to_have_count(0)

        # Effect: Restore appended one version from v1, and the stored canvas is v1's.
        after = _versions(api, topology_id)
        assert [v["version_number"] for v in after] == [3, 2, 1], after
        assert after[0]["restored_from_id"] == v1_id, after[0]
        stored = api.call("GET", f"/cabling/topologies/{topology_id}").json()["canvas_data"]
        stored_a = next(n for n in stored["nodes"] if n["id"] == "n-a")
        assert "type" not in stored_a, stored_a
        assert stored_a["position"] == {"x": 0, "y": 0}, stored_a
    finally:
        cleanup.close()


def test_a_blocked_restore_names_the_reservation_by_its_purpose_and_owner(pw_page, device_pair):
    """Issue #2153 (TOPO-VER-5): the dialog lists the reservation that references the
    topology by its purpose and owner, with its short id after them for the admin."""
    api = device_pair.api
    canvas = {"nodes": [device_node("n-a", device_pair.a, 0, 0)], "edges": []}
    cleanup = Cleanup(api)
    try:
        stamp = int(time.time() * 1000)
        topology_id = cleanup.topology(f"e2e-pw-blocked-{stamp}", canvas=canvas)
        purpose = f"e2e blocked restore {stamp}"
        reservation_id = cleanup.reservation([device_pair.a.id], topology_id, purpose)
        booked = api.call("GET", f"/reservations/{reservation_id}").json()

        pw_page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
        wait_canvas_ready(pw_page)
        pw_page.get_by_role("button", name="History", exact=True).click()
        panel = pw_page.get_by_role("complementary", name="Version history panel")
        panel.get_by_role("button", name="Restore", exact=True).first.click()
        dialog = pw_page.locator("dialog[open]")
        dialog.get_by_role("button", name="Restore", exact=True).click()
        # Each name sits in a pair of isolate characters (lib/operatorText.ts).
        named = f"\u2068{purpose}\u2069 (\u2068{booked['owner_name']}\u2069) {reservation_id[:8]}"
        expect(dialog.get_by_role("listitem")).to_have_text(
            re.compile(f"^{re.escape(named)}, (PENDING|PENDING_PROVISION|ACTIVE)$"),
            timeout=WAIT_MS,
        )
        expect(dialog).not_to_contain_text(reservation_id)
    finally:
        cleanup.close()


def test_a_save_that_only_follows_a_selection_appends_no_version(pw_page, device_pair):
    api = device_pair.api
    a, b = device_pair.a, device_pair.b
    canvas = {"nodes": [device_node("n-a", a, 0, 0), device_node("n-b", b, 400, 0)], "edges": []}

    cleanup = Cleanup(api)
    try:
        topology_id = cleanup.topology(f"e2e-pw-noop-save-{int(time.time() * 1000)}", canvas=canvas)
        pw_page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
        wait_canvas_ready(pw_page)
        node_a = pw_page.get_by_role("group", name=f"Device {a.name}", exact=True)
        expect(node_a).to_be_visible(timeout=WAIT_MS)

        # The first Save stores the canvas as the editor holds it (the load
        # refreshed each device from inventory), whatever that changes.
        _save(pw_page, topology_id)
        baseline = [v["version_number"] for v in _versions(api, topology_id)]

        # Select a node, then Save again: nothing Save keeps has changed.
        node_a.click()
        expect(pw_page.locator("#connect-selected-note")).to_have_text(
            "Ctrl-click (Cmd-click on a Mac) a second device to connect them", timeout=WAIT_MS
        )
        _save(pw_page, topology_id)

        assert [v["version_number"] for v in _versions(api, topology_id)] == baseline
        stored = api.call("GET", f"/cabling/topologies/{topology_id}").json()["canvas_data"]
        for node in stored["nodes"]:
            leaked = sorted(NODE_VIEW_FIELDS & set(node))
            assert not leaked, (node["id"], leaked)
    finally:
        cleanup.close()


def test_a_save_after_a_device_rename_in_inventory_appends_no_version(pw_page, device_pair):
    """Issue #1658: Save, rename device A in inventory, open the topology again, and
    Save without touching the canvas. The second Save sends A's new name (the load
    refreshed it), which cabling's save projection does not count as a change: no
    version is appended (TOPO-TVER-1), and the new name is stored (TOPO-STRIP-4)."""
    api = device_pair.api
    a, b = device_pair.a, device_pair.b
    canvas = {"nodes": [device_node("n-a", a, 0, 0), device_node("n-b", b, 400, 0)], "edges": []}

    cleanup = Cleanup(api)
    try:
        topology_id = cleanup.topology(
            f"e2e-pw-rename-save-{int(time.time() * 1000)}", canvas=canvas
        )
        pw_page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
        wait_canvas_ready(pw_page)
        expect(pw_page.get_by_role("group", name=f"Device {a.name}", exact=True)).to_be_visible(
            timeout=WAIT_MS
        )
        _save(pw_page, topology_id)
        baseline = [v["version_number"] for v in _versions(api, topology_id)]

        new_name = f"{a.name}-renamed"
        api.call("PUT", f"/inventory/devices/{a.id}", json={"name": new_name})
        pw_page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
        wait_canvas_ready(pw_page)
        expect(pw_page.get_by_role("group", name=f"Device {new_name}", exact=True)).to_be_visible(
            timeout=WAIT_MS
        )
        _save(pw_page, topology_id)

        assert [v["version_number"] for v in _versions(api, topology_id)] == baseline
        stored = api.call("GET", f"/cabling/topologies/{topology_id}").json()["canvas_data"]
        stored_a = next(n for n in stored["nodes"] if n["id"] == "n-a")
        assert stored_a["data"]["device"]["name"] == new_name, stored_a
        assert stored_a["data"]["label"] == new_name, stored_a
    finally:
        cleanup.close()


def _stored_node(node_id: str, device, name: str, x: int, y: int) -> dict:
    """A device node stored with a name inventory does not know: on screen it
    shows that the stored data was kept, as no inventory answer arrived."""
    return {
        "id": node_id,
        "type": "deviceNode",
        "position": {"x": x, "y": y},
        "data": {"device": {"id": device.id, "name": name}, "label": name},
    }


def test_a_batch_that_never_answers_holds_the_load_and_a_restore_only_until_the_bound(
    pw_page, device_pair
):
    api = device_pair.api
    a, b = device_pair.a, device_pair.b
    run = int(time.time() * 1000)
    name_a, name_b = f"stored-a-{run}", f"stored-b-{run}"
    version_1 = {
        "nodes": [_stored_node("n-a", a, name_a, 0, 0), _stored_node("n-b", b, name_b, 400, 0)],
        "edges": [],
    }
    # Version 2 drops B, so B coming back shows the restored canvas is on screen.
    version_2 = {"nodes": [_stored_node("n-a", a, name_a, 0, 200)], "edges": []}

    cleanup = Cleanup(api)
    held: list = []
    try:
        topology_id = cleanup.topology(f"e2e-pw-hung-batch-{run}", canvas=version_1)
        _save_through_api(api, topology_id, version_2)
        versions = _versions(api, topology_id)
        assert [v["version_number"] for v in versions] == [2, 1], versions

        # Every inventory batch call is held and never answered.
        # A lambda, not `held.append`: Playwright sets an attribute on the
        # handler it is given, which a built-in method cannot take.
        pw_page.route(BATCH_ROUTE, lambda route: held.append(route))
        with pw_page.expect_request(BATCH_ROUTE, timeout=WAIT_MS):
            pw_page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
        history = pw_page.get_by_role("button", name="History", exact=True)
        expect(pw_page.get_by_role("status").filter(has_text="Loading canvas...")).to_be_visible(
            timeout=WAIT_MS
        )
        expect(history).to_be_disabled()

        # Past the bound the load goes on with the stored canvas.
        wait_canvas_ready(pw_page, timeout=PAST_THE_BOUND_MS)
        expect(pw_page.get_by_role("button", name="Save", exact=True)).to_be_enabled()
        expect(pw_page.get_by_role("group", name=f"Device {name_a}", exact=True)).to_be_visible(
            timeout=WAIT_MS
        )
        device_b = pw_page.get_by_role("group", name=f"Device {name_b}", exact=True)
        expect(device_b).to_have_count(0)

        history.click()
        panel = pw_page.get_by_role("complementary", name="Version history panel")
        row = panel.locator("div.px-4.py-3").filter(
            has=pw_page.get_by_role("checkbox", name="Select version 1", exact=True)
        )
        row.get_by_role("button", name="Restore", exact=True).click()
        dialog = pw_page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name("Restore version v1", timeout=WAIT_MS)
        with pw_page.expect_request(BATCH_ROUTE, timeout=WAIT_MS):
            dialog.get_by_role("button", name="Restore", exact=True).click()
        expect(dialog.get_by_role("button", name="Restoring...", exact=True)).to_be_disabled()

        # Past the bound the restored canvas is on screen with its stored data.
        expect(pw_page.get_by_text("Restored v1", exact=True)).to_be_visible(
            timeout=PAST_THE_BOUND_MS
        )
        expect(device_b).to_be_visible(timeout=WAIT_MS)
        expect(pw_page.locator("dialog[open]")).to_have_count(0)

        # Nothing is left stuck: the next dialog offers Restore.
        row.get_by_role("button", name="Restore", exact=True).click()
        expect(dialog).to_have_accessible_name("Restore version v1", timeout=WAIT_MS)
        expect(dialog.get_by_role("button", name="Restore", exact=True)).to_be_enabled()
        dialog.get_by_role("button", name="Cancel", exact=True).click()
        expect(pw_page.locator("dialog[open]")).to_have_count(0)

        assert len(held) >= 2, len(held)
        after = _versions(api, topology_id)
        assert [v["version_number"] for v in after] == [3, 2, 1], after
    finally:
        try:
            pw_page.unroute(BATCH_ROUTE)
        except PlaywrightError:
            # The page is already gone; cleanup goes on.
            pass
        while held:
            try:
                held.pop().abort()
            except PlaywrightError:
                # The page already aborted the request, or is gone.
                pass
        cleanup.close()


RESTORE_ROUTE = re.compile(r".*/api/cabling/topologies/[^/]+/versions/[^/]+/restore$")


def _two_versions(api: StackApi, cleanup: Cleanup, a, b, run: int) -> tuple[str, str]:
    """A topology whose v1 holds A and B and whose v2 holds A alone; (id, v1 id)."""
    version_1 = {"nodes": [device_node("n-a", a, 0, 0), device_node("n-b", b, 400, 0)], "edges": []}
    version_2 = {"nodes": [device_node("n-a", a, 0, 200)], "edges": []}
    topology_id = cleanup.topology(f"e2e-pw-lost-restore-{run}", canvas=version_1)
    _save_through_api(api, topology_id, version_2)
    versions = _versions(api, topology_id)
    assert [v["version_number"] for v in versions] == [2, 1], versions
    return topology_id, versions[1]["id"]


def _confirm_restore_of_v1(page) -> None:
    page.get_by_role("button", name="History", exact=True).click()
    panel = page.get_by_role("complementary", name="Version history panel")
    row = panel.locator("div.px-4.py-3").filter(
        has=page.get_by_role("checkbox", name="Select version 1", exact=True)
    )
    row.get_by_role("button", name="Restore", exact=True).click()
    dialog = page.locator("dialog[open]")
    expect(dialog).to_have_accessible_name("Restore version v1", timeout=WAIT_MS)
    with page.expect_request(RESTORE_ROUTE, timeout=WAIT_MS):
        dialog.get_by_role("button", name="Restore", exact=True).click()


def test_a_restore_stored_behind_a_lost_answer_goes_on_screen_and_the_next_save_names_it(
    pw_page, device_pair
):
    api = device_pair.api
    a, b = device_pair.a, device_pair.b
    cleanup = Cleanup(api)
    fetched: list[int] = []

    def store_then_drop(route):
        # cabling takes the restore; the page never gets the answer.
        fetched.append(route.fetch().status)
        route.abort()

    try:
        topology_id, v1_id = _two_versions(api, cleanup, a, b, int(time.time() * 1000))
        pw_page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
        wait_canvas_ready(pw_page)
        device_b = pw_page.get_by_role("group", name=f"Device {b.name}", exact=True)
        expect(device_b).to_have_count(0)

        pw_page.route(RESTORE_ROUTE, store_then_drop)
        _confirm_restore_of_v1(pw_page)

        expect(pw_page.get_by_text("Restored v1", exact=True)).to_be_visible(timeout=WAIT_MS)
        expect(device_b).to_be_visible(timeout=WAIT_MS)
        expect(pw_page.locator("dialog[open]")).to_have_count(0)
        assert fetched == [200], fetched

        after = _versions(api, topology_id)
        assert [v["version_number"] for v in after] == [3, 2, 1], after
        assert after[0]["restored_from_id"] == v1_id, after[0]
        stored = api.call("GET", f"/cabling/topologies/{topology_id}").json()

        # The next Save names the revision the restore stored, so cabling takes it.
        with pw_page.expect_response(
            lambda r: (
                r.request.method == "PUT"
                and r.url.endswith(f"/api/cabling/topologies/{topology_id}")
            ),
            timeout=WAIT_MS,
        ) as saved:
            pw_page.get_by_role("button", name="Save", exact=True).click()
        assert saved.value.status == 200, saved.value.text()
        assert saved.value.request.post_data_json["expected_revision"] == stored["revision"]
    finally:
        try:
            pw_page.unroute(RESTORE_ROUTE)
        except PlaywrightError:
            pass
        cleanup.close()


def test_a_restore_lost_before_cabling_says_it_was_not_stored_when_read_again_and_keeps_the_canvas(
    pw_page, device_pair
):
    api = device_pair.api
    a, b = device_pair.a, device_pair.b
    cleanup = Cleanup(api)
    try:
        topology_id, _ = _two_versions(api, cleanup, a, b, int(time.time() * 1000))
        before = api.call("GET", f"/cabling/topologies/{topology_id}").json()
        pw_page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
        wait_canvas_ready(pw_page)
        device_b = pw_page.get_by_role("group", name=f"Device {b.name}", exact=True)

        # The request never reaches cabling.
        pw_page.route(RESTORE_ROUTE, lambda route: route.abort())
        _confirm_restore_of_v1(pw_page)

        expect(
            pw_page.get_by_text(
                "Restore of v1 was not stored when the topology was read again, and it may "
                "still be applied. The canvas on screen was not changed; if the restore is "
                "applied, Save will say the topology changed instead of replacing it. Open "
                "History again to check the version list before restoring v1 again.",
                exact=True,
            )
        ).to_be_visible(timeout=WAIT_MS)
        expect(device_b).to_have_count(0)
        expect(pw_page.get_by_role("group", name=f"Device {a.name}", exact=True)).to_be_visible()

        assert [v["version_number"] for v in _versions(api, topology_id)] == [2, 1]
        after = api.call("GET", f"/cabling/topologies/{topology_id}").json()
        assert (after["revision"], after["canvas_data"]) == (
            before["revision"],
            before["canvas_data"],
        )
    finally:
        try:
            pw_page.unroute(RESTORE_ROUTE)
        except PlaywrightError:
            pass
        cleanup.close()
