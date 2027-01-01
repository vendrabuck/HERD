"""The per-row drive claim shared by the two wiring retry channels (issue #817).

Both retry channels (the manual endpoint's `reattempt_reservation` and the
background `run_wiring_retry_tick`) load hardware-retryable FAILED ledger rows and
drive them through the same consumer applies. Issue #814 made every retry FAILURE
write a row-identity compare-and-swap, so a late write can no longer corrupt the
ledger, but nothing stopped the two channels from calling the DRIVER twice for one
row, from two processes even (the tick starts in every execution replica). This
module is that missing claim.

Shape, and why it is this shape:

  - The claim is a `claimed_until` timestamp on the row, not a lock held across the
    driver call. A driver call takes seconds to minutes, and a database row lock
    held that long would pin a connection and a transaction per row in flight. A
    stamp costs one short transaction, and a process that dies mid-drive leaves a
    stamp that expires by itself: no reaper, no heartbeat, no liveness protocol.
  - An L2 join is claimed by the write that starts it, in every pass, the reconcile's too
    (`l2_join_start`, WIRE-L2-9); what follows is the claim of every other drive.
  - The claim is taken PER ROW, immediately before that row's own driver call, not
    once at selection. A selected batch is driven sequentially (up to
    `wiring_retry_batch_size` rows, each behind a per-switch login), so the last row
    of a batch can reach its driver call minutes after the batch was selected; one
    stamp taken at selection time would have expired by then, which is exactly the
    window the claim exists to close.
  - `WiringRowClaims.claim` is a compare-and-swap: `UPDATE ... WHERE id AND status =
    'FAILED' AND (claimed_until IS NULL OR claimed_until <= now)`. No matching row
    means another channel holds the row (or a concurrent writer already moved it out
    of FAILED), so the caller drives nothing for it. The manual channel reports such a
    row as `in_progress`, the seventh retry outcome; the tick logs and skips it.
  - The same UPDATE also compares the direction (issue #1496). Each call site passes
    the direction it is about to drive (`intended`: ACTIVE for a connect, an add, or a
    provision; RELEASED for a disconnect, a remove, or a deprovision), and the stamp is
    written only where `direction_admits` holds: the row's `intended` equals that
    direction, or the direction is RELEASED and the row's reservation is frozen (a
    frozen reservation's wiring only ever leaves, so a release is admitted there
    whatever the row intends; a build never gets this exception).
    `SET claimed_until = CASE WHEN <admits> THEN :stamp ELSE claimed_until END ...
    RETURNING claimed_until`. A matching row the
    direction does not admit keeps every value (the UPDATE still runs, so on Postgres
    it writes a new row version and holds the row lock until its commit), and the
    returned stamp tells the two refusals apart from the same statement, with no second
    read: no row returned is "lost" (another holder, or no longer FAILED, read back
    `in_progress` when still FAILED), a row whose returned stamp is not this claim's is
    "wrong direction" (read back by its status, `still_failed` while FAILED).
  - A retry pass's failure write by row id on a row it does NOT hold (the failures
    recorded before any per-row claim: the switch read, the template read, the driver
    load, and the login on L1 and L2, L2's create_vlan pre-pass and re-allocation, and
    the switch read, template read, driver load, drive-gate refusal, and route-limit
    refusal on L3) takes
    the same `direction_admits` compare in its own UPDATE, because the row it planned
    may have been parked since: an admitted write lands as before; a refused one is
    rolled back, which is what leaves every value as it was, and joins
    `wrong_direction`. A write on a row the pass holds takes no compare (its claim
    compared already).
  - What this closes: a pass that planned a build from an older read can no longer
    claim and connect, add, or provision a row another pass parked (intended RELEASED)
    in between, nor undo that park with a failure it records before its claim; and a
    pass that planned a release can no longer claim a row whose intent became ACTIVE
    again on a reservation that is not frozen. What it does not close: the two windows
    issue #1481 tracks, in which the direction still matches (a retry pass that
    validated intent before a save and connects after an apply passed over the row
    without parking it, which a save's L1 apply no longer does since issue #2283, and a
    retry planned from older content that drives it over a newer failed attempt).
    A refused row is retried by a later pass in the direction it then intends, with
    one exception, as on main: a FAILED
    intended-ACTIVE row on a frozen reservation is driven by no retry (the tick leaves
    it out as a frozen build, the manual retry reports it `frozen`). On a frozen
    reservation an admitted release drives the content the pass PLANNED: for L1 (one
    wire per row) that settles the row, but for L3 and L2, content a writer that does
    not compare direction added in the window (a newer route, a re-pointed allocation)
    is neither driven nor kept in the record, as on main; that is the stale-content
    window issue #1481 tracks. The frozen fact is read inside the statement and
    freezing is forward-only, so a freeze that commits after the statement's snapshot
    (for example while the claim waits on the row's lock) reads as not frozen and the
    release is refused like any other mismatch. That is safe for exclusion (it never
    drives), but on a frozen reservation the refused row is the unsettled case: it
    waits FAILED intended ACTIVE, and is settled only if the terminal teardown reads
    it after that (see `direction_admits`).

Who may use these readers, and who may not. `claimable_row_ids` and `unclaimed`
are for the RETRY CHANNELS ONLY. The wiring_changed reconcile in `nats_consumer`
reads FAILED rows too, through `failed_assignments_for_reservation`,
`failed_memberships_for_reservation`, and `failed_route_assignments_for_reservation`,
for its stale-build widening: FAILED intended-ACTIVE rows whose intent has gone join
the RELEASE side of the diff so a dead build is settled instead of being rebuilt
forever. Those three readers deliberately do NOT take the claim predicate. The
widening is a documented asymmetry that only holds while it sees every FAILED row:
the releases diff runs against ACTIVE plus FAILED intended-ACTIVE rows while the
builds diff stays ACTIVE-only, and hiding a claimed row from the releases side would
silently drop a row the reconcile is responsible for settling, in a pass that is
event-driven and may not come again. The retry channels are the only readers that
want "rows nobody else is driving", so they are the only ones that filter.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ClauseElement

from app.config import settings
from app.services.wiring_due import reservation_frozen

logger = logging.getLogger(__name__)


# Driver actions one L1 or L2 row's drive makes: the per-switch login, the row's own
# op, and the per-switch logout. The default claim budget is sized for this many.
ROW_DRIVER_ACTIONS = 3
# Of those, the login and the logout, which run before the row's claim and after the
# write that ends it.
_SWITCH_SESSION_ACTIONS = 2

# Issue #1482: an ALLOWANCE, not a measured bound, added per driver action to an L3
# pin's claim budget only, for the time each action spends outside its sandbox
# timeouts and backoff sleeps: the two execution-run writes around it, the worker
# thread hop, the sandbox's temp-file I/O, the child's fork and exec before the
# subprocess timer starts, and the kill and reap after a timeout. That time grows with
# the number of actions while the rounding slack does not, so a pin of many routes
# needs it; one second per action is far above what those steps take on a healthy
# host. L1 and L2 budgets do not include it.
L3_ACTION_UNTIMED_OVERHEAD_ALLOWANCE_MS = 1000


def install_ms_per_action() -> int:
    """The dependency install's share of one driver action's worst case, in whole
    milliseconds (issue #1495): DRIVER_PIP_INSTALL_TIMEOUT_SECONDS while
    ALLOW_DRIVER_PIP_INSTALL is on, read live, else 0.

    `_run_driver_with_retry` runs the install at most once per action, before its first
    attempt, so it is counted once per action, not once per attempt. It is counted for
    every action while the flag is on, whether or not the package needs an install:
    the budget does not know the package, and an action that installs nothing finishes
    early, which only leaves the claim longer than its drive."""
    from app.services.driver_sandbox import DRIVER_PIP_INSTALL_TIMEOUT_SECONDS

    if not settings.allow_driver_pip_install:
        return 0
    return DRIVER_PIP_INSTALL_TIMEOUT_SECONDS * 1000


def _worst_case_ms(driver_actions: int, extra_ms_per_action: int = 0) -> int:
    """The summed worst case of `driver_actions` actions, in whole milliseconds:
    the dependency install (`install_ms_per_action`), every attempt running to the
    sandbox timeout, every backoff sleep, plus `extra_ms_per_action` per action."""
    from app.services.nats_consumer import (
        WIRING_DRIVER_ATTEMPTS,
        WIRING_DRIVER_BACKOFF_FACTOR,
        WIRING_DRIVER_INITIAL_DELAY,
        WIRING_DRIVER_MAX_DELAY,
    )

    backoff_ms_per_action = 0
    delay = WIRING_DRIVER_INITIAL_DELAY
    for _ in range(max(0, WIRING_DRIVER_ATTEMPTS - 1)):
        backoff_ms_per_action += round(min(delay, WIRING_DRIVER_MAX_DELAY) * 1000)
        delay *= WIRING_DRIVER_BACKOFF_FACTOR

    per_action_ms = (
        install_ms_per_action()
        + WIRING_DRIVER_ATTEMPTS * max(1, settings.execution_timeout_seconds) * 1000
        + backoff_ms_per_action
        + extra_ms_per_action
    )
    return driver_actions * per_action_ms


def _next_whole_minute_after(total_ms: int) -> timedelta:
    return timedelta(minutes=total_ms // 60_000 + 1)


def claim_budget(driver_actions: int = ROW_DRIVER_ACTIONS) -> timedelta:
    """How long a drive of `driver_actions` driver actions may take, in whole minutes.

    Derived from the values that already bound one driver action's worst case; no
    new setting, deliberately (issue #817):

      - `nats_consumer.WIRING_DRIVER_ATTEMPTS` (3) sandbox attempts per driver
        action, each a driver child that `driver_sandbox.execute_driver_method`
        stops at `settings.execution_timeout_seconds` (30s).
      - The in-line backoff between attempts:
        `WIRING_DRIVER_INITIAL_DELAY` (0.2s) then doubled by
        `WIRING_DRIVER_BACKOFF_FACTOR`, capped at `WIRING_DRIVER_MAX_DELAY`, for
        `attempts - 1` sleeps per action.
      - With `ALLOW_DRIVER_PIP_INSTALL` on, the package's dependency install, which
        `_run_driver_with_retry` runs at most once per action before its first attempt,
        stopped at `driver_sandbox.DRIVER_PIP_INSTALL_TIMEOUT_SECONDS` (60s): 60s per
        action (`install_ms_per_action`, issue #1495). Off (the default), 0.

    So the bound is actions * (install + attempts * timeout + backoff), rounded UP to
    the next whole minute strictly after it. Rounding up is what keeps the expiry
    safely clear of a drive that is still running, and a whole-minute figure
    is the idiom of the health scheduler's flat five-minute CLAIM_WINDOW one layer
    up. Strictly after (issue #1482): a sum that is already a whole number of
    minutes gets the next minute, because a claim whose stamp equals the drive's end is
    reclaimable at that instant (`unclaimed` is `claimed_until <= now`). The sum is
    exact, in whole milliseconds, so no float error decides which minute that is. For
    one row (three actions) at any whole-second timeout the sum is never a whole number
    of minutes (it ends in .8 seconds), so the sum's round-up is the plain one it always
    was.

    A result is tried for up to `execution_service.RESULT_WRITE_WINDOW_SECONDS` (60s,
    CFG-EXEC-25) after its call, and the row stays claimed meanwhile. The sum has room
    for that in the login and logout it charges, unless the driver timeout is short, so
    the bound is never less than what the row is held for: every action but those two,
    each with its result's window. That is the larger of the two up to a timeout of 6s
    for one row and of 14s for an L2 add, with the install flag off; with it on, never.

    Time outside the sum, which this budget does not count: each action's time
    outside its sandbox timers (the run's insert, the worker thread hop, the
    sandbox's temp-file I/O, the child's fork and exec, the kill and reap after a
    timeout, and with the flag on the same steps of the install child and its worker
    thread hop), covered only by the rounding's slack. Before issue #1495 the install
    ran on every attempt and no budget counted it, so one action could spend 180s
    outside the sum and a one-row claim could expire mid-drive.

    The default, `ROW_DRIVER_ACTIONS` (3), is one L1 or L2 row: the per-switch
    `login`, the row's own connect/disconnect or add/remove op, and the per-switch
    `logout`. The login and logout are shared by every row on the switch, so charging
    all three to each row is deliberately generous. That is 3 * 3 * 30s = 270s plus
    1.8s of backoff, which rounds to 5 minutes at the default timeout; with the flag
    on, 3 * 60s more, 451.8s, which rounds to 8 minutes. An L3 pin
    drives more than one op under its one claim, so it is sized by
    `l3_pin_claim_budget` instead (issue #1482).

    A deployment that raises `execution_timeout_seconds` gets a proportionally
    longer budget for free, which is the point of deriving it rather than pinning it.
    """
    from app.services.execution_service import RESULT_WRITE_WINDOW_SECONDS

    held_actions = driver_actions - _SWITCH_SESSION_ACTIONS
    held_ms = _worst_case_ms(held_actions, RESULT_WRITE_WINDOW_SECONDS * 1000)
    return _next_whole_minute_after(max(_worst_case_ms(driver_actions), held_ms))


def l3_pin_claim_budget(route_operations: int) -> timedelta:
    """The claim budget of one L3 pin whose drive makes `route_operations` route calls.

    Issue #1482. An L3 row is a whole per-switch route pin, claimed once before the
    switch's login, and that one claim must outlive the whole drive: the login, every
    route operation (the residue removals and one call per route of the pin, or a
    reconcile's removals and additions), and the logout, `route_operations + 2`
    driver actions in all. The caller counts the exact sequence it is about to drive,
    before it claims.

    The budget is N = `route_operations + 2` actions' worst case (`claim_budget`'s
    sum) plus `L3_ACTION_UNTIMED_OVERHEAD_ALLOWANCE_MS` per action, rounded up to the
    next whole minute strictly after, and never shorter than the one-row budget
    (`claim_budget()`), so a pin of zero or one route operation keeps the budget it
    always had (5 minutes at the defaults). The guarantee: the claim outlives the drive
    as long as the time the drive spends outside its sandbox timers and backoff sleeps
    stays under N times the allowance plus the rounding slack (at least 0.4s at the
    default timeout, first at 129 route operations; at least 0.2s at any whole-second
    timeout), that is, under one second per action on average plus that slack. With
    `ALLOW_DRIVER_PIP_INSTALL` on, each action's sum includes its one dependency
    install (`install_ms_per_action`, issue #1495), and the time the install child
    spends outside its own timer is part of what the allowance covers.

    The window a run's result is tried for (CFG-EXEC-25) is not in the sum: a drive that
    comes within about a minute of this budget outlasts it when one result is tried for
    to the end.

    No cap, deliberately: a cap below the worst-case drive would let a second pass
    claim the pin while this one is still inside the driver, which is the double
    drive the claim exists to prevent. So a claim lasts at most one minute more than
    N actions' worst case plus N seconds, or the one-row budget if that is longer.
    What bounds `route_operations` is the per-switch route limit (issue #1493,
    `herd_common.l3_route_limit.MAX_ROUTES_PER_SWITCH`, 1,000): one provision
    configures at most that many routes. Only a retry pass claims (the reconcile's own
    drives, deltas included, take no claim), and it drives a provision (the residue
    removals, then its route set) or a deprovision (the row's recorded routes); the
    wiring_changed reconcile's stale park, made at the pin's own step, holds the pin
    for this budget of its recorded routes, a deprovision too (`park_hold_stamp`,
    issue #1823), while the terminal teardown holds it one switch's walk at a time
    (`switch_walk_budget`, renewed by `ParkHolds.renew`). So at
    the defaults a retry provision that removes nothing holds its claim at most 1,530
    minutes (about 25.5 hours), and one that removes a residue of 1,000 routes and
    configures a disjoint 1,000 at most 3,057 minutes (about 51 hours). Removals are not
    limited, since refusing one would leave routes installed, so a claimed drive that
    removes more is bounded only by what it removes: a FAILED pin's recorded routes,
    removed first as a provision's residue or whole by a deprovision, exceed the limit
    when the pin was stored before the limit existed, and can grow past it, since each
    failed provision records its own set plus the removals that did not confirm. At
    50,000 route operations the
    budget is 76,337 minutes, about 53 days. A holder that dies mid-drive leaves the pin
    unclaimable for at most its budget.
    """
    driver_actions = route_operations + 2
    sized = _next_whole_minute_after(
        _worst_case_ms(driver_actions, L3_ACTION_UNTIMED_OVERHEAD_ALLOWANCE_MS)
    )
    return max(sized, claim_budget())


def unclaimed(model, now: datetime):
    """The "no other channel is driving this row" predicate, for RETRY-ONLY selects.

    True for a row that was never claimed and for one whose claim has expired. See
    the module docstring for why the reconcile's stale-build widening readers must
    NOT carry this predicate.
    """
    return or_(model.claimed_until.is_(None), model.claimed_until <= now)


def switch_preparation_ms() -> int:
    """The worst case, in whole milliseconds, of what a wiring apply does for one switch
    before that switch's login (issue #1823): the switch read and the template read,
    each bounded by `wiring.upstream.INTERNAL_READ_DEADLINE_SECONDS`, and the driver
    load on a cache miss, whose download is bounded by
    `driver_loader.DRIVER_DOWNLOAD_DEADLINE_SECONDS` and whose config-schema run is one
    sandboxed driver action (counted as one action's worst case, `_worst_case_ms`, with
    the untimed-overhead allowance, which also covers the extraction, the validation,
    and the database reads around them)."""
    from app.services.driver_loader import DRIVER_DOWNLOAD_DEADLINE_SECONDS
    from app.services.wiring.upstream import INTERNAL_READ_DEADLINE_SECONDS

    reads_ms = round(2 * INTERNAL_READ_DEADLINE_SECONDS * 1000)
    download_ms = round(DRIVER_DOWNLOAD_DEADLINE_SECONDS * 1000)
    return reads_ms + download_ms + _worst_case_ms(1, L3_ACTION_UNTIMED_OVERHEAD_ALLOWANCE_MS)


def switch_walk_budget(driver_actions: int) -> timedelta:
    """The hold the terminal teardown keeps on the rows it parked and has not reached
    yet, for one switch of its walk (issue #1823).

    The teardown parks a layer's FAILED rows before any driver call of that layer
    (WIRE-TEARDOWN-6: a row a dying pass never reaches is then left in a shape the
    retry channels finish on a frozen reservation), and then drives the layer switch
    by switch. A hold sized for one row's drive (`claim_budget`) could lapse before
    the pass reaches a row on a late switch, and a hold sized for the whole layer
    leaves every row held for that long when the process dies. So the hold covers one
    switch at a time: the park's stamp is this budget for the layer's largest switch,
    and at the start of every switch the apply renews the stamps of the rows on that
    switch and the switches after it (`ParkHolds.renew`) to the renewal's time plus
    this budget for that switch.

    The budget is `driver_actions` driver actions (the switch's login, its removals
    and builds, its logout, `_worst_case_ms` each, with the untimed-overhead
    allowance `L3_ACTION_UNTIMED_OVERHEAD_ALLOWANCE_MS`) plus two switch preparations
    (`switch_preparation_ms`: this switch's reads and driver load, and the next
    switch's, so the stamp still stands while the next switch is prepared and
    renewed), rounded up to the next whole minute strictly after, and never shorter
    than the one-row budget (`claim_budget()`). At the defaults one switch with one
    row (three actions) is 13 minutes, one with 50 rows 88 minutes, and an L3 pin of
    1,000 routes 1,539 minutes (about 25.7 hours).

    What it costs: a process that dies mid-teardown leaves the rows it had not
    reached held for at most this budget of the switch it died on, counted from that
    switch's start (or the park's budget, when it died before its first switch), and
    the retry tick takes them only after that (a pass that ends any other way clears
    its holds at once, `ParkHolds.clear`). The bound holds as long as each action's
    time outside its timers stays inside the allowance, the same condition
    `l3_pin_claim_budget` states for a claim.
    """
    total_ms = (
        _worst_case_ms(driver_actions, L3_ACTION_UNTIMED_OVERHEAD_ALLOWANCE_MS)
        + 2 * switch_preparation_ms()
    )
    return max(_next_whole_minute_after(total_ms), claim_budget())


def claim_until(budget: timedelta, own: datetime | None = None) -> datetime:
    """When a claim of `budget` taken now ends, or `own`, the one the asking pass has on the row
    already, when that is later."""
    until = datetime.now(timezone.utc) + budget
    return in_utc(own) if claim_is_live(own, until) else until


def park_hold_stamp(
    current: datetime | None, budget: timedelta, now: datetime | None = None
) -> datetime | None:
    """The `claimed_until` a park writes for a pass that then drives the row's removal
    itself, with no claim (issues #1814 and #1823).

    The terminal teardown and the wiring_changed reconcile park a FAILED
    intended-ACTIVE row intended RELEASED and then drive its removal themselves, with
    no claim. A park that cleared the stamp left the row, for that whole drive,
    matching the retry tick's due select and the claim's compare-and-swap (status
    FAILED, unclaimed, release direction admitted), so the tick could drive the same
    removal at the same time. So the park keeps the row held: it answers now plus
    `budget` when the row is unclaimed (`current` null or not after `now`, the
    `unclaimed` predicate). The pass's release, or its key-based failure write, clears
    the stamp as every such write does (WIRE-CLAIM-2).

    A row another pass holds a live claim on (`current` after `now`) answers None.
    The L2 and L3 parks then clear that claim on a row still intended ACTIVE (a retry
    pass's build claim, as every park did before #1814; the teardown's L1 and L2 parks
    never meet one, since they run inside `write_guard` with an empty ledger), and leave a
    row already intended RELEASED as it is (another pass is driving that removal). The L1
    park leaves both as they are (issue #2283).

    The pass that wrote a hold also clears it when it ends, whether it returned or
    raised (`ParkHolds`), so a hold outlives its pass only when the process died first.

    SQLite drops the time zone a Postgres `timestamptz` keeps; both are UTC here.
    """
    now = now or datetime.now(timezone.utc)
    if claim_is_live(current, now):
        return None
    return now + budget


def claim_is_live(current: datetime | None, now: datetime | None = None) -> bool:
    """True when `current`, a row's `claimed_until`, is after `now`: another pass holds a
    live claim on the row. False for a row never claimed (null) and for one whose claim
    has expired, the rows the `unclaimed` predicate admits."""
    return current is not None and in_utc(current) > (now or datetime.now(timezone.utc))


def in_utc(stored: datetime) -> datetime:
    """A time read back from the database, with its zone: SQLite drops the one a Postgres
    `timestamptz` keeps, and both are UTC here."""
    return stored if stored.tzinfo is not None else stored.replace(tzinfo=timezone.utc)


class ParkHolds:
    """The holds one pass's parks wrote, so the pass can clear them (#1814, #1823).

    The passes that park a row and then drive its removal themselves, with no claim
    (the terminal teardown and the wiring_changed reconcile), hand this ledger to the
    parks (`park_stale_l1_build`, `park_stale_l2_build`, `park_stale_route_build`, as
    `hold`), which leave each row they park held (`park_hold_stamp`) and `record` the
    row and the exact stamp after their commit. One ledger serves the whole pass, every
    layer. The removal the pass then drives clears the stamp when it records its
    outcome, but a pass that ends early (an upstream read that raises and nacks the
    message, a cancellation) records no outcome for the rows it had not reached yet,
    and a release that matched nothing (another writer re-pointed the row) clears
    nothing. `clear` is run when the pass ends for any reason, success included
    (`park_holds_cleared_at_end`): each recorded row whose `claimed_until` is still
    exactly the stamp this pass wrote is set back to null, by one compare-and-swap
    UPDATE per row, so a stamp a later claim wrote after this pass's hold was cleared
    or had expired is left as it is. A row the pass no longer holds is never touched.

    The terminal teardown also keeps its holds alive one switch at a time (`renew`,
    issue #1823): each park records the row with its key (`key`, whose first element
    is the row's switch id), and at the start of every switch the apply renews the
    rows of that switch and the switches after it. A renewal is a compare-and-swap on
    the stamp this pass last wrote, so it never extends or overwrites a stamp another
    pass wrote; a row whose renewal matches nothing is no longer this pass's, is
    dropped from `held`, and its key joins `lost`, which the apply reads at the row's
    own step (`is_lost`) to drive and write nothing for it.

    `opposed` is the rows a save left to another pass that was driving them to something else
    than the fork asks for (WIRE-STEP-2): building a line it no longer asks for, removing one it
    asks for, or connecting another pair on a port of one. The reconcile stamps no version while
    there is one (`nats_consumer.WiringPairHeld`).

    The claim of a step the pass has started (`wiring_step.commit_start`) is recorded here too
    (`driven`). It ends with the step's record, so a pass that returned has none left. One that
    raised has: its call is over and its outcome is not recorded, so `clear` ends the claim and
    another pass may act on the row at once. One that was cancelled keeps it, since the call may
    still be running on its worker thread.
    """

    def __init__(self) -> None:
        self.held: list[tuple[type, uuid.UUID, datetime]] = []
        self.keys: dict[tuple[type, uuid.UUID], tuple] = {}
        self.lost: set[tuple[type, tuple]] = set()
        self.opposed: set[tuple] = set()
        self.driven: set[tuple[type, uuid.UUID]] = set()

    def record(self, model, row_id: uuid.UUID, stamp: datetime, key: tuple | None = None) -> None:
        """Remember a hold a park of this pass committed on `row_id`, with the row's
        key as the apply keys its work (L1: switch id and canonical pair; L2: switch
        id, port, and allocation id; L3: switch id and row id). A second record of the
        same row replaces the first: only the latest stamp is this pass's."""
        self.held = [entry for entry in self.held if (entry[0], entry[1]) != (model, row_id)]
        self.held.append((model, row_id, stamp))
        if key is not None:
            self.keys[(model, row_id)] = key

    def stamp_of(self, model, key: tuple) -> datetime | None:
        """The stamp this pass last wrote on the row of `key`; None when it holds no such row."""
        held = (s for m, row_id, s in self.held if m is model and self.keys.get((m, row_id)) == key)
        return next(held, None)

    def is_lost(self, model, key: tuple) -> bool:
        """True when a renewal found the row of `key` no longer held by this pass."""
        return (model, key) in self.lost

    async def renew(
        self, get_db_session, model, switch_ids: Iterable[str], budget: timedelta
    ) -> None:
        """Renew the holds of `model`'s rows on `switch_ids` (issue #1823).

        Called by the apply at the start of a switch with that switch and every switch
        it has not started yet, so only rows the pass has not reached are renewed. Each
        such row's `claimed_until` is set to now plus `budget` by one compare-and-swap
        UPDATE on the stamp this pass last wrote for it, all in one transaction, and the
        ledger takes the new stamp right after the commit, before the session closes (so
        `clear` then matches it, even when closing the session raises). A row
        whose UPDATE matches nothing (its hold expired and another pass claimed or
        parked it, or a writer cleared or replaced the stamp) is no longer this pass's:
        it is dropped from `held` and its key joins `lost`, and the apply drives and
        writes nothing for it. A database error propagates (the pass then ends and its
        clear runs); the ledger is left as it was, matching the rolled-back rows.
        """
        wanted = set(switch_ids)
        targets = [
            (row_id, stamp)
            for entry_model, row_id, stamp in self.held
            if entry_model is model
            and (key := self.keys.get((model, row_id))) is not None
            and key[0] in wanted
        ]
        if not targets:
            return
        renewed_to = datetime.now(timezone.utc) + budget
        renewed: set[uuid.UUID] = set()
        async with get_db_session() as db:
            for row_id, stamp in targets:
                result = await db.execute(
                    update(model)
                    .where(model.id == row_id, model.claimed_until == stamp)
                    .values(claimed_until=renewed_to)
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount:
                    renewed.add(row_id)
            await db.commit()
            # The ledger takes the committed stamps before the session's exit, which can
            # still raise (a cancellation while the session closes): `clear` must match
            # what the database now holds, or the rows stay held one switch's walk.
            lost = {row_id for row_id, _stamp in targets} - renewed
            self.held = [
                (
                    entry_model,
                    row_id,
                    renewed_to if entry_model is model and row_id in renewed else stamp,
                )
                for entry_model, row_id, stamp in self.held
                if not (entry_model is model and row_id in lost)
            ]
            for row_id in lost:
                self.lost.add((model, self.keys[(model, row_id)]))
        for row_id in lost:
            logger.info(
                "wiring pass: row %s of %s is no longer held by this pass; not driving it "
                "(issue #1823)",
                row_id,
                model.__tablename__,
                extra={"action": "park_hold_renewal_lost"},
            )

    async def clear(self, get_db_session, *, raised: bool = False) -> int:
        """Set each recorded row's `claimed_until` back to null where it is still this
        pass's stamp; answer how many rows were cleared. The claims of started steps are left
        alone unless the pass `raised` (see the class docstring).

        Never raises an Exception: the pass is ending, often with an exception of its
        own that must not be replaced, and a hold this cannot clear still expires by
        time. A failure is logged once, with the action `park_hold_clear_failed` and
        the class name only. A cancellation of the clear itself propagates.
        """
        left = [
            (model, row_id, stamp)
            for model, row_id, stamp in self.held
            if raised or (model, row_id) not in self.driven
        ]
        if not left:
            return 0
        cleared = 0
        try:
            async with get_db_session() as db:
                for model, row_id, stamp in left:
                    result = await db.execute(
                        update(model)
                        .where(model.id == row_id, model.claimed_until == stamp)
                        .values(claimed_until=None)
                        .execution_options(synchronize_session=False)
                    )
                    cleared += result.rowcount or 0
                await db.commit()
        except Exception as exc:
            logger.error(
                "wiring pass: could not clear the holds its parks wrote on %d wiring "
                "rows (%s); each expires by time (issues #1814, #1823)",
                len(left),
                type(exc).__name__,
                extra={
                    "action": "park_hold_clear_failed",
                    "error_class": type(exc).__name__,
                },
            )
            return 0
        return cleared


def held_by_another_pass(row, key: tuple, holds: ParkHolds | None) -> bool:
    """Whether another pass holds `row`: its claim is live and is not the hold the asking pass
    wrote, which `holds` has under `key`."""
    own = holds.stamp_of(type(row), key) if holds is not None else None
    return claim_is_live(row.claimed_until) and not same_instant(row.claimed_until, own)


@asynccontextmanager
async def park_holds_cleared_at_end(get_db_session) -> AsyncIterator[ParkHolds]:
    """One pass's `ParkHolds`, cleared when the pass ends (issues #1814, #1823).

    Yields a fresh ledger for the body (the terminal teardown's three layers, or the
    wiring_changed reconcile's three layers) and runs `ParkHolds.clear` when the body
    returns, raises an Exception (an upstream failure that nacks the message), or is
    cancelled; the exception or cancellation then goes on unchanged. GeneratorExit,
    KeyboardInterrupt, and SystemExit run no clear (the coroutine is being closed or
    the process is ending; nothing may be awaited), so their holds expire by time, as a
    dead process's do.
    """
    holds = ParkHolds()
    try:
        yield holds
    except (Exception, asyncio.CancelledError) as exc:
        await holds.clear(get_db_session, raised=isinstance(exc, Exception))
        raise
    await holds.clear(get_db_session)


class RemovalParks:
    """The rows one pass parks immediately before it drives their removal (#1823).

    The wiring_changed reconcile's stale-build settlement (WIRE-STALE-1 to
    WIRE-STALE-3) parks a FAILED intended-ACTIVE row whose intent is gone intended
    RELEASED and then removes it itself, with no claim. Parked at the start of the pass,
    the row was due for the retry tick (attempts 0, unclaimed, release direction) for
    as long as the pass spent on the switches ahead of it. So the reconcile only
    `plan`s the row here, keyed as the apply keys its work (L1: switch id and
    canonical pair; L2: switch id, port, and allocation id; L3: switch id), and the
    shared apply (`_apply_wiring_pairs`, `_apply_l2_memberships`, `_apply_l3_adjacency`)
    calls `park` at the row's own step: on L1 and L2 right before the row's removal
    gate on its switch (after the switch's login and any earlier removal on it; on an
    undrivable switch or a failed login, right before the failure write), on L3 right
    after the switch's driver load, before its login. The park writes the hold
    (`park_hold_stamp`, one row's budget: `claim_budget()`, an L3 pin's
    `l3_pin_claim_budget` of its routes) into the pass's `ParkHolds`, so the hold
    starts at the row's own drive and lasts until its release or failure write, or
    until the pass ends (the ledger's clear), or, when the process dies, one row's
    budget.

    `park` answers the row the apply then removes, or None when the row must not be
    removed by this pass: it is gone or RELEASED, or it is already intended RELEASED
    under another pass's live claim (L1 and L2), or still intended ACTIVE under one (L1,
    `ParkHolds.opposed`), or FAILED and no longer intended ACTIVE (L3). A row answered None
    is added to `declined`, and the apply drives nothing and writes nothing for it. A row
    that has become ACTIVE since the reconcile read it (a retry that read the intent
    before the save built it meanwhile) is answered as it is, not parked and not held, and
    the apply removes it through its ordinary release gate, as before #1823: no retry
    channel selects or claims an ACTIVE row (both require FAILED), so it needs no hold.
    `park` is called once per planned key.
    """

    def __init__(self, park, reason: str, holds: ParkHolds) -> None:
        self._park = park
        self.reason = reason
        self.holds = holds
        self.rows: dict = {}
        self.declined: set = set()

    def plan(self, key, row_id: uuid.UUID) -> None:
        """Park `row_id` when the apply reaches `key`."""
        self.rows[key] = row_id

    def planned(self, key) -> bool:
        return key in self.rows

    async def park(self, db: AsyncSession, key):
        """Park and hold the row planned for `key` in `db`; answer it, or None."""
        row_id = self.rows.pop(key)
        parked = await self._park(db, row_id, self.reason, hold=self.holds)
        if parked is None or parked.status not in ("FAILED", "ACTIVE"):
            self.declined.add(key)
            return None
        return parked


async def park_planned(
    parks: RemovalParks | None,
    db: AsyncSession,
    key,
    *,
    holds: ParkHolds | None = None,
    model=None,
) -> bool:
    """The apply's step for one removal (#1823): True when it may go on, having parked
    the row first if `parks` plans one for `key`; False when the planned park was
    declined, or when `holds` (the terminal teardown's ledger) lost the row of `key`
    to another pass at a renewal (`ParkHolds.is_lost`), so the apply drives and writes
    nothing for it. True when nothing is planned or lost for `key` (every other
    removal, and every caller that passes neither)."""
    if holds is not None and holds.is_lost(model, key):
        return False
    if parks is None or not parks.planned(key):
        return True
    return await parks.park(db, key) is not None


def direction_admits(model, intended: str):
    """SQL: a retry pass may claim, or record a failure on, this row in `intended`.

    Issue #1496. True when the row's `intended` equals the direction, and, for the
    RELEASED direction only, also when the row's reservation is frozen: a frozen
    reservation's wiring only ever leaves (no retry drives its build rows), so a
    release refused there would strand the row. The BUILD direction never gets this
    exception.

    What an admitted frozen release drives is the content the pass planned from its
    earlier read, not the row's current content. For L1 (one wire per row) that settles
    the row. For L3 and L2 it does not cover content a writer that does not compare
    direction added in the window: a key-based failure write that recorded a newer
    route (L3) or re-pointed the allocation (L2) after the pass planned its release is
    neither driven nor kept in the record (the release flip, or an admitted release
    failure write with the pass's own routes, overwrites it), exactly as on main. That
    is the stale-content window issue #1481 tracks.

    The frozen fact is a correlated EXISTS over `reservation_wiring_state`
    (`wiring_due.reservation_frozen`), evaluated inside the caller's own statement,
    so no caller passes it and it is never older than that statement's snapshot.
    Freezing is forward-only (`freeze_reservation_wiring` is the only writer of
    `frozen` and only sets it true; `stamp_last_applied` never clears it, WIRE-ORDER-1,
    WIRE-FREEZE-1), so the one way the read can be out of date is a freeze that
    commits after that snapshot, including one that commits while the statement waits
    on the row's lock (the re-check after the wait sees the row's new version, not the
    new freeze). It reads as not frozen, and the release is refused like any other
    mismatch. That is safe for exclusion (it never drives), but on a frozen reservation
    a refusal is the unsettled case: the row is left FAILED intended ACTIVE, which no
    retry drives. The terminal teardown's read of FAILED rows parks and removes it on
    every layer (L3 since issue #1001, L1 and L2 since issue #1501), unless the flip
    to intended ACTIVE landed after that read, and except an L1 or L2 row with a
    pinned reason or under another pass's live claim, an L1 or L2 row whose key (and,
    on L2, allocation) also has an ACTIVE row; and an L3 holder's
    partial-failure write can land over a pin the teardown parked (WIRE-TEARDOWN-6).
    A key-based build failure written after the freeze no longer makes that flip
    (issue #1501: it records intended RELEASED on a frozen reservation), and one that
    read the reservation as not frozen commits before the freeze (`hold_wiring_state`).
    """
    if intended == "RELEASED":
        return or_(model.intended == "RELEASED", reservation_frozen(model))
    return model.intended == intended


def direction_guarded_values(model, values: dict, intended: str) -> dict:
    """Wrap each value of a row-id failure write in `CASE WHEN direction_admits THEN
    value ELSE column END` (issue #1496). Python values are bound with their column's
    type.

    What each part does. The CASE on `intended` is what tells an admitted write from a
    refused one inside the same statement: the writer returns `intended`, which equals
    the direction it records only when the write was admitted. What leaves a refused
    write's values as they were is the writer's rollback, before it returns. The CASE
    on the other columns is a second line behind that rollback; no test can tell it
    from a plain value while the rollback is there.
    """
    admits = direction_admits(model, intended)
    guarded = {}
    for name, value in values.items():
        column = getattr(model, name)
        if not isinstance(value, ClauseElement):
            value = literal(value, type_=column.type)
        guarded[name] = case((admits, value), else_=column)
    return guarded


def same_instant(stored: datetime | None, stamp: datetime | None) -> bool:
    """True when a `claimed_until` read back from the database is `stamp`; False when either
    is None."""
    return stored is not None and stamp is not None and in_utc(stored) == in_utc(stamp)


async def claimable_row_ids(
    db: AsyncSession,
    model,
    row_ids: Iterable[uuid.UUID],
    now: datetime | None = None,
) -> set[uuid.UUID]:
    """Which of these rows are still FAILED and free to claim, RETRY-ONLY reader.

    The manual channel's pre-drive filter: it loads its FAILED rows through the
    unfiltered per-reservation readers (so it can still REPORT every row, including
    ones it will not drive), then asks this which of them it may actually claim.
    Rows missing from the answer are reported `in_progress` without a driver call,
    because an omitted row would read to the caller as already fixed.

    FOR UPDATE SKIP LOCKED, the health scheduler's `_due_rows` idiom: a row another
    channel is mid-claim on is skipped rather than waited on. SQLite ignores FOR
    UPDATE, so `claim_row`'s conditional UPDATE is the real race guard on every
    dialect and this is an optimization, not the correctness boundary.
    """
    ids = list(row_ids)
    if not ids:
        return set()
    now = now or datetime.now(timezone.utc)
    result = await db.execute(
        select(model.id)
        .where(model.id.in_(ids), model.status == "FAILED", unclaimed(model, now))
        .with_for_update(skip_locked=True)
    )
    return set(result.scalars().all())


class WiringRowClaims:
    """The per-row claims one retry pass took, and the rows it could not claim or write.

    One instance is created per retry pass and handed to the shared applies, which
    call `claim` immediately before each retried row's own driver call (an L3 pin
    once, before its switch's login, with a budget sized for its whole drive). `held` maps
    each row this pass claimed to the exact `claimed_until` stamp the claim wrote, so
    whether the pass STILL holds a row is judged by the database (the row's stamp is
    still this one), never by in-process belief: a claim that expired and was taken by
    another pass no longer matches (issue #1479). The caller reads `lost` afterwards to
    report those rows `in_progress` instead of `still_failed`: the row is not a
    failure, it is somebody else's work in flight. A row joins `lost` when its claim
    is lost and when a write this pass attempted on it is refused by
    `claim_write_clauses` (directly, or through `write_guard`).

    `wrong_direction` (issue #1496) holds the rows whose claim, or whose failure write
    by row id on a row this pass does not hold, was refused because the direction is
    not admitted (`direction_admits`). Such a row is not another pass's work in flight,
    so it is kept out of `lost` and the pass reads it back by its status:
    `still_failed` while it is FAILED. A later pass retries it in the direction it then
    intends, except a FAILED intended-ACTIVE row on a frozen reservation, which no
    retry drives (as on main).

    `superseded` holds the release rows the pass settled with no driver call once it had
    claimed them (`wiring_step._is_settled_under_the_claim`, WIRE-LEDGER-16); the read-back
    reports them `superseded`.

    `left_by_error` (issue #2232) holds the rows still as loaded after their reservation's
    L2 apply raised anything but a TransientUpstreamError; the tick reports their number.

    Every pass claims the row of each change it makes, the ordinary consumer path in the write
    that starts it (`wiring_step`, WIRE-STEP-1), and no pass but the holder writes, parks, or
    releases that row while the claim is live (WIRE-STEP-2): the key-based writers of the three
    layers and the stale parks leave it, and the terminal teardown changes its direction alone.
    See `claim_write_clauses` for the writes by row id.
    """

    def __init__(self, budget: timedelta | None = None) -> None:
        self.budget = budget if budget is not None else claim_budget()
        self.held: dict[uuid.UUID, datetime] = {}
        # The direction each held row was claimed for (issue #1496).
        self.held_direction: dict[uuid.UUID, str] = {}
        self.lost: set[uuid.UUID] = set()
        self.wrong_direction: set[uuid.UUID] = set()
        # Release rows settled with no driver call at their own step (WIRE-LEDGER-16).
        self.superseded: set[uuid.UUID] = set()
        # Rows left as loaded by an L2 apply that raised (WIRE-RETRY-26).
        self.left_by_error: set[uuid.UUID] = set()

    async def claim(
        self,
        db: AsyncSession,
        model,
        row_id: uuid.UUID | None,
        *,
        intended: str,
        budget: timedelta | None = None,
    ) -> bool:
        """Claim one row for this pass's driver call. True iff we may drive it.

        `intended` is the direction the call site is about to drive: "ACTIVE" for
        connect_ports, add_to_vlan, or an L3 provision; "RELEASED" for
        disconnect_ports, remove_from_vlan, or an L3 deprovision. The claim is one
        UPDATE matching the row id, status FAILED, and an unclaimed stamp, which
        writes the stamp only when `direction_admits(model, intended)` holds (the
        row's `intended` equals this direction, or this direction is RELEASED and the
        row's reservation is frozen) and returns the row's `claimed_until` (issue
        #1496). So:

          - no row returned: the claim is lost (another pass holds the row, or it is
            no longer FAILED, or it is gone); the row joins `lost`;
          - a row returned with a stamp other than this claim's: the direction is not
            admitted, no value on the row changes (the stamp is written back as it
            was), no driver call follows, and the row joins `wrong_direction`, not
            `lost`;
          - a row returned with this claim's stamp: the row joins `held`.

        The direction compare and the stamp are one statement, so no writer can
        change `intended` between them, and the classification comes from the same
        statement: there is no window in which the two refusals can be told apart
        wrongly.

        `row_id` None means the caller is not a retry channel (no row identity to
        claim), which is always drivable: the reconcile path. A row already claimed
        by THIS pass is answered without a second UPDATE, from the direction it was
        claimed for: the same direction is drivable, so a row driven twice inside one
        apply (it cannot happen today, but nothing enforces that) never loses its own
        claim; the other direction is refused into `wrong_direction` with no write.
        A pass reaches a held row in the other direction only when it loaded two FAILED
        rows of one reservation with the same key, one per direction: the retry maps
        the key to one row id, and the release-before-build apply reaches that id in
        both directions. The ledger's keyed writers update an existing non-RELEASED
        row for a key rather than insert a second, so that is not expected. The row's
        current `intended` is not re-read for a held row: the claim compared it
        atomically, and while this pass holds the row only a writer that never claims
        (the reconcile, issue #1481) can change it.

        `budget`, when given, replaces this pass's `self.budget` for this one claim:
        the stamp written is now plus `budget`. The L3 apply passes it, sized by
        `l3_pin_claim_budget` from the pin's drive sequence (issue #1482); the L1 apply and
        an L2 remove claim with `self.budget`. A row this pass already holds is
        answered without a write, so a later, larger `budget` for it is not
        applied: its stamp stays the one the first claim wrote.

        An L2 join is claimed by its start instead, in the write that names its allocation
        (`l2_join_start.start_l2_join`), so on L2 this takes removals only.
        """
        if intended not in ("ACTIVE", "RELEASED"):
            raise ValueError(f"claim direction must be ACTIVE or RELEASED, got {intended!r}")
        if row_id is None:
            return True
        if row_id in self.held:
            if self.held_direction.get(row_id) == intended:
                return True
            self.refuse_wrong_direction(model, row_id, intended)
            return False
        now = datetime.now(timezone.utc)
        stamp = now + (budget if budget is not None else self.budget)
        result = await db.execute(
            update(model)
            .where(
                model.id == row_id,
                model.status == "FAILED",
                unclaimed(model, now),
            )
            .values(
                claimed_until=case(
                    (
                        direction_admits(model, intended),
                        literal(stamp, type_=model.claimed_until.type),
                    ),
                    else_=model.claimed_until,
                )
            )
            .returning(model.claimed_until)
            .execution_options(synchronize_session=False)
        )
        found = result.first()
        await db.commit()
        if found is None:
            self.lost.add(row_id)
            logger.info(
                "wiring retry: row %s of %s is claimed by another channel (or no longer "
                "FAILED); not driving it this pass (issue #817)",
                row_id,
                model.__tablename__,
            )
            return False
        # The row was unclaimed (null or a past stamp) and this stamp is in the future,
        # so the returned stamp equals this one exactly when the CASE wrote it.
        if not same_instant(found[0], stamp):
            self.refuse_wrong_direction(model, row_id, intended)
            return False
        self.hold(row_id, stamp, intended)
        return True

    def hold(self, row_id: uuid.UUID, stamp: datetime, intended: str) -> None:
        """Remember a claim this pass committed on `row_id`: by `claim`, or with the write of
        an L2 join's start (`l2_join_start`), which stamps the row itself."""
        self.held[row_id] = stamp
        self.held_direction[row_id] = intended

    async def give_back(self, db: AsyncSession, model, row_id: uuid.UUID) -> None:
        """End a claim this pass took and will not drive under, because another pass is driving
        the port the other way (`l2_port_drive.another_pass_drives`). The row joins `lost`: a
        later pass drives it."""
        stamp = self.held.pop(row_id)
        del self.held_direction[row_id]
        await db.execute(
            update(model)
            .where(model.id == row_id, model.claimed_until == stamp)
            .values(claimed_until=None)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        self.lost.add(row_id)

    def refuse_wrong_direction(self, model, row_id: uuid.UUID, intended: str) -> None:
        """Record a claim or a failure write refused for its direction (issue #1496)."""
        self.wrong_direction.add(row_id)
        logger.info(
            "wiring retry: row %s of %s no longer intends %s; not driving it in that "
            "direction this pass (issue #1496)",
            row_id,
            model.__tablename__,
            intended,
        )


def claim_write_clauses(
    model,
    row_id: uuid.UUID,
    claims: WiringRowClaims | None,
    *,
    holder_or_unclaimed: bool = False,
) -> list:
    """The claim condition of a retry pass's failure writes and settles.

    Issue #1479: a failure write or a settle made by a retry pass (tick or manual) never
    changes or frees a row another pass holds, judged by the database. The pass hands
    over its ledger:

      - a row in `claims.held` is written only while its `claimed_until` still equals
        the stamp this pass's claim wrote (a claim that expired and was taken over by
        another pass no longer matches, so the stale holder is refused);
      - any other row, and every row when `claims` is None, is written only while it
        is unclaimed (`claimed_until` null or in the past).

    The failure writes by row id (`record_l1_failed`, `record_l2_failed`,
    `record_route_failed` given `row_id`) add these clauses to their own single
    `UPDATE`, so the check adds no query. The settles a retry pass makes on rows it
    loaded but never claimed (the stale parks, the supersession releases, the
    nil-allocation and unapplied-pin releases) go through `write_guard`, which locks
    the row under the same clauses first. A refused write changes nothing and adds the
    row to `claims.lost`.

    `holder_or_unclaimed` is the one exception, used only by the L3 holder's write
    after a switch whose route calls partly failed: those calls may have configured
    routes only that write records (#1001), so it is refused only while ANOTHER retry
    pass holds a live claim, and otherwise lands as on main even when a writer that
    does not claim (the reconcile, a teardown park) cleared this pass's stamp.

    Not covered, by design: the reconcile's writes (`claims` is never passed on that
    path), a retry holder's success and release flips (they are unconditional, as on
    main, issue #1481; an L2 join's flip compares the direction of the retry's own row,
    not the claim, `record_l2_membership_active`), and an ACTIVE row (a claim is only
    ever taken on a FAILED row, and every flip out of FAILED clears it, so no ACTIVE row
    is held).
    """
    now = datetime.now(timezone.utc)
    if claims is not None:
        stamp = claims.held.get(row_id)
        if stamp is not None and holder_or_unclaimed:
            return [or_(model.claimed_until == stamp, unclaimed(model, now))]
        if stamp is not None:
            return [model.claimed_until == stamp]
    return [unclaimed(model, now)]


@asynccontextmanager
async def write_guard(
    db: AsyncSession, model, row_id: uuid.UUID | None, claims: WiringRowClaims | None, *, read=None
) -> AsyncIterator[bool]:
    """Lock a row for a retry pass's settle, or refuse it; yields True iff it may write.

    `read` is the row as the pass loaded it, given by `settle_guard`.

    With `claims` None (the reconcile) or no row identity this does nothing and yields
    True, so the reconcile's writes are untouched. Otherwise it runs `SELECT id ... WHERE
    id AND claim_write_clauses(...) FOR UPDATE` in `db`'s transaction: a match locks the
    row, so no other pass can claim it between this check and the write the caller
    makes in the same session; no match adds the row to `claims.lost` and yields False.
    The transaction is committed on exit, which releases the lock even when the body
    wrote nothing; on an exception it is rolled back and the exception propagates. The
    writer called inside must use `db` and must not roll back before it writes. SQLite
    ignores FOR UPDATE; there the check and the write simply run back to back on one
    connection.
    """
    if claims is None or row_id is None:
        yield True
        return
    found = (
        await db.execute(
            select(model.revision)
            .where(model.id == row_id, *claim_write_clauses(model, row_id, claims))
            .with_for_update()
        )
    ).first()
    if found is None:
        claims.lost.add(row_id)
        logger.info(
            "wiring retry: write to row %s of %s refused: another pass holds its drive "
            "claim, or the row is gone (issue #1479)",
            row_id,
            model.__tablename__,
        )
    as_read = found is not None and (read is None or found.revision == read.revision)
    if found is not None and not as_read:
        logger.info(
            "wiring retry: row %s of %s was written since this pass read it; it is left for a "
            "later pass",
            row_id,
            model.__tablename__,
            extra={"action": "wiring_row_written_since_read"},
        )
    try:
        yield as_read
    except BaseException:
        await db.rollback()
        raise
    await db.commit()


def settle_guard(db: AsyncSession, row, claims: WiringRowClaims):
    """`write_guard` for a settle that judges `row`, as this pass loaded it, by what the pass
    read since: a build its fork does not ask for, a refused join, or a release another row
    supersedes. The three layers settle through this one function.

    The row must be the one loaded still, by its `revision`, which every write raises
    (WIRE-CLAIM-12, issue #2577). One written since is left as it is, also when it holds the
    same values again: a save that read a newer fork may have written it, and it is then the
    only record of what that save wants. Such a row does not join `claims.lost`, since no pass
    holds it: it reads back by its status, and a later pass judges it with what it reads
    then."""
    return write_guard(db, type(row), row.id, claims, read=row)
