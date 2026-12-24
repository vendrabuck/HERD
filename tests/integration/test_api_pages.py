"""Every service's API pages load its description through the gateway (issue #2335, OPS-DOCS-1).

For each service, reads its Swagger UI page and its ReDoc page through the gateway
without signing in, follows the address the page names for the description the way a
browser does (against the page's own address), and gets that service's description as
JSON; then calls `GET /health` at the address the description's `servers` entry gives,
which is what "Try it out" on the page calls. The static form of the same check, against
the labels in `docker-compose.yml`, is `tests/unit/test_api_pages_wiring.py`. The page's
script is not run here, so no public host is needed;
`tests/e2e/test_api_page_playwright.py` runs it.
"""

import re
from urllib.parse import urljoin

import httpx
import pytest

# The public prefix of each service's router in docker-compose.yml (below /api), with the
# title of its description. tests/unit/test_api_pages_wiring.py reads the prefixes from
# the labels, so a service missing here is still covered there.
TITLES = {
    "acl": "HERD ACL Service",
    "ai": "HERD AI Orchestrator Service",
    "auth": "HERD Auth Service",
    "cabling": "HERD Cabling Service",
    "config": "HERD Config Service",
    "execution": "HERD Execution Service",
    "inventory": "HERD Inventory Service",
    "notifications": "HERD Notifications Service",
    "reservations": "HERD Reservations Service",
    "secrets": "HERD Secrets Service",
    "user-profile": "HERD User Profile Service",
    "v1": "HERD API v1",
}

PAGES = {"/docs": r"""\burl:\s*['"]([^'"]*)['"]""", "/redoc": r'\bspec-url="([^"]*)"'}


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", sorted(TITLES))
@pytest.mark.parametrize("page", sorted(PAGES))
async def test_the_page_loads_its_services_description(base_url, prefix, page):
    async with httpx.AsyncClient(verify=False, timeout=10.0, follow_redirects=False) as client:
        html = await client.get(f"{base_url}/{prefix}{page}")
        assert html.status_code == 200, html.text[:200]
        assert html.headers["content-type"].startswith("text/html")
        addresses = re.findall(PAGES[page], html.text)
        assert len(addresses) == 1, addresses

        description = await client.get(urljoin(str(html.request.url), addresses[0]))
        assert description.status_code == 200, (addresses[0], description.text[:200])
        assert description.headers["content-type"] == "application/json", description.text[:200]
        document = description.json()
        assert document["info"]["title"] == TITLES[prefix]

        assert len(document["servers"]) == 1
        server = urljoin(str(description.request.url), document["servers"][0]["url"])
        health = await client.get(server.removesuffix("/") + "/health")
        assert health.status_code == 200, (server, health.text[:200])
        assert health.json()["status"] == "ok"
        assert str(health.request.url) == f"{base_url}/{prefix}/health"
