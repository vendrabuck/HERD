"""`POST /commit` driven through the real app with every other service faked, one answer
per step, for the commit's test files (issues #2220, #2223, #2224).

`STEPS` names each call a commit makes. `commit(answers)` replaces the answer of the steps
it names, keeps the good answer of every other step, and returns the commit's own answer
with the steps that were called, in order.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import jwt
import respx
from app import config as config_module
from app.main import app
from httpx import ASGITransport, AsyncClient

TOPOLOGY_ID = "11111111-1111-1111-1111-111111111111"
RESERVATION_ID = "22222222-2222-2222-2222-222222222222"
RUN_ID = "33333333-3333-3333-3333-333333333333"
DEVICE_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
DEVICE_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

_CABLING = config_module.settings.cabling_service_url.rstrip("/")
_RESERVATIONS = config_module.settings.reservations_service_url.rstrip("/")
_EXECUTION = config_module.settings.execution_service_url.rstrip("/")
_INVENTORY = config_module.settings.inventory_service_url.rstrip("/")

# Each step: its method, its URL, and the answer of a commit that goes well.
STEPS: dict[str, tuple[str, str, int, Any]] = {
    "devices": (
        "POST",
        f"{_INVENTORY}/devices/batch",
        200,
        {"items": [{"id": DEVICE_A}, {"id": DEVICE_B}]},
    ),
    "ports": (
        "GET",
        f"{_INVENTORY}/devices/{DEVICE_A}/ports",
        200,
        [{"id": "00000000-0000-4000-8000-000000000001", "name": "eth1"}],
    ),
    "create": ("POST", f"{_CABLING}/topologies", 201, {"id": TOPOLOGY_ID}),
    "save": ("PUT", f"{_CABLING}/topologies/{TOPOLOGY_ID}", 200, {}),
    "validate": (
        "POST",
        f"{_CABLING}/topologies/{TOPOLOGY_ID}/validate",
        200,
        {"valid": True, "invalid_edges": []},
    ),
    "book": ("POST", f"{_RESERVATIONS}/", 201, {"id": RESERVATION_ID}),
    "push": ("POST", f"{_EXECUTION}/execute", 200, {"id": RUN_ID, "status": "SUCCESS"}),
    "rollback": ("DELETE", f"{_CABLING}/topologies/{TOPOLOGY_ID}", 204, None),
}


def headers() -> dict[str, str]:
    token = jwt.encode(
        {
            "sub": "8c67a6b0-000a-4000-8000-000000000001",
            "username": "tester",
            "role": "user",
            "type": "access",
            "exp": int(datetime(2099, 1, 1, tzinfo=timezone.utc).timestamp()),
        },
        config_module.settings.secret_key,
        algorithm=config_module.settings.algorithm,
    )
    return {"Authorization": f"Bearer {token}"}


def commit_body(**overrides: Any) -> dict[str, Any]:
    """Two devices and a line between them, the first device with a configuration that is
    pushed, and an element the first device attaches to: every step is reached."""
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
    return {
        "topology_name": "AI proposal test",
        "purpose": "HA pair demo",
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(hours=4)).isoformat(),
        "devices": [
            {
                "role": "fw-a",
                "device_id": DEVICE_A,
                "config": {"vlan": 10},
                "connection_type": "Management",
            },
            {"role": "fw-b", "device_id": DEVICE_B},
        ],
        "elements": [{"role": "seg", "element_type": "vlan_segment", "label": "Seg"}],
        "edges": [
            {"source_role": "fw-a", "target_role": "fw-b", "layer": "L2"},
            {"source_role": "fw-a", "target_role": "seg", "layer": "L2"},
        ],
        "apply_configs": True,
        **overrides,
    }


def answer(status: int, body: Any) -> httpx.Response:
    """A response of `body`: bytes as they are, None as no body, anything else as JSON."""
    if body is None:
        return httpx.Response(status)
    if isinstance(body, bytes):
        return httpx.Response(status, content=body)
    return httpx.Response(status, json=body)


async def commit(
    answers: Mapping[str, tuple[int, Any] | Exception | Callable[[], tuple[int, Any]]]
    | None = None,
    body: dict[str, Any] | None = None,
    sent: dict[str, httpx.Request] | None = None,
    real_server: str | None = None,
) -> tuple[httpx.Response, list[str]]:
    """(the commit's answer, the steps called in order). A call to no step fails. A step
    given an exception raises it in place of an answer, and one given a function answers
    what the function returns, or raises, when the step is called. `sent` is filled with the
    request of each step called; a request to `real_server` goes out unfaked."""
    called: list[str] = []

    def _faked(step: str, given: Any):
        def _answer(request: httpx.Request) -> httpx.Response:
            called.append(step)
            if sent is not None:
                sent[step] = request
            if isinstance(given, Exception):
                raise given
            return answer(*(given() if callable(given) else given))

        return _answer

    with respx.mock(assert_all_called=False) as mock:
        for step, (method, url, status, good) in STEPS.items():
            given = (answers or {}).get(step, (status, good))
            mock.request(method, url).mock(side_effect=_faked(step, given))
        if real_server is not None:
            mock.route(url__startswith=real_server).pass_through()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/commit", json=body or commit_body(), headers=headers())
    return resp, called


def foreign_id() -> str:
    """An id that names nothing of the commit."""
    return str(uuid.uuid4())
