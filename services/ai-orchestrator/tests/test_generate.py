import asyncio
import gzip
import io
import json
import sys
import tarfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import jwt
import pytest
from app import config as config_module
from app.database import Base, engine
from app.main import app
from app.routes import generate as generate_module
from app.routes.generate import (
    _inventory_provider,
    _read_uploads,
    _request_window,
    _window_inventory_provider,
)
from app.services import _tgz_child, usage_repo
from app.services import extractor as extractor_module
from app.services import generator as generator_module
from app.services.ai_client import (
    AI_NOT_CONFIGURED_DETAIL,
    AI_PROVIDER_UNREACHABLE_DETAIL,
    AIClient,
    AIError,
    AIProviderUnavailableError,
    get_ai_client,
)
from app.services.cabling_client import CablingUnavailableError
from app.services.generator import (
    AVAILABILITY_UNAVAILABLE_DETAIL,
    AVAILABILITY_WINDOW_REFUSED_DETAIL,
    CABLING_UNAVAILABLE_DETAIL,
    INVENTORY_UNAVAILABLE_DETAIL,
    NO_AVAILABLE_TEMPLATES_DETAIL,
    NO_FREE_TEMPLATES_FOR_WINDOW_DETAIL,
)
from app.services.inventory_client import (
    START_NOW_REVIEW_MARGIN_SECONDS,
    InventorySummary,
    InventoryUnavailableError,
)
from app.services.llm_provider import ProviderResponse, TextBlock, ToolUseBlock, Usage
from app.services.providers.anthropic_provider import AnthropicProvider
from fastapi import HTTPException
from herd_common.bounded_tar import MAX_TAR_READ_BYTES
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._json_depth import deep_array, deep_object, past_the_parser_here
from tests._tgz_helpers import address_space_past_the_childs_start, child_wrapper
from tests._window_upstream import WindowUpstream, device_id

_USER_ID = str(uuid.uuid4())
_TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


def _user_token(role: str = "user") -> str:
    payload = {
        "sub": _USER_ID,
        "role": role,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }
    return jwt.encode(
        payload,
        config_module.settings.secret_key,
        algorithm=config_module.settings.algorithm,
    )


@pytest.fixture
def async_client():
    transport = ASGITransport(app=app)
    return AsyncClient(transport=transport, base_url="http://test")


@pytest.fixture(autouse=True)
def set_api_key(monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_api_key", "sk-ant-fake")
    yield
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
async def setup_db():
    # The generate route now opens a DB session (for the quota hooks); create
    # the ai_usage table so quota-enabled tests can read and write it. Quota is
    # disabled by default, so the hooks are no-ops unless a test sets it.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _override_inventory(counts: dict[str, int]) -> dict[str, int]:
    """Override the route's inventory loader with a canned summary. Returns a
    counter of how many times the route actually loaded inventory, so a gate
    test can assert the summary was never read (issue #1035)."""
    ids = {name: f"tpl-{name}" for name in counts}
    calls = {"n": 0}

    async def _load() -> InventorySummary:
        calls["n"] += 1
        return InventorySummary(counts, ids)

    app.dependency_overrides[_inventory_provider] = lambda: _load
    return calls


def _override_ai(response: dict[str, Any] | None = None, *, raises: Exception | None = None):
    class StubAI:
        async def propose_topology(
            self,
            *,
            inventory_block: str,
            user_prompt: str,
            file_context: str = "",
            template_names: list[str] | None = None,
            repair_feedback: str = "",
        ):
            # Same canned response on every call (including any repair retry),
            # so a repairable rejection still surfaces after retries exhaust.
            if raises is not None:
                raise raises
            return response, Usage(input_tokens=10, output_tokens=20)

    app.dependency_overrides[get_ai_client] = lambda: StubAI()


def _override_ai_sequence(responses: list[dict[str, Any]]):
    """Return a different canned proposal per call; the last repeats if exceeded.

    Lets a test simulate a bad first proposal that the model repairs on retry.
    """

    class SequenceAI:
        def __init__(self) -> None:
            self._calls = 0

        async def propose_topology(
            self,
            *,
            inventory_block: str,
            user_prompt: str,
            file_context: str = "",
            template_names: list[str] | None = None,
            repair_feedback: str = "",
        ):
            idx = min(self._calls, len(responses) - 1)
            self._calls += 1
            return responses[idx], Usage(input_tokens=10, output_tokens=20)

    app.dependency_overrides[get_ai_client] = lambda: SequenceAI()


def _override_resolver(monkeypatch, *, shortfall_template: str | None = None):
    """Stub fetch_available_devices to return fake Device dicts.

    If `shortfall_template` is set, that template returns 0 devices to simulate
    inventory shifting between the summary call and the resolver.
    """

    async def _fake(token: str, template_id: str, count: int):
        template_name = template_id.removeprefix("tpl-")
        if shortfall_template and template_name == shortfall_template:
            return []
        return [
            {
                "id": f"dev-{template_name}-{i}",
                "name": f"{template_name}-{i}",
                "template_id": template_id,
                "template_name": template_name,
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
            }
            for i in range(count)
        ]

    monkeypatch.setattr(generator_module, "fetch_available_devices", _fake)
    # Resolution now asks cabling which candidate device pairs have a physical
    # path (the cabling-aware resolver). Every test that reaches resolution
    # needs an answer, so the default here is "everything is cabled to
    # everything"; the tests that care install their own stub afterwards,
    # which wins because monkeypatch applies in call order.
    _override_pathfind(monkeypatch)


def _all_reachable(pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """A pathfind batch answer where every requested pair has a path."""
    return [
        {
            "source_device_id": source,
            "target_device_id": target,
            "reachable": True,
            "hop_count": 2,
            "paths": [
                [
                    {"device_id": source, "port_in": None, "port_out": f"p{idx}"},
                    {"device_id": target, "port_in": f"p{idx}", "port_out": None},
                ]
            ],
            "error": None,
        }
        for idx, (source, target) in enumerate(pairs)
    ]


def _override_pathfind(
    monkeypatch,
    *,
    reachable: set[tuple[str, str]] | None = None,
    raises: Exception | None = None,
    record: list[list[tuple[str, str]]] | None = None,
):
    """Stub the cabling batch pathfinder.

    With no arguments every pair is reachable. `reachable` restricts it to an
    explicit set of unordered device-id pairs; `raises` simulates the cabling
    outage the resolver must fail closed on.
    """

    async def _fake(token: str, pairs: list[tuple[str, str]]):
        if record is not None:
            record.append(list(pairs))
        if raises is not None:
            raise raises
        results = _all_reachable(pairs)
        if reachable is None:
            return results
        allowed = {tuple(sorted(pair)) for pair in reachable}
        for result in results:
            key = tuple(sorted((result["source_device_id"], result["target_device_id"])))
            if key not in allowed:
                result["reachable"] = False
                result["hop_count"] = 0
                result["paths"] = []
        return results

    monkeypatch.setattr(generator_module, "fetch_pathfind_batch", _fake)


def _override_ai_recording(response: dict[str, Any], sink: list[str]):
    """Return the same proposal every call, recording each repair note."""

    class RecordingAI:
        async def propose_topology(
            self,
            *,
            inventory_block: str,
            user_prompt: str,
            file_context: str = "",
            template_names: list[str] | None = None,
            repair_feedback: str = "",
        ):
            sink.append(repair_feedback)
            return response, Usage(input_tokens=10, output_tokens=20)

    app.dependency_overrides[get_ai_client] = lambda: RecordingAI()


async def test_health(async_client):
    async with async_client as client:
        resp = await client.get("/health")
    assert resp.status_code == 200


async def test_generate_requires_auth(async_client, monkeypatch):
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "hi"})
    assert resp.status_code == 401


async def test_generate_503_when_key_blank(async_client, monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_api_key", "")
    monkeypatch.setattr(config_module.settings, "ai_base_url", "")
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "hi"}, headers=headers)
    assert resp.status_code == 503


async def test_generate_503_on_unknown_provider(async_client, monkeypatch):
    """AI_PROVIDER set to an unrecognized value (a typo like 'athropic') degrades
    to 503 at the get_ai_client dependency, not the 500 issue #245 reported. The
    AIClient dependency is deliberately NOT overridden so this exercises the real
    dependency-resolution path that runs BEFORE the route's ai_is_configured gate.
    """
    monkeypatch.setattr(config_module.settings, "ai_provider", "athropic")
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "hi"}, headers=headers)
    assert resp.status_code == 503
    assert resp.json()["detail"] == AI_NOT_CONFIGURED_DETAIL


async def test_generate_503_on_construction_failure(async_client, monkeypatch):
    """A provider that blows up while being CONSTRUCTED (issue #280: an ai_ca_cert
    path that does not exist) degrades to 503 at the dependency boundary rather
    than a 500. Dependency NOT overridden, so the real construction path runs."""
    monkeypatch.setattr(config_module.settings, "ai_provider", "anthropic")
    monkeypatch.setattr(config_module.settings, "ai_base_url", "")
    monkeypatch.setattr(config_module.settings, "ai_ca_cert", "/nonexistent/ca-bundle.pem")
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "hi"}, headers=headers)
    assert resp.status_code == 503
    assert resp.json()["detail"] == AI_NOT_CONFIGURED_DETAIL


async def test_generate_503_on_provider_unreachable(async_client, monkeypatch):
    """A configured provider whose endpoint is unreachable (the provider raised
    AIProviderUnavailableError) surfaces as 503, matching the issue #131
    upstream-unreachable standardization, not the 502 used for a live provider
    that returned an unusable response."""
    _override_inventory({"EX3400": 1})
    _override_resolver(monkeypatch)
    _override_ai(raises=AIProviderUnavailableError("endpoint unreachable"))
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 503
    assert resp.json()["detail"] == AI_PROVIDER_UNREACHABLE_DETAIL


async def test_generate_returns_proposal_when_ai_succeeds(async_client, monkeypatch):
    _override_inventory({"EX3400": 4, "Ubuntu Client": 2})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "HA pair with a client",
            "devices": [
                {"role": "fw-a", "template_name": "EX3400"},
                {"role": "fw-b", "template_name": "EX3400"},
                {"role": "client", "template_name": "Ubuntu Client"},
            ],
            "edges": [
                {"source_role": "fw-a", "target_role": "fw-b", "layer": "L2"},
                {"source_role": "client", "target_role": "fw-a", "layer": "L2"},
            ],
            "notes": "",
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "Build an HA pair with a client"},
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert {d["role"] for d in body["devices"]} == {"fw-a", "fw-b", "client"}
    assert len(body["edges"]) == 2
    # Every proposed device must have a resolved device payload
    for d in body["devices"]:
        assert d["device"] is not None
        assert d["device"]["id"].startswith("dev-")
    # Two EX3400 roles must get two DISTINCT device ids
    pa_ids = {d["device"]["id"] for d in body["devices"] if d["template_name"] == "EX3400"}
    assert len(pa_ids) == 2


async def test_generate_rejects_unknown_template(async_client, monkeypatch):
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "bad",
            "devices": [{"role": "a", "template_name": "Cisco-9000"}],
            "edges": [],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    assert "Cisco-9000" in resp.json()["detail"]


async def test_generate_repairs_unknown_template_on_retry(async_client, monkeypatch):
    """A bad first proposal is repaired on the retry and succeeds with 200."""
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)
    _override_ai_sequence(
        [
            # Attempt 1: hallucinated template -> repairable rejection.
            {
                "purpose": "first try",
                "devices": [{"role": "a", "template_name": "Cisco-9000"}],
                "edges": [],
            },
            # Attempt 2 (repair): valid template -> succeeds.
            {
                "purpose": "repaired",
                "devices": [{"role": "a", "template_name": "EX3400"}],
                "edges": [],
            },
        ]
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [d["template_name"] for d in body["devices"]] == ["EX3400"]
    assert body["devices"][0]["device"] is not None


async def test_generate_rejects_overcommit(async_client, monkeypatch):
    _override_inventory({"EX3400": 1})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "too many",
            "devices": [
                {"role": "a", "template_name": "EX3400"},
                {"role": "b", "template_name": "EX3400"},
            ],
            "edges": [],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    assert "more devices than are available" in resp.json()["detail"]


async def test_generate_rejects_duplicate_roles(async_client, monkeypatch):
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "dup roles",
            "devices": [
                {"role": "fw", "template_name": "EX3400"},
                {"role": "fw", "template_name": "EX3400"},
            ],
            "edges": [],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    assert "duplicate role" in resp.json()["detail"]


async def test_generate_rejects_edge_with_unknown_role(async_client, monkeypatch):
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "bad edge",
            "devices": [{"role": "a", "template_name": "EX3400"}],
            "edges": [{"source_role": "a", "target_role": "ghost", "layer": "L2"}],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    assert "unknown role" in resp.json()["detail"]


# --- Network elements (issue #632) --------------------------------------


async def test_generate_rejects_duplicate_role_across_device_and_element(async_client, monkeypatch):
    """D4: roles are unique across devices AND elements, not just devices."""
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "dup role across device+element",
            "devices": [{"role": "seg-a", "template_name": "EX3400"}],
            "edges": [],
            "elements": [{"role": "seg-a", "element_type": "vlan_segment", "label": "Seg"}],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert "duplicate role" in detail
    assert "seg-a" in detail


async def test_generate_rejects_element_to_element_edge(async_client, monkeypatch):
    """D4: an edge whose both ends are elements is rejected as element_to_element."""
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "element to element",
            "devices": [{"role": "a", "template_name": "EX3400"}],
            "edges": [{"source_role": "seg-a", "target_role": "seg-b", "layer": "L2"}],
            "elements": [
                {"role": "seg-a", "element_type": "vlan_segment", "label": "A"},
                {"role": "seg-b", "element_type": "subnet", "label": "B"},
            ],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    assert "element_to_element" in resp.json()["detail"]


async def test_generate_allows_edge_from_device_role_to_element_role(async_client, monkeypatch):
    """An edge from a valid device role to a valid element role passes
    validation and both the element and the edge are returned untouched."""
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "device attaches to element",
            "devices": [{"role": "a", "template_name": "EX3400"}],
            "edges": [{"source_role": "a", "target_role": "seg-a", "layer": "L2"}],
            "elements": [
                {
                    "role": "seg-a",
                    "element_type": "vlan_segment",
                    "label": "Seg",
                    "attrs": {"vlan_id": 10},
                }
            ],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["elements"] == [
        {"role": "seg-a", "element_type": "vlan_segment", "label": "Seg", "attrs": {"vlan_id": 10}}
    ]
    assert body["edges"] == [{"source_role": "a", "target_role": "seg-a", "layer": "L2"}]


async def test_generate_device_only_proposal_defaults_elements_to_empty(async_client, monkeypatch):
    """A device-only proposal (no "elements" key at all) still validates: the
    field is additive and optional (D1)."""
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "device only",
            "devices": [{"role": "a", "template_name": "EX3400"}],
            "edges": [],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["elements"] == []


# --- Self-loop and duplicate device-to-device edges (commit-side fail-fast
# hardening, diagnosis option 3): the committer writes a device-to-device
# edge into canvas_data with no ports, so a self-loop or a repeated pair
# between the same two devices was never rejected before it reached cabling.


async def test_generate_rejects_self_loop_edge(async_client, monkeypatch):
    """An edge whose source and target role are the same is rejected: a
    device (or element) cannot be wired to itself."""
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "self loop",
            "devices": [{"role": "a", "template_name": "EX3400"}],
            "edges": [{"source_role": "a", "target_role": "a", "layer": "L2"}],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert "self-loop" in detail
    assert "a" in detail


async def test_generate_repairs_self_loop_edge_on_retry(async_client, monkeypatch):
    """A self-loop on the first attempt is repairable and succeeds after the
    model drops it on retry."""
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)
    _override_ai_sequence(
        [
            {
                "purpose": "first try",
                "devices": [
                    {"role": "a", "template_name": "EX3400"},
                    {"role": "b", "template_name": "EX3400"},
                ],
                "edges": [{"source_role": "a", "target_role": "a", "layer": "L2"}],
            },
            {
                "purpose": "repaired",
                "devices": [
                    {"role": "a", "template_name": "EX3400"},
                    {"role": "b", "template_name": "EX3400"},
                ],
                "edges": [{"source_role": "a", "target_role": "b", "layer": "L2"}],
            },
        ]
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["edges"] == [{"source_role": "a", "target_role": "b", "layer": "L2"}]


async def test_generate_rejects_duplicate_device_to_device_edge(async_client, monkeypatch):
    """The same unordered role pair proposed twice is rejected, regardless of
    which side is listed as source vs target."""
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "duplicate edge",
            "devices": [
                {"role": "a", "template_name": "EX3400"},
                {"role": "b", "template_name": "EX3400"},
            ],
            "edges": [
                {"source_role": "a", "target_role": "b", "layer": "L2"},
                {"source_role": "b", "target_role": "a", "layer": "L3"},
            ],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert "duplicate edge" in detail
    assert "a" in detail and "b" in detail


async def test_generate_allows_two_devices_attached_to_the_same_element(async_client, monkeypatch):
    """The duplicate-edge rule excludes element attachments: two distinct
    devices attaching to the SAME element role is a legitimate shared-element
    topology (issue #632), not a duplicate."""
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "shared element",
            "devices": [
                {"role": "a", "template_name": "EX3400"},
                {"role": "b", "template_name": "EX3400"},
            ],
            "edges": [
                {"source_role": "a", "target_role": "seg", "layer": "L2"},
                {"source_role": "b", "target_role": "seg", "layer": "L2"},
            ],
            "elements": [{"role": "seg", "element_type": "vlan_segment", "label": "Seg"}],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["edges"]) == 2


async def test_generate_repair_loop_caps_at_max_repair_attempts_for_element_error(
    async_client, monkeypatch
):
    """The element_to_element rejection is repairable (fed back via
    _repair_feedback) and retried once (ai_generate_max_repairs patched to
    1); a model that keeps making the same mistake exhausts retries after
    exactly max_repairs + 1 total calls, not more."""
    monkeypatch.setattr(config_module.settings, "ai_generate_max_repairs", 1)
    calls: list[str] = []

    class StubAI:
        async def propose_topology(
            self,
            *,
            inventory_block: str,
            user_prompt: str,
            file_context: str = "",
            template_names: list[str] | None = None,
            repair_feedback: str = "",
        ):
            calls.append(repair_feedback)
            return (
                {
                    "purpose": "always bad",
                    "devices": [{"role": "a", "template_name": "EX3400"}],
                    "edges": [{"source_role": "seg-a", "target_role": "seg-b", "layer": "L2"}],
                    "elements": [
                        {"role": "seg-a", "element_type": "vlan_segment", "label": "A"},
                        {"role": "seg-b", "element_type": "subnet", "label": "B"},
                    ],
                },
                Usage(input_tokens=10, output_tokens=20),
            )

    app.dependency_overrides[get_ai_client] = lambda: StubAI()
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)

    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)

    assert resp.status_code == 502
    assert len(calls) == config_module.settings.ai_generate_max_repairs + 1 == 2
    # The retry call carries the exact corrective wording the model can act
    # on: the element_to_element identifier plus the "never connect two
    # elements" guidance from _repair_feedback.
    assert calls[0] == ""
    assert "element_to_element" in calls[1]
    assert "never connect two elements directly" in calls[1]


async def test_generate_zero_max_repairs_disables_retry(async_client, monkeypatch):
    """ai_generate_max_repairs=0 means the first repairable mistake fails
    immediately: exactly one provider call, no repair round trip."""
    monkeypatch.setattr(config_module.settings, "ai_generate_max_repairs", 0)
    calls: list[str] = []

    class StubAI:
        async def propose_topology(
            self,
            *,
            inventory_block: str,
            user_prompt: str,
            file_context: str = "",
            template_names: list[str] | None = None,
            repair_feedback: str = "",
        ):
            calls.append(repair_feedback)
            return (
                {
                    "purpose": "self loop always",
                    "devices": [{"role": "a", "template_name": "EX3400"}],
                    "edges": [{"source_role": "a", "target_role": "a", "layer": "L2"}],
                },
                Usage(input_tokens=10, output_tokens=20),
            )

    app.dependency_overrides[get_ai_client] = lambda: StubAI()
    _override_inventory({"EX3400": 10})
    _override_resolver(monkeypatch)

    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)

    assert resp.status_code == 502
    assert len(calls) == 1


async def test_generate_surfaces_ai_error(async_client, monkeypatch):
    """AIError maps to 502 with the pinned detail (issue #713): the
    provider's message is logged, never interpolated into the response."""
    _override_inventory({"EX3400": 1})
    _override_resolver(monkeypatch)
    _override_ai(raises=AIError("upstream 500: body mentions host=db-internal"))
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    assert resp.json()["detail"] == generator_module.AI_NO_USABLE_RESPONSE_DETAIL
    assert "db-internal" not in resp.text


def _proposal_nested(levels: int) -> dict[str, Any]:
    """A proposal nested exactly `levels` deep, the proposal itself level 1: the
    device's `config` holds the chain."""
    chain: dict[str, Any] = {}
    for _ in range(levels - 4):
        chain = {"k": chain}
    return {
        "purpose": "deep",
        "devices": [{"role": "a", "template_name": "EX3400", "config": chain}],
        "edges": [],
    }


class _ProposalProvider:
    """The real AIClient's provider: one forced propose_topology call per request."""

    def __init__(self, proposal: dict[str, Any]) -> None:
        self.proposal = proposal

    async def call(self, **kwargs: Any) -> ProviderResponse:
        tool_use = ToolUseBlock(id="toolu_p", name="propose_topology", input=self.proposal)
        return ProviderResponse([tool_use], "tool_use", Usage(10, 20), "scripted")


@pytest.mark.parametrize("levels", [64, 300, 5000])
async def test_generate_answers_502_for_a_proposal_nested_too_deep_and_meters_it(
    async_client, monkeypatch, levels
):
    """Issue #1914 (AI-GEN-17): past 63 levels the proposal is no usable answer, a 502
    with the tokens metered, never the 500 the response model's serializer raised
    past 255 levels."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 1000)
    _override_inventory({"EX3400": 1})
    _override_resolver(monkeypatch)
    provider = _ProposalProvider(_proposal_nested(levels))
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=64)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    assert resp.json() == {"detail": "AI returned no usable response"}
    async with _TestSessionLocal() as db:
        assert await usage_repo.get_today_total(db, uuid.UUID(_USER_ID)) == 30


class _TextProposalProvider:
    """The real AIClient's provider: a reply holding only `text`, no tool call."""

    def __init__(self, text: str) -> None:
        self.text = text

    async def call(self, **kwargs: Any) -> ProviderResponse:
        return ProviderResponse([TextBlock(text=self.text)], "end_turn", Usage(10, 20), "scripted")


async def test_generate_answers_502_for_a_text_proposal_past_the_json_parser_and_meters_it(
    async_client, monkeypatch
):
    """Issue #1914 (AI-GEN-17): text nested past what the JSON parser can read is no
    usable answer, a 502 with the tokens metered, never the bare `AI call failed` with
    nothing metered that its RecursionError gave.

    The depth is found here, on the event loop's thread, where the product parses the
    reply deeper in the same stack (tests/_json_depth.py): 20000 levels, the depth this
    once used, parses on Python 3.14."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 1000)
    _override_inventory({"EX3400": 1})
    _override_resolver(monkeypatch)
    provider = _TextProposalProvider(past_the_parser_here(deep_object))
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=64)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    assert resp.json() == {"detail": "AI returned no usable response"}
    async with _TestSessionLocal() as db:
        assert await usage_repo.get_today_total(db, uuid.UUID(_USER_ID)) == 30


async def test_generate_answers_a_proposal_at_the_depth_bound(async_client, monkeypatch):
    _override_inventory({"EX3400": 1})
    _override_resolver(monkeypatch)
    provider = _ProposalProvider(_proposal_nested(63))
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=64)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["devices"][0]["config"] == _proposal_nested(63)["devices"][0]["config"]


async def test_generate_bare_exception_never_leaks_text(async_client, monkeypatch, caplog):
    """generator.py catches bare Exception, so the text could be anything
    internal; the reproduction from issue #713 must surface only the pinned
    detail while the real exception lands in the server log with traceback."""
    _override_inventory({"EX3400": 1})
    _override_resolver(monkeypatch)
    secret = "internal state: host=db-internal user=herd"
    _override_ai(raises=RuntimeError(secret))
    headers = {"Authorization": f"Bearer {_user_token()}"}
    with caplog.at_level("ERROR", logger="app.services.generator"):
        async with async_client as client:
            resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    assert resp.json()["detail"] == generator_module.AI_CALL_FAILED_DETAIL
    assert "db-internal" not in resp.text
    logged = [r for r in caplog.records if r.getMessage() == "ai_call_failed"]
    assert len(logged) == 1
    assert logged[0].exc_info is not None
    assert str(logged[0].exc_info[1]) == secret


async def test_generate_schema_violation_never_leaks_offending_input(
    async_client, monkeypatch, caplog
):
    """Issue #887: a pydantic ValidationError's default str() AND its default
    .errors() both embed each field's input_value, which is model output that
    can carry anything, including a credential-shaped fragment. The pinned
    502 detail never interpolates the exception (matching the AIError and
    bare-Exception siblings above, issue #713), and the logged errors must
    have the offending value stripped too.
    """
    _override_inventory({"EX3400": 1})
    _override_resolver(monkeypatch)
    secret = "S3cr3t-Do-Not-Leak-9c2"
    # "purpose" must be a str; a dict fails validation and pydantic's default
    # error carries this exact value as input_value.
    _override_ai({"purpose": {"password": secret}, "devices": [], "edges": []})
    headers = {"Authorization": f"Bearer {_user_token()}"}
    with caplog.at_level("WARNING", logger="app.services.generator"):
        async with async_client as client:
            resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502
    assert resp.json()["detail"] == generator_module.AI_SCHEMA_VIOLATION_DETAIL
    assert secret not in resp.text
    assert "password" not in resp.text

    logged = [r for r in caplog.records if r.getMessage() == "ai_response_schema_violation"]
    assert len(logged) == 1
    assert secret not in str(logged[0].errors)
    assert "password" not in str(logged[0].errors)

    from herd_common.logging import JSONFormatter

    formatted = JSONFormatter("ai-orchestrator").format(logged[0])
    assert secret not in formatted
    assert "password" not in formatted


async def test_generate_rejects_empty_prompt(async_client, monkeypatch):
    _override_inventory({"EX3400": 1})
    _override_resolver(monkeypatch)
    _override_ai({"purpose": "", "devices": [], "edges": []})
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": ""}, headers=headers)
    assert resp.status_code == 422


async def test_generate_returns_409_when_inventory_shifts(async_client, monkeypatch):
    # Summary says 2 available, but the resolver returns 0 to simulate a race
    _override_inventory({"EX3400": 2})
    _override_resolver(monkeypatch, shortfall_template="EX3400")
    _override_ai(
        {
            "purpose": "race",
            "devices": [
                {"role": "a", "template_name": "EX3400"},
                {"role": "b", "template_name": "EX3400"},
            ],
            "edges": [],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 409
    assert "Inventory shifted" in resp.json()["detail"]


# The exact 409 text (AI-GEN-4, issue #1334): true for every role, since the
# summary covers only what the caller can see, and it names no seed command.
NO_AVAILABLE_TEMPLATES_TEXT = (
    "No device templates with available devices that you can see. "
    "An administrator can add devices or give you access to a device group."
)


async def test_generate_409_when_inventory_has_no_templates(async_client, monkeypatch):
    # No templates at all: guard must fire before the AI is ever called.
    _override_inventory({})
    _override_ai(raises=AssertionError("AI must not be called on empty inventory"))
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 409
    assert resp.json()["detail"] == NO_AVAILABLE_TEMPLATES_TEXT


async def test_generate_409_when_templates_have_no_available_devices(async_client, monkeypatch):
    # Templates exist but every available count is 0: still an impossible prompt.
    _override_inventory({"EX3400": 0, "Ubuntu Client": 0})
    _override_ai(raises=AssertionError("AI must not be called when nothing is available"))
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 409
    assert resp.json()["detail"] == NO_AVAILABLE_TEMPLATES_TEXT


async def test_generate_forwards_file_context_to_ai(async_client, monkeypatch):
    """Uploaded text must appear in the AI prompt and the response summary."""
    captured: dict[str, str] = {}

    class StubAI:
        async def propose_topology(
            self,
            *,
            inventory_block: str,
            user_prompt: str,
            file_context: str = "",
            template_names: list[str] | None = None,
            repair_feedback: str = "",
        ):
            captured["inventory_block"] = inventory_block
            captured["user_prompt"] = user_prompt
            captured["file_context"] = file_context
            return (
                {
                    "purpose": "with-files",
                    "devices": [{"role": "a", "template_name": "EX3400"}],
                    "edges": [],
                },
                Usage(input_tokens=10, output_tokens=20),
            )

    app.dependency_overrides[get_ai_client] = lambda: StubAI()
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)

    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "Use the attached config"},
            files=[("files", ("case.txt", b"support case body", "text/plain"))],
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert captured["file_context"]
    assert "support case body" in captured["file_context"]
    assert "case.txt" in captured["file_context"]
    assert body["file_summaries"] == [
        {"filename": "case.txt", "chars": len("support case body"), "truncated": False}
    ]


async def test_generate_rejects_unsupported_file_extension(async_client, monkeypatch):
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)
    _override_ai({"purpose": "unused", "devices": [], "edges": []})

    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x"},
            files=[("files", ("bad.exe", b"mz", "application/octet-stream"))],
            headers=headers,
        )
    assert resp.status_code == 400
    assert "Unsupported" in resp.json()["detail"]


async def test_generate_rejects_oversized_upload(async_client, monkeypatch):
    monkeypatch.setattr(config_module.settings, "upload_max_file_bytes", 10)
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)
    _override_ai({"purpose": "unused", "devices": [], "edges": []})

    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x"},
            files=[("files", ("big.txt", b"x" * 100, "text/plain"))],
            headers=headers,
        )
    assert resp.status_code == 400
    assert "exceeds limit" in resp.json()["detail"]


class _CountingUploadFile:
    """A minimal UploadFile stand-in that counts .read() calls and serves
    its data in chunks, for pinning _read_uploads' streaming behavior
    directly (issue #705) without a full multipart round-trip."""

    def __init__(self, filename: str, data: bytes) -> None:
        self.filename = filename
        self._data = data
        self._pos = 0
        self.read_calls = 0

    async def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        if size is None or size < 0:
            chunk = self._data[self._pos :]
        else:
            chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk


async def test_read_uploads_rejects_too_many_files_without_reading_any(monkeypatch):
    """The count cap is checked before any part is read (issue #705): a
    request with too many files must not buffer a single byte of any of
    them, oversized or not."""
    monkeypatch.setattr(config_module.settings, "upload_max_files", 2)
    files = [_CountingUploadFile(f"f{i}.txt", b"x") for i in range(3)]

    with pytest.raises(HTTPException) as exc_info:
        await _read_uploads(files)

    assert exc_info.value.status_code == 400
    assert "Too many files" in exc_info.value.detail
    assert all(f.read_calls == 0 for f in files)


async def test_read_uploads_aborts_streaming_read_past_the_per_file_cap(monkeypatch):
    """A part is read in chunks, not fully buffered first (issue #705):
    crossing the per-file cap aborts immediately, pulling no more than the
    one 64 KiB chunk that crossed it. The underlying file here is deliberately
    far larger than one chunk (and than the cap), so the old unchunked
    `await f.read()` would read the entire thing into memory before the
    downstream size check ever ran; asserting on `_pos` (bytes actually
    consumed from the file), not just the call count, is what catches that:
    a single unbounded read() call also reports read_calls == 1."""
    monkeypatch.setattr(config_module.settings, "upload_max_file_bytes", 10)
    data = b"x" * (200 * 1024)  # cap + far more than one 64 KiB chunk
    f = _CountingUploadFile("big.txt", data)

    with pytest.raises(HTTPException) as exc_info:
        await _read_uploads([f])

    assert exc_info.value.status_code == 400
    assert "exceeds limit" in exc_info.value.detail
    assert f.read_calls == 1
    assert f._pos <= 64 * 1024


async def test_generate_works_without_files(async_client, monkeypatch):
    """Empty files list must not change existing behavior."""
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "no-files",
            "devices": [{"role": "a", "template_name": "EX3400"}],
            "edges": [],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "just text"},
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["file_summaries"] == []


async def test_generate_over_quota_returns_429_without_calling_provider(async_client, monkeypatch):
    """At/over quota, the route returns 429 and never invokes the AI provider."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 100)
    async with _TestSessionLocal() as db:
        await usage_repo.add_tokens(db, uuid.UUID(_USER_ID), input_tokens=100, output_tokens=0)

    class ExplodingAI:
        async def propose_topology(self, **kwargs):
            raise AssertionError("provider must not be called when over quota")

    app.dependency_overrides[get_ai_client] = lambda: ExplodingAI()
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)

    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "anything"}, headers=headers)
    assert resp.status_code == 429
    detail = resp.json()["detail"]
    assert detail["limit"] == 100
    assert detail["used"] == 100
    assert detail["remaining"] == 0


async def test_generate_records_usage_when_quota_enabled(async_client, monkeypatch):
    """A successful generation books the provider's reported tokens against the quota."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 1000)
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "metered",
            "devices": [{"role": "a", "template_name": "EX3400"}],
            "edges": [],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "go"}, headers=headers)
    assert resp.status_code == 200, resp.text
    # _override_ai stubs Usage(input_tokens=10, output_tokens=20) -> 30 total.
    async with _TestSessionLocal() as db:
        assert await usage_repo.get_today_total(db, uuid.UUID(_USER_ID)) == 30


# --- Cabling-aware device resolution -------------------------------------


async def test_generate_resolves_to_the_reachable_devices_not_the_first_listed(
    async_client, monkeypatch
):
    """The first candidate of each template has no cable path to the other's.

    Positional slotting (the pre-resolver behavior) would return
    dev-EX3400-0 and dev-Client-0, which cabling cannot connect; the search
    must instead pick the one pair that is actually cabled.
    """
    _override_inventory({"EX3400": 8, "Client": 8})
    _override_resolver(monkeypatch)
    _override_pathfind(monkeypatch, reachable={("dev-EX3400-2", "dev-Client-3")})
    _override_ai(
        {
            "purpose": "one link",
            "devices": [
                {"role": "fw", "template_name": "EX3400"},
                {"role": "client", "template_name": "Client"},
            ],
            "edges": [{"source_role": "fw", "target_role": "client", "layer": "L2"}],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    resolved = {d["role"]: d["device"]["id"] for d in resp.json()["devices"]}
    assert resolved == {"fw": "dev-EX3400-2", "client": "dev-Client-3"}


async def test_generate_unconnectable_repairs_then_returns_structured_422(
    async_client, monkeypatch
):
    """Nothing is cabled between the two templates, so generation FAILS.

    The proposal is never returned flagged and the edge is never dropped: the
    model gets one corrective re-prompt naming the template pair, and the
    second failure is the structured 422. ai_generate_max_repairs is patched
    to 1 so exactly one repair round trip happens (matching the fixed
    devices/edges in this proposal, which never becomes wireable).
    """
    monkeypatch.setattr(config_module.settings, "ai_generate_max_repairs", 1)
    _override_inventory({"EX3400": 8, "Client": 8})
    _override_resolver(monkeypatch)
    _override_pathfind(monkeypatch, reachable=set())
    prompts: list[str] = []
    _override_ai_recording(
        {
            "purpose": "unwireable",
            "devices": [
                {"role": "fw", "template_name": "EX3400"},
                {"role": "client", "template_name": "Client"},
            ],
            "edges": [{"source_role": "fw", "target_role": "client", "layer": "L2"}],
        },
        prompts,
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)

    assert resp.status_code == 422, resp.text
    # The retry carried the template-pair repair note; the first call did not.
    assert len(prompts) == 2
    assert prompts[0] == ""
    assert "no cabled path exists between any available" in prompts[1]
    assert "EX3400" in prompts[1] and "Client" in prompts[1]

    detail = resp.json()["detail"]
    assert detail["error"] == "topology_unconnectable"
    assert detail["pairs"] == [
        {
            "source_role": "fw",
            "target_role": "client",
            "source_template": "EX3400",
            "target_template": "Client",
        }
    ]
    assert isinstance(detail["message"], str) and detail["message"]


async def test_generate_503_when_pathfind_is_unavailable(async_client, monkeypatch):
    """AI-RESOLVE-6, end to end through the REAL cabling client: a cabling 5xx
    fails CLOSED with the pinned 503, never a repairable
    `topology_unconnectable` 422 (which is what reading the outage as "no pair
    is reachable" would produce), so the model is asked exactly once. The
    client's classification of each unanswerable input is pinned directly by
    test_pathfind_batch_fails_closed_when_cabling_cannot_answer."""
    from app.services import cabling_client

    _override_inventory({"EX3400": 8, "Client": 8})
    _override_resolver(monkeypatch)
    # _override_resolver installs a pathfind stub; put the real client back.
    monkeypatch.setattr(
        generator_module, "fetch_pathfind_batch", cabling_client.fetch_pathfind_batch
    )
    _patch_cabling_transport(monkeypatch, _pathfind_503)

    calls = {"n": 0}

    class CountingAI:
        async def propose_topology(self, **kwargs):
            calls["n"] += 1
            return (
                {
                    "purpose": "one link",
                    "devices": [
                        {"role": "fw", "template_name": "EX3400"},
                        {"role": "client", "template_name": "Client"},
                    ],
                    "edges": [{"source_role": "fw", "target_role": "client", "layer": "L2"}],
                },
                Usage(input_tokens=10, output_tokens=20),
            )

    app.dependency_overrides[get_ai_client] = lambda: CountingAI()
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 503
    assert resp.json()["detail"] == CABLING_UNAVAILABLE_DETAIL
    assert calls["n"] == 1


async def test_generate_fetches_the_configured_candidate_count(async_client, monkeypatch):
    """The inventory request asks for the candidate cap, never fewer than the roles."""
    monkeypatch.setattr(config_module.settings, "ai_resolver_candidates_per_template", 3)
    requested: dict[str, int] = {}

    async def _fake(token: str, template_id: str, count: int):
        template_name = template_id.removeprefix("tpl-")
        requested[template_name] = count
        return [
            {"id": f"dev-{template_name}-{i}", "name": f"{template_name}-{i}"} for i in range(count)
        ]

    monkeypatch.setattr(generator_module, "fetch_available_devices", _fake)
    _override_pathfind(monkeypatch)
    _override_inventory({"EX3400": 8, "Client": 8})
    _override_ai(
        {
            "purpose": "four of one, one of the other",
            "devices": [
                {"role": "fw-a", "template_name": "EX3400"},
                {"role": "fw-b", "template_name": "EX3400"},
                {"role": "fw-c", "template_name": "EX3400"},
                {"role": "fw-d", "template_name": "EX3400"},
                {"role": "client", "template_name": "Client"},
            ],
            "edges": [],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    # Client has one role, so it gets the cap; EX3400 has four roles, which is
    # above the cap, so the fetch widens to the role count rather than
    # tripping the inventory-shift check.
    assert requested == {"EX3400": 4, "Client": 3}


async def test_generate_candidate_cap_above_availability_is_not_an_inventory_shift(
    async_client, monkeypatch
):
    """Asking for 8 candidates and getting 2 is fine when only 2 roles need devices."""

    async def _fake(token: str, template_id: str, count: int):
        template_name = template_id.removeprefix("tpl-")
        return [
            {"id": f"dev-{template_name}-{i}", "name": f"{template_name}-{i}"}
            for i in range(min(count, 2))
        ]

    monkeypatch.setattr(generator_module, "fetch_available_devices", _fake)
    _override_pathfind(monkeypatch)
    _override_inventory({"EX3400": 2})
    _override_ai(
        {
            "purpose": "pair",
            "devices": [
                {"role": "fw-a", "template_name": "EX3400"},
                {"role": "fw-b", "template_name": "EX3400"},
            ],
            "edges": [{"source_role": "fw-a", "target_role": "fw-b", "layer": "L2"}],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    ids = {d["device"]["id"] for d in resp.json()["devices"]}
    assert ids == {"dev-EX3400-0", "dev-EX3400-1"}


async def test_generate_ignores_element_edges_in_the_feasibility_check(async_client, monkeypatch):
    """An element attachment never becomes a hop, so it asks for no path.

    With NOTHING reachable, a device-to-element-only proposal still resolves:
    the only pairs the resolver could have asked about are device pairs, and
    there are none.
    """
    _override_inventory({"EX3400": 8})
    _override_resolver(monkeypatch)
    asked: list[list[tuple[str, str]]] = []
    _override_pathfind(monkeypatch, reachable=set(), record=asked)
    _override_ai(
        {
            "purpose": "one device on a vlan segment",
            "devices": [{"role": "fw", "template_name": "EX3400"}],
            "elements": [{"role": "vlan-10", "element_type": "vlan_segment", "label": "VLAN 10"}],
            "edges": [{"source_role": "fw", "target_role": "vlan-10", "layer": "L2"}],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["devices"][0]["device"]["id"] == "dev-EX3400-0"
    # No device-to-device edge, so cabling was never asked anything.
    assert asked == []


# --- Upstream failures and gate order (issue #1035) ------------------------


class _ExplodingAI:
    async def propose_topology(self, **kwargs):
        raise AssertionError("the provider must not be called")


async def test_generate_unconfigured_makes_no_inventory_call(async_client, monkeypatch):
    """The provider gate answers 503 before the inventory summary is read."""
    monkeypatch.setattr(config_module.settings, "ai_api_key", "")
    monkeypatch.setattr(config_module.settings, "ai_base_url", "")
    calls = _override_inventory({"EX3400": 10})
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "hi"}, headers=headers)
    assert resp.status_code == 503
    assert resp.json()["detail"] == AI_NOT_CONFIGURED_DETAIL
    assert calls["n"] == 0


async def test_generate_over_quota_makes_no_inventory_call(async_client, monkeypatch):
    """The quota gate answers 429 before the inventory summary is read."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 100)
    async with _TestSessionLocal() as db:
        await usage_repo.add_tokens(db, uuid.UUID(_USER_ID), input_tokens=100, output_tokens=0)
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    calls = _override_inventory({"EX3400": 4})
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "anything"}, headers=headers)
    assert resp.status_code == 429
    assert calls["n"] == 0


async def test_generate_rejected_upload_makes_no_inventory_call(async_client, monkeypatch):
    """Upload validation is local and runs before the inventory summary too."""
    monkeypatch.setattr(config_module.settings, "upload_max_files", 1)
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    calls = _override_inventory({"EX3400": 4})
    files = [
        ("files", ("a.txt", b"one", "text/plain")),
        ("files", ("b.txt", b"two", "text/plain")),
    ]
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, files=files, headers=headers)
    assert resp.status_code == 400
    assert calls["n"] == 0


async def test_generate_tgz_with_an_oversized_tar_header_answers_400(async_client, monkeypatch):
    """Issue #1192: a tgz whose pax extended header declares more than the tar read
    bound answers the upload path's 400 with the extractor's refusal, and neither
    inventory nor the provider is called. Since #1201 the refusal is the extended
    header ceiling's (64 KiB), which such a header passes first."""
    header = tarfile.TarInfo("././@header")
    header.type = tarfile.XHDTYPE
    header.size = 8 * MAX_TAR_READ_BYTES
    member = tarfile.TarInfo("notes.txt")
    member.size = 5
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        gz.write(header.tobuf(format=tarfile.GNU_FORMAT))
        gz.write(b"\0" * header.size)
        gz.write(member.tobuf(format=tarfile.GNU_FORMAT))
        gz.write(b"hello" + b"\0" * 507)
        gz.write(b"\0" * 1024)
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    calls = _override_inventory({"EX3400": 4})
    files = [("files", ("bundle.tgz", buf.getvalue(), "application/gzip"))]
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, files=files, headers=headers)
    assert resp.status_code == 400
    assert resp.json()["detail"] == (
        "The tgz archive has more than 65536 bytes of pax extended headers and GNU long "
        "names in front of one member; nothing was extracted"
    )
    assert calls["n"] == 0


def _tgz_of_tar_bytes(tar_bytes: bytes) -> bytes:
    return gzip.compress(tar_bytes + b"\0" * 1024)


async def _post_one_tgz(async_client, data: bytes):
    files = [("files", ("bundle.tgz", data, "application/gzip"))]
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        return await client.post("/generate", data={"prompt": "x"}, files=files, headers=headers)


async def test_generate_tgz_over_the_entry_ceiling_answers_400(async_client, monkeypatch):
    """Issue #1195: a tgz of more members than the entry ceiling answers the upload
    path's 400 with the extractor's refusal, through the worker thread the extraction
    runs in, and neither inventory nor the provider is called."""
    empty = tarfile.TarInfo("a.bin").tobuf(format=tarfile.GNU_FORMAT)
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    calls = _override_inventory({"EX3400": 4})

    resp = await _post_one_tgz(async_client, _tgz_of_tar_bytes(empty * 10_001))

    assert resp.status_code == 400
    assert resp.json()["detail"] == (
        "The tgz archive has more than 10000 entries; nothing was extracted"
    )
    assert calls["n"] == 0


async def test_generate_tgz_past_the_byte_ceiling_answers_400(async_client, monkeypatch):
    """Issue #1195: a tgz holding a member whose data would take the decompressed
    stream past the byte ceiling answers 400 with the extractor's refusal, and neither
    inventory nor the provider is called."""
    big = tarfile.TarInfo("big.bin")
    big.size = 1024 * 1024 * 1024
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    calls = _override_inventory({"EX3400": 4})

    resp = await _post_one_tgz(
        async_client, _tgz_of_tar_bytes(big.tobuf(format=tarfile.GNU_FORMAT))
    )

    assert resp.status_code == 400
    assert resp.json()["detail"] == (
        "The tgz archive extends past 104857600 bytes uncompressed; nothing was extracted"
    )
    assert calls["n"] == 0


def _tar_record(name: str, type_: bytes, data: bytes) -> bytes:
    info = tarfile.TarInfo(name)
    info.type = type_
    info.size = len(data)
    return info.tobuf(format=tarfile.GNU_FORMAT) + data + b"\0" * ((512 - len(data) % 512) % 512)


def _tar_member(name: str, data: bytes) -> bytes:
    return _tar_record(name, tarfile.REGTYPE, data)


# Issue #1201: one upload past each header ceiling, a few hundred bytes compressed.
_TGZ_PAST_A_HEADER_CEILING = {
    "global-header": (
        _tar_record("pax_global_header", tarfile.XGLTYPE, b"5000 comment=" + b"c" * 4986 + b"\n")
        + _tar_member("notes.txt", b"hello"),
        "The tgz archive has more than 4096 bytes of pax global headers; nothing was extracted",
    ),
    "long-name": (
        _tar_record("././@LongLink", tarfile.GNUTYPE_LONGNAME, b"n" * 70_000 + b".txt\0")
        + _tar_member("notes.txt", b"hello"),
        "The tgz archive has more than 65536 bytes of pax extended headers and GNU long "
        "names in front of one member; nothing was extracted",
    ),
    "sparse-1.0": (
        _tar_record(
            "././@PaxHeader",
            tarfile.XHDTYPE,
            b"22 GNU.sparse.major=1\n22 GNU.sparse.minor=0\n",
        )
        + _tar_member("s.bin", b"1\n0\n10\n")
        + _tar_member("notes.txt", b"hello"),
        "The tgz archive has a sparse member, which is not supported; nothing was extracted",
    ),
}


@pytest.mark.parametrize(
    ("tar_bytes", "detail"), _TGZ_PAST_A_HEADER_CEILING.values(), ids=_TGZ_PAST_A_HEADER_CEILING
)
async def test_generate_tgz_past_a_header_ceiling_answers_400(
    async_client, monkeypatch, tar_bytes, detail
):
    """Issue #1201: a tgz the reader would have to hold too much of in memory answers
    the upload path's 400 with the extractor's refusal, through the worker thread, and
    neither inventory nor the provider is called: nothing was extracted."""
    data = _tgz_of_tar_bytes(tar_bytes)
    assert len(data) < 8 * 1024
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    calls = _override_inventory({"EX3400": 4})

    resp = await _post_one_tgz(async_client, data)

    assert resp.status_code == 400
    assert resp.json()["detail"] == detail
    assert calls["n"] == 0


def _pax_record_bytes(keyword: bytes, value: bytes) -> bytes:
    body = b" " + keyword + b"=" + value + b"\n"
    length = len(body) + 1
    while len(str(length)) + len(body) != length:
        length = len(str(length)) + len(body)
    return str(length).encode() + body


_SPARSE_REALSIZE_BAD = {
    "non-integer-in-x": (tarfile.XHDTYPE, b"abc"),
    "non-integer-in-g": (tarfile.XGLTYPE, b"abc"),
    "too-many-digits-in-x": (tarfile.XHDTYPE, b"1" * 5000),
}


@pytest.mark.parametrize(
    ("header_type", "value"), _SPARSE_REALSIZE_BAD.values(), ids=_SPARSE_REALSIZE_BAD
)
async def test_generate_tgz_with_a_bad_sparse_realsize_answers_400(
    async_client, monkeypatch, header_type, value
):
    """Issue #1201: a GNU.sparse.realsize that is not a number made tarfile's int()
    raise ValueError, which escaped as a 500. The header is now refused as a sparse
    member before the value is converted, through the worker thread, with no inventory
    or provider call."""
    record = _pax_record_bytes(b"GNU.sparse.realsize", value)
    name = "pax_global_header" if header_type == tarfile.XGLTYPE else "././@PaxHeader"
    header = tarfile.TarInfo(name)
    header.type = header_type
    header.size = len(record)
    padded = record + b"\0" * ((512 - len(record) % 512) % 512)
    tar_bytes = (
        header.tobuf(format=tarfile.GNU_FORMAT) + padded + _tar_member("notes.txt", b"hello")
    )
    data = _tgz_of_tar_bytes(tar_bytes)
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    calls = _override_inventory({"EX3400": 4})

    resp = await _post_one_tgz(async_client, data)

    assert resp.status_code == 400
    assert resp.json()["detail"] == (
        "The tgz archive has a sparse member, which is not supported; nothing was extracted"
    )
    assert calls["n"] == 0


async def test_generate_tgz_from_git_archive_reaches_the_provider(async_client, monkeypatch):
    """Issue #1201: git archive writes a pax global header (a 52-byte commit comment)
    in front of its members. It is within the global header ceiling, and the members'
    text reaches the provider as it did before."""
    captured: dict[str, str] = {}

    class StubAI:
        async def propose_topology(self, *, file_context: str = "", **_kwargs):
            captured["file_context"] = file_context
            return (
                {
                    "purpose": "from-git",
                    "devices": [{"role": "a", "template_name": "EX3400"}],
                    "edges": [],
                },
                Usage(input_tokens=10, output_tokens=20),
            )

    comment = b"52 comment=0123456789abcdef0123456789abcdef01234567\n"
    data = _tgz_of_tar_bytes(
        _tar_record("pax_global_header", tarfile.XGLTYPE, comment)
        + _tar_member("repo/router.cfg", b"hostname r1\n")
    )
    app.dependency_overrides[get_ai_client] = lambda: StubAI()
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)

    resp = await _post_one_tgz(async_client, data)

    assert resp.status_code == 200, resp.text
    assert "--- repo/router.cfg ---\nhostname r1\n" in captured["file_context"]


async def test_generate_tgz_member_of_wide_characters_cut_by_the_budget_is_truncated(
    async_client, monkeypatch
):
    """Issue #1648: a member of 1,200,000 four-byte characters, then `notes.txt`, at the
    default budget. The member was read to a byte count, 20,256 characters, so the file
    summary said 20,298 characters, not truncated, and the provider saw `notes.txt`
    after the cut member with no `(truncated)` label. Now the file is the budget's
    80,000 characters, marked truncated in the summary and in the provider's file
    context, and `notes.txt` is not in it."""
    monkeypatch.setattr(config_module.settings, "upload_max_extracted_chars", 80_000)
    captured: dict[str, str] = {}

    class StubAI:
        async def propose_topology(self, *, file_context: str = "", **_kwargs):
            captured["file_context"] = file_context
            return (
                {
                    "purpose": "from-wide-logs",
                    "devices": [{"role": "a", "template_name": "EX3400"}],
                    "edges": [],
                },
                Usage(input_tokens=10, output_tokens=20),
            )

    data = _tgz_of_tar_bytes(
        _tar_member("wide.log", "\U0001f600".encode() * 1_200_000)
        + _tar_member("notes.txt", b"hello")
    )
    app.dependency_overrides[get_ai_client] = lambda: StubAI()
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)

    resp = await _post_one_tgz(async_client, data)

    assert resp.status_code == 200, resp.text
    assert resp.json()["file_summaries"] == [
        {"filename": "bundle.tgz", "chars": 80_000, "truncated": True}
    ]
    shown = "--- wide.log ---\n" + "\U0001f600" * (80_000 - 17)
    assert captured["file_context"] == f"=== FILE: bundle.tgz (truncated) ===\n{shown}"
    assert "notes.txt" not in captured["file_context"]


async def test_generate_tgz_of_consecutive_headers_that_recurse_answers_400(
    async_client, monkeypatch, tmp_path
):
    """A tgz of as many consecutive pax extended headers as the recursion limit makes
    tarfile recurse past it. The RecursionError is raised in the capped child the tgz
    is read in (issue #1409), never in the service process, and the route answers the
    upload path's 400 with the unreadable-archive detail naming that class; before it
    was caught, a 1.8 KB upload of 400 such headers was an unhandled 500. Neither
    inventory nor the provider is called."""
    pax = tarfile.TarInfo("././@PaxHeader")
    pax.type = tarfile.XHDTYPE
    pax.size = 13
    record = pax.tobuf(format=tarfile.GNU_FORMAT) + b"13 comment=x\n".ljust(512, b"\0")
    notes = tarfile.TarInfo("notes.txt")
    notes.size = 5
    member = notes.tobuf(format=tarfile.GNU_FORMAT) + b"hello".ljust(512, b"\0")
    data = _tgz_of_tar_bytes(record * sys.getrecursionlimit() + member)
    assert len(data) < 8 * 1024
    # Each 512-byte header block counts against the 64 KiB member-header ceiling, so a
    # run this long would hit it before tarfile recurses; raise it inside the child
    # (the real child, loaded by a wrapper) so this test still reaches the
    # RecursionError path the route must map to 400.
    monkeypatch.setattr(
        extractor_module,
        "_TGZ_CHILD_PATH",
        child_wrapper(tmp_path, f"child.MAX_TGZ_MEMBER_HEADER_BYTES = {64 * MAX_TAR_READ_BYTES}\n"),
    )

    # The walk never runs in this process.
    def not_here(*_args, **_kwargs):
        raise AssertionError("the tgz was walked in the service process")

    monkeypatch.setattr(_tgz_child, "read_tgz_text", not_here)
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    calls = _override_inventory({"EX3400": 4})

    resp = await _post_one_tgz(async_client, data)

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Failed to read tgz archive (RecursionError)"
    assert calls["n"] == 0


async def test_generate_tgz_past_the_readers_memory_limit_answers_400_and_is_charged(
    async_client, monkeypatch
):
    """Issue #1409: a tgz whose walk needs more memory than the child's address space
    allows (the limit is lowered here so an honest archive with a raised character
    budget passes it) answers the upload path's 400 with the fixed memory detail, is
    charged against the quota like a PDF read at a limit, and calls neither inventory
    nor the provider. The service process is the one answering, so it survived the
    read. The limit is the child's start on this interpreter plus a margin (issue
    #1894): the same archive under it with the default budget extracts, which catches a
    child that starts but cannot finish an honest read under the limit; a child that
    cannot start already fails the 400 assertion, since that is the reader failure's
    500."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 100_000)
    monkeypatch.setattr(config_module.settings, "upload_max_extracted_chars", 10_000_000)
    monkeypatch.setattr(
        extractor_module, "TGZ_ADDRESS_SPACE_BYTES", address_space_past_the_childs_start()
    )
    # Three wide members, which the walk reads whole in about 34 MiB above the child's
    # start with the raised budget (the tgz child tests measure it), past the margin.
    content = "\U0001f600".encode() * 1_200_000
    data = _tgz_of_tar_bytes(b"".join(_tar_member(f"big-{k}.log", content) for k in range(3)))
    assert len(data) < 64 * 1024
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    calls = _override_inventory({"EX3400": 4})

    resp = await _post_one_tgz(async_client, data)

    assert resp.status_code == 400
    assert resp.json()["detail"] == extractor_module.TGZ_MEMORY_DETAIL
    assert calls["n"] == 0
    async with _TestSessionLocal() as db:
        assert await usage_repo.get_today_total(db, uuid.UUID(_USER_ID)) == 20_000

    # The control: under the same limit, the default budget's read starts and extracts.
    text = await extractor_module._extract_tgz(data, 80_000)
    assert text == "--- big-0.log ---\n" + "\U0001f600" * (80_000 + 1 - 18)


async def test_read_uploads_runs_the_extraction_off_the_event_loop(monkeypatch):
    """Issue #1195: the extraction of a non-PDF file is synchronous work of up to
    seconds, so it must not run on the event loop (a PDF is read in a child process,
    issue #1202). The stand-in below blocks its caller until a coroutine on the same
    loop releases it. Off the loop, that coroutine runs while the extraction waits, and
    the wait ends released. On the loop, nothing else can run: the wait times out
    unreleased, which fails the test instead of hanging it."""
    started = threading.Event()
    release = threading.Event()
    seen: dict[str, object] = {}

    def blocking_extract(raw, remaining_budget):
        seen["uploads"] = [(raw.filename, raw.data)]
        seen["thread"] = threading.current_thread()
        started.set()
        seen["released"] = release.wait(timeout=5)
        return "extracted"

    monkeypatch.setattr(extractor_module, "_extract_one", blocking_extract)

    async def release_once_the_extraction_is_waiting() -> None:
        while not started.is_set():
            await asyncio.sleep(0.005)
        release.set()

    loop_thread = threading.current_thread()
    releaser = asyncio.create_task(release_once_the_extraction_is_waiting())
    extracted = await _read_uploads([_CountingUploadFile("notes.txt", b"hello")])
    await asyncio.wait_for(releaser, timeout=5)

    assert seen["released"] is True
    assert seen["thread"] is not loop_thread
    assert seen["uploads"] == [("notes.txt", b"hello")]
    assert [f.text for f in extracted] == ["extracted"]


async def test_read_uploads_maps_an_extraction_error_from_the_worker_thread_to_400(monkeypatch):
    """An ExtractionError raised in the worker thread is the same 400 it was when the
    extraction ran inline, with the error's own text as the detail."""

    def refusing_extract(raw, remaining_budget):
        raise generate_module.ExtractionError("refused in the worker thread")

    monkeypatch.setattr(extractor_module, "_extract_one", refusing_extract)

    with pytest.raises(HTTPException) as exc_info:
        await _read_uploads([_CountingUploadFile("notes.txt", b"hello")])

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "refused in the worker thread"


@pytest.mark.parametrize(
    ("error", "status_code", "detail"),
    [
        (
            extractor_module.ExtractionBusy(extractor_module.PDF_READER_BUSY_DETAIL),
            503,
            "The PDF reader is busy; try again shortly",
        ),
        (
            extractor_module.ExtractionUnavailable(extractor_module.PDF_READER_FAILED_DETAIL),
            500,
            "The PDF reader failed; nothing was extracted",
        ),
    ],
    ids=["busy-503", "reader-failed-500"],
)
async def test_read_uploads_maps_the_pdf_reader_outcomes(monkeypatch, error, status_code, detail):
    """Issue #1202: no free PDF reader slot within the wait is a 503 (as the route's
    other overloads of a dependency, inventory and the provider, are), and a failure of
    the reader itself is a 500; each with its fixed detail."""

    async def failing_extract_files(uploads, owner=None):
        raise error

    monkeypatch.setattr(generate_module, "extract_files", failing_extract_files)
    with pytest.raises(HTTPException) as exc_info:
        await _read_uploads([_CountingUploadFile("doc.pdf", b"%PDF-1.4")])
    assert (exc_info.value.status_code, exc_info.value.detail) == (status_code, detail)


async def test_generate_hostile_pdf_answers_400_with_the_fixed_reason(async_client):
    """Issue #1202: an 833-byte PDF whose CID font names 40 million widths, which built
    a 3 GB dict in the service before, answers the upload path's 400 with the memory
    refusal; the child hit its address-space limit, not the service. Neither inventory
    nor the provider is called."""
    from tests._pdf_builders import cid_widths_pdf

    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    calls = _override_inventory({"EX3400": 4})
    files = [("files", ("doc.pdf", cid_widths_pdf(40_000_000), "application/pdf"))]
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, files=files, headers=headers)
    assert resp.status_code == 400
    assert resp.json()["detail"] == (
        "The PDF needs more memory to read than the reader allows; nothing was extracted"
    )
    assert calls["n"] == 0


async def test_generate_json_nested_past_the_recursion_limit_answers_200(async_client, monkeypatch):
    """Issue #1202: a JSON upload nested past what the parser can read raised
    RecursionError in the parse, which the route did not catch, and answered 500. It is
    now read as text that is not JSON, cut to the budget, and the request proceeds.

    The depth is found in a worker of the event loop's default executor, where the
    route parses the upload (tests/_json_depth.py): 100,000 levels, the depth this once
    used, parses on Python 3.14 with an unlimited stack. The model is handed the raw
    text, which a parse would have printed one level to a line."""
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)
    proposal = {
        "purpose": "pair",
        "devices": [
            {"role": "a", "template_name": "EX3400"},
            {"role": "b", "template_name": "EX3400"},
        ],
        "edges": [{"source_role": "a", "target_role": "b", "layer": "L2"}],
        "notes": "",
    }
    contexts: list[str] = []

    class RecordingAI:
        async def propose_topology(self, *, file_context: str = "", **kwargs: Any):
            contexts.append(file_context)
            return proposal, Usage(input_tokens=10, output_tokens=20)

    app.dependency_overrides[get_ai_client] = lambda: RecordingAI()
    loop = asyncio.get_running_loop()
    budget = config_module.settings.upload_max_extracted_chars
    deep = await loop.run_in_executor(None, past_the_parser_here, deep_array, budget)
    files = [("files", ("deep.json", deep, "application/json"))]
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, files=files, headers=headers)
    assert resp.status_code == 200, resp.text
    (summary,) = resp.json()["file_summaries"]
    assert summary["truncated"] is True
    (context,) = contexts
    assert "[" * 1000 in context, context[:200]


async def test_generate_tgz_member_name_that_is_not_utf8_reaches_the_provider(
    async_client, monkeypatch
):
    """Issue #1196: a tgz member whose name holds a byte that is not UTF-8. The real
    Anthropic provider runs here over a recording transport, because the failure was
    in the SDK encoding its request body: the name reached it as a lone surrogate, the
    encode raised UnicodeEncodeError before anything was sent, and the route answered
    502 `AI returned no usable response`. Now the request is sent, with U+FFFD in
    place of the byte."""
    import httpx2
    from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

    info = tarfile.TarInfo("bad\udcff name.txt")
    info.size = 2
    header = info.tobuf(format=tarfile.GNU_FORMAT, encoding="utf-8", errors="surrogateescape")
    assert b"bad\xff name.txt" in header
    data = _tgz_of_tar_bytes(header + b"hi" + b"\0" * 510)

    sent: list[bytes] = []

    def provider_endpoint(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.content)
        return httpx2.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "test-model",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "propose_topology",
                        "input": {
                            "purpose": "with a bundle",
                            "devices": [{"role": "a", "template_name": "EX3400"}],
                            "edges": [],
                        },
                    }
                ],
                "stop_reason": "tool_use",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 20},
            },
        )

    provider = AnthropicProvider(api_key="sk-ant-fake", model="test-model")
    http_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(provider_endpoint))
    provider._client = AsyncAnthropic(api_key="sk-ant-fake", http_client=http_client, max_retries=0)
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=provider, max_tokens=256)
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)

    try:
        resp = await _post_one_tgz(async_client, data)
    finally:
        await http_client.aclose()

    assert resp.status_code == 200, resp.text
    shown = "--- bad\ufffd name.txt ---\nhi"
    assert resp.json()["file_summaries"] == [
        {"filename": "bundle.tgz", "chars": len(shown), "truncated": False}
    ]
    assert len(sent) == 1
    user_text = json.loads(sent[0].decode("utf-8"))["messages"][0]["content"][0]["text"]
    assert f"=== FILE: bundle.tgz ===\n{shown}\n\n=== USER PROMPT ===" in user_text


async def test_generate_503_when_inventory_summary_fails(async_client, monkeypatch):
    """The real loader maps an inventory failure to the pinned 503, with no
    upstream text (the internal URL) in the detail (issues #1035, #1036)."""
    from app.routes import generate as generate_route

    async def _failing_summary(token: str):
        raise InventoryUnavailableError("summary", "HTTPStatusError", 503)

    monkeypatch.setattr(generate_route, "fetch_inventory_summary", _failing_summary)
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 503
    assert resp.json()["detail"] == INVENTORY_UNAVAILABLE_DETAIL
    assert INVENTORY_UNAVAILABLE_DETAIL == (
        "Could not read inventory; no topology was generated. Retry the request."
    )


@pytest.mark.parametrize("total", [True, -1, "1", 1.5], ids=["true", "negative", "string", "float"])
async def test_generate_503_when_a_device_count_is_not_a_count(async_client, monkeypatch, total):
    """AI-GEN-2 and AI-GEN-3 through the real route and the real summary read (issue
    #1990): inventory answering a template's `total` that is not a JSON integer at or
    above 0 is the pinned 503, and no model is called with a made-up count."""
    up = WindowUpstream(templates={"sw": ["AVAILABLE"]})

    def bad_total(request: httpx.Request) -> httpx.Response:
        answer = up.handler(request)
        if request.url.path.endswith("/devices"):
            return httpx.Response(200, json={**answer.json(), "total": total})
        return answer

    up.install(monkeypatch, bad_total)
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 503
    assert resp.json() == {"detail": INVENTORY_UNAVAILABLE_DETAIL}
    assert len(up.devices_requests()) == 1


async def test_generate_503_when_inventory_fails_during_candidate_fetch(async_client, monkeypatch):
    """Inventory restarting between the summary and the resolver's candidate
    fetch is a 503, not a 500, and it is not repaired."""
    _override_inventory({"EX3400": 4})

    async def _failing_candidates(token: str, template_id: str, count: int):
        raise InventoryUnavailableError("candidates", "ConnectError", None)

    monkeypatch.setattr(generator_module, "fetch_available_devices", _failing_candidates)
    sink: list[str] = []
    _override_ai_recording(
        {
            "purpose": "one box",
            "devices": [{"role": "a", "template_name": "EX3400"}],
            "edges": [],
        },
        sink,
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 503
    assert resp.json()["detail"] == INVENTORY_UNAVAILABLE_DETAIL
    # One provider call: an outage is not a modelling mistake to repair.
    assert len(sink) == 1


# --- Failed requests are metered (issue #1034) -----------------------------


async def test_generate_failed_after_repairs_meters_every_attempt(async_client, monkeypatch):
    """The issue's reproduction: a proposal the model keeps getting wrong
    spends three provider calls (default two repairs) and answers 502; the
    tokens of all three count against the day's quota."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 100)
    _override_inventory({"EX3400": 4})
    _override_resolver(monkeypatch)
    _override_ai(
        {
            "purpose": "bad",
            "devices": [{"role": "a", "template_name": "NotInInventory"}],
            "edges": [],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        first = await client.post("/generate", data={"prompt": "go"}, headers=headers)
        assert first.status_code == 502
        async with _TestSessionLocal() as db:
            # 3 attempts x Usage(10, 20) = 90.
            assert await usage_repo.get_today_total(db, uuid.UUID(_USER_ID)) == 90
        second = await client.post("/generate", data={"prompt": "go"}, headers=headers)
        assert second.status_code == 502
        # 180 >= 100: the quota now blocks the third failing request.
        third = await client.post("/generate", data={"prompt": "go"}, headers=headers)
    assert third.status_code == 429


async def test_generate_ai_error_with_reported_usage_is_metered(async_client, monkeypatch):
    """A provider that answered without the forced tool call still spent
    tokens; AIError carries them and the route meters them."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 1000)
    _override_inventory({"EX3400": 4})
    _override_ai(raises=AIError("no tool_use", usage=Usage(input_tokens=7, output_tokens=3)))
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "go"}, headers=headers)
    assert resp.status_code == 502
    async with _TestSessionLocal() as db:
        assert await usage_repo.get_today_total(db, uuid.UUID(_USER_ID)) == 10


async def test_generate_unreachable_provider_meters_nothing(async_client, monkeypatch):
    """No answer came back, so nothing is known to have been spent."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 1000)
    _override_inventory({"EX3400": 4})
    _override_ai(raises=AIProviderUnavailableError("refused"))
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "go"}, headers=headers)
    assert resp.status_code == 503
    async with _TestSessionLocal() as db:
        assert await usage_repo.get_today_total(db, uuid.UUID(_USER_ID)) == 0


# --- One topology type per proposal (issue #1038) --------------------------


def _override_typed_resolver(monkeypatch, types: dict[str, str]) -> None:
    """Like _override_resolver, but each template's devices carry the
    topology_type given in `types` (default PHYSICAL)."""

    async def _fake(token: str, template_id: str, count: int):
        template_name = template_id.removeprefix("tpl-")
        return [
            {
                "id": f"dev-{template_name}-{i}",
                "name": f"{template_name}-{i}",
                "template_id": template_id,
                "template_name": template_name,
                "topology_type": types.get(template_name, "PHYSICAL"),
                "status": "AVAILABLE",
            }
            for i in range(count)
        ]

    monkeypatch.setattr(generator_module, "fetch_available_devices", _fake)
    _override_pathfind(monkeypatch)


_MIXED_PROPOSAL = {
    "purpose": "mixed",
    "devices": [
        {"role": "fw", "template_name": "EX3400"},
        {"role": "vm", "template_name": "CloudVM"},
    ],
    "edges": [],
}


async def test_generate_mixed_types_repairs_then_returns_structured_422(async_client, monkeypatch):
    _override_inventory({"EX3400": 4, "CloudVM": 4})
    _override_typed_resolver(monkeypatch, {"CloudVM": "CLOUD"})
    sink: list[str] = []
    _override_ai_recording(_MIXED_PROPOSAL, sink)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["error"] == "topology_mixed_types"
    assert detail["groups"] == [
        {"topology_type": "CLOUD", "roles": ["vm"], "templates": ["CloudVM"]},
        {"topology_type": "PHYSICAL", "roles": ["fw"], "templates": ["EX3400"]},
    ]
    assert detail["message"] == (
        "The proposal mixes CLOUD and PHYSICAL devices; physical and cloud devices "
        "cannot share one topology or reservation."
    )
    # Default two repairs: three calls, the last two carrying the corrective note.
    assert len(sink) == 3
    assert sink[0] == ""
    assert "templates CloudVM resolved to CLOUD devices" in sink[1]
    assert "templates EX3400 resolved to PHYSICAL devices" in sink[1]


async def test_generate_mixed_types_is_repaired_on_retry(async_client, monkeypatch):
    _override_inventory({"EX3400": 4, "CloudVM": 4})
    _override_typed_resolver(monkeypatch, {"CloudVM": "CLOUD"})
    _override_ai_sequence(
        [
            _MIXED_PROPOSAL,
            {
                "purpose": "physical only",
                "devices": [
                    {"role": "fw", "template_name": "EX3400"},
                    {"role": "fw2", "template_name": "EX3400"},
                ],
                "edges": [],
            },
        ]
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert {d["topology_type"] for d in resp.json()["devices"]} == {"PHYSICAL"}


async def test_generate_topology_type_follows_the_resolved_devices(async_client, monkeypatch):
    """A uniform proposal states the resolved devices' real type, not the
    schema's PHYSICAL default the model left in place."""
    _override_inventory({"CloudVM": 4})
    _override_typed_resolver(monkeypatch, {"CloudVM": "CLOUD"})
    _override_ai(
        {
            "purpose": "cloud pair",
            "devices": [
                {"role": "a", "template_name": "CloudVM", "topology_type": "PHYSICAL"},
                {"role": "b", "template_name": "CloudVM"},
            ],
            "edges": [],
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert [d["topology_type"] for d in resp.json()["devices"]] == ["CLOUD", "CLOUD"]


# --- issue #1040: rules with no pin ---------------------------------------


async def test_read_uploads_skips_nameless_and_empty_parts():
    """AI-UPLOAD-3: a part with no filename is skipped without being read,
    and a part with no bytes is skipped silently; neither is an error."""
    nameless = _CountingUploadFile("", b"ignored")
    empty = _CountingUploadFile("empty.txt", b"")
    real = _CountingUploadFile("notes.txt", b"hello")

    extracted = await _read_uploads([nameless, empty, real])

    assert [f.filename for f in extracted] == ["notes.txt"]
    assert nameless.read_calls == 0
    assert await _read_uploads([nameless, _CountingUploadFile("e.txt", b"")]) == []


async def test_pathfind_batch_chunks_at_200_with_the_callers_jwt(monkeypatch):
    """AI-RESOLVE-7: pairs go out in chunks of 200 per request, each with
    the caller's JWT, on a client with a 20 second timeout."""
    import httpx
    from app.services import cabling_client

    assert cabling_client.PATHFIND_BATCH_CHUNK == 200
    assert cabling_client.PATHFIND_TIMEOUT_SECONDS == 20.0

    sizes: list[int] = []
    auth: list[str] = []
    timeouts: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        pairs = _json.loads(request.content)["pairs"]
        sizes.append(len(pairs))
        auth.append(request.headers["Authorization"])
        return httpx.Response(
            200, json={"results": [{**pair, "reachable": True} for pair in pairs]}
        )

    real_client = httpx.AsyncClient

    class _Patched(real_client):
        def __init__(self, *args, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(cabling_client.httpx, "AsyncClient", _Patched)
    pairs = [(f"s{i}", f"t{i}") for i in range(450)]
    results = await cabling_client.fetch_pathfind_batch("caller-jwt", pairs)

    assert sizes == [200, 200, 50]
    assert auth == ["Bearer caller-jwt"] * 3
    assert timeouts == [20.0]
    assert len(results) == 450


def _patch_cabling_transport(monkeypatch, handler) -> None:
    """Route the cabling client's httpx traffic through a MockTransport."""
    import httpx
    from app.services import cabling_client

    real_client = httpx.AsyncClient

    class _Patched(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(cabling_client.httpx, "AsyncClient", _Patched)


def _pathfind_connect_error(request):
    import httpx

    raise httpx.ConnectError("connection refused", request=request)


def _pathfind_503(request):
    import httpx

    return httpx.Response(503, json={"results": []})


def _pathfind_non_json(request):
    import httpx

    return httpx.Response(200, content=b"<html>proxy error</html>")


def _pathfind_no_results(request):
    import httpx

    return httpx.Response(200, json={})


@pytest.mark.parametrize(
    "handler, message",
    [
        (_pathfind_connect_error, "pathfind request failed"),
        (_pathfind_503, "pathfind returned HTTP 503"),
        (_pathfind_non_json, "pathfind returned an unusable body"),
        (_pathfind_no_results, "pathfind returned an unusable body"),
    ],
    ids=["transport-error", "non-200", "non-json-body", "missing-results-list"],
)
async def test_pathfind_batch_fails_closed_when_cabling_cannot_answer(
    monkeypatch, handler, message
):
    """AI-RESOLVE-6: the pathfind client fails CLOSED. A transport error, a
    non-200, a non-JSON body, and a 200 without a `results` list each raise
    CablingUnavailableError; none of them may come back as an empty or partial
    answer, which the resolver would read as "not reachable"."""
    from app.services import cabling_client

    _patch_cabling_transport(monkeypatch, handler)
    with pytest.raises(CablingUnavailableError) as excinfo:
        await cabling_client.fetch_pathfind_batch("caller-jwt", [("s0", "t0")])
    assert str(excinfo.value) == message


async def test_a_failed_pathfind_request_is_logged_by_class(monkeypatch, caplog):
    """The exception's own text can name the internal address, so it is not logged."""
    from app.services import cabling_client

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused by {request.url}", request=request)

    _patch_cabling_transport(monkeypatch, handler)
    with pytest.raises(CablingUnavailableError):
        await cabling_client.fetch_pathfind_batch("caller-jwt", [("s0", "t0")])
    (line,) = [m for m in caplog.messages if m.startswith("pathfind_batch_")]
    assert line == "pathfind_batch_transport_error: ConnectError"


@pytest.mark.parametrize(
    ("detail", "refusal", "charged"),
    [
        (extractor_module.PDF_MEMORY_DETAIL, extractor_module.PdfLimitRefusal, 20_000),
        (extractor_module.PDF_KILLED_DETAIL, extractor_module.PdfLimitRefusal, 20_000),
        ("Failed to parse PDF (PdfminerException)", extractor_module.ExtractionError, 0),
        (extractor_module.TGZ_MEMORY_DETAIL, extractor_module.TgzLimitRefusal, 20_000),
        (extractor_module.TGZ_KILLED_DETAIL, extractor_module.TgzLimitRefusal, 20_000),
        (extractor_module.tgz_cpu_detail(), extractor_module.TgzLimitRefusal, 20_000),
        (extractor_module.tgz_deadline_detail(), extractor_module.TgzLimitRefusal, 20_000),
        (_tgz_child.TGZ_ENTRY_LIMIT_DETAIL, extractor_module.ExtractionError, 0),
        ("Failed to read tgz archive (ReadError)", extractor_module.ExtractionError, 0),
    ],
    ids=[
        "pdf-memory-limit-charged",
        "pdf-kernel-kill-charged",
        "pdf-parse-failure-free",
        "tgz-memory-limit-charged",
        "tgz-kernel-kill-charged",
        "tgz-cpu-limit-charged",
        "tgz-deadline-charged",
        "tgz-code-ceiling-free",
        "tgz-unreadable-free",
    ],
)
async def test_generate_read_at_a_resource_limit_is_charged_against_the_quota(
    async_client, monkeypatch, detail, refusal, charged
):
    """Issues #1202 and #1409: a PDF or tgz read that ends at a resource limit books
    LIMIT_REFUSAL_CHARGE_TOKENS against the caller's quota, so hostile uploads that
    hold the readers are not free; the 400 and its detail are unchanged. A parse
    failure, or a tgz refused by one of the walk's own ceilings, ends at once and is not
    charged. The provider and inventory are never called."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 100_000)
    assert extractor_module.LIMIT_REFUSAL_CHARGE_TOKENS == 20_000

    async def refusing_extract_files(uploads, owner=None):
        assert owner == uuid.UUID(_USER_ID)
        raise refusal(detail)

    monkeypatch.setattr(generate_module, "extract_files", refusing_extract_files)
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    calls = _override_inventory({"EX3400": 4})
    files = [("files", ("doc.pdf", b"%PDF-1.4", "application/pdf"))]
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, files=files, headers=headers)
    assert (resp.status_code, resp.json()["detail"]) == (400, detail)
    assert calls["n"] == 0
    async with _TestSessionLocal() as db:
        assert await usage_repo.get_today_total(db, uuid.UUID(_USER_ID)) == charged


async def test_five_limit_refusals_exhaust_a_100k_quota(async_client, monkeypatch):
    """The arithmetic in AI-UPLOAD-25: with AI_DAILY_TOKEN_QUOTA 100,000, five refused
    reads book 100,000 tokens and the sixth request answers 429 before any read."""
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 100_000)
    reads = {"n": 0}

    async def refusing_extract_files(uploads, owner=None):
        reads["n"] += 1
        raise extractor_module.PdfLimitRefusal(extractor_module.PDF_MEMORY_DETAIL)

    monkeypatch.setattr(generate_module, "extract_files", refusing_extract_files)
    app.dependency_overrides[get_ai_client] = lambda: _ExplodingAI()
    _override_inventory({"EX3400": 4})
    files = [("files", ("doc.pdf", b"%PDF-1.4", "application/pdf"))]
    headers = {"Authorization": f"Bearer {_user_token()}"}
    statuses = []
    async with async_client as client:
        for _ in range(6):
            resp = await client.post(
                "/generate", data={"prompt": "x"}, files=files, headers=headers
            )
            statuses.append(resp.status_code)
    assert statuses == [400] * 5 + [429]
    assert reads["n"] == 5


# --- The generation window (issue #1948) -----------------------------------------


def _counting_ai(response: dict[str, Any]) -> list[str]:
    """Stub the model with `response` on every call; returns a list that gets one
    entry (the inventory block) per model call."""
    blocks: list[str] = []

    class CountingAI:
        async def propose_topology(
            self,
            *,
            inventory_block: str,
            user_prompt: str,
            file_context: str = "",
            template_names: list[str] | None = None,
            repair_feedback: str = "",
        ):
            blocks.append(inventory_block)
            return response, Usage(input_tokens=10, output_tokens=20)

    app.dependency_overrides[get_ai_client] = lambda: CountingAI()
    return blocks


def _forbid_inventory_reads(monkeypatch) -> dict[str, int]:
    """Count calls to either summary loader and either candidate read."""
    calls = {"plain": 0, "window": 0, "candidates": 0}

    async def _plain():
        calls["plain"] += 1
        return InventorySummary({"sw": 1}, {"sw": "tpl-sw"})

    async def _window(window):
        calls["window"] += 1
        return InventorySummary({"sw": 1}, {"sw": "tpl-sw"}, window=window)

    async def _candidates(*args, **kwargs):
        calls["candidates"] += 1
        return []

    app.dependency_overrides[_inventory_provider] = lambda: _plain
    app.dependency_overrides[_window_inventory_provider] = lambda: _window
    monkeypatch.setattr(generator_module, "fetch_available_devices", _candidates)
    monkeypatch.setattr(generator_module, "fetch_free_devices", _candidates)
    return calls


_ONE_SW = {
    "purpose": "one switch",
    "devices": [{"role": "sw-a", "template_name": "sw"}],
    "edges": [],
}


def _later_window() -> tuple[datetime, datetime]:
    start = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
    return start, start + timedelta(hours=4)


@pytest.mark.parametrize("given", ["start_time", "end_time"])
async def test_generate_refuses_one_window_bound_alone(async_client, monkeypatch, given):
    calls = _forbid_inventory_reads(monkeypatch)
    blocks = _counting_ai(_ONE_SW)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x", given: "2030-01-01T10:00:00Z"},
            headers=headers,
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "start_time and end_time must be given together"
    assert calls == {"plain": 0, "window": 0, "candidates": 0}
    assert blocks == []


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2030-01-01T10:00:00Z", "2030-01-01T10:00:00Z"),
        ("2030-01-01T10:00:00Z", "2030-01-01T09:59:59.999999Z"),
        # The same instant in two offsets is an empty window too.
        ("2030-01-01T10:00:00Z", "2030-01-01T15:30:00+05:30"),
    ],
)
async def test_generate_refuses_an_end_not_after_the_start(async_client, monkeypatch, start, end):
    calls = _forbid_inventory_reads(monkeypatch)
    blocks = _counting_ai(_ONE_SW)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x", "start_time": start, "end_time": end},
            headers=headers,
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "end_time must be after start_time"
    assert calls == {"plain": 0, "window": 0, "candidates": 0}
    assert blocks == []


@pytest.mark.parametrize(
    ("field", "start", "end"),
    [
        ("start_time", "0001-01-01T00:00:00+05:00", "2030-01-01T10:00:00Z"),
        ("end_time", "2030-01-01T10:00:00Z", "9999-12-31T23:59:59-01:00"),
    ],
)
async def test_generate_refuses_a_time_with_no_utc_equivalent(
    async_client, monkeypatch, field, start, end
):
    calls = _forbid_inventory_reads(monkeypatch)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x", "start_time": start, "end_time": end},
            headers=headers,
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == (
        f"{field} must fall between 0001-01-01T00:00:00Z and "
        "9999-12-31T23:59:59.999999Z once converted to UTC"
    )
    assert calls == {"plain": 0, "window": 0, "candidates": 0}


async def test_generate_refuses_a_window_time_that_is_not_a_time(async_client, monkeypatch):
    calls = _forbid_inventory_reads(monkeypatch)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x", "start_time": "tomorrow", "end_time": "2030-01-01T10:00:00Z"},
            headers=headers,
        )
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "start_time"]
    assert calls == {"plain": 0, "window": 0, "candidates": 0}


async def test_generate_window_is_checked_before_the_provider_gate(async_client, monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_api_key", "")
    monkeypatch.setattr(config_module.settings, "ai_base_url", "")
    calls = _forbid_inventory_reads(monkeypatch)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate", data={"prompt": "x", "start_time": "2030-01-01T10:00:00Z"}, headers=headers
        )
    assert resp.status_code == 422
    assert calls == {"plain": 0, "window": 0, "candidates": 0}


async def test_generate_with_a_window_counts_and_resolves_only_devices_free_for_it(
    async_client, monkeypatch
):
    """The whole windowed path through the real route, inventory client, and
    availability client: device 0 is booked over the window, so the model sees one
    available and the resolver picks device 1; the response echoes the window as UTC
    instants whatever offset was sent."""
    start, end = _later_window()
    up = WindowUpstream(templates={"sw": ["AVAILABLE", "RESERVED"]})
    up.book(device_id("sw", 0), start - timedelta(hours=1), end + timedelta(hours=1))
    up.install(monkeypatch)
    _override_pathfind(monkeypatch)
    blocks = _counting_ai(_ONE_SW)
    offset = timezone(timedelta(hours=-7))
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={
                "prompt": "x",
                "start_time": start.astimezone(offset).isoformat(),
                "end_time": end.astimezone(offset).isoformat(),
            },
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [d["device"]["id"] for d in body["devices"]] == [device_id("sw", 1)]
    assert body["window"] == {
        "start_time": start.isoformat().replace("+00:00", "Z"),
        "end_time": end.isoformat().replace("+00:00", "Z"),
    }
    [block] = blocks
    assert block.splitlines()[1:] == ["- sw: 1 available"]
    assert block.splitlines()[0].startswith("Available means free for the whole requested window")
    asked = up.availability_requests()
    assert {(b["start_time"], b["end_time"]) for b in asked} == {
        (start.isoformat(), end.isoformat())
    }


@pytest.mark.parametrize(
    ("past_the_grace", "drawn"),
    [
        # Just past the grace: a commit a few minutes later would be a start-now
        # booking, so the RESERVED device is never offered (issue #2018).
        (timedelta(seconds=60), 1),
        # Past the grace plus the review margin: it is offered, first in inventory order.
        (timedelta(seconds=START_NOW_REVIEW_MARGIN_SECONDS + 120), 0),
    ],
    ids=["inside-the-margin", "past-the-margin"],
)
async def test_generate_offers_a_reserved_device_only_past_the_review_margin(
    async_client, monkeypatch, past_the_grace, drawn
):
    monkeypatch.setattr(config_module.settings, "reservation_start_grace_seconds", 300)
    start = (datetime.now(timezone.utc) + timedelta(seconds=300) + past_the_grace).replace(
        microsecond=0
    )
    end = start + timedelta(hours=1)
    # Device 0 is RESERVED now and free over the window; device 1 is AVAILABLE.
    up = WindowUpstream(templates={"sw": ["RESERVED", "AVAILABLE"]})
    up.install(monkeypatch)
    _override_pathfind(monkeypatch)
    blocks = _counting_ai(_ONE_SW)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x", "start_time": start.isoformat(), "end_time": end.isoformat()},
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    assert [d["device"]["id"] for d in resp.json()["devices"]] == [device_id("sw", drawn)]
    [block] = blocks
    assert block.splitlines()[1:] == [f"- sw: {2 - drawn} available"]


async def test_generate_with_a_window_whose_devices_are_all_booked_is_409_without_a_model_call(
    async_client, monkeypatch
):
    start, end = _later_window()
    up = WindowUpstream(templates={"sw": ["AVAILABLE"]})
    up.book(device_id("sw", 0), start, end)
    up.install(monkeypatch)
    blocks = _counting_ai(_ONE_SW)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x", "start_time": start.isoformat(), "end_time": end.isoformat()},
            headers=headers,
        )
    assert resp.status_code == 409
    assert resp.json()["detail"] == NO_FREE_TEMPLATES_FOR_WINDOW_DETAIL
    assert resp.json()["detail"] == (
        "No device templates with available devices that you can see. Try another window, "
        "or an administrator can add devices or give you access to a device group."
    )
    assert NO_FREE_TEMPLATES_FOR_WINDOW_DETAIL != NO_AVAILABLE_TEMPLATES_DETAIL
    assert blocks == []


@pytest.mark.parametrize("code", [400, 422])
async def test_generate_availability_refusing_the_request_is_422_not_retry(
    async_client, monkeypatch, code
):
    """A 400 or a 422 from availability on the summary says the request is wrong: the
    pinned 422 that says to change the window, never AI-GEN-19's 503 that says to
    retry, and no model call."""
    start, end = _later_window()
    up = WindowUpstream(
        templates={"sw": ["AVAILABLE"]},
        availability_override=lambda request: httpx.Response(
            code, json={"detail": [{"msg": "reservations:8000 refused"}]}
        ),
    )
    up.install(monkeypatch)
    blocks = _counting_ai(_ONE_SW)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x", "start_time": start.isoformat(), "end_time": end.isoformat()},
            headers=headers,
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == AVAILABILITY_WINDOW_REFUSED_DETAIL
    assert resp.json()["detail"] == (
        "Reservations refused the requested window; no topology was generated. Change the "
        "start or end time."
    )
    assert "Retry" not in resp.json()["detail"]
    assert blocks == []


async def test_generate_availability_refusing_the_request_while_resolving_is_422(
    async_client, monkeypatch
):
    """The summary's availability read answers; the resolver's answers 422: one model
    call, no repair, the pinned 422."""
    start, end = _later_window()
    up = WindowUpstream(templates={"sw": ["AVAILABLE"]})
    honest = up.handler
    seen = {"n": 0}

    def refuses_later(request):
        if request.method == "POST":
            seen["n"] += 1
            if seen["n"] > 1:
                up.requests.append(request)
                return httpx.Response(422, json={"detail": "x"})
        return honest(request)

    up.install(monkeypatch, refuses_later)
    _override_pathfind(monkeypatch)
    blocks = _counting_ai(_ONE_SW)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x", "start_time": start.isoformat(), "end_time": end.isoformat()},
            headers=headers,
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == AVAILABILITY_WINDOW_REFUSED_DETAIL
    assert len(blocks) == 1
    assert seen["n"] == 2


@pytest.mark.parametrize(
    "answer",
    [
        lambda request: httpx.Response(503, json={"detail": "reservations:8000 down"}),
        lambda request: httpx.Response(200, text="not json"),
        lambda request: httpx.Response(200, json={"devices": []}),
    ],
    ids=["5xx", "not-json", "missing-device"],
)
async def test_generate_availability_failure_on_the_summary_is_503_before_any_model_call(
    async_client, monkeypatch, answer
):
    start, end = _later_window()
    up = WindowUpstream(templates={"sw": ["AVAILABLE"]}, availability_override=answer)
    up.install(monkeypatch)
    blocks = _counting_ai(_ONE_SW)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x", "start_time": start.isoformat(), "end_time": end.isoformat()},
            headers=headers,
        )
    assert resp.status_code == 503
    assert resp.json()["detail"] == AVAILABILITY_UNAVAILABLE_DETAIL
    assert resp.json()["detail"] == (
        "Could not check device availability for the requested window; no topology was "
        "generated. Retry the request."
    )
    assert blocks == []


async def test_generate_availability_failure_while_resolving_is_503_and_not_repaired(
    async_client, monkeypatch
):
    """The summary's availability read answers; the resolver's fails: one model call,
    no repair, the pinned 503, and never a device chosen by its status now."""
    start, end = _later_window()
    up = WindowUpstream(templates={"sw": ["AVAILABLE"]})
    honest = up.handler
    seen = {"n": 0}

    def flaky(request):
        if request.method == "POST":
            seen["n"] += 1
            if seen["n"] > 1:
                up.requests.append(request)
                raise httpx.ReadTimeout("timed out", request=request)
        return honest(request)

    up.install(monkeypatch, flaky)
    _override_pathfind(monkeypatch)
    blocks = _counting_ai(_ONE_SW)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x", "start_time": start.isoformat(), "end_time": end.isoformat()},
            headers=headers,
        )
    assert resp.status_code == 503
    assert resp.json()["detail"] == AVAILABILITY_UNAVAILABLE_DETAIL
    assert len(blocks) == 1
    assert seen["n"] == 2


async def test_generate_without_a_window_makes_todays_reads_and_echoes_no_window(
    async_client, monkeypatch
):
    calls = _forbid_inventory_reads(monkeypatch)

    async def _plain_candidates(token, template_id, count):
        calls["candidates"] += 1
        return [{"id": "dev-1", "name": "dev-1", "status": "AVAILABLE"}]

    monkeypatch.setattr(generator_module, "fetch_available_devices", _plain_candidates)
    _override_pathfind(monkeypatch)
    blocks = _counting_ai(
        {
            **_ONE_SW,
            "window": {"start_time": "2030-01-01T00:00:00Z", "end_time": "2030-01-02T00:00:00Z"},
        }
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["window"] is None
    assert calls == {"plain": 1, "window": 0, "candidates": 1}
    assert blocks == ["- sw: 1 available"]


# A model answer's own `window` key, well formed or not: never validated, never echoed
# (AI-GEN-20). Before the generator dropped it, a malformed one failed generation 502.
_MODEL_WINDOWS = {
    "well formed": {"start_time": "2031-01-01T00:00:00Z", "end_time": "2031-01-02T00:00:00Z"},
    "a string": "garbage",
    "a bad time": {"start_time": "tomorrow"},
    "a number": 7,
    "null": None,
}


@pytest.mark.parametrize("model_window", sorted(_MODEL_WINDOWS))
async def test_generate_with_a_window_echoes_the_request_never_the_models(
    async_client, monkeypatch, model_window
):
    calls = _forbid_inventory_reads(monkeypatch)

    async def _free(token, template_id, count, window):
        calls["candidates"] += 1
        return [{"id": "dev-1", "name": "dev-1", "status": "AVAILABLE"}]

    monkeypatch.setattr(generator_module, "fetch_free_devices", _free)
    _override_pathfind(monkeypatch)
    _counting_ai({**_ONE_SW, "window": _MODEL_WINDOWS[model_window]})
    start, end = _later_window()
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={
                "prompt": "x",
                # An offset and no offset (taken as UTC): echoed as UTC instants.
                "start_time": start.astimezone(timezone(timedelta(hours=2))).isoformat(),
                "end_time": end.replace(tzinfo=None).isoformat(),
            },
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["window"] == {
        "start_time": start.isoformat().replace("+00:00", "Z"),
        "end_time": end.isoformat().replace("+00:00", "Z"),
    }
    assert calls == {"plain": 0, "window": 1, "candidates": 1}


@pytest.mark.parametrize("model_window", sorted(_MODEL_WINDOWS))
async def test_generate_without_a_window_ignores_any_model_window(
    async_client, monkeypatch, model_window
):
    _forbid_inventory_reads(monkeypatch)

    async def _plain_candidates(token, template_id, count):
        return [{"id": "dev-1", "name": "dev-1", "status": "AVAILABLE"}]

    monkeypatch.setattr(generator_module, "fetch_available_devices", _plain_candidates)
    _override_pathfind(monkeypatch)
    _counting_ai({**_ONE_SW, "window": _MODEL_WINDOWS[model_window]})
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["window"] is None


async def test_generate_ignores_a_model_file_summaries_key(async_client, monkeypatch):
    """The other key the generator sets itself: a malformed `file_summaries` in the
    model's answer is dropped before validation, and the answer lists the request's
    own uploads (none here)."""
    _forbid_inventory_reads(monkeypatch)

    async def _plain_candidates(token, template_id, count):
        return [{"id": "dev-1", "name": "dev-1", "status": "AVAILABLE"}]

    monkeypatch.setattr(generator_module, "fetch_available_devices", _plain_candidates)
    _override_pathfind(monkeypatch)
    _counting_ai({**_ONE_SW, "file_summaries": "garbage"})
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["file_summaries"] == []


async def test_generate_with_a_window_and_a_file_echoes_the_window(async_client, monkeypatch):
    calls = _forbid_inventory_reads(monkeypatch)

    async def _free(token, template_id, count, window):
        calls["candidates"] += 1
        return [{"id": "dev-1", "name": "dev-1", "status": "AVAILABLE"}]

    monkeypatch.setattr(generator_module, "fetch_free_devices", _free)
    _override_pathfind(monkeypatch)
    _counting_ai(_ONE_SW)
    start, end = _later_window()
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x", "start_time": start.isoformat(), "end_time": end.isoformat()},
            files=[("files", ("case.txt", b"support case body", "text/plain"))],
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["file_summaries"] == [{"filename": "case.txt", "chars": 17, "truncated": False}]
    assert body["window"] == {
        "start_time": start.isoformat().replace("+00:00", "Z"),
        "end_time": end.isoformat().replace("+00:00", "Z"),
    }
    assert calls == {"plain": 0, "window": 1, "candidates": 1}


async def test_generate_with_two_empty_times_takes_the_no_window_path(async_client, monkeypatch):
    """`start_time=""` with `end_time=""` reads as no window (AI-GEN-1): today's
    summary, no availability, no echo. One empty time beside a real one is a window
    given by halves."""
    calls = _forbid_inventory_reads(monkeypatch)

    async def _plain_candidates(token, template_id, count):
        calls["candidates"] += 1
        return [{"id": "dev-1", "name": "dev-1", "status": "AVAILABLE"}]

    monkeypatch.setattr(generator_module, "fetch_available_devices", _plain_candidates)
    _override_pathfind(monkeypatch)
    _counting_ai(_ONE_SW)
    start, _ = _later_window()
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate", data={"prompt": "x", "start_time": "", "end_time": ""}, headers=headers
        )
        half = await client.post(
            "/generate",
            data={"prompt": "x", "start_time": start.isoformat(), "end_time": ""},
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["window"] is None
    assert calls == {"plain": 1, "window": 0, "candidates": 1}
    assert half.status_code == 422
    assert half.json()["detail"] == "start_time and end_time must be given together"


# --- What a create refuses, refused before anything is read ----------------------

_BOUNDS_NOW = datetime(2030, 3, 1, 9, 0, tzinfo=timezone.utc)


def _window_refusal(start: datetime, end: datetime) -> str | None:
    """`_request_window`'s 422 detail for [start, end) judged at _BOUNDS_NOW, or None
    when it accepts the window."""
    try:
        _request_window(start, end, _BOUNDS_NOW)
    except HTTPException as e:
        assert e.status_code == 422
        return e.detail
    return None


def test_a_start_older_than_the_grace_is_refused_with_creates_sentence(monkeypatch):
    monkeypatch.setattr(config_module.settings, "reservation_start_grace_seconds", 300)
    at_grace = _BOUNDS_NOW - timedelta(seconds=300)
    assert _window_refusal(at_grace, _BOUNDS_NOW + timedelta(hours=1)) is None
    assert _window_refusal(at_grace - timedelta(microseconds=1), _BOUNDS_NOW) == (
        "start_time is too far in the past (more than 300s before now)"
    )
    monkeypatch.setattr(config_module.settings, "reservation_start_grace_seconds", 0)
    assert _window_refusal(_BOUNDS_NOW, _BOUNDS_NOW + timedelta(hours=1)) is None
    assert _window_refusal(_BOUNDS_NOW - timedelta(microseconds=1), _BOUNDS_NOW) == (
        "start_time is too far in the past (more than 0s before now)"
    )


@pytest.mark.parametrize(
    ("ahead", "text"), [(365 * 86400, "365 days"), (86400, "1 day"), (90000, "90000s")]
)
def test_a_start_past_the_ahead_bound_is_refused_with_creates_sentence(monkeypatch, ahead, text):
    monkeypatch.setattr(config_module.settings, "reservation_max_start_ahead_seconds", ahead)
    at_bound = _BOUNDS_NOW + timedelta(seconds=ahead)
    assert _window_refusal(at_bound, at_bound + timedelta(hours=1)) is None
    past = at_bound + timedelta(microseconds=1)
    assert _window_refusal(past, past + timedelta(hours=1)) == (
        f"start_time is too far in the future (more than {text} after now)"
    )


def test_zero_disables_the_ahead_bound_and_the_duration_cap(monkeypatch):
    monkeypatch.setattr(config_module.settings, "reservation_max_start_ahead_seconds", 0)
    monkeypatch.setattr(config_module.settings, "reservation_max_duration_seconds", 0)
    far = _BOUNDS_NOW + timedelta(days=5000)
    assert _window_refusal(far, far + timedelta(days=4000)) is None


def test_a_window_longer_than_the_cap_is_refused_with_creates_sentence(monkeypatch):
    monkeypatch.setattr(config_module.settings, "reservation_max_duration_seconds", 3600)
    start = _BOUNDS_NOW + timedelta(hours=2)
    assert _window_refusal(start, start + timedelta(seconds=3600)) is None
    assert _window_refusal(start, start + timedelta(seconds=3600, microseconds=1)) == (
        "reservation duration exceeds the maximum of 3600s"
    )


def test_the_window_checks_run_in_creates_order(monkeypatch):
    """An empty window is refused as empty, a start both too old and too long as too
    old, and one both too far ahead and too long as too far ahead: create's order."""
    monkeypatch.setattr(config_module.settings, "reservation_start_grace_seconds", 300)
    monkeypatch.setattr(config_module.settings, "reservation_max_start_ahead_seconds", 86400)
    monkeypatch.setattr(config_module.settings, "reservation_max_duration_seconds", 3600)
    old = _BOUNDS_NOW - timedelta(days=1)
    assert _window_refusal(old, old) == "end_time must be after start_time"
    assert _window_refusal(old, old + timedelta(days=3)).startswith(
        "start_time is too far in the past"
    )
    far = _BOUNDS_NOW + timedelta(days=3)
    assert _window_refusal(far, far + timedelta(days=3)).startswith(
        "start_time is too far in the future"
    )


@pytest.mark.parametrize("bound", ["past", "ahead", "duration"])
async def test_generate_refuses_what_a_create_refuses_before_any_read(
    async_client, monkeypatch, bound
):
    """Through the route, with the provider unconfigured: the 422 with create's
    sentence, before the provider gate, any inventory read, or any model call."""
    monkeypatch.setattr(config_module.settings, "ai_api_key", "")
    monkeypatch.setattr(config_module.settings, "ai_base_url", "")
    calls = _forbid_inventory_reads(monkeypatch)
    blocks = _counting_ai(_ONE_SW)
    now = datetime.now(timezone.utc)
    grace = config_module.settings.reservation_start_grace_seconds
    ahead = config_module.settings.reservation_max_start_ahead_seconds
    cap = config_module.settings.reservation_max_duration_seconds
    start, end = {
        "past": (now - timedelta(seconds=grace + 60), now + timedelta(hours=1)),
        "ahead": (now + timedelta(seconds=ahead + 3600), now + timedelta(seconds=ahead + 7200)),
        "duration": (now + timedelta(hours=1), now + timedelta(hours=1, seconds=cap + 1)),
    }[bound]
    detail = {
        "past": f"start_time is too far in the past (more than {grace}s before now)",
        "ahead": "start_time is too far in the future (more than 365 days after now)",
        "duration": f"reservation duration exceeds the maximum of {cap}s",
    }[bound]
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post(
            "/generate",
            data={"prompt": "x", "start_time": start.isoformat(), "end_time": end.isoformat()},
            headers=headers,
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == detail
    assert calls == {"plain": 0, "window": 0, "candidates": 0}
    assert blocks == []


# --- Issue #2016: the generate path's read sequences each have one deadline --------

# What a slow upstream waits before each answer; every deadline below is set far under
# it, so a request that waited for the upstream instead takes at least this long. The
# wait is cancelled with the deadline, so a route that keeps its deadline answers in a
# fraction of a second even pinned to one loaded core (issue #2016).
SLOW_UPSTREAM_SECONDS = 5.0
SHORT_DEADLINE_SECONDS = 0.05


def _slow_after(up: WindowUpstream, fast: int, asked: list[httpx.Request]):
    """`up`'s handler, answering the first `fast` requests at once and every later one
    after SLOW_UPSTREAM_SECONDS; each request is recorded in `asked` as it arrives.
    A fast answer still yields to the event loop once, as a real read does, so a
    deadline already passed is seen there."""

    async def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        await asyncio.sleep(SLOW_UPSTREAM_SECONDS if len(asked) > fast else 0)
        return up.handler(request)

    return handler


def _window_form(windowed: bool) -> dict[str, str]:
    if not windowed:
        return {"prompt": "x"}
    start, end = _later_window()
    return {"prompt": "x", "start_time": start.isoformat(), "end_time": end.isoformat()}


@pytest.mark.parametrize("windowed", [True, False], ids=["window", "no-window"])
@pytest.mark.timeout(30)
async def test_generate_summary_past_its_deadline_is_503_before_any_model_call(
    async_client, monkeypatch, windowed
):
    """AI-GEN-21 (issue #2016) through the route: inventory answers every request only
    after 5 s; with the summary's deadline at 50 ms the route answers the inventory
    503 before inventory's first answer would have come, and the model is never
    called."""
    import time

    from app.services import inventory_client

    monkeypatch.setattr(inventory_client, "SUMMARY_DEADLINE_SECONDS", SHORT_DEADLINE_SECONDS)
    up = WindowUpstream(templates={"sw": ["AVAILABLE"]})
    asked: list[httpx.Request] = []
    up.install(monkeypatch, _slow_after(up, 0, asked))
    blocks = _counting_ai(_ONE_SW)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    started = time.monotonic()
    async with async_client as client:
        resp = await client.post("/generate", data=_window_form(windowed), headers=headers)
    elapsed = time.monotonic() - started

    assert resp.status_code == 503
    assert resp.json()["detail"] == INVENTORY_UNAVAILABLE_DETAIL
    assert blocks == []
    assert len(asked) == 1
    assert elapsed < SLOW_UPSTREAM_SECONDS


@pytest.mark.parametrize(
    ("windowed", "summary_requests"), [(True, 3), (False, 2)], ids=["window", "no-window"]
)
@pytest.mark.timeout(30)
async def test_generate_candidate_reads_past_their_deadline_are_503_and_not_repaired(
    async_client, monkeypatch, windowed, summary_requests
):
    """AI-RESOLVE-17 (issue #2016) through the route: the summary is answered at once
    (`GET /templates`, `GET /devices`, and with a window one `POST /availability`), and
    every later request only after 5 s; with the resolver's deadline at 50 ms the
    route answers the inventory 503 of AI-RESOLVE-3 after one model call, no repair."""
    import time

    monkeypatch.setattr(
        generator_module, "RESOLVER_CANDIDATES_DEADLINE_SECONDS", SHORT_DEADLINE_SECONDS
    )
    up = WindowUpstream(templates={"sw": ["AVAILABLE"]})
    asked: list[httpx.Request] = []
    up.install(monkeypatch, _slow_after(up, summary_requests, asked))
    _override_pathfind(monkeypatch)
    blocks = _counting_ai(_ONE_SW)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    started = time.monotonic()
    async with async_client as client:
        resp = await client.post("/generate", data=_window_form(windowed), headers=headers)
    elapsed = time.monotonic() - started

    assert resp.status_code == 503
    assert resp.json()["detail"] == INVENTORY_UNAVAILABLE_DETAIL
    assert len(blocks) == 1
    assert len(asked) == summary_requests + 1
    assert asked[-1].method == "GET" and asked[-1].url.path.endswith("/devices")
    assert elapsed < SLOW_UPSTREAM_SECONDS


@pytest.mark.timeout(30)
async def test_generate_candidate_reads_under_their_deadline_are_unchanged(
    async_client, monkeypatch
):
    """The control (issue #2016): the same route with every request answered at once
    resolves the proposal under the default deadline."""
    up = WindowUpstream(templates={"sw": ["AVAILABLE"]})
    asked: list[httpx.Request] = []
    up.install(monkeypatch, _slow_after(up, 10**6, asked))
    _override_pathfind(monkeypatch)
    blocks = _counting_ai(_ONE_SW)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data=_window_form(True), headers=headers)
    assert resp.status_code == 200, resp.text
    assert [d["device"]["id"] for d in resp.json()["devices"]] == [device_id("sw", 0)]
    assert len(blocks) == 1


class _TimeoutAtRecorder:
    """Stands in for the `asyncio` module inside the generator (issue #2016): every
    attribute is the real module's, and `timeout_at` records the instant it is given,
    and the loop's time then, before it returns the real context manager, so a test can
    see which deadline each candidate read ran under."""

    def __init__(self) -> None:
        self.whens: list[float] = []
        self.loop_times: list[float] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    def timeout_at(self, when: float | None):
        self.whens.append(when)
        self.loop_times.append(asyncio.get_running_loop().time())
        return asyncio.timeout_at(when)


def _two_template_resolution(monkeypatch) -> tuple[_TimeoutAtRecorder, list[str]]:
    """The generator's `asyncio` replaced by a recorder, and its candidate reads by
    `_override_resolver`'s fake, each read recorded by template id and taking 1 ms, so
    the loop's time moves on between two reads."""
    recorder = _TimeoutAtRecorder()
    monkeypatch.setattr(generator_module, "asyncio", recorder)
    _override_inventory({"EX3400": 8, "Client": 8})
    _override_resolver(monkeypatch)
    fake = generator_module.fetch_available_devices
    reads: list[str] = []

    async def _read(token: str, template_id: str, count: int):
        reads.append(template_id)
        await asyncio.sleep(0.001)
        return await fake(token, template_id, count)

    monkeypatch.setattr(generator_module, "fetch_available_devices", _read)
    return recorder, reads


_TWO_TEMPLATES = {
    "purpose": "one link",
    "devices": [
        {"role": "fw", "template_name": "EX3400"},
        {"role": "client", "template_name": "Client"},
    ],
    "edges": [{"source_role": "fw", "target_role": "client", "layer": "L2"}],
}


@pytest.mark.timeout(30)
async def test_every_candidate_read_of_one_resolution_runs_under_one_deadline(
    async_client, monkeypatch
):
    """AI-RESOLVE-17 (issue #2016): a proposal of two templates makes two candidate
    reads, and both run under the one instant set before the first,
    RESOLVER_CANDIDATES_DEADLINE_SECONDS after it; a deadline set per template would
    give the second read a later instant."""
    recorder, reads = _two_template_resolution(monkeypatch)
    _override_ai(_TWO_TEMPLATES)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)

    assert resp.status_code == 200, resp.text
    assert reads == ["tpl-EX3400", "tpl-Client"]
    assert len(recorder.whens) == 2
    assert recorder.whens[0] == recorder.whens[1]
    ahead = recorder.whens[0] - recorder.loop_times[0]
    assert generator_module.RESOLVER_CANDIDATES_DEADLINE_SECONDS - 1 < ahead
    assert ahead <= generator_module.RESOLVER_CANDIDATES_DEADLINE_SECONDS


@pytest.mark.timeout(30)
async def test_each_repair_attempts_resolution_has_its_own_deadline(async_client, monkeypatch):
    """AI-RESOLVE-17 (issue #2016): a generate that repairs once resolves twice, and each
    resolution's two reads share one instant while the second resolution's is later
    than the first's; one deadline kept across the attempts would give both the
    same."""
    monkeypatch.setattr(config_module.settings, "ai_generate_max_repairs", 1)
    recorder, reads = _two_template_resolution(monkeypatch)
    _override_pathfind(monkeypatch, reachable=set())
    _override_ai(_TWO_TEMPLATES)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["error"] == "topology_unconnectable"
    assert reads == ["tpl-EX3400", "tpl-Client"] * 2
    first, second = recorder.whens[:2], recorder.whens[2:]
    assert len(recorder.whens) == 4
    assert first[0] == first[1] and second[0] == second[1]
    assert second[0] > first[0]


def test_the_generate_path_deadlines_are_the_sizes_their_rules_state():
    """AI-RESOLVE-7 and AI-RESOLVE-17 (issue #2016)."""
    from app.services import cabling_client

    assert generator_module.RESOLVER_CANDIDATES_DEADLINE_SECONDS == 30.0
    assert cabling_client.PATHFIND_DEADLINE_SECONDS == 60.0


def _slow_pathfind(delay: float, asked: list[int]):
    async def handler(request: httpx.Request) -> httpx.Response:
        pairs = json.loads(request.content)["pairs"]
        asked.append(len(pairs))
        await asyncio.sleep(delay)
        return httpx.Response(
            200, json={"results": [{**pair, "reachable": True} for pair in pairs]}
        )

    return handler


@pytest.mark.timeout(30)
async def test_pathfind_batch_past_its_deadline_fails_closed(monkeypatch):
    """AI-RESOLVE-7 (issue #2016): 450 pairs are three chunks; cabling answers each
    after 40 ms, and with the deadline set to 60 ms the batch raises
    CablingUnavailableError before the third chunk, never the results of the chunks
    that answered. Without the deadline all three answer (about 0.12 s)."""
    from app.services import cabling_client

    monkeypatch.setattr(cabling_client, "PATHFIND_DEADLINE_SECONDS", 0.06)
    asked: list[int] = []
    _patch_cabling_transport(monkeypatch, _slow_pathfind(0.04, asked))
    pairs = [(f"s{i}", f"t{i}") for i in range(450)]
    with pytest.raises(CablingUnavailableError) as exc:
        await cabling_client.fetch_pathfind_batch("caller-jwt", pairs)
    assert str(exc.value) == "pathfind did not finish within its deadline"
    assert asked[:1] == [200] and len(asked) < 3


@pytest.mark.timeout(30)
async def test_pathfind_batch_under_its_deadline_is_unchanged(monkeypatch):
    """The control (issue #2016): the same three chunks answered at once."""
    from app.services import cabling_client

    asked: list[int] = []
    _patch_cabling_transport(monkeypatch, _slow_pathfind(0, asked))
    pairs = [(f"s{i}", f"t{i}") for i in range(450)]
    results = await cabling_client.fetch_pathfind_batch("caller-jwt", pairs)
    assert asked == [200, 200, 50]
    assert len(results) == 450


@pytest.mark.timeout(30)
async def test_generate_pathfind_past_its_deadline_is_the_cabling_503(async_client, monkeypatch):
    """AI-RESOLVE-6 and AI-RESOLVE-7 (issue #2016) through the route and the real
    cabling client: cabling answers only after 5 s; with the pathfind deadline at
    50 ms the route answers the cabling 503 after one model call, before cabling's
    answer would have come."""
    import time

    from app.services import cabling_client

    _override_inventory({"EX3400": 8, "Client": 8})
    _override_resolver(monkeypatch)
    monkeypatch.setattr(
        generator_module, "fetch_pathfind_batch", cabling_client.fetch_pathfind_batch
    )
    monkeypatch.setattr(cabling_client, "PATHFIND_DEADLINE_SECONDS", SHORT_DEADLINE_SECONDS)
    asked: list[int] = []
    _patch_cabling_transport(monkeypatch, _slow_pathfind(SLOW_UPSTREAM_SECONDS, asked))
    proposal = {
        "purpose": "one link",
        "devices": [
            {"role": "fw", "template_name": "EX3400"},
            {"role": "client", "template_name": "Client"},
        ],
        "edges": [{"source_role": "fw", "target_role": "client", "layer": "L2"}],
    }
    blocks = _counting_ai(proposal)
    headers = {"Authorization": f"Bearer {_user_token()}"}
    started = time.monotonic()
    async with async_client as client:
        resp = await client.post("/generate", data={"prompt": "x"}, headers=headers)
    elapsed = time.monotonic() - started

    assert resp.status_code == 503
    assert resp.json()["detail"] == CABLING_UNAVAILABLE_DETAIL
    assert len(blocks) == 1
    assert len(asked) == 1
    assert elapsed < SLOW_UPSTREAM_SECONDS
