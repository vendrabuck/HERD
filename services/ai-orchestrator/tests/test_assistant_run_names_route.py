"""Both assistant routes tell the dispatcher who is asking (issue #2178, AI-TOOL-17):
the asker's own runs are named from the claims of the token the request carried. The
real ToolDispatcher runs over `tests/_run_world.py`; the AI is a stub that makes the one
call and answers with the result it was handed."""

import functools
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import jwt
import pytest
from app import config as config_module
from app.database import Base, engine
from app.main import app
from app.routes import reservation_assistant as route_module
from app.routes.reservation_assistant import get_reservation_seed_dep
from app.services.ai_client import AssistantDone, AssistantTurnResult, get_ai_client
from app.services.reservation_context import ReservationSeed
from app.services.tools import ASKER_DESCRIPTION, OTHER_USER_DESCRIPTION, ToolDispatcher
from httpx import ASGITransport, AsyncClient

from tests import _run_world as world

ME = uuid.uuid4()


class _OneCallAI:
    async def answer_reservation_question_with_tools(self, *, dispatcher, **_kwargs):
        result = await dispatcher.dispatch("list_executions_for_reservation", {})
        return AssistantTurnResult(
            answer=result["content"],
            usage=SimpleNamespace(input_tokens=1, output_tokens=1),
            stop_reason="end_turn",
            iteration=1,
            segments=[],
        )

    async def answer_reservation_question_streaming(self, **kwargs):
        yield AssistantDone(result=await self.answer_reservation_question_with_tools(**kwargs))


@pytest.fixture(autouse=True)
async def _wired(monkeypatch):
    rows = [
        world.run("mine", world.DUT, world.MGMT_DRIVER, str(ME), "user"),
        world.run("theirs", world.DUT, world.MGMT_DRIVER, world.OTHER_USER, "user"),
    ]

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/runs"):
            return httpx.Response(200, json={"items": rows})
        return httpx.Response(404)

    async def seed() -> ReservationSeed:
        return ReservationSeed(reservation={"id": str(world.RESERVATION_ID)})

    monkeypatch.setattr(config_module.settings, "ai_api_key", "sk-ant-fake")
    app.dependency_overrides[get_ai_client] = _OneCallAI
    app.dependency_overrides[get_reservation_seed_dep] = lambda: seed
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(
            route_module, "ToolDispatcher", functools.partial(ToolDispatcher, http_client=client)
        )
        yield
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.mark.parametrize("route", ["assistant", "assistant/stream"])
@pytest.mark.parametrize(
    ("claims", "expected"), [({"username": "gail"}, "gail"), ({}, ASKER_DESCRIPTION)]
)
async def test_the_askers_own_run_is_named_from_their_token(route, claims, expected):
    settings = config_module.settings
    expires = datetime.now(timezone.utc) + timedelta(minutes=5)
    token = jwt.encode(
        {"sub": str(ME), "role": "user", "exp": expires, **claims},
        settings.secret_key,
        algorithm=settings.algorithm,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/reservations/{world.RESERVATION_ID}/{route}",
            json={"question": "who ran what?"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200, resp.text
    if route == "assistant":
        answer = resp.json()["answer"]
    else:
        (done,) = [f for f in resp.text.split("\n\n") if f.startswith("event: done\n")]
        answer = json.loads(done.split("data: ", 1)[1])["answer"]
    mine, theirs = json.loads(answer)["items"]
    assert (mine["user_name"] or mine["user_description"]) == expected
    assert (theirs["user_name"], theirs["user_description"]) == (None, OTHER_USER_DESCRIPTION)
