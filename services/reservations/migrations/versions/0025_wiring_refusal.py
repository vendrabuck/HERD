"""Add reservations.wiring_refusal and reservations.wiring_refused_at.

When cabling refused an activating reservation's fork create (a port another active
booking holds, a device outside the reservation, or any other 409 or 422), the
reservation stayed ACTIVE with no wiring and only a log line said why. The refusal is
now stored on the row so the owner and admins are told (RES-FORK-21):
`wiring_refusal` holds a fixed reason code and the validated conflicting ports
(`{"reason", "ports", "ports_omitted"}`, never cabling's message and never the other
booking's id), and `wiring_refused_at` when that value last changed. Both are SQL
NULL when there is no refusal, and both are cleared when the reservation's fork is
created.

Two nullable column adds with no default, so every existing row reads NULL in both,
"no refusal", and no row is rewritten; the create_all-vs-migration hazard (issue
#419) does not apply. `wiring_refusal` is `JSON(none_as_null=True)` like
`purpose_suggestion` (migration 0016), so a Python None is stored as SQL NULL. No
index: nothing filters or sorts by either column. The downgrade drops both columns
and with them every stored refusal; a refusal the sweep still sees is stored again on
its next tick after an upgrade.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-16 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def upgrade() -> None:
    op.add_column(
        "reservations",
        sa.Column("wiring_refusal", sa.JSON(none_as_null=True), nullable=True),
        schema=_schema,
    )
    op.add_column(
        "reservations",
        sa.Column("wiring_refused_at", sa.DateTime(timezone=True), nullable=True),
        schema=_schema,
    )


def downgrade() -> None:
    op.drop_column("reservations", "wiring_refused_at", schema=_schema)
    op.drop_column("reservations", "wiring_refusal", schema=_schema)
