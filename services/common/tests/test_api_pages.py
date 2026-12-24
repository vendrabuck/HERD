"""The API pages every service registers (herd_common.api_pages, issue #2335, OPS-DOCS-1).

The probe app is served the way the gateway serves a service: under a prefix that is cut
off before the app sees the path, at two different prefixes and at none.
tests/unit/test_api_pages_wiring.py does the same for each real service.
"""

import re
from urllib.parse import urljoin

import pytest
from fastapi import FastAPI
from herd_common.api_pages import add_api_pages
from starlette.testclient import TestClient

PREFIXES = ("", "/api/probe", "/deeper/api/probe")


def _probe() -> FastAPI:
    app = FastAPI(title="Probe", version="1", openapi_url=None)
    add_api_pages(app)

    @app.get("/items")
    async def items() -> list[str]:
        return ["one"]

    return app


class _StrippingGateway:
    """An ASGI app that serves `app` under `prefix`, cutting it off, and 404 elsewhere."""

    def __init__(self, app, prefix: str):
        self.app, self.prefix = app, prefix

    async def __call__(self, scope, receive, send):
        path = scope["path"]
        inside = path.startswith(f"{self.prefix}/")
        path = path.removeprefix(self.prefix) if inside else "/outside-the-prefix"
        await self.app({**scope, "path": path, "raw_path": path.encode()}, receive, send)


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize(
    ("page", "address_in"),
    [("docs_url", r"\burl: '([^']*)'"), ("redoc_url", r'spec-url="([^"]*)"')],
)
def test_a_page_names_a_description_that_answers_under_any_prefix(prefix, page, address_in):
    app = _probe()
    client = TestClient(_StrippingGateway(app, prefix), base_url="https://herd.test")
    page_address = f"https://herd.test{prefix}{getattr(app, page)}"
    html = client.get(page_address)
    assert html.status_code == 200
    [address] = re.findall(address_in, html.text)
    description = client.get(urljoin(page_address, address))
    assert description.status_code == 200
    assert description.json()["info"]["title"] == "Probe"

    [server] = description.json()["servers"]
    base = urljoin(str(description.request.url), server["url"]).removesuffix("/")
    assert base == f"https://herd.test{prefix}"
    assert client.get(f"{base}/items").json() == ["one"]


def test_the_page_names_no_oauth2_redirect_from_the_root_of_the_host():
    """FastAPI's page builds one as origin + path, which the gateway sends elsewhere."""
    assert "oauth2RedirectUrl" not in TestClient(_probe()).get(_probe().docs_url).text


def test_only_the_served_description_carries_the_server_entry():
    app = _probe()
    served = TestClient(app).get(app.openapi_url).json()
    assert served.pop("servers") == [{"url": "."}]
    assert "servers" not in app.openapi()
    assert served == app.openapi()


def test_the_same_paths_answer_as_on_a_plain_fastapi_app():
    """GET and HEAD at FastAPI's own four paths; other methods are 405; none is described."""
    plain, app = FastAPI(title="Probe", version="1"), _probe()
    paths = [plain.openapi_url, plain.docs_url, plain.redoc_url]
    paths.append(plain.swagger_ui_oauth2_redirect_url)
    assert paths == [
        app.openapi_url,
        app.docs_url,
        app.redoc_url,
        app.swagger_ui_oauth2_redirect_url,
    ]
    for path in paths:
        for method in ("GET", "HEAD", "POST"):
            before = TestClient(plain).request(method, path)
            after = TestClient(app).request(method, path)
            assert after.status_code == before.status_code, (method, path)
            assert after.headers["content-type"] == before.headers["content-type"]
    assert list(app.openapi()["paths"]) == ["/items"]


def test_an_app_that_registered_fastapis_own_pages_is_refused():
    """Its pages were registered first and would answer, so the call must not pass."""
    with pytest.raises(RuntimeError, match=r"FastAPI\(openapi_url=None\)"):
        add_api_pages(FastAPI(title="Probe", version="1"))
