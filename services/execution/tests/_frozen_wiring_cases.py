"""The enumerated row and freeze states for the frozen-wiring warning (issue #1501).

Shared by the SQLite suite (test_frozen_wiring_warning.py) and the Postgres-live suite
(test_wiring_retry_due_predicate_live_pg.py), so one table is judged on both databases.

The warning counts a row exactly when its status is not "RELEASED" and its reservation
was frozen at or before the cutoff (`frozen_at` <= now - FROZEN_UNSETTLED_AFTER, or
NULL on a frozen row). The expected answers below are written out per case; the
comprehension's rule is checked against literal totals so it cannot move silently.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.frozen_wiring import FROZEN_UNSETTLED_AFTER

MODEL = {
    "l1": L1ConnectionAssignment,
    "l2": L2PortAssignment,
    "l2_allocation": VlanAssignment,
    "l3": RouteAssignment,
}
SWITCH = {"l1": uuid.uuid4(), "l2": uuid.uuid4(), "l3": uuid.uuid4()}
ROUTE = {"destination": "203.0.113.0/24", "next_hop": "203.0.113.1"}
# Text that must never reach the warning line: a reason a driver could have written,
# port names, and route content.
REASON_TEXT = "driver said: login refused for operator-7 on 198.51.100.77"
PORT_A, PORT_B, L2_PORT = "Ethernet7/1", "Ethernet7/2", "Ethernet9/9"

# A status no code writes (the column has no CHECK constraint): the warning's test is
# "not RELEASED", so a status added later is reported until someone decides otherwise.
UNWRITTEN_STATUS = "PARKED"
# Every status the ledgers hold today, per layer, plus the unwritten one.
LEDGER_STATUSES = ("ACTIVE", "FAILED", "RELEASED", UNWRITTEN_STATUS)
ALLOCATION_STATUSES = ("ACTIVE", "RELEASED", UNWRITTEN_STATUS)
DIRECTIONS = ("ACTIVE", "RELEASED")

# The row-state table: (layer, status, intended, reported). intended is None for the
# VLAN allocation, which has no direction.
ROW_STATE_CASES = [
    *[
        (layer, status, intended, status != "RELEASED")
        for layer in ("l1", "l2", "l3")
        for status in LEDGER_STATUSES
        for intended in DIRECTIONS
    ],
    *[("l2_allocation", status, None, status != "RELEASED") for status in ALLOCATION_STATUSES],
]
assert len(ROW_STATE_CASES) == 3 * 4 * 2 + 3
assert sum(reported for *_, reported in ROW_STATE_CASES) == 3 * 3 * 2 + 2

# The freeze-age table: (case, state row as (frozen, frozen_at offset from the cutoff)
# or None for no state row, reported).
FREEZE_AGE_CASES = [
    ("no_state_row", None, False),
    ("not_frozen", (False, None), False),
    ("not_frozen_with_an_old_stamp", (False, -timedelta(days=1)), False),
    ("frozen_with_no_time", (True, None), True),
    ("frozen_long_ago", (True, -timedelta(days=30)), True),
    ("frozen_exactly_at_the_threshold", (True, timedelta(0)), True),
    ("frozen_one_second_short_of_it", (True, timedelta(seconds=1)), False),
    ("frozen_just_now", (True, FROZEN_UNSETTLED_AFTER), False),
]
assert [reported for *_, reported in FREEZE_AGE_CASES].count(True) == 3


def make_row(layer: str, reservation: uuid.UUID, status: str, intended="ACTIVE", *, n=0, **cols):
    """One row of `layer`; `n` keeps rows of one layer distinct under the ACTIVE-unique
    indexes."""
    common = {"reservation_id": reservation, "status": status}
    if layer == "l2_allocation":
        return VlanAssignment(
            fabric_id=uuid.uuid4(),
            vlan_id=100 + n,
            switch_device_ids=[str(SWITCH["l2"])],
            defined_switch_ids=[str(SWITCH["l2"])],
            created_switch_ids=[str(SWITCH["l2"])],
            **common,
            **cols,
        )
    common.update({"intended": intended, "attempts": 3, "last_error": REASON_TEXT, **cols})
    if layer == "l1":
        return L1ConnectionAssignment(
            switch_device_id=SWITCH["l1"],
            port_a=f"{PORT_A}.{n}",
            port_b=f"{PORT_B}.{n}",
            **common,
        )
    if layer == "l2":
        common.setdefault("vlan_assignment_id", uuid.uuid4())
        return L2PortAssignment(switch_device_id=SWITCH["l2"], port=f"{L2_PORT}.{n}", **common)
    return RouteAssignment(device_id=uuid.uuid4(), routes=[ROUTE], **common)
