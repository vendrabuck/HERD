"""Every request string the ACL service takes is classified, and each one compared with
a text column refuses a NUL character (issue #1764, IAM-ACL-15).

PostgreSQL refuses a NUL in a bound text value (SQLSTATE 22021), in a WHERE clause as
much as in a write; SQLite takes one, so these unit tests pin the refusal at the request
parameter. `CLASSIFICATION` is the space: the walk over the app's routes
(`herd_common.column_text.request_text_fields`) must find exactly these leaves, and each
leaf classified as bound for a text or jsonb column must carry the refusal.
"""

import uuid

import pytest
from app.database import get_db
from app.main import app
from app.routers.grants import bearer_scheme, get_current_user_payload, require_admin
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.column_text import (
    FIXED_SET,
    NUL_TEXT_MESSAGE,
    NUL_TEXT_TYPE,
    TEXT_COLUMN,
    classification_problems,
    request_text_fields,
)
from httpx import ASGITransport, AsyncClient

_RESOURCE_TYPE = (FIXED_SET, "VALID_RESOURCE_TYPES, refused by the schema's validator")
_PERMISSION = (FIXED_SET, "VALID_PERMISSIONS, refused by the schema's validator")
CLASSIFICATION = {
    "GrantCreateRequest.resource_type": _RESOURCE_TYPE,
    "GrantCreateRequest.permission": _PERMISSION,
    "CheckRequest.resource_type": _RESOURCE_TYPE,
    "CheckRequest.permission": _PERMISSION,
    "BatchCheckRequest.resource_type": _RESOURCE_TYPE,
    "BatchCheckRequest.permission": _PERMISSION,
    "GET /grants query resource_type": (TEXT_COLUMN, "compared with resource_grants.resource_type"),
    "GET /resources query resource_type": (
        TEXT_COLUMN,
        "compared with resource_grants.resource_type",
    ),
    "GET /resources query permission": (TEXT_COLUMN, "compared with resource_grants.permission"),
}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


USER_ID = uuid.uuid4()


async def _no_db():
    # A refused request never reaches the route, so it never uses a session.
    yield None


@pytest.fixture
async def admin_client():
    payload = {"sub": str(USER_ID), "role": "admin"}
    app.dependency_overrides[get_db] = _no_db
    app.dependency_overrides[get_current_user_payload] = lambda: payload
    app.dependency_overrides[require_admin] = lambda: payload
    app.dependency_overrides[bearer_scheme] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="test-token"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest.mark.parametrize("text", ["\x00", "device\x00", "\x00device"])
@pytest.mark.parametrize(
    ("path", "params", "name"),
    [
        ("/grants", {"resource_type": "{text}"}, "resource_type"),
        (
            "/resources",
            {"user_id": str(USER_ID), "resource_type": "{text}", "permission": "view"},
            "resource_type",
        ),
        (
            "/resources",
            {"user_id": str(USER_ID), "resource_type": "device", "permission": "{text}"},
            "permission",
        ),
    ],
    ids=["grants-resource_type", "resources-resource_type", "resources-permission"],
)
async def test_a_filter_holding_a_nul_is_a_422_naming_it(admin_client, text, path, params, name):
    sent = {key: (text if value == "{text}" else value) for key, value in params.items()}
    resp = await admin_client.get(path, params=sent)
    assert resp.status_code == 422, resp.text
    assert [(e["type"], e["loc"], e["msg"]) for e in resp.json()["detail"]] == [
        (NUL_TEXT_TYPE, ["query", name], NUL_TEXT_MESSAGE)
    ]
