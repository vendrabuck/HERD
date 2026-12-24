"""What the two suites of the one apply after an upgrade share: the migration, the cases of
its ledger step, and how a case is written into a schema (WIRE-LEDGER-22, WIRE-LAG-5).

A case is one reservation's (or two reservations') Layer 1 rows on one switch, the connects
`execution_runs` records there, the pairs each fork asks for, and what follows: the rows as
the migration leaves them and the calls the switch gets when the wiring lag sweep applies
the fork. Times are minutes after `T0`. The unit suite reads the rows, the live suite also
runs the sweep.
"""

from __future__ import annotations

import importlib.util
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.config import settings
from app.models.execution_run import ExecutionRun, RunInitiator
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState

_PATH = (
    Path(__file__).resolve().parent.parent
    / "migrations"
    / "versions"
    / "0035_each_live_wiring_applied_once.py"
)


def load_migration():
    """The migration's module, loaded anew: it reads DB_SCHEMA when it loads."""
    spec = importlib.util.spec_from_file_location("each_live_wiring_applied_once", _PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


migration = load_migration()

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
VERSION = 4
CAP = settings.wiring_retry_max_attempts
P12, P13, P24, P34 = ("p1", "p2"), ("p1", "p3"), ("p2", "p4"), ("p3", "p4")


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


@dataclass(frozen=True)
class Row:
    """A ledger row; `who` is the reservation, "A" or "B"."""

    who: str
    pair: tuple[str, str]
    minute: int
    status: str = "ACTIVE"
    intended: str = "ACTIVE"
    attempts: int = 0


@dataclass(frozen=True)
class Connect:
    """A connect run of `who`; the ports as the caller named them, in either order. A run
    that is not `ended` has no `completed_at`; it was created half a minute before `minute`."""

    who: str
    pair: tuple[str, str]
    minute: int
    status: str = "SUCCESS"
    action: str = "connect_ports"
    initiator: RunInitiator = RunInitiator.WIRING
    elsewhere: bool = False
    ended: bool = True


@dataclass(frozen=True)
class Case:
    rows: list[Row]
    runs: list[Connect]
    # Per row, in order: (status, minute of created_at) after the migration.
    after: list[tuple[str, int]]
    # What the switch holds before the sweep, what each fork asks for, and the calls the
    # sweep makes, as sets: the order inside one apply is the apply's own (WIRE-ORDER-9).
    joined: list[tuple[str, str]] = field(default_factory=list)
    forks: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    calls: set[tuple[str, str, str]] = field(default_factory=set)
    # The reservations whose wiring is frozen.
    frozen: frozenset[str] = frozenset()


def _off(pair):
    return ("disconnect_ports", *pair)


def _on(pair):
    return ("connect_ports", *pair)


CASES = {
    "the_forks_pairs_are_the_ledgers": Case(
        rows=[Row("A", P12, 2), Row("A", P34, 2)],
        runs=[Connect("A", P12, 1), Connect("A", P34, 1)],
        after=[("ACTIVE", 2), ("ACTIVE", 2)],
        joined=[P12, P34],
        forks={"A": [P12, P34]},
    ),
    "the_fork_holds_another_pair": Case(
        rows=[Row("A", P12, 2)],
        runs=[Connect("A", P12, 1)],
        after=[("ACTIVE", 2)],
        joined=[P12],
        forks={"A": [P13]},
        calls={_off(P12), _on(P13)},
    ),
    "the_fork_holds_no_pair": Case(
        rows=[Row("A", P12, 2)],
        runs=[Connect("A", P12, 1)],
        after=[("ACTIVE", 2)],
        joined=[P12],
        forks={"A": []},
        calls={_off(P12)},
    ),
    # Two connects on p1 by one reservation: the pair connected last keeps its row.
    "a_later_connect_of_the_same_reservation": Case(
        rows=[Row("A", P12, 2), Row("A", P13, 5)],
        runs=[Connect("A", P12, 1), Connect("A", P13, 4)],
        after=[("RELEASED", 2), ("ACTIVE", 5)],
        joined=[P13],
        forks={"A": [P13]},
    ),
    # The same rows, and the fork asks for the other pair: the apply connects it.
    "the_fork_holds_the_earlier_pair": Case(
        rows=[Row("A", P12, 2), Row("A", P13, 5)],
        runs=[Connect("A", P12, 1), Connect("A", P13, 4)],
        after=[("RELEASED", 2), ("ACTIVE", 5)],
        joined=[P13],
        forks={"A": [P12]},
        calls={_off(P13), _on(P12)},
    ),
    # A row takes the time of its own connect, also when it was recorded before it.
    "a_row_connected_after_it_was_recorded": Case(
        rows=[Row("B", P24, 1, attempts=3), Row("A", P12, 4)],
        runs=[
            Connect("B", P24, 0, status="FAILED"),
            Connect("A", P12, 3),
            Connect("B", ("p4", "p2"), 7),
        ],
        after=[("ACTIVE", 7), ("RELEASED", 4)],
        joined=[P24],
        forks={"A": [P13], "B": [P24]},
        calls={_on(P13)},
    ),
    # A connect counts whatever the status of its own row, and a RELEASED row keeps its time.
    "a_later_connect_whose_row_is_released": Case(
        rows=[Row("A", P12, 2), Row("B", P24, 3, status="RELEASED", intended="RELEASED")],
        runs=[Connect("A", P12, 1), Connect("B", P24, 4)],
        after=[("RELEASED", 2), ("RELEASED", 3)],
        forks={"A": [P12], "B": []},
        calls={_on(P12)},
    ),
    # So does the connect of a reservation whose wiring is frozen.
    "a_later_connect_of_a_frozen_reservation": Case(
        rows=[Row("A", P12, 2)],
        runs=[Connect("A", P12, 1), Connect("B", P24, 4)],
        after=[("RELEASED", 2)],
        forks={"A": [P12]},
        calls={_on(P12)},
        frozen=frozenset("B"),
    ),
    # The latest connect of a pair is the one that counts, whichever port the run names first.
    "a_pair_connected_more_than_once": Case(
        rows=[Row("A", P12, 2)],
        runs=[
            Connect("A", P12, 1),
            Connect("A", ("p2", "p1"), 3),
            Connect("B", P24, 5),
            Connect("A", P12, 7),
        ],
        after=[("ACTIVE", 7)],
        joined=[P12],
        forks={"A": [P12]},
    ),
    # Two rows are settled by one connect that names a port of each, and a settled row takes
    # the time of its own latest connect as any other row does.
    "a_connect_that_settles_two_rows": Case(
        rows=[Row("A", P12, 2), Row("A", P34, 2)],
        runs=[Connect("A", P12, 3), Connect("A", P34, 1), Connect("B", P24, 5)],
        after=[("RELEASED", 3), ("RELEASED", 2)],
        forks={"A": [P12, P34]},
        calls={_on(P12), _on(P34)},
    ),
    # A run with no end time counts from its creation.
    "a_connect_with_no_end_time": Case(
        rows=[Row("A", P12, 2)],
        runs=[Connect("A", P12, 1), Connect("B", P24, 5, ended=False)],
        after=[("RELEASED", 2)],
        forks={"A": [P12]},
        calls={_on(P12)},
    ),
    # Rows that are not ACTIVE are never settled; a build or a removal at the retry cap
    # waits for a manual retry (WIRE-STALE-5, WIRE-RETRY-13).
    "rows_at_the_retry_cap": Case(
        rows=[
            Row("A", P12, 1, status="FAILED", attempts=CAP),
            Row("A", P34, 1, status="FAILED", intended="RELEASED", attempts=CAP),
        ],
        runs=[Connect("A", P34, 3), Connect("B", ("p1", "p9"), 8), Connect("B", ("p4", "p8"), 8)],
        after=[("FAILED", 1), ("FAILED", 3)],
        joined=[P34],
        forks={"A": [P12]},
    ),
    # None of these is a connect of another pair, by the wiring channels on this switch, that
    # succeeded on one of the row's ports after the row's own.
    "runs_that_are_no_evidence": Case(
        rows=[Row("A", P12, 2)],
        runs=[
            Connect("A", P12, 1),
            Connect("A", P12, 9, status="FAILED"),
            Connect("B", P12, 9),
            Connect("B", P24, 9, status="FAILED"),
            Connect("B", P24, 9, action="disconnect_ports"),
            Connect("B", P24, 9, initiator=RunInitiator.USER),
            Connect("B", P24, 9, elsewhere=True),
            Connect("B", P34, 9),
            Connect("B", P24, 2),
        ],
        after=[("ACTIVE", 2)],
        joined=[P12],
        forks={"A": [P12]},
    ),
}


class Lab:
    """One case's ids, its objects, and what the migration made of them."""

    def __init__(self, case: Case, frozen: bool = False):
        self.case, self.frozen = case, frozen
        self.switch, self.other_switch = uuid.uuid4(), uuid.uuid4()
        self.res = {who: uuid.uuid4() for who in ("A", "B")}
        self.row_ids = [uuid.uuid4() for _ in case.rows]

    def objects(self) -> list:
        rows = [
            L1ConnectionAssignment(
                id=row_id,
                reservation_id=self.res[row.who],
                switch_device_id=self.switch,
                port_a=row.pair[0],
                port_b=row.pair[1],
                status=row.status,
                intended=row.intended,
                attempts=row.attempts,
                last_error="refused" if row.status == "FAILED" else None,
                created_at=at(row.minute),
                released_at=at(row.minute) if row.status == "RELEASED" else None,
                claimed_until=at(0),
            )
            for row_id, row in zip(self.row_ids, self.case.rows)
        ]
        runs = [
            ExecutionRun(
                device_id=self.other_switch if run.elsewhere else self.switch,
                driver_id=uuid.uuid4(),
                driver_sha256="sha",
                action=run.action,
                status=run.status,
                initiator=run.initiator.value,
                reservation_id=self.res[run.who],
                user_id=uuid.UUID(int=0),
                input_params={},
                port_a=run.pair[0],
                port_b=run.pair[1],
                created_at=at(run.minute) - timedelta(seconds=30),
                completed_at=at(run.minute) if run.ended else None,
            )
            for run in self.case.runs
        ]
        states = [
            ReservationWiringState(
                reservation_id=res,
                last_applied_fork_version=VERSION,
                frozen=self.frozen or who in self.case.frozen,
            )
            for who, res in self.res.items()
        ]
        return [*rows, *runs, *states]


def run(sync_conn, step) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        step()


def upgrade(sync_conn) -> None:
    run(sync_conn, migration.upgrade)


def downgrade(sync_conn) -> None:
    run(sync_conn, migration.downgrade)
