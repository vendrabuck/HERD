"""A failed L3 switch records exactly the driver calls its failed routes spent.

`attempts` on a route pin accumulates the driver attempts ever spent on it, and the
retry channels cap auto-retries on that total (WIRE-RETRY-3). So a switch whose route
calls fail must add exactly the attempts those calls made: every in-line retry of
every failed route, no more and no fewer, in each direction (provision, deprovision,
and an intent-delta reconcile), for one failed route and for several.
"""

import uuid
from contextlib import ExitStack
from unittest.mock import patch

import pytest
from app.models.route_assignment import RouteAssignment
from app.services.nats_consumer import WIRING_DRIVER_ATTEMPTS, _apply_l3_adjacency

from tests.test_wiring_driver_load_classification import (  # noqa: F401 (autouse fixture)
    RES_ID,
    SW_L3,
    TestSessionLocal,
    _db_session_factory,
    _l3_rows,
    _patches,
    setup_db,
)

OK = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 1}
FAIL = {"success": False, "output": None, "error": "boom", "duration_ms": 1}


def _route(n):
    return {"destination": f"10.{n}.0.0/24", "next_hop": f"192.168.{n}.1", "interface": f"eth{n}"}


def _failing(action, destinations):
    """An execute_fn failing every `action` call on the given destinations; returns
    (execute_fn, calls) with calls recording (action, destination)."""
    calls = []

    def execute_fn(driver_path, act, context, **kwargs):
        dest = (kwargs.get("method_kwargs") or {}).get("destination")
        calls.append((act, dest))
        return FAIL if act == action and dest in destinations else OK

    return execute_fn, calls


async def _seed_pin(routes, *, attempts=0):
    async with TestSessionLocal() as s:
        s.add(
            RouteAssignment(
                reservation_id=uuid.UUID(RES_ID),
                device_id=uuid.UUID(SW_L3),
                routes=routes,
                status="ACTIVE",
                intended="ACTIVE",
                attempts=attempts,
            )
        )
        await s.commit()


async def _apply(execute_fn, **kwargs):
    patches, reader = _patches(execute_fn)
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(patch("app.services.nats_consumer.WIRING_DRIVER_INITIAL_DELAY", 0.0))
        await _apply_l3_adjacency(
            RES_ID, ctx=reader, get_db_session=_db_session_factory(), **kwargs
        )


def _spent(calls, action, destinations):
    return sum(1 for a, d in calls if a == action and d in destinations)


@pytest.mark.parametrize("failing", [1, 2, 3], ids=["one-of-three", "two-of-three", "all"])
async def test_a_failed_provision_records_the_attempts_its_failed_routes_spent(failing):
    routes = [_route(n) for n in range(3)]
    bad = {r["destination"] for r in routes[:failing]}
    execute_fn, calls = _failing("configure_route", bad)
    await _apply(execute_fn, deprovisions=[], provisions=[{"device_id": SW_L3, "routes": routes}])
    [row] = (await _l3_rows()).values()
    assert (row.status, row.intended) == ("FAILED", "ACTIVE")
    assert row.attempts == _spent(calls, "configure_route", bad) == failing * WIRING_DRIVER_ATTEMPTS


@pytest.mark.parametrize("failing", [1, 2], ids=["one-of-two", "both"])
async def test_a_failed_deprovision_adds_the_attempts_its_failed_removals_spent(failing):
    routes = [_route(n) for n in range(2)]
    await _seed_pin(routes, attempts=1)
    bad = {r["destination"] for r in routes[:failing]}
    execute_fn, calls = _failing("remove_route", bad)
    await _apply(execute_fn, deprovisions=[{"device_id": SW_L3, "routes": routes}], provisions=[])
    [row] = (await _l3_rows()).values()
    assert (row.status, row.intended) == ("FAILED", "RELEASED")
    assert row.attempts == 1 + _spent(calls, "remove_route", bad)
    assert row.attempts == 1 + failing * WIRING_DRIVER_ATTEMPTS


@pytest.mark.parametrize("failing", [1, 2], ids=["one-of-two", "both"])
async def test_a_failed_reconcile_adds_the_attempts_its_failed_additions_spent(failing):
    previous = [_route(0)]
    added = [_route(5), _route(6)]
    await _seed_pin(previous)
    bad = {r["destination"] for r in added[:failing]}
    execute_fn, calls = _failing("configure_route", bad)
    await _apply(
        execute_fn,
        deprovisions=[],
        provisions=[],
        reconciles=[
            {
                "device_id": SW_L3,
                "remove_routes": previous,
                "add_routes": added,
                "intent": added,
                "previous_routes": previous,
            }
        ],
    )
    [row] = (await _l3_rows()).values()
    assert (row.status, row.intended) == ("FAILED", "ACTIVE")
    assert row.attempts == _spent(calls, "configure_route", bad) == failing * WIRING_DRIVER_ATTEMPTS


@pytest.mark.parametrize("direction", ["provision", "deprovision", "reconcile"])
async def test_a_failed_login_records_the_login_attempts_and_drives_no_route(direction):
    """A login that fails every in-line attempt parks the switch with the login's
    attempts and its error, in each direction, and no route call is made; a
    reconcile keeps its previous pin."""
    previous = [_route(0)]
    if direction != "provision":
        await _seed_pin(previous)
    calls = []

    def execute_fn(driver_path, act, context, **kwargs):
        calls.append(act)
        return FAIL if act == "login" else OK

    work = {"deprovisions": [], "provisions": []}
    if direction == "provision":
        work["provisions"] = [{"device_id": SW_L3, "routes": previous}]
    elif direction == "deprovision":
        work["deprovisions"] = [{"device_id": SW_L3, "routes": previous}]
    else:
        work["reconciles"] = [
            {
                "device_id": SW_L3,
                "remove_routes": previous,
                "add_routes": [_route(5)],
                "intent": [_route(5)],
                "previous_routes": previous,
            }
        ]
    await _apply(execute_fn, **work)
    assert set(calls) == {"login"}
    [row] = (await _l3_rows()).values()
    expected_intended = "RELEASED" if direction == "deprovision" else "ACTIVE"
    assert (row.status, row.intended, row.routes) == ("FAILED", expected_intended, previous)
    assert row.last_error.startswith("driver login failed: ")
    assert row.attempts == calls.count("login") == WIRING_DRIVER_ATTEMPTS
