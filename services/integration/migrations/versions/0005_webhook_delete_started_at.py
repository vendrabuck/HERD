"""A webhook subscription records that its delete began (issue #1771).

The delete route removes the signing key from the secrets service and then the row.
When the key's removal is not confirmed (the answer was lost, or the process stopped
between the two writes), the key may be gone while the row stays. This revision adds
the nullable `delete_started_at`, which the route commits before it asks for the
key's removal; a row with it set is left out of every event whose targets are loaded
after the mark commits and cannot be resumed, so no later event is delivered to it
without its key (a fan-out that loaded it earlier finishes), and deleting it again
finishes the delete.

The upgrade adds the column, null on every existing row, and changes no row. The
downgrade pauses every row whose delete had begun (`is_active` false), so the older
release, which does not read the column, does not deliver to a row whose key may be
gone, and then drops the column.

A downgrade followed by an upgrade does not restore the mark: the dropped column takes
it away, so such a row comes back paused with `delete_started_at` null, and a resume
of it is allowed although its key may be gone. Delete such a row rather than resume
it. The downgrade keeps the row's `signing_key_id` on purpose: clearing it would make
the upgraded release refuse the resume, but its delete would then skip the key and
leave it in the secrets service if it still exists.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-06 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

# Frozen here: a migration never imports application code.
_TABLE = "webhook_subscriptions"
_COLUMN = "delete_started_at"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.DateTime(timezone=True), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    subscriptions = sa.Table(
        _TABLE,
        sa.MetaData(),
        sa.Column("is_active", sa.Boolean()),
        sa.Column(_COLUMN, sa.DateTime(timezone=True)),
        schema=_schema,
    )
    op.execute(
        sa.update(subscriptions)
        .where(subscriptions.c[_COLUMN].is_not(None))
        .values(is_active=False)
    )
    op.drop_column(_TABLE, _COLUMN, schema=_schema)
