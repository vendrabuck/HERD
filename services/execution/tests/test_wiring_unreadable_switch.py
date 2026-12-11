"""A switch that cannot be driven as read records its rows with no attempt counted.

WIRE-DRIVER-9 and WIRE-ORDER-11: every wiring apply judges its switch read through
`wiring_switch_read_failure`, and a switch not found, a switch whose field_data
inventory withheld, or a switch whose template is not found records every row of
that switch FAILED in its own direction, with the pinned reason and with no attempt
counted, before any driver is loaded or any run is written. These tests enumerate
the three read failures over every layer and direction: L1 build and release, L2 add
and remove, an L2 add whose VLAN must first be defined on the switch, and L3
provision, deprovision, and an intent-delta reconcile.
"""

from contextlib import ExitStack

import pytest
from app.models.execution_run import ExecutionRun
from app.models.vlan_assignment import VlanAssignment
from app.services.nats_consumer import (
    WIRING_UNRESOLVABLE_REASON,
    _apply_l2_memberships,
    _apply_l3_adjacency,
    _apply_wiring_pairs,
    wiring_field_data_withheld_reason,
    wiring_template_missing_reason,
)
from sqlalchemy import select

from tests._upstream_stub import StubUpstreamReader, always
from tests.test_wiring_driver_load_classification import (  # noqa: F401 (autouse fixture)
    DEVICES,
    RES_ID,
    ROUTES,
    SW_L1,
    SW_L2,
    SW_L3,
    SW_L3_B,
    TEMPLATE_DATA,
    TestSessionLocal,
    _db_session_factory,
    _device_fetch,
    _l1_rows,
    _l2_rows,
    _l3_rows,
    _patches,
    _recorder,
    _seed_l1_active,
    _seed_l2,
    _seed_l3_active,
    setup_db,
)

LABELS = {"l1": "switch", "l2": "L2 switch", "l3": "L3 switch"}
NEW_ROUTE = {"destination": "10.9.0.0/24", "next_hop": "192.168.1.9", "interface": "eth1"}


def _reason(kind, layer, switch_id):
    if kind == "not-found":
        return f"{WIRING_UNRESOLVABLE_REASON}: {LABELS[layer]} {switch_id} not found"
    if kind == "withheld":
        return wiring_field_data_withheld_reason(layer, switch_id)
    return wiring_template_missing_reason(layer, switch_id)


def _unreadable(kind, switch_ids):
    """A reader for which each of `switch_ids` fails its read the `kind` way and
    every other device reads as usual."""

    async def devices(device_id):
        device_id = str(device_id)
        if device_id in switch_ids:
            if kind == "not-found":
                return None
            if kind == "withheld":
                return {**DEVICES[device_id], "field_data_withheld": True}
        return await _device_fetch(device_id)

    templates = always(None) if kind == "template-missing" else always(TEMPLATE_DATA)
    return StubUpstreamReader(devices=devices, templates=templates, fork_intents=always([]))


def _drive_patches():
    """The load-classification patches with a load that would succeed, and the
    record of driver calls."""
    execute_fn, calls = _recorder()
    patches, _ = _patches(execute_fn)
    return patches, calls


async def _runs():
    async with TestSessionLocal() as s:
        return (await s.execute(select(ExecutionRun))).scalars().all()


KINDS = pytest.mark.parametrize("kind", ["not-found", "withheld", "template-missing"])


def _assert_unattempted(rows, expected_by_key, reason):
    assert {k: (r.status, r.intended) for k, r in rows.items()} == expected_by_key
    for row in rows.values():
        assert (row.last_error, row.attempts) == (reason, 0)


@KINDS
async def test_l1_rows_of_an_unreadable_switch_record_no_attempt(kind):
    await _seed_l1_active("0/0/3", "0/0/4")
    patches, calls = _drive_patches()
    reader = _unreadable(kind, {SW_L1})
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _apply_wiring_pairs(
            RES_ID,
            {SW_L1: [("0/0/3", "0/0/4", None)]},
            {SW_L1: [("0/0/1", "0/0/2", None)]},
            [],
            reader,
            _db_session_factory(),
        )
    assert calls == []
    assert await _runs() == []
    _assert_unattempted(
        await _l1_rows(),
        {("0/0/1", "0/0/2"): ("FAILED", "ACTIVE"), ("0/0/3", "0/0/4"): ("FAILED", "RELEASED")},
        _reason(kind, "l1", SW_L1),
    )


def _l2_item(va_id, port):
    return {"switch_device_id": SW_L2, "port": port, "vlan_assignment_id": va_id, "vlan_id": 100}


@KINDS
@pytest.mark.parametrize("defined", [True, False], ids=["vlan-defined", "vlan-to-define"])
async def test_l2_rows_of_an_unreadable_switch_record_no_attempt(kind, defined):
    """With the VLAN not yet defined on the switch, the add goes through the VLAN
    definition op first; its read failure parks the add under the same reason,
    with no attempt counted and no delete driven."""
    va = await _seed_l2(defined=defined)
    patches, calls = _drive_patches()
    reader = _unreadable(kind, {SW_L2})
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _apply_l2_memberships(
            RES_ID,
            [_l2_item(va, "0/0/9")],
            [_l2_item(va, "0/0/1")],
            reader,
            _db_session_factory(),
        )
    assert calls == []
    assert await _runs() == []
    _assert_unattempted(
        await _l2_rows(),
        {"0/0/1": ("FAILED", "ACTIVE"), "0/0/9": ("FAILED", "RELEASED")},
        _reason(kind, "l2", SW_L2),
    )
    # A switch whose read failed is never recorded as having the VLAN defined.
    async with TestSessionLocal() as s:
        allocation = await s.get(VlanAssignment, va)
    assert [str(d) for d in allocation.defined_switch_ids or []] == ([SW_L2] if defined else [])


@KINDS
async def test_l3_rows_of_an_unreadable_switch_record_no_attempt(kind):
    await _seed_l3_active(SW_L3_B)
    patches, calls = _drive_patches()
    reader = _unreadable(kind, {SW_L3, SW_L3_B})
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _apply_l3_adjacency(
            RES_ID,
            [{"device_id": SW_L3_B, "routes": ROUTES}],
            [{"device_id": SW_L3, "routes": ROUTES}],
            reader,
            _db_session_factory(),
        )
    assert calls == []
    assert await _runs() == []
    rows = await _l3_rows()
    assert {k: (r.status, r.intended) for k, r in rows.items()} == {
        SW_L3: ("FAILED", "ACTIVE"),
        SW_L3_B: ("FAILED", "RELEASED"),
    }
    for switch_id, row in rows.items():
        assert (row.last_error, row.attempts) == (_reason(kind, "l3", switch_id), 0)


@KINDS
async def test_an_l3_reconcile_on_an_unreadable_switch_keeps_its_pin_and_counts_no_attempt(kind):
    await _seed_l3_active(SW_L3)
    patches, calls = _drive_patches()
    reader = _unreadable(kind, {SW_L3})
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _apply_l3_adjacency(
            RES_ID,
            [],
            [],
            reader,
            _db_session_factory(),
            reconciles=[
                {
                    "device_id": SW_L3,
                    "remove_routes": ROUTES,
                    "add_routes": [NEW_ROUTE],
                    "intent": [NEW_ROUTE],
                    "previous_routes": ROUTES,
                }
            ],
        )
    assert calls == []
    [row] = (await _l3_rows()).values()
    assert (row.status, row.intended, row.routes) == ("FAILED", "ACTIVE", ROUTES)
    assert (row.last_error, row.attempts) == (_reason(kind, "l3", SW_L3), 0)
