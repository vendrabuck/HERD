"""The world the device plan tests run in: the real app and its real `AIClient`, a model
that answers what a test says, and an inventory that keeps devices and templates by the
imports' rules.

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
from app.models.device_plan import DevicePlan
from app.routes.device_plan_tables import ai_client_maker
from app.services import device_plan_store
from app.services.ai_client import AIClient, get_ai_client
from app.services.llm_provider import ProviderResponse, ToolUseBlock, Usage
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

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


def _stored_row(number: int, name: str, refused: str | None = None, marks: tuple = ()):
    return {
        "number": number,
        "name": name,
        "values": {"ip": f"10.0.0.{number}"},
        "waits_for": ["password"],
        "marks": {"name": list(marks), "values": {}, "from_template": ["port"], "missing": []},
        "refused": refused,
    }


def _stored_field(key: str, label: str, kind: str, required: bool, default: Any = None):
    return {
        "key": key,
        "label": label,
        "type": kind,
        "required": required,
        "options": None,
        "default": default,
        "has_default": default is not None,
    }


# What a plan from a text held, and its fingerprint, both taken from the service as it was
# before a plan could come from a table (issue #2608). Never compute the second one here.
FROM_A_TEXT = {
    "template_id": TEMPLATE_ID,
    "template_name": "Leaf Switch",
    "template_updated_at": "2026-12-01T10:00:00.123456Z",
    "topology_type": "PHYSICAL",
    "fields": [
        _stored_field("ip", "IP Address", "string", True),
        _stored_field("port", "SSH Port", "number", False, 22),
        _stored_field("password", "Password", "password", True),
    ],
    "rows": [
        _stored_row(1, "leaf-01"),
        _stored_row(2, "leaf-02", "Device with name 'leaf-02' already exists"),
        _stored_row(3, "leaf-\u00e9", None, ("not_in_text",)),
    ],
    "masked_lines": [2],
    "from_plan_id": None,
}
FROM_A_TEXT_FINGERPRINT = "86e4d54642300bbd1d8c1ebf804745a0f03b346dafb0e4118c3951e161bb8678"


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


# Inventory's reasons for a row whose template is not the one the import names (INV-BULK-34).
CHANGED_SINCE = (
    "the row names template '{name}', and the template that was read for it was changed since; "
    "plan the row again on the template as it is now"
)
GONE_SINCE = (
    "the row names template '{name}', and the template that was read for it does not exist any "
    "more; plan the row again on another template"
)
ONE_TEMPLATE = {"template": 1, "devices": 0, "groups": 0}
DRIVER_ID = "d21e0000-0000-4000-8000-000000000001"


def driver(**changes: Any) -> dict[str, Any]:
    return {"id": DRIVER_ID, "name": "eos-ssh", "connection_type": "L2", **changes}


def given_field(key: str, kind: str = "string", **parts: Any) -> dict[str, Any]:
    """A field of a template as a person sends it, answered as its kind suggests."""
    answer = {} if kind == "boolean" else {"secret": kind == "password"}
    return {"key": key, "label": f"The {key}", "type": kind, **answer, **parts}


def given_template(**changes: Any) -> dict[str, Any]:
    """The body of `POST /admin/plans/template`: one field of each kind."""
    return {
        "name": "Arista 7280",
        "driver_id": DRIVER_ID,
        "vendor": "Arista",
        "model": "7280SR3",
        "sections": [
            {
                "name": "Login",
                "fields": [
                    given_field("ip", required=True),
                    given_field("port", "number", default=22),
                    given_field("role", "dropdown", options=["leaf", "spine"], default="leaf"),
                    given_field("lab_owned", "boolean", default=True),
                    given_field("password", "password", required=True),
                ],
            }
        ],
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
    # What the first calls get before `answer`, one each.
    first: list[Any] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def call(self, **kwargs: Any) -> ProviderResponse:
        self.calls.append(kwargs)
        if self.during is not None:
            await self.during()
        answer = self.first.pop(0) if self.first else self.answer
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, ProviderResponse):
            return answer
        block = ToolUseBlock(id="t1", name=kwargs["tools"][0].name, input=answer)
        return ProviderResponse(
            content=[block],
            stop_reason=self.stop_reason,
            usage=Usage(input_tokens=700, output_tokens=300),
            raw_model="scripted",
        )

    def sent(self) -> str:
        """Everything the model was ever sent, as one text: the parts as they are, and each
        whole request beside them, so that no part of one is left out here."""
        return "\n".join(
            call["system"]
            + json.dumps([tool.input_schema for tool in call["tools"]])
            + "\n".join(block.text for message in call["messages"] for block in message.content)
            + repr(call)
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
    # The id and the version of the template the file was made from, None when it names none.
    template: tuple[str, str] | None = None


@dataclass
class Inventory:
    """Devices by name, and the answers of `create_only` imports by INV-BULK-31."""

    template: Any = field(default_factory=template)
    devices: dict[str, dict[str, Any]] = field(default_factory=dict)
    imports: list[Import] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)
    # Awaited before the template is answered.
    before_template: Callable[[], Any] | None = None
    # In the place of the answer of any template read by its id.
    template_answer: Any = None
    # Called as each import that writes arrives, before its rows are judged.
    before_import: Callable[[], Any] | None = None
    # A function in the place of an answer: it gets the import and the honest answer.
    on_rehearsal: Callable[[Import, httpx.Response], Any] | None = None
    on_import: Callable[[Import, httpx.Response], Any] | None = None
    on_search: Callable[[httpx.Request, httpx.Response], Any] | None = None
    # The same for the list of one template's devices.
    on_list: Callable[[httpx.Request, httpx.Response], Any] | None = None

    # Of plans that create a template (issue #2622): the drivers by id, the templates by name in
    # the order they were stored, and each request with a body, its path first.
    drivers: dict[str, Any] = field(default_factory=lambda: {DRIVER_ID: driver()})
    templates: dict[str, dict[str, Any]] = field(default_factory=dict)
    template_bodies: list[tuple[str, Any]] = field(default_factory=list)
    on_template_rehearsal: Callable[[Any, httpx.Response], Any] | None = None
    on_template_import: Callable[[Any, httpx.Response], Any] | None = None
    on_templates: Callable[[httpx.Request, httpx.Response], Any] | None = None

    # Of plans that create device groups: the stored groups by name, with the ids of their devices
    # and of their user groups, and the creates and member requests with their paths.
    groups: dict[str, dict[str, Any]] = field(default_factory=dict)
    group_writes: list[tuple[str, Any]] = field(default_factory=list)
    on_group: Callable[[Any, httpx.Response], Any] | None = None
    on_members: Callable[[Any, httpx.Response], Any] | None = None
    on_groups: Callable[[httpx.Request, httpx.Response], Any] | None = None
    on_group_read: Callable[[httpx.Request, httpx.Response], Any] | None = None

    @property
    def template_writes(self) -> list[Any]:
        return [body for path, body in self.template_bodies if path == "/templates/import"]

    @property
    def writes(self) -> list[Import]:
        return [sent for sent in self.imports if not sent.dry_run]

    def store(
        self,
        name: str,
        person: uuid.UUID | None = ADMIN,
        at: datetime | None = None,
        template_id: str = TEMPLATE_ID,
    ):
        self.devices[name] = {
            "id": str(uuid.uuid4()),
            "name": name,
            "template_id": template_id,
            "created_by": str(person) if person else None,
            "created_at": (at or datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
        }

    def store_template(
        self,
        row: dict[str, Any],
        person: uuid.UUID | None = ADMIN,
        at: datetime | None = None,
        **changes: Any,
    ) -> dict[str, Any]:
        """A template as inventory stores the import's `row`, and answers it."""
        by_name = {d["name"]: d["id"] for d in self.drivers.values() if isinstance(d, dict)}
        plain = {key: value for key, value in row.items() if key != "driver_name"}
        stamp = (at or datetime.now(UTC) + timedelta(seconds=1)).isoformat()
        stored = {
            **plain,
            "id": str(uuid.uuid4()),
            "driver_id": by_name.get(row.get("driver_name")),
            "driver_name": row.get("driver_name"),
            "icon": None,
            "poll_interval_seconds": None,
            "created_by": str(person) if person else None,
            "modified_by": None,
            "created_at": stamp,
            "updated_at": stamp,
            **changes,
        }
        self.templates[stored["name"]] = stored
        return stored

    def store_group(
        self,
        name: str,
        person: uuid.UUID | None = ADMIN,
        at: datetime | None = None,
        **changes: Any,
    ) -> dict[str, Any]:
        """A device group as inventory stores it, named letter by letter."""
        self.groups[name] = {
            "id": str(uuid.uuid4()),
            "name": name,
            "description": None,
            "created_by": str(person) if person else None,
            "modified_by": None,
            "created_at": (at or datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
            "devices": [],
            "user_groups": [],
            **changes,
        }
        return self.groups[name]

    @staticmethod
    def _group_answer(group: dict[str, Any]) -> dict[str, Any]:
        counts = {
            "device_count": len(group["devices"]),
            "user_group_count": len(group["user_groups"]),
        }
        return {k: v for k, v in group.items() if k not in ("devices", "user_groups")} | counts

    async def _write_group(self, request: httpx.Request) -> Any:
        """A group's create, and the bulk add, all or nothing (INV-GRP-2, INV-GRP-7)."""
        self.requests.append(request)
        path, body = request.url.path, json.loads(request.content)
        self.group_writes.append((path, body))
        if path == "/device-groups":
            change = self.on_group
            if body["name"] in self.groups:
                taken = f"Device group '{body['name']}' already exists"
                honest = httpx.Response(409, json={"detail": taken})
            else:
                claims = jwt.decode(
                    request.headers["authorization"].split()[1],
                    options={"verify_signature": False},
                )
                made = self.store_group(
                    body["name"], uuid.UUID(claims["sub"]), description=body["description"]
                )
                honest = httpx.Response(201, json=self._group_answer(made))
        else:
            change = self.on_members
            honest = self._add_members(path.split("/")[2], body["device_ids"])
        end = change(body, honest) if change else honest
        return self._end(await end if hasattr(end, "__await__") else end)

    def _add_members(self, group_id: str, ids: list[str]) -> httpx.Response:
        group = next((g for g in self.groups.values() if g["id"] == group_id), None)
        if group is None:
            return httpx.Response(404, json={"detail": "Device group not found"})
        unknown = set(ids) - {d["id"] for d in self.devices.values()}
        if unknown:
            text = "Devices not found: " + ", ".join(sorted(unknown))
            return httpx.Response(422, json={"detail": text})
        new = [i for i in ids if i not in group["devices"]]
        group["devices"] += new
        return httpx.Response(200, json={"added": len(new), "skipped": len(ids) - len(new)})

    def _read_groups(self, request: httpx.Request) -> Any:
        """The list in the order of the names, and one group with its devices."""
        self.requests.append(request)
        if request.url.path == "/device-groups":
            skip, limit = (int(request.url.params[key]) for key in ("skip", "limit"))
            items = [self._group_answer(self.groups[name]) for name in sorted(self.groups)]
            honest = httpx.Response(200, json={"items": items[skip : skip + limit]})
            return self._end(self.on_groups(request, honest) if self.on_groups else honest)
        asked = request.url.path.rsplit("/", 1)[1]
        group = next((g for g in self.groups.values() if g["id"] == asked), None)
        if group is None:
            honest = httpx.Response(404, json={"detail": "Device group not found"})
        else:
            devices = [{"device_id": i, "device_name": None} for i in group["devices"]]
            honest = httpx.Response(200, json=self._group_answer(group) | {"devices": devices})
        return self._end(self.on_group_read(request, honest) if self.on_group_read else honest)

    def members(self, name: str) -> list[str]:
        """The names of a stored group's devices, as they stand in it."""
        by_id = {d["id"]: d["name"] for d in self.devices.values()}
        return [by_id[i] for i in self.groups[name]["devices"]]

    async def _get_driver(self, request: httpx.Request) -> Any:
        self.requests.append(request)
        found = self.drivers.get(request.url.path.rsplit("/", 1)[1])
        if found is None:
            return httpx.Response(404, json={"detail": "Driver not found"})
        return httpx.Response(200, json=found) if isinstance(found, dict) else self._end(found)

    async def _take_templates(self, request: httpx.Request) -> Any:
        """The rehearsal of templates and devices, and the import of templates."""
        self.requests.append(request)
        path, content = request.url.path, _uploaded(request)
        self.template_bodies.append((path, content))
        is_rehearsal = path == "/import/rehearsal"
        rows, planned = [], {}
        for index, row in enumerate(content["templates"] if is_rehearsal else content):
            answer = {"row": index, "identity": row["name"] or None, "action": "create"}
            if row["name"] in self.templates:
                taken = f"Template with name '{row['name']}' already exists"
                answer |= {"action": "reject", "reason": taken}
            elif not is_rehearsal:
                token = request.headers["authorization"].split()[1]
                claims = jwt.decode(token, options={"verify_signature": False})
                self.store_template(row, uuid.UUID(claims["sub"]))
            planned[row["name"]] = row if answer["action"] == "create" else None
            rows.append(answer)
        report = {"dry_run": is_rehearsal, "rows": rows}
        if is_rehearsal:
            devices = self._device_rows(content["devices"], planned)
            report = {"templates": report, "devices": {"dry_run": True, "rows": devices}}
        honest = httpx.Response(200, json=report)
        change = self.on_template_rehearsal if is_rehearsal else self.on_template_import
        end = change(content, honest) if change else honest
        return self._end(await end if hasattr(end, "__await__") else end)

    def _list_templates(self, request: httpx.Request) -> Any:
        self.requests.append(request)
        skip, limit = (int(request.url.params[key]) for key in ("skip", "limit"))
        newest = sorted(
            reversed(self.templates.values()), key=lambda t: t["created_at"], reverse=True
        )
        honest = httpx.Response(200, json={"items": newest[skip : skip + limit]})
        return self._end(self.on_templates(request, honest) if self.on_templates else honest)

    async def _get_template(self, request: httpx.Request) -> Any:
        self.requests.append(request)
        if self.before_template:
            await self.before_template()
        if self.template_answer is not None:
            return self._end(self.template_answer)
        asked = request.url.path.rsplit("/", 1)[1]
        for stored in self.templates.values():
            if stored["id"] == asked:
                return httpx.Response(200, json=stored)
        if asked != TEMPLATE_ID:
            return httpx.Response(404, json={"detail": "Template not found"})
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
            (params["template_id"], params["template_updated_at"])
            if "template_id" in params
            else None,
        )
        self.imports.append(sent)
        if self.before_import and not sent.dry_run:
            self.before_import()
        person = jwt.decode(
            request.headers["authorization"].split()[1], options={"verify_signature": False}
        )["sub"]
        rows = self._device_rows(sent.items, self.templates, sent.template)
        if not sent.dry_run:
            for item, row in zip(sent.items, rows, strict=True):
                if row["action"] == "create":
                    on = self.templates.get(item["template_name"], {"id": TEMPLATE_ID})
                    self.store(item["name"], uuid.UUID(person), template_id=on["id"])
                    self.devices[item["name"]]["field_data"] = item["field_data"]
        honest = httpx.Response(200, json={"dry_run": sent.dry_run, "rows": rows})
        change = self.on_rehearsal if sent.dry_run else self.on_import
        end = change(sent, honest) if change else honest
        return self._end(await end if hasattr(end, "__await__") else end)

    def _device_rows(
        self,
        items: list[dict[str, Any]],
        templates: dict[str, Any],
        read: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Each device judged by its name, then by the template `read` for it where the file
        names one, and then on its template: of `templates`, where None is one refused in the
        same file, or else `SECTIONS`. A refused row leaves its name free."""
        taken, rows = set(self.devices), []
        for index, item in enumerate(items):
            row = {"row": index, "identity": item["name"] or None, "action": "create"}
            on = templates.get(item["template_name"], {"sections": SECTIONS})
            reason = self._refusal(item, taken, on, read and self._not_as_read(read))
            if reason:
                row |= {"action": "reject", "reason": reason}
            else:
                taken.add(item["name"])
            rows.append(row)
        return rows

    def _not_as_read(self, read: tuple[str, str]) -> str | None:
        """Why no row is written for a template that is not as it was read."""
        stored = [*self.templates.values(), self.template]
        found = [t for t in stored if isinstance(t, dict) and t["id"] == read[0]]
        if not found:
            return GONE_SINCE
        return None if found[0]["updated_at"] == read[1] else CHANGED_SINCE

    @staticmethod
    def _refusal(
        item: dict[str, Any], taken: set[str], on: dict[str, Any] | None, not_as_read: str | None
    ) -> str | None:
        if not item["name"]:
            return "missing required field: name"
        if item["name"] in taken:
            return f"Device with name '{item['name']}' already exists"
        if not_as_read is not None:
            return not_as_read.format(name=item["template_name"])
        if on is None:
            return f"its template '{item['template_name']}' was refused in the same file"
        for field_ in (f for section in on["sections"] for f in section["fields"]):
            key, value = field_["key"], item["field_data"].get(field_["key"])
            if field_.get("required") and not value and field_.get("default") is None:
                return f"Required field missing: {key}"
        return None

    def _search(self, request: httpx.Request) -> Any:
        """Newest first, by a text in the name or by the template."""
        self.requests.append(request)
        params = request.url.params
        skip, limit = int(params["skip"]), int(params["limit"])
        term, wanted = params.get("search", "").strip().lower(), params.get("template_id")
        newest = sorted(
            reversed(self.devices.values()), key=lambda d: d["created_at"], reverse=True
        )
        found = [
            d for d in newest if term in d["name"].lower() and wanted in (None, d["template_id"])
        ]
        honest = httpx.Response(200, json={"items": found[skip : skip + limit]})
        change = self.on_list if wanted else self.on_search
        return self._end(change(request, honest) if change else honest)

    def mount(self, router: respx.MockRouter) -> None:
        router.get(url__startswith=f"{INVENTORY}/templates/").mock(side_effect=self._get_template)
        router.post(f"{INVENTORY}/devices/import").mock(side_effect=self._import)
        router.get(f"{INVENTORY}/devices").mock(side_effect=self._search)
        router.get(url__startswith=f"{INVENTORY}/drivers/").mock(side_effect=self._get_driver)
        router.get(f"{INVENTORY}/templates").mock(side_effect=self._list_templates)
        for path in ("/templates/import", "/import/rehearsal"):
            router.post(f"{INVENTORY}{path}").mock(side_effect=self._take_templates)
        groups = f"{INVENTORY}/device-groups"
        router.post(url__startswith=groups).mock(side_effect=self._write_group)
        router.get(url__startswith=groups).mock(side_effect=self._read_groups)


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

    async def plan_template(self, sent_headers: dict | None = None, **changes: Any):
        body = given_template(**changes)
        return await self.client.post(
            "/admin/plans/template", json=body, headers=sent_headers or headers()
        )

    async def template_plan(self, **changes: Any) -> dict[str, Any]:
        resp = await self.plan_template(**changes)
        assert resp.status_code == 201, resp.text
        return resp.json()

    async def confirm_template(
        self, plan: dict[str, Any], sent_headers: dict | None = None, **body: Any
    ):
        """A confirm that names the one template, with nothing typed."""
        body = {"passwords": {}, "writes": ONE_TEMPLATE, **body}
        return await self.confirm(plan, sent_headers, **body)

    async def draft_on(self, plan: dict[str, Any], text: str | None = None, **body: Any):
        """Devices from a text on the template the plan creates."""
        text = text or "leaf-01 10.0.0.1\nleaf-02 10.0.0.2"
        body = {"topology_type": "PHYSICAL", "text": text, **body}
        return await self.client.post(
            f"/admin/plans/{plan['id']}/devices", json=body, headers=headers()
        )

    async def plan_of_both(self, text: str | None = None, **changes: Any) -> dict[str, Any]:
        """A plan that creates a template and, by default, two devices on it."""
        resp = await self.draft_on(await self.template_plan(**changes), text)
        assert resp.status_code == 201, resp.text
        return resp.json()

    async def confirm_all(
        self, plan: dict[str, Any], sent_headers: dict | None = None, **body: Any
    ):
        """A confirm that names all a plan creates, with the one password typed."""
        devices = plan["devices"] - plan["refused"]
        writes = {
            "template": int("new_template" in plan),
            "devices": devices,
            "groups": len(plan.get("new_groups", ())),
        }
        return await self.confirm(plan, sent_headers, **{"writes": writes, **body})

    async def group(
        self, plan: dict[str, Any], *groups: dict[str, Any], sent_headers: dict | None = None
    ):
        """The groups of a plan, by default one of all its devices."""
        body = {"groups": list(groups) or [{"name": "Leaves", "devices": "all"}]}
        return await self.client.post(
            f"/admin/plans/{plan['id']}/groups", json=body, headers=sent_headers or headers()
        )

    async def grouped(self, plan: dict[str, Any], *groups: dict[str, Any]) -> dict[str, Any]:
        resp = await self.group(plan, *groups)
        assert resp.status_code == 201, resp.text
        return resp.json()

    async def again(self, plan: dict[str, Any], person: uuid.UUID = ADMIN):
        return await self.client.post(
            f"/admin/plans/{plan['id']}/again", headers=headers(person=person)
        )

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

    def made() -> AIClient:
        return AIClient(provider=model, max_tokens=4096)

    app.dependency_overrides[get_ai_client] = made
    app.dependency_overrides[ai_client_maker] = lambda: made
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return World(model, inventory, client)


def outcomes(plan: dict[str, Any]) -> list[tuple[str, str | None]]:
    return [(row["result"], row["reason"]) for row in plan["rows"]]


# Past the time a plan's one step may take.
PAST_THE_LIMIT = device_plan_store.IMPORT_TIMEOUT_SECONDS + 5


async def let_time_pass(factory, plan: dict[str, Any], seconds: float = PAST_THE_LIMIT) -> None:
    """Everything the record of the plan's confirm says happened, `seconds` earlier."""
    ago = timedelta(seconds=seconds)
    async with factory() as db:
        query = select(DevicePlan).where(DevicePlan.id == uuid.UUID(plan["id"]))
        stored = (await db.execute(query)).scalar_one()
        stored.confirmed_at -= ago
        if stored.steps:
            stored.steps = {
                name: step
                | {
                    key: (datetime.fromisoformat(step[key]) - ago).isoformat()
                    for key in ("sent_at", "runs_until")
                }
                for name, step in stored.steps.items()
            }
        await db.commit()
