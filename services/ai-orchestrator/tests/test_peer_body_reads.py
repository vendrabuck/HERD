"""The purpose signals', the inventory summary's, and the recipe validator's reads of
another HERD service's JSON body take their documented failure path on a body they
cannot use (issue #2032): the one signal left out, or the pinned 503.

The space per read: a body nested past the decoder's recursion limit, a body that is not
JSON, each wrong top-level type, and a wrong-typed field. Each bad body that can hold text
holds MARKER, and no prompt, answer, or log line may hold it.
"""

import json
import uuid

import httpx
import pytest
from app.config import settings
from app.database import Base, engine
from app.main import app
from app.schemas.generate import GenerateWindow
from app.schemas.purpose import DynamicRequestItem
from app.services import inventory_client, purpose_signals, recipe_author
from app.services.ai_client import get_ai_client
from app.services.generator import INVENTORY_UNAVAILABLE_DETAIL
from app.services.inventory_client import InventoryUnavailableError
from app.services.llm_provider import Usage
from sqlalchemy.ext.asyncio import AsyncSession

from tests._window_upstream import WindowUpstream, template_id
from tests.test_generate import _ExplodingAI, _user_token

MARKER = "peer-body-marker-2032"
# Far past every interpreter's limit: the depth at which the decoder raises differs.
DEEP = b"[" * 100_000 + b"]" * 100_000
A = uuid.UUID(int=1)
B = uuid.UUID(int=2)

NOT_AN_OBJECT = {
    "too_deep": (DEEP, "too_deep"),
    "html": (f"<p>{MARKER}".encode(), "not_json"),
    "list": (json.dumps([MARKER]).encode(), "wrong_type"),
    "string": (json.dumps(MARKER).encode(), "wrong_type"),
    "number": (b"5", "wrong_type"),
    "null": (b"null", "wrong_type"),
}


def _table(*bodies) -> list:
    fields = {f"field_{i}": (json.dumps(b).encode(), "wrong_field") for i, b in enumerate(bodies)}
    return [pytest.param(*case, id=name) for name, case in {**NOT_AN_OBJECT, **fields}.items()]


def _patch(monkeypatch, handler):
    real = httpx.AsyncClient

    class _Client(real):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(handler))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)


def _no_leak(caplog, *texts):
    for text in [r.getMessage() for r in caplog.records] + list(texts):
        assert MARKER not in text
        assert "recursion" not in text and "Expecting value" not in text


# --- the purpose signals (AI-PURPOSE-7) -------------------------------------------------

DEVICE = {"id": str(A), "name": "sw-a", "template_name": "switch"}
CANVAS = {
    "nodes": [{"data": {"device": {"id": str(B)}}}, {"data": None}],
    "edges": [{"data": {"layer": "L1"}}, {}],
}
FORK = {"connections": [{"layer": "L1"}, {"layer": None}], "versions": [{}, {}]}


@pytest.fixture
def lab(monkeypatch):
    """Every peer answers usably but the paths a test overrides with raw bytes."""
    monkeypatch.setattr(settings, "ai_purpose_include_transcripts", False)
    answers = {
        "/topologies/": json.dumps({"canvas_data": CANVAS}).encode(),
        "/devices/batch": json.dumps({"items": [DEVICE]}).encode(),
        "/apply-jobs/internal": b'{"count": 2, "names": ["job"]}',
        "/devices/": json.dumps(DEVICE).encode(),
        "/templates/": b'{"name": "clone"}',
        "/internal/forks/": json.dumps(FORK).encode(),
    }
    statuses: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        part = next(p for p in answers if p in request.url.path)
        return httpx.Response(statuses.get(part, 200), content=answers[part])

    _patch(monkeypatch, handler)

    return answers, statuses


async def _preview():
    return await purpose_signals.gather_preview_signals(
        token="t",
        purpose="p",
        topology_id=A,
        device_ids=[A],
        dynamic_requests=[DynamicRequestItem(template_id=A, count=2)],
    )


async def _end():
    from datetime import datetime, timedelta, timezone

    end = datetime.now(timezone.utc)

    return await purpose_signals.gather_internal_signals(
        AsyncSession(),
        reservation_id=A,
        purpose="p",
        device_ids=[A],
        dynamic_requests=[DynamicRequestItem(template_id=A, count=2)],
        start_time=end - timedelta(hours=1),
        end_time=end,
        status="COMPLETED",
    )


BAD_CANVASES = [
    [MARKER],
    MARKER,
    {"nodes": {MARKER: 1}},
    {"nodes": [MARKER]},
    {"nodes": [{"data": [MARKER]}]},
    {"nodes": [{"data": {"device": MARKER}}]},
    {**CANVAS, "edges": MARKER},
    {**CANVAS, "edges": [5]},
    {**CANVAS, "edges": [{"data": MARKER}]},
    {**CANVAS, "edges": [{"data": {"layer": [MARKER]}}]},
]


@pytest.mark.asyncio
async def test_the_usable_answers_make_every_signal(lab):
    block, used = await _preview()
    assert used == ["purpose_text", "topology", "dynamic_templates"]
    assert "wiring: 2 connections (L1: 1, unknown: 1)" in block and "clone x2" in block
    block, used = await _end()
    assert {"topology", "dynamic_templates", "config_apply_jobs", "fork"} <= set(used)
    assert "version_count: 2" in block


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,reason", _table(*({"canvas_data": canvas} for canvas in BAD_CANVASES))
)
async def test_an_unusable_topology_leaves_only_the_canvas_out(lab, caplog, body, reason):
    """The devices the request itself lists still make the topology signal, with no
    wiring line: a canvas is used whole or not at all."""
    lab[0]["/topologies/"] = body
    block, used = await _preview()
    assert used == ["purpose_text", "topology", "dynamic_templates"]
    assert "sw-a" in block and "wiring:" not in block
    assert f"purpose_signal_topology_fetch_failed: {reason}" in caplog.text
    _no_leak(caplog, block)


@pytest.mark.asyncio
@pytest.mark.parametrize("gather", [_preview, _end])
@pytest.mark.parametrize("body,reason", _table())
async def test_an_unusable_template_leaves_only_its_signal_out(lab, caplog, gather, body, reason):
    _, before = await gather()
    lab[0]["/templates/"] = body
    block, used = await gather()
    assert used == [name for name in before if name != "dynamic_templates"]
    assert f"purpose_signal_dynamic_template_fetch_failed: {reason}" in caplog.text
    _no_leak(caplog, block)


@pytest.mark.asyncio
@pytest.mark.parametrize("body,reason", _table())
async def test_an_unusable_device_leaves_only_the_topology_out(lab, caplog, body, reason):
    lab[0]["/devices/"] = body
    block, used = await _end()
    assert "topology" not in used
    assert {"dynamic_templates", "config_apply_jobs", "fork"} <= set(used)
    assert f"purpose_signal_device_fetch_failed: {reason}" in caplog.text
    _no_leak(caplog, block)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,reason",
    _table(
        {"connections": MARKER},
        {"connections": [MARKER]},
        {"connections": [{"layer": [MARKER]}]},
        {"versions": {MARKER: 1}},
        {"versions": 3},
    ),
)
async def test_an_unusable_fork_leaves_only_the_fork_out(lab, caplog, body, reason):
    lab[0]["/internal/forks/"] = body
    block, used = await _end()
    assert "fork" not in used
    assert {"topology", "dynamic_templates", "config_apply_jobs"} <= set(used)
    assert f"purpose_signal_fork_fetch_failed: {reason}" in caplog.text
    _no_leak(caplog, block)


@pytest.mark.asyncio
async def test_a_record_field_that_is_not_text_never_reaches_the_prompt(lab):
    odd = {
        "id": str(A),
        "name": [MARKER],
        "template_name": {MARKER: 1},
        "template_vendor": [MARKER],
    }
    lab[0]["/devices/batch"] = json.dumps({"items": [odd]}).encode()
    lab[0]["/templates/"] = json.dumps({"name": [MARKER]}).encode()
    block, _ = await _preview()
    assert "  - unknown: template=unknown\n" in block and "  - unknown x2" in block
    assert MARKER not in block


@pytest.mark.asyncio
async def test_a_refused_signal_read_logs_its_status_and_no_url(lab, caplog):
    for part in lab[0]:
        lab[1][part] = 500
    await _preview()
    await _end()
    events = [r.getMessage() for r in caplog.records if "purpose_signal_" in r.getMessage()]
    assert len(events) == 7
    assert all(event.endswith(": status 500") for event in events)
    assert str(A) not in " ".join(events)


@pytest.fixture
async def purpose_routes(monkeypatch):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(settings, "ai_api_key", "sk-ant-fake")
    monkeypatch.setattr(settings, "ai_purpose_classification_enabled", True)
    yield
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.mark.asyncio
@pytest.mark.parametrize("body,reason", _table())
async def test_the_preview_route_answers_200_without_the_signal(
    lab, purpose_routes, caplog, body, reason
):
    """Through the real route: the classification is asked with what is left."""
    lab[0]["/topologies/"] = body
    lab[0]["/devices/batch"] = body
    asked = []

    class _AI:
        async def classify_purpose(self, *, categories, signals_block):
            asked.append(signals_block)
            answer = {"distribution": [{"category": "other", "probability": 1.0}], "rationale": "x"}
            return answer, Usage(input_tokens=1, output_tokens=1)

    app.dependency_overrides[get_ai_client] = lambda: _AI()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as client:
        resp = await client.post(
            "/classify-purpose/preview",
            json={
                "categories": ["other"],
                "purpose": "p",
                "topology_id": str(A),
                "device_ids": [str(A)],
            },
            headers={"Authorization": f"Bearer {_user_token()}"},
        )
    assert resp.status_code == 200
    assert resp.json()["signals_used"] == ["purpose_text"]
    assert asked == ["<purpose_text>p</purpose_text>"]
    assert caplog.text.count(f"_fetch_failed: {reason}") == 2
    _no_leak(caplog, resp.text)


# --- the inventory summary and candidate reads (AI-GEN-3, AI-RESOLVE-3) -------------------

TPL = {"id": template_id("sw"), "name": "sw", "vendor": None, "model": None}
BAD_TEMPLATES = [
    {},
    {"items": None},
    {"items": {MARKER: 1}},
    {"items": [MARKER]},
    {"items": [{**TPL, "id": 5}]},
    {"items": [{**TPL, "id": MARKER}]},
    {"items": [{**TPL, "name": None}]},
    {"items": [{**TPL, "name": [MARKER]}]},
    {"items": [{**TPL, "vendor": [MARKER]}]},
    {"items": [TPL, {**TPL, "model": 5}]},
]
BAD_DEVICES = [
    {},
    {"items": None},
    {"items": MARKER},
    {"items": [MARKER]},
    {"items": [{"status": "AVAILABLE"}]},
    {"items": [{"id": 5, "status": "AVAILABLE"}]},
    {"items": [{"id": MARKER, "status": "AVAILABLE"}]},
]
# The windowed reads filter by `status` too; null is a status that is never offered.
BAD_STATUSES = [
    {"items": [{"id": TPL["id"], "status": status}]} for status in (5, True, [MARKER], {MARKER: 1})
]


def _window() -> GenerateWindow:
    from datetime import datetime, timedelta, timezone

    start = datetime.now(timezone.utc) + timedelta(days=1)
    return GenerateWindow(start_time=start, end_time=start + timedelta(hours=1))


def _inventory(monkeypatch, path: str, body: bytes) -> None:
    up = WindowUpstream(templates={"sw": ["AVAILABLE"]})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(path):
            return httpx.Response(200, content=body)
        return up.handler(request)

    up.install(monkeypatch, handler)


READS = [
    (lambda: inventory_client.fetch_inventory_summary("t"), "/templates", "summary"),
    (
        lambda: inventory_client.fetch_inventory_summary_for_window("t", _window()),
        "/templates",
        "summary",
    ),
    (
        lambda: inventory_client.fetch_inventory_summary_for_window("t", _window()),
        "/devices",
        "summary",
    ),
    (
        lambda: inventory_client.fetch_available_devices("t", TPL["id"], 1),
        "/devices",
        "candidates",
    ),
    (
        lambda: inventory_client.fetch_free_devices("t", TPL["id"], 1, _window()),
        "/devices",
        "candidates",
    ),
]
_READ_CASES = [
    pytest.param(read, path, operation, *param.values, id=f"{i}-{param.id}")
    for i, (read, path, operation) in enumerate(READS)
    for param in _table(*(BAD_TEMPLATES if path == "/templates" else BAD_DEVICES))
] + [
    pytest.param(*READS[i], *param.values, id=f"{i}-status-{param.id}")
    for i in (2, 4)
    for param in _table(*BAD_STATUSES)
    if param.id.startswith("field")
]


@pytest.mark.asyncio
@pytest.mark.parametrize("read,path,operation,body,reason", _READ_CASES)
async def test_an_unusable_inventory_list_is_inventory_unavailable(
    monkeypatch, caplog, read, path, operation, body, reason
):
    """A list that cannot be read is never "no templates" or "no devices"."""
    _inventory(monkeypatch, path, body)
    with pytest.raises(InventoryUnavailableError) as failed:
        await read()
    assert (failed.value.operation, failed.value.error_class) == (operation, "UpstreamBodyUnusable")
    record = next(r for r in caplog.records if r.getMessage() == "inventory_unavailable")
    assert record.reason == reason
    _no_leak(caplog, str(failed.value))


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [NOT_AN_OBJECT["too_deep"][0], b"[]", b'{"items": 5}'])
@pytest.mark.parametrize("path", ["/templates", "/devices"])
async def test_generate_answers_its_pinned_503(monkeypatch, body, path):
    """Through the real route, with a window or without: no model is called."""
    # Built first: the fake replaces the transport of every client made after it.
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    _inventory(monkeypatch, path, body)
    monkeypatch.setattr(settings, "ai_api_key", "sk-ant-fake")
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    window = _window()
    forms = [{"prompt": "x"}]
    forms.append(
        {
            "prompt": "x",
            "start_time": window.start_time.isoformat(),
            "end_time": window.end_time.isoformat(),
        }
    )
    try:
        async with client:
            for form in forms:
                resp = await client.post(
                    "/generate", data=form, headers={"Authorization": f"Bearer {_user_token()}"}
                )
                assert (resp.status_code, resp.json()) == (
                    503,
                    {"detail": INVENTORY_UNAVAILABLE_DETAIL},
                )
    finally:
        app.dependency_overrides.clear()


# --- the recipe validator's report (AI-RECIPE-8) ------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,reason",
    _table(
        {},
        {"valid": "false"},
        {"valid": 1},
        {"valid": None},
        {"valid": False, "structural": MARKER},
        {"valid": False, "policy": {"errors": MARKER}},
        {"valid": False, "structural": {"errors": None}},
        {"valid": False, "dry_run": {"methods": None}},
        {"valid": False, "dry_run": [MARKER]},
        {"valid": False, "dry_run": {"methods": {MARKER: 1}}},
        {"valid": False, "dry_run": {"methods": [MARKER]}},
    ),
)
async def test_an_unusable_report_is_the_validators_503(monkeypatch, caplog, body, reason):
    """Only a JSON boolean under `valid` is the validator's word on a recipe."""
    _patch(monkeypatch, lambda request: httpx.Response(200, content=body))
    with pytest.raises(recipe_author.RecipeAuthorError) as failed:
        await recipe_author.validate_with_execution("cGtn")
    assert (failed.value.status_code, failed.value.message) == (
        503,
        recipe_author.RECIPE_VALIDATOR_UNREACHABLE_DETAIL,
    )
    assert f"({reason})" in caplog.text
    _no_leak(caplog, failed.value.message)


@pytest.mark.asyncio
async def test_a_refused_validation_logs_the_status_only(monkeypatch, caplog):
    _patch(monkeypatch, lambda request: httpx.Response(500, text=MARKER))
    with pytest.raises(recipe_author.RecipeAuthorError):
        await recipe_author.validate_with_execution("cGtn")
    assert "recipe validator returned 500" in caplog.text
    _no_leak(caplog)


@pytest.mark.asyncio
async def test_a_report_with_null_or_absent_sections_is_used(monkeypatch):
    report = {"valid": False, "structural": None, "policy": {}, "dry_run": {}}
    _patch(monkeypatch, lambda request: httpx.Response(200, json=report))
    assert await recipe_author.validate_with_execution("cGtn") == report
    assert recipe_author._report_feedback(report) == "validation failed; see the full report"
