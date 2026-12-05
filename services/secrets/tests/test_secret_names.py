"""What a secret name may hold, and how the routes that take one answer (issue #1703,
OPS-SECRET-1, OPS-SECRET-9, OPS-SECRET-22).

The invariant: ONE rule, `name_problem` in app/schemas/secret.py, decides which
characters a secret name may hold. Both creates apply it (through `_SecretFields`),
before the reserved-prefix check and the managed shape; the internal read by name
answers its ordinary 404 `Secret not found`, without a query, for every name no
create could have stored (`could_be_stored`: the character rule, the field's 1 to
255 characters, no lone surrogate). Rows stored before the rule keep working on every
route that takes an id.

The space is enumerated, not sampled:

- the rule is compared, over every Unicode code point, with the refused set written
  out by hand (Cc plus U+2028 and U+2029), so a category added or dropped fails;
- each refused character from the edges of each refused run (and the two separators)
  is put first, in the middle, and last in a name, on both creates, on the admin create
  after the reserved prefix, and percent-encoded on the by-name read, with and
  without the token;
- the characters just outside each refused run (U+0020, U+007E, U+00A0, U+2027,
  U+202A), two format characters (U+200B, U+FEFF), and one outside the BMP are
  stored by both creates and found by name;
- the length bounds are walked at 255, 256, and 300 characters;
- a row holding a tab, a C1 character, or U+2028 in its name (the rows an earlier
  release stored) is written straight into the table and walked through every route
  that takes an id.

In-memory SQLite and the ASGI client, as test_api.py; a statement counter on the
engine shows whether a request reached the database. SQLite stores a NUL, so only the
counter, not the status, shows the by-name short cut here;
test_secret_names_live_pg.py proves the status on PostgreSQL, which refuses a NUL in
the bound value.
"""

import sys
import unicodedata
import uuid
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

import jwt
import pytest
from app import routers
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import Secret
from app.routers.internal import internal_reveal_by_name
from app.schemas.secret import (
    NAME_CONTROL_CHARACTER_REFUSAL,
    NAME_MAX_LENGTH,
    REFUSED_NAME_CATEGORIES,
    could_be_stored,
    name_problem,
)
from app.services.keyring import bootstrap_keyring
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

SECRET_KEY = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
TOKEN = {"X-Internal-Token": "test-token"}
CANARY = "canary-1703"
CREDENTIAL = {"username": "svc", "password": "name-rule-credential-canary"}
MANAGED = {"type": "token", "data": {"hmac_key": "k"}, "managed_by": "integration"}
PREFIX = "webhook-signing-key-"
NOT_FOUND = {"detail": "Secret not found"}

# The refused set, written out by hand rather than computed from the categories: C0,
# DEL, C1, LINE SEPARATOR, PARAGRAPH SEPARATOR.
REFUSED_CODE_POINTS = frozenset([*range(0x00, 0x20), 0x7F, *range(0x80, 0xA0), 0x2028, 0x2029])

# Each run's edges and a few inside it, and the two separators.
REFUSED = [
    "\x00",
    "\x01",
    "\t",
    "\n",
    "\r",
    "\x1b",
    "\x1f",
    "\x7f",
    "\x80",
    "\x85",
    "\x9f",
    "\u2028",
    "\u2029",
]
REFUSED_IDS = [f"U+{ord(c):04X}" for c in REFUSED]

# The neighbors of each refused run, two format characters (Cf, allowed by decision),
# and a character outside the BMP.
ALLOWED = [" ", "~", "\xa0", "\u2027", "\u202a", "\u200b", "\ufeff", "\U0001d11e"]
ALLOWED_IDS = [f"U+{ord(c):04X}" for c in ALLOWED]

POSITIONS = {
    "first": lambda c: f"{c}pve-{CANARY}",
    "middle": lambda c: f"pve{c}{CANARY}",
    "last": lambda c: f"pve-{CANARY}{c}",
}
# After a valid prefix for the managed create; "first" breaks the prefix too, and the
# name item must still be the only one.
MANAGED_POSITIONS = {
    "first": lambda c: f"{c}{PREFIX}{CANARY}",
    "middle": lambda c: f"{PREFIX}{c}{CANARY}",
    "last": lambda c: f"{PREFIX}{CANARY}{c}",
}

# What an earlier release stored and the rule now refuses (never a NUL: PostgreSQL
# never took one).
LEGACY = ["pve\troot", "pve\x85root", "pve\u2028root"]
LEGACY_IDS = ["tab", "C1-NEL", "U+2028"]


def _admin() -> dict:
    token = jwt.encode({"sub": str(uuid.uuid4()), "role": "admin"}, SECRET_KEY, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


def _by_name(name: str) -> str:
    """The by-name path with every character percent-encoded, as a caller must send
    it; the ASGI server decodes it before the route sees it."""
    return f"/internal/secrets/by-name/{quote(name, safe='')}/value"


@pytest.fixture
async def client():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    async with factory() as session:
        app.state.keyring = await bootstrap_keyring(session, kek_encoded=settings.secrets_kek)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c.factory = factory
        c.statements = statements
        yield c
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.fixture(autouse=True)
def _no_references(monkeypatch):
    async def _none(secret_id):
        return []

    monkeypatch.setattr(routers.secrets, "find_hypervisors_referencing_secret", _none)
    monkeypatch.setattr(routers.internal, "find_hypervisors_referencing_secret", _none)


async def _get_counting(client, path: str, headers: dict):
    """GET `path`; the answer and the number of statements it sent to the database."""
    client.statements.clear()
    resp = await client.get(path, headers=headers)
    return resp, len(client.statements)


async def _stored_names(client) -> list[str]:
    async with client.factory() as session:
        rows = await session.execute(Secret.__table__.select())
        return [row.name for row in rows]


def _assert_the_name_refusal(resp) -> None:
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
    assert CANARY not in resp.text


# --- the rule itself --------------------------------------------------------------


def test_the_rule_refuses_exactly_the_control_characters_and_the_two_separators():
    """Every code point, one at a time: refused exactly when it is in the hand-written
    set. A surrogate is not this rule's (the shared body check refuses it first)."""
    refused = {cp for cp in range(sys.maxunicode + 1) if name_problem(chr(cp)) is not None}
    assert refused == REFUSED_CODE_POINTS
    assert {unicodedata.category(chr(cp)) for cp in refused} == REFUSED_NAME_CATEGORIES


@pytest.mark.parametrize("position", POSITIONS, ids=list(POSITIONS))
@pytest.mark.parametrize("character", REFUSED, ids=REFUSED_IDS)
def test_the_rule_finds_a_refused_character_anywhere_in_a_name(character, position):
    name = POSITIONS[position](character)
    assert name_problem(name) == NAME_CONTROL_CHARACTER_REFUSAL
    assert not could_be_stored(name)


@pytest.mark.parametrize("position", POSITIONS, ids=list(POSITIONS))
@pytest.mark.parametrize("character", ALLOWED, ids=ALLOWED_IDS)
def test_the_rule_allows_the_neighbors_format_characters_and_wide_characters(character, position):
    name = POSITIONS[position](character)
    assert name_problem(name) is None
    assert could_be_stored(name)


@pytest.mark.parametrize(
    ("name", "storable"),
    [
        ("", False),
        ("n", True),
        ("n" * NAME_MAX_LENGTH, True),
        ("n" * (NAME_MAX_LENGTH - 1) + "\U0001d11e", True),
        ("n" * (NAME_MAX_LENGTH + 1), False),
        ("n" * 300, False),
        ("pve\ud800root", False),
        ("\udfff", False),
        (PREFIX + "x", True),
    ],
    ids=[
        "empty",
        "one",
        "at-the-limit",
        "at-the-limit-wide",
        "one-past",
        "far-past",
        "lone-surrogate",
        "lone-low-surrogate",
        "reserved-prefix",
    ],
)
def test_could_be_stored_holds_the_field_bounds_and_the_body_check(name, storable):
    """The reserved prefix is storable: the internal create stores it."""
    assert could_be_stored(name) is storable


def test_the_name_limit_is_the_columns_width():
    assert Secret.__table__.c.name.type.length == NAME_MAX_LENGTH


# --- both creates --------------------------------------------------------------


@pytest.mark.parametrize("position", POSITIONS, ids=list(POSITIONS))
@pytest.mark.parametrize("character", REFUSED, ids=REFUSED_IDS)
async def test_the_admin_create_refuses_a_control_character_and_stores_nothing(
    client, character, position
):
    resp = await client.post(
        "/secrets",
        json={"name": POSITIONS[position](character), "data": CREDENTIAL},
        headers=_admin(),
    )
    _assert_the_name_refusal(resp)
    assert await _stored_names(client) == []


@pytest.mark.parametrize("character", REFUSED, ids=REFUSED_IDS)
async def test_the_admin_create_refuses_a_name_that_is_only_a_refused_character(client, character):
    """The shortest name the rule refuses: one character, nothing around it."""
    resp = await client.post(
        "/secrets", json={"name": character, "data": CREDENTIAL}, headers=_admin()
    )
    _assert_the_name_refusal(resp)
    assert await _stored_names(client) == []


@pytest.mark.parametrize("position", MANAGED_POSITIONS, ids=list(MANAGED_POSITIONS))
@pytest.mark.parametrize("character", REFUSED, ids=REFUSED_IDS)
async def test_the_internal_create_refuses_a_control_character_before_the_shape(
    client, character, position
):
    """One item, at the name: the shape (which "first" also breaks) is not judged."""
    resp = await client.post(
        "/internal/secrets",
        json={**MANAGED, "name": MANAGED_POSITIONS[position](character)},
        headers=TOKEN,
    )
    _assert_the_name_refusal(resp)
    assert await _stored_names(client) == []


@pytest.mark.parametrize("character", REFUSED, ids=REFUSED_IDS)
async def test_the_admin_create_refuses_a_control_character_before_the_reserved_prefix(
    client, character
):
    resp = await client.post(
        "/secrets",
        json={"name": f"{PREFIX}{character}{CANARY}", "data": CREDENTIAL},
        headers=_admin(),
    )
    _assert_the_name_refusal(resp)
    assert await _stored_names(client) == []


@pytest.mark.parametrize("position", POSITIONS, ids=list(POSITIONS))
@pytest.mark.parametrize("character", ALLOWED, ids=ALLOWED_IDS)
async def test_both_creates_store_an_allowed_character_and_the_name_is_found(
    client, character, position
):
    """Stored unchanged by each create, and the by-name read finds each row."""
    admin_name = POSITIONS[position](character)
    managed_name = MANAGED_POSITIONS[position](character)
    if position == "first":
        managed_name = f"{PREFIX}{character}{CANARY}"
    created = await client.post(
        "/secrets", json={"name": admin_name, "data": CREDENTIAL}, headers=_admin()
    )
    assert created.status_code == 201, created.text
    assert created.json()["name"] == admin_name
    managed = await client.post(
        "/internal/secrets", json={**MANAGED, "name": managed_name}, headers=TOKEN
    )
    assert managed.status_code == 201, managed.text
    assert managed.json()["name"] == managed_name
    assert sorted(await _stored_names(client)) == sorted([admin_name, managed_name])
    for name, created_id in (
        (admin_name, created.json()["id"]),
        (managed_name, managed.json()["id"]),
    ):
        found = await client.get(_by_name(name), headers=TOKEN)
        assert found.status_code == 200, found.text
        assert (found.json()["id"], found.json()["name"]) == (created_id, name)


# --- the read by name --------------------------------------------------------------


@pytest.mark.parametrize("position", POSITIONS, ids=list(POSITIONS))
@pytest.mark.parametrize("character", REFUSED, ids=REFUSED_IDS)
async def test_the_read_by_name_answers_404_for_a_control_character_without_a_query(
    client, character, position
):
    resp, statements = await _get_counting(client, _by_name(POSITIONS[position](character)), TOKEN)
    assert resp.status_code == 404
    assert resp.json() == NOT_FOUND
    assert statements == 0


@pytest.mark.parametrize("character", REFUSED, ids=REFUSED_IDS)
async def test_the_read_by_name_answers_404_for_a_name_that_is_only_a_refused_character(
    client, character
):
    """Includes the name that is only a NUL, sent as %00 on the path."""
    resp, statements = await _get_counting(client, _by_name(character), TOKEN)
    assert resp.status_code == 404
    assert resp.json() == NOT_FOUND
    assert statements == 0


async def test_a_stored_name_holding_a_slash_is_not_found_by_name_and_is_read_by_id(client):
    """The route's `{name}` matches one path segment, so a name holding `/` (which both
    creates accept) matches no by-name route, however it is written: the framework's own
    404 `Not Found`, not the route's `Secret not found`, with and without the token.
    The row is read by id."""
    created = await client.post(
        "/secrets", json={"name": "lab/pve", "data": CREDENTIAL}, headers=_admin()
    )
    assert created.status_code == 201, created.text
    for path in (_by_name("lab/pve"), "/internal/secrets/by-name/lab/pve/value"):
        for headers in (TOKEN, {}):
            resp, statements = await _get_counting(client, path, headers)
            assert resp.status_code == 404, (path, resp.text)
            assert resp.json() == {"detail": "Not Found"}
            assert statements == 0
    by_id = await client.get(f"/internal/secrets/{created.json()['id']}/value", headers=TOKEN)
    assert by_id.status_code == 200, by_id.text
    assert by_id.json()["name"] == "lab/pve"


async def test_the_empty_name_matches_no_by_name_route_and_is_404_before_the_token(client):
    """`/by-name//value` has no segment for `{name}`: the framework's own 404, before
    the token is checked, so even a request with no token is not a 403."""
    for headers in (TOKEN, {}):
        resp, statements = await _get_counting(client, "/internal/secrets/by-name//value", headers)
        assert resp.status_code == 404, resp.text
        assert resp.json() == {"detail": "Not Found"}
        assert statements == 0


@pytest.mark.parametrize("length", [NAME_MAX_LENGTH + 1, 300])
async def test_the_read_by_name_answers_404_for_a_name_past_the_limit_without_a_query(
    client, length
):
    resp, statements = await _get_counting(client, _by_name("n" * length), TOKEN)
    assert resp.status_code == 404
    assert resp.json() == NOT_FOUND
    assert statements == 0


@pytest.mark.parametrize(
    "name",
    ["n" * NAME_MAX_LENGTH, "n" * (NAME_MAX_LENGTH - 1) + "\U0001d11e", "frr-router-ssh"],
    ids=["at-the-limit", "at-the-limit-wide", "ordinary"],
)
async def test_the_read_by_name_finds_a_stored_name_up_to_the_limit(client, name):
    created = await client.post(
        "/secrets", json={"name": name, "data": CREDENTIAL}, headers=_admin()
    )
    assert created.status_code == 201, created.text
    resp, statements = await _get_counting(client, _by_name(name), TOKEN)
    assert resp.status_code == 200
    assert resp.json()["id"] == created.json()["id"]
    assert resp.json()["data"] == CREDENTIAL
    assert statements > 0


async def test_the_read_by_name_queries_for_an_unknown_name_it_could_store(client):
    """The counter's other side: a storable name that matches nothing is the same
    404, found out by a query."""
    resp, statements = await _get_counting(client, _by_name(f"no-such-{CANARY}"), TOKEN)
    assert resp.status_code == 404
    assert resp.json() == NOT_FOUND
    assert statements > 0


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Internal-Token": ""}, {"X-Internal-Token": "wrong"}],
    ids=["missing", "empty", "wrong"],
)
@pytest.mark.parametrize(
    "name",
    [*(POSITIONS["middle"](c) for c in REFUSED), "\x00", "n" * (NAME_MAX_LENGTH + 1)],
    ids=[*REFUSED_IDS, "only-a-nul", "past-the-limit"],
)
async def test_the_read_by_name_without_the_token_is_403_for_an_unstorable_name(
    client, headers, name
):
    """The token comes first (OPS-SECRET-24), whatever the name."""
    resp, statements = await _get_counting(client, _by_name(name), headers)
    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid internal token"}
    assert statements == 0


@pytest.mark.parametrize(
    "name",
    ["pve\ud800root", "\udfff", "", "n" * (NAME_MAX_LENGTH + 1), "pve\x00root", "pve\u2029"],
    ids=["lone-surrogate", "lone-low-surrogate", "empty", "past-the-limit", "nul", "U+2029"],
)
async def test_the_read_by_name_handler_never_queries_for_an_unstorable_name(name):
    """Called directly, so the names no HTTP path can carry (a lone surrogate: the
    server decodes a path with replacement characters; the empty name: the route
    does not match) are covered too. The session refuses any query."""
    db = MagicMock()
    db.execute = AsyncMock(side_effect=AssertionError("the database was queried"))
    with pytest.raises(HTTPException) as exc:
        await internal_reveal_by_name(name, MagicMock(), settings.internal_api_token, db)
    assert (exc.value.status_code, exc.value.detail) == (404, "Secret not found")
    db.execute.assert_not_called()


# --- rows stored before the rule -----------------------------------------------------


async def _legacy_row(client, name: str, *, managed: bool) -> str:
    """A row whose name the rule now refuses, written straight into the table (as an
    earlier release stored it): created under an honest name, then renamed."""
    if managed:
        created = await client.post(
            "/internal/secrets",
            json={**MANAGED, "name": f"{PREFIX}{uuid.uuid4()}"},
            headers=TOKEN,
        )
    else:
        created = await client.post(
            "/secrets",
            json={"name": f"honest-{uuid.uuid4()}", "data": CREDENTIAL},
            headers=_admin(),
        )
    assert created.status_code == 201, created.text
    secret_id = created.json()["id"]
    async with client.factory() as session:
        row = await session.get(Secret, uuid.UUID(secret_id))
        row.name = name
        await session.commit()
    return secret_id


@pytest.mark.parametrize("legacy", LEGACY, ids=LEGACY_IDS)
async def test_a_stored_name_the_rule_now_refuses_works_on_every_admin_route_by_id(client, legacy):
    secret_id = await _legacy_row(client, legacy, managed=False)
    listed = await client.get("/secrets", headers=_admin())
    assert listed.status_code == 200
    assert [(s["id"], s["name"]) for s in listed.json()] == [(secret_id, legacy)]
    meta = await client.get(f"/secrets/{secret_id}", headers=_admin())
    assert (meta.status_code, meta.json()["name"]) == (200, legacy)
    value = await client.get(f"/secrets/{secret_id}/value", headers=_admin())
    assert (value.status_code, value.json()["name"], value.json()["data"]) == (
        200,
        legacy,
        CREDENTIAL,
    )
    internal = await client.get(f"/internal/secrets/{secret_id}/value", headers=TOKEN)
    assert (internal.status_code, internal.json()["name"]) == (200, legacy)
    updated = await client.put(
        f"/secrets/{secret_id}",
        json={"description": "replaced", "data": {"k": "v"}},
        headers=_admin(),
    )
    assert (updated.status_code, updated.json()["name"]) == (200, legacy)
    assert await _stored_names(client) == [legacy]
    deleted = await client.delete(f"/secrets/{secret_id}", headers=_admin())
    assert deleted.status_code == 204
    assert await _stored_names(client) == []


@pytest.mark.parametrize("legacy", LEGACY, ids=LEGACY_IDS)
async def test_a_managed_stored_name_the_rule_now_refuses_works_on_the_internal_routes(
    client, legacy
):
    name = f"{PREFIX}{legacy}"
    secret_id = await _legacy_row(client, name, managed=True)
    listed = await client.get("/secrets", headers=_admin())
    assert [(s["id"], s["name"], s["managed_by"]) for s in listed.json()] == [
        (secret_id, name, "integration")
    ]
    internal = await client.get(f"/internal/secrets/{secret_id}/value", headers=TOKEN)
    assert (internal.status_code, internal.json()["name"]) == (200, name)
    deleted = await client.delete(
        f"/internal/secrets/{secret_id}?managed_by=integration", headers=TOKEN
    )
    assert deleted.status_code == 204
    assert await _stored_names(client) == []


@pytest.mark.parametrize("legacy", LEGACY, ids=LEGACY_IDS)
async def test_a_stored_name_the_rule_now_refuses_is_not_found_by_name(client, legacy):
    """By decision (issue #1703): the by-name read applies the one rule, so such a
    row is reached by id only; the read answers the ordinary 404 without a query."""
    await _legacy_row(client, legacy, managed=False)
    resp, statements = await _get_counting(client, _by_name(legacy), TOKEN)
    assert resp.status_code == 404
    assert resp.json() == NOT_FOUND
    assert statements == 0
