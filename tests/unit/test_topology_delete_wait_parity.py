"""Static pin: a booking waits longer for cabling's answer about its topology than a delete may
hold the topology (issue #2669; TOPO-DEL-4, RES-TOPO-10).

The two numbers are in two services. Were the delete's the longer one, a delete whose question
to reservations is slow would refuse, with a 503, a booking whose topology then stays. This
reads the two constants out of the source, and runs none of it. It does not see whether either
constant is used: the unit tests of the two services do.
"""

import ast
from pathlib import Path

SERVICES = Path(__file__).resolve().parents[2] / "services"
DELETE_HOLDS = ("cabling/app/services/reservation_guard.py", "TOPOLOGY_DELETE_CHECK_SECONDS")
BOOKING_WAITS = (
    "reservations/app/services/reservation_service.py",
    "TOPOLOGY_STORED_TIMEOUT_SECONDS",
)


def _constant(path: str, name: str) -> float:
    [value] = [
        ast.literal_eval(node.value)
        for node in ast.parse((SERVICES / path).read_text()).body
        if isinstance(node, ast.Assign) and [ast.unparse(t) for t in node.targets] == [name]
    ]
    return value


def test_a_booking_waits_at_least_twice_as_long_as_a_delete_may_hold_its_topology():
    assert 0 < 2 * _constant(*DELETE_HOLDS) <= _constant(*BOOKING_WAITS)
