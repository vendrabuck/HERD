"""Every acl route that names a permission or a resource type takes the same values and
refuses any other with the same 422 (issue #1852, IAM-ACL-1, IAM-ACL-11).

The check routes (`POST /check`, `POST /internal/check`, `POST /check/batch`) and the
grant create (`POST /grants`) take the two values in their bodies; the resource list
(`GET /resources`) takes them as query parameters. Before #1852 the resource list took
both as free text, so a permission or a type no grant can hold answered 200 with an
empty list ("you can access nothing") where the check routes answered 422 ("your
request is wrong").

The space is every route crossed with every accepted value (each one answers through
the grant it names) and with each refused value of either parameter (each one answers
exactly one 422 item whose message is the check routes' wording). The refused values
sit one edit away from an accepted one: a case change, a space before or after, a
plural, an empty string, and the other parameter's values. Both parameters refused at
once answer one item each, the resource type first. A NUL character is refused as
`text_holds_nul` first on the resource list (IAM-ACL-15, `test_request_text_nul.py`).

`test_every_permission_and_type_parameter_takes_the_one_check` walks every route's
request and fails on a parameter or a body field named `permission` or
`resource_type` that does not carry the ONE check, `one_of_permissions` or
`one_of_resource_types` from `app/schemas/grant.py`, as an `AfterValidator`; a check
written as a `field_validator`, or as code in the route, does not count. The admin's
grant list filter (`GET /grants?resource_type=`) is the one exemption, with its
reason in `EXEMPT`.
"""

import typing
import uuid
from typing import Annotated

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.grant import ResourceGrant
from app.routers.grants import bearer_scheme, get_current_user_payload, require_admin
from app.schemas.grant import (
    VALID_PERMISSIONS,
    VALID_RESOURCE_TYPES,
    one_of_permissions,
    one_of_resource_types,
)
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from pydantic import AfterValidator, BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

engine = create_async_engine(TEST_DATABASE_URL, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

INTERNAL_TOKEN = "test-internal-token-1852"  # noqa: S105

USER_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
GROUP = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
RESOURCE = uuid.UUID("00000000-0000-4000-8000-0000000000b1")

# The accepted values, written out so that a change to either set fails here first.
PERMISSIONS = ["manage", "view"]
RESOURCE_TYPES = ["device", "reservation", "secret", "topology"]

PERMISSION_REFUSAL = "Value error, permission must be one of: manage, view"
RESOURCE_TYPE_REFUSAL = (
    "Value error, resource_type must be one of: device, reservation, secret, topology"
)

# Each refused value is one edit away from an accepted one, or an accepted value of
# the other parameter.
REFUSED_PERMISSIONS = ["edit", "", "View", "MANAGE", " view", "manage ", "views", "device"]
REFUSED_RESOURCE_TYPES = [
    "switch",
    "",
    "Device",
    "TOPOLOGY",
    " device",
    "secret ",
    "devices",
    "view",
]

ROUTES = ["POST /check", "POST /internal/check", "POST /check/batch", "GET /resources"]
# The grant create takes the same two values (IAM-ACL-1); it is the admin's route.
ROUTES_AND_GRANT_CREATE = [*ROUTES, "POST /grants"]


def test_the_accepted_values_are_the_two_sets():
    assert sorted(VALID_PERMISSIONS) == PERMISSIONS
    assert sorted(VALID_RESOURCE_TYPES) == RESOURCE_TYPES


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def db():
    async with SessionLocal() as session:
        yield session


async def _override_get_db():
    async with SessionLocal() as session:
        yield session


def _admin_payload():
    return {"sub": str(USER_ID), "role": "admin"}


def _credentials():
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials="test-token")


@pytest.fixture
async def client(monkeypatch):
    """The real app, the caller in `GROUP` on both group routes, as an admin asking
    about their own `sub` (so `POST /grants` is reachable and IAM-ACL-8 never answers)."""

    async def resolve_groups(*_args, **_kwargs):
        return [GROUP]

    monkeypatch.setattr("app.routers.grants.fetch_user_groups", resolve_groups)
    monkeypatch.setattr("app.routers.internal.fetch_user_groups_internal", resolve_groups)
    monkeypatch.setattr("app.routers.internal.settings.internal_api_token", INTERNAL_TOKEN)
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = _admin_payload
    app.dependency_overrides[require_admin] = _admin_payload
    app.dependency_overrides[bearer_scheme] = _credentials
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _send(client, route: str, resource_type: str, permission: str):
    """Ask `route` about `RESOURCE` with the two values, the way its callers send them."""
    method, path = route.split(" ")
    if method == "GET":
        params = {"user_id": str(USER_ID), "resource_type": resource_type, "permission": permission}
        return await client.get(path, params=params)
    body = {"resource_type": resource_type, "permission": permission}
    if path == "/grants":
        body |= {"group_id": str(GROUP), "resource_id": str(RESOURCE)}
    elif path == "/check/batch":
        body |= {"user_id": str(USER_ID), "resource_ids": [str(RESOURCE)]}
    else:
        body |= {"user_id": str(USER_ID), "resource_id": str(RESOURCE)}
    return await client.post(path, json=body, headers={"X-Internal-Token": INTERNAL_TOKEN})


def _where(route: str) -> str:
    return "query" if route.startswith("GET ") else "body"


async def _grant_count(db) -> int:
    return (await db.execute(select(func.count()).select_from(ResourceGrant))).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", PERMISSIONS)
@pytest.mark.parametrize("resource_type", RESOURCE_TYPES)
@pytest.mark.parametrize("route", ROUTES)
async def test_each_route_answers_each_accepted_value_through_its_grant(
    db, client, route, resource_type, permission
):
    grant = ResourceGrant(
        group_id=GROUP, resource_type=resource_type, resource_id=RESOURCE, permission=permission
    )
    db.add(grant)
    await db.commit()
    resp = await _send(client, route, resource_type, permission)
    assert resp.status_code == 200, resp.text
    if route == "GET /resources":
        assert resp.json() == [{"resource_type": resource_type, "resource_id": str(RESOURCE)}]
    elif route == "POST /check/batch":
        assert resp.json() == {"results": {str(RESOURCE): True}}
    else:
        data = resp.json()
        assert data["allowed"] is True
        assert [(g["id"], g["resource_type"], g["permission"]) for g in data["grants"]] == [
            (str(grant.id), resource_type, permission)
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", PERMISSIONS)
@pytest.mark.parametrize("resource_type", RESOURCE_TYPES)
async def test_grant_create_stores_each_accepted_value(db, client, resource_type, permission):
    resp = await _send(client, "POST /grants", resource_type, permission)
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert (data["resource_type"], data["permission"]) == (resource_type, permission)
    assert await _grant_count(db) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", REFUSED_PERMISSIONS)
@pytest.mark.parametrize("route", ROUTES_AND_GRANT_CREATE)
async def test_each_route_refuses_a_permission_outside_the_set(db, client, route, permission):
    resp = await _send(client, route, "device", permission)
    assert (resp.status_code, resp.json()) == (
        422,
        {
            "detail": [
                {
                    "type": "value_error",
                    "loc": [_where(route), "permission"],
                    "msg": PERMISSION_REFUSAL,
                }
            ]
        },
    )
    assert await _grant_count(db) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("resource_type", REFUSED_RESOURCE_TYPES)
@pytest.mark.parametrize("route", ROUTES_AND_GRANT_CREATE)
async def test_each_route_refuses_a_resource_type_outside_the_set(db, client, route, resource_type):
    resp = await _send(client, route, resource_type, "view")
    assert (resp.status_code, resp.json()) == (
        422,
        {
            "detail": [
                {
                    "type": "value_error",
                    "loc": [_where(route), "resource_type"],
                    "msg": RESOURCE_TYPE_REFUSAL,
                }
            ]
        },
    )
    assert await _grant_count(db) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES_AND_GRANT_CREATE)
async def test_each_route_refuses_both_values_with_one_item_each(db, client, route):
    resp = await _send(client, route, "switch", "edit")
    where = _where(route)
    assert (resp.status_code, resp.json()) == (
        422,
        {
            "detail": [
                {
                    "type": "value_error",
                    "loc": [where, "resource_type"],
                    "msg": RESOURCE_TYPE_REFUSAL,
                },
                {"type": "value_error", "loc": [where, "permission"], "msg": PERMISSION_REFUSAL},
            ]
        },
    )
    assert await _grant_count(db) == 0


# --- the one check on every parameter ---

CHECKS = {"permission": one_of_permissions, "resource_type": one_of_resource_types}

# Parameters named like one of the two that do not take the check, each with the reason.
EXEMPT = {
    "GET /grants query resource_type": (
        "the admin's grant list filter: a type no grant holds lists no grants, which is "
        "the true answer of a filter (IAM-ACL-6)"
    ),
}


def _after_validators(annotation, metadata=()) -> list:
    """The functions of every `AfterValidator` on `annotation` and in `metadata`,
    through `Annotated` and `Optional`."""
    found = [item.func for item in metadata if isinstance(item, AfterValidator)]
    if typing.get_origin(annotation) is Annotated:
        found += _after_validators(typing.get_args(annotation)[0], annotation.__metadata__)
    elif typing.get_args(annotation):
        for arg in typing.get_args(annotation):
            found += _after_validators(arg)
    return found


def _named_parameters() -> dict[str, list]:
    """Every request parameter or body field named `permission` or `resource_type`,
    by `METHOD /path where name`, with the validator functions it carries."""
    found: dict[str, list] = {}
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        if not isinstance(route, APIRoute):
            continue
        label = f"{','.join(sorted(context.methods or ()))} {context.path}"
        stack = [route.dependant]
        while stack:
            dependant = stack.pop()
            stack.extend(dependant.dependencies)
            for param in dependant.query_params:
                if param.alias in CHECKS:
                    info = param.field_info
                    found[f"{label} query {param.alias}"] = _after_validators(
                        info.annotation, info.metadata
                    )
            for param in dependant.body_params:
                model = param.field_info.annotation
                if not (isinstance(model, type) and issubclass(model, BaseModel)):
                    continue
                for name, field in model.model_fields.items():
                    if name in CHECKS:
                        found[f"{label} body {name}"] = _after_validators(
                            field.annotation, field.metadata
                        )
    return found


def test_every_permission_and_type_parameter_takes_the_one_check():
    found = _named_parameters()
    unchecked = {
        key
        for key, validators in found.items()
        if CHECKS[key.rsplit(" ", 1)[1]] not in validators and key not in EXEMPT
    }
    assert unchecked == set()
    assert set(EXEMPT) <= set(found)
    # The walk saw what the route tests above send.
    assert {
        "POST /check body permission",
        "POST /internal/check body resource_type",
        "POST /check/batch body permission",
        "POST /grants body resource_type",
        "GET /resources query permission",
        "GET /resources query resource_type",
    } <= set(found)
