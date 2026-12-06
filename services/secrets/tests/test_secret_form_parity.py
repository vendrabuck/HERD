"""The Secrets page's create and edit forms against this service (issue #1330, OPS-SECRET-26).

`frontend/src/test/fixtures/secretFormCases.json` lists forms as an admin types them,
the body the page sends for each (an entry with an empty key and an empty value, a blank
entry, is left out; for a form the page refuses, the body it would send), and whether the
service accepts that body.
`frontend/src/test/lib/secrets.test.ts` holds the page's own checks to `accepted` and
its body builders to `body`; this file sends each body to the running app, exactly as
the browser sends it (every non-ASCII code point escaped, so a lone surrogate arrives as
an escape), and holds the answer to `accepted`: 201 (create) or 200 (edit) when
accepted, a 422 that stores and changes nothing when not. So the form never refuses
what the service accepts and never sends what it refuses.

A case marked `page_cannot_send` is one the service accepts (`accepted` is its answer, and
this file holds it to that) but the page's fields cannot hold as typed: a line break in a
key or a description (one-line fields) or a carriage return in a value (a browser text
field turns it into a line feed). The form refuses each with a message rather than send
it changed; such a value is stored through the API.

The cases the form refuses although the app on SQLite accepts them are marked
`known_disagreement`, two kinds. A NUL in the description, which the schema accepts and
the app on this suite's SQLite stores, but PostgreSQL refuses in a text column (SQLSTATE
22021, measured for the by-name read in `test_secret_names_live_pg.py`), so the real
service answers 500 and stores nothing (`accepted` is false). And a value whose every
entry is blank, which the service accepts and stores as one entry keyed "" and valued ""
(`accepted` is true): the form starts with a blank entry, so it refuses such a value by
decision rather than let Save with nothing typed replace a stored credential; the API
accepts it for a caller who means it. This file pins that the app on SQLite accepts
each, so each case's text stays true of what the service does. The body limit (a 413 past
`MAX_REQUEST_BODY_BYTES`) is the other place the service refuses what the form sends;
it is configurable per deployment, so the form leaves it to the service and the page
shows its message (`test_request_body_limit.py` pins the 413).
"""

import json
import uuid
from pathlib import Path

import jwt
import pytest
from app import routers
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import Secret
from app.schemas.secret import SecretCreate
from app.services.keyring import bootstrap_keyring
from app.services.managed import RESERVED_NAME_PREFIXES
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

REPO_ROOT = Path(__file__).resolve().parents[3]
CASES_PATH = REPO_ROOT / "frontend" / "src" / "test" / "fixtures" / "secretFormCases.json"
CASES = json.loads(CASES_PATH.read_text(encoding="utf-8"))
CREATE_CASES = CASES["cases"]
EDIT_CASES = CASES["edit_cases"]
SECRET_KEY = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
BASE_NAME = "pve-root"


def _headers() -> dict:
    token = jwt.encode({"sub": str(uuid.uuid4()), "role": "admin"}, SECRET_KEY, algorithm="HS256")
    return {"Authorization": f"Bearer {token}", "content-type": "application/json"}


def _as_the_browser_sends_it(body: dict) -> bytes:
    return json.dumps(body, ensure_ascii=True).encode("ascii")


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

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    async with factory() as session:
        app.state.keyring = await bootstrap_keyring(session, kek_encoded=settings.secrets_kek)
    yield factory
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.fixture
async def client(session_factory):
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _row_count(factory) -> int:
    async with factory() as session:
        return (await session.execute(select(func.count()).select_from(Secret))).scalar_one()


def test_the_form_offers_exactly_the_schemas_types_and_reserved_prefixes():
    allowed = list(SecretCreate.model_fields["type"].annotation.__args__)
    assert CASES["types"] == allowed
    assert CASES["reserved_prefixes"] == list(RESERVED_NAME_PREFIXES)


def test_the_cases_cover_both_outcomes_on_every_field():
    # A table of one outcome could not catch a check that is too strict or too lax.
    base = next(c for c in CREATE_CASES if c["case"] == "the base form")["form"]
    by_outcome = {True: set(), False: set()}
    for case in CREATE_CASES:
        changed = {field for field in base if case["form"][field] != base[field]}
        by_outcome[case["accepted"]] |= changed
    assert by_outcome[False] == {"name", "description", "entries"}
    assert by_outcome[True] == {"name", "type", "description", "entries"}
    edit_outcomes = {c["accepted"] for c in EDIT_CASES}
    assert edit_outcomes == {True, False}


def test_the_only_known_disagreements_are_a_nul_in_the_description_and_only_blank_entries():
    # The form is never laxer than the service, and stricter only where PostgreSQL
    # refuses what the schema accepts or where a value of only blank entries would
    # replace a stored credential. A new disagreement is a decision, not a drift.
    marked = [c["case"] for c in CREATE_CASES + EDIT_CASES if "known_disagreement" in c]
    assert marked == [
        "a description holding NUL",
        "an entry with an empty key and an empty value",
        "a description holding NUL",
        "a replaced value with an empty key and value",
    ]
    for case in CREATE_CASES + EDIT_CASES:
        if "known_disagreement" not in case:
            continue
        if "description" in case["body"]:
            assert case["accepted"] is False
            assert "\x00" in case["body"]["description"]
        else:
            assert case["accepted"] is True
            assert all(e == {"key": "", "value": ""} for e in case["form"]["entries"])
            assert case["body"]["data"] == {"": ""}


def test_a_blank_entry_is_never_in_a_sent_body():
    # A form with a filled entry never sends a blank one: only a refused form of
    # nothing but blank entries has the entry keyed "" and valued "" in its body.
    blank = {"key": "", "value": ""}
    mixed = [
        c
        for c in CREATE_CASES + EDIT_CASES
        if blank in c["form"]["entries"] and any(e != blank for e in c["form"]["entries"])
    ]
    assert [c["case"] for c in mixed] == [
        "a filled entry and a blank entry",
        "a blank entry and an entry with an empty key and a value",
        "two blank entries around a filled one",
        "a replaced value with a filled entry and a blank entry",
    ]
    for case in mixed:
        assert case["accepted"] is True
        filled = [e for e in case["form"]["entries"] if e != blank]
        assert case["body"]["data"] == {e["key"]: e["value"] for e in filled}


def test_the_only_cases_the_page_cannot_send_are_line_breaks_and_carriage_returns():
    # The service accepts each; the page refuses each because a browser field would change it.
    marked = [c["case"] for c in CREATE_CASES + EDIT_CASES if "page_cannot_send" in c]
    assert marked == [
        "a description holding a line feed",
        "a multi-line value with CRLF line endings",
        "a key holding spaces and a line feed",
        "a new description holding a line feed",
        "a replaced value with CRLF line endings",
    ]
    for case in CREATE_CASES + EDIT_CASES:
        if "page_cannot_send" in case:
            assert case["accepted"] is True
            sent = json.dumps(case["body"])
            assert "\\n" in sent or "\\r" in sent


@pytest.mark.parametrize("case", CREATE_CASES, ids=[c["case"] for c in CREATE_CASES])
async def test_the_service_accepts_a_sent_create_body_exactly_when_the_table_says(
    case, client, session_factory
):
    resp = await client.post(
        "/secrets", content=_as_the_browser_sends_it(case["body"]), headers=_headers()
    )
    stored = await _row_count(session_factory)
    if case["accepted"] or "known_disagreement" in case:
        assert resp.status_code == 201, resp.text
        assert stored == 1
        # Stored exactly as sent: every entry comes back byte for byte, keys named
        # __proto__, constructor, and prototype included. The service stores the
        # entries ordered by key (`serialize_data` sorts them), so the order the
        # page sent them in is not part of the stored value.
        reveal = await client.get(f"/secrets/{resp.json()['id']}/value", headers=_headers())
        assert list(reveal.json()["data"].items()) == sorted(case["body"]["data"].items())
        assert resp.json()["name"] == case["body"]["name"]
        assert resp.json()["description"] == case["body"].get("description")
    else:
        assert resp.status_code == 422, resp.text
        assert stored == 0


@pytest.mark.parametrize("case", EDIT_CASES, ids=[c["case"] for c in EDIT_CASES])
async def test_the_service_accepts_a_sent_edit_body_exactly_when_the_table_says(
    case, client, session_factory
):
    current = CASES["edit_current"]
    created = await client.post(
        "/secrets",
        content=_as_the_browser_sends_it(
            {
                "name": BASE_NAME,
                "type": current["type"],
                "description": current["description"],
                "data": {"password": "before"},
            }
        ),
        headers=_headers(),
    )
    assert created.status_code == 201, created.text
    secret_id = created.json()["id"]
    resp = await client.put(
        f"/secrets/{secret_id}", content=_as_the_browser_sends_it(case["body"]), headers=_headers()
    )
    after = await client.get(f"/secrets/{secret_id}", headers=_headers())
    value = (await client.get(f"/secrets/{secret_id}/value", headers=_headers())).json()["data"]
    if case["accepted"] or "known_disagreement" in case:
        assert resp.status_code == 200, resp.text
        assert after.json()["type"] == case["body"].get("type", current["type"])
        assert after.json()["description"] == case["body"].get(
            "description", current["description"]
        )
        assert list(value.items()) == sorted(
            case["body"].get("data", {"password": "before"}).items()
        )
    else:
        assert resp.status_code == 422, resp.text
        assert after.json()["type"] == current["type"]
        assert after.json()["description"] == current["description"]
        assert value == {"password": "before"}


@pytest.fixture(autouse=True)
def _no_secret_references(monkeypatch):
    async def _none(secret_id):
        return []

    monkeypatch.setattr(routers.secrets, "find_hypervisors_referencing_secret", _none)
