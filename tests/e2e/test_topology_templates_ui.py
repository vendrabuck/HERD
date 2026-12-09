"""E2E tests for the Topology Templates page and instantiate-with-roles dialog.

GAPS coverage: "Template instantiate UI with role assignment". The page lives
at /topology-templates. When no templates exist we assert the empty-state copy;
when at least one template exists we exercise the instantiate dialog (open,
verify the role-assignment region, cancel) without committing because the live
role assignment requires devices of the right template to actually exist.

For full coverage we also seed a topology template via the API and walk
through "click Use, see role-to-device map" if any roles are present.

Issue #1328: the page is also reached by clicking, never by URL. From the
Topologies page the header link "Topology templates" opens it and its
"Back to topologies" link returns; a template saved in the editor with Save as
Template toasts `Template "<name>" saved.` with a "View topology templates"
link that opens the list holding it; the name sits between U+2068 and U+2069
(issue #1854). The wording mirrors `frontend/src/lib/topologyTemplateLinks.ts`
by hand.
"""

import uuid

import pytest
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from .conftest import api_request

WAIT = 15
PAGE = "/topology-templates"

# Hand-mirrored from frontend/src/lib/topologyTemplateLinks.ts (issue #1328).
TEMPLATES_LINK = "Topology templates"
BACK_LINK = "Back to topologies"
VIEW_TEMPLATES_LINK = "View topology templates"


def _open_templates_page(driver, base_url):
    driver.get(f"{base_url}{PAGE}")
    WebDriverWait(driver, WAIT).until(
        EC.presence_of_element_located(
            (
                By.XPATH,
                "//h2[contains(., 'Topology Templates')]",
            )
        )
    )


def test_topology_templates_page_loads(admin_browser, base_url):
    """The /topology-templates page renders its header."""
    _open_templates_page(admin_browser, base_url)
    h2 = admin_browser.find_element(By.XPATH, "//h2[contains(., 'Topology Templates')]")
    assert h2.is_displayed()


@pytest.mark.empty_stack
def test_topology_templates_page_shows_list_or_empty(admin_browser, base_url):
    """Either a table is rendered or the empty-state message appears."""
    _open_templates_page(admin_browser, base_url)
    WebDriverWait(admin_browser, WAIT).until(
        EC.presence_of_element_located(
            (
                By.XPATH,
                "//table | //*[contains(text(), 'No templates yet')]",
            )
        )
    )
    tables = admin_browser.find_elements(By.TAG_NAME, "table")
    empties = admin_browser.find_elements(By.XPATH, "//*[contains(text(), 'No templates yet')]")
    assert tables or empties


@pytest.fixture
def seeded_topology_template(admin_browser, base_url):
    """Create a transient topology, save it as a template, return the template.

    Cleans up both the topology and the template afterwards.
    """
    # Make sure the browser has a live session so api_request can read the JWT.
    admin_browser.get(f"{base_url}/topology")
    WebDriverWait(admin_browser, WAIT).until(EC.presence_of_element_located((By.TAG_NAME, "body")))

    topo_name = f"e2e-tmpl-src-{uuid.uuid4().hex[:8]}"
    topo_resp = api_request(
        admin_browser,
        "POST",
        "/cabling/topologies",
        json={"name": topo_name},
        allow_errors=True,
    )
    if topo_resp.status_code not in (200, 201):
        pytest.skip(f"create source topology failed: {topo_resp.status_code}")
    topology = topo_resp.json()

    tmpl_name = f"e2e-tmpl-{uuid.uuid4().hex[:8]}"
    tmpl_resp = api_request(
        admin_browser,
        "POST",
        f"/cabling/templates/from-topology/{topology['id']}",
        json={"name": tmpl_name, "description": "e2e fixture"},
        allow_errors=True,
    )
    if tmpl_resp.status_code not in (200, 201):
        api_request(
            admin_browser,
            "DELETE",
            f"/cabling/topologies/{topology['id']}",
            allow_errors=True,
        )
        pytest.skip(f"create template failed: {tmpl_resp.status_code} {tmpl_resp.text}")
    template = tmpl_resp.json()

    yield template

    api_request(
        admin_browser,
        "DELETE",
        f"/cabling/templates/{template['id']}",
        allow_errors=True,
    )
    api_request(
        admin_browser,
        "DELETE",
        f"/cabling/topologies/{topology['id']}",
        allow_errors=True,
    )


def test_topology_template_instantiate_dialog_opens(
    admin_browser, base_url, seeded_topology_template
):
    """Clicking 'Use' on a template opens the instantiate dialog with a name input."""
    tmpl_name = seeded_topology_template["name"]
    _open_templates_page(admin_browser, base_url)
    wait = WebDriverWait(admin_browser, WAIT)
    row = wait.until(
        EC.presence_of_element_located((By.XPATH, f"//tr[.//td[contains(., '{tmpl_name}')]]"))
    )
    row.find_element(By.XPATH, ".//button[normalize-space()='Use']").click()

    # Name input renders inside the modal.
    name_input = wait.until(EC.element_to_be_clickable((By.ID, "instantiate-name")))
    assert name_input.is_displayed()

    # The role-assignment region is present even when there are no roles, the
    # component renders an explanatory message.
    body_text = admin_browser.find_element(By.TAG_NAME, "body").text
    assert "Role to device map" in body_text

    # Cancel without committing (no role assignments seeded). The page has
    # other hidden Cancel buttons (delete confirm dialog), so anchor on the
    # modal's submit button to disambiguate. Use a JS click to bypass any
    # off-screen warning for the first Cancel match.
    cancel = admin_browser.find_element(
        By.XPATH,
        "//button[normalize-space()='Create']"
        "/preceding-sibling::button[normalize-space()='Cancel']",
    )
    admin_browser.execute_script("arguments[0].click();", cancel)


def _wait_heading(driver, prefix):
    """Wait for the page's h2 whose text starts with `prefix` (the count follows it)."""
    return WebDriverWait(driver, WAIT).until(
        EC.visibility_of_element_located(
            (By.XPATH, f"//h2[starts-with(normalize-space(), '{prefix}')]")
        )
    )


def _click_link(driver, text):
    """Click the visible link whose whole text is `text`."""
    link = WebDriverWait(driver, WAIT).until(
        EC.element_to_be_clickable((By.XPATH, f"//a[normalize-space()='{text}']"))
    )
    link.click()


def test_topology_templates_page_reached_by_clicking_and_back(admin_browser, base_url):
    """Issue #1328: Topologies to Topology templates by a header link, and back."""
    admin_browser.get(f"{base_url}/topology")
    _wait_heading(admin_browser, "Topologies")

    _click_link(admin_browser, TEMPLATES_LINK)
    WebDriverWait(admin_browser, WAIT).until(EC.url_matches(r".*/topology-templates$"))
    _wait_heading(admin_browser, "Topology Templates")

    _click_link(admin_browser, BACK_LINK)
    WebDriverWait(admin_browser, WAIT).until(EC.url_matches(r".*/topology$"))
    _wait_heading(admin_browser, "Topologies")


@pytest.fixture
def source_topology(admin_browser, base_url):
    """A transient empty topology to save as a template; deleted afterwards."""
    admin_browser.get(f"{base_url}/topology")
    WebDriverWait(admin_browser, WAIT).until(EC.presence_of_element_located((By.TAG_NAME, "body")))
    name = f"e2e-tmpl-click-{uuid.uuid4().hex[:8]}"
    resp = api_request(
        admin_browser, "POST", "/cabling/topologies", json={"name": name}, allow_errors=True
    )
    if resp.status_code not in (200, 201):
        pytest.skip(f"create source topology failed: {resp.status_code}")
    topology = resp.json()
    yield topology
    api_request(admin_browser, "DELETE", f"/cabling/topologies/{topology['id']}", allow_errors=True)


def _templates_named(driver, name):
    """Every stored topology template whose name is exactly `name`."""
    found = []
    skip = 0
    while True:
        page = api_request(
            driver, "GET", "/cabling/templates", params={"skip": skip, "limit": 500}
        ).json()
        found.extend(t for t in page["items"] if t["name"] == name)
        skip += len(page["items"])
        if not page["items"] or skip >= page["total"]:
            return found


def test_save_as_template_toast_leads_to_the_new_template_and_back(
    admin_browser, base_url, source_topology
):
    """Issue #1328: save a template, get told, reach the list, get back, all by clicking.

    The topology opens from its row's name link, the template is saved from
    the editor, the toast's link opens the list, the new row is there and is
    read back through the API, and the list's link returns to Topologies.
    """
    topo_name = source_topology["name"]
    tmpl_name = f"e2e-tmpl-saved-{uuid.uuid4().hex[:8]}"
    wait = WebDriverWait(admin_browser, WAIT)
    try:
        admin_browser.get(f"{base_url}/topology")
        _wait_heading(admin_browser, "Topologies")
        _click_link(admin_browser, topo_name)
        wait.until(EC.url_contains(f"/topology/{source_topology['id']}"))

        # The editor accepts its write actions once the canvas is ready.
        save_as = wait.until(
            EC.element_to_be_clickable((By.XPATH, "//button[normalize-space()='Save as Template']"))
        )
        save_as.click()
        name_input = wait.until(EC.element_to_be_clickable((By.ID, "template-name")))
        name_input.send_keys(tmpl_name)
        form = name_input.find_element(By.XPATH, "./ancestor::form")
        form.find_element(By.XPATH, ".//button[@type='submit']").click()

        # The name sits between U+2068 and U+2069 (issue #1854).
        toast_text = f'Template "\u2068{tmpl_name}\u2069" saved.'
        toast = wait.until(
            EC.visibility_of_element_located(
                (By.XPATH, f"//*[@role='status'][contains(normalize-space(), '{toast_text}')]")
            )
        )
        toast.find_element(By.XPATH, f".//a[normalize-space()='{VIEW_TEMPLATES_LINK}']").click()

        wait.until(EC.url_matches(r".*/topology-templates$"))
        _wait_heading(admin_browser, "Topology Templates")
        wait.until(
            EC.visibility_of_element_located(
                (By.XPATH, f"//tr/td[normalize-space()='{tmpl_name}']")
            )
        )
        # API read-back: exactly one template carries the typed name.
        assert len(_templates_named(admin_browser, tmpl_name)) == 1

        _click_link(admin_browser, BACK_LINK)
        wait.until(EC.url_matches(r".*/topology$"))
        _wait_heading(admin_browser, "Topologies")
    finally:
        for template in _templates_named(admin_browser, tmpl_name):
            api_request(
                admin_browser,
                "DELETE",
                f"/cabling/templates/{template['id']}",
                allow_errors=True,
            )
