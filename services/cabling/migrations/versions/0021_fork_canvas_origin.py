"""Add `reservation_fork.draft_from_version` and `fork_versions.canvas_id` (TOPO-ORDER-4).

`draft_from_version` is the newest version whose wiring the person who drew the draft had
seen; a Commit of the draft names it. `canvas_id` says which page's canvas a version was
saved from.

A live fork's draft is given the version it names itself (`draftOfVersion`), else the newest
version it is an exact copy of, which a Commit or a restore stored, else 1. So a draft that
somebody edited with a release from before this one, over a version later than the first,
asks once at its next Commit whether to go on, if that version changed the wiring. An
archived fork takes no Commit and keeps 1. No draft, version, or wiring changes.

Cabling code from before this revision ignores both columns; the first has a default, so it
still makes forks.

Revision ID: 0021
Revises: 0020
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None
_PREFIX = f"{_schema}." if _schema else ""


def upgrade() -> None:
    op.add_column(
        "reservation_fork",
        sa.Column("draft_from_version", sa.Integer(), nullable=False, server_default="1"),
        schema=_schema,
    )
    op.add_column(
        "fork_versions",
        sa.Column("canvas_id", sa.Uuid(as_uuid=True), nullable=True),
        schema=_schema,
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        sa.text(
            f"""
            UPDATE {_PREFIX}reservation_fork AS f
            SET draft_from_version = COALESCE(
                CASE
                    WHEN json_typeof(f.canvas_data) = 'object'
                        AND f.canvas_data ->> 'draftOfVersion' ~ '^[1-9][0-9]{{0,8}}$'
                    THEN (f.canvas_data ->> 'draftOfVersion')::integer
                END,
                (
                    SELECT max(v.version_number)
                    FROM {_PREFIX}fork_versions AS v
                    WHERE v.fork_id = f.id AND v.canvas_data::text = f.canvas_data::text
                ),
                1
            )
            WHERE f.status = 'ACTIVE'
            """
        )
    )


def downgrade() -> None:
    op.drop_column("fork_versions", "canvas_id", schema=_schema)
    op.drop_column("reservation_fork", "draft_from_version", schema=_schema)
