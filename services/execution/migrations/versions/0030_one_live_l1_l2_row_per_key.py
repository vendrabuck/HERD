"""Hold each L1 and L2 ledger key to one live row (issue #2029, WIRE-LEDGER-3).

The keys, by the owner's decision on #2029:

- L1 (`l1_connection_assignments`): (reservation_id, switch_device_id, port_a, port_b),
  the ports canonical (sorted);
- L2 (`l2_port_assignments`): (reservation_id, switch_device_id, port,
  vlan_assignment_id). The allocation is part of the key: a port may hold one live row
  per allocation, and only a second live row on the same allocation is refused. Rows
  of one port on two allocations are not duplicates and are left as they are.

Upgrade, in one transaction (env.py runs the whole upgrade in one):

1. On PostgreSQL, `LOCK TABLE l1_connection_assignments, l2_port_assignments IN
   EXCLUSIVE MODE`, held to the commit, the lock migration 0029 takes on the route
   pins and for the same reasons: every write of the two tables and every `SELECT ...
   FOR UPDATE` of them waits for this transaction, so no writer (a replica still on
   the code before this revision, during a rolling deploy) adds a second live row of a
   key between the settle step and the index; plain reads go on. The lock is taken
   before any row is read, and it conflicts with the row-share lock a `FOR UPDATE`
   read holds, so a writer that already holds a row under its row lock is waited for
   here, and the settle step never waits on a row while it holds the tables.
2. The settle step, per table (`settle_table`). Every key whose live rows (status not
   RELEASED) number more than one is found by one `GROUP BY ... HAVING count(*) > 1`,
   then that key's live rows are read `FOR UPDATE` in the key order of the services'
   `KEY_ROW_ORDER`: ACTIVE, then FAILED, then any other status, each oldest first by
   `created_at`, then by the smaller `id`. One row is kept and the others are released
   (`settle_key`). Every row of one key names the same thing on the switch: one
   cross-connect (one canonical pair of one switch) on L1, one port's membership in
   one VLAN number (one allocation) on L2. So the rows differ only in what they say is
   owed, and the rule keeps the row that owes the most, judged by the services' own
   predicates:

   - a pending removal (a row that is not ACTIVE and is intended RELEASED, what the
     release-direction retry channels drive and what `pair_needs_release` and
     `membership_needs_remove` admit) beats everything else: it is the only record that
     the cross-connect or the membership must still come off the switch, so the kept
     row is a pending removal whenever the key holds one. On L2 the pending removals
     are ranked by what their reason says, using the reasons
     `l2_membership_service` writes: first a row that owes a lost join's undo
     (`JOIN_UNDO_PENDING_REMOVAL`, the predicate `_owes_undo`), whose successful
     removal turns it back into a pending join on a live reservation; then a row
     parked for a frozen join (`FROZEN_JOIN_PENDING_REMOVAL`); then any other pending
     removal. Both of the first two are the "landed add" rows whose reason the
     own-number rules read (`_landed_add_pending_removal`), so keeping that reason keeps
     those rules. The kept row's attempts become the largest among the pending
     removals of the key, so no attempt that counted toward the retry cap is lost and
     none is counted twice.
   - otherwise an ACTIVE row is kept unchanged (the old ACTIVE indexes allow at most
     one per key): a pending build beside it (a FAILED row intended ACTIVE) is what
     the ledger's own serial rules settle in favor of the ACTIVE row in both orders,
     a build failure never changing an ACTIVE row (WIRE-LEDGER-7) and a successful
     build flipping a FAILED row ACTIVE (WIRE-LEDGER-2).
   - otherwise (only pending builds, or rows in another status) the first row in the
     key order is kept with the largest attempts of the key.

   The kept row keeps every other column it has, its status, intent, reason, and
   allocation included, except `claimed_until`, which is cleared (like every key-based
   write, the settle step finalizes the row for the retry channels), and, on L1, an
   unset `physical_connection_id`, which takes the first one set among the key's rows
   in the key order. The others become `RELEASED`, intended `RELEASED`, `released_at`
   the transaction's time, `claimed_until` cleared, and `last_error` naming the kept
   row (`FOLDED_REASON`); their attempts, allocation, and creation time are kept as
   the record of what they held. No released row is the only one of its key that
   records an owed removal or an owed undo, and no row of a key that holds one live
   row is read or written. No duplicated key is left unsettled: with the allocation in
   the L2 key, two rows of one key always name the same number, so folding them loses
   nothing the switch depends on.

   One WARNING line per settled key names the table, the reservation, the switch, the
   kept row, and how many rows were released. The work is bounded by the number of
   such keys: none on a deployment that ran one execution replica, since only two
   replicas handling one reservation's wiring at once write a second live row of a
   key. A second run finds no such key and changes nothing.
3. `uq_l1_live_per_res_switch_pair` and `uq_l2_live_per_res_switch_port_vlan`: partial
   unique indexes on those keys `WHERE status <> 'RELEASED'`, the ones the models
   declare, each skipped when it exists already. The ACTIVE-only indexes
   (`uq_l1_active_per_switch_pair`, `uq_l2_active_per_switch_port_vlan`) stay: they
   span reservations, so the new indexes do not imply them.

Downgrade: drops the two indexes this revision built, and nothing else; the ACTIVE-only
indexes were never dropped, so the indexes are as they stood before this revision. The
settle step is not undone and cannot be: a released row cannot be told from a row
released by a removal but for its reason, and the released rows stay released. No row
is deleted by either direction.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-18 00:00:00.000000
"""

import logging
import os

import sqlalchemy as sa
from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

logger = logging.getLogger(__name__)

L1_TABLE = "l1_connection_assignments"
L2_TABLE = "l2_port_assignments"
L1_LIVE_INDEX = "uq_l1_live_per_res_switch_pair"
L2_LIVE_INDEX = "uq_l2_live_per_res_switch_port_vlan"
L1_KEY = ("reservation_id", "switch_device_id", "port_a", "port_b")
L2_KEY = ("reservation_id", "switch_device_id", "port", "vlan_assignment_id")
LIVE_PREDICATE = "status <> 'RELEASED'"

# Frozen here, not imported: a migration states the values it reads and writes.
# `l2_membership_service.JOIN_UNDO_PENDING_REMOVAL` and `FROZEN_JOIN_PENDING_REMOVAL`.
JOIN_UNDO_PENDING_REMOVAL = (
    "VLAN allocation released after the join was driven; pending removal from its number"
)
FROZEN_JOIN_PENDING_REMOVAL = "join landed after wiring freeze; pending removal"
# The reasons ranked first among an L2 key's pending removals, in this order.
L2_REMOVAL_REASON_RANK = (JOIN_UNDO_PENDING_REMOVAL, FROZEN_JOIN_PENDING_REMOVAL)
# The reason a row released by the settle step records.
FOLDED_REASON = "settled by migration 0030: one live row per key; the kept row is {kept}"


def owes_removal(row: dict) -> bool:
    """A pending removal: not ACTIVE and intended RELEASED."""
    return row["status"] != "ACTIVE" and row["intended"] == "RELEASED"


def settle_key(rows: list[dict], removal_reason_rank=()) -> tuple[dict, dict, list]:
    """The settle step for one key: (kept row, the kept row's new values, the ids to
    release). `rows` are the key's live rows as dicts of their columns, in the key
    order (the caller's ORDER BY); `removal_reason_rank` the reasons ranked first among
    the pending removals (L2's), in order. See the module docstring for every rule."""
    removals = [r for r in rows if owes_removal(r)]
    if removals:

        def rank(row: dict) -> int:
            reason = row["last_error"] or ""
            if reason in removal_reason_rank:
                return removal_reason_rank.index(reason)
            return len(removal_reason_rank)

        # min() keeps the first of equal ranks, so the key order decides among them.
        kept = min(removals, key=rank)
        attempts = max(r["attempts"] or 0 for r in removals)
    else:
        active = [r for r in rows if r["status"] == "ACTIVE"]
        kept = active[0] if active else rows[0]
        attempts = kept["attempts"] if active else max(r["attempts"] or 0 for r in rows)
    values: dict = {"attempts": attempts, "claimed_until": None}
    if "physical_connection_id" in kept and kept["physical_connection_id"] is None:
        values["physical_connection_id"] = next(
            (r["physical_connection_id"] for r in rows if r["physical_connection_id"]), None
        )
    return kept, values, [r["id"] for r in rows if r["id"] != kept["id"]]


def _l1_table():
    return sa.table(
        L1_TABLE,
        sa.column("id", sa.Uuid()),
        sa.column("reservation_id", sa.Uuid()),
        sa.column("switch_device_id", sa.Uuid()),
        sa.column("port_a", sa.String()),
        sa.column("port_b", sa.String()),
        sa.column("physical_connection_id", sa.Uuid()),
        sa.column("status", sa.String(20)),
        sa.column("intended", sa.String(20)),
        sa.column("attempts", sa.Integer()),
        sa.column("last_error", sa.Text()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("released_at", sa.DateTime(timezone=True)),
        sa.column("claimed_until", sa.DateTime(timezone=True)),
        schema=_schema,
    )


def _l2_table():
    return sa.table(
        L2_TABLE,
        sa.column("id", sa.Uuid()),
        sa.column("reservation_id", sa.Uuid()),
        sa.column("vlan_assignment_id", sa.Uuid()),
        sa.column("switch_device_id", sa.Uuid()),
        sa.column("port", sa.String()),
        sa.column("status", sa.String(20)),
        sa.column("intended", sa.String(20)),
        sa.column("attempts", sa.Integer()),
        sa.column("last_error", sa.Text()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("released_at", sa.DateTime(timezone=True)),
        sa.column("claimed_until", sa.DateTime(timezone=True)),
        schema=_schema,
    )


def settle_table(bind, table, key: tuple[str, ...], removal_reason_rank=()) -> int:
    """The settle step (module docstring, step 2) on one ledger table on `bind`;
    answers how many keys it settled."""
    live = table.c.status != "RELEASED"
    key_columns = [table.c[name] for name in key]
    keys = bind.execute(
        sa.select(*key_columns)
        .where(live)
        .group_by(*key_columns)
        .having(sa.func.count() > 1)
        .order_by(*key_columns)
    ).all()
    rank = sa.case({"ACTIVE": 0, "FAILED": 1}, value=table.c.status, else_=2)
    for values_of_key in keys:
        rows = [
            dict(r._mapping)
            for r in bind.execute(
                sa.select(table)
                .where(
                    *(column == value for column, value in zip(key_columns, values_of_key)),
                    live,
                )
                .order_by(rank, table.c.created_at.asc(), table.c.id.asc())
                .with_for_update()
            ).all()
        ]
        kept, values, released = settle_key(rows, removal_reason_rank)
        bind.execute(table.update().where(table.c.id == kept["id"]).values(**values))
        bind.execute(
            table.update()
            .where(table.c.id.in_(released))
            .values(
                status="RELEASED",
                intended="RELEASED",
                released_at=sa.func.now(),
                claimed_until=None,
                last_error=FOLDED_REASON.format(kept=kept["id"]),
            )
        )
        logger.warning(
            "%s key settled to one live row: reservation %s, switch %s, kept row %s, "
            "released %d row(s)",
            table.name,
            kept["reservation_id"],
            kept["switch_device_id"],
            kept["id"],
            len(released),
        )
    return len(keys)


def settle_live_rows(bind) -> tuple[int, int]:
    """The settle step on both ledgers; answers (L1 keys settled, L2 keys settled)."""
    return (
        settle_table(bind, _l1_table(), L1_KEY),
        settle_table(bind, _l2_table(), L2_KEY, L2_REMOVAL_REASON_RANK),
    )


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        prefix = f'"{_schema}".' if _schema else ""
        op.execute(f"LOCK TABLE {prefix}{L1_TABLE}, {prefix}{L2_TABLE} IN EXCLUSIVE MODE")
    settle_live_rows(bind)
    for name, table, key in ((L1_LIVE_INDEX, L1_TABLE, L1_KEY), (L2_LIVE_INDEX, L2_TABLE, L2_KEY)):
        op.create_index(
            name,
            table,
            list(key),
            unique=True,
            schema=_schema,
            postgresql_where=sa.text(LIVE_PREDICATE),
            sqlite_where=sa.text(LIVE_PREDICATE),
            if_not_exists=True,
        )


def downgrade() -> None:
    op.drop_index(L2_LIVE_INDEX, table_name=L2_TABLE, schema=_schema, if_exists=True)
    op.drop_index(L1_LIVE_INDEX, table_name=L1_TABLE, schema=_schema, if_exists=True)
