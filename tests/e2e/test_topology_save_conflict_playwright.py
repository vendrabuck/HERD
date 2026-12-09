"""Playwright e2e: a Save from a tab whose canvas is older than the stored one (issue #1813).

Two tabs of one signed-in browser open the same topology (created through the API
with no canvas). Tab B adds a network element from the equipment browser's "Add to
canvas" button (a device-free item, so the test needs no seeded inventory) and
saves. Tab A, still showing the canvas it loaded, adds its own element and presses
Save: cabling refuses the PUT with 409 `topology_changed` (TOPO-EDIT-7), and the
editor opens the `Topology changed` dialog instead of replacing tab B's canvas
(TOPO-UI-37). Then:

- Reload puts the stored canvas (tab B's element) on screen in tab A and drops tab
  A's element; the API read-back shows the stored canvas is still tab B's alone, and
  a Save from tab A after Reload is taken (it names the revision Reload read);
- Overwrite saves tab A's canvas over tab B's; the API read-back shows tab A's
  element alone.

Each step is anchored on its own PUT response, and the effect is read back through
the API. The dialog's wording is hand-mirrored from
`frontend/src/lib/topologySaveConflict.ts`. The topology is created and removed
through `tests/e2e/editor_lab.py`'s `Cleanup` (the checked delete of the teardown
contract), with a token read once after sign-in, so the cleanup works after the
pages have closed.
"""

import time

from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_checks import wait_canvas_ready
from .editor_lab import Cleanup, StackApi

WAIT_MS = 15_000
ELEMENT_LABEL = "VLAN segment"
CHANGED_TITLE = "Topology changed"


def _signed_in_cleanup(page) -> Cleanup:
    pw_login(page)
    token = pw_token(page)
    assert token, "no access token in localStorage after the sign-in"
    return Cleanup(StackApi(token))


def _open(page, topology_id: str):
    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
    wait_canvas_ready(page)
    return page.locator(".react-flow__node")


def _add_element(page, nodes, count: int) -> None:
    page.get_by_role("button", name=f"Add to canvas: {ELEMENT_LABEL}", exact=True).click()
    expect(nodes).to_have_count(count, timeout=WAIT_MS)


def _node_ids(nodes) -> list[str]:
    return sorted(nodes.nth(i).get_attribute("data-id") for i in range(nodes.count()))


def _click_save(page, topology_id: str):
    """Press the toolbar's Save and return its own PUT response."""
    with page.expect_response(
        lambda r: (
            r.request.method == "PUT" and r.url.endswith(f"/api/cabling/topologies/{topology_id}")
        ),
        timeout=WAIT_MS,
    ) as put:
        page.get_by_role("button", name="Save", exact=True).click()
    return put.value


def _stored(api: StackApi, topology_id: str) -> dict:
    return api.call("GET", f"/cabling/topologies/{topology_id}").json()


def _stored_node_ids(api: StackApi, topology_id: str) -> list[str]:
    return sorted(
        n["id"] for n in (_stored(api, topology_id)["canvas_data"] or {"nodes": []})["nodes"]
    )


def _stale_save_refused(pw_page, cleanup: Cleanup, topology_id: str):
    """Open both tabs, save from B, then save from A; answer (tab B, A's nodes, B's ids)."""
    tab_b = pw_page.context.new_page()
    nodes_a = _open(pw_page, topology_id)
    nodes_b = _open(tab_b, topology_id)

    _add_element(tab_b, nodes_b, 1)
    saved_b = _click_save(tab_b, topology_id)
    assert saved_b.status == 200, saved_b.text()
    b_ids = _node_ids(nodes_b)
    assert _stored_node_ids(cleanup.api, topology_id) == b_ids

    _add_element(pw_page, nodes_a, 1)
    refused = _click_save(pw_page, topology_id)
    assert refused.status == 409, refused.text()
    detail = refused.json()["detail"]
    assert detail["error"] == "topology_changed", detail
    assert detail["current_revision"] == _stored(cleanup.api, topology_id)["revision"], detail
    dialog = pw_page.locator("dialog[open]")
    expect(dialog).to_have_accessible_name(CHANGED_TITLE, timeout=WAIT_MS)
    # Nothing of tab A's was stored.
    assert _stored_node_ids(cleanup.api, topology_id) == b_ids
    return tab_b, nodes_a, b_ids, dialog


def test_a_stale_save_is_refused_and_reload_shows_the_stored_canvas(pw_page):
    cleanup = _signed_in_cleanup(pw_page)
    tab_b = None
    try:
        topology_id = cleanup.topology(f"e2e-pw-stale-reload-{int(time.time() * 1000)}")
        tab_b, nodes_a, b_ids, dialog = _stale_save_refused(pw_page, cleanup, topology_id)
        revision_after_b = _stored(cleanup.api, topology_id)["revision"]

        with pw_page.expect_response(
            lambda r: (
                r.request.method == "GET"
                and r.url.endswith(f"/api/cabling/topologies/{topology_id}")
            ),
            timeout=WAIT_MS,
        ):
            dialog.get_by_role("button", name="Reload", exact=True).click()
        expect(pw_page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)
        expect(nodes_a).to_have_count(1, timeout=WAIT_MS)
        assert _node_ids(nodes_a) == b_ids
        assert _stored_node_ids(cleanup.api, topology_id) == b_ids

        # A Save after Reload names the revision Reload read, so cabling takes it.
        _add_element(pw_page, nodes_a, 2)
        saved = _click_save(pw_page, topology_id)
        assert saved.status == 200, saved.text()
        assert saved.request.post_data_json["expected_revision"] == revision_after_b
        assert _stored_node_ids(cleanup.api, topology_id) == _node_ids(nodes_a)
    finally:
        if tab_b is not None:
            tab_b.close()
        cleanup.close()


def test_a_stale_save_is_refused_and_overwrite_stores_this_canvas(pw_page):
    cleanup = _signed_in_cleanup(pw_page)
    tab_b = None
    try:
        topology_id = cleanup.topology(f"e2e-pw-stale-overwrite-{int(time.time() * 1000)}")
        tab_b, nodes_a, b_ids, dialog = _stale_save_refused(pw_page, cleanup, topology_id)
        a_ids = _node_ids(nodes_a)
        assert a_ids != b_ids
        revision_after_b = _stored(cleanup.api, topology_id)["revision"]

        with pw_page.expect_response(
            lambda r: (
                r.request.method == "PUT"
                and r.url.endswith(f"/api/cabling/topologies/{topology_id}")
            ),
            timeout=WAIT_MS,
        ) as put:
            dialog.get_by_role("button", name="Overwrite", exact=True).click()
        assert put.value.status == 200, put.value.text()
        assert put.value.request.post_data_json["expected_revision"] == revision_after_b
        expect(pw_page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)
        assert _stored_node_ids(cleanup.api, topology_id) == a_ids
    finally:
        if tab_b is not None:
            tab_b.close()
        cleanup.close()
