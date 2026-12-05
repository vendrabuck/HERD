"""Direct router-function tests for app/routers/internal.py.

Same rationale as test_routers_direct.py: coverage.py under-attributes
post-await lines exercised only through the ASGI client (test_api.py's
test_internal_reveal_by_id / by_name / wrong_token / unknown_secret already
pin the observable behavior). These call the handlers directly so those
lines trace, and add the missing-token and internal_token_matches wiring
cases test_api.py does not reach.
"""

import uuid
from unittest.mock import MagicMock

import pytest
from app import routers
from app.config import settings
from app.database import Base
from app.models import Secret
from app.routers.internal import (
    _check_internal_token,
    internal_create_managed,
    internal_delete_managed,
    internal_reveal_by_id,
    internal_reveal_by_name,
    require_internal_token,
)
from app.schemas.secret import InternalSecretCreate
from app.services.keyring import bootstrap_keyring
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

PLAINTEXT = {"host": "10.0.0.5", "password": "hunter2-plaintext-canary"}


@pytest.fixture
async def db_session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


@pytest.fixture
async def keyring(db_session):
    return await bootstrap_keyring(db_session, kek_encoded=settings.secrets_kek)


def _request(keyring) -> MagicMock:
    request = MagicMock()
    request.app.state.keyring = keyring
    return request


async def _create_secret(db_session, keyring, name: str = "frr-router-ssh") -> Secret:
    from app.routers.secrets import create_secret
    from app.schemas.secret import SecretCreate

    body = SecretCreate(name=name, type="password", data=PLAINTEXT)
    payload = {"sub": str(uuid.uuid4()), "role": "admin"}
    result = await create_secret(body, _request(keyring), payload, db_session)
    return await db_session.get(Secret, result.id)


# --- _check_internal_token ---


def test_check_internal_token_correct_token_is_a_noop():
    _check_internal_token(settings.internal_api_token)


def test_check_internal_token_wrong_token_raises_403():
    with pytest.raises(HTTPException) as exc:
        _check_internal_token("wrong-token")
    assert exc.value.status_code == 403
    assert exc.value.detail == "Invalid internal token"


def test_check_internal_token_empty_token_raises_403():
    with pytest.raises(HTTPException) as exc:
        _check_internal_token("")
    assert exc.value.status_code == 403
    assert exc.value.detail == "Invalid internal token"


# --- internal_reveal_by_id ---


async def test_internal_reveal_by_id_direct_returns_plaintext(db_session, keyring):
    row = await _create_secret(db_session, keyring)
    result = await internal_reveal_by_id(
        row.id, _request(keyring), settings.internal_api_token, db_session
    )
    assert result.data == PLAINTEXT
    assert result.name == row.name


async def test_internal_reveal_by_id_direct_wrong_token_raises_before_lookup(db_session, keyring):
    row = await _create_secret(db_session, keyring)
    with pytest.raises(HTTPException) as exc:
        await internal_reveal_by_id(row.id, _request(keyring), "wrong", db_session)
    assert exc.value.status_code == 403


async def test_internal_reveal_by_id_direct_not_found(db_session, keyring):
    with pytest.raises(HTTPException) as exc:
        await internal_reveal_by_id(
            uuid.uuid4(), _request(keyring), settings.internal_api_token, db_session
        )
    assert exc.value.status_code == 404
    assert exc.value.detail == "Secret not found"


# --- internal_reveal_by_name ---


async def test_internal_reveal_by_name_direct_returns_plaintext(db_session, keyring):
    await _create_secret(db_session, keyring, "frr-router-ssh")
    result = await internal_reveal_by_name(
        "frr-router-ssh", _request(keyring), settings.internal_api_token, db_session
    )
    assert result.data == PLAINTEXT


async def test_internal_reveal_by_name_direct_wrong_token_raises_before_lookup(db_session, keyring):
    await _create_secret(db_session, keyring, "frr-router-ssh")
    with pytest.raises(HTTPException) as exc:
        await internal_reveal_by_name("frr-router-ssh", _request(keyring), "wrong", db_session)
    assert exc.value.status_code == 403


async def test_internal_reveal_by_name_direct_unknown_name_is_404(db_session, keyring):
    with pytest.raises(HTTPException) as exc:
        await internal_reveal_by_name(
            "does-not-exist", _request(keyring), settings.internal_api_token, db_session
        )
    assert exc.value.status_code == 404
    assert exc.value.detail == "Secret not found"


# --- issue #1650: the managed-secret writes ---


def test_require_internal_token_dependency_refuses_a_wrong_token():
    require_internal_token(settings.internal_api_token)
    with pytest.raises(HTTPException) as exc:
        require_internal_token("wrong")
    assert exc.value.status_code == 403


async def test_internal_create_managed_direct_records_the_manager(db_session, keyring):
    body = InternalSecretCreate(
        name="webhook-signing-key-direct",
        type="token",
        data={"hmac_key": "k"},
        managed_by="integration",
    )
    result = await internal_create_managed(body, _request(keyring), db_session)
    assert result.managed_by == "integration"
    assert result.created_by is None
    row = await db_session.get(Secret, result.id)
    assert row.managed_by == "integration"


def _signing_key(name: str) -> InternalSecretCreate:
    return InternalSecretCreate(
        name=name, type="token", data={"hmac_key": "k"}, managed_by="integration"
    )


async def test_internal_create_managed_direct_taken_name_is_409(db_session, keyring):
    await internal_create_managed(
        _signing_key("webhook-signing-key-taken"), _request(keyring), db_session
    )
    body = _signing_key("webhook-signing-key-taken")
    with pytest.raises(HTTPException) as exc:
        await internal_create_managed(body, _request(keyring), db_session)
    assert exc.value.status_code == 409


async def test_internal_delete_managed_direct(db_session, keyring, monkeypatch):
    async def _none(secret_id):
        return []

    monkeypatch.setattr(routers.internal, "find_hypervisors_referencing_secret", _none)
    created = await internal_create_managed(
        _signing_key("webhook-signing-key-m"), _request(keyring), db_session
    )
    unmanaged = await _create_secret(db_session, keyring, "u")

    with pytest.raises(HTTPException) as exc:
        await internal_delete_managed(unmanaged.id, "integration", db_session)
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        await internal_delete_managed(uuid.uuid4(), "integration", db_session)
    assert exc.value.status_code == 404

    response = await internal_delete_managed(created.id, "integration", db_session)
    assert response.status_code == 204
    assert await db_session.get(Secret, created.id) is None
