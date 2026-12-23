"""The shared device-under-test set matches inventory's own connection types and its
`dut_only` filter (issue #2154).

`herd_common.connection_types` says which connection types are a device under test's, for
the `dut_only` filter here and for a service that reads `connection_type` from inventory's
internal batch answer. This test classifies EVERY member of inventory's `ConnectionType`
by hand: a new member fails here until it is placed on one side.
"""

import uuid

import pytest
from app.database import Base
from app.models.device import Device, TopologyType
from app.models.driver_package import VALID_CONNECTION_TYPES, ConnectionType, DriverPackage
from app.models.template import DeviceTemplate
from app.services.inventory_service import list_devices
from herd_common.connection_types import DUT_CONNECTION_TYPES, connection_type_is_dut
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

IS_DUT = {
    ConnectionType.MANAGEMENT: True,
    ConnectionType.L1_SWITCH: False,
    ConnectionType.L2_SWITCH: False,
    ConnectionType.L3_SWITCH: False,
    ConnectionType.HYPERVISOR: False,
}


def test_every_connection_type_is_classified():
    assert set(IS_DUT) == set(ConnectionType)


@pytest.mark.parametrize("connection_type", list(ConnectionType))
def test_each_connection_type_is_a_dut_exactly_when_classified_so(connection_type):
    assert connection_type_is_dut(connection_type.value) is IS_DUT[connection_type]


def test_the_shared_set_is_exactly_the_dut_members():
    assert DUT_CONNECTION_TYPES == {ct.value for ct, dut in IS_DUT.items() if dut}
    assert DUT_CONNECTION_TYPES <= VALID_CONNECTION_TYPES


@pytest.mark.parametrize("value", [None, "", "management", "Console", 1, True, ["Management"]])
def test_anything_else_is_not_a_dut(value):
    assert connection_type_is_dut(value) is False


async def test_dut_only_keeps_exactly_the_devices_the_shared_judgment_calls_duts():
    """One device of each connection type, one with no driver, and one of a type the enum
    does not hold: the list and `connection_type_is_dut` agree on every one."""
    kinds = [*(ct.value for ct in ConnectionType), None, "A Kind Added Later"]
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        for kind in kinds:
            driver_id = None
            if kind is not None:
                driver_id = uuid.uuid4()
                db.add(
                    DriverPackage(
                        id=driver_id,
                        name=f"driver {kind}",
                        connection_type=kind,
                        filename="d.zip",
                        storage_key=f"{driver_id}/d.zip",
                        size_bytes=1,
                        sha256="0",
                        uploaded_by="admin",
                    )
                )
            template = DeviceTemplate(
                id=uuid.uuid4(),
                vendor="V",
                model="M",
                name=f"template {kind}",
                template_type="device",
                driver_id=driver_id,
                sections=[],
            )
            db.add(template)
            db.add(
                Device(
                    name=str(kind),
                    template_id=template.id,
                    topology_type=TopologyType.PHYSICAL,
                    field_data={},
                )
            )
            await db.flush()
        await db.commit()
        kept, total = await list_devices(db, dut_only=True)
        everything, _ = await list_devices(db)
    await engine.dispose()
    assert {d.name for d in everything} == {str(kind) for kind in kinds}
    assert [d.name for d in kept] == [kind for kind in kinds if connection_type_is_dut(kind)]
    assert total == len(kept) == 1
