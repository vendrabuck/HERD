"""What connecting a dynamic instance needs in inventory (issue #2653, ADR 0021).

- `hypervisors.switch_device_id`: the device that stands for the hypervisor in the wiring
  (INV-HYP-18). Null for every hypervisor registered before, and no two name the same.
- `device_templates.port_template_id`: the port template a dynamic template gives its
  instances' ports (INV-TPL-36). Null for every template stored before.
- `devices.ports_reported`: whether the device was stored with the ports its recipe
  reported (INV-DYN-14). False for every device stored before, live instances included.
- An index on `ports.device_id`, which the count of an instance's ports, the port list of
  a device, and the cascade of a device delete all look rows up by.

No row is read or written. Adding the columns changes the catalog only; the unique
constraint and the foreign keys check columns that hold nothing but NULL, and the index
is built from the ports there are, with writes to `ports` waiting meanwhile. The
downgrade drops all four, and with them which hypervisor named which device, which
template named which port template, and which instances were stored with their ports; the
devices and the ports themselves stay.

Revision ID: 0031
Revises: 0030
Create Date: 2027-01-02 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "hypervisors",
        sa.Column("switch_device_id", sa.Uuid(as_uuid=True), nullable=True),
        schema=_schema,
    )
    op.create_unique_constraint(
        "hypervisors_switch_device_id_key", "hypervisors", ["switch_device_id"], schema=_schema
    )
    op.create_foreign_key(
        "fk_hypervisors_switch_device_id",
        "hypervisors",
        "devices",
        ["switch_device_id"],
        ["id"],
        source_schema=_schema,
        referent_schema=_schema,
    )
    op.add_column(
        "device_templates",
        sa.Column("port_template_id", sa.Uuid(as_uuid=True), nullable=True),
        schema=_schema,
    )
    op.create_foreign_key(
        "fk_device_templates_port_template_id",
        "device_templates",
        "device_templates",
        ["port_template_id"],
        ["id"],
        source_schema=_schema,
        referent_schema=_schema,
    )
    op.add_column(
        "devices",
        sa.Column("ports_reported", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema=_schema,
    )
    op.create_index("ix_ports_device_id", "ports", ["device_id"], schema=_schema)


def downgrade() -> None:
    op.drop_index("ix_ports_device_id", table_name="ports", schema=_schema)
    op.drop_column("devices", "ports_reported", schema=_schema)
    op.drop_constraint(
        "fk_device_templates_port_template_id",
        "device_templates",
        type_="foreignkey",
        schema=_schema,
    )
    op.drop_column("device_templates", "port_template_id", schema=_schema)
    op.drop_constraint(
        "fk_hypervisors_switch_device_id", "hypervisors", type_="foreignkey", schema=_schema
    )
    op.drop_constraint(
        "hypervisors_switch_device_id_key", "hypervisors", type_="unique", schema=_schema
    )
    op.drop_column("hypervisors", "switch_device_id", schema=_schema)
