"""Make every driver cache entry recorded before this revision load once more (issue #1821).

Before this revision the driver loader recorded a cache entry under the SHA256 its
caller passed, without hashing the downloaded bytes, so an entry could hold a package
other than the one its SHA256 names, and it would be used for as long as the device's
template kept naming that SHA256. The archive is not kept after extraction, so an
existing entry cannot be hashed again in place.

Upgrade: sets `driver_cache.sha256` of every existing row to `unchecked`, which is not
64 lowercase hexadecimal characters. The loader refuses any expected value that is not
one, so no load can match the marker, and each driver's next load is a miss: it
downloads the package, checks its bytes against the SHA256 it was given, and, when
they agree, replaces the row in place and removes the old directory
(`_record_cache_row`). Until then the row and its directory stay as they are; nothing
on disk is touched by the migration. The cost is one extra download per cached driver,
on its first load after the upgrade.

Downgrade: a no-op. The original SHA256 values are not kept and cannot be restored. A
row still holding the marker after a downgrade is, to the previous loader, an entry
for another SHA256: its next load downloads the package again and records it under
the SHA256 the caller passed, as that loader always did.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-07 00:00:00.000000
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

# The recorded SHA256 every pre-existing entry gets: not a SHA256, so never a hit.
UNCHECKED_MARKER = "unchecked"


def _driver_cache():
    return sa.table("driver_cache", sa.column("sha256", sa.String(64)), schema=_schema)


def upgrade() -> None:
    op.execute(_driver_cache().update().values(sha256=UNCHECKED_MARKER))


def downgrade() -> None:
    pass
