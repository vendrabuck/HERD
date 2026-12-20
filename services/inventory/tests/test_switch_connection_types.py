"""The shared switch set matches inventory's own connection types (issue #2141).

`herd_common.connection_types` names the connection types that are switches for a
service that reads `connection_type` from inventory's internal batch answer
(reservations' cable peer names, RES-VIEW-9). The set is defined from inventory's
`ConnectionType`, so this test classifies EVERY member by hand: a new member fails here
until it is placed on one side, and the shared set cannot drift from the enum.
"""

import pytest
from app.models.driver_package import VALID_CONNECTION_TYPES, ConnectionType
from herd_common.connection_types import SWITCH_CONNECTION_TYPES, connection_type_is_switch

IS_SWITCH = {
    ConnectionType.MANAGEMENT: False,
    ConnectionType.L1_SWITCH: True,
    ConnectionType.L2_SWITCH: True,
    ConnectionType.L3_SWITCH: True,
    ConnectionType.HYPERVISOR: False,
}


def test_every_connection_type_is_classified():
    assert set(IS_SWITCH) == set(ConnectionType)


@pytest.mark.parametrize("connection_type", list(ConnectionType))
def test_each_connection_type_is_a_switch_exactly_when_classified_so(connection_type):
    assert connection_type_is_switch(connection_type.value) is IS_SWITCH[connection_type]


def test_the_shared_set_is_exactly_the_switch_members():
    assert SWITCH_CONNECTION_TYPES == {ct.value for ct, switch in IS_SWITCH.items() if switch}
    assert SWITCH_CONNECTION_TYPES <= VALID_CONNECTION_TYPES


@pytest.mark.parametrize("value", [None, "", "layer 2 switch", "Switch", 2, ["Layer 2 Switch"]])
def test_anything_else_is_not_a_switch(value):
    assert connection_type_is_switch(value) is False
