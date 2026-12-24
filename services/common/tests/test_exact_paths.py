"""The exact-path setting every service calls (herd_common.exact_paths, OPS-PATH-1).

tests/unit/test_exact_paths_wiring.py asks every route of each real service.
"""

import pytest
from fastapi import APIRouter, FastAPI
from herd_common.exact_paths import answer_exact_paths
from starlette.testclient import TestClient

BODY = {"name": "one"}


def _probe() -> FastAPI:
    app = FastAPI()
    answer_exact_paths(app)
    router = APIRouter(prefix="/items")

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @router.post("")
    async def create(item: dict) -> dict:
        return item

    @router.get("/{item_id}")
    async def read(item_id: str) -> dict:
        return {"id": item_id}

    @router.put("/{item_id}/state/")
    async def replace(item_id: str, item: dict) -> dict:
        return {"id": item_id, **item}

    # Taken in after the call, as every service does.
    app.include_router(router)
    return app


@pytest.mark.parametrize(
    ("method", "path", "answer"),
    [
        ("GET", "/health", {"status": "ok"}),
        ("POST", "/items", BODY),
        ("GET", "/items/7", {"id": "7"}),
        ("PUT", "/items/7/state/", {"id": "7", **BODY}),
    ],
)
def test_a_route_answers_at_its_own_path_and_nowhere_else(method, path, answer):
    client = TestClient(_probe(), follow_redirects=False)
    body = {"json": BODY} if method in ("POST", "PUT") else {}
    exact = client.request(method, path, **body)
    assert (exact.status_code, exact.json()) == (200, answer)

    forms = [path.rstrip("/")] if path.endswith("/") else [f"{path}/", f"{path}//"]
    for form in forms:
        other = client.request(method, form, **body)
        assert (other.status_code, other.json()) == (404, {"detail": "Not Found"}), form
        assert "location" not in other.headers


def test_a_route_defined_at_both_forms_answers_at_both():
    app = _probe()

    @app.post("/both")
    @app.post("/both/")
    async def both(item: dict) -> dict:
        return item

    client = TestClient(app, follow_redirects=False)
    for path in ("/both", "/both/"):
        answer = client.post(path, json=BODY)
        assert (answer.status_code, answer.json()) == (200, BODY)


def test_another_method_on_a_route_stays_a_405():
    answer = TestClient(_probe()).delete("/health")
    assert (answer.status_code, answer.headers["allow"]) == (405, "GET")
