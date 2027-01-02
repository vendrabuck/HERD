"""An explicit null in an update body, across every inventory update schema (#1654).

Every update route keeps an omitted field and writes an explicit null. For a
nullable column the null clears the value, unless a rule about the whole record
refuses the result: a device or dynamic template keeps its driver and a dynamic
template its hypervisor (INV-TPL-16, a 422), and no other template holds either, so
a null ``driver_id`` or ``hypervisor_id`` never clears a stored value. For a NOT
NULL column a null can only fail later (at the commit, or as a JSON null the next
read cannot answer), so the schema refuses it by name through
``app.schemas.explicit_null.refuse_explicit_null``.

These tests walk the space instead of listing cases: every field of every update
schema is checked against its column's ``nullable`` flag, and every ``*Update``
class under ``app.schemas`` must be paired with its table here. A new update
schema, a new field, or a column whose nullability changes fails until the
schema's refusal list agrees with the column. Every nullable field must also name
the route test that sends it a null through its update route
(``NULLABLE_FIELD_ROUTE_TESTS``), so a new nullable field fails until one does.
"""

import ast
import importlib
import inspect
import pkgutil
from pathlib import Path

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
        # Accepted and kept in the dump, so the route writes the null, clearing
        # the column; NULLABLE_FIELD_ROUTE_TESTS names the route test of each.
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


# The route test that sends each nullable field a null through its update route and
# reads the answer back: a clear, or for a template's driver and hypervisor the
# INV-TPL-16 refusal (no template can hold either and lose it).
NULLABLE_FIELD_ROUTE_TESTS = {
    "DeviceUpdate.poll_interval_seconds": (
        "test_poll_interval.py",
        "test_update_device_can_clear_poll_interval_to_null",
    ),
    "TemplateUpdate.driver_id": (
        "test_dynamic_templates.py",
        "test_update_device_template_clearing_driver_is_422",
    ),
    "TemplateUpdate.hypervisor_id": (
        "test_dynamic_templates.py",
        "test_update_dynamic_template_clearing_hypervisor_or_driver_is_422",
    ),
    "TemplateUpdate.port_template_id": (
        "test_machine_ports.py",
        "test_an_update_names_another_port_template_and_clears_it",
    ),
    "TemplateUpdate.icon": ("test_templates.py", "test_update_template_icon"),
    "TemplateUpdate.description": (
        "test_templates.py",
        "test_update_template_can_clear_description",
    ),
    "TemplateUpdate.part_number": (
        "test_templates.py",
        "test_update_template_can_clear_part_number",
    ),
    "TemplateUpdate.poll_interval_seconds": (
        "test_poll_interval.py",
        "test_update_template_can_clear_poll_interval_to_null",
    ),
    "HypervisorUpdate.description": (
        "test_hypervisors.py",
        "test_update_hypervisor_can_clear_description",
    ),
    "HypervisorUpdate.device_group_id": (
        "test_dynamic_visibility.py",
        "test_hypervisor_device_group_is_stored_validated_and_cleared",
    ),
    "HypervisorUpdate.switch_device_id": (
        "test_hypervisor_switch.py",
        "test_an_update_names_changes_and_clears_the_switch_device",
    ),
    "DeviceGroupUpdate.description": (
        "test_device_groups.py",
        "test_update_device_group_blank_description_from_the_form_clears_it",
    ),
    "DriverUpdate.description": (
        "test_drivers.py",
        "test_update_driver_explicit_null_description_clears_it",
    ),
}


def _test_names_in(filename: str) -> set[str]:
    path = Path(__file__).parent / filename
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def test_every_nullable_update_field_names_an_existing_route_test():
    nullable_fields = {
        f"{schema.__name__}.{field}"
        for schema, model in UPDATE_SCHEMA_TABLES.items()
        for field in schema.model_fields
        if model.__table__.columns[field].nullable
    }
    assert set(NULLABLE_FIELD_ROUTE_TESTS) == nullable_fields
    missing = [
        (key, filename, name)
        for key, (filename, name) in NULLABLE_FIELD_ROUTE_TESTS.items()
        if name not in _test_names_in(filename)
    ]
    assert missing == []
