"""Playwright e2e test for a service's API page (issue #2335, OPS-DOCS-1).

Opens the inventory service's Swagger UI page through the gateway, without signing in,
and checks that it lists the service's routes and that "Try it out" on `GET /health`
calls the service at its public prefix. One service is enough here:
tests/integration/test_api_pages.py follows the page of every service, and all of them
register one shared page.

The page loads its script from a public host (cdn.jsdelivr.net), so on a host that
cannot reach it the test skips and says so; the skip is marked seeded_skip_ok, because
no seed can provide the internet. Any other failure of the page is a failure.

Mutates nothing. Needs a running stack (`make test-e2e` or `make test-e2e-seeded`).
"""

import re
from urllib.parse import urljoin

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL

PREFIX = f"{HOST_BASE_URL}/api/inventory"


def _skip_unless_the_script_host_answers() -> None:
    """Skip when the public host of the page's script cannot be reached from here."""
    html = httpx.get(f"{PREFIX}/docs", verify=False, timeout=10.0)
    assert html.status_code == 200, html.text[:200]
    [script] = re.findall(r'<script src="([^"]+)"', html.text)
    script = urljoin(f"{PREFIX}/docs", script)
    try:
        answer = httpx.get(script, timeout=15.0, follow_redirects=True)
    except httpx.TransportError as exc:
        pytest.skip(f"the API page's script host cannot be reached: {script}: {type(exc).__name__}")
    # The host answered: a 404 means the page names a script that is gone, a real defect.
    assert answer.status_code == 200, (script, answer.status_code)


@pytest.mark.seeded_skip_ok("the API page's script comes from a public host; no seed provides it")
def test_the_api_page_lists_routes_and_calls_them_at_the_public_prefix(pw_page):
    _skip_unless_the_script_host_answers()

    with pw_page.expect_response(re.compile(r"/openapi\.json$")) as loaded:
        pw_page.goto(f"{PREFIX}/docs")
    assert loaded.value.url == f"{PREFIX}/openapi.json"
    assert loaded.value.json()["info"]["title"] == "HERD Inventory Service"

    expect(pw_page.get_by_role("heading", name="HERD Inventory Service")).to_be_visible()
    expect(pw_page.locator(".opblock").first).to_be_visible()
    expect(pw_page.get_by_text("Failed to load API definition")).to_have_count(0)

    health = pw_page.locator(".opblock-get").filter(has=pw_page.locator('[data-path="/health"]'))
    expect(health).to_have_count(1)
    health.locator(".opblock-summary-control").click()
    health.get_by_role("button", name="Try it out").click()
    with pw_page.expect_response(re.compile(r"/health$")) as called:
        health.get_by_role("button", name="Execute").click()
    assert called.value.url == f"{PREFIX}/health"
    assert called.value.json() == {"status": "ok", "service": "inventory"}
