"""Key ring rules the earlier keyring tests did not reach (OPS-SECRET-16 to
OPS-SECRET-18).

- A write encrypts under the newest key version the table holds unretired, not the
  newest version: proven on tables that hold a retired version above it, in several
  shapes, through `Keyring.current` and through the admin create. When every version
  is retired the process keeps the version it holds.
- A start that re-wraps key versions logs `keyring_rewrapped` once with their number,
  and a start that re-wraps none logs no such line, for several mixes of versions under
  the previous and the current key.
- A `SECRETS_KEK_PREVIOUS` that is not a key refuses the start with a message naming
  `SECRETS_KEK_PREVIOUS`.
- A rotation that loses the race to another rotation leaves its caller's session
  rolled back and usable, and the key table and the secret as the winner left them.
- A rotation that meets a key version this process cannot unwrap answers the fixed 503
  and changes nothing.

Every key is generated here (`os.urandom`) or is the suite's fixed test key; no key
appears in an assertion message or a log line.
"""

import base64
import logging
import os
import uuid
from datetime import datetime, timezone

import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import KeyVersion, Secret
from app.services import crypto
from app.services.crypto import KekError
from app.services.keyring import (
    Keyring,
    RotationConflictError,
    bootstrap_keyring,
    deserialize_data,
    rotate_dek,
    serialize_data,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

RETIRED = datetime(2020, 1, 1, tzinfo=timezone.utc)


def _encoded(key: bytes) -> str:
    return base64.b64encode(key).decode()


@pytest.fixture
async def factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _seed_versions(factory, kek: bytes, retired: dict[int, bool]) -> dict[int, bytes]:
    """Key versions wrapped under `kek`, each retired or not; returns their keys."""
    deks = {version: crypto.generate_dek() for version in retired}
    async with factory() as session:
        for version, is_retired in retired.items():
            session.add(
                KeyVersion(
                    version=version,
                    wrapped_dek=crypto.wrap_dek(kek, deks[version], version),
                    retired_at=RETIRED if is_retired else None,
                )
            )
        await session.commit()
    return deks


# --- the version a write encrypts under ---

# Each table (version to retired) and the version a write must use. The newest
# version is retired in every case but the control, so taking the newest version
# instead of the newest unretired one fails.
CURRENT_CASES = {
    "newest-retired": ({1: False, 2: True}, 1),
    "between-retired": ({1: True, 2: False, 3: True}, 2),
    "two-unretired-under-two-retired": ({1: False, 2: False, 3: True, 4: True}, 2),
    "retired-first-in-insert-order": ({3: True, 1: True, 2: False}, 2),
    "control-newest-unretired": ({1: True, 2: False}, 2),
}


@pytest.mark.parametrize(("table", "expected"), CURRENT_CASES.values(), ids=CURRENT_CASES)
async def test_current_is_the_newest_unretired_version(factory, table, expected):
    kek = os.urandom(32)
    deks = await _seed_versions(factory, kek, table)
    # The process holds the oldest version as active, so the answer comes from the table.
    keyring = Keyring(kek, {}, active_version=min(table))
    async with factory() as session:
        version, dek = await keyring.current(session)
    assert (version, dek) == (expected, deks[expected])
    assert keyring.active_version == expected


@pytest.mark.parametrize("held", [1, 2])
async def test_with_every_version_retired_current_keeps_the_held_version(factory, held):
    kek = os.urandom(32)
    deks = await _seed_versions(factory, kek, {1: True, 2: True, 3: True})
    keyring = Keyring(kek, {}, active_version=held)
    async with factory() as session:
        assert await keyring.current(session) == (held, deks[held])


@pytest.fixture
async def client(factory, monkeypatch):
    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    monkeypatch.setattr(app.state, "keyring", None, raising=False)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.clear()


def _admin() -> dict:
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": "admin"}, settings.secret_key, algorithm="HS256"
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(("table", "expected"), CURRENT_CASES.values(), ids=CURRENT_CASES)
async def test_the_admin_create_writes_under_the_newest_unretired_version(
    client, factory, table, expected
):
    kek = os.urandom(32)
    deks = await _seed_versions(factory, kek, table)
    app.state.keyring = Keyring(kek, {}, active_version=min(table))
    resp = await client.post(
        "/secrets", json={"name": "written", "data": {"k": "v"}}, headers=_admin()
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["key_version"] == expected
    async with factory() as session:
        stored = await session.get(Secret, uuid.UUID(resp.json()["id"]))
    plaintext = crypto.decrypt_value(
        deks[expected],
        stored.nonce,
        stored.ciphertext,
        secret_id=stored.id,
        key_version=expected,
    )
    assert deserialize_data(plaintext) == {"k": "v"}


# --- the re-wrap at start ---

# Versions under the previous key and under the current key, in the order they are
# numbered.
REWRAP_CASES = {
    "none-one-current": ("C", 0),
    "none-three-current": ("CCC", 0),
    "one-previous": ("P", 1),
    "one-previous-two-current": ("PCC", 1),
    "current-then-two-previous": ("CPP", 2),
    "three-previous": ("PPP", 3),
}


@pytest.mark.parametrize(("layout", "rewrapped"), REWRAP_CASES.values(), ids=REWRAP_CASES)
async def test_the_start_logs_how_many_versions_it_rewrapped(factory, caplog, layout, rewrapped):
    current, previous = os.urandom(32), os.urandom(32)
    deks: dict[int, bytes] = {}
    async with factory() as session:
        for version, letter in enumerate(layout, start=1):
            deks[version] = crypto.generate_dek()
            kek = previous if letter == "P" else current
            session.add(
                KeyVersion(
                    version=version, wrapped_dek=crypto.wrap_dek(kek, deks[version], version)
                )
            )
        await session.commit()

    caplog.set_level(logging.INFO, logger="app.services.keyring")
    async with factory() as session:
        keyring = await bootstrap_keyring(
            session, kek_encoded=_encoded(current), previous_kek_encoded=_encoded(previous)
        )
    assert {version: keyring.dek(version) for version in deks} == deks
    lines = [r for r in caplog.records if r.getMessage() == "keyring_rewrapped"]
    if rewrapped:
        assert [(r.action, r.count) for r in lines] == [("kek_rotation", rewrapped)]
    else:
        assert lines == []
    # Every version now unwraps under the current key, the re-wrapped ones committed.
    async with factory() as session:
        rows = (await session.execute(select(KeyVersion))).scalars().all()
    assert {r.version: crypto.unwrap_dek(current, r.wrapped_dek, r.version) for r in rows} == deks


@pytest.mark.parametrize(
    ("previous", "message"),
    [
        ("not*base64", "SECRETS_KEK_PREVIOUS is not valid base64: "),
        (_encoded(b"short" * 3), "SECRETS_KEK_PREVIOUS must decode to exactly 32 bytes, got 15."),
    ],
    ids=["not-base64", "wrong-length"],
)
async def test_a_previous_kek_that_is_not_a_key_refuses_the_start_naming_it(
    factory, previous, message
):
    async with factory() as session:
        with pytest.raises(KekError) as refused:
            await bootstrap_keyring(
                session, kek_encoded=_encoded(os.urandom(32)), previous_kek_encoded=previous
            )
    assert str(refused.value).startswith(message)
    async with factory() as session:
        assert (await session.execute(select(KeyVersion))).scalars().all() == []


# --- a rotation that loses the race ---


async def test_a_rotation_that_loses_the_race_leaves_its_session_rolled_back(tmp_path, monkeypatch):
    """The backstop of OPS-SECRET-18 seen from the caller's session: after the
    conflict the same session reads the key table as the winner committed it and the
    secret as it was, under its old version."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'secrets.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            keyring = await bootstrap_keyring(session, kek_encoded=_encoded(os.urandom(32)))
            secret = Secret(id=uuid.uuid4(), name="raced", type="generic", key_version=1)
            secret.nonce, secret.ciphertext = crypto.encrypt_value(
                keyring.dek(1), serialize_data({"k": "v"}), secret_id=secret.id, key_version=1
            )
            session.add(secret)
            await session.commit()

        async with factory() as session:
            real_execute = session.execute
            raced = False

            async def racing_execute(*args, **kwargs):
                nonlocal raced
                result = await real_execute(*args, **kwargs)
                if not raced:
                    raced = True
                    async with factory() as rival:
                        rival.add(
                            KeyVersion(
                                version=2,
                                wrapped_dek=crypto.wrap_dek(keyring._kek, crypto.generate_dek(), 2),
                            )
                        )
                        await rival.commit()
                return result

            monkeypatch.setattr(session, "execute", racing_execute)
            with pytest.raises(RotationConflictError):
                await rotate_dek(session, keyring)

            versions = (
                await session.execute(select(KeyVersion.version).order_by(KeyVersion.version))
            ).scalars()
            assert list(versions) == [1, 2]
            stored = await session.get(Secret, secret.id)
            assert stored.key_version == 1
            plaintext = crypto.decrypt_value(
                keyring.dek(1), stored.nonce, stored.ciphertext, secret_id=stored.id, key_version=1
            )
            assert deserialize_data(plaintext) == {"k": "v"}
    finally:
        await engine.dispose()


# --- a rotation that cannot read a key version ---


async def test_a_rotation_that_cannot_unwrap_a_key_version_is_the_fixed_503(client, factory):
    async with factory() as session:
        rotator = await bootstrap_keyring(session, kek_encoded=settings.secrets_kek)
    app.state.keyring = rotator
    resp = await client.post("/secrets", json={"name": "s", "data": {"k": "v"}}, headers=_admin())
    secret_id = resp.json()["id"]
    resp = await client.post("/keys/rotate", headers=_admin())
    assert resp.json() == {"new_version": 2, "reencrypted": 1}

    # A replica booted before that rotation, under another key: version 2 does not
    # unwrap for it.
    app.state.keyring = Keyring(os.urandom(32), {1: rotator.dek(1)}, active_version=1)
    resp = await client.post("/keys/rotate", headers=_admin())
    assert (resp.status_code, resp.json()) == (
        503,
        {"detail": "Secret key material is unavailable to this service"},
    )
    async with factory() as session:
        versions = (await session.execute(select(KeyVersion.version))).scalars().all()
        stored = await session.get(Secret, uuid.UUID(secret_id))
    assert sorted(versions) == [1, 2]
    assert stored.key_version == 2
    app.state.keyring = rotator
    resp = await client.get(f"/secrets/{secret_id}/value", headers=_admin())
    assert resp.json()["data"] == {"k": "v"}
