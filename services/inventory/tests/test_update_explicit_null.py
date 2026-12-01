"""An explicit null in an update body, across every inventory update schema (#1654).

Every update route keeps an omitted field and writes an explicit null. For a
nullable column the null clears the value; for a NOT NULL column it can only fail
later (at the commit, or as a JSON null the next read cannot answer), so the schema
refuses it by name through ``app.schemas.explicit_null.refuse_explicit_null``.

These tests walk the space instead of listing cases: every field of every update
schema is checked against its column's ``nullable`` flag, and every ``*Update``
class under ``app.schemas`` must be paired with its table here. A new update
schema, a new field, or a column whose nullability changes fails until the
schema's refusal list agrees with the column.
"""

import importlib
import inspect
import pkgutil

import app.schemas
import pytest
from app.models.device import Device
from app.models.device_group import DeviceGroup
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.schemas.device import DeviceUpdate
from app.schemas.device_group import DeviceGroupUpdate
from app.schemas.driver_package import DriverUpdate
from app.schemas.hypervisor import HypervisorUpdate
from app.schemas.port import PortUpdate
from app.schemas.template import TemplateUpdate
from pydantic import BaseModel, ValidationError

# Each update schema and the table its route writes.
UPDATE_SCHEMA_TABLES = {
    DeviceUpdate: Device,
    TemplateUpdate: DeviceTemplate,
    PortUpdate: Port,
    HypervisorUpdate: Hypervisor,
    DeviceGroupUpdate: DeviceGroup,
    DriverUpdate: DriverPackage,
}


def _field_cases():
    for schema, model in UPDATE_SCHEMA_TABLES.items():
        columns = model.__table__.columns
        for field in schema.model_fields:
            # A field with no column of the same name fails here with a KeyError:
            # map it explicitly before relying on this test.
            nullable = columns[field].nullable
            yield pytest.param(schema, field, nullable, id=f"{schema.__name__}.{field}")


def _not_null_message(field: str) -> str:
    return f"Value error, {field} cannot be null; omit the field to leave it unchanged"


@pytest.mark.parametrize(("schema", "field", "nullable"), list(_field_cases()))
def test_every_update_field_refuses_null_exactly_when_its_column_is_not_null(
    schema, field, nullable
):
    if nullable:
        # Accepted and kept in the dump, so the route writes the null (clears).
        assert schema(**{field: None}).model_dump(exclude_unset=True) == {field: None}
        return
    with pytest.raises(ValidationError) as exc:
        schema(**{field: None})
    errors = exc.value.errors(include_input=False, include_url=False)
    assert [(e["loc"], e["msg"]) for e in errors] == [((field,), _not_null_message(field))]


@pytest.mark.parametrize("schema", list(UPDATE_SCHEMA_TABLES), ids=lambda s: s.__name__)
def test_an_omitted_field_stays_out_of_the_update(schema):
    assert schema().model_dump(exclude_unset=True) == {}


def _update_schemas_under_app_schemas() -> set[type]:
    found: set[type] = set()
    for module_info in pkgutil.iter_modules(app.schemas.__path__, prefix="app.schemas."):
        module = importlib.import_module(module_info.name)
        for name, obj in inspect.getmembers(module, inspect.isclass):
            if (
                name.endswith("Update")
                and issubclass(obj, BaseModel)
                and obj.__module__ == module.__name__
            ):
                found.add(obj)
    return found


def test_every_update_schema_is_paired_with_its_table():
    assert _update_schemas_under_app_schemas() == set(UPDATE_SCHEMA_TABLES)
