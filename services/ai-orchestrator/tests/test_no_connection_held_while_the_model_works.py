"""No pooled connection is held while the model works (AI-POOL-1, issue #2557).

Every billable route but the device plans' runs on a service whose pool has ONE connection:
while its model call is out, another person's quota read answers, which it can do only when
the route's own session gave the connection back. The quota is on, so every route has read
the database before it asks. At each request to another service the pool's own count is
taken. The device plans' tests, and every other test of this suite, are judged by
`conftest.py`; the source is read by `tests/unit/test_ai_no_wait_in_a_transaction.py`.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.conversation import AssistantConversation, AssistantMessage, MessageRole
from app.models.recipe_draft import RecipeDraft
from app.routes.generate import _inventory_provider
from app.routes.reservation_assistant import get_reservation_seed_dep
from app.services.ai_client import AIClient, get_ai_client
from app.services.inventory_client import InventorySummary
from app.services.llm_provider import AIError
from app.services.reservation_context import ReservationSeed
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

USER, RESERVATION, DRAFT, CONVERSATION = (uuid.uuid4() for _ in range(4))
INTERNAL_TOKEN = "internal-token-of-this-test"
SIGNALS = {"purpose": "lab", "device_ids": [str(uuid.uuid4())], "categories": ["Training"]}


def _headers(user: uuid.UUID = USER) -> dict:
    claims = {"sub": str(user), "role": "admin", "exp": datetime.now(UTC) + timedelta(minutes=5)}
    token = jwt.encode(claims, settings.secret_key, algorithm=settings.algorithm)
    return {"Authorization": f"Bearer {token}", "X-Internal-Token": INTERNAL_TOKEN}


class _Service:
    """The app on a pool of one, a model that answers nothing until it is let go, and the
    pool's count of connections in use at every other wait."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.asked, self.let_go = asyncio.Event(), asyncio.Event()
        self.in_use: list[tuple[str, int]] = []

    def waits_on(self, what: str) -> None:
        self.in_use.append((what, self.engine.pool.checkedout()))

    async def call(self, **_kwargs):
        self.waits_on("the model")
        self.asked.set()
        await self.let_go.wait()
        raise AIError("the test is over")

    async def call_stream(self, **kwargs):
        yield await self.call(**kwargs)

    async def session(self):
        async with self.sessions() as session:
            yield session

    async def seed(self) -> ReservationSeed:
        self.waits_on("the reservation")
        return ReservationSeed(reservation={"id": str(RESERVATION)})

    async def inventory(self) -> InventorySummary:
        self.waits_on("inventory")
        return InventorySummary({"sw": 1}, {"sw": "tpl-sw"})


@pytest.fixture
async def service(monkeypatch, tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/ai.db",
        poolclass=AsyncAdaptedQueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=2,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    service = _Service(engine)
    async with service.sessions() as db:
        db.add(AssistantConversation(id=CONVERSATION, **_owned(), seed_block="s"))
        db.add(_message(MessageRole.USER, 0))
        db.add(_message(MessageRole.ASSISTANT, 1))
        files = {"driver_py": "x = 1", "driver_metadata_json": "{}"}
        db.add(RecipeDraft(id=DRAFT, user_id=USER, prompt="p", valid=False, attempts=1, **files))
        await db.commit()

    send = httpx.AsyncClient.send

    async def answer(self, request, **kwargs):
        if isinstance(self._transport, httpx.ASGITransport):
            return await send(self, request, **kwargs)
        service.waits_on(request.url.path)
        return httpx.Response(404, json={}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", answer)
    for name, value in {
        "ai_api_key": "sk-ant-fake",
        "ai_daily_token_quota": 1_000_000,
        "ai_recipe_authoring_enabled": True,
        "ai_purpose_classification_enabled": True,
        "ai_purpose_include_transcripts": True,
        "internal_api_token": INTERNAL_TOKEN,
    }.items():
        monkeypatch.setattr(settings, name, value)
    app.dependency_overrides[get_db] = service.session
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=service, max_tokens=64)
    app.dependency_overrides[get_reservation_seed_dep] = lambda: service.seed
    app.dependency_overrides[_inventory_provider] = lambda: service.inventory
    yield service
    app.dependency_overrides.clear()
    await engine.dispose()


def _owned() -> dict:
    return {"user_id": USER, "reservation_id": RESERVATION}


def _message(role: MessageRole, position: int) -> AssistantMessage:
    said = [{"type": "text", "text": "words"}]
    return AssistantMessage(
        conversation_id=CONVERSATION, role=role, content_blocks=said, position=position
    )


ASSISTANT = f"/reservations/{RESERVATION}/assistant"
LATER = {"question": "q", "conversation_id": str(CONVERSATION)}
ENDED = {
    **SIGNALS,
    "reservation_id": str(RESERVATION),
    "user_id": str(USER),
    "start_time": "2026-01-01T00:00:00Z",
    "end_time": "2026-01-02T00:00:00Z",
    "status": "COMPLETED",
}
# The request of each route, and what it waits on before the model.
ROUTES = {
    "generate": (("/generate", {"data": {"prompt": "two routers"}}), {"inventory"}),
    "first question": ((ASSISTANT, {"json": {"question": "q"}}), {"the reservation"}),
    "first question, streamed": (
        (f"{ASSISTANT}/stream", {"json": {"question": "q"}}),
        {"the reservation"},
    ),
    "later question": ((ASSISTANT, {"json": LATER}), set()),
    "later question, streamed": ((f"{ASSISTANT}/stream", {"json": LATER}), set()),
    "suggest-identity": (("/templates/suggest-identity", {"json": {"name": "sw"}}), set()),
    "recipe draft": (("/recipes/draft", {"json": {"prompt": "p"}}), set()),
    "recipe refine": ((f"/recipes/draft/{DRAFT}/refine", {"json": {"feedback": "f"}}), set()),
    "purpose preview": (("/classify-purpose/preview", {"json": SIGNALS}), {"/devices/batch"}),
    "purpose at the end": (
        ("/internal/classify-purpose", {"json": ENDED}),
        {f"/internal/forks/{RESERVATION}"},
    ),
}


@pytest.mark.parametrize("route", ROUTES)
async def test_the_pools_one_connection_is_free_while_the_model_works(service, route):
    (path, body), before_the_model = ROUTES[route]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        going = asyncio.create_task(client.post(path, headers=_headers(), **body))
        asked = asyncio.create_task(service.asked.wait())
        await asyncio.wait({going, asked}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        try:
            assert asked.done(), going.done() and going.result().text
            quota = await client.get("/quota", headers=_headers(uuid.uuid4()))
            assert quota.status_code == 200, quota.text
        finally:
            service.let_go.set()
            await going
            asked.cancel()
    assert {what for what, in_use in service.in_use if in_use} == set()
    waited_on = {what for what, _ in service.in_use}
    assert before_the_model <= waited_on, waited_on
