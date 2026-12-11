"""Create inventory's transactional outbox table (issue #1945).

Inventory becomes an outbox producer: a committed config version (a create or a
restore) stages one `device.activity` event row in the version row's transaction, and
the relay (`app.main`) publishes it to the `HERD_INVENTORY` stream for reservations'
activity consumer.

Adds:
- outbox.id (UUID pk), subject, payload (JSONB on Postgres, JSON elsewhere),
  created_at, published_at (nullable), attempts.
- the published_at index, named as the model's `index=True` names it
  (`ix_<schema>_outbox_published_at`, `ix_inventory_outbox_published_at` under
  compose), which serves the relay's "published_at IS NULL" claim and the prune's
  "published_at < cutoff" scan.

Column shape matches herd_common.outbox.OutboxMixin, so a schema this chain builds and
one `create_all` builds from the model are the same (the migration parity suite). A new
table: no existing row is read or rewritten. The downgrade drops the table with any
event still unpublished in it.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-11 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

_json_type = sa.JSON().with_variant(JSONB(), "postgresql")
# The name `index=True` gives the column's index on the model: ix_<schema>_<table>_<column>.
_index = f"ix_{_schema}_outbox_published_at" if _schema else "ix_outbox_published_at"


def upgrade() -> None:
    op.create_table(
        "outbox",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("payload", _json_type, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        schema=_schema,
    )
    op.create_index(_index, "outbox", ["published_at"], schema=_schema)


def downgrade() -> None:
    op.drop_index(_index, table_name="outbox", schema=_schema)
    op.drop_table("outbox", schema=_schema)
