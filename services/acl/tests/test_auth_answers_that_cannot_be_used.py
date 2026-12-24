"""What acl answers when auth's 200 for a user's groups cannot be used (issue #2256).

The invariant: only a JSON list of objects, each with a UUID `id`, names a user's
groups. Any other 200 body leaves them not known (IAM-ACL-9, IAM-ACL-12): the read raises
`GroupsUnavailable` and the route answers 503, never a 500, never "not allowed", and
never a grant. Each body below meets a database where every group it could be taken to
name holds `manage`, so a body read as membership would answer `allowed`.
"""

import contextlib
import json
import logging
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.grant import ResourceGrant
from app.routers.grants import bearer_scheme, get_current_user_payload
from app.services.auth_client import (
    GROUPS_UNAVAILABLE_DETAIL,
    GroupsUnavailable,
    fetch_user_groups,
    fetch_user_groups_internal,
)
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.internal_client import internal_client_lifespan
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

MARKER = "auth-body-marker-5d1e"
INTERNAL_TOKEN = "test-internal-token-2256"  # noqa: S105

USER = uuid.uuid4()
GROUP = uuid.UUID("abcdef01-2345-4678-9abc-def012345678")
# A JSON integer whose text `uuid.UUID` reads, and the group it would name.
NUMBER = int("1" * 32)
GROUP_OF_NUMBER = uuid.UUID(str(NUMBER))
DEVICE = uuid.uuid4()

G = {"id": str(GROUP), "name": MARKER}


def _group_with(raw_value: bytes) -> bytes:
    """One usable group beside a value, written raw, that the reader refuses."""
    return b'[{"id": "%s", "extra": %s}]' % (str(GROUP).encode(), raw_value)


def _nested_past_the_parser() -> bytes:
    """An array nested at twice the first doubled depth `json.loads` refuses here, found
    in the thread the product parses in (docs/specs/TESTING.md, issue #1487)."""
    depth = 1_000
    while depth < 2_048_000:
        try:
            json.loads(b"[" * depth + b"]" * depth)
        except RecursionError:
            return b"[" * (2 * depth) + b"]" * (2 * depth)
        depth *= 2
    raise AssertionError("json.loads parsed every depth tried")


# Body, and the reader's fixed reason. None is the body nested past the parser.
UNUSABLE: dict[str, tuple[object, str]] = {
    "not_json": (f"<html>{MARKER}</html>".encode(), "not_json"),
    "empty": (b"", "not_json"),
    "not_utf8": (_group_with(b'"\xff"'), "not_json"),
    "nan": (_group_with(b"NaN"), "not_json"),
    "number_past_the_float_range": (_group_with(b"1e400"), "not_json"),
    "integer_past_the_digit_limit": (_group_with(b"1" * 5_000), "not_json"),
    "lone_surrogate": (_group_with(b'"\\ud800"'), "not_json"),
    "too_deep": (None, "too_deep"),
    "null": (b"null", "wrong_type"),
    "object": ({"items": [G], "allowed": True}, "wrong_type"),
    "empty_object": ({}, "wrong_type"),
    "one_group_not_in_a_list": (G, "wrong_type"),
    "text": (str(GROUP), "wrong_type"),
    "empty_text": ("", "wrong_type"),
    "number": (NUMBER, "wrong_type"),
    "true": (b"true", "wrong_type"),
    "ids_not_objects": ([str(GROUP)], "wrong_field"),
    "id_missing": ([{"name": MARKER}], "wrong_field"),
    "id_null": ([{"id": None}], "wrong_field"),
    "id_a_number": ([{"id": NUMBER}], "wrong_field"),
    "id_a_list": ([{"id": [str(GROUP)]}], "wrong_field"),
    "id_not_a_uuid": ([{"id": MARKER}], "wrong_field"),
    "id_in_another_spelling": ([{"id": str(GROUP).upper()}], "wrong_field"),
    "one_good_one_bad": ([G, {"id": 5}], "wrong_field"),
}


def _content(body: object) -> bytes:
    if body is None:
        return _nested_past_the_parser()
    return body if isinstance(body, bytes) else json.dumps(body).encode()


@contextlib.asynccontextmanager
async def _auth_answers(content: bytes) -> AsyncIterator[None]:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, content=content))
    async with internal_client_lifespan(transport=transport):
        yield


@pytest.mark.parametrize("fetch", [fetch_user_groups, fetch_user_groups_internal])
@pytest.mark.parametrize(("body", "reason"), UNUSABLE.values(), ids=UNUSABLE)
async def test_a_body_that_cannot_be_used_is_not_known(fetch, body, reason, caplog):
    caplog.set_level(logging.DEBUG)
    async with _auth_answers(_content(body)):
        with pytest.raises(GroupsUnavailable) as failed:
            await fetch("http://auth:8000", USER, "token")
    assert failed.value.reason == reason
    [line] = [r for r in caplog.records if r.name == "app.services.auth_client"]
    assert (line.levelname, line.action) == ("WARNING", "user_groups_unavailable")
    assert f"({reason})" in line.getMessage()
    assert line.user_id == str(USER)
    assert line.exc_info is None
    assert MARKER not in caplog.text + repr([vars(r) for r in caplog.records])


@pytest.fixture
async def client(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with sessions() as session:
        for group in (GROUP, GROUP_OF_NUMBER):
            session.add(
                ResourceGrant(
                    group_id=group,
                    resource_type="device",
                    resource_id=DEVICE,
                    permission="manage",
                    granted_by=None,
                )
            )
        await session.commit()

    async def _db():
        async with sessions() as session:
            yield session

    monkeypatch.setattr(settings, "internal_api_token", INTERNAL_TOKEN)
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user_payload] = lambda: {"sub": str(USER), "role": "user"}
    app.dependency_overrides[bearer_scheme] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="token"
    )
    # A status the app answers, a 500 included, is what these tests see.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()
    await engine.dispose()


async def _every_answer(client: AsyncClient) -> dict[str, tuple[int, object]]:
    """What each of the four routes that read a user's groups answers about DEVICE."""
    asked = {"user_id": str(USER), "resource_type": "device", "permission": "manage"}
    one = {**asked, "resource_id": str(DEVICE)}
    answers = {
        "check": await client.post("/check", json=one),
        "batch": await client.post("/check/batch", json={**asked, "resource_ids": [str(DEVICE)]}),
        "resources": await client.get("/resources", params=asked),
        "internal": await client.post(
            "/internal/check", json=one, headers={"X-Internal-Token": INTERNAL_TOKEN}
        ),
    }
    return {name: (resp.status_code, resp.json()) for name, resp in answers.items()}


@pytest.mark.parametrize("body", [b for b, _ in UNUSABLE.values()], ids=UNUSABLE)
async def test_every_route_answers_503_on_such_a_body(client, body):
    async with _auth_answers(_content(body)):
        answers = await _every_answer(client)
    not_known = (503, {"detail": GROUPS_UNAVAILABLE_DETAIL})
    assert answers == dict.fromkeys(("check", "batch", "resources", "internal"), not_known)


async def test_the_same_grant_is_answered_from_a_usable_body(client):
    """The control: with auth's honest body every one of the four routes allows it."""
    async with _auth_answers(_content([G])):
        answers = await _every_answer(client)
    assert {name: status for name, (status, _) in answers.items()} == dict.fromkeys(answers, 200)
    assert answers["check"][1]["allowed"] is True
    assert answers["batch"][1] == {"results": {str(DEVICE): True}}
    assert [r["resource_id"] for r in answers["resources"][1]] == [str(DEVICE)]
    assert answers["internal"][1]["allowed"] is True
