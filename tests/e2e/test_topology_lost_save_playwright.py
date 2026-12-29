"""Playwright e2e: a Save whose answer is lost, and a Save refused by the edit lock
(issues #1865 and #2344; TOPO-UI-42, TOPO-EDIT-4).

A Save whose answer is lost: the PUT is intercepted with `page.route`, which either lets
cabling take it (`route.fetch()`) and then drops the answer (`route.abort()`), or drops the
request before cabling sees it. The editor reads the topology again and says what it found:

- stored: `Topology saved`, and the stored canvas is exactly the one the browser sent, read
  back through the API, which is the equality the editor judges by, here for a canvas the
  real editor built (two hydrated devices, a cabled line, a network element, a fractional
  position). The next Save names the stored revision and is taken;
- not stored: the message says so and stays, the stored topology is as it was, and the next
  Save stores the canvas and takes the message down;
- the topology cannot be read again either: the message says it may have been saved, and
  the next Save, naming the revision on screen, meets the `Topology changed` dialog;
- judged after the person went Back to the list, unread: the message names the topology and
  no screen, and the topology opened from the list is the stored one, not the one the
  editor had loaded.

The edit lock: a person who is not an admin changes their own topology while an admin's
reservation holds it. The Save's message is the server's sentence and the reservation it
names, and nothing is stored.

Each Save is anchored on its own request, and a lost one on the interception having run. The
messages are hand-mirrored from `frontend/src/lib/topologySaveConflict.ts`. The tests create
what they need through the API (`editor_lab.py`) and take it down with its checked helpers.
"""

from __future__ import annotations

import re
import uuid

import httpx
import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_checks import wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi, device_node, line

pytestmark = pytest.mark.timeout(180)

WAIT_MS = 30_000
ELEMENT_LABEL = "VLAN segment"
SAVE_AGAIN = (
    "You can save again: if the topology changed in the meantime, Save says so instead of "
    "replacing it."
)
NOT_STORED_TEXT = (
    "The topology was read again and did not hold this save. The save may be stored after that "
    "read, or may have been stored before it and then replaced. "
    f"It changed nothing on this screen. {SAVE_AGAIN}"
)
UNREAD_TEXT = (
    "No usable answer came back, so the topology may have been saved, and it could not be "
    f"read again. The save changed nothing on this screen. {SAVE_AGAIN}"
)


@pytest.fixture
def lab(pw_page):
    """Sign in, then two fresh palette devices with one cable, torn down after the test."""
    pw_login(pw_page)
    token = pw_token(pw_page)
    assert token, "no access token in localStorage after the sign-in"
    lab = Lab(StackApi(token), "lostsave")
    try:
        yield lab.build(cables=1)
    finally:
        lab.teardown()


@pytest.fixture
def cleanup(lab):
    """Reservations and topologies, removed before the lab's devices are."""
    cleanup = Cleanup(lab.api)
    try:
        yield cleanup
    finally:
        cleanup.close()


def _route_of(topology_id: str) -> re.Pattern[str]:
    return re.compile(rf".*/api/cabling/topologies/{topology_id}$")


def _open_with_an_edit(page, topology_id: str) -> None:
    """The editor on the topology, with a network element added and not saved."""
    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
    wait_canvas_ready(page)
    _add_an_element(page)


def _add_an_element(page) -> None:
    nodes = page.locator(".react-flow__node")
    before = nodes.count()
    page.get_by_role("button", name=f"Add to canvas: {ELEMENT_LABEL}", exact=True).click()
    expect(nodes).to_have_count(before + 1, timeout=WAIT_MS)


def _press_save(page, topology_id: str):
    """Press Save and return the PUT it sent."""
    with page.expect_request(
        lambda r: r.method == "PUT" and _route_of(topology_id).match(r.url), timeout=WAIT_MS
    ) as put:
        page.get_by_role("button", name="Save", exact=True).click()
    return put.value


def _save_answered(page, topology_id: str):
    """Press Save and return the answer of its own PUT."""
    with page.expect_response(
        lambda r: r.request.method == "PUT" and _route_of(topology_id).match(r.url),
        timeout=WAIT_MS,
    ) as saved:
        page.get_by_role("button", name="Save", exact=True).click()
    return saved.value


def _stored(api: StackApi, topology_id: str) -> dict:
    return api.call("GET", f"/cabling/topologies/{topology_id}").json()


def _drop(page, topology_id: str, *, stores: bool, reads: bool = True) -> list[int]:
    """Lose the answer of every Save of the topology, and of every read when `reads` is
    false. The list holds the status cabling gave each Save it was let to take."""
    taken: list[int] = []

    def handle(route):
        if route.request.method == "PUT":
            if stores:
                taken.append(route.fetch().status)
            route.abort()
        elif route.request.method == "GET" and not reads:
            route.abort()
        else:
            route.continue_()

    page.route(_route_of(topology_id), handle)
    return taken


def _answer_again(page, topology_id: str) -> None:
    try:
        page.unroute(_route_of(topology_id))
    except PlaywrightError:
        pass


def test_a_save_stored_behind_a_lost_answer_reads_as_saved_and_the_next_save_is_taken(
    pw_page, lab, cleanup
):
    page = pw_page
    a, b = lab.a, lab.b
    drawn = line("e-1", ("n-a", a.ports[0], "right"), ("n-b", b.ports[0], "left"), "L2")
    topology_id = cleanup.topology(
        lab.name("topo"),
        {
            "nodes": [
                device_node("n-a", a, 0, 0),
                {**device_node("n-b", b, 0, 0), "position": {"x": 400 / 3, "y": 0.1}},
            ],
            "edges": [drawn],
        },
    )
    before = _stored(lab.api, topology_id)
    _open_with_an_edit(page, topology_id)
    taken = _drop(page, topology_id, stores=True)
    sent = _press_save(page, topology_id).post_data_json

    expect(page.get_by_text("Topology saved", exact=True)).to_be_visible(timeout=WAIT_MS)
    assert taken == [200], taken
    expect(page.locator("dialog[open]")).to_have_count(0)
    stored = _stored(lab.api, topology_id)
    assert len(sent["canvas_data"]["nodes"]) == 3, sent
    assert stored["canvas_data"] == sent["canvas_data"]
    assert stored["revision"] == before["revision"] + 1

    _answer_again(page, topology_id)
    saved = _save_answered(page, topology_id)
    assert saved.status == 200, saved.text()
    assert saved.request.post_data_json["expected_revision"] == stored["revision"]


def test_a_save_lost_before_cabling_says_it_was_not_stored_and_the_next_save_stores_it(
    pw_page, lab, cleanup
):
    page = pw_page
    topology_id = cleanup.topology(
        lab.name("topo"), {"nodes": [device_node("n-a", lab.a, 0, 0)], "edges": []}
    )
    before = _stored(lab.api, topology_id)
    _open_with_an_edit(page, topology_id)
    _drop(page, topology_id, stores=False)
    _press_save(page, topology_id)

    message = page.get_by_text(NOT_STORED_TEXT, exact=True)
    expect(message).to_be_visible(timeout=WAIT_MS)
    expect(page.get_by_text("Topology saved", exact=True)).to_have_count(0)
    after = _stored(lab.api, topology_id)
    assert (after["revision"], after["canvas_data"]) == (before["revision"], before["canvas_data"])

    _answer_again(page, topology_id)
    saved = _save_answered(page, topology_id)
    assert saved.status == 200, saved.text()
    assert len(_stored(lab.api, topology_id)["canvas_data"]["nodes"]) == 2
    expect(page.get_by_text("Topology saved", exact=True)).to_be_visible(timeout=WAIT_MS)
    expect(message).to_have_count(0, timeout=WAIT_MS)


def test_a_save_that_cannot_be_read_again_may_have_been_saved_and_the_next_save_asks(
    pw_page, lab, cleanup
):
    page = pw_page
    topology_id = cleanup.topology(
        lab.name("topo"), {"nodes": [device_node("n-a", lab.a, 0, 0)], "edges": []}
    )
    before = _stored(lab.api, topology_id)
    _open_with_an_edit(page, topology_id)
    taken = _drop(page, topology_id, stores=True, reads=False)
    _press_save(page, topology_id)

    expect(page.get_by_text(UNREAD_TEXT, exact=True)).to_be_visible(timeout=WAIT_MS)
    assert taken == [200], taken
    assert _stored(lab.api, topology_id)["revision"] == before["revision"] + 1

    _answer_again(page, topology_id)
    refused = _save_answered(page, topology_id)
    assert refused.status == 409, refused.text()
    assert refused.request.post_data_json["expected_revision"] == before["revision"]
    expect(page.get_by_role("dialog", name="Topology changed", exact=True)).to_be_visible(
        timeout=WAIT_MS
    )


def test_a_save_judged_after_the_person_left_names_the_topology_which_opens_as_it_is_stored(
    pw_page, lab, cleanup
):
    page = pw_page
    name = lab.name("topo")
    topology_id = cleanup.topology(name, {"nodes": [device_node("n-a", lab.a, 0, 0)], "edges": []})
    page.goto(f"{HOST_BASE_URL}/topology")
    page.get_by_role("link", name=name).first.click()
    wait_canvas_ready(page)
    _add_an_element(page)
    out = []

    def hold(route):
        if route.request.method == "PUT":
            out.append(route)
        else:
            route.abort()

    page.route(_route_of(topology_id), hold)
    _press_save(page, topology_id)
    page.go_back()
    page.get_by_role("button", name="Leave", exact=True).click()
    expect(page.get_by_role("button", name="New Topology", exact=True)).to_be_visible(
        timeout=WAIT_MS
    )
    (put,) = out
    assert put.fetch().status == 200
    put.abort()

    message = page.get_by_text(
        f"No usable answer came back to your save of \u2068{name}\u2069, so it is not known to be "
        "stored. Open the topology to see whether it holds your changes.",
        exact=True,
    )
    expect(message).to_be_visible(timeout=WAIT_MS)
    _answer_again(page, topology_id)
    page.get_by_role("link", name=name).first.click()
    wait_canvas_ready(page)
    expect(page.locator(".react-flow__node")).to_have_count(2, timeout=WAIT_MS)
    assert len(_stored(lab.api, topology_id)["canvas_data"]["nodes"]) == 2


def _register_user() -> tuple[str, str]:
    """A fresh role="user" account: its email and password."""
    name = f"e2e-lostsave-{uuid.uuid4().hex[:8]}"
    account = {"email": f"{name}@example.com", "username": name, "password": f"{name}-pw1!"}
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.post(f"{HOST_BASE_URL}/api/auth/register", json=account)
    if resp.status_code == 409:
        pytest.skip("local registration disabled (AUTH_METHOD=ldap); cannot provision a user")
    assert resp.status_code == 201, resp.text
    return account["email"], account["password"]


def test_a_save_refused_by_the_edit_lock_says_why_and_which_reservation_holds_the_topology(
    pw_page, pw_contexts, lab, cleanup
):
    page = pw_contexts.new(ignore_https_errors=True).new_page()
    pw_login(page, *_register_user())
    owner = StackApi(pw_token(page))
    canvas = {"nodes": [], "edges": []}
    created = owner.call("POST", "/cabling/topologies", json={"name": lab.name("topo")}).json()
    topology_id = created["id"]
    cleanup.topology_ids.append(topology_id)
    owner.call("PUT", f"/cabling/topologies/{topology_id}", json={"canvas_data": canvas})
    cleanup.reservation([lab.a.id], topology_id, lab.name("booking"))

    _open_with_an_edit(page, topology_id)
    refused = _save_answered(page, topology_id)
    assert refused.status == 409, refused.text()
    detail = refused.json()["detail"]
    (holder,) = detail["reservations"]
    # The new account sees no device of the booking, so the server sends its status only.
    assert set(holder) == {"status"}, detail
    expect(
        page.get_by_text(
            "Topology is in use by an active reservation owned by another user; editing its "
            f"wiring is blocked: another user's reservation, {holder['status']}",
            exact=True,
        )
    ).to_be_visible(timeout=WAIT_MS)
    assert _stored(owner, topology_id)["canvas_data"] == canvas
