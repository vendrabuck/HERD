"""Which device connection types are a device under test's (issue #2154).

A device's connection type is its template's driver's (inventory's
`driver_packages.connection_type`, INV-DRV-5): `Management` (a device under test),
`Layer 1 Switch`, `Layer 2 Switch`, `Layer 3 Switch`, or `Hypervisor` (a dynamic
instance), and none for a template with no driver. Inventory's internal batch read
answers it per device as `connection_type`. This is the ONE definition: inventory's
`dut_only` filter keeps `DUT_CONNECTION_TYPES`, and a service that must judge "is this
device a device under test" from that field asks `connection_type_is_dut`, never a string
of its own.

`services/inventory/tests/test_dut_connection_types.py` classifies every member of
inventory's `ConnectionType`, so a new connection type fails there until it is placed on
one side.
"""

from __future__ import annotations

DUT_CONNECTION_TYPES: frozenset[str] = frozenset({"Management"})


def connection_type_is_dut(connection_type: object) -> bool:
    """True only for a connection type in `DUT_CONNECTION_TYPES`.

    False for every other known type, for an unknown string, for None (a device whose
    template has no driver, or a kind that was not read), and for anything that is not a
    string, so a kind nobody placed never counts as a device under test.
    """
    return isinstance(connection_type, str) and connection_type in DUT_CONNECTION_TYPES
