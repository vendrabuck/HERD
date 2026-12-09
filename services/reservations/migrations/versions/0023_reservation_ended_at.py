"""Add reservations.ended_at, the instant a reservation entered its terminal status.

Issue #1938: release and cancel changed only the status, so a reservation released an
hour into a week-long booking counted the whole week in the utilization report, and
nothing recorded when it really ended (`updated_at` moves on later writes, there is no
status history, and the outbox prunes its rows after seven days). From this revision
`_claim_status_transition` writes `ended_at` in the same UPDATE as every transition
into COMPLETED, CANCELLED, or FAILED.

Rows already terminal get the best value that can be shown true:
`purpose_classify_requested_at`, which is stamped with the clock in the same
transaction as a terminal transition (only if it was null), or later by the admin
backfill for terminal rows that had none. It is never earlier than the real end. It
is the real end for a row whose transition already stamped when the row ended: the
release, the cancel, the failed provision result, and the sweep's auto-complete and
dynamic timeout failure since 2026-09-04 (commit 8461ddf3), the sweep's elapsed-window
failure since that transition was added on 2026-09-30 (#898), and the create path's
inventory-flip failure only since 2026-10-07 (#996). On any other ended row a stamp
can only come from the backfill and is later than the real end. The report counts a
reservation to the earlier of `end_time` and `ended_at`, so a filled row can only move
toward its real hours, never below them. A terminal row with no stamp, and every live
row, stays NULL. A reservation released or cancelled early before 2026-09-04 therefore
has no recorded real end and counts its whole booked window, or up to the backfill's
stamp where the backfill ran before that window ended.

A nullable column with no default, then one UPDATE of the terminal rows that hold a
stamp. The UPDATE compares the status as text, never as an enum literal: `alembic
upgrade head` runs every pending revision in one transaction, and on a chain run from
before 0006 the labels `FAILED` and `PENDING_PROVISION` are added by 0006 in that same
transaction, where Postgres refuses a literal of a label added in it ("unsafe use of
new value"). No index (the report selects on the booked window and reads this column per
loaded row). The UPDATE fills only rows whose `ended_at` is NULL, so running the
upgrade body again changes nothing. The downgrade drops the column and every value
in it.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-09 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None


def _table() -> str:
    return f"{_schema}.reservations" if _schema else "reservations"


def upgrade() -> None:
    op.add_column(
        "reservations",
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        schema=_schema,
    )
    op.execute(
        f"UPDATE {_table()} SET ended_at = purpose_classify_requested_at"
        " WHERE CAST(status AS TEXT) IN ('COMPLETED', 'CANCELLED', 'FAILED')"
        " AND ended_at IS NULL"
        " AND purpose_classify_requested_at IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_column("reservations", "ended_at", schema=_schema)
