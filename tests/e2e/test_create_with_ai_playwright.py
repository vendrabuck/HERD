"""Playwright e2e: devices from a description, and from a table, on the page Create with AI
(ADR 0020, #2592, #2608, #2622).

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
- a CSV file is chosen, a column is held back, the mapping the mock answers is read and
  corrected by hand, and the plan is confirmed: the devices hold the file's own values, and no
  cell of the file is in the page or the browser's storage after that;
- a table with no headers loses no device once the person says so, and a file that is not
  UTF-8 is refused in the service's words;
- a list of 500 rows is on the page whole, can be filtered by what asks for a look, and stays
  within a limit on the time it takes;
- a new template is proposed, corrected, answered for, and planned, devices are added to it from
  a text and from a table, and one confirm creates both, by clicks and by keyboard alone;
- a template name that is taken after the review creates nothing, and a page that is reloaded
  during a confirm shows how it ended;
- a plan with a device group is in the list, and the page, which has no place for a group,
  neither shows nor confirms it;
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

from ._plan_layout import (
    HELD_JS,
    MEASURE_JS,
    MEASURE_TEMPLATE_JS,
    PLAN_ID,
    as_from_table,
    table_texts_of,
    template_texts_of,
    texts_of,
    wide_plan,
    with_wide_template,
)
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


def test_a_plan_from_a_table_is_seen_whole_at_every_width(pw_page):
    page = pw_page
    pw_login(page)
    plan = as_from_table(wide_plan(8, 12))
    page.route(f"**/api/ai/admin/plans/{PLAN_ID}", lambda route: route.fulfill(json=plan))
    for width in (1024, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        page.goto(f"{PAGE}?plan={PLAN_ID}")
        expect(page.get_by_role("button", name="Every device (12)", exact=True)).to_be_visible(
            timeout=WAIT_MS
        )
        measured = page.evaluate(MEASURE_JS)
        assert measured["wrong"] == [], width
        needed = Counter([*texts_of(plan), *table_texts_of(plan)])
        assert needed - Counter(measured["seen"]) == Counter(), width
        assert page.evaluate(HELD_JS) == [], width


# --- From a table (#2608) -----------------------------------------------------------------


def _open_table(page, template: dict) -> None:
    page.goto(PAGE)
    page.get_by_label("As a table or a CSV file", exact=True).check()
    picker = page.get_by_label("Template", exact=True)
    expect(picker.locator(f"option[value='{template['id']}']")).to_have_count(1, timeout=WAIT_MS)
    picker.select_option(template["id"])


def _choose_file(page, content: bytes, name: str = "devices.csv") -> None:
    page.get_by_label("CSV file", exact=True).set_input_files(
        {"name": name, "mimeType": "text/csv", "buffer": content}
    )


def _read_columns(page):
    page.get_by_role("button", name="Read the columns", exact=True).click()
    heading = page.get_by_role("heading", name="Columns HERD read", exact=True)
    expect(heading).to_be_visible(timeout=WAIT_MS)
    return page.get_by_role("table", name="Columns HERD read", exact=True)


def _draft_table(page, count: int) -> None:
    page.get_by_role("button", name="Draft plan", exact=True).click()
    heading = page.get_by_role("heading", name=re.compile(f"^Plan of {count} devices? from"))
    expect(heading).to_be_visible(timeout=2 * WAIT_MS)


def test_a_file_becomes_devices_after_its_mapping_was_read_and_corrected(pw_page, lab):
    page, template, names = pw_page, lab["template"], lab["names"]
    secret, kept_back = f"hush-{uuid.uuid4().hex}", f"owner-{uuid.uuid4().hex}"
    lines = ["name;ip;ssh;pw;contact"]
    lines += [
        f"{name};192.0.2.{at};0{at}22;{secret};{kept_back}" for at, name in enumerate(names, 1)
    ]
    sent = []
    page.on(
        "request",
        lambda r: sent.append(r.url.rsplit("/", 1)[1]) if "/plans/table" in r.url else None,
    )
    page.add_init_script(FILE_NAMES_JS)
    _open_table(page, template)
    _choose_file(page, ("\ufeff" + "\r\n".join(lines) + "\r\n").encode(), "the customer.csv")
    expect(page.get_by_text("the customer.csv")).to_be_visible()
    columns = _read_columns(page)
    expect(page.get_by_role("heading", name="Columns HERD read", exact=True)).to_be_focused()
    expect(page.get_by_text("Semicolon between the columns.")).to_be_visible()
    expect(columns.get_by_role("row").nth(2)).to_contain_text("IPv4 address (3)")
    expect(columns.get_by_role("row").nth(4)).to_contain_text("Nothing: its header")
    expect(columns.get_by_role("row").nth(5)).to_contain_text("one word (3)")
    page.get_by_label("Hold back column 5", exact=True).check()
    expect(columns.get_by_role("row").nth(5)).to_contain_text("Nothing: you hold it back.")
    for cell in (secret, kept_back, "192.0.2.1"):
        assert cell not in page.content(), "a cell is shown before the plan"
    draft = page.get_by_role("button", name="Draft plan", exact=True)
    expect(draft).to_be_disabled()
    page.get_by_label(re.compile("^Line 1, as shown")).check()
    _draft_table(page, 3)

    # The mock maps by header: `ssh` is no name of a field, so the port comes from the template.
    used = page.get_by_role("table", name="Columns of the table", exact=True)
    expect(used.get_by_role("row").nth(1)).to_contain_text("Name of the device")
    expect(used.get_by_role("row").nth(2)).to_contain_text("IP Address")
    expect(used.get_by_role("row").nth(3)).to_contain_text("Not used")
    for held in (4, 5):
        expect(used.get_by_role("row").nth(held)).to_contain_text("Held back")
    assert "contact" not in page.content(), "the plan names a header that was held back"
    first_plan = page.url

    page.get_by_role("button", name="Change the columns", exact=True).click()
    expect(page.get_by_label("IP Address, from column", exact=True)).to_have_value("2")
    page.get_by_label("Port, from column", exact=True).select_option("3")
    _draft_table(page, 3)
    assert page.url != first_plan, "another mapping is another plan"
    expect(page.get_by_text("matched to the fields by hand")).to_be_visible()
    expect(_row(page, names[0])).to_contain_text("122")
    expect(_row(page, names[0])).to_contain_text("written in the table as value 0122")
    page.get_by_role("button", name="Read differently than written (3)", exact=True).click()
    assert sent == ["columns", "table", "table"]
    # The file goes under a name of the page's own, which the service needs no other of.
    assert page.evaluate("window.fileNames") == ["table.csv"] * 3

    typed = f"typed-{uuid.uuid4().hex}"
    _password(page).fill(typed)
    page.get_by_role("button", name="Create 3 devices", exact=True).click()
    expect(page.get_by_text("3 created.", exact=True)).to_be_visible(timeout=WAIT_MS)
    stored = {d["name"]: d["field_data"] for d in _devices_of(page, template)}
    assert {n: (f["ip"], f["port"]) for n, f in stored.items()} == {
        name: (f"192.0.2.{at}", int(f"{at}22")) for at, name in enumerate(names, 1)
    }
    for one in (secret, kept_back, typed):
        assert one not in page.content() + page.url, "the page holds what it should not"
        assert one not in page.evaluate(STORED_JS), "the browser stored what it should not"
    plan = page.url.split("?plan=")[1]
    answer = pw_api(page, "GET", f"/ai/admin/plans/{plan}").text
    assert not any(one in answer for one in (secret, kept_back, typed, "contact"))
    # The table has done its work, so the page holds it no more.
    page.get_by_role("link", name="Back to all plans", exact=True).click()
    expect(page.get_by_label("Table", exact=True)).to_have_value("")


def test_a_table_without_headers_loses_no_device(pw_page, lab):
    page, template, names = pw_page, lab["template"], lab["names"]
    _open_table(page, template)
    page.get_by_label("Table", exact=True).fill(
        "\n".join(f"{name}\t192.0.2.{at}" for at, name in enumerate(names, 1))
    )
    columns = _read_columns(page)
    expect(page.get_by_text("Line 1 reads like one of the devices.")).to_be_visible()
    expect(columns.get_by_role("row").nth(1)).to_contain_text(names[0])
    page.get_by_label("None: every line is a device", exact=True).check()
    expect(page.get_by_role("button", name="Draft plan", exact=True)).to_be_disabled()
    page.get_by_role("button", name="Read the table without headers", exact=True).click()
    expect(page.get_by_text("You said that the table has no headers.")).to_be_visible(
        timeout=WAIT_MS
    )
    expect(columns.get_by_role("row").nth(1)).to_contain_text("Column 1")

    # The assistant gets no cell, so without headers it cannot tell the name; the person can.
    page.get_by_role("button", name="Draft plan", exact=True).click()
    refused = page.get_by_role("alert").filter(has_text="No column was recognized")
    expect(refused).to_be_visible(timeout=WAIT_MS)
    expect(refused.locator("xpath=..")).to_be_focused()
    page.get_by_label(re.compile("^I do")).check()
    page.get_by_label("Name of the device, from column", exact=True).select_option("1")
    page.get_by_label("IP Address, from column", exact=True).select_option("2")
    page.get_by_label("Port, the same for every device", exact=True).fill("830")
    _draft_table(page, 3)
    for at, name in enumerate(names, 1):
        expect(_row(page, name)).to_contain_text(f"192.0.2.{at}")
    expect(page.get_by_text("Typed once, for every device:")).to_contain_text("830")


def test_a_file_that_is_no_utf_8_text_is_refused_and_another_is_taken(pw_page, lab):
    page, template, (first, *_) = pw_page, lab["template"], lab["names"]
    _open_table(page, template)
    _choose_file(page, f"name,ip,site\n{first},192.0.2.1,K\u00f6ln\n".encode("cp1252"))
    page.get_by_role("button", name="Read the columns", exact=True).click()
    refused = page.get_by_role("alert")
    expect(refused).to_contain_text("This is not UTF-8 text", timeout=WAIT_MS)
    expect(refused.locator("xpath=..")).to_be_focused()
    _choose_file(page, f"name,ip,site\n{first},192.0.2.1,K\u00f6ln\n".encode())
    expect(refused).to_have_count(0)
    columns = _read_columns(page)
    expect(columns.get_by_role("row").nth(3)).to_contain_text("site")


# Chromium shows a test no body that holds a file, so the page's own call is listened to.
FILE_NAMES_JS = """
  window.fileNames = [];
  const { append } = FormData.prototype;
  FormData.prototype.append = function (...part) {
    if (part[0] === 'file') window.fileNames.push(part[2]);
    return append.apply(this, part);
  };
"""
# What a person waits for, far above what it takes (0.1 s and 0.6 s on one core of this
# project's own host), and far below what a list drawn again for each letter typed would cost.
FILTER_MS = 2_000
TYPE_MS = 1_000
# The time from `press` to the end of the frame that shows what it changed.
TIMED_JS = """async ([kind, name]) => {
  const at = kind === 'press'
    ? [...document.querySelectorAll('button')].find((each) => each.textContent === name)
    : document.querySelector('input[type=password]');
  const start = performance.now();
  if (kind === 'press') at.click();
  else {
    const { set } = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
    set.call(at, name);
    at.dispatchEvent(new Event('input', { bubbles: true }));
  }
  await new Promise((done) => requestAnimationFrame(() => setTimeout(done)));
  return performance.now() - start;
}"""


def test_five_hundred_rows_are_shown_filtered_and_found(pw_page, lab):
    page, template, (mark, *_) = pw_page, lab["template"], lab["names"]
    lines = ["name,ip,port"]
    for number in range(1, 501):
        port = "0022" if number % 100 == 0 else "22"
        more = ",x" if number == 250 else ""
        lines.append(f"{mark}-{number:03d},10.9.{number // 250}.{number % 250},{port}{more}")
    _open_table(page, template)
    _choose_file(page, "\n".join(lines).encode())
    page.get_by_label("Separator", exact=True).select_option("comma")
    _read_columns(page)
    expect(page.get_by_text("Line 251: more cells than the header has.")).to_be_visible()
    page.get_by_label(re.compile("^Line 1, as shown")).check()
    _draft_table(page, 500)

    rows = page.get_by_role("table", name="Devices of this plan", exact=True).locator("tbody tr")
    expect(rows).to_have_count(500)
    expect(_row(page, f"{mark}-500")).to_contain_text("10.9.2.0")
    expect(page.get_by_role("button", name="Create 499 devices", exact=True)).to_be_visible()
    expect(page.get_by_text("1 device left out. The list says why.")).to_be_visible()
    for look, count in (("Read differently than written", 5), ("Too many cells", 1)):
        took = page.evaluate(TIMED_JS, ["press", f"{look} ({count})"])
        expect(rows).to_have_count(count)
        expect(page.get_by_text(f"The list shows {count} of 500 devices;")).to_be_visible()
        assert took < FILTER_MS
    assert page.evaluate(TIMED_JS, ["press", "Every device (500)"]) < FILTER_MS
    expect(rows).to_have_count(500)
    assert page.evaluate(TIMED_JS, ["type", "x"]) < TYPE_MS


# --- A new template and the devices on it (#2622) -------------------------------------------


@pytest.fixture
def new_name(pw_page, lab):
    """A name for a template of this run, which is removed with its devices at the end."""
    name = f"{lab['names'][0]}-template"
    yield name
    for template in _templates_named(pw_page, name):
        for device in _devices_of(pw_page, template):
            pw_api(pw_page, "DELETE", f"/inventory/devices/{device['id']}")
        pw_api(pw_page, "DELETE", f"/inventory/templates/{template['id']}")


def _templates_named(page, name: str) -> list[dict]:
    params = {"search": name, "limit": 500}
    found = pw_api(page, "GET", "/inventory/templates", params=params).json()["items"]
    return [template for template in found if template["name"] == name]


def _given(lab, name: str) -> dict:
    """A template as the page sends it."""
    fields = [
        {"key": "ip", "label": "IP address", "type": "string", "required": True, "secret": False},
        {"key": "password", "label": "Password", "type": "password", "required": True}
        | {"secret": True},
    ]
    return {
        "name": name,
        "driver_id": lab["template"]["driver_id"],
        "vendor": "E2EVendor",
        "model": "E2EModel",
        "sections": [{"name": "Login", "fields": fields}],
    }


def _plan_by_script(page, lab, name: str, text: str | None = None) -> dict:
    """An open plan that creates the template `name`, with the devices of `text` on it."""
    plan = pw_api(page, "POST", "/ai/admin/plans/template", json=_given(lab, name)).json()
    if text is None:
        return plan
    body = {"topology_type": "PHYSICAL", "text": text}
    return pw_api(page, "POST", f"/ai/admin/plans/{plan['id']}/devices", json=body).json()


def _question(page, label: str):
    name = f"Does {label} hold a password or another secret?"
    return page.get_by_role("group", name=name, exact=True)


def _heading(page, name: str, devices: str = ""):
    return page.get_by_role("heading", name=f"Plan of the new template {name}{devices}", exact=True)


def _count_confirms(page) -> list[dict]:
    confirms = []
    page.on("request", lambda r: confirms.append(r.post_data_json) if "/confirm" in r.url else None)
    return confirms


def test_a_template_is_proposed_corrected_and_created_with_its_devices(pw_page, lab, new_name):
    page, (first, second, _) = pw_page, lab["names"]
    typed = f"typed-{uuid.uuid4().hex}"
    confirms = _count_confirms(page)
    page.goto(PAGE)
    page.get_by_role("link", name="Plan a new template", exact=True).click()
    page.get_by_label("Device model", exact=True).fill(
        f"name: {new_name}\nvendor: E2EVendor\nfield: IP address\nfield: Port (number)\n"
        "section: Login\nfield: Password\nfield: SNMP community\nfield: Speed = 10G | 25G\n"
        "herd-ai-mock:password-as-text"
    )
    page.get_by_role("button", name="Propose the fields", exact=True).click()
    expect(_question(page, "Speed")).to_be_visible(timeout=WAIT_MS)
    expect(page.get_by_role("heading", name="The new template", exact=True)).to_be_focused()
    # The model called the password a text. HERD sets a yes by the names, and nothing else.
    for label in ("IP address", "Port", "Password", "SNMP community", "Speed"):
        yes, no = (_question(page, label).get_by_label(a, exact=True) for a in ("Yes", "No"))
        expect(yes).to_be_checked(checked=label in ("Password", "SNMP community"))
        expect(no).not_to_be_checked()
    expect(page.get_by_label("Driver", exact=True)).to_have_value("")
    plan_it = page.get_by_role("button", name="Plan the template", exact=True)
    expect(plan_it).to_be_disabled()
    expect(page.get_by_text("Model is empty.", exact=True)).to_be_visible()
    page.get_by_label("Model", exact=True).fill("E2EModel")
    page.get_by_label("Driver", exact=True).select_option(lab["template"]["driver_id"])
    for label in ("IP address", "Port"):
        _question(page, label).get_by_label("No", exact=True).check()
    expect(plan_it).to_be_disabled()
    _question(page, "Speed").get_by_label("No", exact=True).check()
    ip, port = (page.get_by_role("group", name=f"Field 1.{n}", exact=True) for n in (1, 2))
    ip.get_by_label("Required", exact=True).check()
    port.get_by_label("Default", exact=True).fill("22")
    password = page.get_by_role("group", name="Field 2.1", exact=True)
    password.get_by_label("Required", exact=True).check()
    expect(password.get_by_label("Default", exact=True)).to_have_count(0)
    plan_it.click()
    expect(_heading(page, new_name)).to_be_focused(timeout=WAIT_MS)
    assert _templates_named(page, new_name) == [], "a plan stores no template"
    fields = page.get_by_role("table", name=re.compile("^Section 2:"))
    expect(fields.get_by_role("row").nth(1)).to_contain_text("Password")
    expect(fields.get_by_role("row").nth(1)).to_contain_text("Yes")
    expect(page.get_by_role("button", name="Create 1 template", exact=True)).to_be_enabled()

    page.get_by_role("link", name="Add devices", exact=True).click()
    page.get_by_label("Devices", exact=True).fill(f"{first} 192.0.2.1\n{second} 192.0.2.2 port=830")
    page.get_by_role("button", name="Draft plan", exact=True).click()
    expect(_heading(page, new_name, " and 2 devices")).to_be_focused(timeout=WAIT_MS)
    expect(_row(page, first)).to_contain_text("from the template: value 22")
    expect(_row(page, second)).to_contain_text("830")
    expect(page.get_by_text(re.compile("a remark of yours|new row"))).to_have_count(0)
    create = page.get_by_role("button", name="Create 1 template and 2 devices", exact=True)
    expect(create).to_be_disabled()
    _password(page).fill(typed)
    create.dblclick()
    end = page.get_by_text("Template: created. Devices: 2 created.", exact=True)
    expect(end).to_be_visible(timeout=WAIT_MS)
    assert [sent["writes"] for sent in confirms] == [{"template": 1, "devices": 2, "groups": 0}]

    [template] = _templates_named(page, new_name)
    kinds = {f["key"]: f["type"] for section in template["sections"] for f in section["fields"]}
    assert kinds == {
        "ip_address": "string",
        "port": "number",
        "password": "password",
        "snmp_community": "password",
        "speed": "dropdown",
    }
    assert {d["name"] for d in _devices_of(page, template)} == {first, second}
    plan = page.url.split("?plan=")[1]
    for read in (f"/ai/admin/plans/{plan}", "/ai/admin/plans"):
        assert typed not in pw_api(page, "GET", read).text, "the service answers the password"
    assert typed not in page.content() + page.url, "the page holds the password"
    assert typed not in page.evaluate(STORED_JS), "the browser stored the password"
    # The list, and the address after a reload, show the same plan.
    page.reload()
    expect(end).to_be_visible(timeout=WAIT_MS)
    page.get_by_role("link", name="Back to all plans", exact=True).click()
    both = page.get_by_role("link", name=f"New template {new_name} and 2 devices", exact=True)
    expect(both).to_be_visible(timeout=WAIT_MS)
    page.goto(f"{HOST_BASE_URL}/templates")
    expect(page.get_by_text(new_name, exact=True).first).to_be_visible(timeout=WAIT_MS)


def _tab_to(page, target) -> None:
    """Press Tab, and nothing else, until `target` has the focus."""
    for _ in range(80):
        if target.evaluate("(at) => at === document.activeElement"):
            return
        page.keyboard.press("Tab")
    raise AssertionError(f"Tab never comes to {target}")


def _type_into(page, label: str, text: str) -> None:
    _tab_to(page, page.get_by_label(label, exact=True))
    page.keyboard.type(text)


def test_a_template_and_a_device_are_planned_and_created_by_keyboard_alone(pw_page, lab, new_name):
    page, (first, *_) = pw_page, lab["names"]
    driver = f"e2e-plan-drv-{first.split('-')[1]}"
    page.goto(f"{PAGE}?new=template")
    picker = page.get_by_label("Driver", exact=True)
    expect(picker.locator("option", has_text=driver)).to_have_count(1, timeout=WAIT_MS)
    _type_into(page, "Name", new_name)
    _type_into(page, "Vendor", "E2EVendor")
    _type_into(page, "Model", "E2EModel")
    _tab_to(page, picker)
    for _ in range(picker.locator("option").count()):
        if picker.evaluate("(at) => at.value") == lab["template"]["driver_id"]:
            break
        page.keyboard.press("ArrowDown")
    expect(picker).to_have_value(lab["template"]["driver_id"])
    _tab_to(page, page.get_by_role("button", name="Add a section", exact=True))
    page.keyboard.press("Enter")
    expect(page.get_by_label("Name of section 1", exact=True)).to_be_focused()
    page.keyboard.type("Login")
    _type_into(page, "Label", "IP address")
    _type_into(page, "Key", "ip")
    # Tab comes to the first of two radio buttons of which none is set; Right goes to the other.
    _tab_to(page, _question(page, "IP address").get_by_label("Yes", exact=True))
    page.keyboard.press("ArrowRight")
    expect(_question(page, "IP address").get_by_label("No", exact=True)).to_be_checked()
    _tab_to(page, page.get_by_role("button", name="Plan the template", exact=True))
    page.keyboard.press("Enter")
    expect(_heading(page, new_name)).to_be_focused(timeout=WAIT_MS)
    _tab_to(page, page.get_by_role("link", name="Add devices", exact=True))
    page.keyboard.press("Enter")
    expect(page.get_by_label("Devices", exact=True)).to_be_visible(timeout=WAIT_MS)
    _type_into(page, "Devices", f"{first} 192.0.2.1")
    _tab_to(page, page.get_by_role("button", name="Draft plan", exact=True))
    page.keyboard.press("Enter")
    expect(_heading(page, new_name, " and 1 device")).to_be_focused(timeout=WAIT_MS)
    create = page.get_by_role("button", name="Create 1 template and 1 device", exact=True)
    expect(create).to_be_enabled(timeout=WAIT_MS)
    _tab_to(page, create)
    page.keyboard.press("Enter")
    end = page.get_by_text("Template: created. Devices: 1 created.", exact=True)
    expect(end).to_be_visible(timeout=WAIT_MS)
    expect(_heading(page, new_name, " and 1 device")).to_be_focused()


def test_a_table_becomes_devices_on_a_new_template(pw_page, lab, new_name):
    page, names = pw_page, lab["names"]
    plan = _plan_by_script(page, lab, new_name)
    page.goto(f"{PAGE}?on={plan['id']}")
    page.get_by_label("As a table or a CSV file", exact=True).check(timeout=WAIT_MS)
    lines = [f"{name},192.0.2.{at},hush" for at, name in enumerate(names, 1)]
    page.get_by_label("Table", exact=True).fill("\n".join(["name,ip,password", *lines]))
    columns = _read_columns(page)
    expect(columns.get_by_role("row").nth(3)).to_contain_text("Nothing: its header")
    page.get_by_label(re.compile("^Line 1, as shown")).check()
    page.get_by_role("button", name="Draft plan", exact=True).click()
    expect(_heading(page, new_name, " and 3 devices")).to_be_visible(timeout=2 * WAIT_MS)
    page.get_by_role("button", name="Change the columns", exact=True).click()
    expect(page.get_by_label("IP address, from column", exact=True)).to_have_value("2")
    assert page.url.endswith(f"?on={plan['id']}")
    page.get_by_role("button", name="Draft plan", exact=True).click()
    expect(_heading(page, new_name, " and 3 devices")).to_be_visible(timeout=2 * WAIT_MS)
    _password(page).fill("typed")
    page.get_by_role("button", name="Create 1 template and 3 devices", exact=True).click()
    end = page.get_by_text("Template: created. Devices: 3 created.", exact=True)
    expect(end).to_be_visible(timeout=WAIT_MS)
    [template] = _templates_named(page, new_name)
    assert {d["name"]: d["field_data"]["ip"] for d in _devices_of(page, template)} == {
        name: f"192.0.2.{at}" for at, name in enumerate(names, 1)
    }


def test_a_template_name_taken_after_the_review_creates_nothing(pw_page, lab, new_name):
    page, (first, *_) = pw_page, lab["names"]
    plan = _plan_by_script(page, lab, new_name, f"{first} 192.0.2.1")
    page.goto(f"{PAGE}?plan={plan['id']}")
    expect(_row(page, first)).to_contain_text("192.0.2.1", timeout=WAIT_MS)
    fields = [{"key": "other", "label": "Other", "type": "string"}]
    taken = _given(lab, new_name) | {"sections": [{"name": "Mine", "fields": fields}]}
    pw_api(page, "POST", "/inventory/templates", json=taken | {"template_type": "device"})
    _password(page).fill("typed")
    page.get_by_role("button", name="Create 1 template and 1 device", exact=True).click()
    end = page.get_by_text("Template: refused. Devices: 1 not tried.", exact=True)
    expect(end).to_be_visible(timeout=WAIT_MS)
    expect(page.get_by_text(re.compile(f"{new_name}.* already exists"))).to_be_visible()
    expect(_row(page, first)).to_contain_text("The template was not created, so nothing was sent.")
    page.get_by_role("button", name="Plan the rest again", exact=True).click()
    refused = page.get_by_role("alert")
    expect(refused).to_be_visible(timeout=WAIT_MS)
    expect(refused.locator("xpath=..")).to_be_focused()
    [template] = _templates_named(page, new_name)
    assert [section["name"] for section in template["sections"]] == ["Mine"]
    assert _devices_of(page, template) == []


def test_a_page_reloaded_during_a_confirm_shows_how_it_ended(pw_page, lab, new_name):
    page, (first, second, _) = pw_page, lab["names"]
    plan = _plan_by_script(page, lab, new_name, f"{first} 192.0.2.1\n{second} 192.0.2.2")
    address = f"**/api/ai/admin/plans/{plan['id']}"
    confirms = _count_confirms(page)
    page.goto(f"{PAGE}?plan={plan['id']}")
    _password(page).fill("typed", timeout=WAIT_MS)

    # What the service answers while it writes, for as long as the test holds it there.
    def being_written(route) -> None:
        stored = route.fetch().json()
        ended = {"state": "confirmed", "confirmed_by": "admin", "outcomes": {}}
        template = stored["new_template"] | {"result": None, "reason": None, "template_id": None}
        rows = [row | {"result": None, "reason": None} for row in stored["rows"]]
        now = {"confirmed_at": stored["confirmed_at"] or stored["created_at"], "finished_at": None}
        route.fulfill(json=stored | ended | now | {"new_template": template, "rows": rows})

    with page.expect_request("**/confirm"):
        page.get_by_role("button", name="Create 1 template and 2 devices", exact=True).click()
    page.route(address, being_written)
    page.reload()
    writing = page.get_by_text(
        re.compile("^The template, and then its devices, are being created.")
    )
    expect(writing).to_be_visible(timeout=WAIT_MS)
    with page.expect_response(address, timeout=WAIT_MS):
        pass
    expect(writing).to_be_visible()
    expect(page.get_by_role("button", name=re.compile("^Create"))).to_have_count(0)
    expect(page.get_by_text(re.compile("failed", re.IGNORECASE))).to_have_count(0)
    page.unroute(address, being_written)
    end = page.get_by_text("Template: created. Devices: 2 created.", exact=True)
    expect(end).to_be_visible(timeout=2 * WAIT_MS)
    assert len(confirms) == 1, "the page confirms nothing again by itself"


def test_a_plan_with_a_device_group_is_listed_and_cannot_be_confirmed_here(pw_page, lab, new_name):
    page = pw_page
    plan = _plan_by_script(page, lab, new_name)
    confirms = _count_confirms(page)
    group = {"groups": 1, "new_groups": [{"name": "Leaves", "members": []}]}
    page.route(
        f"**/api/ai/admin/plans/{plan['id']}",
        lambda route: route.fulfill(json=route.fetch().json() | group),
    )
    page.goto(PAGE)
    listed = page.get_by_role("link", name=f"New template {new_name}", exact=True)
    listed.click(timeout=WAIT_MS)
    problem = page.get_by_text("Could not load the plan. The server's answer could not be read.")
    expect(problem).to_be_visible(timeout=WAIT_MS)
    expect(page.get_by_role("button", name=re.compile("^(Create|Refine|Change)"))).to_have_count(0)
    assert confirms == []
    # What the page of an older release would send, which shows devices alone.
    path = f"/ai/admin/plans/{plan['id']}/confirm"
    blind = {"fingerprint": plan["fingerprint"], "passwords": {}, "row_passwords": {}}
    refused = pw_api(page, "POST", path, json=blind, allow_errors=True)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "not_all_shown")
    assert _templates_named(page, new_name) == []


def test_a_new_template_is_seen_whole_at_every_width(pw_page):
    page = pw_page
    pw_login(page)
    plan = with_wide_template(wide_plan(4, 6))
    page.route(f"**/api/ai/admin/plans/{PLAN_ID}", lambda route: route.fulfill(json=plan))
    for width in (1024, 1280, 1920):
        page.set_viewport_size({"width": width, "height": 900})
        page.goto(f"{PAGE}?plan={PLAN_ID}")
        expect(page.get_by_role("table", name=re.compile("^Section 1:"))).to_be_visible(
            timeout=WAIT_MS
        )
        measured = page.evaluate(MEASURE_TEMPLATE_JS)
        assert measured["wrong"] == [], width
        needed = Counter(template_texts_of(plan))
        assert needed - Counter(measured["seen"]) == Counter(), width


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
