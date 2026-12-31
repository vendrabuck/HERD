"""Playwright e2e: devices from a description, on the page Create with AI (ADR 0020, #2592).

In a real browser, against the real services and the scripted AI mock, whose
`draft_devices` answer is built from the text line by line (`infra/ai-mock/ai_mock.py`):

- a list is drafted, read, refined, given its password, and confirmed once; each row says
  what became of it, the devices are stored, and the row that was left out is planned and
  created again; the typed password is nowhere in the page, its storage, or an answer;
- a draft that makes no plan says why in the service's words, and a value the text did not
  hold is marked, and stays pointed at when a remark's words take the mark off;
- a draft whose answer is cut shows in the list once the service has made its plan;
- a confirm whose answer is cut is never called failed: the page shows what was recorded;
- a plan is seen whole at every width from 1024 pixels up, however many fields its devices
  differ in: nothing of the list is cut, covered, or beside the window, nothing scrolls sideways,
  and a device's name and what inventory said of it stay in view beside its values;
- a confirm whose answer was lost, and the reads after it for a while, still ends in what was
  recorded, and a refused one leaves the focus where the refusal is told;
- the page is not there for a regular user, and says that it is off while it is.

Every device, template, and driver carries a mark of its own run and is removed at the
end, in that order. Plans stay: a confirmed one is a record (AI-PLAN-16).
"""

import re
import uuid
from collections import Counter

import pytest
from playwright.sync_api import expect

from tests.integration._ai_helpers import AI_MOCK_REQUIRED_REASON, ai_mock_active

from ._plan_layout import HELD_JS, MEASURE_JS, PLAN_ID, texts_of, wide_plan
from .conftest import HOST_BASE_URL, driver_tarball, pw_api, pw_click_for_response, pw_login
from .test_admin_guard_redirect_playwright import _register_non_admin

pytestmark = [
    pytest.mark.timeout(180),
    pytest.mark.skipif(not ai_mock_active(), reason=AI_MOCK_REQUIRED_REASON),
    pytest.mark.seeded_skip_ok(
        "skips only on a stack without the AI mock; the gate, CI, and nightly stacks run it"
    ),
]

WAIT_MS = 30_000
# What the mock's `invent-value` fills in (`INVENTED_VALUE` in `infra/ai-mock/ai_mock.py`).
INVENTED_VALUE = "203.0.113.99"
LOST_MARK = "not found in your earlier text, but a remark of yours has the same value"
MADE_MEANWHILE = "No usable answer came back, but a plan was made meanwhile."
PUT_ON_THIS_ROW = "a remark of yours has this value; the assistant put it on this row"
PAGE = f"{HOST_BASE_URL}/admin/create-with-ai"
STORED_JS = "() => JSON.stringify([{ ...localStorage }, { ...sessionStorage }, history.state])"


@pytest.fixture
def lab(pw_page):
    """The signed-in page, a template of this run, and two names for its devices."""
    pw_login(pw_page)
    mark = uuid.uuid4().hex[:8]
    fields = [
        {"key": "ip", "label": "IP Address", "type": "string", "required": True},
        {"key": "port", "label": "Port", "type": "number", "default": 22},
        {"key": "password", "label": "Password", "type": "password", "required": True},
    ]
    driver = pw_api(
        pw_page,
        "POST",
        "/inventory/drivers",
        files={"file": ("plan-driver.tar.gz", driver_tarball(), "application/gzip")},
        data={"name": f"e2e-plan-drv-{mark}", "connection_type": "Management", "description": ""},
    ).json()
    template = None
    try:
        body = {
            "name": f"e2e-plan-{mark}",
            "template_type": "device",
            "driver_id": driver["id"],
            "vendor": "E2EVendor",
            "model": "E2EModel",
            "sections": [{"name": "Login", "fields": fields}],
        }
        template = pw_api(pw_page, "POST", "/inventory/templates", json=body).json()
        yield {"template": template, "names": [f"e2e-{mark}-{number}" for number in (1, 2, 3)]}
    finally:
        if template is not None:
            for device in _devices_of(pw_page, template):
                pw_api(pw_page, "DELETE", f"/inventory/devices/{device['id']}")
            pw_api(pw_page, "DELETE", f"/inventory/templates/{template['id']}")
        pw_api(pw_page, "DELETE", f"/inventory/drivers/{driver['id']}")


def _devices_of(page, template: dict) -> list[dict]:
    params = {"template_id": template["id"], "limit": 500}
    return pw_api(page, "GET", "/inventory/devices", params=params).json()["items"]


def _draft(page, template: dict, text: str):
    """Describe `text` on the page and press Draft plan."""
    page.goto(PAGE)
    picker = page.get_by_label("Template", exact=True)
    expect(picker.locator(f"option[value='{template['id']}']")).to_have_count(1, timeout=WAIT_MS)
    picker.select_option(template["id"])
    page.get_by_label("Devices", exact=True).fill(text)
    page.get_by_role("button", name="Draft plan", exact=True).click()


def _row(page, name: str):
    header = page.get_by_role("rowheader").filter(has=page.get_by_text(name, exact=True))
    return page.get_by_role("row").filter(has=header)


def _password(page):
    return page.get_by_label("Password for every device", exact=True)


def test_a_list_is_drafted_refined_confirmed_once_and_its_rest_planned_again(pw_page, lab):
    page, template, (first, second, taken) = pw_page, lab["template"], lab["names"]
    typed = f"typed-{uuid.uuid4().hex}"
    confirms = []
    page.on(
        "request",
        lambda r: confirms.append(r.url) if r.url.split("?")[0].endswith("/confirm") else None,
    )
    held = pw_api(
        page,
        "POST",
        "/inventory/devices",
        json={
            "name": taken,
            "template_id": template["id"],
            "topology_type": "PHYSICAL",
            "field_data": {"ip": "192.0.2.9", "password": "p"},
        },
    ).json()

    page.goto(f"{HOST_BASE_URL}/inventory")
    page.get_by_role("button", name="Administration", exact=True).click()
    page.get_by_role("link", name="Create with AI", exact=True).click()
    expect(page.get_by_role("heading", name="Create with AI", exact=True)).to_be_visible()

    _draft(page, template, f"{first} 192.0.2.1\n{second} 192.0.2.2 port=830\n{taken} 192.0.2.3")
    heading = page.get_by_role(
        "heading", name=f"Plan of 3 devices from the template {template['name']}", exact=True
    )
    expect(heading).to_be_visible(timeout=WAIT_MS)
    expect(heading).to_be_focused()
    expect(_row(page, first)).to_contain_text("192.0.2.1")
    expect(_row(page, first)).to_contain_text("from the template: value 22")
    expect(_row(page, second)).to_contain_text("830")
    expect(_row(page, taken)).to_contain_text(re.compile(r"Left out.*already exists"))
    assert [d["name"] for d in _devices_of(page, template)] == [taken], "a draft stores no device"
    old_address = page.url

    page.get_by_label("What should change", exact=True).fill(f"{second} 192.0.2.22")
    page.get_by_role("button", name="Refine plan", exact=True).click()
    expect(_row(page, second)).to_contain_text("192.0.2.22", timeout=WAIT_MS)
    assert page.url != old_address, "a refinement is a new plan"

    create = page.get_by_role("button", name="Create 2 devices", exact=True)
    expect(create).to_be_disabled()
    expect(_password(page)).to_have_attribute("type", "password")
    expect(_password(page)).to_have_attribute("placeholder", "password")
    _password(page).fill(typed)
    _password(page).press("Enter")
    expect(create).to_be_enabled()
    assert confirms == [], "Enter in the password box confirms nothing"
    create.dblclick()
    expect(page.get_by_text("2 created, 1 not tried.", exact=True)).to_be_visible(timeout=WAIT_MS)
    assert len(confirms) == 1
    expect(_row(page, first)).to_contain_text("Created")
    expect(_row(page, taken)).to_contain_text(re.compile(r"Not tried.*already exists"))
    stored = {d["name"]: d["field_data"] for d in _devices_of(page, template)}
    assert set(stored) == {first, second, taken}
    assert stored[second]["ip"] == "192.0.2.22"
    assert stored[first]["port"] == 22

    # Booleans only, so a failure never prints the value.
    plan = page.url.split("?plan=")[1]
    for read in (f"/ai/admin/plans/{plan}", "/ai/admin/plans"):
        assert typed not in pw_api(page, "GET", read).text, "the service answers the password"
    assert typed not in page.content(), "the page holds the password"
    assert typed not in page.url + page.evaluate(STORED_JS), "the browser stored the password"

    pw_api(page, "DELETE", f"/inventory/devices/{held['id']}")
    page.get_by_role("button", name="Plan the rest again", exact=True).click()
    expect(_row(page, taken)).to_contain_text("Accepted by inventory", timeout=WAIT_MS)
    _password(page).fill(typed)
    pw_click_for_response(
        page,
        page.get_by_role("button", name="Create 1 device", exact=True),
        "POST",
        "/confirm",
        timeout=WAIT_MS,
    )
    expect(page.get_by_text("1 created.", exact=True)).to_be_visible(timeout=WAIT_MS)
    assert [d["name"] for d in _devices_of(page, template)].count(taken) == 1

    # The address opens the same plan again, and the list holds it.
    page.reload()
    expect(page.get_by_text("1 created.", exact=True)).to_be_visible(timeout=WAIT_MS)
    page.get_by_role("link", name="Back to all plans", exact=True).click()
    listed = page.get_by_role("row").filter(has_text=template["name"])
    expect(listed).to_have_count(3, timeout=WAIT_MS)


def test_a_draft_that_makes_no_plan_says_why_and_an_invented_value_is_marked(pw_page, lab):
    page, template, (first, second, third) = pw_page, lab["template"], lab["names"]
    _draft(page, template, "no device is named here")
    expect(page.get_by_role("alert")).to_contain_text(
        "The assistant found no device in the text, so no plan was made.", timeout=WAIT_MS
    )
    page.get_by_label("Devices", exact=True).fill(
        f"{first} 192.0.2.1\nherd-ai-mock:hold-password {first}"
    )
    page.get_by_role("button", name="Draft plan", exact=True).click()
    expect(page.get_by_role("alert")).to_contain_text("filled in a password", timeout=WAIT_MS)

    cut = f"{second} password=hunter2 192.0.2.2"
    page.get_by_label("Devices", exact=True).fill(
        f"{first} 192.0.2.1\n{cut}\nherd-ai-mock:invent-value {first}"
    )
    page.get_by_role("button", name="Draft plan", exact=True).click()
    expect(_row(page, first)).to_contain_text("not found in the text", timeout=WAIT_MS)
    # The mask took the address with the password, and the page says which line.
    expect(_row(page, second)).to_contain_text("missing")
    expect(page.get_by_text(re.compile(r"line 2 of the text"))).to_be_visible()
    expect(page.get_by_text(cut)).to_be_visible()

    # The remark gives the invented value to the other device. The first one's is as it was
    # and has lost its mark, and the page says why.
    page.get_by_label("What should change", exact=True).fill(f"{second} ip={INVENTED_VALUE}")
    page.get_by_role("button", name="Refine plan", exact=True).click()
    expect(_row(page, first)).to_contain_text(LOST_MARK, timeout=WAIT_MS)
    expect(_row(page, first)).to_contain_text(INVENTED_VALUE)
    expect(_row(page, first)).not_to_contain_text("not found in the text")
    expect(_row(page, second)).to_contain_text("changed, was no value")
    expect(_row(page, second)).to_contain_text(PUT_ON_THIS_ROW)
    expect(_row(page, second)).not_to_contain_text("not found")

    # A second remark, about something else, does not take the note away.
    address = page.url
    page.get_by_label("What should change", exact=True).fill(f"{third} 192.0.2.3")
    page.get_by_role("button", name="Refine plan", exact=True).click()
    expect(_row(page, third)).to_contain_text("new row", timeout=WAIT_MS)
    assert page.url != address
    expect(_row(page, first)).to_contain_text(LOST_MARK)
    expect(_row(page, second)).to_contain_text(PUT_ON_THIS_ROW)
    expect(_row(page, second)).not_to_contain_text("not found")


def test_a_draft_whose_answer_is_cut_shows_in_the_list_once_it_is_made(pw_page, lab):
    """The browser loses the answer first, and the service stores the plan after that."""
    page, template, (first, *_) = pw_page, lab["template"], lab["names"]
    sent = []

    def cut(route) -> None:
        sent.append(route.request.post_data_json)
        route.abort("connectionreset")

    page.route(
        "**/api/ai/admin/plans", lambda r: cut(r) if r.request.method == "POST" else r.fallback()
    )
    _draft(page, template, f"{first} 192.0.2.1")
    expect(page.get_by_role("alert")).to_contain_text(
        "the plan may have been made, or may still be made", timeout=WAIT_MS
    )
    listed = page.get_by_role("link", name=f"1 device from {template['name']}", exact=True)
    expect(listed).to_have_count(0)
    expect(page.locator(":focus")).to_contain_text("the plan may have been made")
    pw_api(page, "POST", "/ai/admin/plans", json=sent[0])
    expect(listed).to_be_visible(timeout=WAIT_MS)
    expect(page.locator(":focus")).to_contain_text(MADE_MEANWHILE, timeout=WAIT_MS)
    page.get_by_role(
        "link", name=f"Open the plan of 1 device from {template['name']}", exact=True
    ).click()
    expect(_row(page, first)).to_contain_text("192.0.2.1", timeout=WAIT_MS)
    assert len(sent) == 1, "the page drafts nothing again by itself"


def test_an_earlier_refinement_is_not_taken_for_one_whose_answer_was_cut(pw_page, lab):
    """The page is opened at a draft that was refined before, so it has read no list."""
    page, template, (first, second, third) = pw_page, lab["template"], lab["names"]
    _draft(page, template, f"{first} 192.0.2.1")
    expect(_row(page, first)).to_contain_text("192.0.2.1", timeout=WAIT_MS)
    draft = page.url
    page.get_by_label("What should change", exact=True).fill(f"{second} 192.0.2.2")
    page.get_by_role("button", name="Refine plan", exact=True).click()
    expect(_row(page, second)).to_be_visible(timeout=WAIT_MS)
    earlier = page.url
    page.goto(draft)
    expect(_row(page, first)).to_contain_text("192.0.2.1", timeout=WAIT_MS)
    sent = []

    def cut(route) -> None:
        sent.append(route.request.post_data_json)
        route.abort("connectionreset")

    page.route("**/api/ai/admin/plans/*/refine", cut)
    page.get_by_label("What should change", exact=True).fill(f"{third} 192.0.2.3")
    page.get_by_role("button", name="Refine plan", exact=True).click()
    lost = page.get_by_text(re.compile("^Refinement of "))
    expect(lost).to_contain_text("may still be made", timeout=WAIT_MS)
    page.get_by_role("link", name="Back to all plans", exact=True).click()
    # The list holds the earlier refinement, and the page reads it twice more by itself.
    listed = page.get_by_role("link", name=f"2 devices from {template['name']}", exact=True)
    expect(listed).to_have_count(1, timeout=WAIT_MS)
    for _ in range(2):
        with page.expect_response("**/api/ai/admin/plans?*", timeout=WAIT_MS):
            pass
    expect(lost).to_contain_text("This page keeps reading the list")
    expect(page.get_by_role("link", name=re.compile("^Open the plan of"))).to_have_count(0)

    made = f"/ai/admin/plans/{draft.split('?plan=')[1]}/refine"
    pw_api(page, "POST", made, json=sent[0])
    expect(lost).to_contain_text(MADE_MEANWHILE, timeout=WAIT_MS)
    page.get_by_role("link", name=re.compile("^Open the plan of 2 devices")).click()
    expect(_row(page, third)).to_contain_text("192.0.2.3", timeout=WAIT_MS)
    assert page.url not in (draft, earlier)
    assert len(sent) == 1, "the page refines nothing again by itself"


def test_a_confirm_whose_answer_is_cut_shows_what_was_recorded(pw_page, lab):
    page, template, (first, *_) = pw_page, lab["template"], lab["names"]
    _draft(page, template, f"{first} 192.0.2.1")
    expect(_row(page, first)).to_contain_text("Accepted by inventory", timeout=WAIT_MS)

    def write_then_cut(route) -> None:
        assert route.fetch().ok
        route.abort("connectionreset")

    page.route("**/api/ai/admin/plans/*/confirm", write_then_cut)
    _password(page).fill("typed")
    page.get_by_role("button", name="Create 1 device", exact=True).click()
    expect(page.get_by_text("1 created.", exact=True)).to_be_visible(timeout=WAIT_MS)
    expect(page.get_by_text(re.compile("failed", re.IGNORECASE))).to_have_count(0)
    assert [d["name"] for d in _devices_of(page, template)] == [first]


def test_a_confirm_and_the_reads_after_it_are_lost_and_its_end_is_shown_all_the_same(pw_page, lab):
    page, template, (first, *_) = pw_page, lab["template"], lab["names"]
    _draft(page, template, f"{first} 192.0.2.1")
    expect(_row(page, first)).to_contain_text("Accepted by inventory", timeout=WAIT_MS)
    failed = []

    def write_then_cut(route) -> None:
        assert route.fetch().ok
        page.route("**/api/ai/admin/plans/*", cut_read)
        route.abort("connectionreset")

    def cut_read(route) -> None:
        failed.append(route.request.url)
        route.abort("connectionreset")

    page.route("**/api/ai/admin/plans/*/confirm", write_then_cut)
    _password(page).fill("typed")
    page.get_by_role("button", name="Create 1 device", exact=True).click()
    expect(page.get_by_text(re.compile("This page keeps reading the plan"))).to_be_visible(
        timeout=WAIT_MS
    )
    expect(page.get_by_text(re.compile("This page tries again by itself"))).to_be_visible(
        timeout=WAIT_MS
    )
    # The client's own retry, and then the reads of the page itself, with a wait before each.
    page.wait_for_function(
        "(before) => performance.now() > before + 9000", arg=page.evaluate("performance.now()")
    )
    assert len(failed) >= 3, "the page went on reading after a read had failed"
    page.unroute("**/api/ai/admin/plans/*", cut_read)
    expect(page.get_by_text("1 created.", exact=True)).to_be_visible(timeout=2 * WAIT_MS)
    expect(page.get_by_text(re.compile("tries again by itself"))).to_have_count(0)
    expect(page.get_by_role("heading", name=re.compile("^Plan of 1 device"))).to_be_focused()
    assert [d["name"] for d in _devices_of(page, template)] == [first]


def test_a_refused_confirm_leaves_the_focus_where_it_is_told(pw_page, lab):
    page, template, (first, *_) = pw_page, lab["template"], lab["names"]
    _draft(page, template, f"{first} 192.0.2.1")
    refusal = {"code": "template_changed", "message": "The template was changed."}
    page.route(
        "**/api/ai/admin/plans/*/confirm",
        lambda route: route.fulfill(status=409, json={"detail": refusal}),
    )
    for _ in range(2):
        _password(page).fill("typed")
        create = page.get_by_role("button", name="Create 1 device", exact=True)
        with page.expect_response("**/confirm"):
            create.press("Enter")
        told = page.get_by_role("alert").filter(has_text=refusal["message"])
        expect(told).to_be_visible(timeout=WAIT_MS)
        expect(told.locator("xpath=..")).to_be_focused()
        expect(_password(page)).to_have_value("")


# 50 rows are the most a plan holds; a template has no such bound on its fields.
@pytest.mark.parametrize(("differing", "rows"), [(4, 6), (8, 6), (13, 50), (60, 8)])
def test_a_plan_is_seen_whole_at_every_width(pw_page, differing, rows):
    """`MEASURE_JS` scrolls the page as a person does and looks at each text where it is drawn."""
    page = pw_page
    pw_login(page)
    plan = wide_plan(differing, rows)
    page.route(f"**/api/ai/admin/plans/{PLAN_ID}", lambda route: route.fulfill(json=plan))
    for width in (1024, 1280, 1440, 1920):
        page.set_viewport_size({"width": width, "height": 900})
        page.goto(f"{PAGE}?plan={PLAN_ID}")
        expect(page.get_by_role("table", name="Devices of this plan")).to_be_visible(
            timeout=WAIT_MS
        )
        measured = page.evaluate(MEASURE_JS)
        assert measured["wrong"] == [], width
        assert Counter(texts_of(plan)) - Counter(measured["seen"]) == Counter(), width
        assert page.evaluate(HELD_JS) == [], width


def test_the_page_is_not_there_for_a_user_and_says_that_it_is_off(pw_page, pw_contexts):
    page = pw_page
    pw_login(page)
    page.route(
        "**/api/ai/status",
        lambda route: route.fulfill(json={"enabled": True, "admin_assistant": False}),
    )
    asked = []
    page.on("request", lambda r: asked.append(r.url) if "/admin/plans" in r.url else None)
    page.goto(PAGE)
    expect(page.get_by_text("The AI assistant for administrators is off.")).to_be_visible(
        timeout=WAIT_MS
    )
    page.get_by_role("button", name="Administration", exact=True).click()
    expect(page.get_by_role("link", name="Add Device", exact=True)).to_be_visible()
    expect(page.get_by_role("link", name="Create with AI", exact=True)).to_have_count(0)
    assert asked == []

    email, password = _register_non_admin()
    user = pw_contexts.new(ignore_https_errors=True).new_page()
    pw_login(user, email, password)
    expect(user.get_by_role("link", name="Reservations", exact=True)).to_be_visible()
    expect(user.get_by_text("Create with AI")).to_have_count(0)
    user.goto(PAGE)
    user.wait_for_url("**/topology**")
    expect(user.get_by_text("Create with AI")).to_have_count(0)
