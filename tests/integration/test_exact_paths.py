"""A route answers at its own path only, through the gateway (OPS-PATH-1, OPS-PATH-3).

For each service, reads its own description and asks every route it lists, with each of the
route's methods and without signing in, at the route's path with one slash more at its
end: the service answers its JSON 404 with no `Location`. The reservations collection,
whose route is the service's root, answers with and without the slash. The static form of
the same check, against the real apps with no stack, is
`tests/unit/test_exact_paths_wiring.py`.
"""

import re

import httpx
import pytest

from tests.integration.test_api_pages import TITLES

NOT_FOUND = {"detail": "Not Found"}
METHODS = {"get", "post", "put", "patch", "delete"}


def _filled(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "00000000-0000-4000-8000-000000000000", path)


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", sorted(TITLES))
async def test_a_path_with_a_slash_more_is_a_404_at_that_path(base_url, prefix):
    async with httpx.AsyncClient(verify=False, timeout=30.0, follow_redirects=False) as client:
        description = (await client.get(f"{base_url}/{prefix}/openapi.json")).json()
        asked = 0
        for path, item in description["paths"].items():
            # A route defined at both forms answers at both.
            if path.endswith("/") or f"{path}/" in description["paths"]:
                continue
            for method in sorted(METHODS & set(item)):
                address = f"{base_url}/{prefix}{_filled(path)}/"
                body = {"json": {}} if method in ("post", "put", "patch") else {}
                answer = await client.request(method.upper(), address, **body)
                assert answer.status_code == 404, (method, address, answer.status_code)
                assert answer.json() == NOT_FOUND, (method, address)
                assert "location" not in answer.headers
                asked += 1
        assert asked >= 2, "no route was asked"


@pytest.mark.asyncio
@pytest.mark.parametrize("slash", ["", "/"], ids=["without", "with"])
async def test_the_reservations_collection_answers_with_and_without_the_slash(
    base_url, admin_token, slash
):
    headers = {"Authorization": f"Bearer {admin_token}"}
    address = f"{base_url}/reservations{slash}"
    async with httpx.AsyncClient(verify=False, timeout=30.0, follow_redirects=False) as client:
        listed = await client.get(address, headers=headers, params={"limit": 1})
        refused = await client.post(address, headers=headers, json={})
    assert listed.status_code == 200
    assert {"items", "total"} <= set(listed.json())
    # The create route read the body: every required field is missing from it.
    assert refused.status_code == 422
    assert {tuple(e["loc"]) for e in refused.json()["detail"]} >= {("body", "start_time")}


@pytest.mark.asyncio
async def test_the_web_apps_directory_redirect_names_a_path_alone(base_url):
    origin = base_url.rsplit("/api", 1)[0]
    async with httpx.AsyncClient(verify=False, timeout=30.0, follow_redirects=False) as client:
        answer = await client.get(f"{origin}/assets")
    assert (answer.status_code, answer.headers["location"]) == (301, "/assets/")
