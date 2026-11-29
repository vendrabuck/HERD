"""Stack-free tests of the smoke pass's created objects (issue #1303).

`tests/e2e/smoke_objects.py` creates the objects the parameter routes open
and deletes them under the teardown contract. These tests drive it through
`httpx.MockTransport`, so no request leaves the process: what is created, with
which token and links, that the values fill every placeholder, the delete
order, that a refusal is raised after every other delete ran, that a cabled
device is cleared through the integration helper, that a failed create is
reported once and then skipped, and that the calls run while the caller's
thread holds a running event loop (sync Playwright's case).
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import httpx
import pytest

from tests.e2e import smoke_objects
from tests.e2e.smoke_objects import SmokeObjectError, SmokeObjects, SmokeTeardownError
from tests.e2e.smoke_routes import PLACEHOLDERS

API = "https://smoke.invalid/api"
TOKEN = "header.payload.signature"
PACKAGE = b"driver-package-bytes"

CREATES = [
    ("/api/inventory/drivers", "driver"),
    ("/api/inventory/templates", "template"),
    ("/api/inventory/devices", "device"),
    ("/api/cabling/topologies", "topology"),
    ("/api/auth/groups", "group"),
    ("/api/inventory/device-groups", "device_group"),
]


class FakeStack:
    """Answers the creates with fresh ids and the deletes from a script."""

    def __init__(self, *, create_status: dict[str, int] | None = None):
        self.create_status = create_status or {}
        self.delete_answers: dict[str, list[httpx.Response]] = {}
        self.requests: list[httpx.Request] = []
        self.bodies: dict[str, object] = {}
        self.connections: list[dict] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "POST":
            kind = dict(CREATES)[path]
            status = self.create_status.get(kind, 201)
            if status != 201:
                return httpx.Response(status, json={"detail": f"{kind} refused"})
            content = request.read()
            if kind == "driver":
                self.bodies[kind] = content
                name = next(
                    part.split(b"\r\n\r\n", 1)[1].split(b"\r\n", 1)[0].decode()
                    for part in content.split(b"--")
                    if b'name="name"' in part
                )
            else:
                self.bodies[kind] = json.loads(content)
                name = self.bodies[kind]["name"]
            return httpx.Response(201, json={"id": f"id-{kind}", "name": name})
        if request.method == "GET" and path == "/api/cabling/connections":
            items, self.connections = self.connections, []
            return httpx.Response(200, json={"items": items})
        if request.method == "DELETE":
            answers = self.delete_answers.get(path)
            if answers:
                return answers.pop(0)
            return httpx.Response(204)
        return httpx.Response(500, json={"detail": f"unexpected {request.method} {path}"})

    def calls(self, method: str) -> list[str]:
        return [r.url.path for r in self.requests if r.method == method]


def _form_fields(content: bytes) -> dict[str, str]:
    """The plain (non-file) fields of a multipart/form-data body."""
    fields = {}
    for part in content.split(b"\r\n--"):
        head, _, body = part.partition(b"\r\n\r\n")
        if b"Content-Disposition: form-data;" in head and b"filename=" not in head:
            name = head.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
            fields[name] = body.decode()
    return fields


def _objects(stack: FakeStack) -> SmokeObjects:
    return SmokeObjects(
        API, PACKAGE, transport=httpx.MockTransport(stack.handle), in_use_wait_seconds=0.0
    )


def test_ensure_creates_each_object_once_and_fills_every_placeholder():
    stack = FakeStack()
    objects = _objects(stack)
    values = objects.ensure(TOKEN, "node-1")

    assert stack.calls("POST") == [path for path, _ in CREATES]
    assert {r.headers["authorization"] for r in stack.requests} == {f"Bearer {TOKEN}"}
    assert set(values) == PLACEHOLDERS
    for kind in ("device", "template", "topology", "group", "device_group"):
        assert values[f"{kind}_id"] == f"id-{kind}"
        assert values[f"{kind}_name"] == (f"smoke-1303-{kind.replace('_', '-')}-{objects.suffix}")
    # Each object links the one it depends on, and the driver is the package
    # given, uploaded as a Management driver.
    assert PACKAGE in stack.bodies["driver"]
    assert _form_fields(stack.bodies["driver"]) == {
        "name": f"smoke-1303-driver-{objects.suffix}",
        "connection_type": "Management",
        "description": "smoke pass driver (issue #1303)",
    }
    assert stack.bodies["template"]["driver_id"] == "id-driver"
    assert stack.bodies["template"]["template_type"] == "device"
    assert stack.bodies["device"]["template_id"] == "id-template"

    # A second ask creates nothing.
    assert objects.ensure(TOKEN, "node-2") == values
    assert len(stack.calls("POST")) == len(CREATES)


def test_two_holders_draw_different_suffixes():
    assert _objects(FakeStack()).suffix != _objects(FakeStack()).suffix


def test_teardown_deletes_in_the_contract_order():
    stack = FakeStack()
    objects = _objects(stack)
    objects.ensure(TOKEN, "node-1")
    objects.teardown()
    assert stack.calls("DELETE") == [
        "/api/cabling/topologies/id-topology",
        "/api/inventory/devices/id-device",
        "/api/inventory/templates/id-template",
        "/api/inventory/drivers/id-driver",
        "/api/inventory/device-groups/id-device_group",
        "/api/auth/groups/id-group",
    ]


def test_teardown_with_nothing_created_sends_nothing():
    stack = FakeStack()
    _objects(stack).teardown()
    assert stack.requests == []


def test_an_object_already_gone_is_not_a_refusal():
    stack = FakeStack()
    objects = _objects(stack)
    objects.ensure(TOKEN, "node-1")
    for path in stack.calls("POST"):
        stack.delete_answers[f"{path}/id-{dict(CREATES)[path]}"] = [httpx.Response(404)]
    objects.teardown()
    assert len(stack.calls("DELETE")) == len(CREATES)


def test_a_refused_delete_is_raised_after_every_other_delete_ran():
    stack = FakeStack()
    objects = _objects(stack)
    objects.ensure(TOKEN, "node-1")
    stack.delete_answers["/api/cabling/topologies/id-topology"] = [
        httpx.Response(409, json={"detail": {"error": "topology_in_use"}})
    ]
    stack.delete_answers["/api/inventory/templates/id-template"] = [
        httpx.Response(409, json={"detail": "Template is in use"})
    ]
    with pytest.raises(SmokeTeardownError) as caught:
        objects.teardown()
    assert len(stack.calls("DELETE")) == len(CREATES)
    message = str(caught.value)
    assert message.startswith("smoke objects left behind: topology id-topology: "), message
    assert "topology id-topology could not be deleted during teardown: 409" in message
    assert (
        "; template id-template: DELETE /inventory/templates/id-template answered 409: "
        '{"detail":"Template is in use"}'
    ) in message
    assert "driver" not in message and "group" not in message


def test_a_cabled_device_is_cleared_through_the_checked_helper():
    stack = FakeStack()
    objects = _objects(stack)
    objects.ensure(TOKEN, "node-1")
    stack.delete_answers["/api/inventory/devices/id-device"] = [
        httpx.Response(409, json={"detail": {"error": "device_cabled"}}),
        httpx.Response(204),
    ]
    stack.connections = [{"id": "cable-1"}]
    objects.teardown()
    assert stack.calls("DELETE")[1:4] == [
        "/api/inventory/devices/id-device",
        "/api/cabling/connections/cable-1",
        "/api/inventory/devices/id-device",
    ]


def test_a_device_still_in_use_after_the_wait_is_raised():
    stack = FakeStack()
    objects = _objects(stack)
    objects.ensure(TOKEN, "node-1")
    stack.delete_answers["/api/inventory/devices/id-device"] = [
        httpx.Response(409, json={"detail": {"error": "device_in_use"}})
    ]
    with pytest.raises(SmokeTeardownError) as caught:
        objects.teardown()
    assert "device id-device: device id-device could not be deleted during teardown: 409" in str(
        caught.value
    )


def test_a_failed_create_fails_once_then_skips_and_tears_down_what_it_made():
    stack = FakeStack(create_status={"device": 422})
    objects = _objects(stack)
    with pytest.raises(SmokeObjectError) as caught:
        objects.ensure(TOKEN, "tests/e2e/x.py::first")
    assert str(caught.value) == (
        'POST /inventory/devices answered 422: {"detail":"device refused"}'
    )
    assert objects.values == {}
    with pytest.raises(pytest.skip.Exception) as skipped:
        objects.ensure(TOKEN, "tests/e2e/x.py::second")
    assert str(skipped.value) == (
        "not run: creating the smoke objects failed in tests/e2e/x.py::first, "
        "which reports the failure once for the whole smoke pass"
    )
    assert len(stack.calls("POST")) == 3
    objects.teardown()
    assert stack.calls("DELETE") == [
        "/api/inventory/templates/id-template",
        "/api/inventory/drivers/id-driver",
    ]


async def test_the_calls_run_while_the_callers_thread_has_a_running_loop():
    """Sync Playwright keeps an event loop running on the test's thread; the
    holder's calls must not need that thread's loop (this test is async, so
    pytest-asyncio's loop is running here)."""
    stack = FakeStack()
    objects = _objects(stack)
    assert set(objects.ensure(TOKEN, "node-1")) == PLACEHOLDERS
    objects.teardown()
    assert len(stack.calls("DELETE")) == len(CREATES)


def test_the_module_does_not_import_the_e2e_conftest():
    """The conftest loads the repo-root .env and Selenium at import; this module
    must stay loadable from tests/unit."""
    tree = ast.parse(Path(smoke_objects.__file__).read_text())
    imported = [
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    ] + [
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    ]
    assert not [name for name in imported if "conftest" in name], imported
