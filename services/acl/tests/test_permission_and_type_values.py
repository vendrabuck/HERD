"""Every acl route that names a permission or a resource type takes the same values and
refuses any other with the same 422 (issue #1852, IAM-ACL-1, IAM-ACL-6, IAM-ACL-11).

The check routes (`POST /check`, `POST /internal/check`, `POST /check/batch`) and the
grant create (`POST /grants`) take the two values in their bodies; the resource list
(`GET /resources`) takes both as query parameters, and the admin's grant list
(`GET /grants`) takes a resource type as an optional filter. Before #1852 the resource
list and the grant list filter took them as free text, so a permission or a type no
grant can hold answered 200 with an empty list where the check routes answered 422.

The space is every route crossed with every accepted value (each one answers through
the grant it names) and with each refused value of either parameter (each one answers
exactly one 422 item whose message is the check routes' wording, and reaches neither
the group lookup nor a query: every downstream function the routes call is recorded,
and a refused request records none). The refused values sit one edit away from an
accepted one: a case change, a space before or after, a plural, an empty string, and
the other parameter's values. Both parameters refused at once answer one item each,
the resource type first. A value that is not a string (a number, null, a list, an
object) in a body answers the string check's 422, never the set's. A NUL character in
a query value is refused as `text_holds_nul` alone (IAM-ACL-15).

`test_every_permission_and_type_parameter_takes_the_one_check` walks every route of
the app. It reports each place a request names `permission` or `resource_type`
(compared after lower-casing and turning `-` into `_`, so the header `Resource-Type`
counts):

- a path, query, header, or cookie parameter, by its name or its alias, in the route
  or in any dependency it declares, and every field of a model such a parameter takes,
  at any depth;
- a body: a scalar body by its name or alias, and every field of every model the body
  holds, whether the body is a model, a list of models, or the model FastAPI builds
  around embedded parameters (`Body(embed=True)`, several body parameters, a
  dependency's body), at any depth through nested models, lists, unions, and dicts,
  each model walked once on a path so a model that holds itself ends the walk.

A model field counts by its name, its `alias`, and its `validation_alias` (a string,
or each string of an `AliasChoices` or an `AliasPath`).

Each place must carry the ONE check, `one_of_permissions` or `one_of_resource_types`
from `app/schemas/grant.py`, as an `AfterValidator` in its own annotation or metadata
(through `Annotated`, `Optional`, and container types); a check written as a
`field_validator`, in another validator class, or as code in the route does not
count. A body a route reads by hand (`await request.json()`) is not walked. `EXEMPT`
names a place that need not carry the check, keyed by exactly
`METHOD /path where name` (a nested field's name is its dotted path from the top,
`inner.permission`); an entry the walk does not find, or one whose place carries
the check, fails as stale. The shape tests below add a route of each shape to a scratch
app and show the walk reports it unguarded and passes its guarded twin.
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
    Permission,
    ResourceType,
    one_of_permissions,
    one_of_resource_types,
)
from fastapi import Body, Cookie, Depends, FastAPI, Header, Path, Query
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.column_text import nul_text_refusal
from httpx import ASGITransport, AsyncClient
from pydantic import AfterValidator, AliasChoices, AliasPath, BaseModel, Field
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

BODY_ROUTES = ["POST /check", "POST /internal/check", "POST /check/batch", "POST /grants"]
ROUTES = ["POST /check", "POST /internal/check", "POST /check/batch", "GET /resources"]
# The grant create takes the same two values (IAM-ACL-1); it is the admin's route.
ROUTES_AND_GRANT_CREATE = [*ROUTES, "POST /grants"]
# The admin's grant list takes a resource type only, as an optional filter (IAM-ACL-6).
RESOURCE_TYPE_ROUTES = [*ROUTES_AND_GRANT_CREATE, "GET /grants"]

# What each route calls past the request check, in order, when it answers.
DOWNSTREAM = {
    "POST /check": ["fetch_user_groups", "check_permission"],
    "POST /internal/check": ["fetch_user_groups_internal", "check_permission"],
    "POST /check/batch": ["fetch_user_groups", "batch_check"],
    "GET /resources": ["fetch_user_groups", "get_accessible_resources"],
    "POST /grants": ["create_grant"],
    "GET /grants": ["list_grants"],
}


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
def calls() -> list[str]:
    """The downstream functions the routes called, in order."""
    return []


@pytest.fixture
async def client(monkeypatch, calls):
    """The real app, the caller in `GROUP` on both group routes, as an admin asking
    about their own `sub` (so `POST /grants` is reachable and IAM-ACL-8 never answers).
    Every function a route calls past the request check records its name in `calls`;
    the group lookups answer `[GROUP]`, the rest run as they are."""

    def groups(name):
        async def resolve(*_args, **_kwargs):
            calls.append(name)
            return [GROUP]

        return resolve

    def spy(module, name):
        real = getattr(module, name)

        async def recorded(*args, **kwargs):
            calls.append(name)
            return await real(*args, **kwargs)

        monkeypatch.setattr(module, name, recorded)

    import app.routers.grants as grants_router
    import app.routers.internal as internal_router

    monkeypatch.setattr(grants_router, "fetch_user_groups", groups("fetch_user_groups"))
    monkeypatch.setattr(
        internal_router, "fetch_user_groups_internal", groups("fetch_user_groups_internal")
    )
    for name in ("check_permission", "batch_check", "create_grant"):
        spy(grants_router, name)
    for name in ("get_accessible_resources", "list_grants"):
        spy(grants_router, name)
    spy(internal_router, "check_permission")
    monkeypatch.setattr(internal_router.settings, "internal_api_token", INTERNAL_TOKEN)
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = _admin_payload
    app.dependency_overrides[require_admin] = _admin_payload
    app.dependency_overrides[bearer_scheme] = _credentials
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _send(client, route: str, resource_type, permission=None):
    """Ask `route` about `RESOURCE` with the two values, the way its callers send them.
    The grant list takes the resource type only."""
    method, path = route.split(" ")
    if route == "GET /grants":
        return await client.get(path, params={"resource_type": resource_type})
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
    db, client, calls, route, resource_type, permission
):
    grant = ResourceGrant(
        group_id=GROUP, resource_type=resource_type, resource_id=RESOURCE, permission=permission
    )
    db.add(grant)
    await db.commit()
    resp = await _send(client, route, resource_type, permission)
    assert resp.status_code == 200, resp.text
    assert calls == DOWNSTREAM[route]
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
async def test_grant_create_stores_each_accepted_value(
    db, client, calls, resource_type, permission
):
    resp = await _send(client, "POST /grants", resource_type, permission)
    assert resp.status_code == 201, resp.text
    assert calls == DOWNSTREAM["POST /grants"]
    data = resp.json()
    assert (data["resource_type"], data["permission"]) == (resource_type, permission)
    assert await _grant_count(db) == 1


async def _one_grant_of_each_type(db) -> dict[str, str]:
    grants = {
        resource_type: ResourceGrant(
            group_id=GROUP, resource_type=resource_type, resource_id=RESOURCE, permission="view"
        )
        for resource_type in RESOURCE_TYPES
    }
    db.add_all(grants.values())
    await db.commit()
    return {resource_type: str(grant.id) for resource_type, grant in grants.items()}


@pytest.mark.asyncio
@pytest.mark.parametrize("resource_type", RESOURCE_TYPES)
async def test_grant_list_filters_by_each_accepted_type(db, client, calls, resource_type):
    ids = await _one_grant_of_each_type(db)
    resp = await _send(client, "GET /grants", resource_type)
    assert resp.status_code == 200, resp.text
    assert calls == DOWNSTREAM["GET /grants"]
    data = resp.json()
    assert data["total"] == 1
    assert [(g["id"], g["resource_type"]) for g in data["items"]] == [
        (ids[resource_type], resource_type)
    ]


@pytest.mark.asyncio
async def test_grant_list_without_a_type_filter_lists_every_type(db, client, calls):
    ids = await _one_grant_of_each_type(db)
    resp = await client.get("/grants")
    assert resp.status_code == 200, resp.text
    assert calls == DOWNSTREAM["GET /grants"]
    data = resp.json()
    assert data["total"] == len(RESOURCE_TYPES)
    assert sorted((g["resource_type"], g["id"]) for g in data["items"]) == sorted(
        (resource_type, grant_id) for resource_type, grant_id in ids.items()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", REFUSED_PERMISSIONS)
@pytest.mark.parametrize("route", ROUTES_AND_GRANT_CREATE)
async def test_each_route_refuses_a_permission_outside_the_set(
    db, client, calls, route, permission
):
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
    assert calls == []
    assert await _grant_count(db) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("resource_type", REFUSED_RESOURCE_TYPES)
@pytest.mark.parametrize("route", RESOURCE_TYPE_ROUTES)
async def test_each_route_refuses_a_resource_type_outside_the_set(
    db, client, calls, route, resource_type
):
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
    assert calls == []
    assert await _grant_count(db) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES_AND_GRANT_CREATE)
async def test_each_route_refuses_both_values_with_one_item_each(db, client, calls, route):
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
    assert calls == []
    assert await _grant_count(db) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 1, None, ["view"], [], {"permission": "view"}, {}])
@pytest.mark.parametrize("name", ["resource_type", "permission"])
@pytest.mark.parametrize("route", BODY_ROUTES)
async def test_each_body_route_refuses_a_value_that_is_not_a_string(
    db, client, calls, route, name, value
):
    """The set check runs after the string check: a number, null, a list, or an object
    answers the string check's one item, never the set's message or a 500."""
    values = {"resource_type": "device", "permission": "view"} | {name: value}
    resp = await _send(client, route, values["resource_type"], values["permission"])
    assert (resp.status_code, resp.json()) == (
        422,
        {
            "detail": [
                {
                    "type": "string_type",
                    "loc": ["body", name],
                    "msg": "Input should be a valid string",
                }
            ]
        },
    )
    assert calls == []
    assert await _grant_count(db) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["\x00", "switch\x00", "device\x00"])
@pytest.mark.parametrize(
    ("route", "name"),
    [
        ("GET /resources", "resource_type"),
        ("GET /resources", "permission"),
        ("GET /grants", "resource_type"),
    ],
)
async def test_each_query_route_refuses_a_nul_as_text_holds_nul_alone(
    client, calls, route, name, value
):
    """The NUL refusal (IAM-ACL-15) answers first and alone, inside the set or not."""
    values = {"resource_type": "device", "permission": "view"} | {name: value}
    resp = await _send(client, route, values["resource_type"], values["permission"])
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("query", name))
    assert calls == []


# --- the one check on every parameter ---

CHECKS = {"permission": one_of_permissions, "resource_type": one_of_resource_types}

# Places named like one of the two that need not carry the check, each with the
# reason, keyed by exactly `METHOD /path where name`. None today: the admin's grant
# list filter took the check under #1852 (IAM-ACL-6).
EXEMPT: dict[str, str] = {}


def _after_validators(annotation, metadata=()) -> list:
    """The functions of every `AfterValidator` on `annotation` and in `metadata`,
    through `Annotated`, `Optional`, and container types."""
    found = [item.func for item in metadata if isinstance(item, AfterValidator)]
    if typing.get_origin(annotation) is Annotated:
        found += _after_validators(typing.get_args(annotation)[0], annotation.__metadata__)
    elif typing.get_args(annotation):
        for arg in typing.get_args(annotation):
            found += _after_validators(arg)
    return found


def _models_in(annotation) -> list[type[BaseModel]]:
    """Every model `annotation` holds, through `Annotated`, unions, and containers."""
    if (
        isinstance(annotation, type)
        and not typing.get_args(annotation)
        and issubclass(annotation, BaseModel)
    ):
        return [annotation]
    return [model for arg in typing.get_args(annotation) for model in _models_in(arg)]


def _wire(name: str) -> str:
    return name.lower().replace("-", "_")


def _alias_names(alias) -> list[str]:
    if isinstance(alias, str):
        return [alias]
    if isinstance(alias, AliasChoices):
        return [name for choice in alias.choices for name in _alias_names(choice)]
    if isinstance(alias, AliasPath):
        return [step for step in alias.path if isinstance(step, str)]
    return []


def _record(found, key_prefix, names, annotation, metadata) -> None:
    for name in sorted({_wire(n) for n in names} & CHECKS.keys()):
        found[f"{key_prefix}{name}"] = (name, _after_validators(annotation, metadata))


def _walk_model(found, key_prefix, model, ancestors) -> None:
    if model in ancestors:
        return
    for name, field in model.model_fields.items():
        names = [name, *_alias_names(field.alias), *_alias_names(field.validation_alias)]
        _record(found, key_prefix, names, field.annotation, field.metadata)
        for inner in _models_in(field.annotation):
            step = _wire(field.alias or name)
            _walk_model(found, f"{key_prefix}{step}.", inner, ancestors | {model})


def _named_parameters(target: FastAPI) -> dict[str, tuple[str, list]]:
    """Every place a request to `target` names `permission` or `resource_type`, by
    `METHOD /path where name`, with the check it must carry and the validator
    functions it does carry (see the module docstring for what the walk covers)."""
    found: dict[str, tuple[str, list]] = {}
    for context in iter_route_contexts(target.routes):
        route = context.original_route
        if not isinstance(route, APIRoute):
            continue
        label = f"{','.join(sorted(context.methods or ()))} {context.path}"
        stack = [route.dependant]
        while stack:
            dependant = stack.pop()
            stack.extend(dependant.dependencies)
            for where, params in (
                ("path", dependant.path_params),
                ("query", dependant.query_params),
                ("header", dependant.header_params),
                ("cookie", dependant.cookie_params),
            ):
                for param in params:
                    info = param.field_info
                    prefix = f"{label} {where} "
                    names = [param.name, param.alias]
                    _record(found, prefix, names, info.annotation, info.metadata)
                    for model in _models_in(info.annotation):
                        _walk_model(found, prefix, model, frozenset())
        # The body as the route validates it: one model, a list of models, the model
        # FastAPI builds around embedded parameters (a dependency's included), or a
        # scalar.
        body = route.body_field
        if body is None:
            continue
        info = body.field_info
        models = _models_in(info.annotation)
        for model in models:
            _walk_model(found, f"{label} body ", model, frozenset())
        if not models:
            names = [body.name, body.alias]
            _record(found, f"{label} body ", names, info.annotation, info.metadata)
    return found


def _problems(found, exempt) -> tuple[set[str], set[str]]:
    """The places that miss their check and are not exempt, and the stale exemptions:
    an entry the walk does not find, or one whose place carries the check."""
    unchecked = {
        key
        for key, (name, validators) in found.items()
        if CHECKS[name] not in validators and key not in exempt
    }
    stale = {key for key in exempt if key not in found or CHECKS[found[key][0]] in found[key][1]}
    return unchecked, stale


def test_every_permission_and_type_parameter_takes_the_one_check():
    found = _named_parameters(app)
    assert _problems(found, EXEMPT) == (set(), set())
    # The walk saw what the route tests above send, and nothing else.
    assert set(found) == {
        "POST /check body permission",
        "POST /check body resource_type",
        "POST /internal/check body permission",
        "POST /internal/check body resource_type",
        "POST /check/batch body permission",
        "POST /check/batch body resource_type",
        "POST /grants body permission",
        "POST /grants body resource_type",
        "GET /resources query permission",
        "GET /resources query resource_type",
        "GET /grants query resource_type",
    }


# --- the walk sees every shape (each route added to a scratch app) ---


def _shape_routes(perm, rtype) -> dict[str, tuple[str, typing.Callable[[FastAPI], None]]]:
    """One scratch route per shape, its values typed `perm` and `rtype`: `str` for the
    unguarded shape, `Permission` and `ResourceType` for its guarded twin."""

    def nested_model(target):
        class Inner(BaseModel):
            permission: perm

        class Outer(BaseModel):
            inner: Inner

        @target.post("/shape")
        def route(body: Outer): ...

    def list_of_models_in_a_model(target):
        class Inner(BaseModel):
            resource_type: rtype

        class Outer(BaseModel):
            items: list[Inner]

        @target.post("/shape")
        def route(body: Outer): ...

    def three_deep_optional_and_dict(target):
        class C(BaseModel):
            permission: perm

        class B(BaseModel):
            c: dict[str, C]

        class A(BaseModel):
            b: B | None = None

        @target.post("/shape")
        def route(body: A): ...

    def model_that_holds_itself(target):
        class Node(BaseModel):
            permission: perm
            child: "Node | None" = None

        Node.model_rebuild(_types_namespace={"Node": Node})

        @target.post("/shape")
        def route(body: Node): ...

    def field_aliased_to_the_name(target):
        class Body_(BaseModel):
            wanted: perm = Field(alias="permission")

        @target.post("/shape")
        def route(body: Body_): ...

    def field_with_a_validation_alias(target):
        class Body_(BaseModel):
            kind: rtype = Field(validation_alias=AliasChoices("kind", "resource_type"))

        @target.post("/shape")
        def route(body: Body_): ...

    def scalar_body(target):
        @target.post("/shape")
        def route(permission: Annotated[perm, Body()]): ...

    def embedded_scalar_body(target):
        @target.post("/shape")
        def route(permission: Annotated[perm, Body(embed=True)]): ...

    def scalar_body_in_a_dependency(target):
        def dependency(resource_type: Annotated[rtype, Body(embed=True)]):
            return resource_type

        @target.post("/shape")
        def route(_=Depends(dependency)): ...

    def list_of_models_body(target):
        class Item(BaseModel):
            permission: perm

        @target.post("/shape")
        def route(body: list[Item]): ...

    def path_parameter(target):
        @target.get("/shape/{permission}")
        def route(permission: Annotated[perm, Path()]): ...

    def header_parameter(target):
        @target.get("/shape")
        def route(resource_type: Annotated[rtype, Header()] = "device"): ...

    def header_aliased_to_the_name(target):
        @target.get("/shape")
        def route(kind: Annotated[rtype, Header(alias="Resource-Type")] = "device"): ...

    def cookie_parameter(target):
        @target.get("/shape")
        def route(permission: Annotated[perm, Cookie()] = "view"): ...

    def query_parameter_in_a_dependency(target):
        def dependency(permission: Annotated[perm, Query()]):
            return permission

        @target.get("/shape")
        def route(_=Depends(dependency)): ...

    def query_parameter_model(target):
        class Filters(BaseModel):
            resource_type: rtype

        @target.get("/shape")
        def route(filters: Annotated[Filters, Query()]): ...

    shapes = {
        nested_model: "POST /shape body inner.permission",
        list_of_models_in_a_model: "POST /shape body items.resource_type",
        three_deep_optional_and_dict: "POST /shape body b.c.permission",
        model_that_holds_itself: "POST /shape body permission",
        field_aliased_to_the_name: "POST /shape body permission",
        field_with_a_validation_alias: "POST /shape body resource_type",
        scalar_body: "POST /shape body permission",
        embedded_scalar_body: "POST /shape body permission",
        scalar_body_in_a_dependency: "POST /shape body resource_type",
        list_of_models_body: "POST /shape body permission",
        path_parameter: "GET /shape/{permission} path permission",
        header_parameter: "GET /shape header resource_type",
        header_aliased_to_the_name: "GET /shape header resource_type",
        cookie_parameter: "GET /shape cookie permission",
        query_parameter_in_a_dependency: "GET /shape query permission",
        query_parameter_model: "GET /shape query resource_type",
    }
    return {build.__name__: (place, build) for build, place in shapes.items()}


# Each shape by name, with the place the walk must report for it.
SHAPES = {name: place for name, (place, _build) in _shape_routes(str, str).items()}


def _scratch_app(shape: str, perm, rtype) -> FastAPI:
    target = FastAPI()
    _place, build = _shape_routes(perm, rtype)[shape]
    build(target)
    return target


@pytest.mark.parametrize("shape", list(SHAPES))
def test_the_walk_reports_each_shape_without_the_check(shape):
    found = _named_parameters(_scratch_app(shape, str, str))
    assert _problems(found, {}) == ({SHAPES[shape]}, set())


@pytest.mark.parametrize("shape", list(SHAPES))
def test_the_walk_passes_each_shape_with_the_check(shape):
    found = _named_parameters(_scratch_app(shape, Permission, ResourceType))
    assert set(found) == {SHAPES[shape]}
    assert _problems(found, {}) == (set(), set())


def test_an_exemption_holds_only_for_its_exact_place_and_a_stale_one_fails():
    shape = SHAPES["query_parameter_in_a_dependency"]
    found = _named_parameters(_scratch_app("query_parameter_in_a_dependency", str, str))
    assert _problems(found, {shape: "reason"}) == (set(), set())
    # Another method, another place, or another name exempts nothing and is stale.
    for near in (
        "POST /shape query permission",
        "GET /shape body permission",
        "GET /shape query resource_type",
        "GET /shape/ query permission",
    ):
        assert _problems(found, {near: "reason"}) == ({shape}, {near})
    # An exemption for a place that carries the check is stale too.
    guarded = _named_parameters(
        _scratch_app("query_parameter_in_a_dependency", Permission, ResourceType)
    )
    assert _problems(guarded, {shape: "reason"}) == (set(), {shape})
