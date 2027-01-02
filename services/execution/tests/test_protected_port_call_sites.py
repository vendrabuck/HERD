"""No driver call site goes around the protected-port decision (ADR 0019, BB-PROT-3, BB-PROT-4).

Two halves. The AST half reads every module under `app/` and pins the paths a port action
can take to a driver child: `driver_sandbox.execute_driver_method` is named only by the
manual path's `_drive_run`, the wiring path's `_run_sandbox`, the package validator's
dry run, and the config-schema read; `_run_sandbox` only by `_run_driver_with_retry` and
the recipe step; `_drive_run` only by `run_driver_action`. The recipe step, the dry run,
and the schema read run only fixed actions, none a port action. Only
`protected_ports` builds a `PortClearance`, a ledger-undo clearance is asked for only by
the wiring applies, port names are compared without case (`fold_names=True`) only by the
manual path's `_assert_ports_unprotected`, and every `_run_driver_with_retry` call whose
action is not a fixed non-port action passes a clearance.

The table half drives the two choke points with each port action: with no clearance, or
one for another action, device, or port set, no driver child starts; with the clearance
the decision gave, it does.

The scan's limits: it matches a reference by its bare name (`name` or `x.name`), so an
alias made with `getattr` or an import under another name is not seen; it judges a
call's action only when the action is a string literal at the call; it sees a clearance
built only by a call named `PortClearance`, so a copy made with `dataclasses.replace` or
`copy` is not seen (the table half catches such a copy made inside
`_run_driver_with_retry`, but neither half catches one made in a caller); and it orders
the manual choke's calls by source position, not by control flow.
"""

import ast
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.services import execution_service, nats_consumer
from app.services.package_validator import _DRY_RUN_STEPS
from app.services.protected_ports import (
    PORT_ACTIONS,
    PortClearance,
    PortRefusal,
    ProtectedPorts,
    clear_port_operation,
)
from fastapi import HTTPException

from tests._port_clearance import under_a_step

APP = Path(__file__).resolve().parent.parent / "app"


def _modules() -> dict[str, ast.Module]:
    return {
        str(path.relative_to(APP)): ast.parse(path.read_text(), filename=str(path))
        for path in sorted(APP.rglob("*.py"))
    }


def _enclosing_functions(tree: ast.Module) -> dict[int, str]:
    """id(node) to the name of the innermost def that holds it ("<module>" at top level)."""
    owner: dict[int, str] = {}

    def walk(node: ast.AST, current: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = current
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                name = child.name
            owner[id(child)] = name
            walk(child, name)

    walk(tree, "<module>")
    return owner


def _references(name: str) -> set[tuple[str, str]]:
    """(module, enclosing function) of every load of `name`, bare or as an attribute."""
    found: set[tuple[str, str]] = set()
    for module, tree in _modules().items():
        owner = _enclosing_functions(tree)
        for node in ast.walk(tree):
            hit = (isinstance(node, ast.Name) and node.id == name) or (
                isinstance(node, ast.Attribute) and node.attr == name
            )
            if hit:
                found.add((module, owner.get(id(node), "<module>")))
    return found


def _calls(name: str) -> list[tuple[str, str, ast.Call]]:
    found = []
    for module, tree in _modules().items():
        owner = _enclosing_functions(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if called == name:
                found.append((module, owner.get(id(node), "<module>"), node))
    return found


def _argument(call: ast.Call, position: int, keyword: str) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == keyword:
            return kw.value
    return call.args[position] if len(call.args) > position else None


def _literal(node: ast.expr | None):
    return node.value if isinstance(node, ast.Constant) else None


# --- the AST half ---------------------------------------------------------------


def test_the_sandbox_is_reached_only_through_the_known_paths():
    assert _references("execute_driver_method") == {
        ("services/execution_service.py", "_drive_run"),
        ("services/nats_consumer.py", "_run_sandbox"),
        ("services/package_validator.py", "_run_dry_run_lifecycle"),
        ("services/driver_sandbox.py", "extract_config_schema"),
    }


def test_run_sandbox_is_called_only_by_the_wiring_choke_and_the_recipe_step():
    assert _references("_run_sandbox") == {
        ("services/nats_consumer.py", "_run_driver_with_retry"),
        ("services/nats_consumer.py", "_run_recipe_step"),
    }


def test_drive_run_is_reached_only_from_run_driver_action():
    assert _references("_drive_run") == {
        ("services/execution_service.py", "run_driver_action"),
    }


def _call_positions(fn: ast.AST, name: str) -> list[tuple[int, int]]:
    """The source position (line, column) of every call of the bare name `name` in `fn`,
    at any depth, in source order."""
    return sorted(
        (node.lineno, node.col_offset)
        for node in ast.walk(fn)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
    )


def _run_driver_action(tree: ast.Module) -> ast.AsyncFunctionDef:
    return next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_driver_action"
    )


def _check_precedes_the_run(fn: ast.AST) -> bool:
    """True when the first `_assert_ports_unprotected` call in `fn` comes, in source
    order, before every `create_execution_run` and every `_drive_run` call in it."""
    checks = _call_positions(fn, "_assert_ports_unprotected")
    later = _call_positions(fn, "create_execution_run") + _call_positions(fn, "_drive_run")
    return bool(checks) and bool(later) and all(checks[0] < position for position in later)


def test_run_driver_action_asks_for_the_decision_before_the_run_row():
    """The manual choke calls `_assert_ports_unprotected` before every
    `create_execution_run` and every `_drive_run` call in its own body, by source
    position (line, then column) at any nesting depth. It compares positions, not
    control flow: a check inside a branch the run does not take is not seen; the table
    half's manual test catches that."""
    tree = _modules()["services/execution_service.py"]
    assert _check_precedes_the_run(_run_driver_action(tree))


@pytest.mark.parametrize(
    "body",
    [
        # The reviewer's broken copy: the run row is written inside a branch, above the
        # check. A breadth-first walk lists the nested call after the check.
        """
async def run_driver_action(db, device_data, action, port_a, port_b, method_kwargs):
    if action:
        await create_execution_run(db)
    await _assert_ports_unprotected(1, action, port_a, port_b, method_kwargs)
    await _drive_run(db)
""",
        # The driver is reached inside a branch above the check.
        """
async def run_driver_action(db, device_data, action, port_a, port_b, method_kwargs):
    await create_execution_run(db)
    if action:
        await _drive_run(db)
    await _assert_ports_unprotected(1, action, port_a, port_b, method_kwargs)
""",
        # No check at all.
        """
async def run_driver_action(db, device_data, action, port_a, port_b, method_kwargs):
    await create_execution_run(db)
    await _drive_run(db)
""",
    ],
    ids=["run-row-nested-above", "drive-nested-above", "no-check"],
)
def test_the_order_check_refuses_a_run_reached_before_the_decision(body):
    assert not _check_precedes_the_run(_run_driver_action(ast.parse(body)))


def test_the_order_check_admits_a_nested_run_after_the_decision():
    body = """
async def run_driver_action(db, device_data, action, port_a, port_b, method_kwargs):
    await _assert_ports_unprotected(1, action, port_a, port_b, method_kwargs)
    if action:
        run = await create_execution_run(db)
        try:
            await _drive_run(db, run)
        finally:
            pass
"""
    assert _check_precedes_the_run(_run_driver_action(ast.parse(body)))


def test_the_paths_that_bypass_both_chokes_run_only_fixed_non_port_actions():
    recipe_actions = set()
    for _module, _fn, call in _calls("_run_recipe_step"):
        action = _literal(_argument(call, 3, "action"))
        assert isinstance(action, str), "a recipe step's action is a literal at the call"
        recipe_actions.add(action)
    assert recipe_actions and not recipe_actions & PORT_ACTIONS
    assert not {action for _label, action in _DRY_RUN_STEPS} & PORT_ACTIONS
    schema_calls = [
        call
        for module, fn, call in _calls("execute_driver_method")
        if fn == "extract_config_schema"
    ]
    assert [_literal(_argument(c, 1, "action")) for c in schema_calls] == ["__config_schema__"]


def test_only_protected_ports_builds_a_clearance():
    assert {m for m, _fn, _call in _calls("PortClearance")} == {"services/protected_ports.py"}


def test_only_the_wiring_applies_ask_for_a_ledger_undo_clearance():
    undo_sites = set()
    for module, fn, call in _calls("clear_port_operation"):
        ledger_undo = _argument(call, 99, "ledger_undo")
        assert isinstance(ledger_undo, ast.Constant), (module, fn)
        if ledger_undo.value is True:
            undo_sites.add((module, fn))
    assert undo_sites == {("services/nats_consumer.py", "_wiring_undo_clearance")}
    assert {(m, fn) for m, fn, _call in _calls("_wiring_undo_clearance")} == {
        ("services/nats_consumer.py", "_apply_wiring_pairs"),
        ("services/nats_consumer.py", "_apply_l2_memberships"),
        ("services/nats_consumer.py", "_undo_lost_join"),
    }


def test_only_the_manual_path_compares_port_names_without_case():
    fold_sites = set()
    for module, fn, call in _calls("clear_port_operation"):
        fold_names = _argument(call, 99, "fold_names")
        assert isinstance(fold_names, ast.Constant), (module, fn)
        if fold_names.value is True:
            fold_sites.add((module, fn))
    assert fold_sites == {("services/execution_service.py", "_assert_ports_unprotected")}


# The functions that drive a port action through the wiring choke, and the two whose
# action is a variable that is never a port action (route methods, VLAN definitions).
PORT_ACTION_DRIVERS = {"_apply_one_port_action", "_drive_vlan_call"}
# The functions that reach the choke through `_drive_vlan_call`, which hands on their clearance.
VLAN_CALLERS = {"_apply_one_vlan_action", "_undo_lost_join"}
VARIABLE_NON_PORT_ACTION = {"_drive_l3_route", "_run_vlan_definition_op"}


def test_every_wiring_driver_call_with_a_port_action_passes_a_clearance():
    """A literal non-port action needs nothing; the two port-action drivers pass a
    clearance, and so does every caller of the one that takes it from its caller; any other
    call site is one of the two whose action is a variable that is never a port action. Were
    one ever given a port action, `_run_driver_with_retry` would refuse it, which the table
    half below proves."""
    seen_drivers = set()
    for module, fn, call in _calls("_run_driver_with_retry"):
        assert module == "services/nats_consumer.py"
        action = _literal(_argument(call, 1, "action"))
        if isinstance(action, str) and action not in PORT_ACTIONS:
            continue
        if fn in PORT_ACTION_DRIVERS:
            seen_drivers.add(fn)
            assert any(kw.arg == "clearance" for kw in call.keywords), fn
        else:
            assert fn in VARIABLE_NON_PORT_ACTION, fn
    assert seen_drivers == PORT_ACTION_DRIVERS
    vlan_calls = _calls("_drive_vlan_call")
    assert {fn for _module, fn, _call in vlan_calls} == VLAN_CALLERS
    for _module, fn, call in vlan_calls:
        assert any(kw.arg == "clearance" for kw in call.keywords), fn
    definition_actions = {
        _literal(_argument(call, 1, "action"))
        for _m, _fn, call in _calls("_run_vlan_definition_op")
    }
    assert definition_actions == {"create_vlan", "delete_vlan"}


# --- the table half ---------------------------------------------------------------

SWITCH = str(uuid.uuid4())
OTHER = str(uuid.uuid4())
KWARGS = {
    "connect_ports": {"port_a": "eth1", "port_b": "eth2"},
    "disconnect_ports": {"port_a": "eth1", "port_b": "eth2"},
    "add_to_vlan": {"port": "eth1", "vlan_id": 10, "tag": "tagged"},
    "remove_from_vlan": {"port": "eth1", "vlan_id": 10},
}
PORTS = {
    action: tuple(sorted({v for k, v in kw.items() if k.startswith("port")}))
    for action, kw in KWARGS.items()
}
NOTHING_PROTECTED = ProtectedPorts({SWITCH: ()})


def _clearance(action, device=SWITCH, ports=None):
    decision = clear_port_operation(
        action,
        device,
        PORTS[action] if ports is None else ports,
        protected=ProtectedPorts({device: ()}),
        ledger_undo=False,
        fold_names=False,
    )
    assert isinstance(decision, PortClearance)
    return decision


def _wrong_clearances(action):
    other_action = {
        "connect_ports": "disconnect_ports",
        "disconnect_ports": "connect_ports",
        "add_to_vlan": "remove_from_vlan",
        "remove_from_vlan": "add_to_vlan",
    }[action]
    return {
        "none": None,
        "another action": _clearance(other_action),
        "another device": _clearance(action, device=OTHER),
        "another port set": _clearance(action, ports=("eth9",)),
    }


@pytest.mark.parametrize("action", sorted(PORT_ACTIONS))
@pytest.mark.parametrize("wrong", ["none", "another action", "another device", "another port set"])
async def test_the_wiring_choke_starts_no_child_without_the_right_clearance(action, wrong):
    sandbox = AsyncMock()
    with (
        patch.object(nats_consumer, "_run_sandbox", sandbox),
        patch.object(nats_consumer, "_prepare_driver_dependencies", AsyncMock()) as prepare,
    ):
        answer = await nats_consumer._run_driver_with_retry(
            "/drv",
            action,
            {},
            set(),
            method_kwargs=KWARGS[action],
            device_id=uuid.UUID(SWITCH),
            clearance=_wrong_clearances(action)[wrong],
            step=under_a_step(action, SWITCH, *PORTS[action]),
        )
    assert answer == (
        False,
        0,
        f"recorded hop unresolvable: {action} not cleared by the protected-port check",
        None,
    )
    sandbox.assert_not_called()
    prepare.assert_not_called()


@pytest.mark.parametrize("action", sorted(PORT_ACTIONS))
async def test_the_wiring_choke_starts_the_child_with_the_clearance_the_decision_gave(action):
    result = {"success": True, "output": {"ok": True}, "error": None, "duration_ms": 1}
    sandbox = AsyncMock(return_value=result)
    with (
        patch.object(nats_consumer, "_run_sandbox", sandbox),
        patch.object(nats_consumer, "_prepare_driver_dependencies", AsyncMock()),
    ):
        answer = await nats_consumer._run_driver_with_retry(
            "/drv",
            action,
            {},
            set(),
            method_kwargs=KWARGS[action],
            device_id=uuid.UUID(SWITCH),
            clearance=_clearance(action),
            step=under_a_step(action, SWITCH, *PORTS[action]),
        )
    assert answer == (True, 1, None, result)
    sandbox.assert_awaited_once()


CHANGES = {
    **KWARGS,
    "create_vlan": {"vlan_id": 10},
    "delete_vlan": {"vlan_id": 10},
    "configure_route": {"destination": "10.0.0.0/24", "next_hop": "10.0.0.1", "interface": "e1"},
    "remove_route": {"destination": "10.0.0.0/24", "next_hop": "10.0.0.1", "interface": "e1"},
}
# Each action's own ports, and a step that is for something else.
WRONG_STEPS = {
    "none": lambda action, ports: None,
    "another action": lambda action, ports: under_a_step("login", SWITCH, *ports),
    "another device": lambda action, ports: under_a_step(action, OTHER, *ports),
    "another port set": lambda action, ports: under_a_step(action, SWITCH, *ports, "eth9"),
}


@pytest.mark.parametrize("action", sorted(CHANGES))
@pytest.mark.parametrize("wrong", [*WRONG_STEPS, "its own"])
async def test_the_wiring_choke_starts_no_child_for_a_change_without_its_step(
    action, wrong, caplog
):
    """WIRE-STEP-1, for every action that changes a switch: nothing is installed or started
    without the step that covers it."""
    ports = PORTS.get(action, ())
    step = WRONG_STEPS.get(wrong, lambda a, p: under_a_step(a, SWITCH, *p))(action, ports)
    result = {"success": True, "output": {}, "error": None, "duration_ms": 1}
    sandbox = AsyncMock(return_value=result)
    with (
        patch.object(nats_consumer, "_run_sandbox", sandbox),
        patch.object(nats_consumer, "_prepare_driver_dependencies", AsyncMock()) as prepare,
    ):
        answer = await nats_consumer._run_driver_with_retry(
            "/drv",
            action,
            {},
            set(),
            method_kwargs=CHANGES[action],
            device_id=uuid.UUID(SWITCH),
            clearance=_clearance(action) if action in PORT_ACTIONS else None,
            step=step,
        )
    if wrong == "its own":
        assert answer == (True, 1, None, result)
        return
    reason = f"recorded hop unresolvable: {action} was not recorded before its call"
    assert answer == (False, 0, reason, None)
    sandbox.assert_not_called()
    prepare.assert_not_called()
    (line,) = [r for r in caplog.records if r.levelname == "ERROR"]
    assert (line.action, line.driver_action) == ("wiring_action_without_a_start", action)


async def test_the_wiring_choke_needs_no_clearance_for_a_non_port_action():
    result = {"success": True, "output": {}, "error": None, "duration_ms": 1}
    sandbox = AsyncMock(return_value=result)
    with (
        patch.object(nats_consumer, "_run_sandbox", sandbox),
        patch.object(nats_consumer, "_prepare_driver_dependencies", AsyncMock()),
    ):
        answer = await nats_consumer._run_driver_with_retry(
            "/drv", "login", {}, set(), device_id=uuid.UUID(SWITCH)
        )
    assert answer[0] is True
    sandbox.assert_awaited_once()


@pytest.mark.parametrize("action", sorted(PORT_ACTIONS))
async def test_the_manual_choke_writes_no_run_and_loads_no_driver_for_a_protected_port(
    action, monkeypatch
):
    from app.services.wiring import upstream

    async def protected(device_ids, client=None):
        return {str(uuid.UUID(str(d))): frozenset({"eth1"}) for d in device_ids}

    monkeypatch.setattr(upstream, "fetch_protected_ports", protected)
    create_run = AsyncMock()
    load = AsyncMock()
    device = {"id": SWITCH, "driver_id": str(uuid.uuid4()), "name": "sw"}
    with (
        patch.object(execution_service, "create_execution_run", create_run),
        patch.object(execution_service, "load_driver", load),
        pytest.raises(HTTPException) as refused,
    ):
        await execution_service.run_driver_action(
            None,
            device,
            {},
            action,
            uuid.uuid4(),
            method_kwargs=KWARGS[action],
            initiator=execution_service.RunInitiator.USER,
        )
    assert refused.value.status_code == 409
    create_run.assert_not_called()
    load.assert_not_called()


def test_a_refusal_is_not_a_clearance():
    decision = clear_port_operation(
        "connect_ports",
        SWITCH,
        ("eth1",),
        protected=ProtectedPorts({SWITCH: ("eth1",)}),
        ledger_undo=False,
        fold_names=False,
    )
    assert isinstance(decision, PortRefusal)
    assert not hasattr(decision, "admits")
