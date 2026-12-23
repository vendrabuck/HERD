"""A fake inventory and reservations for the windowed generation reads (issue #1948).

`WindowUpstream` answers, over one httpx.MockTransport, the three calls the windowed
summary and candidate draw make: inventory's `GET /templates` and `GET /devices`, and
reservations' `POST /availability`. Availability is computed from a booking ledger by
reservations' own predicate (a device is held when a booking's half-open window meets
the asked half-open window, RES-CONFLICT-1), so a test that books a device states the
booking and the code under test must ask for exactly the requested window to get the
verdict the test expects. Every request is recorded.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx


def device_id(template: str, index: int) -> str:
    """A stable UUID string per (template, index), so answers name real uuids."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"herd-test/{template}/{index}"))


def template_id(template: str) -> str:
    """The template's UUID string: inventory's ids are UUIDs, and a read refuses any
    other (issue #2032)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"herd-test/{template}"))


@dataclass
class WindowUpstream:
    # template name -> each device's status now, in inventory order
    templates: dict[str, list[str]] = field(default_factory=dict)
    # device id -> list of (start, end) bookings
    bookings: dict[str, list[tuple[datetime, datetime]]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    # Override for POST /availability: a callable (request) -> httpx.Response
    availability_override: Any = None

    def devices(self, template: str) -> list[dict[str, Any]]:
        return [
            {
                "id": device_id(template, i),
                "name": f"{template}-{i}",
                "template_id": template_id(template),
                "template_name": template,
                "topology_type": "PHYSICAL",
                "status": status,
            }
            for i, status in enumerate(self.templates[template])
        ]

    def book(self, dev_id: str, start: datetime, end: datetime) -> None:
        self.bookings.setdefault(dev_id, []).append((start, end))

    def availability_requests(self) -> list[dict[str, Any]]:
        return [
            json.loads(r.content)
            for r in self.requests
            if r.method == "POST" and r.url.path.endswith("/availability")
        ]

    def devices_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/devices")]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "GET" and path.endswith("/templates"):
            items = [
                {"id": template_id(name), "name": name, "vendor": None, "model": None}
                for name in self.templates
            ]
            return httpx.Response(200, json={"items": items, "total": len(items)})
        if request.method == "GET" and path.endswith("/devices"):
            asked = request.url.params["template_id"]
            template = next(name for name in self.templates if template_id(name) == asked)
            limit = int(request.url.params["limit"])
            devices = self.devices(template)
            return httpx.Response(200, json={"items": devices[:limit], "total": len(devices)})
        if request.method == "POST" and path.endswith("/availability"):
            if self.availability_override is not None:
                return self.availability_override(request)
            body = json.loads(request.content)
            start = datetime.fromisoformat(body["start_time"])
            end = datetime.fromisoformat(body["end_time"])
            answer = []
            for dev in body["device_ids"]:
                held = [(s, e) for s, e in self.bookings.get(dev, []) if s < end and start < e]
                answer.append({"device_id": dev, "free": not held})
            return httpx.Response(
                200,
                json={
                    "start_time": body["start_time"],
                    "end_time": body["end_time"],
                    "devices": answer,
                },
            )
        return httpx.Response(404)

    def install(self, monkeypatch, handler=None) -> None:
        """Route every httpx client the inventory client opens (which also carries the
        availability calls) to `handler`, by default this fake's own."""
        transport = httpx.MockTransport(handler or self.handler)
        real_client = httpx.AsyncClient

        class PatchedAsync(real_client):
            def __init__(self, *args, **kwargs):
                kwargs["transport"] = transport
                super().__init__(*args, **kwargs)

        monkeypatch.setattr("app.services.inventory_client.httpx.AsyncClient", PatchedAsync)
