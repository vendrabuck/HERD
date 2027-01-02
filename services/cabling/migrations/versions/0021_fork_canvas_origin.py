"""Add `reservation_fork.draft_from_version` and `fork_versions.canvas_id` (TOPO-ORDER-4).

`draft_from_version` is the newest version whose wiring the person who drew the draft had
seen; a Commit of the draft names it. `canvas_id` says which page's canvas a version was
saved from.

A live fork's draft is given the version it names itself (`draftOfVersion`), else the newest
version it is an exact copy of, which a Commit or a restore stored, else 1. So a draft that
somebody edited with a release from before this one, over a version later than the first,
asks once at its next Commit whether to go on, if that version changed the wiring. An
archived fork takes no Commit and keeps 1. No draft, version, or wiring changes.

The version a draft names is read in Python, not in SQL: a canvas may hold a NUL in a name or
a note, which the `json` type stores, and Postgres's `->>` refuses the whole value then, so one
such draft would stop the upgrade.

Cabling code from before this revision ignores both columns; the first has a default, so it
still makes forks.

Revision ID: 0021
Revises: 0020
"""

import json
import os

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None
_PREFIX = f"{_schema}." if _schema else ""
_BATCH = 100
# The most a version number's Integer column holds.
_MAX_VERSION = 2_147_483_647


def _named_version(text: str) -> int | None:
    """The version a stored draft says it was edited from, or None."""
    try:
        canvas = json.loads(text)
    except (ValueError, RecursionError):
        return None
    named = canvas.get("draftOfVersion") if isinstance(canvas, dict) else None
    return named if type(named) is int and 1 <= named <= _MAX_VERSION else None


def _take_named_versions() -> None:
    bind = op.get_bind()
    naming = (
        bind.execute(
            sa.text(
                f"SELECT id FROM {_PREFIX}reservation_fork WHERE status = 'ACTIVE'"
                " AND strpos(canvas_data::text, 'draftOfVersion') > 0"
            )
        )
        .scalars()
        .all()
    )
    for start in range(0, len(naming), _BATCH):
        drafts = bind.execute(
            sa.text(
                f"SELECT id, canvas_data::text FROM {_PREFIX}reservation_fork WHERE id = ANY(:ids)"
            ),
            {"ids": naming[start : start + _BATCH]},
        ).all()
        named = [{"id": id_, "named": _named_version(text)} for id_, text in drafts]
        named = [row for row in named if row["named"] is not None]
        if named:
            bind.execute(
                sa.text(
                    f"UPDATE {_PREFIX}reservation_fork SET draft_from_version = :named"
                    " WHERE id = :id"
                ),
                named,
            )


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
    _take_named_versions()


def downgrade() -> None:
    op.drop_column("fork_versions", "canvas_id", schema=_schema)
    op.drop_column("reservation_fork", "draft_from_version", schema=_schema)
