"""The caps on a preferences object, at their bounds and on every object they cover
(OPS-PREF-4, OPS-PREF-5).

- A page size is an integer from 1 to 500: both ends are stored, and one past either
  end is a 422 naming the key, through PUT and PATCH, whichever key of several holds it.
  The keys are judged in the order the request gives them and the one item names the
  first that fails, as Python's `repr` writes it; the key cap is judged before any
  key.
- The caps hold on the result of a PATCH merge for each of the three objects:
  `saved_filters` and `extras` at 200 keys and 64 KB serialized, `page_sizes` at 200
  keys. A merge over a cap is a 422 `merged <reason>` that leaves all three stored
  objects as they were, through the route and through the service's `patch`; a merge
  that lands exactly on the key cap is stored.
"""

import uuid

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.preferences import UserPreferences
from app.routers.preferences import get_current_user_payload
from app.services.preferences_service import patch as svc_patch
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

USER_ID = uuid.uuid4()
_FIELDS = ("saved_filters", "page_sizes", "extras")


@pytest.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def client(session_factory):
    async def _override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(USER_ID),
        "role": "user",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


async def _stored(session_factory) -> dict | None:
    async with session_factory() as session:
        row = (
            await session.execute(select(UserPreferences).where(UserPreferences.user_id == USER_ID))
        ).scalar_one_or_none()
    return None if row is None else {name: getattr(row, name) for name in _FIELDS}


def _keys(prefix: str, count: int, value) -> dict:
    return {f"{prefix}{i}": value for i in range(count)}


# --- page sizes, 1 to 500 ---


def _page_sizes_item(msg: str) -> dict:
    item = {"type": "value_error", "loc": ["body", "page_sizes"], "msg": f"Value error, {msg}"}
    return {"detail": [item]}


def _page_size_refusal(key: str) -> dict:
    return _page_sizes_item(f"page_sizes[{key!r}] must be between 1 and 500")


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
@pytest.mark.parametrize("size", [1, 2, 499, 500])
async def test_a_page_size_from_1_to_500_is_stored(client, session_factory, method, size):
    resp = await client.request(method, "/preferences", json={"page_sizes": {"devices": size}})
    assert (resp.status_code, resp.json()["page_sizes"]) == (200, {"devices": size})
    assert (await _stored(session_factory))["page_sizes"] == {"devices": size}


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
@pytest.mark.parametrize("size", [0, -1, 501, 10_000])
@pytest.mark.parametrize("position", [0, 1, 2], ids=["first", "middle", "last"])
async def test_a_page_size_past_either_end_is_refused_naming_its_key(
    client, session_factory, method, size, position
):
    sizes = {"devices": 1, "templates": 500}
    keys = list(sizes)
    keys.insert(position, "bad")
    body = {key: sizes.get(key, size) for key in keys}
    resp = await client.request(method, "/preferences", json={"page_sizes": body})
    assert (resp.status_code, resp.json()) == (422, _page_size_refusal("bad"))
    assert await _stored(session_factory) is None


# (page_sizes, the exact `msg` of the one 422 item after "Value error, ")
FIRST_FAILING_KEY = [
    pytest.param(
        {"first": 0, "second": 501},
        "page_sizes['first'] must be between 1 and 500",
        id="two-bad-sizes",
    ),
    pytest.param(
        {"second": 501, "first": 0},
        "page_sizes['second'] must be between 1 and 500",
        id="two-bad-sizes-other-order",
    ),
    pytest.param(
        {"devices": "25", "templates": 0},
        "page_sizes['devices'] must be an integer",
        id="non-integer-before-a-bad-size",
    ),
    pytest.param(
        {"devices": 0, "templates": True},
        "page_sizes['devices'] must be between 1 and 500",
        id="bad-size-before-a-non-integer",
    ),
    pytest.param(
        {"bad": 0, **_keys("k", 200, 25)},
        "page_sizes has too many keys (max 200)",
        id="key-cap-before-a-bad-size",
    ),
    pytest.param(
        {"a'b": 0},
        """page_sizes["a'b"] must be between 1 and 500""",
        id="key-with-an-apostrophe",
    ),
]


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
@pytest.mark.parametrize(("page_sizes", "msg"), FIRST_FAILING_KEY)
async def test_the_refusal_names_the_first_key_that_fails_as_python_repr(
    client, session_factory, method, page_sizes, msg
):
    resp = await client.request(method, "/preferences", json={"page_sizes": page_sizes})
    assert (resp.status_code, resp.json()) == (422, _page_sizes_item(msg))
    assert await _stored(session_factory) is None


# --- the caps on the merged result of a PATCH ---

_BIG = "x" * 40_000  # under the 64 KB cap alone, over it twice


# (object, the stored value, the PATCH value, the 422 detail)
MERGES_OVER_A_CAP = [
    pytest.param(
        field,
        _keys("s", 150, 25),
        _keys("n", 51, 25),
        f"merged {field} has too many keys (max 200)",
        id=f"{field}-keys",
    )
    for field in _FIELDS
] + [
    pytest.param(
        field,
        {"a": _BIG},
        {"b": _BIG},
        f"merged {field} is too large (max 65536 bytes serialized)",
        id=f"{field}-bytes",
    )
    for field in ("saved_filters", "extras")
]

_OTHERS = {
    "saved_filters": {"devices": {"q": "a"}},
    "page_sizes": {"devices": 25},
    "extras": {"sort:devices": "name"},
}


async def _seed(session_factory, field: str, stored: dict) -> dict:
    row = {**_OTHERS, field: stored}
    async with session_factory() as session:
        session.add(UserPreferences(user_id=USER_ID, **row))
        await session.commit()
    return row


@pytest.mark.parametrize(("field", "stored", "incoming", "detail"), MERGES_OVER_A_CAP)
async def test_a_patch_whose_merge_is_over_a_cap_is_refused_and_changes_nothing(
    client, session_factory, field, stored, incoming, detail
):
    before = await _seed(session_factory, field, stored)
    # The other two objects carry a valid change, which the refusal must not apply.
    others = {name: {"patched": 1} for name in _FIELDS if name != field}
    resp = await client.patch("/preferences", json={field: incoming, **others})
    assert (resp.status_code, resp.json()) == (422, {"detail": detail})
    assert await _stored(session_factory) == before


@pytest.mark.parametrize(("field", "stored", "incoming", "detail"), MERGES_OVER_A_CAP)
async def test_the_service_patch_refuses_a_merge_over_a_cap_and_changes_nothing(
    session_factory, field, stored, incoming, detail
):
    before = await _seed(session_factory, field, stored)
    async with session_factory() as session:
        with pytest.raises(HTTPException) as refused:
            await svc_patch(
                session, USER_ID, **{**{name: None for name in _FIELDS}, field: incoming}
            )
        # `patch` validates before it assigns anything, so a commit of the same
        # session after the refusal writes nothing.
        await session.commit()
    assert (refused.value.status_code, refused.value.detail) == (422, detail)
    assert await _stored(session_factory) == before


@pytest.mark.parametrize("field", _FIELDS)
async def test_a_patch_whose_merge_lands_on_the_key_cap_is_stored(client, session_factory, field):
    await _seed(session_factory, field, _keys("s", 199, 25))
    resp = await client.patch("/preferences", json={field: {"s0": 50, "n0": 25}})
    assert resp.status_code == 200, resp.text
    expected = {**_keys("s", 199, 25), "s0": 50, "n0": 25}
    assert resp.json()[field] == expected
    assert (await _stored(session_factory))[field] == expected
