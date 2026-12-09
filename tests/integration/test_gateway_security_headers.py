"""The gateway sends the browser security headers on every router (issue #1332, OPS-GUARD-15).

Every router on the websecure entry point answers with `X-Content-Type-Options:
nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: same-origin`; the frontend
router alone adds the `Content-Security-Policy` that `infra/traefik/dynamic.yml`
declares; no answer carries `Strict-Transport-Security`. The static guard
`tests/unit/test_gateway_security_headers.py` pins the configuration; this module
reads what Traefik actually sends, through the gateway, without signing in.

Each API router is reached at its service's `/health`, which must answer 200 so the
request is known to have taken that router and not fallen through to the frontend's
catch-all (whose 503 carries the policy). An unauthenticated read of a signed-in route
(a bearer token that fails verification, so a 401) shows the headers ride an error
answer too. The frontend router is read at `/`, at two page routes the SPA falls back
for, and at a static file, each of which nginx (`frontend/nginx.conf`) answers 200, and
at an `/api` path no service owns, which no API router's prefix matches, so it falls
through to the frontend router and nginx's `/api/` catch-all answers its JSON 503
(issue #1320). Each path's status is pinned, so a page that answers an error cannot
pass as one that carries the headers.
"""

from pathlib import Path

import httpx
import pytest
import yaml

DYNAMIC = Path(__file__).resolve().parents[2] / "infra" / "traefik" / "dynamic.yml"
EXPECTED_CSP = yaml.safe_load(DYNAMIC.read_text())["http"]["middlewares"]["frontend-csp"][
    "headers"
]["contentSecurityPolicy"]

BASELINE = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "same-origin",
}

# One path per API router (the label rules in docker-compose.yml), at its /health.
API_HEALTH_PATHS = (
    "/api/config/health",
    "/api/auth/health",
    "/api/inventory/health",
    "/api/reservations/health",
    "/api/v1/health",
    "/api/secrets/health",
    "/api/acl/health",
    "/api/user-profile/health",
    "/api/notifications/health",
    "/api/cabling/health",
    "/api/execution/health",
    "/api/ai/health",
)

# Each frontend path with the status nginx answers it with.
FRONTEND_PATHS = {
    "/": 200,
    "/login": 200,
    "/admin/drivers": 200,
    "/herd.svg": 200,
    "/api/no-such-service-1332/x": 503,
}


def _origin(base_url: str) -> str:
    return base_url.rsplit("/api", 1)[0]


async def _get(url: str, headers: dict[str, str] | None = None) -> httpx.Response:
    async with httpx.AsyncClient(verify=False, timeout=10.0, follow_redirects=False) as client:
        return await client.get(url, headers=headers)


def _assert_baseline(resp: httpx.Response) -> None:
    for name, value in BASELINE.items():
        assert resp.headers.get_list(name) == [value], (name, resp.headers.get_list(name))
    assert "strict-transport-security" not in resp.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("path", API_HEALTH_PATHS)
async def test_every_api_router_sends_the_baseline_and_no_policy(base_url, path):
    resp = await _get(f"{_origin(base_url)}{path}")
    assert resp.status_code == 200, (path, resp.status_code, resp.text[:200])
    _assert_baseline(resp)
    assert "content-security-policy" not in resp.headers


@pytest.mark.asyncio
async def test_an_error_answer_from_an_api_router_carries_the_baseline(base_url):
    # A token that fails verification is a 401 from the service (as in
    # test_jwt_forwarding.py), so the answer is the service's own error.
    resp = await _get(
        f"{base_url}/inventory/devices/00000000-0000-0000-0000-000000000000",
        headers={"Authorization": "Bearer not.a.real.jwt"},
    )
    assert resp.status_code == 401, resp.text
    _assert_baseline(resp)
    assert "content-security-policy" not in resp.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(FRONTEND_PATHS))
async def test_the_frontend_router_sends_the_baseline_and_the_policy(base_url, path):
    resp = await _get(f"{_origin(base_url)}{path}")
    assert resp.status_code == FRONTEND_PATHS[path], (path, resp.status_code)
    _assert_baseline(resp)
    assert resp.headers.get_list("content-security-policy") == [EXPECTED_CSP]
