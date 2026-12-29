"""Write a VLAN membership row for each port whose join only the run history records.

The rule is WIRE-LEDGER-23. From this release a port's row is committed before the switch is
asked to join it (WIRE-L2-9). This revision writes that row for the joins the run history
records. It calls no driver and no other service: the retry finishes the rows it writes.

A wiring join is an `execution_runs` row of action `add_to_vlan` under the wiring system user
(the nil UUID), a retry of such a run included, whatever its status: a call that failed or
never ended may have reached the switch. It ended at its `completed_at`, or, with none, at
most an hour after it was created. The port (switch, port, VLAN number) of the latest one
of a reservation is taken up when

- no successful `remove_from_vlan` of that port from that number, by any reservation, a dry
  run apart, was started after it ended, and no admin settled a row of that port in that
  number by hand since (WIRE-RETRY-27); and
- no membership row holds that number for the port, one whose allocation has the number: an
  `ACTIVE` row of any reservation on an `ACTIVE` allocation, or a row of this reservation that
  is not `RELEASED`, but for a pending join on an allocation that is not `ACTIVE`, which the
  retry moves to another allocation (WIRE-RETRY-8). Any other row of another reservation
  speaks for that reservation's allocation only.

Upgrade, in one transaction:

1. On PostgreSQL, `LOCK TABLE reservation_wiring_state, vlan_assignments, l2_port_assignments
   IN EXCLUSIVE MODE`, held to the commit, in the order the writers of the service take them:
   every write of the three waits, plain reads go on.
2. Each pending join of an ended reservation on a stored allocation, one with a pinned reason
   apart, owes its removal: intended `RELEASED` under `REMOVAL_REASON`, attempts 0, no claim,
   as the terminal teardown leaves a started join (WIRE-L2-9).
3. For each port taken up, one row, `FAILED`, attempts 0, on one of the reservation's
   allocations of that number: one that reaches the switch (its `switch_device_ids` or
   `defined_switch_ids` names it) before one that does not, then an `ACTIVE` one, then the
   newest.
   - intended `ACTIVE` under `JOIN_REASON` when the reservation is live (its wiring state is
     not frozen, or it has none) and the allocation is `ACTIVE` and reaches the switch: the
     next retry asks the fork, and joins the port or parks the row and removes it
     (WIRE-RETRY-6);
   - intended `RELEASED` under `REMOVAL_REASON` otherwise: the retry removes the port, and the
     number is not assigned to another reservation in reach until then (WIRE-VLAN-2).
   When a pending join of the port is on that allocation already, it becomes the row that owes
   the removal, and a live reservation whose port has no other pending join gets one on no
   allocation, which the retry resolves; a row of the port on none already becomes it. A port
   whose reservation has no allocation of the number gets no row and is counted.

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
# How long after its creation a call whose run never ended may have reached the switch: three
# tries of a driver timeout of up to 19 minutes. A longer time costs one removal of a port
# that is out already.
UNFINISHED_CALL = timedelta(hours=1)
JOIN_REASON = "join found in the run history at an upgrade; its result is not recorded"
# l2_membership_service.LANDED_JOIN_PENDING_REMOVAL as it stands at this revision: the
# terminal teardown drives a row of that reason too.
REMOVAL_REASON = (
    "the port's join on this VLAN allocation landed or may have landed; "
    "pending removal from its number"
)

# wiring_settle.SETTLED_BY_HAND_PREFIX at this revision: an admin found the port out of the
# row's number.
SETTLED_PREFIX = "settled by an admin, HERD drove no removal"
# nats_consumer.NON_RETRYABLE_REASON_PREFIXES at this revision: no retry drives such a row.
PINNED_PREFIXES = ("recorded hop unresolvable", "hop set is not a simple chain")
NO_ALLOCATION = uuid.UUID(int=0)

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
    sa.column("claimed_until", sa.DateTime(timezone=True)),
    sa.column("released_at", sa.DateTime(timezone=True)),
    schema=_schema,
)
_allocations = sa.table(
    "vlan_assignments",
    sa.column("id", sa.Uuid()),
    sa.column("reservation_id", sa.Uuid()),
    sa.column("vlan_id", sa.Integer()),
    sa.column("switch_device_ids", sa.JSON()),
    sa.column("defined_switch_ids", sa.JSON()),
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
    """(switch, port, number) to when the port was last out of the number: the start of its
    latest successful removal, by anyone, or an admin's later settle of its row by hand. A dry
    run removed nothing."""
    found = bind.execute(
        sa.select(_runs.c.device_id, _runs.c.port_a, _NUMBER, sa.func.max(_runs.c.created_at))
        .where(
            _runs.c.action == "remove_from_vlan",
            _runs.c.status == "SUCCESS",
            _runs.c.input_params["dry_run"].as_boolean().is_not(True),
            _runs.c.port_a.is_not(None),
            _NUMBER.is_not(None),
        )
        .group_by(_runs.c.device_id, _runs.c.port_a, _NUMBER)
    )
    settled = bind.execute(
        sa.select(
            _rows.c.switch_device_id,
            _rows.c.port,
            sa.cast(_allocations.c.vlan_id, sa.String()),
            sa.func.max(_rows.c.released_at),
        )
        .join(_allocations, _allocations.c.id == _rows.c.vlan_assignment_id)
        .where(
            _rows.c.status == "RELEASED",
            sa.func.substr(_rows.c.last_error, 1, len(SETTLED_PREFIX)) == SETTLED_PREFIX,
            _rows.c.released_at.is_not(None),
        )
        .group_by(_rows.c.switch_device_id, _rows.c.port, _allocations.c.vlan_id)
    )
    out: dict[tuple, datetime] = {}
    for switch, port, number, at in (*found, *settled):
        key = (switch, port, number)
        out[key] = max(_utc(at), out.get(key, _utc(at)))
    return out


def ports_to_take_up(
    joins: dict[tuple, datetime], removals: dict[tuple, datetime], named: set[tuple]
) -> list[tuple]:
    """The (reservation, switch, port, number) of the module docstring's two conditions.
    `named` is what `_named` answers."""
    return sorted(
        (
            key
            for key, ended in joins.items()
            if key not in named
            and key[1:] not in named
            and not removals.get(key[1:], ended) > ended
        ),
        key=str,
    )


def _owe(bind, *where) -> int:
    """Turn the pending joins matching `where` into owed removals; how many there were."""
    return bind.execute(
        _rows.update()
        .where(_rows.c.status == "FAILED", _rows.c.intended == "ACTIVE", *where)
        .values(intended="RELEASED", attempts=0, last_error=REMOVAL_REASON, claimed_until=None)
    ).rowcount


def owe_joins_of_ended_reservations(bind) -> int:
    """Step 2 of the module docstring."""
    reason = sa.func.coalesce(_rows.c.last_error, "")
    return _owe(
        bind,
        _rows.c.reservation_id.in_(
            sa.select(_state.c.reservation_id).where(_state.c.frozen.is_(True))
        ),
        _rows.c.vlan_assignment_id.in_(sa.select(_allocations.c.id)),
        *(sa.func.substr(reason, 1, len(prefix)) != prefix for prefix in PINNED_PREFIXES),
    )


def _named(bind) -> set[tuple]:
    """The rows that hold their number: (switch, port, number) of each `ACTIVE` one on an
    `ACTIVE` allocation, (reservation, switch, port, number) of each other one."""
    moves = sa.and_(_rows.c.intended == "ACTIVE", _rows.c.status == "FAILED")
    found = bind.execute(
        sa.select(
            sa.and_(_rows.c.status == "ACTIVE", _allocations.c.status == "ACTIVE"),
            _rows.c.reservation_id,
            _rows.c.switch_device_id,
            _rows.c.port,
            _allocations.c.vlan_id,
        )
        .join(_allocations, _allocations.c.id == _rows.c.vlan_assignment_id)
        .where(
            _rows.c.status != "RELEASED",
            sa.or_(_allocations.c.status == "ACTIVE", sa.not_(moves)),
        )
    )
    return {
        (*port, str(number)) if live else (reservation, *port, str(number))
        for live, reservation, *port, number in found
    }


def _allocations_by_number(bind) -> dict[tuple, list]:
    """(reservation, number) to its allocations as (id, status, switches), newest first."""
    held: dict[tuple, list] = {}
    for allocation, reservation, number, status, scope, defined in bind.execute(
        sa.select(
            _allocations.c.id,
            _allocations.c.reservation_id,
            _allocations.c.vlan_id,
            _allocations.c.status,
            _allocations.c.switch_device_ids,
            _allocations.c.defined_switch_ids,
        ).order_by(_allocations.c.created_at.desc(), _allocations.c.id.desc())
    ):
        switches = {str(switch) for switch in [*(scope or []), *(defined or [])]}
        held.setdefault((reservation, str(number)), []).append((allocation, status, switches))
    return held


def _named_allocation(of_the_number: list, switch) -> tuple[uuid.UUID, bool]:
    """The allocation a port's row names (step 3 of the module docstring), and whether a join
    may be pending on it: it is `ACTIVE` and reaches the switch."""
    allocation, status, switches = max(
        of_the_number, key=lambda a: (str(switch) in a[2], a[1] == "ACTIVE")
    )
    return allocation, status == "ACTIVE" and str(switch) in switches


def _pending_joins(bind) -> dict[tuple, dict]:
    """(reservation, switch, port) to its pending joins, their row ids by allocation."""
    pending: dict[tuple, dict] = {}
    for row_id, allocation, *port in bind.execute(
        sa.select(
            _rows.c.id,
            _rows.c.vlan_assignment_id,
            _rows.c.reservation_id,
            _rows.c.switch_device_id,
            _rows.c.port,
        ).where(_rows.c.status == "FAILED", _rows.c.intended == "ACTIVE")
    ):
        pending.setdefault(tuple(port), {})[allocation] = row_id
    return pending


def _joins_on_none(bind, reservation, switch, port) -> bool:
    """Make the port's row on no allocation its pending join; False when it has none."""
    return bool(
        bind.execute(
            _rows.update()
            .where(
                _rows.c.reservation_id == reservation,
                _rows.c.switch_device_id == switch,
                _rows.c.port == port,
                _rows.c.vlan_assignment_id == NO_ALLOCATION,
                _rows.c.status != "RELEASED",
            )
            .values(
                status="FAILED",
                intended="ACTIVE",
                attempts=0,
                last_error=JOIN_REASON,
                claimed_until=None,
            )
        ).rowcount
    )


def write_rows(bind) -> tuple[int, int, int]:
    """(rows to join, rows to remove, ports with no allocation of the number)."""
    owed = owe_joins_of_ended_reservations(bind)
    ports = ports_to_take_up(_joins(bind), _removals(bind), _named(bind))
    if not ports:
        return 0, owed, 0
    allocations, pending = _allocations_by_number(bind), _pending_joins(bind)
    ended = set(
        bind.execute(sa.select(_state.c.reservation_id).where(_state.c.frozen.is_(True))).scalars()
    )
    now, written, orphans, turned = datetime.now(timezone.utc), [], 0, 0
    for reservation, switch, port, number in ports:
        of_the_number = allocations.get((reservation, number))
        if not of_the_number:
            orphans += 1
            continue
        allocation, joinable = _named_allocation(of_the_number, switch)
        joins = joinable and reservation not in ended
        waiting = pending.get((reservation, switch, port), {})
        if allocation in waiting:
            owed += _owe(bind, _rows.c.id == waiting.pop(allocation))
            if reservation in ended or waiting:
                continue
            if _joins_on_none(bind, reservation, switch, port):
                turned += 1
                continue
            allocation, joins = NO_ALLOCATION, True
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
    return joining + turned, owed + len(written) - joining, orphans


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
