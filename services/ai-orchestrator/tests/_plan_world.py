"""The world the device plan tests run in: the real app and its real `AIClient`, a model
that answers what a test says, and an inventory that keeps devices by the import's rules.

`Model` stands where the provider does, so the structured call, its tool, and the stop
reason are the product's own; it keeps every request. `Inventory` answers the routes the
feature calls through respx and keeps every request; a test can put its own answer, or an
error, in the place of any of them. No test reaches a model or a service.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser
from email.policy import HTTP
from typing import Any

import httpx
import jwt
import respx
from app import config as config_module
from app.main import app
from app.services.ai_client import AIClient, get_ai_client
from app.services.llm_provider import ProviderResponse, ToolUseBlock, Usage
from httpx import ASGITransport, AsyncClient

INVENTORY = config_module.settings.inventory_service_url.rstrip("/")
TEMPLATE_ID = "7e1a0000-0000-4000-8000-000000000001"
ADMIN, OTHER_ADMIN = uuid.uuid4(), uuid.uuid4()
# Marked values that must never leave for the model, a stored row, or a log line.
TEMPLATE_CREDENTIAL = "tmpl-cred-9f3b"
TYPED = "typed-cred-51c7"

SECTIONS = [
    {
        "name": "Login",
        "fields": [
            {"key": "ip", "label": "IP Address", "type": "string", "required": True},
            {"key": "port", "label": "SSH Port", "type": "number", "default": 22},
            {
                "key": "role",
                "label": "Role",
                "type": "dropdown",
                "options": ["leaf", "spine"],
            },
            {"key": "password", "label": "Password", "type": "password", "required": True},
            {
                "key": "enable",
                "label": "Enable Password",
                "type": "password",
                "required": True,
                "default": TEMPLATE_CREDENTIAL,
            },
        ],
    }
]


def template(**changes: Any) -> dict[str, Any]:
    return {
        "id": TEMPLATE_ID,
        "name": "Leaf Switch",
        "template_type": "device",
        "vendor": "Arista",
        "model": "7050",
        "updated_at": "2026-12-01T10:00:00.123456Z",
        "sections": SECTIONS,
        **changes,
    }


def token(role: str = "admin", person: uuid.UUID = ADMIN, seconds: int = 300) -> str:
    return jwt.encode(
        {
            "sub": str(person),
            "role": role,
            "username": "ada" if person == ADMIN else "grace",
            "exp": datetime.now(UTC) + timedelta(seconds=seconds),
        },
        config_module.settings.secret_key,
        algorithm=config_module.settings.algorithm,
    )


def headers(role: str = "admin", person: uuid.UUID = ADMIN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token(role, person)}"}


def device(name: str, **values: Any) -> dict[str, Any]:
    return {"name": name, "values": values}


@dataclass
class Model:
    """The provider: one answer for every call, the tool's input or a whole response."""

    answer: Any = field(
        default_factory=lambda: {
            "devices": [device("leaf-01", ip="10.0.0.1"), device("leaf-02", ip="10.0.0.2")],
            "explanation": "Two leaves.",
        }
    )
    stop_reason: str = "tool_use"
    during: Callable[[], Any] | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def call(self, **kwargs: Any) -> ProviderResponse:
        self.calls.append(kwargs)
        if self.during is not None:
            await self.during()
        if isinstance(self.answer, Exception):
            raise self.answer
        if isinstance(self.answer, ProviderResponse):
            return self.answer
        block = ToolUseBlock(id="t1", name="draft_devices", input=self.answer)
        return ProviderResponse(
            content=[block],
            stop_reason=self.stop_reason,
            usage=Usage(input_tokens=700, output_tokens=300),
            raw_model="scripted",
        )

    def sent(self) -> str:
        """Everything the model was ever sent, as one text."""
        return "\n".join(
            call["system"]
            + json.dumps([tool.input_schema for tool in call["tools"]])
            + "\n".join(block.text for message in call["messages"] for block in message.content)
            for call in self.calls
        )


def _uploaded(request: httpx.Request) -> list[dict[str, Any]]:
    head = b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n"
    [part] = BytesParser(policy=HTTP).parsebytes(head + request.content).iter_parts()
    return json.loads(part.get_content())


@dataclass
class Import:
    dry_run: bool
    create_only: str | None
    items: list[dict[str, Any]]
    headers: httpx.Headers


@dataclass
class Inventory:
    """Devices by name, and the answers of `create_only` imports by INV-BULK-31."""

    template: Any = field(default_factory=template)
    devices: dict[str, dict[str, Any]] = field(default_factory=dict)
    imports: list[Import] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)
    # Awaited before the template is answered.
    before_template: Callable[[], Any] | None = None
    # A function in the place of an answer: it gets the import and the honest answer.
    on_rehearsal: Callable[[Import, httpx.Response], Any] | None = None
    on_import: Callable[[Import, httpx.Response], Any] | None = None
    on_search: Callable[[httpx.Request, httpx.Response], Any] | None = None

    @property
    def writes(self) -> list[Import]:
        return [sent for sent in self.imports if not sent.dry_run]

    def store(self, name: str, person: uuid.UUID | None = ADMIN, at: datetime | None = None):
        self.devices[name] = {
            "id": str(uuid.uuid4()),
            "name": name,
            "created_by": str(person) if person else None,
            "created_at": (at or datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
        }

    async def _get_template(self, request: httpx.Request) -> Any:
        self.requests.append(request)
        if self.before_template:
            await self.before_template()
        if isinstance(self.template, (httpx.Response, Exception)):
            return self._end(self.template)
        return httpx.Response(200, json=self.template)

    @staticmethod
    def _end(end: Any) -> httpx.Response:
        if isinstance(end, Exception):
            raise end
        return end

    async def _import(self, request: httpx.Request) -> Any:
        self.requests.append(request)
        params = request.url.params
        sent = Import(
            params["dry_run"] == "true",
            params.get("create_only"),
            _uploaded(request),
            request.headers,
        )
        self.imports.append(sent)
        person = jwt.decode(
            request.headers["authorization"].split()[1], options={"verify_signature": False}
        )["sub"]
        taken, rows = set(self.devices), []
        for index, item in enumerate(sent.items):
            row = {"row": index, "identity": item["name"] or None, "action": "create"}
            reason = self._refusal(item, taken)
            if reason:
                row |= {"action": "reject", "reason": reason}
            else:
                taken.add(item["name"])
                if not sent.dry_run:
                    self.store(item["name"], uuid.UUID(person))
            rows.append(row)
        honest = httpx.Response(200, json={"dry_run": sent.dry_run, "rows": rows})
        change = self.on_rehearsal if sent.dry_run else self.on_import
        end = change(sent, honest) if change else honest
        return self._end(await end if hasattr(end, "__await__") else end)

    @staticmethod
    def _refusal(item: dict[str, Any], taken: set[str]) -> str | None:
        if not item["name"]:
            return "missing required field: name"
        if item["name"] in taken:
            return f"Device with name '{item['name']}' already exists"
        for key in ("ip", "password"):
            if not item["field_data"].get(key):
                return f"Required field missing: {key}"
        return None

    def _search(self, request: httpx.Request) -> Any:
        self.requests.append(request)
        term = request.url.params["search"].strip().lower()
        skip, limit = int(request.url.params["skip"]), int(request.url.params["limit"])
        found = [d for d in reversed(self.devices.values()) if term in d["name"].lower()]
        honest = httpx.Response(200, json={"items": found[skip : skip + limit]})
        return self._end(self.on_search(request, honest) if self.on_search else honest)

    def mount(self, router: respx.MockRouter) -> None:
        router.get(url__startswith=f"{INVENTORY}/templates/").mock(side_effect=self._get_template)
        router.post(f"{INVENTORY}/devices/import").mock(side_effect=self._import)
        router.get(f"{INVENTORY}/devices").mock(side_effect=self._search)


@dataclass
class World:
    model: Model
    inventory: Inventory
    client: AsyncClient

    async def draft(self, text: str = "leaf-01 10.0.0.1\nleaf-02 10.0.0.2", **kwargs: Any):
        body = {"template_id": TEMPLATE_ID, "topology_type": "PHYSICAL", "text": text}
        return await self.client.post("/admin/plans", json=body, headers=kwargs or headers())

    async def plan(self, text: str = "leaf-01 10.0.0.1\nleaf-02 10.0.0.2") -> dict[str, Any]:
        resp = await self.draft(text)
        assert resp.status_code == 201, resp.text
        return resp.json()

    async def confirm(self, plan: dict[str, Any], sent_headers: dict | None = None, **body: Any):
        body = {"fingerprint": plan["fingerprint"], "passwords": {"password": TYPED}, **body}
        return await self.client.post(
            f"/admin/plans/{plan['id']}/confirm", json=body, headers=sent_headers or headers()
        )

    async def get(self, plan: dict[str, Any], person: uuid.UUID = ADMIN):
        return await self.client.get(f"/admin/plans/{plan['id']}", headers=headers(person=person))


def make_world(monkeypatch, router: respx.MockRouter) -> World:
    monkeypatch.setattr(config_module.settings, "ai_api_key", "not-a-key")
    monkeypatch.setattr(config_module.settings, "ai_admin_assistant_enabled", True)
    model, inventory = Model(), Inventory()
    inventory.mount(router)
    app.dependency_overrides[get_ai_client] = lambda: AIClient(provider=model, max_tokens=4096)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return World(model, inventory, client)


def outcomes(plan: dict[str, Any]) -> list[tuple[str, str | None]]:
    return [(row["result"], row["reason"]) for row in plan["rows"]]
