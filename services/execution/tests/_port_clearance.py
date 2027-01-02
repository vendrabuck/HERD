"""A protected-port clearance, and a started step, for a test that drives one wiring port
action itself.

`_apply_one_port_action`, `_apply_one_vlan_action`, and `_run_driver_with_retry` start
no driver child for a port action without a clearance that admits it (ADR 0019,
BB-PROT-3, BB-PROT-4). A test that calls one of them directly, to pin something other
than protection, asks for the clearance the decision gives an unprotected port. Nor does
`_run_driver_with_retry` start one for any change of a switch without the step it belongs to
(WIRE-STEP-1); `under_a_step` is one that no ledger row stands behind.
"""

import uuid

from app.services.protected_ports import PortClearance, ProtectedPorts, clear_port_operation
from app.services.wiring_step import StartedStep


def cleared(action: str, switch_id, *ports: str) -> PortClearance:
    """The clearance `clear_port_operation` gives `action` on `ports` of a switch with no
    protected port."""
    decision = clear_port_operation(
        action,
        switch_id,
        ports,
        protected=ProtectedPorts({str(switch_id): ()}),
        ledger_undo=False,
        fold_names=False,
    )
    assert isinstance(decision, PortClearance), decision
    return decision


def under_a_step(action: str, switch_id, *ports: str) -> StartedStep:
    """A step that covers `action` on `ports` of a switch."""
    return StartedStep(
        uuid.uuid4(), uuid.UUID(str(switch_id)), frozenset({action}), frozenset(ports)
    )
