"""A protected-port clearance for a test that drives one wiring port action itself.

`_apply_one_port_action`, `_apply_one_vlan_action`, and `_run_driver_with_retry` start
no driver child for a port action without a clearance that admits it (ADR 0019,
BB-PROT-3, BB-PROT-4). A test that calls one of them directly, to pin something other
than protection, asks for the clearance the decision gives an unprotected port.
"""

from app.services.protected_ports import PortClearance, ProtectedPorts, clear_port_operation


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
