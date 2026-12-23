"""An assistant turn whose tool gets an answer it cannot read, through both assistant
routes (issue #2249, AI-TOOL-18, AI-WRITE-5, AI-TURN-3, AI-TURN-6).

The real loop and the real dispatcher run against a scripted provider (no model is
called) and the peers of test_tools_peer_answers.py. Each test checks the four places an
outcome shows: what the model is handed on its next call, what the turn stores, what the
response tells the person, and what reached inventory.
"""

import json
import uuid

import httpx
import pytest
from app import config as config_module
from app.config import settings
from app.database import Base, engine
from app.main import app
from app.models.conversation import MessageRole
from app.routes.reservation_assistant import _pending_apply_from_side_effects
from app.services import tools
from app.services.ai_client import INCOMPLETE_AFTER_TOOLS_ANSWER
from app.services.llm_provider import (
    ProviderResponse,
    StreamDone,
    TextBlock,
    TextDelta,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)
from app.services.tools import ToolDispatcher

from tests.test_assistant_deep_tool_input_route import (
    RESERVATION_ID,
    _post,
    _sse,
    _stored,
    _use,
    get_ai_client,
)
from tests.test_tools_peer_answers import (
    CALLS,
    DEVICE,
    JOB,
    JOB_ROW,
    MARKER,
    VERSION,
    Peers,
    _body,
    _without,
)

ANSWER = "Done; look at the device's page."
CREATE, SCHEDULE = "propose_config_change", "schedule_config_apply"
WRITE_OF = {CREATE: "create", SCHEDULE: "schedule"}
NOTE_OF = {
    CREATE: tools.VERSION_STORED_UNREAD_NOTE,
    SCHEDULE: tools.DRY_RUN_SCHEDULED_UNREAD_NOTE,
}
UNREADABLE = [
    pytest.param(f"<p>{MARKER}".encode(), "not_json", id="html"),
    pytest.param("too_deep", "too_deep", id="deep"),
    pytest.param(b"null", "wrong_type", id="null"),
    pytest.param(b"{}", "wrong_field", id="empty"),
]


class _Script:
    """Calls each tool of `names`, one a reply, then answers, or raises `end`."""

    def __init__(self, *names: str, end: Exception | None = None) -> None:
        self.names = names
        self.end = end
        self.calls: list[list] = []

    def _reply(self, messages) -> ProviderResponse:
        step = len(self.calls)
        self.calls.append(list(messages))
        if step < len(self.names):
            name = self.names[step]
            call = ToolUseBlock(id=f"toolu_{step}", name=name, input=dict(CALLS[name]))
            return ProviderResponse([call], "tool_use", Usage(5, 5), "scripted")
        if self.end is not None:
            raise self.end
        return ProviderResponse([TextBlock(text=ANSWER)], "end_turn", Usage(5, 5), "scripted")

    async def call(self, *, messages, **_kwargs) -> ProviderResponse:
        return self._reply(messages)

    async def call_stream(self, *, messages, **_kwargs):
        response = self._reply(messages)
        for block in response.content:
            if isinstance(block, TextBlock):
                yield TextDelta(text=block.text)
        yield StreamDone(response=response)

    def handed_back(self, step: int) -> ToolResultBlock:
        """The result of call `step` as the next provider call carries it."""
        (block,) = self.calls[step + 1][-1].content
        assert isinstance(block, ToolResultBlock)
        return block


@pytest.fixture(autouse=True)
async def _tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
def turn(monkeypatch):
    """Run one first turn on a route; answers the response body, whichever route it was."""
    monkeypatch.setattr(config_module.settings, "ai_api_key", "sk-ant-fake")
    monkeypatch.setattr(settings, "ai_write_tools_enabled", True)
    from app.routes.reservation_assistant import get_reservation_seed_dep
    from app.services.reservation_context import ReservationSeed

    async def gather() -> ReservationSeed:
        return ReservationSeed(reservation={"id": str(uuid.uuid4())})

    app.dependency_overrides[get_reservation_seed_dep] = lambda: gather
    real_init = ToolDispatcher.__init__

    async def run(path: str, script: _Script, peers: Peers) -> dict:
        # `_post` asks about its own module's reservation.
        reservation = {"id": str(RESERVATION_ID), "device_ids": [DEVICE]}
        peers.bad["reservation"] = json.dumps(reservation).encode()

        def init(self, **kwargs):
            client = httpx.AsyncClient(transport=httpx.MockTransport(peers))
            real_init(self, **{**kwargs, "http_client": client})
            self._owned_client = True

        monkeypatch.setattr(ToolDispatcher, "__init__", init)
        _use(script)
        assert get_ai_client in app.dependency_overrides
        resp = await _post(path, uuid.uuid4(), {"question": "rename it"})
        assert resp.status_code == 200, resp.text
        assert MARKER not in resp.text
        if path == "assistant":
            return resp.json()
        event, data = _sse(resp.text)[-1]
        assert event == "done", data
        return data

    return run


BOTH_ROUTES = pytest.mark.parametrize("path", ["assistant", "assistant/stream"])


@BOTH_ROUTES
@pytest.mark.parametrize("tool", [CREATE, SCHEDULE])
@pytest.mark.parametrize("body,reason", UNREADABLE)
async def test_a_write_that_landed_is_never_told_as_failed(turn, path, tool, body, reason):
    script, peers = _Script(tool), Peers(**{WRITE_OF[tool]: _body(body)})
    answer = await turn(path, script, peers)

    handed = script.handed_back(0)
    assert handed.is_error is False
    told = json.loads(handed.content)
    assert (told["answer_unreadable"], told["note"]) == (reason, NOTE_OF[tool])
    assert MARKER not in handed.content

    assert [(c["name"], c["error"]) for c in answer["tool_calls"]] == [(tool, None)]
    assert (answer["answer"], answer["incomplete"]) == (ANSWER, None)
    # The dialog polls a job by its id, and no id is known.
    assert answer["pending_apply"] is None

    stored = await _stored(answer["conversation_id"])
    (result,) = next(blocks for role, blocks in stored if role == MessageRole.TOOL)
    assert (result["content"], result["is_error"]) == (handed.content, False)
    assert peers.writes == [WRITE_OF[tool]]


@BOTH_ROUTES
@pytest.mark.parametrize("tool", [CREATE, SCHEDULE])
async def test_a_turn_that_fails_after_an_unread_write_is_kept(turn, path, tool):
    """The write is recorded as a side effect, so a later failure does not lose the turn."""
    script = _Script(tool, end=RuntimeError("later"))
    answer = await turn(path, script, Peers(**{WRITE_OF[tool]: b"null"}))
    assert (answer["stop_reason"], answer["incomplete"]) == ("incomplete", "ai_error")
    assert answer["answer"] == INCOMPLETE_AFTER_TOOLS_ANSWER
    assert answer["pending_apply"] is None
    assert [(c["name"], c["error"]) for c in answer["tool_calls"]] == [(tool, None)]
    stored = await _stored(answer["conversation_id"])
    (result,) = next(blocks for role, blocks in stored if role == MessageRole.TOOL)
    assert json.loads(result["content"])["note"] == NOTE_OF[tool]


@BOTH_ROUTES
async def test_a_job_whose_answer_is_read_still_opens_the_dialog(turn, path):
    """The control for `pending_apply`."""
    answer = await turn(path, _Script(CREATE, SCHEDULE), Peers())
    pending = answer["pending_apply"]
    assert (pending["job_id"], pending["version_id"], pending["dry_run"]) == (JOB, VERSION, True)


@BOTH_ROUTES
@pytest.mark.parametrize(
    "job", [{**JOB_ROW, "status": None}, _without(JOB_ROW, "status")], ids=["null", "absent"]
)
async def test_a_job_without_a_usable_status_opens_the_dialog(turn, path, job):
    """AI-TURN-3: the dialog goes by the job's id, which is known."""
    answer = await turn(path, _Script(SCHEDULE), Peers(schedule=json.dumps(job).encode()))
    assert answer["pending_apply"]["job_id"] == JOB
    assert [(c["name"], c["error"]) for c in answer["tool_calls"]] == [(SCHEDULE, None)]


@BOTH_ROUTES
async def test_a_payload_that_could_not_be_checked_is_not_written(turn, path):
    peers = Peers(template=json.dumps({"id": "x"}).encode())
    script = _Script(CREATE)
    answer = await turn(path, script, peers)
    refusal = "could not load device template; refusing to write"
    assert script.handed_back(0).is_error is True
    assert json.loads(script.handed_back(0).content)["message"] == refusal
    assert [c["error"] for c in answer["tool_calls"]] == [refusal]
    assert peers.writes == []


@BOTH_ROUTES
@pytest.mark.parametrize("body,reason", UNREADABLE[:3])
async def test_a_read_that_cannot_be_used_reaches_the_model_as_fixed_text(turn, path, body, reason):
    script = _Script("list_device_config_history")
    answer = await turn(path, script, Peers(listing=_body(body)))
    handed = script.handed_back(0)
    text = tools.UNREADABLE_ANSWER_ERROR.format(tool="list_device_config_history", reason=reason)
    assert handed.is_error is True
    assert json.loads(handed.content) == {"is_error": True, "message": text}
    assert [c["error"] for c in answer["tool_calls"]] == [text]


def test_the_dialog_names_the_most_recent_job_or_none():
    """An earlier job of the turn never stands in for the last one, whose id is unknown."""
    dispatcher = ToolDispatcher(token="t", reservation_id=uuid.uuid4())
    read = {
        "kind": "scheduled_apply",
        "job_id": JOB,
        "version_id": VERSION,
        "device_id": VERSION,
        "dry_run": True,
        "scheduled_for": "2027-01-01T00:00:00+00:00",
    }
    unread = {**read, "job_id": None}
    dispatcher.side_effects = [read, unread]
    assert _pending_apply_from_side_effects(dispatcher) is None
    dispatcher.side_effects = [unread, read]
    assert str(_pending_apply_from_side_effects(dispatcher).job_id) == JOB
