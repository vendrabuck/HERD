"""Integration tests for the secrets service against a running HERD stack (issue #39).

Covers the ADR 0003 acceptance flow end to end through the gateway: admin
create (metadata-only response), the ACL grant path (a group member with a
`manage` grant on the secret can reveal; an ungranted user cannot see it at
all), DEK rotation preserving plaintext, and the X-Internal-Token retrieval
surface.

Self-seeding per the integration-test convention: the group, membership, and
grant are created here, not by the seed script.
"""

import os
import uuid

import httpx
import pytest

pytestmark = pytest.mark.asyncio

CANARY = "integration-hunter2-canary"


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


@pytest.fixture
async def secret(admin_client):
    """A fresh secret; deleted on teardown so reruns stay clean."""
    resp = await admin_client.post(
        "/secrets/secrets",
        json={
            "name": _unique("int-secret"),
            "type": "password",
            "description": "integration test secret",
            "data": {"username": "svc", "password": CANARY},
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    yield body
    await admin_client.delete(f"/secrets/secrets/{body['id']}")


async def test_create_returns_metadata_only(secret):
    assert secret["key_version"] >= 1
    assert "data" not in secret
    assert CANARY not in str(secret)


async def test_admin_reveal_round_trips(admin_client, secret):
    resp = await admin_client.get(f"/secrets/secrets/{secret['id']}/value")
    assert resp.status_code == 200
    assert resp.json()["data"]["password"] == CANARY


async def test_duplicate_name_is_409(admin_client, secret):
    resp = await admin_client.post(
        "/secrets/secrets",
        json={"name": secret["name"], "data": {"k": "v"}},
    )
    assert resp.status_code == 409


async def test_ungranted_user_sees_nothing(user_client, secret):
    """No grant: metadata and value are both 404 (existence not confirmed)."""
    resp = await user_client.get(f"/secrets/secrets/{secret['id']}")
    assert resp.status_code == 404
    resp = await user_client.get(f"/secrets/secrets/{secret['id']}/value")
    assert resp.status_code == 404
    resp = await user_client.get("/secrets/secrets")
    assert resp.status_code == 200
    assert secret["id"] not in [s["id"] for s in resp.json()]


async def test_manage_grant_lets_a_member_reveal(admin_client, user_client, secret):
    """Group + membership + manage grant: the member can list, read, reveal."""
    me = await user_client.get("/auth/me")
    assert me.status_code == 200
    user_id = me.json()["id"]

    group_resp = await admin_client.post(
        "/auth/groups",
        json={"name": _unique("int-secret-group"), "description": "integration"},
    )
    assert group_resp.status_code in (200, 201), group_resp.text
    group_id = group_resp.json()["id"]
    add_resp = await admin_client.post(
        f"/auth/groups/{group_id}/members/bulk", json={"user_ids": [user_id]}
    )
    assert add_resp.status_code in (200, 201, 204), add_resp.text

    grant_resp = await admin_client.post(
        "/acl/grants",
        json={
            "group_id": group_id,
            "resource_type": "secret",
            "resource_id": secret["id"],
            "permission": "manage",
        },
    )
    assert grant_resp.status_code == 201, grant_resp.text

    resp = await user_client.get("/secrets/secrets")
    assert secret["id"] in [s["id"] for s in resp.json()]
    resp = await user_client.get(f"/secrets/secrets/{secret['id']}")
    assert resp.status_code == 200
    assert "data" not in resp.json()
    resp = await user_client.get(f"/secrets/secrets/{secret['id']}/value")
    assert resp.status_code == 200
    assert resp.json()["data"]["password"] == CANARY


async def test_non_admin_cannot_create_or_rotate(user_client):
    resp = await user_client.post(
        "/secrets/secrets", json={"name": _unique("nope"), "data": {"k": "v"}}
    )
    assert resp.status_code == 403
    resp = await user_client.post("/secrets/keys/rotate")
    assert resp.status_code == 403


async def test_a_refused_create_never_echoes_the_plaintext(admin_client):
    """Issue #1455, through the gateway: a create without `name` is refused before
    anything is stored, and the 422 names the missing field without sending the
    plaintext `data` back (FastAPI's default put the whole body in `input`). A lone
    surrogate in the body is a clean 422 too, never a 500: since issue #1456 the
    shared body check refuses it first, with one item at the body (OPS-VALID-6)."""
    for raw, loc in (
        (
            b'{"type": "password", "data": {"password": "' + CANARY.encode() + b'"}}',
            ["body", "name"],
        ),
        (
            b'{"data": {"password": "' + CANARY.encode() + b'\\ud800"}}',
            ["body"],
        ),
    ):
        resp = await admin_client.post(
            "/secrets/secrets", content=raw, headers={"content-type": "application/json"}
        )
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert [set(error) for error in detail] == [{"type", "loc", "msg"}] * len(detail)
        assert loc in [error["loc"] for error in detail]
        assert CANARY.encode() not in resp.content


async def test_a_lone_surrogate_in_data_is_refused_and_nothing_is_stored(admin_client, secret):
    """Issue #1456, through the gateway: a lone surrogate in a `data` value or key was
    stored with 201, and every reveal of it, the internal ones included, then answered
    500. A create or an update holding one is the shared 422 `string_unicode`; nothing
    is stored, and the existing secret still reveals its old data."""
    name = _unique("int-surrogate")
    headers = {"content-type": "application/json"}
    for data in (b'{"password": "x\\ud800"}', b'{"pa\\udfffss": "v"}'):
        created = await admin_client.post(
            "/secrets/secrets",
            content=b'{"name": "' + name.encode() + b'", "data": ' + data + b"}",
            headers=headers,
        )
        assert created.status_code == 422, created.text
        assert created.json()["detail"][0]["type"] == "string_unicode"
        updated = await admin_client.put(
            f"/secrets/secrets/{secret['id']}", content=b'{"data": ' + data + b"}", headers=headers
        )
        assert updated.status_code == 422, updated.text
    listed = await admin_client.get("/secrets/secrets")
    assert name not in [s["name"] for s in listed.json()]
    resp = await admin_client.get(f"/secrets/secrets/{secret['id']}/value")
    assert resp.json()["data"]["password"] == CANARY


async def test_rotation_preserves_plaintext(admin_client, secret):
    before = (await admin_client.get(f"/secrets/secrets/{secret['id']}")).json()["key_version"]
    rotate = await admin_client.post("/secrets/keys/rotate")
    assert rotate.status_code == 200
    assert rotate.json()["new_version"] == before + 1
    resp = await admin_client.get(f"/secrets/secrets/{secret['id']}/value")
    assert resp.json()["data"]["password"] == CANARY


async def test_internal_token_retrieval(base_url, secret):
    internal_token = os.getenv("INTERNAL_API_TOKEN")
    if not internal_token:
        pytest.skip("INTERNAL_API_TOKEN not set in this environment")
    async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=30.0) as client:
        resp = await client.get(
            f"/secrets/internal/secrets/{secret['id']}/value",
            headers={"X-Internal-Token": internal_token},
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["password"] == CANARY

        by_name = await client.get(
            f"/secrets/internal/secrets/by-name/{secret['name']}/value",
            headers={"X-Internal-Token": internal_token},
        )
        assert by_name.status_code == 200
        assert by_name.json()["id"] == secret["id"]

        denied = await client.get(
            f"/secrets/internal/secrets/{secret['id']}/value",
            headers={"X-Internal-Token": "definitely-wrong"},
        )
        assert denied.status_code == 403


async def test_managed_secret_lifecycle_through_the_internal_routes(base_url, admin_client, secret):
    """Issue #1650 (OPS-SECRET-20 to OPS-SECRET-24): a caller with the internal token
    creates a managed secret and removes it, with no admin token; a wrong or missing
    token is 403 and creates or removes nothing; the admin list shows the row with
    `managed_by`, and the admin reveal, replace, and delete refuse it with the fixed
    409; the internal delete refuses a secret its caller does not manage (the
    `secret` fixture, created by an admin) and keeps it. The internal create accepts
    only its manager's shape (a name with the signing-key prefix, OPS-SECRET-22), the
    admin create refuses that prefix (OPS-SECRET-20), and a body that is not JSON
    without the token is 403 (OPS-SECRET-24)."""
    internal_token = os.getenv("INTERNAL_API_TOKEN")
    if not internal_token:
        pytest.skip("INTERNAL_API_TOKEN not set in this environment")
    name = f"webhook-signing-key-{uuid.uuid4()}"
    body = {
        "name": name,
        "type": "token",
        "data": {"hmac_key": CANARY},
        "managed_by": "integration",
    }
    managed_id = None
    async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=30.0) as client:
        try:
            for headers in ({"X-Internal-Token": "definitely-wrong"}, {}):
                denied = await client.post("/secrets/internal/secrets", json=body, headers=headers)
                assert denied.status_code == 403, denied.text
            not_json = await client.post(
                "/secrets/internal/secrets",
                content=b"{not json",
                headers={"content-type": "application/json"},
            )
            assert not_json.status_code == 403, not_json.text
            unprefixed = await client.post(
                "/secrets/internal/secrets",
                json={**body, "name": _unique("int-managed")},
                headers={"X-Internal-Token": internal_token},
            )
            if unprefixed.status_code == 201:
                await client.delete(
                    f"/secrets/internal/secrets/{unprefixed.json()['id']}",
                    params={"managed_by": "integration"},
                    headers={"X-Internal-Token": internal_token},
                )
            assert unprefixed.status_code == 422, unprefixed.text
            reserved = await admin_client.post(
                "/secrets/secrets", json={"name": name, "type": "token", "data": {"k": "v"}}
            )
            if reserved.status_code == 201:
                await admin_client.delete(f"/secrets/secrets/{reserved.json()['id']}")
            assert reserved.status_code == 422, reserved.text
            listed = await admin_client.get("/secrets/secrets")
            assert name not in [s["name"] for s in listed.json()]

            created = await client.post(
                "/secrets/internal/secrets",
                json=body,
                headers={"X-Internal-Token": internal_token},
            )
            assert created.status_code == 201, created.text
            managed_id = created.json()["id"]
            assert created.json()["managed_by"] == "integration"
            assert CANARY not in created.text

            listed = await admin_client.get("/secrets/secrets")
            [row] = [s for s in listed.json() if s["id"] == managed_id]
            assert row["managed_by"] == "integration"
            for refused in (
                await admin_client.get(f"/secrets/secrets/{managed_id}/value"),
                await admin_client.put(
                    f"/secrets/secrets/{managed_id}", json={"data": {"hmac_key": "x"}}
                ),
                await admin_client.delete(f"/secrets/secrets/{managed_id}"),
            ):
                assert refused.status_code == 409, refused.text
                assert refused.json()["detail"] == (
                    "This secret is managed by the integration service; it can be changed "
                    "or removed only through that service"
                )
            value = await client.get(
                f"/secrets/internal/secrets/{managed_id}/value",
                headers={"X-Internal-Token": internal_token},
            )
            assert value.json()["data"] == {"hmac_key": CANARY}
            assert value.json()["managed_by"] == "integration"

            not_mine = await client.delete(
                f"/secrets/internal/secrets/{secret['id']}",
                params={"managed_by": "integration"},
                headers={"X-Internal-Token": internal_token},
            )
            assert not_mine.status_code == 409, not_mine.text
            kept = await admin_client.get(f"/secrets/secrets/{secret['id']}")
            assert kept.status_code == 200

            denied = await client.delete(
                f"/secrets/internal/secrets/{managed_id}",
                params={"managed_by": "integration"},
                headers={"X-Internal-Token": "definitely-wrong"},
            )
            assert denied.status_code == 403, denied.text
            removed = await client.delete(
                f"/secrets/internal/secrets/{managed_id}",
                params={"managed_by": "integration"},
                headers={"X-Internal-Token": internal_token},
            )
            assert removed.status_code == 204, removed.text
            managed_id = None
        finally:
            if managed_id is not None:
                await client.delete(
                    f"/secrets/internal/secrets/{managed_id}",
                    params={"managed_by": "integration"},
                    headers={"X-Internal-Token": internal_token},
                )


async def test_a_name_with_a_control_character_is_refused_and_nothing_is_stored(admin_client):
    """Issue #1703 (OPS-SECRET-1), through the gateway: a create whose name holds a
    tab, an LF, a C1 character, or U+2028 is the shared 422, one `value_error` item at
    the name with the fixed message, which never carries the name, and nothing is
    stored."""
    tag = _unique("int-name-rule")
    for name in (f"{tag}\tx", f"{tag}\n", f"\x85{tag}", f"{tag}\u2028x"):
        resp = await admin_client.post(
            "/secrets/secrets", json={"name": name, "data": {"password": CANARY}}
        )
        if resp.status_code == 201:
            await admin_client.delete(f"/secrets/secrets/{resp.json()['id']}")
        assert resp.status_code == 422, resp.text
        assert resp.json() == {
            "detail": [
                {
                    "type": "value_error",
                    "loc": ["body", "name"],
                    "msg": "Value error, name must not contain a control character",
                }
            ]
        }
        assert tag not in resp.text
        assert CANARY not in resp.text
    listed = await admin_client.get("/secrets/secrets")
    assert [s["name"] for s in listed.json() if tag in s["name"]] == []


async def test_the_read_by_name_answers_404_for_a_name_no_create_could_store(base_url):
    """Issue #1703 (OPS-SECRET-9), through the gateway with the internal token: a
    name holding a control character or U+2028, percent-encoded, or longer than 255
    characters, is the ordinary 404 `Secret not found`, never a 500 (before the
    change a NUL reached PostgreSQL, which refused it, and the read answered 500).

    The gateway forwards an encoded NUL to the service: the Traefik version pinned in
    docker-compose.yml leaves its encoded-character options at their defaults, so
    every path below, the two NUL paths included, must be the service's own 404. If a
    gateway change starts answering one of them itself, the test fails and its message
    names the layer that answered. Without the token every path is still 403
    (OPS-SECRET-24)."""
    internal_token = os.getenv("INTERNAL_API_TOKEN")
    if not internal_token:
        pytest.skip("INTERNAL_API_TOKEN not set in this environment")
    tag = uuid.uuid4().hex[:10]
    nul_paths = ["%00", f"int-{tag}%00x"]
    other_paths = [f"int-{tag}%09x", f"int-{tag}%C2%85", f"%E2%80%A8int-{tag}", "n" * 256]
    async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=30.0) as client:
        for path in nul_paths + other_paths:
            url = f"/secrets/internal/secrets/by-name/{path}/value"
            resp = await client.get(url, headers={"X-Internal-Token": internal_token})
            from_the_service = resp.headers.get("content-type", "").startswith("application/json")
            layer = "the secrets service" if from_the_service else "the gateway"
            assert resp.status_code == 404, f"{path[:20]}: {resp.status_code} from {layer}"
            assert resp.json() == {"detail": "Secret not found"}
            denied = await client.get(url, headers={"X-Internal-Token": "definitely-wrong"})
            assert denied.status_code == 403, f"{path[:20]}: {denied.status_code} from {layer}"


# The fields the Secrets page reads from every metadata answer (SecretSummary).
_PAGE_SECRET_KEYS = {
    "id",
    "name",
    "type",
    "description",
    "managed_by",
    "key_version",
    "created_by",
    "updated_by",
    "created_at",
    "updated_at",
}


async def test_the_secrets_page_calls_answer_no_secret_value(admin_client):
    """Issue #1330 (OPS-SECRET-25 to OPS-SECRET-29), through the gateway: the calls
    the Secrets page makes, in its order (create, list, edit, replace the value,
    rotate, delete), answer the shapes the page reads, and no answer holds any part of
    either value, read as text. The values are a multi-line key with trailing spaces
    and a line feed at the end, so the reveal (which the page never calls; this test
    reads it to prove what arrived) shows each was stored byte for byte. After the
    delete, the metadata read answers 404 `Secret not found`."""
    name = _unique("int-1330-page")
    first_tag, second_tag = uuid.uuid4().hex, uuid.uuid4().hex
    first = "-----BEGIN KEY-----\nAAAA" + first_tag + "\nBBBB\n-----END KEY-----\n  "
    second = "replaced-" + second_tag + "\t "
    created = await admin_client.post(
        "/secrets/secrets",
        json={"name": name, "type": "ssh_key", "data": {"private_key": first}},
    )
    assert created.status_code == 201, created.text
    secret_id = created.json()["id"]
    assert set(created.json()) == _PAGE_SECRET_KEYS
    deleted = False
    try:
        answers = [created]
        listed = await admin_client.get("/secrets/secrets")
        assert listed.status_code == 200, listed.text
        [row] = [s for s in listed.json() if s["id"] == secret_id]
        assert set(row) == _PAGE_SECRET_KEYS
        assert row["name"] == name
        assert row["managed_by"] is None
        answers.append(listed)

        edited = await admin_client.put(
            f"/secrets/secrets/{secret_id}", json={"description": "lab login"}
        )
        assert edited.status_code == 200, edited.text
        assert set(edited.json()) == _PAGE_SECRET_KEYS
        assert edited.json()["description"] == "lab login"
        answers.append(edited)
        kept = await admin_client.get(f"/secrets/secrets/{secret_id}/value")
        assert kept.json()["data"] == {"private_key": first}

        replaced = await admin_client.put(
            f"/secrets/secrets/{secret_id}", json={"data": {"password": second}}
        )
        assert replaced.status_code == 200, replaced.text
        assert set(replaced.json()) == _PAGE_SECRET_KEYS
        answers.append(replaced)
        now = await admin_client.get(f"/secrets/secrets/{secret_id}/value")
        assert now.json()["data"] == {"password": second}

        rotated = await admin_client.post("/secrets/keys/rotate")
        assert rotated.status_code == 200, rotated.text
        assert set(rotated.json()) == {"new_version", "reencrypted"}
        answers.append(rotated)
        relisted = await admin_client.get("/secrets/secrets")
        [row] = [s for s in relisted.json() if s["id"] == secret_id]
        assert row["key_version"] == rotated.json()["new_version"]
        answers.append(relisted)

        pieces = [first.strip(), second.strip(), first_tag, second_tag]
        holding = [
            (a.request.method, a.request.url.path)
            for a in answers
            if any(piece in a.text for piece in pieces)
        ]
        assert holding == [], "an answer the page reads carries a secret value"

        gone = await admin_client.delete(f"/secrets/secrets/{secret_id}")
        assert gone.status_code == 204, gone.text
        deleted = True
        after = await admin_client.get(f"/secrets/secrets/{secret_id}")
        assert after.status_code == 404, after.text
        assert after.json() == {"detail": "Secret not found"}
    finally:
        if not deleted:
            await admin_client.delete(f"/secrets/secrets/{secret_id}")
