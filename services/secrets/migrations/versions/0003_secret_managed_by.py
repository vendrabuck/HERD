"""Record which service manages a secret (issue #1650).

Adds the nullable `managed_by` column to `secrets` and marks every existing webhook
signing key as managed by the integration service: a row whose name starts with
`webhook-signing-key-`, the name the integration service has stored each key under
since issue #1106. Every other row stays unmanaged (NULL).

The prefix is matched with `substr(name, 1, 20) = 'webhook-signing-key-'`, an exact
comparison of the first 20 characters, not `LIKE`, so no character of the prefix is
read as a wildcard and a name that only contains the prefix further in is not marked.
The comparison is case-sensitive on Postgres and on SQLite (used only by the unit
test of this file).

The upgrade adds a column and updates the matching rows; it takes the table's
ACCESS EXCLUSIVE lock (which blocks its reads and writes) for the rest of this
service's upgrade transaction. The downgrade drops the column, and with it the
record of which rows were managed.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-04 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

# Frozen here: a migration never imports application code.
_TABLE = "secrets"
WEBHOOK_KEY_PREFIX = "webhook-signing-key-"
WEBHOOK_KEY_MANAGER = "integration"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("managed_by", sa.String(length=64), nullable=True),
        schema=_schema,
    )
    secrets = sa.Table(
        _TABLE,
        sa.MetaData(),
        sa.Column("name", sa.String(length=255)),
        sa.Column("managed_by", sa.String(length=64)),
        schema=_schema,
    )
    op.execute(
        sa.update(secrets)
        .where(sa.func.substr(secrets.c.name, 1, len(WEBHOOK_KEY_PREFIX)) == WEBHOOK_KEY_PREFIX)
        .values(managed_by=WEBHOOK_KEY_MANAGER)
    )


def downgrade() -> None:
    op.drop_column(_TABLE, "managed_by", schema=_schema)
