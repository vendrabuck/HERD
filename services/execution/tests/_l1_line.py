"""A Layer 1 switch, four devices wired to it, and the driver that answers for it: what a test
needs to send a `wiring_changed` event. No engine and no fixture, so a live-Postgres suite may
import it too."""

import uuid
from unittest.mock import AsyncMock, patch

SWITCH_ID = str(uuid.uuid4())
SWITCH2_ID = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
DUT1 = str(uuid.uuid4())
DUT2 = str(uuid.uuid4())
DUT3 = str(uuid.uuid4())
DUT4 = str(uuid.uuid4())
GONE_ID = str(uuid.uuid4())


def _switch_data(switch_id: str, name: str) -> dict:
    return {
        "id": switch_id,
        "name": name,
        "template_id": "tmpl-1",
        "driver_id": DRIVER_ID,
        "driver_sha256": "sha256abc",
        "driver_filename": "driver.zip",
        "connection_type": "Layer 1 Switch",
        "field_data": {"ip": "10.0.0.1"},
    }


SWITCH_DATA = _switch_data(SWITCH_ID, "L1-Switch")
SWITCH2_DATA = _switch_data(SWITCH2_ID, "L1-Switch-2")
DUT_DATA = {"id": DUT1, "name": "server", "connection_type": "Server", "field_data": {}}
TEMPLATE_DATA = {
    "id": "tmpl-1",
    "name": "L1 Template",
    "sections": [{"name": "Net", "fields": [{"key": "ip", "type": "string"}]}],
}
SUCCESS_RESULT = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 5}


def _wire(device_a, port_a, device_b, port_b, phys=None, edge_key=None):
    return {
        "device_a_id": device_a,
        "port_a": port_a,
        "device_b_id": device_b,
        "port_b": port_b,
        "layer": "L1",
        "physical_connection_id": phys,
        "edge_key": edge_key,
    }


def _device_lookup(**overrides):
    table = {
        SWITCH_ID: SWITCH_DATA,
        SWITCH2_ID: SWITCH2_DATA,
        DUT1: DUT_DATA,
        DUT2: DUT_DATA,
        DUT3: DUT_DATA,
        DUT4: DUT_DATA,
    }
    table.update(overrides)

    async def _fetch(device_id, client=None):
        return table.get(str(device_id))

    return _fetch


def _sandbox_recorder(fail_pairs=None, fail_actions=None):
    """Return (execute_fn, calls). calls records (action, port_a, port_b) in order.

    fail_pairs: set of frozenset({port_a, port_b}) whose port op fails.
    fail_actions: set of actions ("login"/"connect_ports"/...) that fail wholesale.
    """
    fail_pairs = fail_pairs or set()
    fail_actions = fail_actions or set()
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        pa, pb = mk.get("port_a"), mk.get("port_b")
        calls.append((action, pa, pb))
        if action in fail_actions:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        if pa is not None and frozenset({pa, pb}) in fail_pairs:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        return SUCCESS_RESULT

    return execute_fn, calls


def _patches(execute_fn):
    return [
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ]


def _event(fork_version, released, built):
    return {
        "event": "reservation.wiring_changed",
        "reservation_id": RES_ID,
        "fork_version": fork_version,
        "released": released,
        "built": built,
    }
