"""Playwright e2e: a plain topology Save that changes nothing appends no version
(issue #1655).

No-change Save (#1655): after one Save, a click that only selects a node and a
second Save append no version (the canvas sent carries no React Flow view state,
so cabling's `update_topology` finds it unchanged, TOPO-TVER-1), and the stored
canvas holds no view field. Each Save is anchored on its own PUT response, then
the version list is read back through the API.

The test creates what it needs through the API (`tests/e2e/editor_lab.py`: two
fresh palette devices, no cables) and tears it down with the teardown contract's
checked helpers: the topology through `Cleanup`, then the lab.
"""

import time

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_checks import wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi, device_node

pytestmark = [pytest.mark.timeout(120)]

WAIT_MS = 15_000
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
            "Select one more device to connect", timeout=WAIT_MS
        )
        _save(pw_page, topology_id)

        assert [v["version_number"] for v in _versions(api, topology_id)] == baseline
        stored = api.call("GET", f"/cabling/topologies/{topology_id}").json()["canvas_data"]
        for node in stored["nodes"]:
            leaked = sorted(NODE_VIEW_FIELDS & set(node))
            assert not leaked, (node["id"], leaked)
    finally:
        cleanup.close()
