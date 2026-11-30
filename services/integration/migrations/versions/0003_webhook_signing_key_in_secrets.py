"""Webhook signing keys leave the integration schema (issue #1106).

Each subscription's HMAC signing key now lives in the secrets service (ADR 0003)
and the row keeps only `signing_key_id`. A migration cannot call another service,
and the keys stored before this revision sit in every backup, replica, and WAL
segment taken before it, so they are not carried over: the upgrade overwrites each
stored key with an empty string (so the live row versions no longer hold it), pauses
every existing subscription (`is_active` false), adds the nullable
`signing_key_id`, and drops the `secret` column. A paused row without a key id never
signs a delivery; an admin deletes it and registers the endpoint again, which issues a
new key held in the secrets service.

The downgrade restores the `secret` column holding a fresh random value per row
(never a key anyone holds, never empty), NOT NULL again on Postgres (SQLite, used
only by the unit test of this file, cannot add the constraint in place), keeps every
row paused, and drops `signing_key_id`; the keys stored in the secrets service are
left there.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-30 00:00:00.000000
"""

import os
import secrets

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

# Frozen here: a migration never imports application code.
_TABLE = "webhook_subscriptions"


def _table(*columns: sa.Column) -> sa.Table:
    return sa.Table(_TABLE, sa.MetaData(), *columns, schema=_schema)


def upgrade() -> None:
    subscriptions = _table(
        sa.Column("id", sa.Uuid(as_uuid=True)),
        sa.Column("secret", sa.String(length=512)),
        sa.Column("is_active", sa.Boolean()),
    )
    op.execute(sa.update(subscriptions).values(secret="", is_active=False))
    op.add_column(
        _TABLE,
        sa.Column("signing_key_id", sa.Uuid(as_uuid=True), nullable=True),
        schema=_schema,
    )
    op.drop_column(_TABLE, "secret", schema=_schema)


def downgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("secret", sa.String(length=512), nullable=True),
        schema=_schema,
    )
    subscriptions = _table(
        sa.Column("id", sa.Uuid(as_uuid=True)),
        sa.Column("secret", sa.String(length=512)),
        sa.Column("is_active", sa.Boolean()),
    )
    bind = op.get_bind()
    ids = [row.id for row in bind.execute(sa.select(subscriptions.c.id))]
    for row_id in ids:
        bind.execute(
            sa.update(subscriptions)
            .where(subscriptions.c.id == row_id)
            .values(secret=secrets.token_urlsafe(32), is_active=False)
        )
    if bind.dialect.name == "postgresql":
        op.alter_column(_TABLE, "secret", nullable=False, schema=_schema)
    op.drop_column(_TABLE, "signing_key_id", schema=_schema)
