"""Widen the wiring ledgers' port columns to 255 characters (issue #1822).

`l1_connection_assignments.port_a` and `port_b` and `l2_port_assignments.port` were
`varchar(128)`, while the port names written to them come from cabling's connections
and inventory's ports, both `varchar(255)`. A port name of 129 characters or more made
the ledger insert after a successful switch call fail (SQLSTATE 22001), so the wiring
pass stopped and the cross-connect or VLAN membership the driver made had no row for
the teardown to remove. The columns now match `PORT_MAX_LENGTH` (255), the width of
`execution_runs.port_a` and `port_b`.

Upgrade: on PostgreSQL no row is rewritten; the two partial unique indexes over the
port columns (`uq_l1_active_per_switch_pair`, `uq_l2_active_per_switch_port_vlan`) are
rebuilt under the ALTER's ACCESS EXCLUSIVE lock, over their ACTIVE rows only; every
other index is kept. Every stored row keeps its value.

Downgrade: narrows the three columns back to `varchar(128)`. PostgreSQL checks every
stored value against the narrower type, so while any row holds a port name longer than
128 characters once its trailing spaces are dropped, the downgrade fails with SQLSTATE
22001 and, in its transaction, changes nothing; such rows must be removed or renamed by
hand first. No value is cut, except that trailing spaces past 128 characters are
dropped, as PostgreSQL's cast to varchar(n) does.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-07 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

# (table, column) of every ledger port column this revision widens.
LEDGER_PORT_COLUMNS = (
    ("l1_connection_assignments", "port_a"),
    ("l1_connection_assignments", "port_b"),
    ("l2_port_assignments", "port"),
)
OLD_LENGTH = 128
NEW_LENGTH = 255


def upgrade() -> None:
    for table, column in LEDGER_PORT_COLUMNS:
        op.alter_column(
            table,
            column,
            existing_type=sa.String(OLD_LENGTH),
            type_=sa.String(NEW_LENGTH),
            existing_nullable=False,
            schema=_schema,
        )


def downgrade() -> None:
    for table, column in LEDGER_PORT_COLUMNS:
        op.alter_column(
            table,
            column,
            existing_type=sa.String(NEW_LENGTH),
            type_=sa.String(OLD_LENGTH),
            existing_nullable=False,
            schema=_schema,
        )
