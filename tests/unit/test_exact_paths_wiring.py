"""Every service answers each route at that route's own path only (OPS-PATH-1).

What is checked, with no stack. The services are every directory under `services/` with
an `app/main.py`, so a new one is covered without a change here. Each one's real
`app.main` is imported in a subprocess of its own (all twelve packages are named `app`)
and asked, for every HTTP route it holds and each of the route's methods, for the route's
path with one slash more at the end, or one less where the route is defined with one. The
answer is a 404 with no `Location`. Routers taken in with `include_router` are read
through the app's own table, and an app mounted inside another is asked too, since its
router has a setting of its own. A path that is a route in both forms is not asked.

The second check reads the source of the services and of `herd_common`: the only module
that names a redirect or an address of the request is single sign-on's
(`services/auth/app/routers/oidc.py`), whose addresses are paths of the web app and the
identity provider the operator configured (its own suite pins each one).

Limits. A mounted app without routes to read (a `StaticFiles` directory), a `Host` route,
and any other kind of route are refused rather than modelled; pages registered with
FastAPI's `frontend()` are not in the table and are not seen. A route that a setting adds
(execution serves no API router when it only polls; integration's test sink) is asked as
the default settings leave it. The source check reads names: a redirect answered by a
status code alone, or an address put together from a request header, is not found. Only
the app in `app/main.py` is asked, as it is before its lifespan runs. The gateway is not
modelled here; `tests/integration/test_exact_paths.py` asks a running one.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from herd_common.exact_paths import answer_exact_paths
from starlette.staticfiles import StaticFiles

from tests.unit._exact_paths_probe import ask
from tests.unit.test_api_pages_wiring import _ENV, SERVICES, SERVICES_DIR

REPO = Path(__file__).resolve().parents[2]

_ASK = """
import json
import sys

sys.path.append(sys.argv[1])
from _exact_paths_probe import ask

import app.main

# A directory without `app/__init__.py` would import another service's package.
assert app.main.__file__.startswith(sys.argv[2]), app.main.__file__
print(json.dumps(ask(app.main.app)))
"""


@lru_cache(maxsize=None)
def ask_service(service: str) -> dict:
    env = {**os.environ, **_ENV}
    env.pop("VIRTUAL_ENV", None)
    result = subprocess.run(
        [sys.executable, "-c", _ASK, str(REPO / "tests" / "unit"), str(SERVICES_DIR / service)],
        cwd=SERVICES_DIR / service,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, f"{service}: {result.stderr[-3000:]}"
    return json.loads(result.stdout.strip().splitlines()[-1])


def problems(asked: dict) -> list[str]:
    """What keeps an app from answering its routes at their own paths only."""
    return asked["problems"] + [
        f"{method} {path} answers {status}, Location {location!r}"
        for method, path, status, location in asked["answers"]
        if status != 404 or location is not None
    ]


@pytest.mark.parametrize("service", SERVICES)
def test_every_route_of_the_service_answers_at_its_own_path_only(service):
    asked = ask_service(service)
    assert problems(asked) == []
    paths = {path for _method, path, _status, _location in asked["answers"]}
    # Every service has these four and routes of its own beside them.
    assert {"/health/", "/version/", "/docs/", "/openapi.json/"} < paths


def _app(*, exact: bool = True) -> FastAPI:
    app = FastAPI()
    if exact:
        answer_exact_paths(app)
    return app


def _with_items(app: FastAPI, *paths: str) -> FastAPI:
    router = APIRouter()
    for path in paths:
        router.add_api_route(path, lambda: None, methods=["POST"])
    app.include_router(router, prefix="/things")
    return app


def _mounting(inner) -> FastAPI:
    app = _app()
    app.mount("/inner", inner)
    return app


def _mounting_on_a_router(inner) -> FastAPI:
    app, router = _app(), APIRouter()
    router.mount("/inner", inner)
    app.include_router(router)
    return app


@pytest.mark.parametrize(
    ("make", "why"),
    [
        (lambda: _with_items(_app(exact=False), "/items"), "POST /things/items/ answers 307"),
        (lambda: _with_items(_app(exact=False), "/items/"), "POST /things/items answers 307"),
        (
            lambda: _mounting(_with_items(_app(exact=False), "/items")),
            "POST /inner/things/items/ answers 307",
        ),
        (
            lambda: _mounting_on_a_router(_with_items(_app(exact=False), "/items")),
            "POST /inner/things/items/ answers 307",
        ),
        (lambda: _mounting(StaticFiles(directory=REPO / "tests")), "routes are not known"),
    ],
    ids=[
        "left-on-the-default",
        "defined-with-a-slash",
        "mounted-app",
        "mounted-on-a-router",
        "mounted-directory",
    ],
)
def test_the_check_refuses_an_app_that_answers_at_another_path_too(make, why):
    found = problems(ask(make()))
    assert any(why in problem for problem in found), found


@pytest.mark.parametrize(
    "make",
    [
        lambda: _with_items(_app(), "/items", "/{item_id}", "/{item_id}/parts/{number:int}"),
        lambda: _with_items(_app(), "/items/"),
        lambda: _with_items(_app(), "/items", "/items/"),
        lambda: _with_items(_app(), "/files/{name:path}"),
        lambda: _mounting(_with_items(_app(), "/items")),
        lambda: _mounting_on_a_router(_with_items(_app(), "/items")),
    ],
    ids=[
        "parameters",
        "defined-with-a-slash",
        "both-forms",
        "rest-of-the-path",
        "mounted-app",
        "mounted-on-a-router",
    ],
)
def test_the_check_accepts_an_app_that_answers_exact_paths(make):
    assert problems(ask(make())) == []


# --- the source ---

SINGLE_SIGN_ON = "services/auth/app/routers/oidc.py"
# A module that reads the header of an answer it was given, and sends none.
READS_AN_ANSWER = {"services/ai-orchestrator/app/services/docs_web.py": {"location"}}
_ADDRESS_NAMES = {"RedirectResponse", "url_for", "url_path_for", "base_url"}


def address_names(source: str) -> set[str]:
    """The names in `source` that a redirect or an address of the request is made with."""
    found = set()
    tree = ast.parse(source)
    # `request.url.path` and `request.url.query` hold no scheme and no host.
    parts = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr in ("path", "query")
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.alias) and node.name == "RedirectResponse":
            found.add(node.name)
        elif isinstance(node, ast.Name) and node.id == "RedirectResponse":
            found.add(node.id)
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "url"
            and isinstance(node.value, ast.Name)
            and node.value.id in ("request", "_request")
            and id(node) not in parts
        ):
            found.add("request.url")
        elif isinstance(node, ast.Attribute) and node.attr in _ADDRESS_NAMES:
            found.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.lower() == "location":
                found.add("location")
    return found


def test_only_single_sign_on_answers_with_a_redirect():
    files = [*SERVICES_DIR.glob("*/app/**/*.py"), *SERVICES_DIR.glob("common/herd_common/**/*.py")]
    assert len(files) > 300
    named = {}
    for file in files:
        if names := address_names(file.read_text()):
            named[str(file.relative_to(REPO))] = names
    assert named == {SINGLE_SIGN_ON: {"RedirectResponse"}, **READS_AN_ANSWER}


@pytest.mark.parametrize(
    ("source", "names"),
    [
        ("from fastapi.responses import RedirectResponse as R", {"RedirectResponse"}),
        ("x = str(request.url) + '?page=2'", {"request.url"}),
        ("x = request.url.replace(query='page=2')", {"request.url"}),
        ("x = request.url.path", set()),
        ("return_ = RedirectResponse('/x')", {"RedirectResponse"}),
        ("x = responses.RedirectResponse('/x')", {"RedirectResponse"}),
        ("x = request.url_for('read')", {"url_for"}),
        ("x = str(request.base_url) + 'x'", {"base_url"}),
        ("x = Response(status_code=201, headers={'Location': y})", {"location"}),
        ("x = settings.ai_base_url", set()),
    ],
)
def test_the_source_check_reads_these_forms(source, names):
    assert address_names(source) == names
