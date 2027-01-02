"""Every request string the ai-orchestrator service takes is classified, and each one
bound for a text or jsonb column refuses a NUL character (issue #1764, AI-TEXT-1).

PostgreSQL refuses a NUL in a bound text value (SQLSTATE 22021) and in a jsonb value
(SQLSTATE 22P05); SQLite takes one, so these unit tests pin the refusal at the request.
A commit forwards its topology name to cabling and its purpose to reservations, which
write them to text columns; it is refused here, before the first call.
`CLASSIFICATION` is the space: the walk over the app's routes
(`herd_common.column_text.request_text_fields`) must find exactly these leaves, and each
leaf classified as bound for a text or jsonb column must carry the refusal.
"""

import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from app import config as config_module
from app.database import Base
from app.main import app
from app.models.device_plan import DevicePlan
from app.models.recipe_draft import RecipeDraft
from app.services.ai_client import get_ai_client
from herd_common.column_text import (
    CANVAS,
    FILE,
    FORWARDED_TEXT,
    JSON_COLUMN,
    JSONB_COLUMN,
    NOT_STORED,
    OWN_RULE,
    THROUGH_A_DRIVER,
    classification_problems,
    column_coverage_problems,
    nul_text_refusal,
    request_text_fields,
    written_to,
)
from httpx import ASGITransport, AsyncClient

SECRET_KEY = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"

_CANVAS = (CANVAS, "built into the topology canvas cabling stores (TOPO-SHAPE)")
_TO_THE_MODEL = (NOT_STORED, "sent to the model only")
_TABLE = (FILE, "read by `read_table`, which refuses a NUL; to inventory, devices.field_data")
_TYPED = (FORWARDED_TEXT, "to inventory, devices.field_data")
_NEW_TEMPLATE = (
    JSON_COLUMN,
    "device_plans.new_template, and inventory's device_templates.sections",
)

CLASSIFICATION = {
    "AssistantRequest.question": (
        JSONB_COLUMN,
        "assistant_messages.content_blocks, the conversation's turns",
    ),
    "DraftRequest.prompt": written_to(RecipeDraft.prompt),
    "DraftRequest.hypervisor_type": written_to(RecipeDraft.hypervisor_type),
    "RefineRequest.feedback": _TO_THE_MODEL,
    "CommitRequest.topology_name": (FORWARDED_TEXT, "to cabling, topologies.name"),
    "CommitRequest.purpose": (FORWARDED_TEXT, "to reservations, reservations.purpose"),
    "CommitDevice.role": _CANVAS,
    "CommitDevice.device_id": _CANVAS,
    "CommitDevice.position{key}": _CANVAS,
    "CommitDevice.connection_type": (NOT_STORED, "picks the schema the config is checked by"),
    "CommitDevice.config{key}": (
        THROUGH_A_DRIVER,
        "forwarded to execution as a configure run's method_kwargs",
    ),
    "CommitDevice.config{value}": (
        THROUGH_A_DRIVER,
        "forwarded to execution as a configure run's method_kwargs",
    ),
    "CommitEdge.source_role": _CANVAS,
    "CommitEdge.target_role": _CANVAS,
    "CommitEdge.layer": _CANVAS,
    "CommitElement.role": _CANVAS,
    "CommitElement.label": _CANVAS,
    "CommitElement.attrs{key}": _CANVAS,
    "CommitElement.attrs{value}": _CANVAS,
    "POST /generate body prompt": (NOT_STORED, "sent to the model; its length meters usage"),
    "POST /generate body files[]": (FILE, "text extracted from it is sent to the model"),
    "PreviewClassifyRequest.categories[]": _TO_THE_MODEL,
    "PreviewClassifyRequest.purpose": _TO_THE_MODEL,
    "InternalClassifyRequest.categories[]": _TO_THE_MODEL,
    "InternalClassifyRequest.purpose": _TO_THE_MODEL,
    "InternalClassifyRequest.status": _TO_THE_MODEL,
    "DraftPlanRequest.text": _TO_THE_MODEL,
    "DraftDevicesRequest.text": _TO_THE_MODEL,
    "RefinePlanRequest.remark": _TO_THE_MODEL,
    "TemplateProposalRequest.text": _TO_THE_MODEL,
    "TemplatePlanRequest.name": written_to(DevicePlan.template_name),
    **{
        f"TemplatePlanRequest.{part}": (FORWARDED_TEXT, f"to inventory, device_templates.{part}")
        for part in ("vendor", "model", "part_number", "description")
    },
    "GivenSection.name": _NEW_TEMPLATE,
    "GivenField.key": _NEW_TEMPLATE,
    "GivenField.label": _NEW_TEMPLATE,
    "GivenField.default": _NEW_TEMPLATE,
    "GivenField.options[]": _NEW_TEMPLATE,
    "GivenGroup.name": (FORWARDED_TEXT, "to inventory, device_groups.name"),
    "GivenGroup.description": (FORWARDED_TEXT, "to inventory, device_groups.description"),
    "ConfirmPlanRequest.fingerprint": (NOT_STORED, "compared with the plan's own"),
    "ConfirmPlanRequest.passwords{key}": _TYPED,
    "ConfirmPlanRequest.passwords{value}": _TYPED,
    "ConfirmPlanRequest.row_passwords{key}": (NOT_STORED, "names a row of the plan"),
    "ConfirmPlanRequest.row_passwords{value}{key}": _TYPED,
    "ConfirmPlanRequest.row_passwords{value}{value}": _TYPED,
    "POST /admin/plans/table body file": _TABLE,
    "POST /admin/plans/table/columns body file": _TABLE,
    "POST /admin/plans/table body mapping": (OWN_RULE, "JSON: numbers, and keys the template has"),
    "POST /admin/plans/table body fill": (
        OWN_RULE,
        "JSON, read by FillRequest, which refuses a NUL; to inventory, devices.field_data",
    ),
    "SuggestIdentityRequest.name": _TO_THE_MODEL,
    "SuggestIdentityRequest.description": _TO_THE_MODEL,
    "SuggestIdentityRequest.sections[]{key}": _TO_THE_MODEL,
    "SuggestIdentityRequest.sections[]{value}": _TO_THE_MODEL,
}


# The `String(n)` columns no request string is written to, each with the reason
# (issue #1803). The models have none today; a new one is named here or written_to.
COLUMN_EXEMPTIONS: dict[str, str] = {}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


def test_every_string_column_is_written_by_a_classified_leaf_or_exempt():
    assert column_coverage_problems(Base.metadata, CLASSIFICATION, COLUMN_EXEMPTIONS) == []


def _headers(role: str = "admin") -> dict:
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": role, "username": "probe"},
        SECRET_KEY,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


class _NoAI:
    def __getattr__(self, name):
        raise AssertionError("a refused request reaches no model")


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_recipe_authoring_enabled", True)
    app.dependency_overrides[get_ai_client] = _NoAI
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


NUL_TEXT = ["\x00", "lab\x00", "\x00lab"]


def _commit(field: str, text: str) -> dict:
    start = datetime.now(timezone.utc) + timedelta(hours=1)
    body = {
        "topology_name": "lab",
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(hours=2)).isoformat(),
        "devices": [{"role": "r1", "device_id": str(uuid.uuid4())}],
    }
    return {**body, field: text}


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize(
    ("path", "body", "field"),
    [
        ("/recipes/draft", lambda t: {"prompt": t}, "prompt"),
        ("/recipes/draft", lambda t: {"prompt": "p", "hypervisor_type": t}, "hypervisor_type"),
        ("/commit", lambda t: _commit("topology_name", t), "topology_name"),
        ("/commit", lambda t: _commit("purpose", t), "purpose"),
        (f"/reservations/{uuid.uuid4()}/assistant", lambda t: {"question": t}, "question"),
        (f"/reservations/{uuid.uuid4()}/assistant/stream", lambda t: {"question": t}, "question"),
    ],
    ids=[
        "draft-prompt",
        "draft-hypervisor_type",
        "commit-topology_name",
        "commit-purpose",
        "assistant",
        "assistant-stream",
    ],
)
async def test_a_request_with_a_nul_is_a_422_naming_the_field(client, text, path, body, field):
    resp = await client.post(path, json=body(text), headers=_headers())
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", field))


@pytest.mark.parametrize(
    "config",
    [
        {"commands": ["hostname a\x00b"]},
        {"hostname": "\x00"},
        {"interfaces": {"eth\x00": {"ip": "192.0.2.1/24"}}},
        {"bgp": [{"neighbors": [{"password": "x\x00"}]}]},
    ],
    ids=["list-string", "value", "nested-key", "deep-value"],
)
async def test_a_commit_whose_device_config_holds_a_nul_is_a_422_before_any_commit(
    client, monkeypatch, config
):
    from app.routes import commit as commit_route

    async def _no_commit(*args, **kwargs):
        raise AssertionError("a refused commit reaches no service")

    monkeypatch.setattr(commit_route, "commit_proposal", _no_commit)
    body = _commit("purpose", "lab")
    body["devices"] = [{"role": "r1", "device_id": str(uuid.uuid4()), "config": config}]
    resp = await client.post("/commit", json=body, headers=_headers())
    assert (resp.status_code, resp.json()) == (
        422,
        nul_text_refusal("body", "devices", 0, "config"),
    )
