"""This service's AI paths against the test stacks' AI mock, over real HTTP (issue #1408).

The gate, CI, and nightly stacks point the ai-orchestrator at infra/ai-mock/ai_mock.py
(docker-compose.ai-mock.yml). These tests start that same module on a loopback port and
drive it through this service's own provider classes and AIClient, with each provider's
real SDK on the wire, so a change on either side that would break the stack tests
fails here first, with no stack: the SDK request shape the mock reads, the response
shape the SDK parses, the forced tool calls of generate, classify, and identity (and their
fallback under auto when the forced choice is refused, issue #1950), the assistant's
tool loop, and streaming.

Streaming is where the two providers differ, and why the stacks run the mock in
Anthropic mode: the Anthropic provider streams natively (the answer arrives as
several token events), the OpenAI provider has no `call_stream` and falls back to
one token event carrying the whole answer.

The tests named `test_stack_twin_*` are the in-process twins of exact expectations in
the stack suites (tests/integration and tests/e2e): each sends the mock the request the
product sends for that stack test, with the settings docker-compose.ai-mock.yml fixes,
and asserts the string or value the stack test expects, so a mismatch between the two
shows here, with no stack.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tarfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
import yaml
from app import config as config_module
from app.database import Base, engine
from app.main import app
from app.routes import recipes
from app.routes.generate import _inventory_provider, _window_inventory_provider
from app.schemas.generate import GenerateResponse
from app.services import (
    device_plan,
    device_plan_columns,
    device_plan_proposal,
    docs_sources,
    purpose_signals,
    recipe_author,
)
from app.services import generator as generator_module
from app.services.ai_client import (
    IDENTITY_SUGGEST_TOOL,
    PROVIDER_REFUSED_ERRORS,
    AIClient,
    AIError,
    AIReplyCutError,
    AssistantDone,
    AssistantToken,
    _provider_construction_cache,
    get_ai_client,
)
from app.services.device_plan import PlanRefused
from app.services.device_plan_table import read_table
from app.services.inventory_client import InventorySummary
from app.services.llm_provider import (
    Message,
    TextBlock,
    ToolChoiceTool,
    ToolSchema,
    ToolUseBlock,
    Usage,
)
from app.services.providers.anthropic_provider import AnthropicProvider
from app.services.providers.openai_provider import OpenAICompatProvider
from app.services.purpose_classifier import classify_purpose
from app.services.reservation_context import ReservationSeed, render_seed_block
from app.services.tools import ToolDispatcher
from sqlalchemy.ext.asyncio import AsyncSession

from tests import _path_world as path_world
from tests import _run_world as run_world
from tests._pdf_builders import pages_pdf, text_page
from tests._plan_world import SECTIONS

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MOCK_PATH = _REPO_ROOT / "infra" / "ai-mock" / "ai_mock.py"
_spec = importlib.util.spec_from_file_location("herd_ai_mock_round_trip", _MOCK_PATH)
ai_mock = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ai_mock
_spec.loader.exec_module(ai_mock)

DEVICE = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def mock_port():
    server = ai_mock.MockServer(("127.0.0.1", 0))
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.fixture(params=["anthropic", "openai_compat"])
async def provider(request, mock_port):
    if request.param == "anthropic":
        built = AnthropicProvider(
            api_key="", model=ai_mock.MODEL, base_url=f"http://127.0.0.1:{mock_port}"
        )
    else:
        built = OpenAICompatProvider(
            api_key="", base_url=f"http://127.0.0.1:{mock_port}/v1", model=ai_mock.MODEL
        )
    yield request.param, built
    await built._client.close()


@pytest.fixture
def ai(provider):
    return AIClient(provider=provider[1], max_tokens=1024)


class _Dispatcher:
    """Answers get_device with a fixed device and records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def dispatch(self, name: str, args: dict) -> dict:
        self.calls.append((name, args))
        return {"content": '{"name": "mock-round-trip-device"}', "is_error": False}


async def test_generate_gets_one_device_of_the_first_available_template(ai):
    inventory = InventorySummary(
        {"b-switch": 0, "c-router": 2, "a-firewall": 1},
        {"b-switch": "1", "c-router": "2", "a-firewall": "3"},
        {"a-firewall": ("Acme", "F1")},
    )
    raw, usage = await ai.propose_topology(
        inventory_block=inventory.to_prompt_block(),
        user_prompt="a lab",
        file_context="=== FILE: notes.txt ===\nHERDMARK-ROUND-TRIP",
        template_names=sorted(inventory.template_names),
    )
    proposal = GenerateResponse.model_validate(raw)
    assert [(d.role, d.template_name) for d in proposal.devices] == [
        ("mock-device-1", "a-firewall")
    ]
    assert proposal.edges == []
    assert proposal.notes == (
        "herd-ai-mock saw 1 attached file(s): notes.txt; markers: HERDMARK-ROUND-TRIP"
    )
    assert usage.input_tokens > 0 and usage.output_tokens > 0


async def test_classify_gets_the_category_the_purpose_names(ai):
    categories = ["other", "qa_regression", "training"]
    result, usage = await classify_purpose(
        ai,
        categories=categories,
        signals_block="<purpose_text>weekly qa_regression pass</purpose_text>",
    )
    assert result == {
        "distribution": [
            {"category": "qa_regression", "probability": 0.8},
            {"category": "other", "probability": 0.2},
            {"category": "training", "probability": 0.0},
        ],
        "rationale": "herd-ai-mock: the purpose text names qa_regression",
    }
    assert usage.input_tokens > 0


async def test_identity_gets_the_fixed_identity(ai):
    result, _usage = await ai.suggest_template_identity(name="EX4300", description="a switch")
    assert result == {
        "vendor": "HERD AI Mock",
        "model": "EX4300",
        "part_number": None,
        "confidence": "low",
        "reasoning": "herd-ai-mock: a fixed identity for every template",
    }


async def test_a_device_draft_and_its_refinement_come_back_as_rows(ai):
    """The message and the tool the product builds are what the mock's builder reads."""
    fields = device_plan.template_fields(SECTIONS)
    tool = device_plan.build_draft_tool(fields)
    text = "Two leaves:\nleaf-01 10.0.0.1 port=830\nleaf-02 10.0.0.2"
    answer, usage = await ai.draft_devices(
        message=device_plan.user_message("Leaf Switch 7050", fields, text), tool=tool
    )
    drafted, explanation = device_plan.read_answer(answer, fields)
    assert [(d.name, d.values) for d in drafted] == [
        ("leaf-01", {"ip": "10.0.0.1", "port": 830}),
        ("leaf-02", {"ip": "10.0.0.2"}),
    ]
    assert explanation == "herd-ai-mock: 2 device(s) drafted" and usage.input_tokens > 0

    rows = device_plan.plan_rows(drafted, fields, device_plan.KnownText(text))
    remark = "leaf-02 10.0.0.9\nherd-ai-mock:drop leaf-01"
    answer, _usage = await ai.draft_devices(
        message=device_plan.user_message("Leaf Switch 7050", fields, remark, rows), tool=tool
    )
    assert answer["devices"] == [{"name": "leaf-02", "values": {"ip": "10.0.0.9"}}]


async def test_a_table_comes_back_as_a_mapping_of_its_columns(ai):
    fields = device_plan.template_fields(SECTIONS)
    raw = b"Hostname,ip address,PW,SSH port,Rack\nleaf-01,10.0.0.1,S3cret,830,r1\n"
    shown = device_plan_columns.shown_columns(read_table(raw, None, 1), fields)
    offered = [column for column in shown if column.held_back is None]
    answer, _usage = await ai.map_columns(
        message=device_plan_columns.mapping_message("Leaf Switch 7050", fields, offered),
        tool=device_plan_columns.build_mapping_tool(offered, fields),
    )
    mapping, explanation = device_plan_columns.read_mapping(answer, shown, fields, {})
    assert (mapping.name_column, mapping.column_of) == (1, {"ip": 2, "port": 4})
    assert explanation == "herd-ai-mock: 2 column(s) mapped"


async def test_a_description_comes_back_as_a_template(ai):
    text = "vendor: Arista\nfield: IP address\nfield: Login password"
    answer, usage = await ai.propose_template(message=device_plan_proposal.proposal_message(text))
    read = device_plan_proposal.read_proposal(answer)
    assert (read.vendor, read.model, usage.input_tokens > 0) == ("Arista", None, True)
    assert [(f.key, f.type) for f in read.sections[0].fields] == [
        ("ip_address", "string"),
        ("login_password", "password"),
    ]


@pytest.mark.parametrize("directive", ["add-secret", "add-default", "add-driver", "many-fields"])
async def test_a_template_with_more_than_a_structure_is_refused(ai, directive):
    text = f"field: IP address\nherd-ai-mock:{directive}"
    answer, _usage = await ai.propose_template(message=device_plan_proposal.proposal_message(text))
    with pytest.raises(PlanRefused) as refused:
        device_plan_proposal.read_proposal(answer)
    many = directive == "many-fields"
    assert refused.value.code == ("too_many_fields" if many else "proposal_unreadable")


async def test_the_assistant_loop_dispatches_the_scripted_call_and_answers_from_its_result(ai):
    dispatcher = _Dispatcher()
    question = (
        f"<reservation>seed</reservation>\n\n<question>\nherd-ai-mock:read {DEVICE}\n</question>"
    )
    result = await ai.answer_reservation_question_with_tools(
        messages=[Message(role="user", content=[TextBlock(text=question)])],
        dispatcher=dispatcher,
    )
    assert dispatcher.calls == [("get_device", {"device_id": DEVICE})]
    assert result.answer == "herd-ai-mock answer: the device is named mock-round-trip-device"
    assert result.iteration == 2
    assert result.stop_reason == "end_turn"


async def test_an_unscripted_request_is_an_ai_error(ai):
    with pytest.raises(AIError):
        await ai.draft_devices(message="x", tool=ToolSchema("summarize", "d", {"type": "object"}))


async def test_streaming_arrives_in_pieces_only_from_the_anthropic_provider(provider, ai):
    name, _built = provider
    events = [
        event
        async for event in ai.answer_reservation_question_streaming(
            messages=[Message(role="user", content=[TextBlock(text="hello")])],
            dispatcher=_Dispatcher(),
        )
    ]
    tokens = [e.text for e in events if isinstance(e, AssistantToken)]
    assert "".join(tokens) == ai_mock.DEFAULT_ANSWER
    assert isinstance(events[-1], AssistantDone)
    assert events[-1].result.answer == ai_mock.DEFAULT_ANSWER
    if name == "anthropic":
        assert len(tokens) == len(ai_mock.DEFAULT_ANSWER.split())
    else:
        assert len(tokens) == 1


# --- The generate route, in process, with the mock as its provider -----------------


@pytest.fixture
async def generate_on_the_mock(mock_port, monkeypatch):
    """POST /generate through the real app: auth, the upload reader, the generator, and
    the Anthropic provider against the mock; only inventory and cabling are canned (one
    template with one available device, everything cabled)."""
    monkeypatch.setattr(config_module.settings, "ai_base_url", f"http://127.0.0.1:{mock_port}")
    monkeypatch.setattr(config_module.settings, "ai_provider", "anthropic")
    provider = AnthropicProvider(
        api_key="", model=ai_mock.MODEL, base_url=f"http://127.0.0.1:{mock_port}"
    )
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=1024)

    async def _inventory() -> InventorySummary:
        return InventorySummary({"mock-template": 1}, {"mock-template": "tpl-1"})

    app.dependency_overrides[_inventory_provider] = lambda: _inventory

    async def _devices(token, template_id, count):
        return [{"id": "dev-1", "name": "dev-1", "template_id": template_id, "status": "AVAILABLE"}]

    async def _pathfind(token, pairs):
        return {}

    monkeypatch.setattr(generator_module, "fetch_available_devices", _devices)
    monkeypatch.setattr(generator_module, "fetch_pathfind_batch", _pathfind)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    token = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "role": "user",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        },
        config_module.settings.secret_key,
        algorithm=config_module.settings.algorithm,
    )
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def post(files):
            return await client.post(
                "/generate",
                data={"prompt": "a lab"},
                files=[("files", f) for f in files],
                headers={"Authorization": f"Bearer {token}"},
            )

        yield post
    app.dependency_overrides.clear()
    await provider._client.close()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _tgz(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


async def test_generate_route_sends_the_uploaded_text_to_the_mock(generate_on_the_mock):
    """The in-process twin of tests/integration/test_ai_generate_uploads.py: the text
    of each upload reaches the provider, which the mock proves by echoing the file
    names and the HERDMARK tokens, and the proposal resolves onto the canned device."""
    resp = await generate_on_the_mock(
        [
            ("bundle.tgz", _tgz("show/version.txt", b"HERDMARK-TGZ-1\n"), "application/gzip"),
            ("notes.txt", b"see HERDMARK-TXT-2", "text/plain"),
        ]
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["notes"] == (
        "herd-ai-mock saw 2 attached file(s): bundle.tgz, notes.txt; "
        "markers: HERDMARK-TGZ-1, HERDMARK-TXT-2"
    )
    assert [(d["role"], d["template_name"], d["device"]["id"]) for d in body["devices"]] == [
        ("mock-device-1", "mock-template", "dev-1")
    ]
    assert [f["filename"] for f in body["file_summaries"]] == ["bundle.tgz", "notes.txt"]


async def test_generate_route_with_a_window_still_gets_a_proposal_from_the_mock(
    mock_port, monkeypatch
):
    """Issue #1948: with a window the inventory block opens with the sentence that
    says what "available" means; the mock must still read each template line and
    propose, or every deciding stack's windowed generation would break silently."""
    monkeypatch.setattr(config_module.settings, "ai_base_url", f"http://127.0.0.1:{mock_port}")
    monkeypatch.setattr(config_module.settings, "ai_provider", "anthropic")
    provider = AnthropicProvider(
        api_key="", model=ai_mock.MODEL, base_url=f"http://127.0.0.1:{mock_port}"
    )
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=1024)
    seen_windows = []

    async def _windowed(window):
        seen_windows.append(window)
        return InventorySummary({"mock-template": 1}, {"mock-template": "tpl-1"}, window=window)

    app.dependency_overrides[_window_inventory_provider] = lambda: _windowed

    async def _free(token, template_id, count, window):
        return [{"id": "dev-1", "name": "dev-1", "template_id": template_id, "status": "AVAILABLE"}]

    async def _pathfind(token, pairs):
        return {}

    monkeypatch.setattr(generator_module, "fetch_free_devices", _free)
    monkeypatch.setattr(generator_module, "fetch_pathfind_batch", _pathfind)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    token = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "role": "user",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        },
        config_module.settings.secret_key,
        algorithm=config_module.settings.algorithm,
    )
    from httpx import ASGITransport, AsyncClient

    # Two days ahead: inside every bound a create judges (AI-GEN-1).
    start = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
    end = start + timedelta(hours=4)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/generate",
                data={
                    "prompt": "a lab",
                    "start_time": start.isoformat(),
                    "end_time": end.isoformat(),
                },
                headers={"Authorization": f"Bearer {token}"},
            )
    finally:
        app.dependency_overrides.clear()
        await provider._client.close()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [(d["role"], d["template_name"], d["device"]["id"]) for d in body["devices"]] == [
        ("mock-device-1", "mock-template", "dev-1")
    ]
    assert body["window"] == {
        "start_time": start.isoformat().replace("+00:00", "Z"),
        "end_time": end.isoformat().replace("+00:00", "Z"),
    }
    assert len(seen_windows) == 1


# --- Twins of the stack tests' exact expectations ----------------------------------


def _mock_compose_environment(service: str) -> dict[str, str]:
    data = yaml.safe_load((_REPO_ROOT / "docker-compose.ai-mock.yml").read_text())
    environment = data["services"][service]["environment"]
    return {str(k): "" if v is None else str(v) for k, v in environment.items()}


@pytest.fixture
def stack_settings(monkeypatch):
    """This process's settings as the AI mock stack's ai-orchestrator has them: every
    literal docker-compose.ai-mock.yml fixes, read through Settings as the container
    reads its environment."""
    environment = _mock_compose_environment("ai-orchestrator")
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    fresh = config_module.Settings()
    for key in environment:
        monkeypatch.setattr(config_module.settings, key.lower(), getattr(fresh, key.lower()))
    _provider_construction_cache.reset()
    yield config_module.settings
    _provider_construction_cache.reset()


async def test_stack_twin_status_reports_the_configured_provider_exactly(stack_settings):
    """tests/integration/test_ai_provider_wiring.py::
    test_ai_status_on_the_mock_reports_the_configured_provider_exactly."""
    from httpx import ASGITransport, AsyncClient

    environment = _mock_compose_environment("ai-orchestrator")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        body = (await client.get("/status")).json()
    assert body == {
        "enabled": True,
        "provider": environment["AI_PROVIDER"],
        "model": environment["AI_MODEL"],
        "recipe_authoring": environment["AI_RECIPE_AUTHORING_ENABLED"] == "true",
        "admin_assistant": environment["AI_ADMIN_ASSISTANT_ENABLED"] == "true",
        "degraded": False,
        "reason": None,
        "purpose_classification": environment["AI_PURPOSE_CLASSIFICATION_ENABLED"] == "true",
        "generation_window": {
            "start_grace_seconds": stack_settings.reservation_start_grace_seconds,
            "max_start_ahead_seconds": stack_settings.reservation_max_start_ahead_seconds,
            "max_duration_seconds": stack_settings.reservation_max_duration_seconds,
        },
    }
    assert body["purpose_classification"] is True


async def test_stack_twin_generate_without_files_says_none(generate_on_the_mock):
    """tests/integration/test_ai_generate_uploads.py::
    test_a_generate_without_files_gets_the_scripted_proposal: the expectation that was
    red on the first CI run, `none` for no files."""
    resp = await generate_on_the_mock([])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["notes"] == "herd-ai-mock saw 0 attached file(s): none; markers: none"
    assert body["notes"] == ai_mock.topology_notes([], [])
    assert body["file_summaries"] == []
    assert [d["role"] for d in body["devices"]] == ["mock-device-1"]


async def test_stack_twin_an_honest_pdf_reaches_the_mock(generate_on_the_mock):
    """test_an_honest_pdf_is_read_in_the_container_and_reaches_the_provider: the PDF's
    text (read by the capped child) carries the marker to the mock."""
    marker = "HERDMARK-PDF-TWIN-1"
    resp = await generate_on_the_mock(
        [("honest.pdf", pages_pdf([text_page(marker.encode())]), "application/pdf")]
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["notes"] == ai_mock.topology_notes(["honest.pdf"], [marker])
    [summary] = body["file_summaries"]
    assert summary["filename"] == "honest.pdf"
    assert summary["chars"] >= len(marker) and summary["truncated"] is False


async def test_stack_twin_a_file_at_the_cap_is_truncated_and_still_named(generate_on_the_mock):
    """test_a_file_at_the_per_file_cap_is_read_and_one_byte_more_is_refused: the file
    text is cut, its header says `(truncated)`, and the mock still names the file and
    the marker at its start."""
    marker = "HERDMARK-CAP-TWIN-2"
    at_cap = (marker + " ").encode().ljust(config_module.settings.upload_max_file_bytes, b"x")
    resp = await generate_on_the_mock([("at-cap.txt", at_cap, "text/plain")])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["notes"] == ai_mock.topology_notes(["at-cap.txt"], [marker])
    assert body["file_summaries"][0]["truncated"] is True


def _seed_question(question: str) -> list[Message]:
    """The first-turn user message the route builds (conversation_repo: the seed block,
    then the question in <question> tags)."""
    text = f"<reservation>seed</reservation>\n\n<question>\n{question}\n</question>"
    return [Message(role="user", content=[TextBlock(text=text)])]


class _WriteDispatcher:
    """The write tools as the stack answers them for conftest's fixture device: the
    registry schema of a Management driver, a validated config version, and the
    inventory 422 for a dry run of a driver without supports_dry_run, in the shape
    ToolDispatcher.dispatch returns for a ToolError."""

    REFUSAL = (
        "this driver does not advertise dry-run support; "
        "refuse to fire a dry-run that would hit the wire"
    )

    def __init__(self, schedule_ok: bool) -> None:
        self.schedule_ok = schedule_ok
        self.calls: list[tuple[str, dict]] = []

    async def dispatch(self, name: str, args: dict) -> dict:
        import json

        self.calls.append((name, args))
        if name == "get_device_config_schema":
            content = {
                "connection_type": "Management",
                "schema": {},
                "allowed_keys": ["description", "hostname", "ip", "vlan"],
                "source": "registry",
            }
        elif name == "propose_config_change":
            content = {"validation": "ok", "version_id": str(uuid.uuid4()), "version_number": 1}
        elif self.schedule_ok:
            content = {"job_id": "j", "dry_run": True, "scheduled_for": "t", "status": "pending"}
        else:
            return {
                "content": json.dumps({"is_error": True, "message": self.REFUSAL}),
                "is_error": True,
            }
        return {"content": json.dumps(content), "is_error": False}


@pytest.mark.parametrize(
    ("schedule_ok", "answer"),
    [
        (False, "herd-ai-mock answer: the dry run could not be scheduled"),
        (True, "herd-ai-mock answer: the dry run is scheduled; confirm it in the assistant tab"),
    ],
    ids=["refused-as-on-the-stack", "scheduled"],
)
async def test_stack_twin_the_write_script_runs_schema_propose_schedule(
    ai, stack_settings, schedule_ok, answer
):
    """tests/integration/test_ai_assistant_tools.py::
    test_assistant_write_flow_on_the_mock_runs_schema_propose_schedule: three calls in
    order, four rounds (within the pinned ASSISTANT_MAX_TOOL_ITERATIONS), and the
    answer for the schedule's outcome."""
    dispatcher = _WriteDispatcher(schedule_ok)
    result = await ai.answer_reservation_question_with_tools(
        messages=_seed_question(f"herd-ai-mock:write {DEVICE} demo-fw-1"),
        dispatcher=dispatcher,
        max_iterations=stack_settings.assistant_max_tool_iterations,
    )
    assert [name for name, _ in dispatcher.calls] == [
        "get_device_config_schema",
        "propose_config_change",
        "schedule_config_apply",
    ]
    assert dispatcher.calls[1][1]["config_payload"] == {"hostname": "demo-fw-1"}
    assert result.answer == answer
    assert result.iteration == 4
    assert result.stop_reason == "end_turn"


async def test_stack_twin_the_docs_script_reads_the_manual(ai, stack_settings, monkeypatch):
    """test_assistant_docs_lookup_on_the_mock_reads_the_manual, with the real
    documentation tools of ToolDispatcher over this checkout's docs/manual (the image
    copies the same pages to /app/docs/manual): the query finds a page, read_doc reads
    it, and the answer names its title."""
    monkeypatch.setattr(docs_sources, "MANUAL_ROOT", _REPO_ROOT / "docs" / "manual")
    docs_sources.reset_caches()
    dispatcher = ToolDispatcher(token="t", reservation_id=uuid.uuid4())
    try:
        result = await ai.answer_reservation_question_with_tools(
            messages=_seed_question("herd-ai-mock:docs ldap group sync"),
            dispatcher=dispatcher,
            max_iterations=stack_settings.assistant_max_tool_iterations,
        )
    finally:
        await dispatcher.aclose()
        docs_sources.reset_caches()
    calls = [(record.name, record.error) for record in dispatcher.call_log]
    assert calls == [("search_docs", None), ("read_doc", None)]
    assert "herd-manual" in dispatcher.call_log[1].arguments_summary
    prefix = "herd-ai-mock answer: according to the manual page "
    assert result.answer.startswith(prefix) and result.answer != prefix + "None", result.answer
    assert result.iteration == 3


@pytest.mark.parametrize("caller", sorted(path_world.CALLERS))
async def test_stack_twin_the_path_script_names_each_hop_the_caller_may_read(
    ai, stack_settings, caller
):
    """tests/integration/test_ai_assistant_path_names.py, with the real ToolDispatcher
    over the stand-ins of tests/_path_world.py (issue #2149): find_path's
    result reaches the mock, which writes each hop as the result names it, so the
    answer is what the service handed the model; a hop the caller may not see is the
    hidden words, and no answer holds an id."""
    token, expected_words, _asked = path_world.CALLERS[caller]
    client = path_world.world_client(path_world.PathWorld())
    dispatcher = ToolDispatcher(
        token=token, reservation_id=path_world.RESERVATION_ID, http_client=client
    )
    try:
        result = await ai.answer_reservation_question_with_tools(
            messages=_seed_question(f"herd-ai-mock:path {path_world.DUT_A} {path_world.DUT_B}"),
            dispatcher=dispatcher,
            max_iterations=stack_settings.assistant_max_tool_iterations,
        )
    finally:
        await dispatcher.aclose()
        await client.aclose()
    assert [(record.name, record.error) for record in dispatcher.call_log] == [("find_path", None)]
    lines = "; ".join(
        f"path {n}: " + " to ".join(words) for n, words in enumerate(expected_words, start=1)
    )
    assert result.answer == f"herd-ai-mock answer: the devices are connected; {lines}"
    assert ai_mock.UUID.search(result.answer) is None
    assert result.iteration == 2


@pytest.mark.parametrize("caller", sorted(run_world.CALLERS))
async def test_stack_twin_the_runs_script_names_each_run_as_the_caller_may_read_it(
    ai, stack_settings, caller
):
    """tests/integration/test_ai_assistant_run_names.py, with the real ToolDispatcher
    over the stand-ins of tests/_run_world.py (issue #2178): the run list's result
    reaches the mock, which writes each run's device, driver, and people as the result
    names them, so the answer is what the service handed the model; whatever the caller
    may not read a name for is words, and no answer holds an id."""
    token = run_world.CALLERS[caller]
    async with run_world.world_client(run_world.RunWorld()) as client:
        # The stack's own cap would cut six runs mid-JSON only if they were long.
        async with run_world.dispatcher_for(
            client, token, char_cap=stack_settings.assistant_tool_result_char_cap
        ) as dispatcher:
            result = await ai.answer_reservation_question_with_tools(
                messages=_seed_question("herd-ai-mock:runs 20"),
                dispatcher=dispatcher,
                max_iterations=stack_settings.assistant_max_tool_iterations,
            )
    assert [(record.name, record.error) for record in dispatcher.call_log] == [
        ("list_executions_for_reservation", None)
    ]
    rows = run_world.runs_of(token)
    lines = []
    for n, (row, words) in enumerate(zip(rows, run_world.words_for(token), strict=True), start=1):
        device, driver, user, retrier = words
        line = f"run {n}: {row['action']} on {device} with {driver} by {user}"
        lines.append(line + (f", retried by {retrier}" if retrier else ""))
    expected = "; ".join([f"the reservation has {len(rows)} runs", *lines])
    assert result.answer == f"herd-ai-mock answer: {expected}"
    assert ai_mock.UUID.search(result.answer) is None


async def test_stack_twin_the_seed_script_reads_the_topologys_name(ai):
    """The seed half of the same stack test: the rendered seed carries the topology's
    name on a line of its own, and the first turn sends it with the question."""
    seed = ReservationSeed(
        reservation={"id": DEVICE, "topology_id": DEVICE, "topology_name": "edge-lab"}
    )
    for key, expected in (
        ("topology_name", "the seed gives topology_name as edge-lab"),
        ("topology_description", "the seed gives no topology_description"),
    ):
        text = f"{render_seed_block(seed)}\n\n<question>\nherd-ai-mock:seed {key}\n</question>"
        result = await ai.answer_reservation_question_with_tools(
            messages=[Message(role="user", content=[TextBlock(text=text)])],
            dispatcher=_Dispatcher(),
        )
        assert result.answer == f"herd-ai-mock answer: {expected}"


@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streaming"])
async def test_stack_twin_the_deep_script_is_refused_at_dispatch(ai, provider, streaming):
    """tests/integration/test_ai_assistant_tools.py::
    test_assistant_refuses_a_tool_call_nested_too_deep_on_the_mock (issue #1914): the
    provider's SDK parses the deep tool call, the real dispatcher refuses it before
    the device scope check (it has no upstream here, so a read would fail
    differently), the model reads the refusal, and the kept call holds the
    placeholder. Streaming covers the Anthropic provider's own stream and the OpenAI
    provider's fallback to the buffered loop. The calls are 5000 levels deep, the
    input itself level 1, except on the Anthropic stream: its SDK's incremental JSON
    parser fails on a call nested past about 200 levels (201 parses, 202 does not),
    as an AIError before any dispatch, so the call there is 200 levels deep."""
    refusal = (
        "an argument of get_device is nested deeper than 63 levels; "
        "call it again with a flatter value"
    )
    levels = 200 if streaming and provider[0] == "anthropic" else 5000
    dispatcher = ToolDispatcher(token="t", reservation_id=uuid.uuid4())
    messages = _seed_question(f"herd-ai-mock:deep {levels} {DEVICE}")
    try:
        if streaming:
            events = [
                e
                async for e in ai.answer_reservation_question_streaming(
                    messages=messages, dispatcher=dispatcher
                )
            ]
            assert isinstance(events[-1], AssistantDone)
            result = events[-1].result
        else:
            result = await ai.answer_reservation_question_with_tools(
                messages=messages, dispatcher=dispatcher
            )
    finally:
        await dispatcher.aclose()
    assert [(r.name, r.arguments_summary, r.error) for r in dispatcher.call_log] == [
        ("get_device", "", refusal)
    ]
    assert result.answer == f"herd-ai-mock answer: get_device refused the call: {refusal}"
    assert result.iteration == 2
    [kept] = result.segments[0].assistant_blocks
    assert kept.name == "get_device"
    assert kept.input == {
        "withheld": True,
        "note": (
            "HERD withheld this tool call's input because an argument of it is nested "
            "deeper than 63 levels."
        ),
    }


async def test_stack_twin_a_question_without_a_directive_gets_the_default_answer(ai):
    """test_assistant_without_a_directive_on_the_mock_gets_the_default_answer and the
    chat e2e test's question."""
    dispatcher = _Dispatcher()
    result = await ai.answer_reservation_question_with_tools(
        messages=_seed_question("What devices are in this reservation?"),
        dispatcher=dispatcher,
    )
    assert dispatcher.calls == []
    assert result.answer == ai_mock.DEFAULT_ANSWER
    assert result.iteration == 1


async def test_stack_twin_the_stream_and_its_buffered_follow_up(ai, provider):
    """tests/e2e/test_tier2_playwright.py::test_assistant_stream_token_by_token: the
    streamed answer arrives in at least two token events (Anthropic mode, as on the
    stack), and the buffered follow-up `ok` in the same conversation (the earlier turn
    in the history) gets the default answer too."""
    name, _built = provider
    first = _seed_question("Say hi in one short word.")
    events = [
        e
        async for e in ai.answer_reservation_question_streaming(
            messages=first, dispatcher=_Dispatcher()
        )
    ]
    tokens = [e.text for e in events if isinstance(e, AssistantToken)]
    assert "".join(tokens) == ai_mock.DEFAULT_ANSWER
    if name == "anthropic":
        assert len(tokens) >= 2
    history = [
        *first,
        Message(role="assistant", content=[TextBlock(text=ai_mock.DEFAULT_ANSWER)]),
        Message(role="user", content=[TextBlock(text="ok")]),
    ]
    result = await ai.answer_reservation_question_with_tools(
        messages=history, dispatcher=_Dispatcher()
    )
    assert result.answer == ai_mock.DEFAULT_ANSWER


async def test_stack_twin_identity_of_the_stack_test(ai):
    """tests/integration/test_template_identity.py::
    test_template_identity_on_the_mock_returns_the_scripted_identity."""
    result, _usage = await ai.suggest_template_identity(
        name="EX4300", description="Juniper Networks EX Series switch"
    )
    assert result == {
        "vendor": "HERD AI Mock",
        "model": "EX4300",
        "part_number": None,
        "confidence": "low",
        "reasoning": "herd-ai-mock: a fixed identity for every template",
    }


async def _internal_signals(purpose: str, monkeypatch) -> str:
    """The signals block the internal classify route builds for a cancelled reservation
    with this purpose, its HTTP-fed blocks given names that hold category words (so
    only <purpose_text> may decide)."""

    async def _devices(client, device_ids):
        return {}

    def _topology(devices):
        return "<devices>\n- training-rig (other)\n</devices>"

    async def _none(*args, **kwargs):
        return None

    monkeypatch.setattr(purpose_signals, "_read_devices_internal", _devices)
    monkeypatch.setattr(purpose_signals, "_topology_block_internal", _topology)
    monkeypatch.setattr(purpose_signals, "_gather_dynamic_templates_block_internal", _none)
    monkeypatch.setattr(purpose_signals, "_gather_config_apply_jobs_block", _none)
    monkeypatch.setattr(purpose_signals, "_gather_fork_block", _none)
    monkeypatch.setattr(config_module.settings, "ai_purpose_include_transcripts", False)
    now = datetime.now(timezone.utc)
    block, _used = await purpose_signals.gather_internal_signals(
        AsyncSession(),
        reservation_id=uuid.uuid4(),
        purpose=purpose,
        device_ids=[uuid.uuid4()],
        dynamic_requests=None,
        start_time=now,
        end_time=now + timedelta(minutes=5),
        status="CANCELLED",
    )
    return block


@pytest.mark.parametrize(
    ("purpose", "top", "rationale"),
    [
        (
            "replicating a customer support case against the FRR driver",
            "other",
            "herd-ai-mock: the purpose text names no category",
        ),
        (
            "e2e classify now qa_regression 0a1b2c3d",
            "qa_regression",
            "herd-ai-mock: the purpose text names qa_regression",
        ),
    ],
    ids=["purpose-review-flow", "classify-e2e"],
)
async def test_stack_twin_classify_picks_the_category_the_stack_tests_expect(
    ai, monkeypatch, purpose, top, rationale
):
    """tests/integration/test_purpose_review_flow.py (`other`, its rationale) and
    tests/e2e/test_purpose_classify_playwright.py (`qa_regression`), with the category
    list the mock stack's reservations service sends (docker-compose.ai-mock.yml)."""
    categories = _mock_compose_environment("reservations")["PURPOSE_CATEGORIES"].split(",")
    signals = await _internal_signals(purpose, monkeypatch)
    assert f"<purpose_text>{purpose}</purpose_text>" in signals
    result, _usage = await classify_purpose(ai, categories=categories, signals_block=signals)
    assert result["distribution"][0] == {"category": top, "probability": 0.8}
    assert result["rationale"] == rationale


# --- Issue #1929: the closing call, end-with-call, and the pairing refusal ---------


async def test_the_closing_call_after_the_cap_is_answered_by_the_mock(ai, provider):
    """The closing call sends the loop's tools with a tool choice of none (AI-LOOP-3)
    through each provider's SDK; the mock accepts that shape, calls no tool, and
    answers its plain text, as it did when the call sent no tools."""
    dispatcher = _Dispatcher()
    result = await ai.answer_reservation_question_with_tools(
        messages=_seed_question(f"herd-ai-mock:read {DEVICE}"),
        dispatcher=dispatcher,
        max_iterations=1,
    )
    assert dispatcher.calls == [("get_device", {"device_id": DEVICE})]
    assert result.answer == ai_mock.PLAIN_ANSWER
    assert result.iteration == 1
    assert [b.text for b in result.segments[-1].assistant_blocks] == [ai_mock.PLAIN_ANSWER]


def _history(first: list[Message], segments) -> list[Message]:
    """What the next turn resends of a stored turn: the question, then each segment's
    assistant blocks and, when tools ran, their results."""
    history = list(first)
    for segment in segments:
        history.append(Message(role="assistant", content=list(segment.assistant_blocks)))
        if segment.tool_result_blocks:
            history.append(Message(role="user", content=list(segment.tool_result_blocks)))
    return history


async def _end_with_call_turn(ai, first, dispatcher, streaming):
    if not streaming:
        return await ai.answer_reservation_question_with_tools(
            messages=first, dispatcher=dispatcher
        )
    events = [
        e
        async for e in ai.answer_reservation_question_streaming(
            messages=first, dispatcher=dispatcher
        )
    ]
    assert isinstance(events[-1], AssistantDone)
    return events[-1].result


@pytest.mark.parametrize("provider", ["openai_compat"], indirect=True)
@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streaming"])
async def test_a_call_the_mock_sends_under_stop_is_dispatched_on_openai_compat(ai, streaming):
    """The end-with-call reply in the OpenAI-compatible form, a call under
    `finish_reason` `stop`, is a tool turn (AI-PROV-14, issue #1983), so the call runs;
    the script's own words for that are the answer. The mock stacks run the Anthropic
    form, where the reply ends the turn (the next test)."""
    dispatcher = _Dispatcher()
    first = _seed_question(f"herd-ai-mock:end-with-call {DEVICE}")
    result = await _end_with_call_turn(ai, first, dispatcher, streaming)
    assert dispatcher.calls == [("get_device", {"device_id": DEVICE})]
    assert result.answer.endswith("the get_device call of end-with-call was dispatched")
    assert (result.iteration, result.stop_reason) == (2, "end_turn")


@pytest.mark.parametrize("provider", ["anthropic"], indirect=True)
@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streaming"])
async def test_stack_twin_a_reply_ending_the_turn_with_a_call_replays(ai, streaming):
    """tests/integration/test_ai_assistant_tools.py::
    test_a_reply_ending_the_turn_with_a_call_replays_on_the_mock: the end-with-call
    reply holds a get_device call under the stop reason that ends a turn; the loop
    dispatches nothing, keeps the text without the call (AI-LOOP-9), and the next turn
    of the same conversation is answered, which the mock would refuse if the call had
    been kept."""
    dispatcher = _Dispatcher()
    first = _seed_question(f"herd-ai-mock:end-with-call {DEVICE}")
    result = await _end_with_call_turn(ai, first, dispatcher, streaming)
    assert dispatcher.calls == []
    assert result.answer == ai_mock.END_WITH_CALL_ANSWER
    assert result.iteration == 1
    assert result.stop_reason == "end_turn"
    [segment] = result.segments
    assert [type(b).__name__ for b in segment.assistant_blocks] == ["TextBlock"]

    history = _history(first, result.segments)
    history.append(Message(role="user", content=[TextBlock(text="What devices are here?")]))
    follow_up = await ai.answer_reservation_question_with_tools(
        messages=history, dispatcher=dispatcher
    )
    assert follow_up.answer == ai_mock.DEFAULT_ANSWER
    assert dispatcher.calls == []


async def test_an_unpaired_history_is_refused_by_the_mock_as_an_ai_error(ai):
    """The shape stored before issue #1929, resent: each provider's SDK gets the mock's
    400 and the loop raises AIError, which the assistant routes answer as their
    provider failure (502 `Assistant call failed`, or the stream's error frame)."""
    history = [
        *_seed_question("how is it?"),
        Message(
            role="assistant",
            content=[
                TextBlock(text="r1 is up."),
                ToolUseBlock(id="toolu_left", name="get_device", input={"device_id": DEVICE}),
            ],
        ),
        Message(role="user", content=[TextBlock(text="and now?")]),
    ]
    dispatcher = _Dispatcher()
    with pytest.raises(AIError) as raised:
        await ai.answer_reservation_question_with_tools(messages=history, dispatcher=dispatcher)
    # The mock's refusal is the cause, read from the SDK's own error, not from
    # AIError's wording, which need not carry upstream text.
    refusal = raised.value.__cause__
    assert type(refusal).__name__ == "BadRequestError"
    assert refusal.status_code == 400
    body = refusal.body
    assert body.get("error", body)["message"] == ai_mock.UNPAIRED_DETAIL
    assert dispatcher.calls == []


# --- Issue #1950: a model that refuses a forced tool choice ------------------------

_REFUSE = ai_mock.REFUSE_FORCED_DIRECTIVE


async def _structured_on_the_mock(ai, tool: str):
    """One structured call whose user content carries the mock's refusal directive."""
    if tool == "propose_topology":
        inventory = InventorySummary({"c-router": 2}, {"c-router": "2"})
        raw, _usage = await ai.propose_topology(
            inventory_block=inventory.to_prompt_block(),
            user_prompt=f"a lab {_REFUSE} HERDMARK-REFUSED",
            template_names=["c-router"],
        )
        proposal = GenerateResponse.model_validate(raw)
        return [(d.role, d.template_name) for d in proposal.devices], proposal.notes
    if tool == "suggest_identity":
        result, _usage = await ai.suggest_template_identity(name="EX4300", description=_REFUSE)
        return result["vendor"], result["model"]
    result, _usage = await classify_purpose(
        ai,
        categories=["other", "qa_regression"],
        signals_block=f"<purpose_text>qa_regression run</purpose_text>\n{_REFUSE}",
    )
    return result["distribution"][0]


_REFUSED_EXPECTED = {
    "propose_topology": (
        [("mock-device-1", "c-router")],
        "herd-ai-mock saw 0 attached file(s): none; markers: HERDMARK-REFUSED",
    ),
    "suggest_identity": ("HERD AI Mock", "EX4300"),
    "classify_purpose": {"category": "qa_regression", "probability": 0.8},
}


@pytest.mark.parametrize("tool", sorted(_REFUSED_EXPECTED))
async def test_a_refused_forced_choice_is_answered_under_auto_through_the_real_sdks(
    ai, provider, caplog, tool
):
    """AI-PROV-21 end to end in process: the Anthropic SDK gets the mock's documented
    400 for the forced choice and the same call under auto is answered by the tool's
    builder; the OpenAI wire is never refused, so its one forced request answers. The
    in-process twin of tests/integration/test_ai_generate_uploads.py::
    test_a_generate_on_a_model_that_refuses_a_forced_choice_gets_the_proposal and
    tests/integration/test_template_identity.py::
    test_template_identity_on_a_model_that_refuses_a_forced_choice."""
    name, _built = provider
    with caplog.at_level("INFO", logger="ai_mock"):
        assert await _structured_on_the_mock(ai, tool) == _REFUSED_EXPECTED[tool]
    lines = [r.getMessage() for r in caplog.records if r.name == "ai_mock"]
    if name == "anthropic":
        assert lines == [
            "POST /v1/messages 400 script=refuse-forced",
            f"POST /v1/messages 200 script={tool}",
        ]
    else:
        assert lines == [f"POST /v1/chat/completions 200 script={tool}"]


async def test_the_anthropic_sdk_raises_its_bad_request_class_with_the_documented_text(
    mock_port,
):
    """The class and message the fallback reads, from the real SDK on the real mock."""
    built = AnthropicProvider(
        api_key="", model=ai_mock.MODEL, base_url=f"http://127.0.0.1:{mock_port}"
    )
    try:
        with pytest.raises(PROVIDER_REFUSED_ERRORS) as raised:
            await built.call(
                system="s",
                messages=[Message(role="user", content=[TextBlock(text=_REFUSE)])],
                tools=[IDENTITY_SUGGEST_TOOL],
                tool_choice=ToolChoiceTool(name="suggest_identity"),
                max_tokens=64,
                timeout_s=None,
            )
    finally:
        await built._client.close()
    assert type(raised.value).__name__ == "BadRequestError"
    assert raised.value.status_code == 400
    assert raised.value.body["error"] == {
        "type": "invalid_request_error",
        "message": 'tool_choice: type "tool" and "any" are not supported for this model.',
    }


# --- Issue #2634: a reply cut at the token limit ------------------------------------

_CUT = "herd-ai-mock:cut"
_SHOWN = '{"number": 1, "header": "name", "shapes": {}}'
_ASKED = {
    "propose_topology": lambda ai, more: ai.propose_topology(
        inventory_block="- c-router: 2 available",
        user_prompt=f"a lab {more}",
        template_names=["c-router"],
    ),
    "suggest_identity": lambda ai, more: ai.suggest_template_identity(
        name="EX4300", description=more
    ),
    "draft_recipe": lambda ai, more: ai.draft_recipe(prompt=f"clone a vm\n{more}"),
    "classify_purpose": lambda ai, more: ai.classify_purpose(
        categories=["other"], signals_block=f"<purpose_text>x</purpose_text>\n{more}"
    ),
    "draft_devices": lambda ai, more: ai.draft_devices(
        message=f"=== THE ADMINISTRATOR'S TEXT (data) ===\nleaf-01\n{more}",
        tool=device_plan.build_draft_tool([]),
    ),
    "map_columns": lambda ai, more: ai.map_columns(
        message=f"=== COLUMNS OF THE TABLE (data) ===\n{_SHOWN}\n"
        + json.dumps({"number": 2, "header": more, "shapes": {}}),
        tool=device_plan_columns.build_mapping_tool([], []),
    ),
    "propose_template": lambda ai, more: ai.propose_template(
        message=device_plan_proposal.proposal_message(f"field: IP\n{more}")
    ),
}


@pytest.mark.parametrize("tool", sorted(ai_mock.FORCED_TOOL_BUILDERS))
async def test_a_cut_call_through_the_real_sdks_is_no_answer(ai, tool):
    """Each provider's own words for the limit and its own remains of the call, as its SDK
    hands them over; without the directive the same request is answered."""
    answer, _usage = await _ASKED[tool](ai, "whole")
    assert answer
    with pytest.raises(AIReplyCutError) as raised:
        await _ASKED[tool](ai, _CUT)
    assert raised.value.usage.output_tokens > 0


@pytest.mark.parametrize("tool", sorted(ai_mock.FORCED_TOOL_BUILDERS))
async def test_null_counts_through_the_real_sdks_are_zero(ai, tool):
    """Issue #2662: the answer is the one of any reply, and its usage can be added to another."""
    answer, usage = await _ASKED[tool](ai, "herd-ai-mock:null-counts")
    assert answer
    total = Usage(input_tokens=3)
    total.add(usage)
    assert total == Usage(input_tokens=3)


async def test_stack_twin_a_cut_refinement_leaves_the_draft(ai, monkeypatch):
    """The in-process twin of tests/integration/test_ai_cut_replies.py::
    test_a_refinement_that_is_cut_leaves_the_draft_as_it_was, where the stacks have recipe
    authoring off. Execution's validator is the one part that is canned."""
    monkeypatch.setattr(config_module.settings, "ai_recipe_authoring_enabled", True)
    monkeypatch.setattr(config_module.settings, "ai_api_key", "x")
    report = {"valid": True, "structural": {"errors": []}, "policy": {"errors": []}}

    async def _validated(package_b64):
        return report

    monkeypatch.setattr(recipe_author, "validate_with_execution", _validated)
    app.dependency_overrides[get_ai_client] = lambda: ai
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    claims = {
        "sub": str(uuid.uuid4()),
        "role": "admin",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }
    settings = config_module.settings
    token = jwt.encode(claims, settings.secret_key, algorithm=settings.algorithm)
    from httpx import ASGITransport, AsyncClient

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            draft = (await client.post("/recipes/draft", json={"prompt": "clone a vm"})).json()
            assert draft["valid"] is True and draft["driver_py"] == ai_mock.DRAFTED_DRIVER
            url = f"/recipes/draft/{draft['draft_id']}"
            refused = await client.post(f"{url}/refine", json={"feedback": f"add TLS {_CUT}"})
            assert (refused.status_code, refused.json()) == (
                502,
                {"detail": recipes.RECIPE_REFINE_CUT_DETAIL},
            )
            kept = (await client.get(url)).json()
            # The package is a zip, whose entries carry the time it was built.
            assert {**kept, "package_b64": ""} == {**draft, "package_b64": ""}
            refined = await client.post(f"{url}/refine", json={"feedback": "add TLS"})
            assert refined.json()["attempts"] == 2
    finally:
        app.dependency_overrides.clear()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
