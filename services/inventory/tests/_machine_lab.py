"""A small lab for the tests of a dynamic instance's ports and a hypervisor's switch device
(issue #2653): rows through the real routes, by an admin, a user, and the internal token.

`Lab` takes a session factory, so the SQLite suites and the live suites share it. Drivers,
hypervisors, and group memberships are rows of its own: their routes ask the archive store,
the secrets service, and auth.
"""

import uuid
from contextlib import asynccontextmanager

from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device_group import DeviceGroup
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.services.network_card import ensure_network_card_template
from httpx import ASGITransport, AsyncClient

INTERNAL = {"X-Internal-Token": "test-token"}
ADMIN = {"sub": str(uuid.UUID(int=0xA)), "username": "admin", "role": "admin"}
USER = {"sub": str(uuid.UUID(int=0xB)), "username": "user", "role": "user"}
L2 = "Layer 2 Switch"
OTHER_TYPES = ("Management", "Layer 1 Switch", "Layer 3 Switch", "Hypervisor")
SECTIONS = [{"name": "S", "fields": [{"key": "k", "label": "K", "type": "string"}]}]
# What a port template may hold: a default, a required field without one, and a password.
CARD_SECTIONS = [
    {
        "name": "Card",
        "fields": [
            {"key": "speed", "label": "Speed", "type": "number", "default": 10},
            {"key": "mac", "label": "MAC", "type": "string", "required": True},
            {"key": "pin", "label": "PIN", "type": "password", "default": "1234"},
        ],
    }
]


class Lab:
    def __init__(self, client: AsyncClient, sessions, tag: str = ""):
        self.client = client
        self.sessions = sessions
        self.tag = tag
        self.caller = dict(ADMIN)

    def name(self, text: str) -> str:
        return f"{text}{self.tag}"

    async def send(self, method: str, path: str, expect: int | None = None, **kwargs):
        resp = await self.client.request(method, path, **kwargs)
        if expect is not None:
            assert resp.status_code == expect, (method, path, resp.status_code, resp.text)
        return resp

    async def _row(self, row) -> str:
        async with self.sessions() as db:
            db.add(row)
            await db.commit()
            return str(row.id)

    async def driver(self, connection_type: str, name: str | None = None) -> str:
        return await self._row(
            DriverPackage(
                name=self.name(name or f"{connection_type} {uuid.uuid4().hex[:6]}"),
                connection_type=connection_type,
                filename="d.zip",
                storage_key=f"k/{uuid.uuid4()}",
                size_bytes=1,
                sha256="0" * 64,
                uploaded_by="t",
            )
        )

    async def hypervisor(self, name: str = "hv", **fields) -> str:
        return await self._row(
            Hypervisor(
                name=self.name(name),
                endpoint="https://h",
                hypervisor_type="proxmox",
                secret_id=uuid.uuid4(),
                **fields,
            )
        )

    async def template(self, name: str, kind: str, **fields) -> dict:
        body = {"name": self.name(name), "template_type": kind, "sections": SECTIONS, **fields}
        if kind == "device":
            body = {"vendor": "v", "model": "m", **body}
        return (await self.send("POST", "/templates", 201, json=body)).json()

    async def dynamic(self, name: str = "vm", **fields) -> dict:
        refs = {
            "driver_id": await self.driver("Hypervisor"),
            "hypervisor_id": await self.hypervisor(f"hv of {name}"),
        }
        return await self.template(name, "dynamic", **{**refs, **fields})

    async def device(self, name: str, connection_type: str = L2, **fields) -> dict:
        """A hand-registered device on a template and a driver of its own."""
        driver = await self.driver(connection_type)
        template = await self.template(f"t of {name}", "device", driver_id=driver)
        body = {"name": self.name(name), "template_id": template["id"], "topology_type": "PHYSICAL"}
        made = await self.send("POST", "/devices", 201, json={**body, **fields})
        return {**made.json(), "driver_id": driver}

    def machine_body(self, template_id: str, *cards: str, **fields) -> dict:
        body = {
            "template_id": template_id,
            "reservation_id": str(uuid.uuid4()),
            "request_id": str(uuid.uuid4()),
            **fields,
        }
        if cards:
            body["ports"] = [{"name": card} for card in cards]
        return body

    async def machine(self, template_id: str, *cards: str, **fields) -> dict:
        body = self.machine_body(template_id, *cards, **fields)
        return (
            await self.send("POST", "/devices/internal", 201, json=body, headers=INTERNAL)
        ).json()

    async def ports(self, device_id: str) -> list[dict]:
        return (await self.send("GET", f"/devices/{device_id}/ports", 200)).json()

    async def port_names(self, device_id: str) -> list[str]:
        return sorted(port["name"] for port in await self.ports(device_id))


@asynccontextmanager
async def open_lab(sessions, tag: str = ""):
    """A lab on the real app, with "No Pool" and "Network card" stored as at startup."""

    async def db():
        async with sessions() as session:
            yield session

    async with sessions() as session:
        session.add(DeviceGroup(name="No Pool"))
        await session.commit()
    await ensure_network_card_template(sessions)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        lab = Lab(client, sessions, tag)
        app.dependency_overrides[get_db] = db
        app.dependency_overrides[get_current_user_payload] = lambda: lab.caller
        try:
            yield lab
        finally:
            app.dependency_overrides.clear()
