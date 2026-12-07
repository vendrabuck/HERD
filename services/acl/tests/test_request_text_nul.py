"""Every request string the ACL service takes is classified, and each one compared with
a text column refuses a NUL character (issue #1764, IAM-ACL-15).

PostgreSQL refuses a NUL in a bound text value (SQLSTATE 22021), in a WHERE clause as
much as in a write; SQLite takes one, so these unit tests pin the refusal at the request
parameter. `CLASSIFICATION` is the space: the walk over the app's routes
(`herd_common.column_text.request_text_fields`) must find exactly these leaves, and each
leaf classified as bound for a text or jsonb column must carry the refusal. Every
`String(n)` column of the models is named by a leaf written to it or exempt
(`COLUMN_EXEMPTIONS`, issue #1803); the grant's two columns are written from fixed
sets, whose longest member is held to the column.
"""

import uuid

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.grant import ResourceGrant
from app.routers.grants import bearer_scheme, get_current_user_payload, require_admin
from app.schemas.grant import VALID_PERMISSIONS, VALID_RESOURCE_TYPES
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.column_text import (
    COMPARED_WITH_TEXT,
    FIXED_SET,
    classification_problems,
    column_coverage_problems,
    nul_text_refusal,
    request_text_fields,
    written_to,
)
from httpx import ASGITransport, AsyncClient

_RESOURCE_TYPE = (FIXED_SET, "VALID_RESOURCE_TYPES, refused by the schema's validator")
_PERMISSION = (FIXED_SET, "VALID_PERMISSIONS, refused by the schema's validator")
CLASSIFICATION = {
    "GrantCreateRequest.resource_type": written_to(
        ResourceGrant.resource_type,
        kind=FIXED_SET,
        held_to=max(map(len, VALID_RESOURCE_TYPES)),
        note="VALID_RESOURCE_TYPES, refused by the schema's validator",
    ),
    "GrantCreateRequest.permission": written_to(
        ResourceGrant.permission,
        kind=FIXED_SET,
        held_to=max(map(len, VALID_PERMISSIONS)),
        note="VALID_PERMISSIONS, refused by the schema's validator",
    ),
    "CheckRequest.resource_type": _RESOURCE_TYPE,
    "CheckRequest.permission": _PERMISSION,
    "BatchCheckRequest.resource_type": _RESOURCE_TYPE,
    "BatchCheckRequest.permission": _PERMISSION,
    "GET /grants query resource_type": (COMPARED_WITH_TEXT, "resource_grants.resource_type"),
    "GET /resources query resource_type": (
        COMPARED_WITH_TEXT,
        "resource_grants.resource_type",
    ),
    "GET /resources query permission": (COMPARED_WITH_TEXT, "resource_grants.permission"),
}


# The `String(n)` columns no request string is written to, each with the reason.
COLUMN_EXEMPTIONS: dict[str, str] = {}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


def test_every_string_column_is_written_by_a_classified_leaf_or_exempt():
    assert column_coverage_problems(Base.metadata, CLASSIFICATION, COLUMN_EXEMPTIONS) == []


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
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("query", name))
