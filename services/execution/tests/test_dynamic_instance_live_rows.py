"""Execution's count of live dynamic-instance ledger rows, and the retire of a row no
recipe step ran for (issues #2004 and #2005; DYN-HOLD-1, DYN-HOLD-4).

`GET /internal/dynamic-instances/live-count` answers how many `CREATING` or `ACTIVE`
rows name one template or one hypervisor, behind the internal token. The space: a
ledger holding, for the asked template and hypervisor, a row in each status
(`CREATING` with and without a ref, `ACTIVE` with and without a device, `DESTROYED`),
beside foreign rows (another template on the same hypervisor, the same template on
another hypervisor, foreign rows in every status); the key named (template, hypervisor,
both, neither, not a UUID); the token (right, wrong, missing).

`retire_unstarted` retires exactly a `CREATING` row with no ref and no device, and
leaves every other shape, and every other request's row, as it was. Its space is the
full product of status (`CREATING`, `ACTIVE`, `DESTROYED`), ref (none, set), and device
(none, set), twelve shapes (`RETIRE_SHAPES`).

The hold read's fetcher (`_fetch_recipe_hold`) reads "gone" only from the hold route's
own 200 answer (`template_found` false); every 404, whatever its body, is transient.
"""

import itertools
import uuid

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.dynamic_instance import LIVE_PREDICATE, DynamicInstance
from app.routers.executions import LIVE_COUNT_KEY_DETAIL
from app.services.dynamic_instance_service import (
    LIVE_STATUSES,
    count_live_rows,
    retire_unstarted,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)

TOKEN = {"X-Internal-Token": "test-token"}
ROUTE = "/internal/dynamic-instances/live-count"

TEMPLATE = uuid.uuid4()
HYPERVISOR = uuid.uuid4()
OTHER_TEMPLATE = uuid.uuid4()
OTHER_HYPERVISOR = uuid.uuid4()

# (status, instance_ref, has device): every shape a row can hold.
SHAPES = [
    ("CREATING", None, False),
    ("CREATING", "vm-1", False),
    ("ACTIVE", "vm-2", True),
    ("ACTIVE", "vm-3", False),
    ("DESTROYED", "vm-4", False),
    ("DESTROYED", None, False),
]
LIVE_SHAPES = sum(1 for status, _ref, _dev in SHAPES if status in LIVE_STATUSES)

# Every (status, instance_ref, has device) a retire can meet: the full product.
RETIRE_SHAPES = list(
    itertools.product(("CREATING", "ACTIVE", "DESTROYED"), (None, "vm-r"), (False, True))
)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _override_get_db() -> AsyncSession:
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _seed(template_id, hypervisor_id, shapes=SHAPES) -> list[uuid.UUID]:
    request_ids = []
    async with TestSessionLocal() as s:
        for status, ref, has_device in shapes:
            request_id = uuid.uuid4()
            request_ids.append(request_id)
            s.add(
                DynamicInstance(
                    request_id=request_id,
                    reservation_id=uuid.uuid4(),
                    template_id=template_id,
                    hypervisor_id=hypervisor_id,
                    device_id=uuid.uuid4() if has_device else None,
                    instance_ref=ref,
                    status=status,
                )
            )
        await s.commit()
    return request_ids


async def _seed_ledger():
    """Every shape for (TEMPLATE, HYPERVISOR), and as foreign rows for (OTHER_TEMPLATE,
    HYPERVISOR) and (TEMPLATE moved to OTHER_HYPERVISOR) and (OTHER_TEMPLATE,
    OTHER_HYPERVISOR)."""
    await _seed(TEMPLATE, HYPERVISOR)
    await _seed(OTHER_TEMPLATE, HYPERVISOR)
    await _seed(TEMPLATE, OTHER_HYPERVISOR)
    await _seed(OTHER_TEMPLATE, OTHER_HYPERVISOR)


async def _snapshot():
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(DynamicInstance))).scalars().all()
        return sorted((str(r.request_id), r.status, r.instance_ref, str(r.device_id)) for r in rows)


def test_the_index_predicate_is_the_ledgers_live_statuses():
    """The partial indexes and the count filter on LIVE_PREDICATE; its statuses are
    exactly LIVE_STATUSES, the statuses every ledger write treats as live."""
    inside = LIVE_PREDICATE.removeprefix("status IN (").removesuffix(")")
    assert tuple(part.strip().strip("'") for part in inside.split(",")) == LIVE_STATUSES
    indexes = {index.name: index for index in DynamicInstance.__table__.indexes}
    for name, column in (
        ("ix_dynamic_instances_live_template", "template_id"),
        ("ix_dynamic_instances_live_hypervisor", "hypervisor_id"),
    ):
        index = indexes[name]
        assert [c.name for c in index.columns] == [column]
        assert str(index.dialect_options["postgresql"]["where"]) == LIVE_PREDICATE
        assert str(index.dialect_options["sqlite"]["where"]) == LIVE_PREDICATE


@pytest.mark.parametrize(
    "key, value, expected",
    [
        ("template_id", TEMPLATE, 2 * LIVE_SHAPES),
        ("template_id", OTHER_TEMPLATE, 2 * LIVE_SHAPES),
        ("hypervisor_id", HYPERVISOR, 2 * LIVE_SHAPES),
        ("hypervisor_id", OTHER_HYPERVISOR, 2 * LIVE_SHAPES),
        ("template_id", uuid.uuid4(), 0),
        ("hypervisor_id", uuid.uuid4(), 0),
    ],
    ids=["template", "other template", "hypervisor", "other hypervisor", "no rows", "none"],
)
async def test_the_route_counts_live_rows_naming_the_key(client, key, value, expected):
    """CREATING and ACTIVE rows naming the key are counted, with or without a ref or a
    device; DESTROYED rows and rows naming another key are not. A template's rows are
    counted on whichever hypervisor they name, and a hypervisor's whatever template."""
    await _seed_ledger()
    before = await _snapshot()
    resp = await client.get(ROUTE, params={key: str(value)}, headers=TOKEN)
    assert resp.status_code == 200
    assert resp.json() == {"live_rows": expected}
    assert await _snapshot() == before


async def test_each_live_status_counts_and_destroyed_never_does(client):
    """One row at a time: each live shape counts 1, each DESTROYED shape 0."""
    for shape in SHAPES:
        template, hypervisor = uuid.uuid4(), uuid.uuid4()
        await _seed(template, hypervisor, [shape])
        expected = 1 if shape[0] in LIVE_STATUSES else 0
        for key, value in (("template_id", template), ("hypervisor_id", hypervisor)):
            resp = await client.get(ROUTE, params={key: str(value)}, headers=TOKEN)
            assert resp.json() == {"live_rows": expected}, (shape, key)


@pytest.mark.parametrize(
    "params",
    [{}, {"template_id": str(TEMPLATE), "hypervisor_id": str(HYPERVISOR)}],
    ids=["neither", "both"],
)
async def test_the_route_names_exactly_one_key(client, params):
    await _seed_ledger()
    resp = await client.get(ROUTE, params=params, headers=TOKEN)
    assert resp.status_code == 422
    assert resp.json() == {"detail": LIVE_COUNT_KEY_DETAIL}
    assert LIVE_COUNT_KEY_DETAIL == "Name exactly one of template_id or hypervisor_id"


@pytest.mark.parametrize("key", ["template_id", "hypervisor_id"])
async def test_a_key_that_is_not_a_uuid_is_refused(client, key):
    resp = await client.get(ROUTE, params={key: "not-a-uuid"}, headers=TOKEN)
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Internal-Token": "wrong"}, {"Authorization": "Bearer something"}],
    ids=["missing", "wrong", "a user's bearer token only"],
)
async def test_the_route_refuses_without_the_internal_token(client, headers):
    """Only the internal token admits a caller; a forwarded JWT is not one."""
    await _seed_ledger()
    resp = await client.get(ROUTE, params={"template_id": str(TEMPLATE)}, headers=headers)
    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid internal token"}


@pytest.mark.parametrize(
    "kwargs", [{}, {"template_id": TEMPLATE, "hypervisor_id": HYPERVISOR}], ids=["none", "both"]
)
async def test_count_live_rows_takes_exactly_one_key(kwargs):
    async with TestSessionLocal() as s:
        with pytest.raises(ValueError):
            await count_live_rows(s, **kwargs)


@pytest.mark.parametrize("shape", RETIRE_SHAPES, ids=[f"{s}-{r}-{d}" for s, r, d in RETIRE_SHAPES])
async def test_retire_unstarted_retires_only_a_creating_row_with_no_ref_and_no_device(shape):
    """The CAS matches CREATING with neither ref nor device; every other of the twelve
    shapes is left unchanged and reported as not retired. Foreign rows are never
    touched."""
    await _seed(OTHER_TEMPLATE, OTHER_HYPERVISOR)
    (request_id,) = await _seed(TEMPLATE, HYPERVISOR, [shape])
    foreign_before = [row for row in await _snapshot() if row[0] != str(request_id)]
    async with TestSessionLocal() as s:
        retired = await retire_unstarted(s, request_id)
    status, ref, has_device = shape
    expected = status == "CREATING" and ref is None and not has_device
    assert retired is expected
    async with TestSessionLocal() as s:
        row = (
            await s.execute(select(DynamicInstance).where(DynamicInstance.request_id == request_id))
        ).scalar_one()
    assert row.status == ("DESTROYED" if expected else status)
    assert row.instance_ref == ref
    assert (row.device_id is not None) is has_device
    assert [row for row in await _snapshot() if row[0] != str(request_id)] == foreign_before


async def test_retire_unstarted_of_an_unknown_request_writes_nothing():
    await _seed_ledger()
    before = await _snapshot()
    async with TestSessionLocal() as s:
        assert await retire_unstarted(s, uuid.uuid4()) is False
    assert await _snapshot() == before


# --- the hold read's fetcher (_fetch_recipe_hold, DYN-HOLD-3) --------------------------

HOLD_TEMPLATE = str(uuid.uuid4())
HOLD_HYPERVISOR = str(uuid.uuid4())
GOOD_HOLD = {
    "template_found": True,
    "driver_id": str(uuid.uuid4()),
    "hypervisor_id": HOLD_HYPERVISOR,
    "hypervisor_found": True,
}


def _hold_client(status, body, sent):
    import httpx

    def handler(request):
        sent.append(request)
        if isinstance(body, bytes):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    "body",
    [GOOD_HOLD, {**GOOD_HOLD, "driver_id": None, "hypervisor_found": False}],
    ids=["found", "no driver, hypervisor gone"],
)
async def test_the_hold_read_returns_a_200_body_holding_the_four_fields(body):
    from app.config import settings
    from app.services.wiring.upstream import RECIPE_HOLD_READ_TIMEOUT_SECONDS, _fetch_recipe_hold

    sent = []
    async with _hold_client(200, body, sent) as client:
        assert await _fetch_recipe_hold(HOLD_TEMPLATE, HOLD_HYPERVISOR, client) == body
    [request] = sent
    assert str(request.url) == (
        f"{settings.inventory_service_url}/templates/{HOLD_TEMPLATE}"
        f"/recipe-hold/{HOLD_HYPERVISOR}/internal"
    )
    assert request.headers["X-Internal-Token"] == settings.internal_api_token
    assert request.extensions["timeout"]["read"] == RECIPE_HOLD_READ_TIMEOUT_SECONDS == 18.0


GONE_HOLD = {
    "template_found": False,
    "driver_id": None,
    "hypervisor_id": None,
    "hypervisor_found": True,
}


@pytest.mark.parametrize(
    "body",
    [GONE_HOLD, {**GONE_HOLD, "hypervisor_found": False}],
    ids=["hypervisor there", "hypervisor gone too"],
)
async def test_the_hold_routes_own_template_gone_answer_is_none(body):
    """The route says the template is gone inside a 200 (`template_found` false); that
    answer alone reads as None."""
    from app.services.wiring.upstream import _fetch_recipe_hold

    async with _hold_client(200, body, []) as client:
        assert await _fetch_recipe_hold(HOLD_TEMPLATE, HOLD_HYPERVISOR, client) is None


@pytest.mark.parametrize(
    "body",
    [
        {"detail": "Not Found"},
        {"detail": "Template not found"},
        b"404 page not found\n",
        b"",
        GONE_HOLD,
        GOOD_HOLD,
    ],
    ids=[
        "FastAPI's missing route",
        "the old route's own text",
        "the gateway's text",
        "empty",
        "a gone body",
        "a found body",
    ],
)
async def test_a_404_is_transient_whatever_its_body(body):
    """The hold route never answers 404, so a 404 says nothing about the template: an
    inventory without the route (a split upgrade) answers FastAPI's `{"detail": "Not
    Found"}`, and reading that as gone would retire the row and dead-letter the create.
    Every 404 raises TransientUpstreamError, so the event is redelivered."""
    from app.services.wiring.upstream import TransientUpstreamError, _fetch_recipe_hold

    async with _hold_client(404, body, []) as client:
        with pytest.raises(TransientUpstreamError) as excinfo:
            await _fetch_recipe_hold(HOLD_TEMPLATE, HOLD_HYPERVISOR, client)
    assert str(excinfo.value) == f"hold template {HOLD_TEMPLATE}: upstream 404"


@pytest.mark.parametrize("status", [201, 204, 301, 401, 403, 409, 410, 422, 500, 503])
async def test_every_other_status_of_the_hold_read_is_transient(status):
    from app.services.wiring.upstream import TransientUpstreamError, _fetch_recipe_hold

    async with _hold_client(status, GOOD_HOLD, []) as client:
        with pytest.raises(TransientUpstreamError) as excinfo:
            await _fetch_recipe_hold(HOLD_TEMPLATE, HOLD_HYPERVISOR, client)
    assert str(excinfo.value) == f"hold template {HOLD_TEMPLATE}: upstream {status}"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        [GOOD_HOLD],
        {k: v for k, v in GOOD_HOLD.items() if k != "driver_id"},
        {k: v for k, v in GOOD_HOLD.items() if k != "hypervisor_id"},
        {k: v for k, v in GOOD_HOLD.items() if k != "hypervisor_found"},
        {k: v for k, v in GOOD_HOLD.items() if k != "template_found"},
        {k: v for k, v in GONE_HOLD.items() if k != "hypervisor_found"},
        {k: v for k, v in GONE_HOLD.items() if k != "driver_id"},
        {**GOOD_HOLD, "template_found": "false"},
        {**GOOD_HOLD, "template_found": None},
        {**GOOD_HOLD, "template_found": 0},
        {**GOOD_HOLD, "driver_id": 7},
        {**GOOD_HOLD, "hypervisor_id": ["x"]},
        {**GOOD_HOLD, "hypervisor_found": "true"},
        {**GOOD_HOLD, "hypervisor_found": None},
        {**GOOD_HOLD, "hypervisor_found": 1},
    ],
    ids=[
        "not json",
        "a list",
        "no driver_id",
        "no hypervisor_id",
        "no hypervisor_found",
        "no template_found",
        "gone without hypervisor_found",
        "gone without driver_id",
        "template_found a string",
        "template_found null",
        "template_found a number",
        "driver_id a number",
        "hypervisor_id a list",
        "found a string",
        "found null",
        "found a number",
    ],
)
async def test_a_malformed_hold_body_is_transient(body, request):
    from app.services.wiring.upstream import TransientUpstreamError, _fetch_recipe_hold

    async with _hold_client(200, body, []) as client:
        with pytest.raises(TransientUpstreamError) as excinfo:
            await _fetch_recipe_hold(HOLD_TEMPLATE, HOLD_HYPERVISOR, client)
    reason = {"not json": "not_json", "a list": "wrong_type"}.get(
        request.node.callspec.id, "wrong_field"
    )
    assert str(excinfo.value) == (
        f"hold template {HOLD_TEMPLATE}: upstream answered with a malformed body ({reason})"
    )
