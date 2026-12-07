"""Every request string the secrets service takes is classified, and each one bound for
a text column refuses a NUL character (issue #1764, OPS-SECRET-30).

PostgreSQL refuses a NUL in a text value (SQLSTATE 22021); SQLite stores one, so these
unit tests pin the refusal at the schema, and `test_request_text_nul_live_pg.py` ties it
to the database's own refusal. `CLASSIFICATION` is the space: the walk over the app's
routes (`herd_common.column_text.request_text_fields`) must find exactly these leaves,
and each leaf classified as bound for a text or jsonb column must carry the refusal.
Every `String(n)` column of the models is named by a leaf written to it or exempt
(`COLUMN_EXEMPTIONS`, issue #1803).
"""

import typing
import uuid

import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import Secret
from app.schemas.secret import SecretType
from app.services.keyring import bootstrap_keyring
from app.services.managed import MANAGING_SERVICES
from herd_common.column_text import (
    ENCRYPTED_OR_HASHED,
    OWN_RULE,
    classification_problems,
    column_coverage_problems,
    column_length,
    nul_text_refusal,
    request_text_fields,
    written_to,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

SECRET_KEY = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
TOKEN = {"X-Internal-Token": "test-token"}

_NAME = written_to(
    Secret.name,
    kind=OWN_RULE,
    note="name_problem refuses every control character, NUL included (OPS-SECRET-1)",
)
_DATA = (ENCRYPTED_OR_HASHED, "encrypted into secrets.ciphertext (bytea)")
CLASSIFICATION = {
    "SecretCreate.name": _NAME,
    "SecretCreate.description": written_to(Secret.description),
    "SecretCreate.data{key}": _DATA,
    "SecretCreate.data{value}": _DATA,
    "SecretUpdate.description": written_to(Secret.description),
    "SecretUpdate.data{key}": _DATA,
    "SecretUpdate.data{value}": _DATA,
    "InternalSecretCreate.name": _NAME,
    "InternalSecretCreate.description": written_to(Secret.description),
    "InternalSecretCreate.data{key}": _DATA,
    "InternalSecretCreate.data{value}": _DATA,
    "GET /internal/secrets/by-name/{name}/value path name": (
        OWN_RULE,
        "a name no create could store is a 404 before any query (OPS-SECRET-9)",
    ),
}


# The `String(n)` columns no leaf of the walk names, each with the reason (issue
# #1803). Both are written from a `Literal` field, which the walk records no leaf for:
# `test_each_literal_written_to_a_column_fits_it` holds its members to the column.
COLUMN_EXEMPTIONS = {
    "secrets.type": "written from SecretCreate's and SecretUpdate's type, a Literal",
    "secrets.managed_by": "written from InternalSecretCreate.managed_by, a Literal",
}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


def test_every_string_column_is_written_by_a_classified_leaf_or_exempt():
    assert column_coverage_problems(Base.metadata, CLASSIFICATION, COLUMN_EXEMPTIONS) == []


@pytest.mark.parametrize(
    ("members", "column"),
    [(typing.get_args(SecretType), Secret.type), (MANAGING_SERVICES, Secret.managed_by)],
    ids=["type", "managed_by"],
)
def test_each_literal_written_to_a_column_fits_it(members, column):
    assert max(map(len, members)) <= column_length(column)


def _admin() -> dict:
    token = jwt.encode({"sub": str(uuid.uuid4()), "role": "admin"}, SECRET_KEY, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture
async def client(session_factory):
    async def _override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    async with session_factory() as session:
        app.state.keyring = await bootstrap_keyring(session, kek_encoded=settings.secrets_kek)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


NUL_TEXT = ["\x00", "a\x00", "\x00a"]


async def _rows(session_factory) -> list[Secret]:
    async with session_factory() as session:
        return list((await session.execute(select(Secret))).scalars().all())


@pytest.mark.parametrize("text", NUL_TEXT)
async def test_a_create_with_a_nul_in_its_description_is_a_422_and_stores_nothing(
    client, session_factory, text
):
    resp = await client.post(
        "/secrets",
        json={"name": "pve-root", "type": "password", "data": {"p": "x"}, "description": text},
        headers=_admin(),
    )
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", "description"))
    assert await _rows(session_factory) == []


@pytest.mark.parametrize("text", NUL_TEXT)
async def test_an_internal_create_with_a_nul_in_its_description_is_a_422_and_stores_nothing(
    client, session_factory, text
):
    resp = await client.post(
        "/internal/secrets",
        json={
            "name": "webhook-signing-key-nul",
            "type": "token",
            "description": text,
            "data": {"hmac_key": "k"},
            "managed_by": "integration",
        },
        headers=TOKEN,
    )
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", "description"))
    assert await _rows(session_factory) == []


@pytest.mark.parametrize("text", NUL_TEXT)
async def test_an_update_with_a_nul_in_its_description_is_a_422_and_changes_nothing(
    client, session_factory, text
):
    created = await client.post(
        "/secrets",
        json={"name": "pve-root", "type": "password", "data": {"p": "x"}, "description": "kept"},
        headers=_admin(),
    )
    assert created.status_code == 201, created.text
    resp = await client.put(
        f"/secrets/{created.json()['id']}", json={"description": text}, headers=_admin()
    )
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", "description"))
    async with session_factory() as session:
        descriptions = (await session.execute(select(Secret.description))).scalars().all()
        assert descriptions == ["kept"]
        assert (await session.execute(select(func.count()).select_from(Secret))).scalar() == 1


async def test_a_description_with_tabs_and_newlines_is_stored(client):
    resp = await client.post(
        "/secrets",
        json={"name": "pve-root", "data": {"p": "x"}, "description": "a\tb\nc"},
        headers=_admin(),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["description"] == "a\tb\nc"
