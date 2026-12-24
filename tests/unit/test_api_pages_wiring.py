"""Every service's API pages load its description through the gateway (issue #2335, OPS-DOCS-1).

The gateway cuts a service's public prefix off the path before the service sees the
request, so a page that names its description by a path from the root of the host
(`/openapi.json`, FastAPI's own form) sends the browser to the web app instead.

What is checked, with no stack. The routers are read from the labels in
`docker-compose.yml`, with its overlays merged by
`tests/unit/test_gateway_security_headers.py`; `Gateway` then answers which service gets
an address and with which path. The services are every directory under `services/` with
an `app/main.py`. Each one's real `app.main` is imported in a subprocess of its own (all
twelve packages are named `app`) and answers its two pages, its description, and
`/health`. For each service, under its public prefix:

- the address the Swagger UI page and the ReDoc page name for the description, resolved
  as a browser resolves it (against the page's own address), is one the gateway sends to
  that same service, at the path that answers the description with that app's title;
- the description's one `servers` address, resolved against the description's own
  address, is the service's public prefix, so "Try it out" for `GET /health` calls a
  path the gateway sends to that service's `/health`.

Both directions of the pairing are checked: a service directory with no router, and an
API router whose compose service is no service directory, each fail, so a new service
is covered without a change here.

Limits: a router rule other than one bare PathPrefix, a router without exactly one
strip-prefix middleware for the same prefix, a router with a `service` option, and a
router on a container without `traefik.enable=true` are refused rather than modelled; a
router's priority and entry points are not read. The page is read as text, its script is
not run; `tests/e2e/test_api_page_playwright.py` runs one in a browser. What Traefik does
is read from its labels here, and asked of a running gateway by
`tests/integration/test_api_pages.py`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import pytest

from tests.unit.test_gateway_security_headers import (
    COMPOSE_FILES,
    CSP_SERVICE,
    _load_compose,
    label_middlewares,
    label_routers,
    merge_services,
)

REPO = Path(__file__).resolve().parents[2]
SERVICES_DIR = REPO / "services"
SERVICES = sorted(p.parent.parent.name for p in SERVICES_DIR.glob("*/app/main.py"))
ORIGIN = "https://herd.test"

_PATH_PREFIX = re.compile(r"PathPrefix\(`(/[^`]*)`\)")
_SWAGGER_ADDRESS = re.compile(r"""\burl:\s*['"]([^'"]*)['"]""")
_REDOC_ADDRESS = re.compile(r"""\bspec-url="([^"]*)\"""")

_ENV = {
    "DATABASE_URL": "postgresql+asyncpg://dummy:dummy@dummy-host:5432/dummy",
    "SECRET_KEY": "dummy-test-secret-key-not-real-0123456789abcdef",
    "HERD_CONFIG_FILE": "/nonexistent/herd-config.json",
}

_ASK = """
import json

from starlette.testclient import TestClient

from app.main import app

client = TestClient(app, follow_redirects=False)
answers = {}
for path in (app.docs_url, app.redoc_url, app.openapi_url, "/health"):
    answer = client.get(path)
    answers[path] = [answer.status_code, answer.headers["content-type"], answer.text]
print(
    json.dumps(
        {
            "title": app.title,
            "swagger": app.docs_url,
            "redoc": app.redoc_url,
            "description": app.openapi_url,
            "answers": answers,
        }
    )
)
"""


class Gateway:
    """The label routers of the compose files: which service answers an address."""

    def __init__(self, services: dict[str, dict]):
        middlewares = label_middlewares(services)
        self.prefixes: dict[str, str] = {}
        self.problems: list[str] = []
        for name, router in label_routers(services).items():
            rule = _PATH_PREFIX.fullmatch(router.get("rule", ""))
            if rule is None:
                self.problems.append(f"router {name!r} has a rule this test does not model")
                continue
            prefix, service = rule.group(1), router["compose_service"]
            if service in self.prefixes:
                self.problems.append(f"service {service!r} has more than one router")
            self.prefixes[service] = prefix
            if "service" in router:
                self.problems.append(f"router {name!r} names the Traefik service it sends to")
            if str(services[service]["labels"].get("traefik.enable")).lower() != "true":
                self.problems.append(f"router {name!r} is on a container Traefik does not read")
            if service == CSP_SERVICE:
                continue
            strips = [
                middlewares.get(m.strip().removesuffix("@docker"), {}).get("stripprefix.prefixes")
                for m in router.get("middlewares", "").split(",")
            ]
            if strips != [prefix]:
                self.problems.append(f"router {name!r} matches {prefix!r} and strips {strips!r}")

    def route(self, address: str) -> tuple[str, str]:
        """(compose service, path the service sees): the longest matching prefix wins."""
        parts = urlsplit(address)
        assert f"{parts.scheme}://{parts.netloc}" == ORIGIN, f"{address} is on another host"
        prefix, service = max(
            (prefix, service)
            for service, prefix in self.prefixes.items()
            if parts.path.startswith(prefix)
        )
        if service == CSP_SERVICE:
            return service, parts.path
        rest = parts.path.removeprefix(prefix)
        return service, rest if rest.startswith("/") else f"/{rest}"


@lru_cache(maxsize=1)
def gateway() -> Gateway:
    return Gateway(merge_services([(name, _load_compose(name)) for name in COMPOSE_FILES]))


@lru_cache(maxsize=None)
def ask(service: str) -> dict:
    env = {**os.environ, **_ENV}
    env.pop("VIRTUAL_ENV", None)
    result = subprocess.run(
        [sys.executable, "-c", _ASK],
        cwd=SERVICES_DIR / service,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, f"{service}: {result.stderr[-3000:]}"
    return json.loads(result.stdout.strip().splitlines()[-1])


def description_problem(
    gw: Gateway, service: str, app: dict, page: str, address: str
) -> str | None:
    """Why a browser on `page` does not get `service`'s description from `address`."""
    page_address = ORIGIN + gw.prefixes[service] + app[page]
    loaded = urljoin(page_address, address)
    to_service, path = gw.route(loaded)
    if to_service != service:
        return f"{page_address} loads {loaded}, which the gateway sends to {to_service}"
    if path not in app["answers"]:
        return f"{page_address} loads {loaded}, which is not the description's address"
    status, content_type, body = app["answers"][path]
    if status != 200 or content_type != "application/json":
        return f"{loaded} answers {status} {content_type}"
    if json.loads(body).get("info", {}).get("title") != app["title"]:
        return f"{loaded} is not the description of {app['title']!r}"
    return None


def test_every_service_has_one_plain_router_and_every_api_router_a_service():
    assert gateway().problems == []
    assert set(gateway().prefixes) == set(SERVICES) | {CSP_SERVICE}
    assert len(SERVICES) >= 12


@pytest.mark.parametrize("service", SERVICES)
@pytest.mark.parametrize(
    ("page", "address_in"),
    [("swagger", _SWAGGER_ADDRESS), ("redoc", _REDOC_ADDRESS)],
    ids=["swagger", "redoc"],
)
def test_the_page_loads_the_services_own_description(service, page, address_in):
    app = ask(service)
    status, content_type, body = app["answers"][app[page]]
    assert (status, content_type) == (200, "text/html; charset=utf-8")
    addresses = address_in.findall(body)
    assert len(addresses) == 1, addresses
    assert description_problem(gateway(), service, app, page, addresses[0]) is None


@pytest.mark.parametrize("service", SERVICES)
def test_the_described_server_is_the_services_public_prefix(service):
    app = ask(service)
    prefix = gateway().prefixes[service]
    description = json.loads(app["answers"][app["description"]][2])
    assert len(description["servers"]) == 1
    server = urljoin(ORIGIN + prefix + app["description"], description["servers"][0]["url"])
    # Swagger UI cuts one trailing slash off the server and appends the route's path.
    assert server.removesuffix("/") == ORIGIN + prefix
    assert "/health" in description["paths"]
    to_service, path = gateway().route(server.removesuffix("/") + "/health")
    assert (to_service, path) == (service, "/health")
    assert app["answers"][path][0] == 200


@pytest.mark.parametrize(
    ("address", "why"),
    [
        ("/openapi.json", "sends to frontend"),
        ("../openapi.json", "sends to frontend"),
        ("/api/auth/openapi.json", "sends to auth"),
        ("./health", "is not the description of"),
        ("./missing.json", "is not the description's address"),
    ],
)
def test_the_check_refuses_an_address_that_misses_the_description(address, why):
    problem = description_problem(gateway(), "inventory", ask("inventory"), "swagger", address)
    assert problem is not None and why in problem


@pytest.mark.parametrize(
    "address", ["openapi.json", "./openapi.json", "/api/inventory/openapi.json"]
)
def test_the_check_accepts_every_address_that_reaches_the_description(address):
    assert description_problem(gateway(), "inventory", ask("inventory"), "swagger", address) is None
