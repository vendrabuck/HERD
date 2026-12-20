"""Which device connection types are switches (issue #2141).

A device's connection type is its template's driver's (inventory's
`driver_packages.connection_type`, INV-DRV-5): `Management` (a DUT), `Layer 1 Switch`,
`Layer 2 Switch`, `Layer 3 Switch`, or `Hypervisor`, and none for a template with no
driver (a patch panel). Inventory's internal batch read answers it per device as
`connection_type`. A service that must judge "is this device a switch" from that field
asks `connection_type_is_switch`, never a string list of its own.

`SWITCH_CONNECTION_TYPES` is exactly inventory's three switch members of
`ConnectionType` (`L1_SWITCH`, `L2_SWITCH`, `L3_SWITCH`);
`services/inventory/tests/test_switch_connection_types.py` classifies every member of
that enum, so a new connection type fails there until it is placed on one side.
"""

from __future__ import annotations

SWITCH_CONNECTION_TYPES: frozenset[str] = frozenset(
    {"Layer 1 Switch", "Layer 2 Switch", "Layer 3 Switch"}
)


def connection_type_is_switch(connection_type: object) -> bool:
    """True only for a connection type in `SWITCH_CONNECTION_TYPES`.

    False for every other known type, for an unknown string, for None (a device whose
    template has no driver), and for anything that is not a string, so a caller that
    cannot read the kind treats the device as not a switch.
    """
    return isinstance(connection_type, str) and connection_type in SWITCH_CONNECTION_TYPES
