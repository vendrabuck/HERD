"""Integration tests for auth flows against a running HERD stack."""

import uuid

import pytest

pytestmark = pytest.mark.asyncio


async def test_register_login_refresh_logout(admin_client, base_url):
    """Full auth lifecycle: register, login, access protected endpoint, refresh, logout."""
    import httpx

    email = f"inttest-{uuid.uuid4().hex[:8]}@herd.example"
    username = f"inttest-{uuid.uuid4().hex[:8]}"
    password = "integration-test-password"

    async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=30.0) as client:
        # Register
        reg_resp = await client.post(
            "/auth/register",
            json={"email": email, "username": username, "password": password},
        )
        assert reg_resp.status_code == 201

        # Login
        login_resp = await client.post(
            "/auth/login",
            json={"email": email, "password": password},
        )
        assert login_resp.status_code == 200
        tokens = login_resp.json()
        access_token = tokens["access_token"]
        refresh_token = tokens["refresh_token"]

        # Access protected endpoint
        me_resp = await client.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert me_resp.status_code == 200
        assert me_resp.json()["email"] == email

        # Refresh token
        refresh_resp = await client.post(
            "/auth/refresh",
            json={"refresh_token": refresh_token},
        )
        assert refresh_resp.status_code == 200
        assert refresh_resp.json()["access_token"]
        new_refresh = refresh_resp.json()["refresh_token"]

        # Logout
        logout_resp = await client.post(
            "/auth/logout",
            json={"refresh_token": new_refresh},
        )
        assert logout_resp.status_code == 204

        # Refresh after logout should fail
        retry_resp = await client.post(
            "/auth/refresh",
            json={"refresh_token": new_refresh},
        )
        assert retry_resp.status_code == 401


async def test_role_guarded_endpoint_returns_403(user_client):
    """Regular user cannot access admin-only endpoints."""
    resp = await user_client.get("/inventory/templates")
    # Templates listing is read-only (should succeed)
    assert resp.status_code == 200

    # Try to create a template (admin-only)
    resp = await user_client.post(
        "/inventory/templates",
        json={
            "name": "Unauthorized Template",
            "sections": [
                {
                    "name": "Config",
                    "fields": [
                        {"key": "model", "label": "Model", "type": "string"},
                    ],
                }
            ],
        },
    )
    assert resp.status_code == 403


async def test_unauthenticated_returns_401(base_url):
    """No token returns 401 on protected endpoints."""
    import httpx

    async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=30.0) as client:
        resp = await client.get("/auth/me")
        assert resp.status_code in (401, 403)


async def test_register_with_a_non_ascii_email_is_422_through_the_gateway(base_url):
    """Issue #1400 through Traefik (IAM-REG-2): an email whose stored form would hold a
    character outside ASCII, a Cyrillic look-alike or a punycode domain that `EmailStr`
    decodes, answers the pinned 422 with no submitted value in the body. Validation runs
    before the route's mode check, so the answer is the same on a local- or LDAP-mode
    stack."""
    import httpx

    expected = {
        "type": "value_error",
        "loc": ["body", "email"],
        "msg": "Value error, Email must contain only ASCII characters",
    }
    async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=30.0) as client:
        for email in ("\u0430scii-refused@herd.example", "ascii-refused@xn--bcher-kva.example"):
            resp = await client.post(
                "/auth/register",
                json={"email": email, "username": "ascii-refused", "password": "password123"},
            )
            assert resp.status_code == 422, resp.text
            assert resp.json() == {"detail": [expected]}
            assert "ascii-refused" not in resp.text


async def test_register_with_a_refused_password_is_422_through_the_gateway(base_url):
    """Issue #1426 through Traefik: a lone surrogate and a NUL in the password,
    sent as raw JSON escapes, reach auth unchanged and answer 422 (not 500), with
    no submitted value in the body. Validation runs before the route's mode check,
    so the answer is the same on a local- or LDAP-mode stack, and nothing is created.
    The surrogate is refused by the shared body check before the schema runs, with one
    item at `["body"]` that does not name the field (OPS-VALID-6); the NUL is auth's own
    validator, which names the password field."""
    import httpx

    headers = {"content-type": "application/json"}
    cases = {
        "\\ud800": ("string_unicode", ["body"], None),
        "\\u0000": (
            "value_error",
            ["body", "password"],
            "Value error, Password must not contain a NUL character",
        ),
    }
    async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=30.0) as client:
        for escape, (error_type, loc, msg) in cases.items():
            body = (
                '{"email": "refused-pw@herd.example", "username": "refused-pw", '
                '"password": "abcdefg' + escape + '"}'
            ).encode()
            resp = await client.post("/auth/register", content=body, headers=headers)
            assert resp.status_code == 422, resp.text
            (error,) = resp.json()["detail"]
            assert (error["type"], error["loc"]) == (error_type, loc)
            assert set(error) == {"type", "loc", "msg"}
            if msg is not None:
                assert error["msg"] == msg
            assert "abcdefg" not in resp.text


async def test_an_api_token_expiring_in_the_past_is_refused_and_a_future_one_exchanges(
    admin_client, base_url
):
    """Issue #1735 through Traefik (IAM-APITOK-5): a create whose `expires_at` is already
    past answers 422 at the field and writes no token, while one an hour ahead is created
    and exchanges. An hour on either side keeps the answer clear of any skew between the
    test host and the stack."""
    from datetime import datetime, timedelta, timezone

    import httpx

    me = await admin_client.get("/auth/me")
    assert me.status_code == 200, me.text
    principal_id = me.json()["id"]
    name = f"expiry-{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)

    refused = await admin_client.post(
        "/auth/tokens",
        json={
            "name": name,
            "principal_id": principal_id,
            "role": "user",
            "expires_at": (now - timedelta(hours=1)).isoformat(),
        },
    )
    assert refused.status_code == 422, refused.text
    assert [(e["loc"], e["msg"]) for e in refused.json()["detail"]] == [
        (["body", "expires_at"], "expires_at must be in the future")
    ]
    listed = await admin_client.get("/auth/tokens")
    assert listed.status_code == 200, listed.text
    assert [t for t in listed.json() if t["name"] == name] == []

    token_id = None
    try:
        created = await admin_client.post(
            "/auth/tokens",
            json={
                "name": name,
                "principal_id": principal_id,
                "role": "user",
                "expires_at": (now + timedelta(hours=1)).isoformat(),
            },
        )
        assert created.status_code == 201, created.text
        token_id = created.json()["id"]
        async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=30.0) as anon:
            exchanged = await anon.post(
                "/auth/tokens/exchange", json={"token": created.json()["token"]}
            )
        assert exchanged.status_code == 200, exchanged.text
    finally:
        if token_id:
            await admin_client.delete(f"/auth/tokens/{token_id}")
