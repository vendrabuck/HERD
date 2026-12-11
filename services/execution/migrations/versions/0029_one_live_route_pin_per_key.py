"""Hold each (reservation, L3 switch) key to one live route pin (issue #2007, WIRE-LEDGER-3).

Upgrade, in one transaction (env.py runs the whole upgrade in one):

1. On PostgreSQL, `LOCK TABLE route_assignments IN EXCLUSIVE MODE`, held to the
   commit: every write of the table and every `SELECT ... FOR UPDATE` of it waits for
   this transaction, so no writer (a replica still on the code before this revision,
   during a rolling deploy) adds a second live pin between the settle step and the
   index; plain reads go on until step 3. The lock is taken before any row is read, and
   it conflicts with the row-share lock a `FOR UPDATE` read holds, so a writer that
   already holds a pin under its row lock is waited for here, and the settle step never
   waits on a row while it holds the table. (`SHARE ROW EXCLUSIVE`, which does not
   conflict with a `FOR UPDATE` read, let such a writer and the settle step wait on each
   other until PostgreSQL ended the migration as the deadlock victim.)
2. The settle step. Every key whose rows that are not RELEASED number more than one is
   read (one `GROUP BY ... HAVING count(*) > 1` over those rows), then each such key's
   live rows `FOR UPDATE` in the key order of `route_service.KEY_PIN_ORDER`: ACTIVE,
   then FAILED, then any other status, each oldest first by `created_at`, then by the
   smaller `id`. The first is kept and the others are released (`settle_key`):

   - routes: the kept pin records the union of the routes of every live pin of the
     key, pins taken in the key order, each pin's routes in their stored order, a route
     kept at its first occurrence and a later route with the same identity dropped
     (`route_identity_key`, the identity `route_service.union_routes` compares:
     destination canonicalized, interface, next hop, virtual router). That covers the
     residue of issue #1001: a FAILED pin's routes are everything its failed pass may
     have left on the switch, so the union is everything any pin of the key may have
     installed; removing a route that is absent is idempotent by driver contract, and a
     build configures a route that is present again. An entry that is not an object is
     kept, compared by its JSON text.
   - direction: a fold never turns a pin that owes work into one that looks settled.
     When any live pin of the key is a pending removal (not ACTIVE, intended RELEASED),
     the kept pin is `FAILED` intended `RELEASED`, with the largest attempts of the
     pending removals and the reason of the first of them in the key order. Otherwise,
     when any is a pending build (not ACTIVE, intended ACTIVE), the kept pin is `FAILED`
     intended `ACTIVE` with the largest attempts and the first reason of the pending
     builds, so an ACTIVE pin beside a failed build is rebuilt (the build retry, or the
     next save, which removes the stored routes its route set drops first,
     WIRE-L3-19); on a reservation whose wiring is frozen it is instead what a build
     failure written after the freeze records (WIRE-LEDGER-17): `FAILED` intended
     `RELEASED`, attempts 0, reason `TEARDOWN_PENDING_REMOVAL`, so the release-direction
     retry channels remove everything the union records. The largest attempts, not
     their sum, so a fold does not take a pin past the retry cap that neither pin had
     reached. A key whose live pins are all ACTIVE cannot exist (the index this
     revision replaces held one ACTIVE pin per key); it would keep the first ACTIVE.
   - every other column of the kept pin is kept, except `claimed_until`, cleared: like
     every key-based write, the fold finalizes the pin for the retry channels.
   - the others: `RELEASED`, intended `RELEASED`, `released_at` the transaction's time,
     `claimed_until` cleared, `last_error` saying which pin now records their routes
     (`FOLDED_REASON`); their own `routes`, `attempts`, and `created_at` are kept as the
     record of what they held.

   One WARNING line per settled key names the reservation, the switch, the kept pin,
   and how many pins were released. The work is bounded by the number of such keys:
   none on a deployment that ran one execution replica, since only two replicas
   handling one reservation's wiring at once write a second live pin. A second run
   finds no such key and changes nothing.
3. `uq_route_live_per_res_device`: a partial unique index on (reservation_id,
   device_id) `WHERE status <> 'RELEASED'`, the one the model declares; then
   `uq_route_active_per_res_device` (the same key `WHERE status = 'ACTIVE'`, migration
   0011), which it implies, is dropped. Both steps are skipped when already done. The
   drop takes an ACCESS EXCLUSIVE lock on the table, so plain reads too wait from the
   drop to the commit.

Downgrade: drops `uq_route_live_per_res_device` and creates
`uq_route_active_per_res_device` again. The settle step is not undone and cannot be:
the routes moved onto the kept pin are not told apart from its own, and the released
pins stay released.

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-11 00:00:00.000000
"""

import ipaddress
import json
import logging
import os

import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

logger = logging.getLogger(__name__)

TABLE = "route_assignments"
LIVE_INDEX = "uq_route_live_per_res_device"
ACTIVE_INDEX = "uq_route_active_per_res_device"
LIVE_PREDICATE = "status <> 'RELEASED'"
ACTIVE_PREDICATE = "status = 'ACTIVE'"

# Frozen here, not imported: a migration states the values it wrote.
# `route_service.TEARDOWN_PENDING_REMOVAL`, the reason a frozen build failure records.
TEARDOWN_PENDING_REMOVAL = "reservation ended; pending route removal"
# The reason a pin released by the settle step records.
FOLDED_REASON = "settled by migration 0029: one live pin per key; its routes are on pin {kept}"


def route_identity_key(destination, interface, next_hop, virtual_router) -> str:
    """Frozen copy of `herd_common.l3_route_identity.route_identity_key`."""
    try:
        destination = str(ipaddress.ip_network(destination, strict=False))
    except (ValueError, TypeError):
        pass
    return json.dumps(
        [destination, interface, next_hop or "", virtual_router or ""],
        ensure_ascii=False,
    )


def _identity(route) -> str:
    if isinstance(route, dict):
        return route_identity_key(
            route.get("destination"),
            route.get("interface"),
            route.get("next_hop"),
            route.get("virtual_router"),
        )
    return "raw:" + json.dumps(route, sort_keys=True, default=str)


def union_routes(route_lists) -> list:
    """The routes of every list in order, each identity at its first occurrence."""
    seen: set[str] = set()
    out: list = []
    for routes in route_lists:
        for route in routes if isinstance(routes, list) else []:
            key = _identity(route)
            if key not in seen:
                seen.add(key)
                out.append(route)
    return out


def _rank(status) -> int:
    return {"ACTIVE": 0, "FAILED": 1}.get(status, 2)


def settle_key(rows: list[dict], frozen: bool) -> tuple[dict, dict, list]:
    """The settle step for one key: (kept row, the kept row's new values, the ids to
    release). `rows` are the key's live rows as dicts of their columns, in the key order
    (the caller's ORDER BY); see the module docstring for every rule."""
    kept = rows[0]
    pending_removals = [r for r in rows if r["status"] != "ACTIVE" and r["intended"] == "RELEASED"]
    pending_builds = [r for r in rows if r["status"] != "ACTIVE" and r["intended"] != "RELEASED"]
    values: dict = {
        "routes": union_routes(r["routes"] for r in rows),
        "claimed_until": None,
    }
    if pending_removals:
        values |= {
            "status": "FAILED",
            "intended": "RELEASED",
            "attempts": max(r["attempts"] or 0 for r in pending_removals),
            "last_error": pending_removals[0]["last_error"],
        }
    elif pending_builds and frozen:
        values |= {
            "status": "FAILED",
            "intended": "RELEASED",
            "attempts": 0,
            "last_error": TEARDOWN_PENDING_REMOVAL,
        }
    elif pending_builds:
        values |= {
            "status": "FAILED",
            "intended": "ACTIVE",
            "attempts": max(r["attempts"] or 0 for r in pending_builds),
            "last_error": pending_builds[0]["last_error"],
        }
    return kept, values, [r["id"] for r in rows[1:]]


def _pins():
    return sa.table(
        TABLE,
        sa.column("id", sa.Uuid()),
        sa.column("reservation_id", sa.Uuid()),
        sa.column("device_id", sa.Uuid()),
        sa.column("routes", sa.JSON()),
        sa.column("status", sa.String(20)),
        sa.column("intended", sa.String(20)),
        sa.column("attempts", sa.Integer()),
        sa.column("last_error", sa.Text()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("released_at", sa.DateTime(timezone=True)),
        sa.column("claimed_until", sa.DateTime(timezone=True)),
        schema=_schema,
    )


def _wiring_state():
    return sa.table(
        "reservation_wiring_state",
        sa.column("reservation_id", sa.Uuid()),
        sa.column("frozen", sa.Boolean()),
        schema=_schema,
    )


def settle_live_pins(bind) -> int:
    """The settle step (module docstring, step 2) on `bind`; answers how many keys it
    settled."""
    pins = _pins()
    live = pins.c.status != "RELEASED"
    keys = bind.execute(
        sa.select(pins.c.reservation_id, pins.c.device_id)
        .where(live)
        .group_by(pins.c.reservation_id, pins.c.device_id)
        .having(sa.func.count() > 1)
        .order_by(pins.c.reservation_id, pins.c.device_id)
    ).all()
    rank = sa.case({"ACTIVE": 0, "FAILED": 1}, value=pins.c.status, else_=2)
    state = _wiring_state()
    for reservation_id, device_id in keys:
        rows = [
            dict(r._mapping)
            for r in bind.execute(
                sa.select(pins)
                .where(
                    pins.c.reservation_id == reservation_id,
                    pins.c.device_id == device_id,
                    live,
                )
                .order_by(rank, pins.c.created_at.asc(), pins.c.id.asc())
                .with_for_update()
            ).all()
        ]
        frozen = bool(
            bind.execute(
                sa.select(state.c.frozen).where(state.c.reservation_id == reservation_id)
            ).scalar()
        )
        kept, values, released = settle_key(rows, frozen)
        bind.execute(pins.update().where(pins.c.id == kept["id"]).values(**values))
        bind.execute(
            pins.update()
            .where(pins.c.id.in_(released))
            .values(
                status="RELEASED",
                intended="RELEASED",
                released_at=sa.func.now(),
                claimed_until=None,
                last_error=FOLDED_REASON.format(kept=kept["id"]),
            )
        )
        logger.warning(
            "route pin key settled to one live pin: reservation %s, switch %s, kept pin %s, "
            "released %d pin(s)",
            reservation_id,
            device_id,
            kept["id"],
            len(released),
        )
    return len(keys)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        qualified = f'"{_schema}".{TABLE}' if _schema else TABLE
        op.execute(f"LOCK TABLE {qualified} IN EXCLUSIVE MODE")
    settle_live_pins(bind)
    op.create_index(
        LIVE_INDEX,
        TABLE,
        ["reservation_id", "device_id"],
        unique=True,
        schema=_schema,
        postgresql_where=sa.text(LIVE_PREDICATE),
        sqlite_where=sa.text(LIVE_PREDICATE),
        if_not_exists=True,
    )
    op.drop_index(ACTIVE_INDEX, table_name=TABLE, schema=_schema, if_exists=True)


def downgrade() -> None:
    op.drop_index(LIVE_INDEX, table_name=TABLE, schema=_schema, if_exists=True)
    op.create_index(
        ACTIVE_INDEX,
        TABLE,
        ["reservation_id", "device_id"],
        unique=True,
        schema=_schema,
        postgresql_where=sa.text(ACTIVE_PREDICATE),
        sqlite_where=sa.text(ACTIVE_PREDICATE),
        if_not_exists=True,
    )
