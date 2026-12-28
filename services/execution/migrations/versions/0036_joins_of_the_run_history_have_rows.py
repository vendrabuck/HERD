"""Write a VLAN membership row for each port whose join only the run history records.

The rule is WIRE-LEDGER-23. From this release a port's row is committed before the switch is
asked to join it (WIRE-L2-9), and the ledger alone says which numbers a port may hold. This
revision brings the ledger to that state. It calls no driver and no other service: the retry
finishes the rows it writes.

A wiring join is an `execution_runs` row of action `add_to_vlan` under the wiring system user
(the nil UUID), a retry of such a run included, whatever its status: a call that failed or
never ended may have reached the switch. It ended at its `completed_at`, or, with none, at
most 10 minutes after it was created. The port (switch, port, VLAN number) of the latest one
of a reservation is taken up when

- no successful `remove_from_vlan` of that port from that number, by any reservation, was
  started after it ended; and
- no membership row that is not `RELEASED`, of any reservation, names that number for the port.

Upgrade, in one transaction:

1. On PostgreSQL, `LOCK TABLE reservation_wiring_state, vlan_assignments, l2_port_assignments
   IN EXCLUSIVE MODE`, held to the commit, in the order the writers of the service take them:
   every write of the three waits, plain reads go on.
2. For each port taken up, one row on the reservation's newest allocation of that number,
   `FAILED`, attempts 0:
   - intended `ACTIVE` under `JOIN_REASON` when the reservation is live (its wiring state is
     not frozen, or it has none) and the allocation is `ACTIVE`: the next retry asks the fork,
     and joins the port or parks the row and removes it (WIRE-RETRY-6);
   - intended `RELEASED` under `REMOVAL_REASON` otherwise: the retry removes the port, and the
     number is not assigned to another reservation in reach until then (WIRE-VLAN-2).
   A port whose reservation has no allocation of the number gets no row and is counted.

One line logs the counts, with the action `l2_rows_written_from_runs`.

A removal of a port that is not in the VLAN succeeds and changes nothing (docs/DRIVERS.md), and
a row whose number a live membership holds on the port is settled with no driver call
(WIRE-LEDGER-16), so a row written for a port that is out already costs one call at most.

A fresh database runs no migration (`create_all_and_stamp`) and has no runs. Two processes
that start at once run this once: the second waits on the schema's startup lock and finds the
head stamped. Only stored runs are read: a run that was deleted, and a join made by hand
through `POST /execute`, count for nothing.

Downgrade: a no-op; the rows are ordinary ones, which the previous release's retry drives. A
second upgrade writes no row for a port that has one.

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-28 00:00:00.000000
"""

import logging
import os
import uuid
from datetime import datetime, timedelta, timezone

import sqlalchemy as sa
from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None

_schema = os.environ.get("DB_SCHEMA") or None

logger = logging.getLogger(__name__)

WIRING_USER = uuid.UUID(int=0)
# How long after its creation a call whose run never ended may have reached the switch.
UNFINISHED_CALL = timedelta(minutes=10)
JOIN_REASON = "join found in the run history at an upgrade; its result is not recorded"
# l2_membership_service.LANDED_JOIN_PENDING_REMOVAL as it stands at this revision: the
# terminal teardown drives a row of that reason too.
REMOVAL_REASON = (
    "the port's join on this VLAN allocation landed or may have landed; "
    "pending removal from its number"
)

_rows = sa.table(
    "l2_port_assignments",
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
    schema=_schema,
)
_allocations = sa.table(
    "vlan_assignments",
    sa.column("id", sa.Uuid()),
    sa.column("reservation_id", sa.Uuid()),
    sa.column("vlan_id", sa.Integer()),
    sa.column("status", sa.String(20)),
    sa.column("created_at", sa.DateTime(timezone=True)),
    schema=_schema,
)
_state = sa.table(
    "reservation_wiring_state",
    sa.column("reservation_id", sa.Uuid()),
    sa.column("frozen", sa.Boolean()),
    schema=_schema,
)
_runs = sa.table(
    "execution_runs",
    sa.column("device_id", sa.Uuid()),
    sa.column("reservation_id", sa.Uuid()),
    sa.column("user_id", sa.Uuid()),
    sa.column("action", sa.String()),
    sa.column("status", sa.String()),
    sa.column("port_a", sa.String()),
    sa.column("input_params", sa.JSON()),
    sa.column("completed_at", sa.DateTime(timezone=True)),
    sa.column("created_at", sa.DateTime(timezone=True)),
    schema=_schema,
)
_NUMBER = _runs.c.input_params["method_kwargs"]["vlan_id"].as_string()


def _utc(value: datetime) -> datetime:
    """SQLite answers a time with no zone; every stored time is UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _joins(bind) -> dict[tuple, datetime]:
    """(reservation, switch, port, number) to when its latest wiring join had ended."""
    unfinished = sa.case((_runs.c.completed_at.is_(None), _runs.c.created_at))
    found = bind.execute(
        sa.select(
            _runs.c.reservation_id,
            _runs.c.device_id,
            _runs.c.port_a,
            _NUMBER,
            sa.func.max(_runs.c.completed_at),
            sa.func.max(unfinished),
        )
        .where(
            _runs.c.action == "add_to_vlan",
            _runs.c.user_id == WIRING_USER,
            _runs.c.reservation_id.is_not(None),
            _runs.c.port_a.is_not(None),
            _NUMBER.is_not(None),
        )
        .group_by(_runs.c.reservation_id, _runs.c.device_id, _runs.c.port_a, _NUMBER)
    )
    joins = {}
    for reservation, switch, port, number, completed, started in found:
        ends = [_utc(completed)] if completed is not None else []
        if started is not None:
            ends.append(_utc(started) + UNFINISHED_CALL)
        joins[(reservation, switch, port, number)] = max(ends)
    return joins


def _removals(bind) -> dict[tuple, datetime]:
    """(switch, port, number) to the start of its latest successful removal, by anyone."""
    found = bind.execute(
        sa.select(_runs.c.device_id, _runs.c.port_a, _NUMBER, sa.func.max(_runs.c.created_at))
        .where(
            _runs.c.action == "remove_from_vlan",
            _runs.c.status == "SUCCESS",
            _runs.c.port_a.is_not(None),
            _NUMBER.is_not(None),
        )
        .group_by(_runs.c.device_id, _runs.c.port_a, _NUMBER)
    )
    return {(switch, port, number): _utc(at) for switch, port, number, at in found}


def ports_to_take_up(
    joins: dict[tuple, datetime], removals: dict[tuple, datetime], named: set[tuple]
) -> list[tuple]:
    """The (reservation, switch, port, number) of the module docstring's two conditions.
    `named` is the (switch, port, number) of every membership row that is not RELEASED."""
    return sorted(
        (
            key
            for key, ended in joins.items()
            if key[1:] not in named and not removals.get(key[1:], ended) > ended
        ),
        key=str,
    )


def write_rows(bind) -> tuple[int, int, int]:
    """(rows to join, rows to remove, ports with no allocation of the number)."""
    named = {
        (switch, port, str(number))
        for switch, port, number in bind.execute(
            sa.select(_rows.c.switch_device_id, _rows.c.port, _allocations.c.vlan_id)
            .join(_allocations, _allocations.c.id == _rows.c.vlan_assignment_id)
            .where(_rows.c.status != "RELEASED")
        )
    }
    ports = ports_to_take_up(_joins(bind), _removals(bind), named)
    if not ports:
        return 0, 0, 0
    # Oldest first, so the newest allocation of a number is the one kept.
    newest = {
        (reservation, str(number)): (allocation, status)
        for allocation, reservation, number, status in bind.execute(
            sa.select(
                _allocations.c.id,
                _allocations.c.reservation_id,
                _allocations.c.vlan_id,
                _allocations.c.status,
            ).order_by(_allocations.c.created_at, _allocations.c.id)
        )
    }
    ended = set(
        bind.execute(sa.select(_state.c.reservation_id).where(_state.c.frozen.is_(True))).scalars()
    )
    now, written, orphans = datetime.now(timezone.utc), [], 0
    for reservation, switch, port, number in ports:
        if (reservation, number) not in newest:
            orphans += 1
            continue
        allocation, status = newest[(reservation, number)]
        joins = reservation not in ended and status == "ACTIVE"
        written.append(
            {
                "id": uuid.uuid4(),
                "reservation_id": reservation,
                "vlan_assignment_id": allocation,
                "switch_device_id": switch,
                "port": port,
                "status": "FAILED",
                "intended": "ACTIVE" if joins else "RELEASED",
                "attempts": 0,
                "last_error": JOIN_REASON if joins else REMOVAL_REASON,
                "created_at": now,
            }
        )
    if written:
        bind.execute(_rows.insert(), written)
    joining = sum(row["intended"] == "ACTIVE" for row in written)
    return joining, len(written) - joining, orphans


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        prefix = f'"{_schema}".' if _schema else ""
        tables = ("reservation_wiring_state", "vlan_assignments", "l2_port_assignments")
        op.execute(f"LOCK TABLE {', '.join(prefix + t for t in tables)} IN EXCLUSIVE MODE")
    joining, removing, orphans = write_rows(bind)
    logger.info(
        "VLAN membership rows written from the run history: %d to join, %d to remove; ports "
        "whose reservation has no allocation of the number: %d",
        joining,
        removing,
        orphans,
        extra={
            "action": "l2_rows_written_from_runs",
            "to_join": joining,
            "to_remove": removing,
            "without_allocation": orphans,
        },
    )


def downgrade() -> None:
    pass
