"""Apply each live reservation's wiring once after the upgrade (issue #2283).

The rules are WIRE-LEDGER-22 (the ledger step) and WIRE-LAG-5 (the one apply).

Execution applies the whole of a reservation's wiring at each new fork version, and matches
a line to its Layer 1 ledger rows by the ports it joins (WIRE-ORDER-4, WIRE-ORDER-5). A
reservation whose fork does not change sends no event, so this revision makes its current
version due once. It calls no driver and no other service: the wiring lag sweep makes the
apply, at its own pace and under its own locks (WIRE-LAG-1 to WIRE-LAG-4).

A live reservation here is one whose `reservation_wiring_state` row is not frozen, or that
has none. No row of a frozen reservation is written, in any table.

Upgrade, in one transaction:

1. On PostgreSQL, `LOCK TABLE reservation_wiring_state, l1_connection_assignments IN
   EXCLUSIVE MODE`, held to the commit: every write of the two tables waits, and so does a
   record of a build, which reads the wiring state `FOR SHARE`; plain reads go on. The
   wiring state comes first, as in such a record (WIRE-LEDGER-4), and no writer of the
   service takes it after a ledger row. Both are taken before any row is read, so a write
   already begun is counted. An upgrade that also runs migration 0030 has the ledger's lock
   from that step on.
2. The Layer 1 rows of live reservations follow the connects execution recorded
   (`settle_rows`), since WIRE-LEDGER-16 orders two rows on a port by `created_at`. A
   recorded connect is an `execution_runs` row of action `connect_ports`, status `SUCCESS`,
   and initiator `wiring`:
   - a row that is not `RELEASED` takes the time of its reservation's latest recorded
     connect of its pair when that is later than its `created_at`, the time a connect of
     a `FAILED` row records (WIRE-LEDGER-2);
   - a port is in one cross-connect at a time (WIRE-LEDGER-16), so an `ACTIVE` row stays
     `ACTIVE` when no connect of another pair, by any reservation, is recorded on one of
     its ports after the row's time, and is `RELEASED` with `SETTLED_REASON` otherwise.
     When the fork asks for the pair, the apply below connects it.
   The runs of the switches concerned are read in one statement, grouped by pair and
   reservation, so the work grows with the table once and not with the rows times it.
3. `last_applied_fork_version` goes down by one on every row of `reservation_wiring_state`
   that is not frozen and has a version. The sweep finds the version below cabling's and
   applies the fork once; that apply stamps the version again, so there is no second one.
   A row with no version is due already.

A fresh database runs no migration (`create_all_and_stamp`) and has no rows. Two processes
that start at once run this once: the second waits on the schema's startup lock and finds
the head stamped.

Limits: only stored runs are read, so a connect whose run was deleted, and one made by hand
(initiator `user`), counts for neither rule.

Downgrade: a no-op. The times and the settled rows are not restored, and a version not yet
applied is applied by the previous release's sweep. A second upgrade changes no
ledger row that was not written meanwhile, and makes each live reservation due once more.

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-24 00:00:00.000000
"""

import logging
import os
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

logger = logging.getLogger(__name__)

L1_TABLE = "l1_connection_assignments"
STATE_TABLE = "reservation_wiring_state"
# The reason a row released by step 2 records.
SETTLED_REASON = "settled at an upgrade: the ledger follows the recorded connects"

_l1 = sa.table(
    L1_TABLE,
    sa.column("id", sa.Uuid()),
    sa.column("reservation_id", sa.Uuid()),
    sa.column("switch_device_id", sa.Uuid()),
    sa.column("port_a", sa.String()),
    sa.column("port_b", sa.String()),
    sa.column("status", sa.String(20)),
    sa.column("intended", sa.String(20)),
    sa.column("last_error", sa.Text()),
    sa.column("created_at", sa.DateTime(timezone=True)),
    sa.column("released_at", sa.DateTime(timezone=True)),
    sa.column("claimed_until", sa.DateTime(timezone=True)),
    schema=_schema,
)
_state = sa.table(
    STATE_TABLE,
    sa.column("reservation_id", sa.Uuid()),
    sa.column("last_applied_fork_version", sa.Integer()),
    sa.column("frozen", sa.Boolean()),
    schema=_schema,
)
_runs = sa.table(
    "execution_runs",
    sa.column("device_id", sa.Uuid()),
    sa.column("reservation_id", sa.Uuid()),
    sa.column("action", sa.String()),
    sa.column("status", sa.String()),
    sa.column("initiator", sa.String()),
    sa.column("port_a", sa.String()),
    sa.column("port_b", sa.String()),
    sa.column("completed_at", sa.DateTime(timezone=True)),
    sa.column("created_at", sa.DateTime(timezone=True)),
    schema=_schema,
)


def _utc(value: datetime) -> datetime:
    """SQLite answers a time with no zone; every stored time is UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def settle_rows(rows: list[dict], connects: list[tuple]) -> tuple[dict, list]:
    """Step 2 on its own: ({row id: its new time}, [ids to release]).

    `rows` are the live reservations' Layer 1 rows that are not RELEASED, `connects` the
    recorded connects as (switch, reservation, port, port, time), the ports in any order."""
    own: dict[tuple, datetime] = {}
    by_port: dict[tuple, list[tuple[frozenset, datetime]]] = {}
    for switch, reservation, port_a, port_b, at in connects:
        pair, at = frozenset((port_a, port_b)), _utc(at)
        key = (switch, reservation, pair)
        own[key] = max(own.get(key, at), at)
        for port in pair:
            by_port.setdefault((switch, port), []).append((pair, at))
    times, released = {}, []
    for row in rows:
        switch, pair = row["switch_device_id"], frozenset((row["port_a"], row["port_b"]))
        recorded = _utc(row["created_at"])
        at = max(recorded, own.get((switch, row["reservation_id"], pair), recorded))
        if at > recorded:
            times[row["id"]] = at
        if row["status"] == "ACTIVE" and any(
            other != pair and later > at
            for port in pair
            for other, later in by_port.get((switch, port), ())
        ):
            released.append(row["id"])
    return times, released


def _settle_ledger(bind) -> tuple[int, int]:
    frozen = sa.select(_state.c.reservation_id).where(_state.c.frozen.is_(True))
    rows = [
        dict(row._mapping)
        for row in bind.execute(
            sa.select(_l1).where(_l1.c.status != "RELEASED", _l1.c.reservation_id.not_in(frozen))
        )
    ]
    if not rows:
        return 0, 0
    switches = sa.select(_l1.c.switch_device_id).where(_l1.c.status != "RELEASED")
    connects = bind.execute(
        sa.select(
            _runs.c.device_id,
            _runs.c.reservation_id,
            _runs.c.port_a,
            _runs.c.port_b,
            sa.func.max(sa.func.coalesce(_runs.c.completed_at, _runs.c.created_at)),
        )
        .where(
            _runs.c.action == "connect_ports",
            _runs.c.status == "SUCCESS",
            _runs.c.initiator == "wiring",
            _runs.c.port_a.is_not(None),
            _runs.c.port_b.is_not(None),
            _runs.c.device_id.in_(switches),
        )
        .group_by(_runs.c.device_id, _runs.c.reservation_id, _runs.c.port_a, _runs.c.port_b)
    ).all()
    times, released = settle_rows(rows, [tuple(row) for row in connects])
    # One statement sent with every row's values, not one round trip a row.
    this_row = _l1.update().where(_l1.c.id == sa.bindparam("row_id"))
    if times:
        bind.execute(
            this_row.values(created_at=sa.bindparam("at")),
            [{"row_id": row_id, "at": at} for row_id, at in times.items()],
        )
    if released:
        bind.execute(
            this_row.values(
                status="RELEASED",
                intended="RELEASED",
                released_at=sa.func.now(),
                claimed_until=None,
                last_error=SETTLED_REASON,
            ),
            [{"row_id": row_id} for row_id in released],
        )
    return len(times), len(released)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        prefix = f'"{_schema}".' if _schema else ""
        op.execute(f"LOCK TABLE {prefix}{STATE_TABLE}, {prefix}{L1_TABLE} IN EXCLUSIVE MODE")
    times, released = _settle_ledger(bind)
    due = bind.execute(
        _state.update()
        .where(_state.c.frozen.is_(False), _state.c.last_applied_fork_version.is_not(None))
        .values(last_applied_fork_version=_state.c.last_applied_fork_version - 1)
    ).rowcount
    logger.info(
        "The wiring of %d live reservation(s) is due one apply by the wiring lag sweep; "
        "Layer 1 rows given the time of their latest connect: %d, settled: %d",
        due,
        times,
        released,
        extra={"action": "wiring_due_once_after_upgrade", "reservations": due},
    )


def downgrade() -> None:
    pass
