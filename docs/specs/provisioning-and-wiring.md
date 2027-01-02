# Provisioning and wiring specification

| | |
|---|---|
| Area prefix | `WIRE` (used in rule identifiers, for example `WIRE-ORDER-1`) |
| Last full review | 2026-10-05 |
| Owning services | execution (`services/execution/`) |
| Other services involved | reservations (stages the events, answers the corroboration check, proxies the user routes), cabling (the fork's intended wiring and routing intent, fabric lookup), inventory (switch devices, templates, config versions, driver packages), the driver packages run in execution's sandbox |
| Design records | [ADR 0006](../design/0006-fork-reconcile-and-as-built.md), [ADR 0007](../design/0007-connection-driven-reconcile.md), [ADR 0009](../design/0009-l2-l3-connection-driven-reconcile.md), [ADR 0014](../design/0014-first-class-layer-3-routing.md), [ADR 0018](../design/0018-reconcile-respects-the-drive-claim.md) (Proposed) |
| Related guides | [ARCHITECTURE.md](../ARCHITECTURE.md), [DRIVERS.md](../DRIVERS.md), [OPERATIONS.md](../OPERATIONS.md) (DLQ inspection and replay), [ENV_VARS.md](../ENV_VARS.md), [ROLES.md](../ROLES.md), [USER_GUIDE.md](../USER_GUIDE.md) |

All service paths below are the execution service's own paths. Users never call them
directly: reservations proxies the wiring status and retry routes (`reservations.md`,
RES-FORK-18).

## 1. Purpose

A reservation's topology says which devices should be cabled together, which VLANs
their switch ports should join, and which routes the layer 3 switches should carry.
This area turns that intent into device state: it drives the layer 1 matrix switches,
layer 2 switches, and layer 3 switches through their drivers, records in three ledgers
exactly what each switch confirmed, retries what failed, and removes everything it
applied when the reservation ends. It does not decide what the wiring should be (the
fork in cabling does, `topology.md`), does not change reservation status
(`reservations.md`), and does not create virtual instances (`dynamic-resources.md`).

## 2. Actors and permissions

Execution's wiring status and retry routes are internal; their user-facing gate is
reservations' owner-or-admin check (RES-FORK-4). The two wiring routes execution serves to
users are the admin re-drive of pinned release rows (WIRE-RETRY-21 to WIRE-RETRY-24) and
the admin's settle of one row by hand (WIRE-RETRY-27 to WIRE-RETRY-31), gated by execution
itself. The endpoint matrix is in [ROLES.md](../ROLES.md).

| Actor | May | May not |
|---|---|---|
| User | Read the wiring status of their own reservation and retry its failed rows, through reservations' proxy | Call execution's internal routes; retry a reservation that is still `PENDING` or `PENDING_PROVISION` (refused by reservations) |
| Admin | The same for any reservation, through the proxy; re-drive an ended reservation's pinned release rows (`POST /reservations/{id}/wiring/redrive-pinned-releases`, WIRE-RETRY-21); settle one of its FAILED rows by hand (WIRE-RETRY-27) | Call execution's internal routes |
| Superadmin | Same as admin | Same as admin |
| Another service (internal token) | Reservations: read the layered wiring status and trigger a manual retry (section 7) | Anything else in this area; there is no internal write route besides retry |
| The NATS consumer (no user) | Apply `reservation.wiring_changed`, tear down on terminal events; every wiring driver run it makes is attributed to the nil UUID with initiator `wiring` (WIRE-DRIVER-5, CFG-RUN-10); its dynamic-instance recipe steps run as the event's user, the reservation owner, with the hypervisor as device and initiator `dynamic_instance` (DYN-DESTROY-16) | Act on an event reservations does not corroborate (WIRE-GATE-2) |

## 3. Concepts and data

| Concept | Meaning | Owner | Stored in |
|---|---|---|---|
| Intended wiring | The fork's recorded L1 hops (`device_a_id`, `port_a`, `device_b_id`, `port_b`, `physical_connection_id`, `edge_key`) plus its resolved L3 routing intent; read from cabling on every apply, never stored here | cabling | cabling's fork tables (`topology.md`) |
| Hop | One recorded physical cable segment between two device ports | cabling | cabling's `fork_connections` |
| L1 cross-connect assignment | One switch port pair this reservation asked a matrix switch to connect. `reservation_id` and `switch_device_id` are bare ids, no foreign key | execution | `l1_connection_assignments` (`L1ConnectionAssignment` in `services/execution/app/models/l1_connection_assignment.py`) |
| L2 membership | One (switch, port) this reservation put into its fabric VLAN | execution | `l2_port_assignments` (`L2PortAssignment`) |
| VLAN allocation | The VLAN number one reservation uses in one fabric, plus the switches the VLAN must be defined on, has been defined on, and was created on by HERD's own `create_vlan` (as opposed to found already present), until when a released one's number is held for its deletes (`number_held_until`, WIRE-VLAN-14), and what is known of each create it is still owed (`define_records`, WIRE-VLAN-15) | execution | `vlan_assignments` (`VlanAssignment`); `fabric_id` comes from cabling, bare id, and is the component key at creation time only (WIRE-VLAN-2) |
| L3 route pin | The route list this reservation installed on one L3 switch | execution | `route_assignments` (`RouteAssignment`) |
| Assignment row fields | `status` (ACTIVE, FAILED, RELEASED), `intended` (ACTIVE or RELEASED: the direction the last write attempted), `attempts`, `last_error`, `claimed_until`, `created_at`, `released_at`, `revision` (raised by every `UPDATE`, WIRE-CLAIM-12) | execution | the three ledger tables |
| Wiring state | Per reservation: the last fork version applied, whether wiring is frozen, and when it was frozen (`frozen_at`, since #1501; NULL on a row frozen before the column existed) | execution | `reservation_wiring_state` (`ReservationWiringState`) |
| Execution run | The audit row of one driver action | execution | `execution_runs` (`operations-and-observability.md`) |
| Fabric | The connected component of the cabling graph a switch belongs to, transit included, as cabling computes it on the current graph | cabling | cabling (`GET /fabric/internal`) |
| Switch config version | The latest stored config of an L3 switch (interfaces, virtual routers, routes) | inventory | inventory (`device-configuration.md`) |

## 4. State model

Four small state machines live here. Only this section states their transitions.

**Statuses: assignment row (all three ledgers).**

- `ACTIVE`: the switch confirmed the change; this reservation holds it.
- `FAILED`: a change is not confirmed. `intended` says which way: `ACTIVE` means a build
  that did not land, `RELEASED` a removal that did not land. Under a live claim the change has
  not failed: a pass is asking the switch for it, or is about to (a started step,
  WIRE-STEP-1).
- `RELEASED`: removed and confirmed, or settled without a driver call (by an admin too,
  WIRE-RETRY-27). Final.

**Transitions: assignment row.**

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | `ACTIVE` | `record_l1_connect`, `record_l2_membership_active`, `record_route_active` after a successful build | wiring not frozen; no FAILED row of this reservation for the key; L2: the row's VLAN allocation is `ACTIVE`, under its share lock; no live row of the key, held by the layer's one-live-row index (L1 and L2 since #2029, L3 since #2007; a refused insert takes the winner instead, WIRE-LEDGER-3) | nothing | WIRE-LEDGER-1, WIRE-LEDGER-2, WIRE-LEDGER-3, WIRE-VLAN-4 |
| (none), or `FAILED` (L2: on this allocation in either direction, or intended `ACTIVE` on an allocation that is not `ACTIVE`) | `FAILED`, intended `ACTIVE` (`JOIN_STARTED`), on the allocation the add is about to use, `claimed_until` the end of the pass's claim | `start_l2_join`, before `add_to_vlan` | wiring not frozen, under its share lock; the allocation is `ACTIVE`, under its share lock; the port's rows read `FOR UPDATE`: none is `ACTIVE`, none is a started join, and no other pass is removing the port from the same number under any of them | nothing | WIRE-L2-9, WIRE-L2-10 |
| (none) for a build, `ACTIVE` for a removal or an L3 delta, or `FAILED` | `FAILED`, intended in the direction of the call, the reason one of `STARTED_REASONS` or why a removal was owed already, `claimed_until` the end of the pass's claim; L3: the routes joined by those the step configures | `start_l1_step`, `start_l2_removal`, `start_l3_step`, through `commit_start`, before the driver call | the row read `FOR UPDATE`; no other pass holds it, nor, for an L1 connect, a row on one of its ports; a build: wiring not frozen, under its share lock; a removal: the row is `ACTIVE` or owes it; L3: the drive accounts for every route of the pin | nothing | WIRE-STEP-1, WIRE-STEP-2 |
| `FAILED`, intended `ACTIVE`, under another pass's live claim | `FAILED`, intended `RELEASED`, attempts 0, the claim kept | `owe_a_started_step` at terminal teardown | one UPDATE matching id, status, and intent | nothing | WIRE-STEP-2, WIRE-TEARDOWN-6 |
| `FAILED` | `ACTIVE` | the same three functions | compare-and-swap on status `FAILED`; wiring not frozen; L2: the allocation is `ACTIVE`, under its share lock, and the row does not owe a lost join's undo, nor any removal from another allocation (#2132), and is not a pending join on another `ACTIVE` allocation (WIRE-LEDGER-3); L3 in a lost round (#2007): the pin read `FOR UPDATE`, routes the union of its own and the provision's | nothing | WIRE-LEDGER-2, WIRE-LEDGER-3, WIRE-VLAN-4 |
| `ACTIVE`, or `FAILED` intended `RELEASED` (L3) | unchanged, routes the union of its own and the writer's | `record_route_active` (an `ACTIVE` pin), `record_route_failed` for a build failure (a `FAILED` intended `RELEASED` pin), in a lost round (#2007) | the pin read `FOR UPDATE`; one UPDATE matching its id, status, and intent; an `ACTIVE` pin: wiring not frozen, or the pin records the routes already | nothing | WIRE-LEDGER-3 |
| `ACTIVE` (L3) | `FAILED`, intended `ACTIVE`, routes the union of its own and the failure's | `record_route_failed` for a build failure, in a lost round (#2007) | wiring not frozen; the failure records a route the pin does not; the pin read `FOR UPDATE`; one UPDATE matching its id and status `ACTIVE` | nothing | WIRE-LEDGER-3, WIRE-LEDGER-7 |
| (none) or `FAILED` | `FAILED`, intended `ACTIVE` | `record_l2_membership_active` after a successful build | wiring not frozen; the allocation is not `ACTIVE` (the join lost to its release), and its add was undone or a live membership holds the number on the port | nothing | WIRE-VLAN-4 |
| (none) or `FAILED` | `FAILED`, intended `RELEASED` (`JOIN_UNDO_PENDING_REMOVAL`), on the allocation the add used | `record_l2_membership_active` after a successful build | wiring not frozen; the allocation is not `ACTIVE`, and the undo of the add answered that it failed or ended by an `Exception` or `asyncio.CancelledError`; by key (the reconcile) the port's row on that allocation or a pending join on one that is not `ACTIVE`, else a new row | nothing | WIRE-VLAN-4, WIRE-LEDGER-6 |
| `FAILED`, intended `RELEASED` (`JOIN_UNDO_PENDING_REMOVAL`) | `FAILED`, intended `ACTIVE`, attempts 0 | `settle_undone_join` after a successful `remove_from_vlan` | the row still owes the undo, on the allocation the removal drove, and is under no other pass's live claim (WIRE-L2-10); wiring not frozen, read in the same statement; no other live row of the port in the join direction (`ACTIVE`, or `FAILED` intended `ACTIVE`, #2132) | nothing | WIRE-VLAN-4 |
| (none) or `FAILED` | `FAILED`, intended `RELEASED` | the same three functions | wiring frozen at record time; L1 and L3: the key's first live row in the layer's order (WIRE-L1-8, WIRE-L3-21), read `FOR UPDATE` (WIRE-LEDGER-19); L2: one UPDATE matching the row only while it is `FAILED` and is not parked for an add that landed on its number (`JOIN_UNDO_PENDING_REMOVAL` or `FROZEN_JOIN_PENDING_REMOVAL`); on a miss a fresh row when the read row was released since, else the row is left as it is and the join's add is undone | nothing | WIRE-LEDGER-4, WIRE-VLAN-4 |
| (none) | `FAILED` | `record_l1_failed`, `record_l2_failed`, `record_route_failed` (reconcile path) | no non-RELEASED row for the key, held by the layer's one-live-row index (L1 and L2 since #2029, L3 since #2007); a refused insert writes on the winner | nothing | WIRE-LEDGER-3, WIRE-LEDGER-5, WIRE-LEDGER-6 |
| `FAILED` | `FAILED` | the failure writers; `park_stale_l1_build`, `park_stale_l2_build`, `park_stale_route_build` | key match (reconcile: the key's first live row in the layer's order, read `FOR UPDATE`, written by one UPDATE matching its id and status `FAILED`, WIRE-LEDGER-19) or row id plus status `FAILED` (retry); L2 by key: never a build failure over a row parked for an add that landed on its number; L2 by key and L2 park: never a row under another pass's live claim (WIRE-L2-9, WIRE-L2-10); L2 park: only a row still intended `ACTIVE` | nothing | WIRE-LEDGER-6, WIRE-LEDGER-8, WIRE-LEDGER-13, WIRE-VLAN-4 |
| `FAILED`, intended `ACTIVE` (L2, on an `ACTIVE` allocation) | `FAILED`, intended `RELEASED` (`JOIN_MOVED_PENDING_REMOVAL`), attempts 0, on the same allocation | `record_l2_membership_active` after a successful build and `record_l2_failed` by key for a build failure, naming another allocation for a port with no row on it | one compare-and-swap UPDATE on the row's id, status, intent, and allocation, committed with the insert of the port's row on the other allocation | nothing | WIRE-LEDGER-3 |
| `FAILED`, intended `ACTIVE` (L2, on an `ACTIVE` allocation that does not reach the switch) | unchanged, on the allocation the switch's component is assigned; and (none) to `FAILED`, intended `RELEASED` (`JOIN_MOVED_PENDING_REMOVAL`), attempts 0, on the allocation it left | `move_pending_join`, a retry's, before the join is started | the reservation has not ended; the new allocation is `ACTIVE`; the row is as the pass read it and under no live claim; the port is not `ACTIVE` and has no row on the new allocation; one commit | nothing | WIRE-RETRY-32 |
| `FAILED`, intended `ACTIVE` (L2, on an allocation with a number) | `FAILED`, intended `RELEASED` (`LANDED_JOIN_PENDING_REMOVAL`), attempts 0, on the same allocation | `settle_pending_join_beside_an_active_row`; for a port the save drops, the reconcile's stale park | the port has an ACTIVE row of the reservation on another allocation, and no live membership holds the row's number on the port | nothing | WIRE-L2-8, WIRE-STALE-2 |
| `ACTIVE` | `FAILED`, intended `RELEASED` | the failure writers on a failed removal | release direction only; by key the row read `FOR UPDATE` and written by one UPDATE matching its id and status `ACTIVE` | nothing | WIRE-LEDGER-7, WIRE-LEDGER-19 |
| `ACTIVE` | `FAILED`, intended `RELEASED` | `record_l2_membership_active` of another reservation | the row read `FOR UPDATE` while `ACTIVE`; the row's own reservation is frozen | nothing | WIRE-LEDGER-12 |
| (none) | `FAILED`, intended `RELEASED`, with the routes a failed build may have left | `record_route_failed` by row id, through `_record_added_routes_when_frozen` | the pin the pass held is gone; wiring frozen | nothing | WIRE-LEDGER-14 |
| `ACTIVE` | `FAILED`, intended `ACTIVE` | `record_route_reconcile_failed` | routes unchanged since the delta was computed; wiring not frozen | nothing | WIRE-LEDGER-15 |
| (none), `ACTIVE`, or `FAILED` | `FAILED`, intended `RELEASED`, attempts 0 | a build failure written by `record_l1_failed`, `record_l2_failed`, `record_route_failed` (reconcile path), `record_route_reconcile_failed`, or by row id by `record_l1_failed` or `record_l2_failed` on a row the retry pass holds | wiring frozen, read in the write's own statement; L1 and L2: a retryable reason; L2: a real allocation; from `ACTIVE` only `record_route_reconcile_failed`, and `record_route_failed` in a lost round when the failure records a route the pin does not (WIRE-LEDGER-3); the key-based writes read the row `FOR UPDATE` and match its id and the status read | nothing | WIRE-LEDGER-17, WIRE-LEDGER-19 |
| `FAILED`, intended `ACTIVE` | `FAILED`, intended `RELEASED` | `park_stale_l1_build`, `park_stale_l2_build`, `park_stale_route_build` at terminal teardown | the row is still `FAILED`; L2: still intended `ACTIVE`, read under its row lock | nothing | WIRE-TEARDOWN-6 |
| `ACTIVE` or `FAILED` | `RELEASED` | `release_l1_connection`, `release_l2_membership`, `release_route_membership` after a successful removal or a settlement | row is this reservation's, not RELEASED, read `FOR UPDATE` (WIRE-LEDGER-19); L3: given the pin its caller drove, only that pin, otherwise the key's first pin in the WIRE-L3-21 order; L1 and L2: the key's first row in the WIRE-L1-8 and WIRE-L2-7 orders; after a removal, not a row `settle_undone_join` took; given the allocation the caller acted on, only a row on that allocation; with no driver call, only a `FAILED` row; L2: never a row under another pass's live claim (WIRE-L2-10) | nothing | WIRE-LEDGER-9, WIRE-LEDGER-19, WIRE-L2-9, WIRE-VLAN-4, WIRE-L3-23 |
| `FAILED`, intended `ACTIVE`, an unpaired hop (L1) or on no stored allocation (L2) | `RELEASED`, intended `RELEASED`, attempts kept | `owes_nothing._settle`, called by a save's apply (L1), the teardown, and the retry tick | no live claim; wiring frozen, or, for the save, the wiring no longer holds the hop unpaired; asked again in the UPDATE | nothing | WIRE-RETRY-33 |
| `FAILED`, either direction | `RELEASED`, intended `RELEASED`, attempts kept | `settle_wiring_row`, called by an admin | wiring frozen; the row read `FOR UPDATE`, its token the admin's; one UPDATE matching its id, `FAILED`, the values judged, and no live claim | nothing | WIRE-RETRY-27, WIRE-RETRY-28 |
| `ACTIVE` | `RELEASED` | `record_l1_connect` of another reservation | same switch and canonical pair; one UPDATE matching the row's id while it is still `ACTIVE` (#2026), so a row its own reservation moved after the read is left as written | nothing | WIRE-LEDGER-11 |
| `ACTIVE` or `FAILED` (L3: the first live pin of a key holding more than one, in the WIRE-L3-21 order) | `FAILED`, intended `RELEASED` or `ACTIVE`, routes the union of the key's live pins | migration 0029's settle step | the key holds more than one live pin; a pending removal among them, else a pending build (on a frozen reservation: intended `RELEASED`, attempts 0) | nothing | WIRE-LEDGER-20 |
| `ACTIVE` or `FAILED` (L3: every other live pin of that key) | `RELEASED` | migration 0029's settle step | the key holds more than one live pin | nothing | WIRE-LEDGER-20 |
| `ACTIVE` or `FAILED` (L1 and L2: the row kept of a key holding more than one live row, by the rule of WIRE-LEDGER-21) | its own status, intent, and reason; attempts the largest of the rows of its direction; claim cleared; L1: an unset physical connection filled | migration 0030's settle step | the key holds more than one live row | nothing | WIRE-LEDGER-21 |
| `ACTIVE` or `FAILED` (L1 and L2: every other live row of that key) | `RELEASED` | migration 0030's settle step | the key holds more than one live row | nothing | WIRE-LEDGER-21 |
| (none) (L2) | `FAILED`, intended `ACTIVE` or `RELEASED`, attempts 0 | the ledger step of an upgrade | a wiring join of the run history with no later successful removal, and no row that holds the port's number | nothing | WIRE-LEDGER-23 |
| `FAILED`, intended `ACTIVE` (L2) | `FAILED`, intended `RELEASED`, attempts 0, no claim | the ledger step of an upgrade | the reservation is ended and the reason not pinned; or such a join of the run history is on the row's own allocation, which is not `ACTIVE` | nothing | WIRE-LEDGER-23 |
| `ACTIVE` (L1) | `RELEASED` | the ledger step of an upgrade | the reservation's wiring is not frozen; a connect of another pair is recorded on one of the row's ports after the row's time | nothing | WIRE-LEDGER-22 |
| `FAILED`, intended `RELEASED`; L1 in the reconcile and the terminal teardown (`settle_release_if_port_held`): also `ACTIVE` | `RELEASED` | `supersede_release_if_reclaimed`, `supersede_l2_release_if_reclaimed` | L1: another reservation holds an ACTIVE row on the port, recorded no earlier than this row; L2: an ACTIVE row of any reservation on the port sits on an ACTIVE allocation holding the row's own number | nothing | WIRE-LEDGER-16 |
| `FAILED` (L2: at terminal teardown, owing a lost join's removal or intended `ACTIVE` with a resolvable allocation; in the reconcile, a row it read as a stale join, also when moved into the release direction since that read; in a retry pass, a release row it claimed) | `RELEASED` | `settle_removal_if_number_held` at terminal teardown, in a retry pass once it holds the row's claim, before the removal's call (`_is_settled_under_the_claim`), and, through `park_stale_l2_build_unless_number_held`, in the wiring_changed reconcile's stale settlement, through `release_l2_membership` with no driver call | an ACTIVE row of any reservation on the port sits on an ACTIVE allocation holding the number of the allocation the pass read the row on; the row locked and under no live claim (the teardown: inside `write_guard` with an empty claim ledger, before the park; the reconcile: read `FOR UPDATE` at the row's own step, before the park; a retry pass: inside `write_guard`, under its own claim); the release matches the row's id and requires it still `FAILED` on that allocation | nothing | WIRE-TEARDOWN-6, WIRE-STALE-2, WIRE-LEDGER-16 |

No transition leaves `RELEASED` (WIRE-LEDGER-10).

**Statuses: VLAN allocation.** `ACTIVE` (the number is held in the fabric) and
`RELEASED` (freed; final).

**Transitions: VLAN allocation.**

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | `ACTIVE` | `find_or_assign_allocation` | no ACTIVE allocation of the reservation reaches the component; number held by no ACTIVE allocation of another reservation that reaches it, nor by any allocation in reach, `RELEASED` ones included, that a row of another reservation still owes a removal on | nothing | WIRE-VLAN-1, WIRE-VLAN-2, WIRE-VLAN-3 |
| `ACTIVE` | `RELEASED` | `release_allocation_if_orphaned`, called by `_release_orphaned_allocations` (the per-pass check, and the reservation-wide check of `_release_reservation_orphaned_allocations`) | compare-and-swap: the row locked `FOR UPDATE`, then one UPDATE matching it only while its status is `ACTIVE` and no membership row that is not `RELEASED` names it (`named_by_an_unreleased_membership`) | nothing | WIRE-VLAN-4 |

These are the only two status writes on an allocation; no transition leaves `RELEASED`.

**Wiring state row.** It has no status column; two fields move.

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | row not frozen, with no version, which reads as a missing row does | `hold_wiring_state`, at the first record of a build | none | nothing | WIRE-LEDGER-4 |
| (none) | row with `last_applied_fork_version` set | `stamp_last_applied` after an apply | none | nothing | WIRE-ORDER-1 |
| `last_applied_fork_version` = v | larger value | `stamp_last_applied` | new version greater than v | nothing | WIRE-ORDER-1 |
| `last_applied_fork_version` = v | v - 1 | the version step of an upgrade | `frozen` false | nothing | WIRE-LAG-5 |
| (none) or `frozen` false | `frozen` true, `frozen_at` the current time | `freeze_reservation_wiring` on a terminal event | none | nothing | WIRE-FREEZE-1 |
| `frozen` true | unchanged (`frozen_at` kept, NULL included) | `freeze_reservation_wiring` on a redelivered terminal event | none | nothing | WIRE-FREEZE-1 |

**Claim stamp (`claimed_until` on an assignment row).**

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| null or in the past | now plus the claim budget | `WiringRowClaims.claim` | row status `FAILED`, and the direction the call site drives is admitted (the row intends it, or it is a release on a frozen reservation) | nothing | WIRE-CLAIM-1, WIRE-CLAIM-3 |
| (no row), null, in the past, or the pass's own hold or claim | the start's time plus the budget of the drive (one row's, `claim_budget(4)` for an L2 join), never earlier than the pass's own stamp on the row | `commit_start`, in the write of a started step | the guards of the started step above | nothing | WIRE-STEP-1, WIRE-CLAIM-3 |
| null or in the past | the park's time plus the hold: the terminal teardown's, one switch's walk of its layer's largest switch (`switch_walk_budget`), on L3 one row's claim budget; the reconcile's, one row's claim budget | `park_stale_l1_build`, `park_stale_l2_build`, `park_stale_route_build` called with `hold`, the pass's `ParkHolds` ledger, which records the row and the stamp: by the terminal teardown before its layer's first driver call, and by the wiring_changed reconcile at the row's own step in the apply (`RemovalParks.park`); on L1 and L2 also over a FAILED row already intended `RELEASED`, a lost join's owed removal included, whose other values it keeps | row status `FAILED`, read under its row lock; teardown L1 and L2: inside `write_guard` with an empty ledger, so unclaimed; L3: still intended `ACTIVE` | nothing | WIRE-CLAIM-2, WIRE-STALE-1, WIRE-STALE-2, WIRE-STALE-3, WIRE-TEARDOWN-6 |
| the stamp the pass that drives an L3 pin last wrote on it | the renewal's time plus one row's claim budget | `WiringRowClaims.renew`, through `keep_l3_step`, before a driver call or the record when less than `l3_call_margin` is left | `claimed_until` still equals the stamp this pass last wrote | nothing | WIRE-CLAIM-13 |
| the stamp the terminal teardown last wrote on a row it has not reached | the renewal's time plus one switch's walk (`switch_walk_budget` of the switch about to be driven), on L3 one row's claim budget | `ParkHolds.renew`, called by the shared apply at the start of each switch (L3: each deprovision, and between its calls when less than `l3_call_margin` is left) with that switch and every switch not started yet, one compare-and-swap UPDATE per row; a row it matches nothing on is no longer the pass's (`ParkHolds.is_lost`) and the apply drives and writes nothing for it | `claimed_until` still equals the stamp this pass last wrote | nothing | WIRE-TEARDOWN-6 |
| the stamp a retry pass's claim wrote | null | `WiringRowClaims.give_back`, when the step may not be started after all: another pass is joining the port in the same number, the reservation has ended, or the row was written since the pass read it | `claimed_until` still equals that exact stamp | nothing | WIRE-STEP-2, WIRE-L2-10 |
| the stamp a pass's park or start wrote | null | `ParkHolds.clear`, when that teardown or reconcile pass ends (`park_holds_cleared_at_end`): a park's hold however it ended, the claim of a started step only when the pass raised | `claimed_until` still equals that exact stamp | nothing | WIRE-CLAIM-2, WIRE-STEP-1, WIRE-STALE-4, WIRE-TEARDOWN-6 |
| null, in the past, or the writing pass's own stamp | null | every success flip, release, and failure write; never a release, a failure write, or a park over another pass's live claim. The flip `ACTIVE` of a build that landed is the exception on L1 and L2 (issue #1481) | none; on L3 the flip `ACTIVE` needs the pass's own stamp | nothing | WIRE-CLAIM-2, WIRE-CLAIM-13, WIRE-STEP-2 |
| the writing retry pass's own stamp, null, or in the past | null | a retry pass's failure write by row id, stale park, or supersession, nil-allocation, or unapplied-pin release | the row's `claimed_until` equals the stamp in the pass's `WiringRowClaims.held`, or (for a row the pass does not hold) is null or in the past, and the failure write's direction is admitted (WIRE-CLAIM-10); for the L3 holder's write after a partly failed switch, the stamp or null or in the past | nothing | WIRE-CLAIM-2, WIRE-CLAIM-8, WIRE-CLAIM-9, WIRE-CLAIM-10 |

**Concurrency.** Inside one replica the consumer handles one message at a time; the
background retry tick runs in the same process and can interleave with it. No two
wiring_changed passes of one reservation (the consumer's or the wiring lag sweep's) run
at once on any replica while each holds its lock: each holds the reservation's pass
slot, an in-process lock and a cross-replica advisory lock, from its frozen and version
read to its stamp, and checks that it still holds the advisory lock before each layer
and before its stamp (WIRE-LAG-4, which also says what a lock connection lost mid-pass
still leaves open). Successful
build flips and retry failure writes are SQL compare-and-swaps on status (a retry
failure write also on the claim stamp, and a retry pass's settles run under a row lock
taken on the same condition, WIRE-CLAIM-8); every key-based write that decides its
values from the row it read reads that row under the row lock, and a key-based failure
write is also a compare-and-swap on the status it read (WIRE-LEDGER-19); the two L3
reconcile writers compare the pinned routes under a row lock; partial-unique indexes are
the final arbiter of one live row per key on every ledger (L1 and L2 since #2029, L3
since #2007) and of one ACTIVE row per L1 pair and per L2 port and allocation across
reservations (WIRE-LEDGER-3); the two retry channels
exclude each other with the claim stamp (WIRE-CLAIM-1). Freeze is monotonic, and every
record of a build reads it under a share lock on the wiring state row, held to the
record's commit, so a freeze comes before the record or after it (WIRE-LEDGER-4). An allocation's release is a
compare-and-swap too, so of two passes releasing one allocation exactly one drives its
`delete_vlan`, and of a join and a release of one allocation exactly one wins, decided
under the allocation's row lock (WIRE-VLAN-4). The writes of `defined_switch_ids` and
`created_switch_ids` take the same lock (WIRE-VLAN-8, WIRE-VLAN-11).

**Rules.**

- **WIRE-LEDGER-1.** An assignment row is written `ACTIVE` only after the driver call it
  records was judged successful (WIRE-DRIVER-3); a failed call never produces an ACTIVE
  row. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_one_port_action`, `_apply_one_vlan_action`, `_apply_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_driver_result_failure_lands_failed_row`); `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_reconcile_failed_add_lands_failed_not_active`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_reconcile_failed_provision_lands_failed_intended_active`)
- **WIRE-LEDGER-2.** A successful build returns this reservation's existing ACTIVE row
  for the key unchanged; otherwise it flips this reservation's FAILED row for the key to
  ACTIVE in place by a compare-and-swap on status `FAILED` (a lost swap re-reads and
  returns the winner's row untouched); otherwise it inserts a new ACTIVE row. On L1 the
  flip also sets `created_at` to the time of the connect (WIRE-LEDGER-16). The key is
  (switch, canonical port pair) for L1, (switch, port) for L2, and (switch) for L3; on L2
  the FAILED row a join flips is the port's row on the join's allocation when the port
  has one, before the key order (`_allocation_first`, #2029). Since #2132 an L2 join
  never flips a row of the port on another allocation that owes a removal from its own
  (`FAILED` intended `RELEASED`, whatever its reason, `_may_serve_allocation`): with no
  other FAILED row of the port it inserts its own ACTIVE row beside that row, which
  keeps naming its allocation, and a flip whose compare-and-swap finds its row has
  become one since the read goes round (a lost round, WIRE-LEDGER-3). Nor does it flip a
  pending join on another `ACTIVE` allocation, which it parks there and inserts its own row
  (WIRE-LEDGER-3). An L2 join flips the row its pass started (WIRE-L2-9) only while that row
  is still intended `ACTIVE`, compared in the flip's own `UPDATE`: the pass started it as a
  join, so intended `RELEASED` means another writer parked it after the pass's claim had
  ended (a save that joined the port on another allocation, WIRE-LEDGER-3, or that dropped
  the port, WIRE-STALE-2). The add landed, so the row goes on owing the removal that is now
  needed. Its reason becomes `LANDED_JOIN_PENDING_REMOVAL`, in one `UPDATE` that matches the
  row only while it owes a removal on this allocation, so the row is judged by its own
  number, also after a removal that failed with a pinned reason (WIRE-LEDGER-16), and the
  end of the reservation drives its removal (WIRE-TEARDOWN-6); the two landed-add reasons of
  WIRE-LEDGER-16 are kept, and no other column changes. One WARNING line says so under the
  action `l2_join_left_parked_row`. Joining a port again on the allocation its owed row
  names is recorded on that row (one live row per key), by the join's start. L1 and L3 flips
  compare no direction (#1481). An L3 flip replaces the stored routes with the routes just
  driven; the provision that drove them first removed the stored routes they no longer name
  (WIRE-L3-19). \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`record_l1_connect`, `_find_reusable_failed`); `services/execution/app/services/l2_membership_service.py` (`record_l2_membership_active`); `services/execution/app/services/route_service.py` (`record_route_active`) \
  Pinned by: `services/execution/tests/test_l1_assignment_service.py` (`test_record_connect_inserts_active_row`, `test_record_connect_reusable_failed_flip_sets_intended_active`); `services/execution/tests/test_l2_membership_service.py` (`test_record_active_reuses_prior_failed_row`); `services/execution/tests/test_wiring_claim.py` (`test_l1_success_flip_returns_the_winner_when_its_cas_loses`, `test_l2_success_flip_returns_the_winner_when_its_cas_loses`, `test_l1_success_flip_cas_loser_with_attached_row_returns_the_winner`, `test_l2_success_flip_cas_loser_with_attached_row_returns_the_winner`); `services/execution/tests/test_route_service.py` (`test_record_route_active_is_idempotent_for_redelivery`, `test_record_route_active_reusable_cas_loser_never_overwrites`); `services/execution/tests/test_l1_ledger_predicates.py` (`test_a_connect_reuses_only_its_own_failed_row`, `test_a_connect_records_the_physical_connection_it_was_given`); `services/execution/tests/test_route_ledger_predicates.py` (`test_a_provision_returns_and_reuses_only_its_own_pin`, `test_a_provision_over_its_own_failed_pin_settles_that_pin_active`); `services/execution/tests/test_l2_ledger_predicates.py` (`test_a_join_reuses_only_its_own_failed_row`, `test_the_membership_gates_answer_only_for_their_own_row`); `services/execution/tests/test_l2_steps_act_on_every_row_of_a_port.py` (`test_a_landed_add_leaves_the_row_a_save_parked_owing_the_removal`, `test_a_landed_add_joins_a_row_still_intended_whatever_its_claim`, `test_a_save_s_join_still_takes_the_row_that_owes_a_removal_there`, `test_a_retry_s_join_resolved_afresh_takes_another_row_that_owes_a_removal`); `services/execution/tests/test_l2_steps_act_on_every_row_of_a_port_live_pg.py` (`test_an_add_that_lands_after_a_save_parked_its_row_leaves_one_active_row`); `services/execution/tests/test_ledger_one_live_row_per_key.py` (`test_a_join_flips_the_ports_row_on_its_own_allocation_and_leaves_the_other`, `test_a_frozen_join_parks_the_ports_row_on_its_own_allocation`); `services/execution/tests/test_l2_owed_removal_keeps_its_row.py` (`test_a_successful_join_records_its_own_row_beside_an_owed_removal`, `test_a_successful_join_still_flips_a_pending_join_and_a_row_of_its_own_allocation`); `services/execution/tests/test_l2_owed_removal_keeps_its_row_live_pg.py` (`test_each_writer_leaves_the_owed_row_on_its_allocation_and_writes_its_own`)
- **WIRE-LEDGER-3.** Partial-unique indexes guard the ledgers' keys. Across
  reservations, at most one ACTIVE row per L1 (switch, port pair) and per L2 (switch,
  port, VLAN allocation) (`uq_l1_active_per_switch_pair`,
  `uq_l2_active_per_switch_port_vlan`). Within one reservation, at most one live row,
  one that is not RELEASED, per key on every ledger, whatever its status; RELEASED rows
  are not counted. On L1 (`uq_l1_live_per_res_switch_pair`, since #2029) the key is
  (reservation, switch, canonical port pair). On L2
  (`uq_l2_live_per_res_switch_port_vlan`, since #2029) it is (reservation, switch, port,
  VLAN allocation), the allocation in the key by the owner's decision on #2029: a port
  may hold one live row per allocation, and only a second live row on the same
  allocation is refused. Since #2132 a row that owes a removal from its allocation
  (`FAILED` intended `RELEASED`) keeps that allocation until the removal succeeds or is
  settled: a writer that names another allocation for the port (a join's flip or
  insert, a frozen park, a lost join's owed write, a failure by key) never takes it
  (`_may_serve_allocation`) and writes a row of its own there, so one port holds the
  owed removal on N1 beside a join, a pending join, or another owed removal on N2. A
  release-direction failure by key that names an allocation (a lost join's owed write, a
  failed removal) never takes an `ACTIVE` row of the port on another allocation either:
  it records its own row on its allocation beside that row, which keeps naming its
  membership; an ordinary failed leave names its own row's allocation and is written on
  that row as before. A pending join (`FAILED` intended `ACTIVE`) keeps an allocation
  that is `ACTIVE` too: a port that joins again on the allocation its owed row names
  writes on that same row (WIRE-LEDGER-6), so after a failed re-add the pending join is
  the only record of the removal that was owed, and the row does not say whether it
  carries one. When a writer names another allocation for the port and the port has no
  row there (`_pending_join_elsewhere`), a join, a frozen park, and a build failure by
  key park the pending join as an owed removal on the allocation it names
  (`_park_moved_join`: intended `RELEASED`, attempts 0, reason
  `JOIN_MOVED_PENDING_REMOVAL` in place of any reason, its claim cleared) and insert
  their own row, in one commit, and log one WARNING line with the action
  `l2_moved_join_parked`; a release failure by key leaves the pending join as it is and
  inserts its own row. So a removal owed on an allocation is never dropped by a later
  write on the row: the release-direction retry drives it until it succeeds or is
  settled (WIRE-LEDGER-16), and the allocation is kept until then (WIRE-VLAN-4). A
  pending join that never carried one, one with a pinned reason included, is parked the
  same way, and its removal is driven or settled too. When the port's join on the other
  allocation landed, that removal is driven after it, so it relies on the driver
  contract of WIRE-L2-3, and the limit of section 13 for a driver that ignores the
  contract applies to it as well. A pending join on a `RELEASED`
  allocation, on the nil placeholder, or on an allocation that no longer exists is still
  moved onto the writer's allocation, and one a retry finds on an `ACTIVE` allocation that
  does not reach the switch is moved too, with a row that owes the removal in its place
  (WIRE-RETRY-32). The first kind needs no such row: it carries no owed removal, since an allocation is
  not released while a `FAILED` row names it (WIRE-VLAN-4), but for a row an earlier
  release left (section 13). A join judges the row in the statement that reads it
  (`_find_reusable_failed`), and a failure by key under the row's lock. A park whose row
  is no longer the pending join that was judged (joined, released, parked, or moved
  since) goes round again, a lost round, against the port's rows as they then stand: a
  join whose pending join was joined or released there inserts its own row, and a build
  failure that now meets an `ACTIVE` row of the port writes nothing (WIRE-LEDGER-7). The
  flip of a row a join may move goes round too when it finds the row still `FAILED` on
  another allocation than the one read; when it finds the row `ACTIVE` or `RELEASED` it
  answers that row as it stands (WIRE-LEDGER-2). No writer moves an `ACTIVE`
  row onto another allocation, so otherwise two live rows of one port are left only by
  two writers racing on the port that named two allocations; a writer that names an
  allocation takes the port's row on it first (`_allocation_first`) and so never moves
  another row of the port onto an allocation that holds one. A trunk port set up on
  purpose (link aggregation, LACP) is not modeled; the key leaves room for it. On L1 and
  L2 every write one of these indexes can refuse goes round. `record_l1_connect`'s ACTIVE
  insert, its frozen park's insert, and its FAILED flip, refused by either index, roll
  the session back and run the record once more from the read, the lost insert of
  WIRE-LEDGER-11, which returns this reservation's ACTIVE winner, flips its FAILED
  winner by the compare-and-swap of WIRE-LEDGER-2, or parks it on a frozen reservation
  (WIRE-LEDGER-4); a second loss records no row and logs `l1_connect_insert_lost_twice`,
  the bound of #2026. `record_l1_failed`'s key insert, `record_l2_membership_active`'s
  ACTIVE insert, frozen park insert, flip, and frozen park's move, and
  `record_l2_failed`'s key insert and move onto an allocation roll back on SQLSTATE 23505
  (`insert_live_row`, `lose_round_on_unique_refusal`, classified by
  `herd_common.db_refusal`) and go round again, a lost round, against the key as it now
  stands, for at most `LIVE_ROW_ROUNDS` (3) rounds; then `LiveRowWriteRefused` is raised
  having written nothing, and the pass fails as on any database error (an L2 retry
  tick for that reservation alone, WIRE-RETRY-26). A round that
  reaches the undo of a lost or frozen join ends the call, so no undo runs twice. An L1
  or L2 row records no route list, so a race leaves the key's one live row exactly as
  the serial order (the winner first) leaves it: the loser's lost round takes the
  winner through its own update branch by the ledger's existing rules (WIRE-LEDGER-2,
  WIRE-LEDGER-4, WIRE-LEDGER-6, WIRE-LEDGER-7, WIRE-LEDGER-17). A retry's failure write
  by row id on L2 (WIRE-LEDGER-8) whose move onto an allocation the index refuses (the
  port already holds a live row of the reservation there) is written with the row's own
  allocation kept, and one WARNING line with the action `l2_failure_kept_allocation`
  says so. Since #2125 every L2 retry op carries the id of the row it was built from
  (`row_id` in the op), so on a port holding two live rows on two allocations each op's
  claim and failure write name that op's own row; before, the channel keyed the row it
  loaded by (switch, port) only, and a failure of one allocation's op could be written
  on the other allocation's row this way. Any other refusal is rolled back and
  raised. Before #2029 the L1 and L2 live
  indexes did not exist: an ACTIVE insert beside a concurrent failure write's FAILED row
  of the key, or two failure inserts, left the key with two live rows, a refused L2
  ACTIVE insert answered None when the winner was FAILED, and a refused L1 frozen park
  or flip raised to the consumer. On L3 the index
  (`uq_route_live_per_res_device`, since #2007) allows at most one live pin, one that is
  not RELEASED, per (reservation, switch), whatever its status: a key never holds an
  ACTIVE and a FAILED pin, or two FAILED pins, and RELEASED pins are not counted. Every
  insert of a pin, `record_route_active`'s ACTIVE insert and its frozen park's insert
  and `record_route_failed`'s key insert, goes through `_insert_live_pin`: a refusal
  with SQLSTATE 23505 (`herd_common.db_refusal`) rolls the whole session back (the L1
  and L2 inserts' pattern, not a savepoint; nothing was written before the insert) and
  the writer goes round again, a lost round, against the key as it now stands. Each of
  the two writers decided without seeing the other's routes, so in a lost round the
  winner's pin keeps its own routes and gains the writer's (`union_routes`, the pin's
  routes first, by route identity): `record_route_active` widens an ACTIVE winner
  (`_widen_pin`), flips a FAILED one ACTIVE with the union by the compare-and-swap of
  WIRE-LEDGER-2, and on a frozen reservation parks the winner with its routes added, as
  WIRE-LEDGER-4 always does; `record_route_failed` writes its failure on the winner
  with the union (WIRE-LEDGER-6, WIRE-LEDGER-17, WIRE-LEDGER-19), with two exceptions
  for a build failure. A build failure only widens a pending removal (`FAILED` intended
  `RELEASED`), which keeps its intent, attempts, and reason: a pending removal beats a
  pending build, the rule of WIRE-LEDGER-20. On an ACTIVE winner that already records
  every route of the failure, a build failure writes nothing (WIRE-LEDGER-7); on an
  ACTIVE winner missing any of them it is written as on a FAILED pin, `FAILED` intended
  `ACTIVE` with the union, its attempts added and its reason (on a frozen reservation
  the park of WIRE-LEDGER-17), so the build is driven again, the rule of WIRE-LEDGER-20
  for an ACTIVE pin beside a pending build: the failed build may not have installed
  those routes, and an ACTIVE pin naming them would leave every later reconcile
  configuring nothing for them. A lost round reads the pin it
  writes `FOR UPDATE`, and its write is one `UPDATE` matching the pin's id and the
  status it read (a widening also the intent); one that matches nothing, which only an
  engine without row locks allows, goes round again. So after a race for one key its
  one live pin records every route either writer may have installed. Each writer's
  routes are what may be on the switch after its pass: a provision's configured routes,
  a build failure's attempted routes and the residue whose removal did not confirm
  (WIRE-L3-19), a release failure's whole pin. Only a release failure's carry routes its
  pass removed, and a release failure always leaves a pending removal, where removing
  them again is idempotent by driver contract. A route the winner recorded and the
  loser's pass removed is kept, since the loser cannot tell whether the winner
  installed it after that removal. Where the pin ends ACTIVE such a route is recorded
  as installed when it may not be, so a later intent delta that names it does not
  configure it again, and the teardown removes it. Two cases leave that: a provision
  (`record_route_active`) that widens an ACTIVE winner or flips a FAILED one, with a
  route of the winner's that the provision's pass removed; and a build failure whose
  routes the ACTIVE winner already records, which writes nothing, as in the serial
  order, so a route of the winner's that the failed pass removed stays on the ACTIVE
  pin. A build failure never widens an ACTIVE pin: one that would is written `FAILED`
  intended `ACTIVE` and driven again. The race differs from the serial order (the
  winner committed before the loser's first read) only in those routes and in the
  build-failure rules above: the first round is the serial order's, unchanged, where an
  ACTIVE pin is returned unchanged and a flip or a failure write replaces the routes.
  A widening that lands while another pass drives the removal of the pin's earlier
  routes is not driven by that pass, which then releases the pin: the stale-content
  window recorded under Limits by decision (#1481, closed by decision). Any other
  refusal is rolled back and raised. A writer goes round at most
  `LIVE_PIN_INSERT_ATTEMPTS` (3) times; a third loss, which needs the winner released,
  or moved between a lost round's read and its write, each time, raises
  `LivePinInsertRefused` having written nothing, and the pass fails as on any database
  error. Before #2007 the L3 index covered ACTIVE pins only, so an ACTIVE insert beside a
  concurrent writer's FAILED pin, or a failure's insert beside any other writer's pin,
  was not refused, and a refused ACTIVE insert answered None when the winner was FAILED.
  The SQLite unit suites enforce the same indexes; the tests of a key holding more than
  one live row or pin (WIRE-L1-8, WIRE-L2-7, WIRE-L3-21) seed it below the index
  (`services/execution/tests/_ledger_live_key_index.py`,
  `services/execution/tests/_route_pin_index.py`). \
  Enforced in: `services/execution/app/models/l1_connection_assignment.py` (`uq_l1_active_per_switch_pair`, `uq_l1_live_per_res_switch_pair`); `services/execution/app/models/l2_port_assignment.py` (`uq_l2_active_per_switch_port_vlan`, `uq_l2_live_per_res_switch_port_vlan`); `services/execution/app/services/ledger_live_key.py` (`insert_live_row`, `lose_round_on_unique_refusal`, `LIVE_ROW_ROUNDS`, `LiveRowWriteRefused`); `services/execution/app/services/l1_assignment_service.py` (`record_l1_connect`, `_park_frozen_build`, `record_l1_failed`); `services/execution/app/services/l2_membership_service.py` (`record_l2_membership_active`, `record_l2_failed`, `_record_l2_failed_for_row`, `_allocation_first`, `_find_reusable_failed`, `_is_pending_join_elsewhere`, `_pending_join_elsewhere`, `_park_moved_join`, `JOIN_MOVED_PENDING_REMOVAL`); `services/execution/migrations/versions/0030_one_live_l1_l2_row_per_key.py` (`L1_LIVE_INDEX`, `L2_LIVE_INDEX`); `services/execution/app/models/route_assignment.py` (`uq_route_live_per_res_device`); `services/execution/app/services/route_service.py` (`_insert_live_pin`, `_widen_pin`, `union_routes`, `LIVE_PIN_INSERT_ATTEMPTS`, `LivePinInsertRefused`, `record_route_active`, `record_route_failed`); `services/execution/migrations/versions/0029_one_live_route_pin_per_key.py` (`LIVE_INDEX`) \
  Pinned by: `services/execution/tests/test_l1_assignment_service.py` (`test_partial_unique_index_blocks_duplicate_active_insert`, `test_record_connect_loses_race_to_its_own_reservation_returns_the_winner`, `test_failed_row_does_not_block_new_active_claim`); `services/execution/tests/test_l2_port_assignment_model.py` (`test_partial_unique_index_blocks_duplicate_active_insert`); `services/execution/tests/test_route_service.py` (`test_partial_unique_index_blocks_duplicate_active_insert`); `services/execution/tests/test_route_ledger_predicates.py` (`test_a_provision_that_loses_the_insert_race_answers_the_winning_pin`); `services/execution/tests/test_route_pin_one_live_per_key.py` (`test_the_index_refuses_a_second_live_pin_of_a_key`, `test_the_index_takes_released_pins_beside_a_live_one_and_other_keys`, `test_an_insert_that_loses_to_another_writers_pin_writes_through_its_update_branch`, `test_the_same_writers_run_serially_end_as_the_serial_order`, `test_a_build_failure_whose_routes_an_active_winner_records_writes_nothing`, `test_a_lost_rounds_compare_and_swap_that_matches_nothing_goes_round_again`, `test_an_insert_refused_on_every_round_raises_and_writes_nothing`, `test_a_refusal_that_is_not_a_unique_violation_is_raised_not_retried`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_a_provision_racing_another_replicas_failed_build_reads_its_pin_and_keeps_no_route`); `services/execution/tests/test_route_pin_one_live_per_key_live_pg.py` (`test_the_execution_schema_holds_one_live_pin_per_key`, `test_the_index_refuses_a_second_live_pin_with_sqlstate_23505`, `test_the_index_takes_a_released_pin_beside_a_live_one`, `test_an_insert_that_loses_to_another_writers_pin_writes_through_its_update_branch`, `test_the_same_writers_run_serially_end_as_the_serial_order`, `test_a_build_failure_whose_routes_an_active_winner_records_writes_nothing`, `test_a_lost_round_holds_the_winners_pin_under_its_row_lock`); `services/execution/tests/test_ledger_one_live_row_per_key.py` (`test_the_index_refuses_a_second_live_row_of_a_key`, `test_the_index_takes_released_rows_beside_a_live_one_and_other_keys`, `test_an_insert_that_loses_to_another_writers_row_writes_through_its_update_branch`, `test_the_same_writers_run_serially_end_as_the_serial_order`, `test_a_write_refused_on_every_round_raises_and_writes_nothing`, `test_a_write_refused_on_two_rounds_lands_on_the_third`, `test_an_l1_connect_refused_twice_logs_and_records_nothing`, `test_a_refusal_that_is_not_a_unique_violation_is_raised_not_retried`, `test_an_l1_flip_that_loses_to_another_reservations_connect_goes_round`, `test_an_l2_join_whose_move_loses_to_a_row_on_its_allocation_goes_round`, `test_an_l2_failure_by_key_whose_move_loses_to_a_row_on_its_allocation_goes_round`, `test_a_failure_by_key_is_written_on_the_ports_row_on_its_allocation`, `test_a_retry_failure_whose_move_the_index_refuses_keeps_the_rows_allocation`, `test_a_retry_failure_with_a_free_allocation_still_moves_the_row`); `services/execution/tests/test_ledger_one_live_row_per_key_live_pg.py` (`test_the_execution_schema_holds_one_live_row_per_l1_and_l2_key`, `test_the_index_refuses_a_second_live_row_with_sqlstate_23505`, `test_the_index_takes_a_released_row_beside_a_live_one`, `test_an_l2_port_takes_one_live_row_on_each_of_two_allocations`, `test_an_insert_that_loses_to_another_writers_row_writes_through_its_update_branch`, `test_the_same_writers_run_serially_end_as_the_serial_order`); `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_a_raced_l1_key_holds_one_row_and_its_teardown_reaches_every_layer`); `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_a_join_racing_another_replicas_failed_join_leaves_one_row`); `services/execution/tests/test_l2_owed_removal_keeps_its_row.py` (`test_a_retry_failure_lands_on_the_row_of_its_own_allocation`, `test_a_retry_failure_of_one_of_two_joins_lands_on_its_own_row`, `test_the_manual_retry_route_reports_each_row_of_one_port`); `services/execution/tests/test_l2_owed_removal_keeps_its_row_live_pg.py` (`test_the_index_holds_the_two_rows_and_refuses_a_third`, `test_a_retry_failure_of_one_ports_two_rows_lands_on_its_own_row`); `services/execution/tests/test_owed_removal_survives_a_moved_join.py` (`test_no_writer_moves_a_pending_join_off_an_active_allocation`, `test_the_park_s_reason_is_one_the_tick_drives`, `test_a_pending_join_that_names_no_active_allocation_is_still_moved`, `test_a_writer_with_a_row_of_its_own_leaves_a_pending_join_beside_it`, `test_a_join_whose_pending_join_changed_since_it_was_read_records_its_own_row`, `test_a_build_failure_whose_pending_join_changed_since_it_was_judged_goes_round`, `test_a_row_moved_onto_an_active_allocation_after_it_was_read_is_not_taken`, `test_a_copy_the_session_loaded_earlier_costs_the_join_no_round`, `test_a_refused_insert_takes_the_park_back_with_it`, `test_a_pending_join_whose_holder_s_claim_has_ended_is_parked_and_never_dropped`, `test_an_owed_row_under_a_live_release_claim_is_left_to_its_holder`, `test_an_owed_removal_is_driven_or_stays_owed_when_the_join_moves`, `test_a_pending_join_at_the_attempts_cap_is_parked_with_fresh_attempts`, `test_a_frozen_reservation_owes_the_removal_from_both_allocations`, `test_an_ended_reservation_s_teardown_removes_a_pending_join_that_never_moved`, `test_an_owed_removal_of_the_number_the_join_took_is_settled_with_no_driver_call`); `services/execution/tests/test_owed_removal_survives_a_moved_join_live_pg.py` (`test_an_owed_removal_is_driven_or_stays_owed_when_the_join_moves`, `test_two_passes_writing_the_moved_join_leave_one_owed_row_and_one_join`, `test_an_uncommitted_park_is_seen_by_no_other_connection`, `test_a_join_whose_pending_join_changed_since_it_was_read_records_its_own_row`, `test_a_save_parks_the_pending_join_of_a_tick_whose_claim_has_ended`, `test_a_tick_that_read_the_pending_join_before_the_save_drives_no_join_on_n1`, `test_two_ticks_at_once_drive_the_owed_removal_once`); `tests/integration/test_l2_reconcile.py` (`test_l2_owed_removal_is_driven_after_a_cable_moves_the_ports_join`)
- **WIRE-LEDGER-4.** A successful build recorded after the reservation's wiring froze is
  not recorded ACTIVE: the row is inserted, or this reservation's FAILED row flipped, as
  `FAILED` intended `RELEASED` with a fixed reason (`FROZEN_BUILD_PENDING_RELEASE`,
  `FROZEN_JOIN_PENDING_REMOVAL`, `FROZEN_PROVISION_PENDING_REMOVAL`) and unchanged
  attempts, so the release-direction retry channels remove what was built. A build is
  recorded under the reservation's wiring state (`hold_wiring_state`): before it reads or
  writes a ledger row, the record reads the `reservation_wiring_state` row `FOR SHARE` in
  its own transaction and holds it to its commit, a few statements and never a driver call.
  The freeze updates that row (WIRE-FREEZE-1), so it follows a record that read the wiring
  as not frozen, and the terminal teardown, which reads the ledger after the freeze, reads
  that record's row; a record that comes after the freeze reads it as frozen. A
  reservation with no state row yet gets one from its first record, not frozen and with no
  version, committed before the record takes the lock on it. The lock is shared, so records
  of one reservation do not wait for each other on it. The record takes it before any other
  lock, so a transaction that waits for a wiring state holds nothing another one waits for.
  The build failures of WIRE-LEDGER-17 take it too, and so do the two writers of an L3
  delta (WIRE-LEDGER-14, WIRE-LEDGER-15). The L1 flip
  sets `created_at` as WIRE-LEDGER-2 does. An L3 flip
  keeps the stored routes and adds the routes just configured (`union_routes`), so the
  removal covers both, also when a provision whose insert was refused finds the pin that was
  recorded first `ACTIVE` without one of its routes (WIRE-LEDGER-3). An L1 pair, an L2 membership,
  or an L3 pin this reservation already holds ACTIVE is otherwise returned unchanged. The L2 flip is one UPDATE matching the row only
  while it is `FAILED` and is not parked for an add known to have landed on its number
  (a lost join's owed removal, `JOIN_UNDO_PENDING_REMOVAL`, or an earlier frozen join,
  `FROZEN_JOIN_PENDING_REMOVAL`); when it matches nothing, the row is read again,
  refreshed: released since, a fresh row records the join; parked for a landed add, or
  recorded `ACTIVE` by another pass, the row is left as it is and the join's add is
  undone at once, and an undo that answers that it failed or ends by any exception logs
  `l2_frozen_join_undo_failed` with the class name only, the exception then going on
  (WIRE-VLAN-4, #1413). Since #2132 the L2 park, and its re-read after a miss, never take
  a row of the port on another allocation that owes a removal from its own (`FAILED`
  intended `RELEASED`, whatever its reason, a landed add's included): with no other row
  to take, a fresh `FROZEN_JOIN_PENDING_REMOVAL` row records the join on its own
  allocation, the owed row is left as it is, and nothing is undone. A pending join on
  another `ACTIVE` allocation is parked there and the fresh row records the join
  (WIRE-LEDGER-3), so a frozen reservation then owes a removal on each. Before #2132, a plain
  failed leave was moved onto the join's allocation (its removal lost), and a landed
  add's row was left while the join's add was undone. \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`hold_wiring_state`, `record_l1_connect`, `_park_frozen_build`); `services/execution/app/services/l2_membership_service.py` (`record_l2_membership_active`); `services/execution/app/services/route_service.py` (`record_route_active`, `union_routes`) \
  Pinned by: `services/execution/tests/test_l1_assignment_service.py` (`test_record_connect_frozen_parks_failed_intended_released`, `test_record_connect_frozen_reuses_failed_row_and_keeps_attempts`, `test_record_connect_frozen_short_circuits_own_active_row_unchanged`); `services/execution/tests/test_l2_membership_service.py` (`test_record_active_frozen_parks_failed_intended_released`); `services/execution/tests/test_route_service.py` (`test_record_route_active_frozen_parks_failed_intended_released`); `services/execution/tests/test_wiring_retry_service.py` (`test_tick_build_racing_terminal_freeze_does_not_strand_active_row`); `services/execution/tests/test_wiring_retry_l2.py` (`test_a_frozen_join_never_moves_a_row_parked_for_a_landed_add_off_its_number`, `test_a_frozen_park_never_rewrites_a_row_released_since_it_was_read`, `test_a_frozen_park_leaves_a_row_recorded_active_since_and_undoes_its_add`, `test_a_frozen_park_labels_a_row_by_its_state_as_re_read_not_as_first_read`, `test_a_frozen_joins_undo_ended_by_an_exception_is_logged_and_raised`); `services/execution/tests/test_l2_owed_removal_keeps_its_row.py` (`test_a_frozen_join_parks_its_own_row_beside_an_owed_removal`); `services/execution/tests/test_l1_ledger_predicates.py` (`test_a_connect_on_a_frozen_reservation_parks_only_its_own_key`); `services/execution/tests/test_route_ledger_predicates.py` (`test_a_provision_on_a_frozen_reservation_parks_only_its_own_key`); `services/execution/tests/test_wiring_record_under_state.py` (`test_a_record_reads_the_wiring_state_before_its_ledger`, `test_the_wiring_state_a_record_inserts_is_the_one_a_freeze_and_a_stamp_write`, `test_the_wiring_state_is_read_from_the_database_not_from_the_session`, `test_every_function_that_records_a_build_holds_the_wiring_state`, `test_a_later_round_of_a_provision_over_an_active_pin`); `services/execution/tests/test_wiring_record_under_state_live_pg.py` (`test_the_end_of_a_reservation_follows_a_record_that_read_it_as_not_ended`, `test_a_record_that_follows_the_freeze_is_a_pending_release`, `test_two_records_and_a_freeze_end_in_order`, `test_records_stamps_and_freezes_at_once_all_finish`, `test_a_record_holds_the_wiring_state_no_longer_than_itself`)
- **WIRE-LEDGER-5.** Every failure write states the direction it attempted: intended
  `ACTIVE` for a failed build, `RELEASED` for a failed removal. \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`record_l1_failed`); `services/execution/app/services/l2_membership_service.py` (`record_l2_failed`); `services/execution/app/services/route_service.py` (`record_route_failed`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_release_direction_driver_failure_lands_failed_row_intended_released`); `services/execution/tests/test_l2_membership_service.py` (`test_412_guard_does_not_block_release_direction_failure`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_record_route_failed_release_direction_flips_active_to_failed`)
- **WIRE-LEDGER-6.** On the reconcile path (no row id) a failure write updates this
  reservation's non-RELEASED row for the key, adding this pass's attempts to the total
  and replacing `last_error`, or inserts a new FAILED row when there is none. An L2
  failure with no resolved allocation stores the nil UUID as its allocation; an L3
  failure with no routes stores an empty list. Since #2132 an L2 failure by key, in
  either direction, never takes a row of the port on another allocation that owes a
  removal from its own (`FAILED` intended `RELEASED`; with no allocation named, any
  such row): that row is left as it is, and with no other row to take the failure is
  inserted on a fresh row of its own allocation beside it. This covers the lost join's
  owed write (WIRE-VLAN-4) and every build failure by key of the reconcile (a refused
  or failed add, a failed `create_vlan`, a driver load or login failure, an
  unresolved fabric). A release failure by key that names an allocation (the lost
  join's owed write, a failed removal, a driver load or login failure before a
  removal) takes, on another allocation, only a pending join (`FAILED` intended
  `ACTIVE`), never an `ACTIVE` row: with none, it is inserted on a fresh row of its own
  allocation, and the `ACTIVE` row keeps its values. In either direction a pending join
  on another allocation is taken only when that allocation is not `ACTIVE`; on an
  `ACTIVE` one it keeps its row, parked as an owed removal by a build failure and left as
  it is by a release failure, and the failure is inserted on a fresh row (WIRE-LEDGER-3). An ordinary failed leave names the
  allocation of its own row, which it takes first (`_allocation_first`), so it is
  unchanged. An L2 failure by key writes nothing on a row under
  another pass's live claim (WIRE-L2-9, WIRE-L2-10): a build failure is then not recorded,
  since nothing was driven for it, and a release failure from another number than the started
  join's is recorded on its own row beside it. \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`record_l1_failed`); `services/execution/app/services/l2_membership_service.py` (`record_l2_failed`); `services/execution/app/services/route_service.py` (`record_route_failed`) \
  Pinned by: `services/execution/tests/test_l1_assignment_service.py` (`test_failed_record_accumulates_attempts_on_failed_row`, `test_failed_record_creates_fresh_row_when_none_exists`); `services/execution/tests/test_l2_membership_service.py` (`test_record_failed_accumulates_attempts`, `test_record_failed_present_key_falsy_is_a_failure_semantics`); `services/execution/tests/test_l2_owed_removal_keeps_its_row.py` (`test_a_lost_join_records_its_own_row_beside_an_owed_removal`, `test_a_failure_written_by_key_records_its_own_row_beside_an_owed_removal`, `test_a_build_failure_with_no_allocation_never_takes_an_owed_removal`, `test_a_failure_by_key_still_writes_on_the_rows_it_may_take`, `test_a_release_failure_by_key_never_takes_an_active_row_of_another_allocation`, `test_a_release_failure_by_key_still_writes_its_own_row_and_a_pending_join`, `test_two_saves_keep_the_allocation_and_the_port_s_row_on_it`); `services/execution/tests/test_l2_owed_removal_keeps_its_row_live_pg.py` (`test_a_release_failure_by_key_leaves_an_active_row_of_another_allocation`); `services/execution/tests/test_owed_removal_survives_a_moved_join.py` (`test_no_writer_moves_a_pending_join_off_an_active_allocation`, `test_a_failure_that_names_no_allocation_keeps_the_pending_join_s`); `services/execution/tests/test_wiring_retry_l2.py` (`test_a_failed_undo_written_by_key_leaves_a_concurrent_active_row_and_owes_its_own`); `services/execution/tests/test_l1_ledger_predicates.py` (`test_a_failure_by_key_writes_only_its_own_row`, `test_a_repeat_failure_by_key_accumulates_and_fills_only_an_unset_connection`); `services/execution/tests/test_route_ledger_predicates.py` (`test_a_release_failure_by_key_writes_only_its_own_pin_with_its_values`, `test_a_repeat_release_failure_by_key_accumulates_its_attempts`)
- **WIRE-LEDGER-7.** A build-direction failure write never changes an ACTIVE row: a
  concurrent writer already proved the change. A release-direction failure write flips an
  ACTIVE row to `FAILED` intended `RELEASED`. On L3 a lost round (#2007) narrows the
  first rule: `record_route_failed` for a build failure whose insert lost to an ACTIVE
  pin leaves the pin as it is only when the pin already records every route of the
  failure; otherwise the pin is written `FAILED` intended `ACTIVE` with the union of the
  routes, so the routes the failed build may not have installed are built again
  (WIRE-LEDGER-3). \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`record_l1_failed`); `services/execution/app/services/l2_membership_service.py` (`record_l2_failed`); `services/execution/app/services/route_service.py` (`record_route_failed`) \
  Pinned by: `services/execution/tests/test_l1_assignment_service.py` (`test_failed_record_never_downgrades_active_row`, `test_failed_release_direction_does_flip_an_active_row`); `services/execution/tests/test_l2_membership_service.py` (`test_412_guard_active_row_immutable_to_build_failure`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_record_route_failed_ignores_stale_build_failure_on_active_row`); `services/execution/tests/test_route_pin_one_live_per_key.py` (`test_an_insert_that_loses_to_another_writers_pin_writes_through_its_update_branch`, `test_a_build_failure_whose_routes_an_active_winner_records_writes_nothing`)
- **WIRE-LEDGER-8.** A retry channel's failure write is one `UPDATE` matching the row id
  it loaded and status `FAILED`; when the row has moved (flipped ACTIVE, or RELEASED by a
  save), nothing is written and nothing is inserted. On L2 a failure that names an
  allocation moves the row there only while the allocation the row names is not `ACTIVE`,
  read in the same `UPDATE`: a row the retry re-allocates is on a released, unknown, or nil
  allocation (WIRE-RETRY-8) or was moved to the new one before (WIRE-RETRY-32), so a row
  found on another `ACTIVE` one was moved there since, and the failure is written on it with
  its own allocation kept. On an ended
  reservation a row the pass does not hold is not moved either (WIRE-LEDGER-17). \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`_record_l1_failed_for_row`); `services/execution/app/services/l2_membership_service.py` (`_record_l2_failed_for_row`); `services/execution/app/services/route_service.py` (`_record_route_failed_for_row`) \
  Pinned by: `services/execution/tests/test_wiring_retry_stale_write.py` (`test_l1_tick_failure_write_never_resurrects_a_row_released_mid_flight`, `test_l2_tick_failure_write_never_resurrects_rows_released_mid_flight`, `test_l3_tick_failure_write_never_resurrects_a_pin_released_mid_flight`, `test_l2_tick_failure_write_no_ops_when_the_row_went_active`, `test_l1_tick_failure_write_applies_while_the_row_is_still_failed`); `services/execution/tests/test_l1_ledger_predicates.py` (`test_a_failure_by_row_identity_never_writes_a_row_in_another_status`, `test_a_failure_by_row_identity_fills_only_its_own_unset_connection`); `services/execution/tests/test_route_ledger_predicates.py` (`test_a_failure_by_row_identity_writes_only_that_pin`); `services/execution/tests/test_owed_removal_survives_a_moved_join.py` (`test_a_retry_failure_moves_a_row_only_off_an_allocation_that_is_not_active`)
- **WIRE-LEDGER-9.** A successful removal, or a settlement with no driver call, flips this
  reservation's non-RELEASED row for the key (ACTIVE, or FAILED) to `RELEASED`, intended
  `RELEASED`, clears `last_error`, and stamps `released_at`; no matching row is a no-op.
  Each release reads its row `FOR UPDATE` (WIRE-LEDGER-19); by key L1 and L2 take the
  first row in the WIRE-L1-8 and WIRE-L2-7 orders, L3 the first in the WIRE-L3-21
  order. Given the allocation its caller acted on
  (the one a removal drove, or the row's own for a settlement with no driver call), it
  takes only a row on that allocation, `FAILED` or `ACTIVE`; and a settlement with no
  driver call takes only a `FAILED` row, since nothing was removed (WIRE-VLAN-4,
  #1413). \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`release_l1_connection`); `services/execution/app/services/l2_membership_service.py` (`release_l2_membership`); `services/execution/app/services/route_service.py` (`release_route_membership`) \
  Pinned by: `services/execution/tests/test_l1_assignment_service.py` (`test_release_flips_active_to_released`, `test_release_flips_retried_failed_row_to_released`, `test_release_no_matching_active_row_is_noop`); `services/execution/tests/test_l2_membership_service.py` (`test_release_flips_release_direction_failed_row`, `test_release_missing_returns_none`); `services/execution/tests/test_wiring_retry_l2.py` (`test_the_release_skips_a_row_moved_onto_another_allocation`, `test_a_nil_expected_allocation_is_not_the_same_as_none_given`, `test_a_settlement_with_no_driver_call_spares_a_row_moved_onto_a_real_number`, `test_a_removal_planned_on_one_number_leaves_a_row_recorded_active_on_another`); `services/execution/tests/test_l1_ledger_predicates.py` (`test_a_release_releases_only_its_own_row`); `services/execution/tests/test_l2_ledger_predicates.py` (`test_a_release_releases_only_its_own_row`); `services/execution/tests/test_route_ledger_predicates.py` (`test_releasing_a_membership_answers_the_released_pin`); `services/execution/tests/test_wiring_ledger_key_rows.py` (`test_an_l1_release_by_key_releases_the_first_row_in_the_key_order`, `test_an_l2_release_by_key_releases_the_first_row_in_the_key_order`)
- **WIRE-LEDGER-10.** A RELEASED row is never rewritten: every keyed read for a write
  excludes RELEASED rows, the row-id failure write and the claim both require status
  `FAILED`, and a later build of the same key inserts a new row. \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`_find_reusable_failed`, `record_l1_failed`); `services/execution/app/services/wiring_claim.py` (`WiringRowClaims`) \
  Pinned by: `services/execution/tests/test_l1_assignment_service.py` (`test_release_frees_the_pair_for_a_new_claim`); `services/execution/tests/test_wiring_claim.py` (`test_a_row_no_longer_failed_cannot_be_claimed`)
- **WIRE-LEDGER-11.** A successful L1 connect flips another reservation's ACTIVE row on
  the same switch and canonical pair to `RELEASED` in the same commit, because a matrix
  port carries one cross-connect. The flip is a compare-and-swap (#2026): one UPDATE
  matching the row's id while it is still `ACTIVE`, the state the connect read it in
  (an unlocked read). A row its own reservation moved after that read (a failed
  disconnect wrote it `FAILED` intended `RELEASED`, a successful one wrote it `RELEASED`)
  is left as that reservation wrote it, one INFO line with the action
  `l1_supersede_skipped_row_moved` says so, and the connect goes on to the freeze check
  and records its own row; a row left `FAILED` intended `RELEASED` beside the new
  `ACTIVE` row is then settled with no driver call by WIRE-LEDGER-16. On Postgres the
  UPDATE waits for a writer that holds the row and then compares the row as committed.
  When the connect's insert loses to the active-pair index, the pair's `ACTIVE` row is
  read again. A row of the same reservation (a redelivered event) is returned as it is.
  When the re-read finds another reservation's row (its connect committed after this
  one's read), or finds no `ACTIVE` row for the pair (the winning row was released or
  failed since), the record runs once more from the read, so another reservation's
  `ACTIVE` row is superseded the same way and this reservation records its own row.
  When the second insert loses as well, the connect records no row, returns what that
  second re-read found (another reservation's `ACTIVE` row, or none), and logs one
  WARNING line with the action `l1_connect_insert_lost_twice` that names that row's
  reservation or says the pair's `ACTIVE` row is gone (section 13). \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`record_l1_connect`) \
  Pinned by: `services/execution/tests/test_l1_assignment_service.py` (`test_record_connect_supersedes_stale_cross_reservation_active_row`, `test_a_supersede_leaves_a_row_its_own_reservation_moved_after_the_read`, `test_record_connect_loses_race_to_its_own_reservation_returns_the_winner`, `test_a_connect_that_loses_its_insert_to_another_reservation_supersedes_it`, `test_a_connect_that_loses_its_insert_twice_records_nothing_and_logs_it`, `test_a_connect_whose_lost_insert_finds_no_active_row_records_its_own`, `test_a_connect_whose_second_lost_insert_finds_no_active_row_logs_it`); `services/execution/tests/test_l1_ledger_predicates.py` (`test_a_connect_supersedes_no_active_row_of_another_key`); `services/execution/tests/test_wiring_ledger_key_writes_live_pg.py` (`test_a_connect_waits_on_a_moving_row_and_leaves_it_as_its_reservation_wrote_it`)
- **WIRE-LEDGER-12.** A successful L2 join parks every other reservation's ACTIVE row on
  the same (switch, port) as `FAILED` intended `RELEASED`, attempts 0, reason
  `STALE_JOIN_SUPERSEDED_PENDING_REMOVAL`, if and only if that reservation's wiring is
  frozen; a row of an unfrozen reservation is left alone. The other reservations'
  ACTIVE rows are read `FOR UPDATE` (#1413), before the allocation's share lock, so a
  row a release holds is re-read as committed once it commits and a row released
  meanwhile is not rewritten. The rows are locked in id order (`ORDER BY id`; Postgres
  takes the locks above the sort), so two joins on one port lock its foreign rows in
  one order whatever plan each connection runs, and cannot deadlock on them. A join that loses to the release of its allocation
  (WIRE-VLAN-4) parks nothing. \
  Enforced in: `services/execution/app/services/l2_membership_service.py` (`record_l2_membership_active`) \
  Pinned by: `services/execution/tests/test_l2_membership_service.py` (`test_record_parks_stale_cross_reservation_active_row`, `test_record_parks_every_stale_row_on_the_port`, `test_record_leaves_unfrozen_cross_reservation_row_alone`, `test_record_leaves_unfrozen_state_row_cross_reservation_alone`, `test_a_lost_join_parks_no_other_reservations_row`); `services/execution/tests/test_vlan_join_release_race_live_pg.py` (`test_a_join_waiting_on_a_release_of_a_frozen_holders_row_never_rewrites_it`, `test_two_joins_on_one_port_lock_its_foreign_rows_in_one_order`); `services/execution/tests/test_l2_ledger_predicates.py` (`test_a_join_supersedes_only_a_frozen_reservations_active_row_on_its_port`)
- **WIRE-LEDGER-13.** Parking a stale build flips a FAILED row to intended `RELEASED`
  with attempts 0 and the given reason; a row that is no longer FAILED is returned
  untouched. On L2 the row is read `FOR UPDATE` and parked only while it is still
  intended `ACTIVE`: a FAILED row already intended `RELEASED` (a lost join's owed
  removal, a frozen join, a failed leave) is returned untouched, its reason and
  attempts kept (#1413), and a row under another pass's live claim is left as it is and
  answered None, a started join (WIRE-L2-9) in either caller. \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`park_stale_l1_build`); `services/execution/app/services/l2_membership_service.py` (`park_stale_l2_build`); `services/execution/app/services/route_service.py` (`park_stale_route_build`) \
  Pinned by: `services/execution/tests/test_l1_assignment_service.py` (`test_park_stale_build_flips_failed_intended_released`, `test_park_stale_build_non_failed_row_left_untouched`, `test_park_stale_build_missing_row_returns_none`); `services/execution/tests/test_wiring_retry_l2.py` (`test_the_stale_build_park_leaves_a_row_already_in_the_release_direction`); `services/execution/tests/test_vlan_join_release_race_live_pg.py` (`test_a_stale_build_park_waiting_on_a_release_never_rewrites_the_released_row`)
- **WIRE-LEDGER-14.** A delta of an `ACTIVE` pin is recorded on the pin its start wrote
  (WIRE-STEP-1), by the writers a provision uses. A clean one makes the pin `ACTIVE` with the
  fork's whole intent (`record_route_active`); when the wiring is frozen by then, read under the
  wiring state (WIRE-LEDGER-4), the pin is a pending release instead, with its prior routes and
  those of the delta (`union_routes`). A delta starts only on a pin that is still `ACTIVE` with
  exactly the routes it was computed against, and else drives nothing. A build that failed at
  the switch while its pin was released writes nothing, but on a frozen reservation the routes it
  may have left are recorded as WIRE-LEDGER-4 records a provision there. \
  Enforced in: `services/execution/app/services/wiring_step.py` (`start_l3_step`); `services/execution/app/services/route_service.py` (`record_route_active`, `_record_added_routes_when_frozen`); `services/execution/app/services/nats_consumer.py` (`_record_l3_outcome`) \
  Pinned by: `services/execution/tests/test_route_service.py` (`test_a_started_delta_names_every_route_that_may_be_installed`, `test_a_delta_that_succeeded_advances_the_pin`, `test_a_delta_that_succeeded_after_the_end_is_a_pending_removal`, `test_a_delta_on_a_pin_that_is_not_what_it_read_is_not_started`, `test_a_delta_that_failed_records_what_may_be_installed`); `services/execution/tests/test_wiring_record_under_state.py` (`test_route_calls_recorded_after_their_pin_was_removed_are_a_pending_release`, `test_a_held_provision_failure_whose_pin_was_released_is_a_pending_release`)
- **WIRE-LEDGER-15.** `record_route_reconcile_failed` records a delta that was not started: a
  gate refusal, or a switch that cannot be read or whose driver cannot be loaded. It flips the
  ACTIVE pin, when its routes are still the ones the delta was computed against, to `FAILED`
  intended `ACTIVE`, adding the attempts (on a frozen reservation intended `RELEASED`, attempts
  0, WIRE-LEDGER-17), its routes unchanged, and has no build-direction guard. A delta that
  was started and failed is written on its pin by row id (`record_route_failed`): the stored
  routes become what may still be installed, the previous routes whose removal did not confirm
  plus every route the delta tried to add, and the previous routes alone after a failed login.
  Either way the switch has no ACTIVE pin, so the next save provisions it as newly
  adjacent (WIRE-L3-2, WIRE-L3-3) and a build retry drives it (WIRE-RETRY-9); either one
  removes the stored routes its route set drops before configuring it (WIRE-L3-19), and
  a terminal teardown removes them all (WIRE-TEARDOWN-6). \
  Enforced in: `services/execution/app/services/route_service.py` (`record_route_reconcile_failed`, `record_route_failed`); `services/execution/app/services/nats_consumer.py` (`_apply_l3_adjacency`, `_record_l3_outcome`) \
  Pinned by: `services/execution/tests/test_route_service.py` (`test_record_route_reconcile_failed_keeps_previous_pin`, `test_record_route_reconcile_failed_is_not_guarded_by_412_unlike_record_route_failed`, `test_record_route_reconcile_failed_stale_previous_routes_is_a_noop`, `test_record_route_reconcile_failed_returns_none_when_not_active`, `test_a_delta_that_failed_records_what_may_be_installed`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_delta_partial_failure_records_possibly_installed_routes_lands_failed`, `test_failed_delta_records_previous_and_added_routes_when_remove_fails`); `services/execution/tests/test_wiring_record_under_state.py` (`test_route_calls_recorded_after_their_pin_was_removed_are_a_pending_release`, `test_a_delta_that_was_not_started_records_nothing_without_an_active_pin`)
- **WIRE-LEDGER-16.** When rows of two reservations name one port of a Layer 1 switch, the
  one recorded last decides whether the switch is asked (section 13 names the limits). A
  row due for
  release is settled `RELEASED` with no driver call when another reservation holds an ACTIVE
  row on the same switch claiming either port of the pair, recorded no earlier than this row
  (`created_at`, renewed when a FAILED row is connected): a matrix port carries one
  cross-connect, so the older row's is gone from the switch. A holder older than this row
  settles nothing, and the disconnect is driven (#2283). The retry channels and the admin
  re-drive ask it of each FAILED release row they loaded, before their apply
  (`supersede_release_if_reclaimed`), and ask it again of each one left at its own call: once
  the pass holds the row's claim, under that claim, before the driver call
  (`_is_settled_under_the_claim`), so the rule reads the ledger as it stands then. On L2 that
  second check is the own-number rule below (`settle_removal_if_number_held`), while the row
  is on the allocation the removal names. A release settled at its call gets no execution
  run, is reported `superseded`, and on L2 its allocation joins the emptied-allocation check
  of the apply. The wiring_changed reconcile and the terminal teardown ask it of each pair,
  its row `ACTIVE` or `FAILED`, right after the release gate of WIRE-L1-1 and right before
  its disconnect, or before its failure write on a switch that cannot be driven or whose
  login failed (`settle_release_if_port_held`). L3 has no such settlement: route pins are
  per reservation and never displace each other. On L2 a release-direction FAILED row is
  settled with no driver call only when an ACTIVE membership on its (switch, port), of any
  reservation, sits on an ACTIVE allocation holding the row's own number
  (`port_holds_number_live`): the port belongs in that number. That is the one rule for
  every such row, whatever its reason, at every place that asks it: the retry's step before
  its applies (`supersede_l2_release_if_reclaimed`), a claimed row's own call, the teardown,
  and the reconcile (`settle_removal_if_number_held`). A membership in another number,
  another reservation's or this one's, does not settle the row, and its removal is driven. A
  switch can keep a port in several numbers at once (the SR Linux driver, `drivers/srl_l2`,
  makes a bridged subinterface per VLAN number) or in one (one access VLAN per port, classic
  IOS); HERD does not know which one a switch follows, and the driver contract of WIRE-L2-3
  makes the removal right on both: it touches only the VLAN it names, and succeeds when the
  port is not in it. The row is released only while it is still `FAILED` and on the
  allocation the caller read (`release_l2_membership` with that allocation, the row's id,
  and no driver call), never another live row of its port (#2132); otherwise nothing is
  written and the pass goes on to its planned removal. A row whose allocation resolves to no
  number is never settled this way. Three reasons say that an add is known to have landed on
  the row's number, or may have, after it could no longer be recorded `ACTIVE`:
  `FROZEN_JOIN_PENDING_REMOVAL` (WIRE-LEDGER-4), `JOIN_UNDO_PENDING_REMOVAL` (WIRE-VLAN-4),
  and `LANDED_JOIN_PENDING_REMOVAL` (WIRE-LEDGER-2, WIRE-L2-8, WIRE-STALE-2,
  WIRE-LEDGER-23). Both failure writers keep them on a failed removal whose reason is
  retryable (by key and by row id); one WARNING line with the action
  `l2_landed_add_removal_failed` and no error text says a removal failed on a row that keeps
  its reason. A build failure by key leaves a row under the first two as it is; on a row
  under `LANDED_JOIN_PENDING_REMOVAL` it is recorded, so a failed re-add on a live
  reservation leaves a pending join on the row's own allocation, and on a frozen one, where
  the row goes on owing the removal (WIRE-LEDGER-17), that reason stands alone on it. A
  failure with a pinned non-retryable reason (a deleted switch, a broken driver package)
  replaces the first two as on any row, so the tick stops selecting a row it cannot drive
  (WIRE-RETRY-14). On a row under `LANDED_JOIN_PENDING_REMOVAL` it is recorded followed by
  `; ` and that reason (`_landed_join_failure`), whatever the pinned reason and however
  often it is recorded: the tick stops selecting the row all the same, the end of the
  reservation still drives its removal (WIRE-TEARDOWN-6), and the admin re-drive matches the
  pinned reason before it (WIRE-RETRY-21). A later retryable failure leaves
  `LANDED_JOIN_PENDING_REMOVAL` alone on the row again. Below, "under
  `LANDED_JOIN_PENDING_REMOVAL`" means either form. The terminal teardown asks the rule for
  every `FAILED` L2 row it would park and remove, by the number of the row's allocation
  (#2081, WIRE-TEARDOWN-6), and the wiring_changed reconcile for each stale join it would
  park and remove, by the number of the allocation it read the row on (#2092, WIRE-STALE-2). \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`supersede_release_if_reclaimed`, `settle_release_if_port_held`); `services/execution/app/services/l2_membership_service.py` (`supersede_l2_release_if_reclaimed`, `port_holds_number_live`, `_owes_landed_join`, `owes_a_landed_join`, `_landed_join_failure`, `settle_removal_if_number_held`, `park_stale_l2_build_unless_number_held`); `services/execution/app/services/wiring_retry_service.py` (`_reattempt_rows`, `_reattempt_l2_rows`, `_reattempt_l3_rows`); `services/execution/app/services/nats_consumer.py` (`_apply_wiring_pairs`, `_teardown_from_ledgers`, `_reconcile_l2_memberships`) \
  Pinned by: `services/execution/tests/test_l1_pass_beside_other_rows.py` (`test_of_two_rows_on_a_port_the_newer_one_decides`, `test_the_newer_of_two_rows_on_a_port_is_the_one_disconnected`, `test_a_failed_row_takes_the_time_of_its_connect`, `test_an_active_row_keeps_its_time_when_its_connect_is_recorded_again`, `test_a_connect_recorded_after_the_freeze_renews_the_time_of_its_row`); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_two_rows_on_a_port_are_settled_by_the_newer_one`, `test_a_row_connected_after_a_failure_is_ordered_by_its_connect`); `services/execution/tests/test_wiring_retry_service.py` (`test_retry_supersession_flips_release_row_without_driver_call`, `test_retry_no_supersession_when_active_row_same_reservation_fires_driver`); `services/execution/tests/test_l2_membership_service.py` (`test_a_holder_in_another_number_does_not_settle_an_owed_removal`, `test_supersede_false_when_no_other_reservation`); `services/execution/tests/test_wiring_retry_l2.py` (`test_an_owed_removal_is_superseded_only_by_a_live_holder_of_its_number`, `test_a_landed_add_pending_removal_with_no_resolvable_number_is_never_superseded`, `test_a_failed_removal_keeps_a_landed_adds_reason_so_the_next_tick_still_drives`, `test_a_failed_removal_keeps_only_a_landed_adds_reason`, `test_a_supersession_never_releases_a_row_moved_onto_another_allocation`, `test_the_teardown_never_removes_a_number_another_membership_holds_live_on_the_port`, `test_the_reconcile_never_removes_a_number_another_membership_holds_live_on_the_port`); `services/execution/tests/test_l2_owed_removal_keeps_its_row.py` (`test_an_owed_removal_of_a_number_the_port_holds_live_is_settled_on_its_own_row`, `test_an_owed_removal_beside_a_join_in_another_number_is_driven`, `test_the_retry_finishes_the_owed_removal_and_leaves_the_join`); `services/execution/tests/test_l2_owed_removal_keeps_its_row_live_pg.py` (`test_the_retry_finishes_the_owed_removal_beside_the_join`); `services/execution/tests/test_owed_removal_survives_a_moved_join.py` (`test_a_parked_row_is_removed_from_its_number_beside_a_holder_in_another`); `services/execution/tests/test_l2_steps_act_on_every_row_of_a_port.py` (`test_each_row_of_a_port_is_settled_on_its_own_allocation`, `test_a_failed_removal_keeps_the_reason_of_a_landed_join`, `test_a_pinned_reason_is_recorded_before_the_reason_of_a_landed_join`, `test_the_ledger_and_the_code_recognise_a_landed_join_s_reason_alike`, `test_a_landed_join_s_removal_is_settled_by_a_holder_of_its_number`, `test_a_failed_re_add_over_a_landed_join_s_removal`); `services/execution/tests/test_l2_steps_act_on_every_row_of_a_port_live_pg.py` (`test_each_row_of_a_port_is_settled_on_its_own_allocation`, `test_a_join_that_lands_after_its_row_was_parked_has_its_removal_driven`); `services/execution/tests/test_wiring_retry_l3.py` (`test_l3_release_is_not_superseded_by_another_reservation_on_same_switch`); `services/execution/tests/test_l1_ledger_predicates.py` (`test_a_release_is_superseded_only_by_another_reservations_active_row_on_a_shared_port`); `services/execution/tests/test_wiring_record_under_state.py` (`test_a_release_in_a_batch_is_checked_at_its_own_call`, `test_a_retried_release_is_checked_after_the_switch_login`, `test_a_release_whose_row_moved_to_another_allocation_is_left_to_a_later_pass`, `test_a_release_whose_claim_another_pass_took_over_is_left_to_it`); `services/execution/tests/test_wiring_record_under_state_live_pg.py` (`test_a_release_in_a_batch_is_checked_at_its_own_call`, `test_a_retried_release_is_checked_after_the_switch_login`); `services/execution/tests/test_a_join_is_recorded_before_it_is_driven.py` (`test_an_owed_removal_is_driven_beside_the_port_s_next_reservation`)
- **WIRE-LEDGER-17.** A build failure written by key (the reconcile path: `record_l1_failed`,
  `record_l2_failed`, `record_route_failed` with no row id, and
  `record_route_reconcile_failed`), or on L1 and L2 by row id on a row the retry pass holds
  (its call was made, WIRE-CLAIM-9), on a reservation whose wiring is frozen is recorded
  `FAILED` intended `RELEASED` with attempts 0, the state the terminal teardown parks
  such a row in (WIRE-TEARDOWN-6), so the release-direction retry channels remove
  whatever the build may have left (#1501). It covers exactly the rows the teardown
  parks: on L1 a failure whose reason is retryable, on L2 a retryable reason on a row
  whose allocation is not the nil placeholder (the write's allocation, or the row's
  own when the write names none), on L3 every build failure. L1 and L2 keep the
  failure's own `last_error`, but for an L2 row under `LANDED_JOIN_PENDING_REMOVAL`, which
  is left with that reason alone (WIRE-LEDGER-16); L3 records the park's retryable reason,
  `TEARDOWN_PENDING_REMOVAL`, whatever the failure's reason, as the teardown's park
  does, so the tick selects the pin (a pinned reason would exclude it); a removal that
  then fails for the same cause records it again, release-direction (#1199). The
  frozen fact is read inside the write's own `UPDATE` or `INSERT` (a `CASE` on the
  correlated EXISTS of `reservation_frozen`, the reservation id bound in an insert), under
  the reservation's wiring state (`hold_wiring_state`, WIRE-LEDGER-4), so what it reads still
  stands when the write commits: a failure recorded intended `ACTIVE` is committed before
  the freeze, and the teardown reads it. A row that is RELEASED when the write reads its
  key is never rewritten (WIRE-LEDGER-10): a late build failure for that key inserts a
  new pending-release row. All three read the key `FOR UPDATE` (WIRE-LEDGER-19; L2 since
  #1413, L1 and L3 since #2008), so a release that holds the row commits first and, on
  a key with one live row, the read then finds no live row for the key and inserts (a
  key with more than one: WIRE-LEDGER-19); the write is one `UPDATE`
  matching the row's id and the status it read. Before #2008, on L1 and L3 a row
  released between the read and the `UPDATE` (which matched the row id only) kept
  status `RELEASED` but took the write's `last_error` and attempts 0. An ACTIVE row is still
  immutable to a build failure (WIRE-LEDGER-7, but for the L3 lost round it names,
  which on a frozen reservation parks the pin as here), and on L2 so is a row parked for an
  add that landed on its number (`JOIN_UNDO_PENDING_REMOVAL`,
  `FROZEN_JOIN_PENDING_REMOVAL`, WIRE-VLAN-4), which is left as it is; on the failure's
  own allocation the failure is then not written, and on another allocation it is
  recorded on a fresh row of its own (WIRE-LEDGER-6, #2132). The other
  writes are unchanged: a release failure, every write on a reservation that is not
  frozen, a pinned-reason or nil-allocation L1 or L2 failure, a failure write by row id on
  a row the pass does not hold (nothing was driven for it, WIRE-CLAIM-10), and every one on
  L3, except that a retry's failed provision whose pin another writer released meanwhile
  records the routes it drove as WIRE-LEDGER-14 records those of a delta with no ACTIVE pin.
  One thing differs on a frozen reservation in an L2 build failure
  written by row id on a row the pass does not hold, whatever its reason: the row stays on
  the allocation it has, also when the pass had taken a new number for the join. So the
  teardown finds the row on the allocation it read it on, and the pass releases the number
  no row names (WIRE-VLAN-4, issue #2231). A row intended `ACTIVE` is driven by no pass on a frozen reservation. \
  Enforced in: `services/execution/app/services/wiring_due.py` (`frozen_build_failure_values`, `reservation_frozen`); `services/execution/app/services/l1_assignment_service.py` (`record_l1_failed`); `services/execution/app/services/l2_membership_service.py` (`record_l2_failed`, `_build_failure_after_the_end`); `services/execution/app/services/route_service.py` (`record_route_failed`, `record_route_reconcile_failed`, `_record_route_failed_for_row`) \
  Pinned by: `services/execution/tests/test_a_refused_number_stops_only_its_own_joins.py` (`test_a_join_never_started_when_its_reservation_ended_keeps_the_allocation_it_had`); `services/execution/tests/test_refused_join_leaves_the_batch_going_live_pg.py` (`test_the_record_of_a_join_never_started_waits_for_a_freeze_and_keeps_its_row`); `services/execution/tests/test_frozen_wiring_settles.py` (`test_a_key_based_build_failure_after_the_freeze_records_a_pending_release`, `test_a_key_based_build_failure_on_a_reservation_not_frozen_is_unchanged`, `test_a_key_based_release_failure_after_the_freeze_is_unchanged`, `test_the_412_guard_still_holds_after_the_freeze`, `test_a_pinned_reason_build_failure_after_the_freeze_is_unchanged`, `test_an_l3_pinned_reason_build_failure_after_the_freeze_is_a_pending_release`, `test_an_l2_nil_allocation_build_failure_after_the_freeze_is_unchanged`, `test_a_late_build_failure_does_not_undo_a_teardown_park`, `test_a_late_build_failure_never_rewrites_a_released_row`, `test_a_late_reconcile_delta_failure_after_the_freeze_is_a_pending_release`, `test_a_reconcile_delta_failure_not_frozen_is_unchanged`, `test_a_build_failure_landing_after_the_teardown_is_released_by_the_next_tick`, `test_an_l2_build_failure_with_no_new_allocation_keeps_the_rows_own`, `test_a_held_build_whose_failure_lands_late_is_a_pending_release`); `services/execution/tests/test_wiring_record_under_state.py` (`test_a_held_failure_with_nothing_a_removal_could_name_is_recorded_as_it_is`, `test_a_held_failure_that_keeps_its_rows_allocation_is_a_pending_release`, `test_a_held_provision_failure_whose_pin_was_released_is_a_pending_release`); `services/execution/tests/test_wiring_retry_l2.py` (`test_a_key_based_build_failure_leaves_a_landed_add_or_active_row_as_it_is`); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_a_build_failure_landing_after_the_freeze_and_teardown_is_released`, `test_the_frozen_read_of_a_key_based_build_failure_is_the_rows_own_on_postgres`); `services/execution/tests/test_wiring_record_under_state_live_pg.py` (`test_the_end_of_a_reservation_follows_a_record_that_read_it_as_not_ended`, `test_a_record_that_follows_the_freeze_is_a_pending_release`)
- **WIRE-LEDGER-18.** The ledgers' port columns (`l1_connection_assignments.port_a` and
  `port_b`, `l2_port_assignments.port`) are `varchar(255)`, `PORT_MAX_LENGTH`, as wide
  as the port names cabling's connections and inventory's ports hold, so the row for any
  port the API accepts is stored. Before #1822 they were `varchar(128)`: a port name of
  129 characters or more had its row refused (SQLSTATE 22001) after the switch call
  succeeded, which stopped the wiring pass and left the cross-connect or VLAN membership
  with no row for the teardown. Migration 0025 widened them, and every stored row keeps
  its value: on PostgreSQL no row is rewritten; the two partial unique indexes over the
  port columns (`uq_l1_active_per_switch_pair`, `uq_l2_active_per_switch_port_vlan`) are
  rebuilt under the ALTER's ACCESS EXCLUSIVE lock, over their ACTIVE rows only; every
  other index is kept. Its downgrade fails with SQLSTATE 22001, changing nothing, while
  any row holds a port name longer than 128 characters once its trailing spaces are
  dropped. No value is cut, except that trailing spaces past 128 characters are dropped,
  as PostgreSQL's cast to varchar(n) does.
  `tests/unit/test_derived_column_widths.py` holds every column a copied name is written
  to at least as wide as each column the name comes from (the fork's connections, which
  cabling copies from its connections over inventory's ports), and a route run's `port_b`
  (`_route_run_identity`) at least as wide as its three route fields and separators. \
  Enforced in: `services/execution/app/models/execution_run.py` (`PORT_MAX_LENGTH`); `services/execution/app/models/l1_connection_assignment.py` (`PORT_MAX_LENGTH`); `services/execution/app/models/l2_port_assignment.py` (`PORT_MAX_LENGTH`); `services/execution/migrations/versions/0025_ledger_port_columns_255.py` (`LEDGER_PORT_COLUMNS`, `NEW_LENGTH`) \
  Pinned by: `tests/unit/test_derived_column_widths.py` (`test_a_copied_name_fits_the_column_it_is_copied_to`, `test_the_width_reader_resolves_each_shape_it_claims`, `test_the_width_reader_takes_an_annotated_constant`, `test_the_width_reader_refuses_a_width_name_bound_twice`, `test_a_templated_sentence_fits_its_column`); `services/execution/tests/test_ledger_port_width_live_pg.py` (`test_the_execution_schema_has_the_ledger_port_columns_at_the_model_width`, `test_l1_connect_and_failure_store_port_names_of_the_full_width`, `test_an_l2_join_stores_a_port_name_of_the_full_width`, `test_migration_0025_widens_a_populated_ledger_and_leaves_every_row`); `tests/integration/test_ledger_teardown.py` (`test_wiring_with_port_names_of_the_full_width_applies_and_tears_down`)
- **WIRE-LEDGER-19.** A key-based write changes a row only while the row is still in the
  status the write was decided on. Every write that takes its row by key, with no row
  id, and writes values it decided from the row as read, reads it `SELECT ... FOR
  UPDATE` with `LIMIT 1` (the key's first live row in the layer's order, WIRE-L1-8,
  WIRE-L2-7, WIRE-L3-21) and holds the lock to its own commit or rollback: the failure
  writes `record_l1_failed`, `record_l2_failed`, and `record_route_failed`; the frozen
  parks of `record_l1_connect` (`_park_frozen_build`) and `record_route_active`; and the
  releases `release_l1_connection`, `release_l2_membership`, and
  `release_route_membership`. The other key-based writes were already one
  compare-and-swap `UPDATE` each: the FAILED-to-ACTIVE flips (WIRE-LEDGER-2) and the L2
  frozen park (WIRE-LEDGER-4), and the L2 frozen-holder park reads its rows `FOR UPDATE`
  (WIRE-LEDGER-12); `record_l1_connect`'s supersession of another reservation's ACTIVE
  row (WIRE-LEDGER-11) is not covered. Known gap, see #2026. A writer that moves the row
  meanwhile (a build's compare-and-swap flip, another release, a retry's failure write
  by row id) either committed before the read, which then sees the row as committed (an
  ACTIVE row meets WIRE-LEDGER-7; on a key with one live row a released row is not
  loaded, so a failure or a frozen park inserts a fresh row and a release finds
  nothing), or waits for this commit and then acts on the row as written. A key-based
  writer that itself waited on its row (another transaction held it when its read
  reached it) reads the row, under PostgreSQL's READ COMMITTED, as that transaction
  committed it. So it takes that row even when the row no longer ranks first among the
  key's live rows; and when that row was released meanwhile it reads no row at all,
  even when another live row of the key was committed after its statement began. A
  failure write or a frozen park that reads no row inserts a fresh one, and a release
  that reads no row releases nothing; two failure writes waiting on one row that is then
  released each insert, and the layer's one-live-row index refuses the second
  (WIRE-LEDGER-3; L3 since #2007, L1 and L2 since #2029): its writer rolls back, reads
  the key again, and writes its failure on the first writer's row, so the key ends with
  one live row holding the attempts of both (on L3 the routes of both too). Before #2029
  the L1 and L2 key was left with two live rows. Reproduced on PostgreSQL 16 with two
  sessions on every layer: the first case with the failure writes and the releases, the
  second with every writer, the third with the failure writes, which end with one live
  row on every layer. A failure
  write is also one `UPDATE` matching the row's id and the status it read, with the
  attempts added (and on L1 an unset physical connection filled) in the statement: where
  no row lock is taken (the SQLite unit tests) a row that moved since the read is not
  written, the session is rolled back, the stale writer is logged as on the row-id path,
  and the row is answered as it stands; on PostgreSQL the lock keeps the status, so the
  compare matches. A build failure that finds an ACTIVE row writes nothing and commits,
  so the lock is not held past the call. Where `LIMIT 1` is used it locks only the row
  taken, so a writer of the key's other live row does not wait. Before #2008 the L1 and
  L3 reads took no lock and the write matched the id only, so a row flipped ACTIVE or
  released between the read and the commit was written over with the failure's values. \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`_key_row_for_write`, `record_l1_failed`, `_park_frozen_build`, `release_l1_connection`); `services/execution/app/services/l2_membership_service.py` (`record_l2_failed`, `release_l2_membership`); `services/execution/app/services/route_service.py` (`_key_pin_for_write`, `_write_key_pin_failure`, `record_route_failed`, `record_route_active`, `release_route_membership`) \
  Pinned by: `services/execution/tests/test_wiring_ledger_key_rows.py` (`test_a_build_failure_by_key_whose_row_is_flipped_active_after_its_read_leaves_it_active`, `test_a_release_failure_by_key_whose_row_is_released_after_its_read_writes_nothing`, `test_every_key_based_writer_reads_the_row_it_writes_for_update`); `services/execution/tests/test_wiring_ledger_key_writes_live_pg.py` (`test_another_writer_of_the_row_waits_for_a_key_based_writers_commit`, `test_a_key_based_writer_waits_for_a_row_another_connection_holds`, `test_a_build_racing_a_build_failure_by_key_waits_and_ends_active`, `test_a_release_racing_a_release_failure_by_key_waits_and_ends_released`, `test_a_build_failure_by_key_on_an_active_row_ends_its_transaction`, `test_a_failure_write_by_key_locks_only_the_row_it_takes`, `test_an_l1_failure_by_key_fills_only_an_unset_physical_connection`); `services/execution/tests/test_route_pin_one_live_per_key_live_pg.py` (`test_two_failure_writes_that_waited_on_a_released_pin_end_with_one_live_pin`); `services/execution/tests/test_ledger_one_live_row_per_key_live_pg.py` (`test_two_failure_writes_that_waited_on_a_released_row_end_with_one_failed_row`)
- **WIRE-LEDGER-20.** Execution migration 0029 settles every L3 key that holds more
  than one live pin before it builds the one-live-pin index (WIRE-LEDGER-3), in the
  same transaction, under `LOCK TABLE route_assignments IN EXCLUSIVE MODE` on
  PostgreSQL, taken before any pin is read: writes and `SELECT ... FOR UPDATE` reads of
  the table wait for the upgrade, so a replica still on older code adds no second live
  pin between the settle step and the index; plain reads go on until the index swap,
  whose drop of the old index takes an ACCESS EXCLUSIVE lock, so plain reads too wait
  from the drop to the commit. A writer that already holds a pin under its row lock
  when the upgrade starts is waited for on the table lock, and the settle step never
  waits on a row while it holds the table (under `SHARE ROW EXCLUSIVE`, which a `FOR
  UPDATE` read does not conflict with, such a writer and the settle step waited on each
  other until PostgreSQL ended the upgrade as the deadlock victim). Execution runs the
  upgrade at start (`DB_MIGRATE_ON_START`), serialized by the schema lock, so no
  operator step is needed. The keys are found by one `GROUP BY`
  over the pins that are not RELEASED, so the work is bounded by the number of such
  keys (none where one execution replica ran), and each key's live pins are read `FOR
  UPDATE` in the WIRE-L3-21 order. The first is kept: it records the union of the routes
  of every live pin of the key, pins in that order, each pin's routes in their stored
  order, a route kept at its first occurrence and a later one with the same route
  identity dropped (the identity `union_routes` compares; an entry that is not an
  object is kept, compared by its JSON text), so it records every route any pin of the
  key may have installed, the residue of #1001 included. No pin that owes work is made
  to look settled: with a pending removal (not ACTIVE, intended `RELEASED`) among the
  pins the kept pin is `FAILED` intended `RELEASED` with the largest attempts and the
  first reason of the pending removals; otherwise, with a pending build, `FAILED`
  intended `ACTIVE` with the largest attempts and the first reason of the pending
  builds, an ACTIVE pin included, so the build is driven again (WIRE-RETRY-9, or the
  next save, which removes the stored routes its route set drops first, WIRE-L3-19);
  on a reservation whose wiring is frozen that pin is instead `FAILED` intended
  `RELEASED`, attempts 0, reason `TEARDOWN_PENDING_REMOVAL`, what a build failure
  written after the freeze records (WIRE-LEDGER-17). The largest attempts, not the
  sum, so no fold takes a pin past the retry cap neither pin had reached. Its
  `claimed_until` is cleared and every other column kept. The other pins are
  `RELEASED`, intended `RELEASED`, `released_at` the transaction's time, `claimed_until`
  cleared, and `last_error` naming the pin that now records their routes; their own
  routes, attempts, and creation time are kept. One WARNING line per settled key names
  the reservation, the switch, the kept pin, and how many pins were released. A second
  run finds no such key and changes nothing. The upgrade then builds
  `uq_route_live_per_res_device` and drops `uq_route_active_per_res_device`, which it
  implies. The downgrade drops the first and builds the second again; it cannot undo a
  settlement (the routes moved onto the kept pin are not told apart from its own) and
  does not. A database that never held a second live pin of a key, every one-replica
  deployment, changes only its two indexes. \
  Enforced in: `services/execution/migrations/versions/0029_one_live_route_pin_per_key.py` (`settle_live_pins`, `settle_key`, `union_routes`, `route_identity_key`, `FOLDED_REASON`, `TEARDOWN_PENDING_REMOVAL`, `upgrade`, `downgrade`) \
  Pinned by: `services/execution/tests/test_route_pin_one_live_per_key.py` (`test_migration_0029_settles_every_layout_and_runs_twice`, `test_the_settle_steps_union_keeps_each_route_identity_once_in_order`, `test_the_frozen_route_identity_is_the_shared_one`); `services/execution/tests/test_route_pin_one_live_per_key_live_pg.py` (`test_migration_0029_settles_every_layout_twice_and_round_trips`, `test_migration_0029_waits_for_a_writer_holding_a_pin_of_a_duplicated_key`)
- **WIRE-LEDGER-21.** Execution migration 0030 settles every L1 key and every L2 key
  (the keys of WIRE-LEDGER-3; on L2 the allocation is in the key, so rows of one port on
  two allocations are not a duplicate and are left as they are) that holds more than one
  live row, before it builds the two one-live-row indexes, in the same transaction,
  under `LOCK TABLE l1_connection_assignments, l2_port_assignments IN EXCLUSIVE MODE` on
  PostgreSQL, taken before any row is read, for the reasons and with the waits of
  WIRE-LEDGER-20. The keys are found by one `GROUP BY` per table over the rows that are
  not RELEASED, so the work is bounded by the number of such keys, and each key's live
  rows are read `FOR UPDATE` in the
  WIRE-L1-8 order. Every row of one key names the same thing on the switch, one
  cross-connect on L1 and one port's membership in one VLAN number on L2, so the rows
  differ only in what they say is owed, and one row is kept by what it owes, judged by
  the services' own predicates: a pending removal (not ACTIVE, intended `RELEASED`, what
  `pair_needs_release` and `membership_needs_remove` admit) is kept whenever the key
  holds one, since it may be the only record that the cross-connect or the membership
  must still come off the switch; on L2 a row that owes a lost join's undo
  (`JOIN_UNDO_PENDING_REMOVAL`, `_owes_undo`) is taken first among them, then a row
  parked for a frozen join (`FROZEN_JOIN_PENDING_REMOVAL`), the two landed-add reasons
  the own-number rules read, then any other, each group in the key order; its attempts
  become the largest of the key's pending removals. Otherwise the ACTIVE row is kept
  unchanged, a pending build beside it being what the serial rules settle in its favor
  in both orders (WIRE-LEDGER-2, WIRE-LEDGER-7). Otherwise the first row in the key
  order is kept with the largest attempts of the key. The kept row keeps its status,
  intent, reason, and allocation and every other column, but its `claimed_until`,
  cleared, and on L1 an unset `physical_connection_id`, which takes the first one set
  among the key's rows. The frozen state of the reservation changes nothing (unlike
  WIRE-LEDGER-20: an L1 or L2 row has no route union that could need a park). The other
  rows are `RELEASED`, intended `RELEASED`, `released_at` the transaction's time,
  `claimed_until` cleared, and `last_error` naming the kept row; their attempts,
  allocation, and creation time are kept. So no released row is the only one of its key
  that records an owed removal or an owed undo, no row of a key that holds one live row
  is read or written, and no duplicated key is left unsettled. A pending build released
  beside a kept pending removal loses its build intent, as a build failure loses to a
  pending removal on L3 (WIRE-LEDGER-3), and nothing retries that build. Once the kept
  removal succeeds, on a live reservation, L1 builds the pair again, and L2 the
  membership, on the next save of any kind or the next lag sweep pass (WIRE-LAG-1): both
  reconcile against the full intended set on every apply (WIRE-ORDER-4). A kept L2 row that owes a lost
  join's undo turns back into a pending join once its removal succeeds
  (`settle_undone_join`). One
  WARNING line per settled key names the table, the reservation, the switch, the kept
  row, and how many rows were released. A second run finds no such key and changes
  nothing. The upgrade then builds `uq_l1_live_per_res_switch_pair` and
  `uq_l2_live_per_res_switch_port_vlan`, each skipped when it exists; the ACTIVE-only
  indexes stay, since they span reservations. The downgrade drops the two indexes and
  nothing else, so the indexes are as they stood before 0030 and no row is lost; it
  does not undo a settlement. \
  Enforced in: `services/execution/migrations/versions/0030_one_live_l1_l2_row_per_key.py` (`settle_live_rows`, `settle_table`, `settle_key`, `owes_removal`, `L2_REMOVAL_REASON_RANK`, `FOLDED_REASON`, `upgrade`, `downgrade`) \
  Pinned by: `services/execution/tests/test_ledger_one_live_row_per_key.py` (`test_migration_0030_settles_every_layout_runs_twice_and_downgrades`, `test_the_settle_rule_on_its_own`, `test_the_frozen_reasons_are_the_services`, `test_the_migrations_tables_and_keys_are_the_models`); `services/execution/tests/test_ledger_one_live_row_per_key_live_pg.py` (`test_migration_0030_settles_every_layout_twice_and_round_trips`, `test_migration_0030_waits_for_a_writer_holding_a_row_of_a_duplicated_key`)
- **WIRE-LEDGER-22.** On an upgrade past the migration named below, the L1 rows of every
  reservation whose wiring is not frozen (one with no wiring state row included) follow the
  connects execution recorded, since WIRE-LEDGER-16 orders two rows on a port by
  `created_at`. A recorded connect is an `execution_runs` row of action `connect_ports`,
  status `SUCCESS`, and initiator `wiring`, at its `completed_at` (`created_at` when that
  is null). A row that is not `RELEASED` takes the time of its reservation's latest
  recorded connect of its pair when that is later than its `created_at`, the time a
  connect of a `FAILED` row records (WIRE-LEDGER-2). A port is in one cross-connect at a
  time (WIRE-LEDGER-16), so an `ACTIVE` row stays `ACTIVE` when no connect of another pair,
  by any reservation, is recorded on one of its ports after the row's time. Otherwise it is
  `RELEASED`, intended `RELEASED`, with `released_at` the transaction's time,
  `claimed_until` cleared, and `last_error` `SETTLED_REASON`; when the fork asks for the
  pair, the apply of WIRE-LAG-5 connects it. Every other column of these rows, every row of
  a frozen reservation, and the L2 and L3 ledgers are left as they are. The step runs under
  `LOCK TABLE reservation_wiring_state, l1_connection_assignments IN EXCLUSIVE MODE` on
  PostgreSQL, taken in that order, the order of a record of a build (WIRE-LEDGER-4), before
  any row is read, so every such record and every write of the two tables waits for it and
  plain reads go on; it reads the runs in one statement and calls no driver. A second run
  finds nothing to write, and the downgrade undoes nothing. Only stored runs are read: a connect made by hand, or one whose
  run was deleted, counts for neither rule. \
  Enforced in: `services/execution/migrations/versions/0035_each_live_wiring_applied_once.py` (`upgrade`, `settle_rows`, `SETTLED_REASON`) \
  Pinned by: `services/execution/tests/test_wiring_applied_once_after_upgrade.py` (`test_the_ledger_step_follows_the_recorded_connects`, `test_a_frozen_reservation_is_left_as_it_is`, `test_a_row_with_no_wiring_state_counts_as_live`, `test_the_migrations_tables_are_the_models`); `services/execution/tests/test_wiring_applied_once_after_upgrade_live_pg.py` (`test_the_apply_after_the_upgrade_follows_the_forks`, `test_the_migration_reads_the_connects_a_pass_records`, `test_the_ledger_takes_no_write_while_the_upgrade_runs`, `test_the_upgrade_waits_for_a_writer_that_holds_a_row`)
- **WIRE-LEDGER-23.** On an upgrade past migration 0036, a port whose wiring join only the run
  history records gets a membership row. A wiring join is an `execution_runs` row of action
  `add_to_vlan` under the wiring system user (the nil UUID, which a retry of such a run keeps,
  CFG-RUN-5), whatever its status; it ended at its `completed_at`, or, with none, at most
  an hour after its `created_at`. The port, (switch, port, VLAN number), of a reservation's
  latest one is taken up when no successful `remove_from_vlan` of that port from that number,
  by any reservation or by hand, a dry run apart, started after it ended, no admin has settled
  a row of the port in that number since (WIRE-RETRY-27), and no membership row holds the
  number for the port, one on an allocation of the number: an `ACTIVE` row of any reservation on
  an `ACTIVE` allocation, or a row of this reservation that is not `RELEASED`, but for a pending
  join on an allocation that is not `ACTIVE`, which the retry moves (WIRE-RETRY-8). Any other
  row of another reservation speaks for that reservation's allocation only, and the port gets
  its row beside it. One row is written for it, `FAILED`, attempts 0, under no claim, on one of
  the reservation's allocations of the number: one that reaches the switch (`switch_device_ids`
  or `defined_switch_ids` names it) before one that does not, then an `ACTIVE` one, then the
  newest. It is intended `ACTIVE` under `JOIN_REASON` when the reservation's wiring is not
  frozen (or has no state row) and the allocation is `ACTIVE` and reaches the switch, so the
  next retry asks the fork and joins the port or parks the row and removes it (WIRE-RETRY-6).
  It is intended `RELEASED` under `LANDED_JOIN_PENDING_REMOVAL`'s text otherwise, so the retry
  removes the port and the number is not assigned to another reservation in reach meanwhile,
  also when the allocation is `RELEASED` (WIRE-VLAN-2). When a pending join of the port is on
  that allocation already, that row owes the removal instead, and a live reservation whose port
  has no other pending join gets one on no allocation, under `JOIN_REASON`; a row of the port
  that is on none already becomes that one. Before that, each
  pending join of an ended reservation on a stored allocation, one with a pinned reason apart,
  is turned into an owed removal, attempts 0, no claim, as the terminal teardown leaves a
  started join (WIRE-L2-9). A port whose reservation has no allocation of the number gets no
  row. One INFO line with the action `l2_rows_written_from_runs` carries the counts `to_join`,
  `to_remove` (the rows turned included), and `without_allocation`. No other row is written and
  no driver is called. The step runs under `LOCK TABLE reservation_wiring_state,
  vlan_assignments, l2_port_assignments IN EXCLUSIVE MODE` on PostgreSQL, in the order the
  writers take them, so every write of the three waits for it and plain reads go on. A second
  run finds the rows and writes none, and the downgrade undoes nothing. Only stored runs are
  read, and a join an admin made through `POST /execute` counts for nothing. A row written for
  a port that is out of the VLAN already costs one removal, which succeeds and changes nothing
  (WIRE-L2-3). \
  Enforced in: `services/execution/migrations/versions/0036_joins_of_the_run_history_have_rows.py` (`upgrade`, `write_rows`, `ports_to_take_up`, `JOIN_REASON`, `REMOVAL_REASON`) \
  Pinned by: `services/execution/tests/test_joins_of_the_run_history.py` (`test_which_ports_get_a_row`, `test_a_port_whose_row_an_admin_settled_is_out_of_the_number`, `test_which_rows_of_another_reservation_hold_the_port`, `test_a_port_a_row_names_is_left_as_it_is`, `test_the_row_joins_or_removes`, `test_the_retry_finishes_the_rows`, `test_the_allocation_named_is_one_that_reaches_the_switch`, `test_a_pending_join_on_a_released_allocation_does_not_hide_the_port`, `test_a_port_owing_two_removals_keeps_one_pending_join`, `test_a_row_on_no_allocation_becomes_the_pending_join`, `test_a_pending_join_of_an_ended_reservation_owes_its_removal`, `test_an_ended_reservation_gets_no_pending_join`, `test_a_join_turned_into_a_removal_is_counted`, `test_both_reasons_are_ones_the_retry_drives`, `test_the_counts_are_logged`); `services/execution/tests/test_joins_of_the_run_history_live_pg.py` (`test_which_ports_get_a_row`, `test_the_retry_finishes_the_rows`, `test_a_row_on_no_allocation_becomes_the_pending_join`, `test_no_membership_is_written_while_the_migration_runs`)
- **WIRE-VLAN-1.** `find_or_assign_allocation` returns the existing ACTIVE allocation of
  the reservation that reaches the component being allocated for (WIRE-VLAN-2's
  reachability test), the oldest when several do, so a cable change never gives one
  reservation a second number inside one component; otherwise it inserts one ACTIVE
  allocation. A reservation that already holds a reachable allocation is answered from
  its own rows without looking up any other reservation's switches. \
  Enforced in: `services/execution/app/services/vlan_service.py` (`find_or_assign_allocation`, `_reachable_active`) \
  Pinned by: `services/execution/tests/test_vlan_service.py` (`test_assign_vlan_idempotent`, `test_assign_vlan_concurrent_same_reservation_idempotent`, `test_same_reservation_reuses_reachable_allocation_after_cable_change`, `test_idempotent_path_does_not_walk_other_reservations`); `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_cable_change_keeps_one_allocation_and_scope_for_one_reservation`)
- **WIRE-VLAN-2.** The uniqueness scope is reachability on the current cabling graph
  (#1003): a number held by an ACTIVE allocation anywhere in the connected component of
  the switches being allocated for, transit switches included, is never given to
  another reservation. An allocation reaches the component when its stored `fabric_id`
  equals the component's current fabric id, or when cabling's CURRENT fabric id for any
  of its anchor switches (`switch_device_ids` plus `defined_switch_ids`) does; the
  stored `fabric_id` is only the key at creation time and is never compared alone. A
  number is also counted through the rows that name it: a port that is joined (`ACTIVE`)
  keeps its VLAN number counted as in use on its own switch, whatever its allocation's
  status and list of switches say, and so does a row that still owes its port's removal
  (`FAILED` intended `RELEASED`, whatever its reason), and a pending join (`FAILED` intended
  `ACTIVE`) on an `ACTIVE` allocation, whose port may have landed. The numbers in use are those
  of every other reservation's ACTIVE allocation that reaches the component, those of a released
  allocation that reaches it while its VLAN is being deleted (WIRE-VLAN-14), and those that such a
  row of another reservation keeps in use (`_numbers_kept_by_rows`), when cabling's CURRENT
  fabric id for the row's own switch is the component's, or when the row's allocation is
  `RELEASED` and reaches the component by the same test. The row's switch counts because the
  allocation may not list it: a scope refresh rewrites `switch_device_ids` from the current
  wiring, a release trims from `defined_switch_ids` the switches it deleted the VLAN on, and
  a cable by which the allocation reached the switch may have been removed under a port that
  is joined. A row counts no longer than it is in one of these states: it stops in the
  write that settles it, when the port's removal succeeded or was settled, or that moves a
  pending join to another allocation. A pending join that never landed is counted as long as it
  is pending, also at the attempts cap, and ends as any pending join does (WIRE-VLAN-4). A `RELEASED`
  allocation with an owed row exists when it was released before the row was first
  written on it (a lost join's owed undo, a frozen join's park, a first join that
  failed and was parked later) or by a release from before WIRE-VLAN-4 kept it. The
  reservation's own rows do not hold a number from its own re-allocation. Each
  number counts once. A settled row (`RELEASED`) counts for nothing, and neither does a
  pending join on a `RELEASED` allocation: it records no
  owed removal (a lost join's owed undo becomes such a row once its removal succeeded),
  the build retry re-resolves its allocation (WIRE-RETRY-8), and a park (its intent
  gone, its reservation ended) makes it a row that owes the removal, counted from then
  on. A new allocation takes the reservation's preferred VLAN (derived from its id, 2 to
  4094) when that is none of these numbers, else the lowest free one. The read, choice,
  and insert run under one transaction-scoped advisory lock (`herd-execution-vlan-allocation`);
  the partial-unique index on (fabric_id, vlan_id) stays as a backstop, and an insert
  that trips it recomputes, at most five times, then raises `VlanAllocationContended`, a
  plain `RuntimeError`. A retry pass records it on its joins (WIRE-RETRY-8). A fork save does
  not: its event is redelivered (WIRE-CONSUME-10) with nothing driven, recorded, or stamped
  on L2 and L3, because the refusal says nothing of the numbers left, and the redelivery,
  seconds later, most often applies the whole save. The same
  number may be used in two components that share no cable. Fabric lookups are
  memoized per pass, and one answer stands for every device it names, so one allocation costs at most
  one lookup per component that holds a switch being allocated for, an anchor switch of a live
  allocation, of a held one, or of a `RELEASED` one such a row names, or the switch of such a row.
  With a cabling that does not name the devices it is at most one per such switch. The rows
  are one read, which looks at every `ACTIVE`, owed, and pending row: they come from a partial index of
  the rows that are not `RELEASED` while such rows are the smaller part of the table, and the
  planner picks the join to their allocations, which can be a scan of `vlan_assignments`. It
  answers one result for each allocation and switch, not one for each port, and loads an
  allocation only when it is `RELEASED` (on PostgreSQL 16, the read with its results taken
  into the service: with 4,000 allocations of two switches each and 100,000 rows, 9 ms when
  2,000 of the rows are `ACTIVE`, 40 ms when 50,000 are, and 50 ms when all are; 28 ms with
  10,000 rows, all `ACTIVE`; the read of the 4,000 `ACTIVE` allocations beside it takes about
  80 ms. With 30,000 `ACTIVE` allocations and 100,000 `ACTIVE` rows, 450 ms beside 600 ms). \
  Enforced in: `services/execution/app/services/vlan_service.py` (`find_or_assign_allocation`, `_reachable_active`, `_numbers_kept_by_rows`, `_keeps_its_number_in_use`, `allocation_reaches`, `allocation_anchor_switches`, `FabricResolver`, `Fabric`, `_derive_vlan_id`, `_MAX_ASSIGN_RETRIES`, `_ALLOCATION_LOCK_KEY`); `services/execution/app/services/l2_membership_service.py` (`_owes_removal`); `services/execution/app/models/vlan_assignment.py` (`uq_vlan_active_per_fabric`) \
  Pinned by: `services/execution/tests/test_vlan_service.py` (`test_derive_vlan_id_range`, `test_assign_vlan_conflict_same_fabric`, `test_assign_vlan_loses_race_retries_onto_free_vlan`, `test_assign_vlan_race_with_own_redelivery_retry_finds_own_row`, `test_assign_vlan_same_id_different_fabric`, `test_cable_change_between_joins_keeps_numbers_distinct`, `test_cable_removed_split_components_may_reuse_number`, `test_defined_switch_counts_as_an_anchor`, `test_row_inserted_before_the_lock_is_seen_under_it`); `services/execution/tests/test_a_refused_number_stops_only_its_own_joins.py` (`test_a_number_lost_to_concurrent_writers_is_redelivered`); `services/execution/tests/test_vlan_service_edges.py` (`test_assign_vlan_raises_on_persistent_contention`, `test_fabric_resolver_memoizes_and_does_not_cache_failures`, `test_one_answer_stands_for_every_member_it_names`, `test_a_number_held_on_a_joined_switch_is_found_by_one_answer`); `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_cable_change_between_two_reservations_joins_keeps_numbers_distinct`); `tests/integration/test_vlan_assignment.py` (`test_vlan_ids_stay_distinct_across_a_cable_change_between_joins`); `services/execution/tests/test_allocation_held_while_removal_owed.py` (`test_a_number_another_reservation_owes_a_removal_on_is_not_the_preferred_pick`, `test_a_number_an_active_row_names_is_held_while_its_allocation_is_released`, `test_a_number_is_held_while_a_retry_has_claimed_the_row_owing_the_removal`, `test_a_held_number_is_not_the_lowest_free_pick_either`, `test_a_settled_row_or_a_pending_join_on_a_released_allocation_holds_nothing`, `test_the_reservation_s_own_owed_row_does_not_block_its_own_number`, `test_a_held_number_out_of_reach_does_not_block`, `test_reach_of_a_held_number_is_judged_on_the_current_graph`, `test_a_number_owed_on_a_switch_the_allocation_no_longer_lists_is_held`, `test_a_held_number_is_free_again_once_its_row_is_settled`, `test_an_owed_undo_holds_its_released_number_until_the_removal_succeeds`); `services/execution/tests/test_allocation_held_while_removal_owed_live_pg.py` (`test_a_failed_leave_keeps_the_number_from_another_reservation_until_it_is_settled`, `test_a_number_an_earlier_release_left_under_an_owed_row_is_not_assigned`, `test_the_release_and_a_failure_write_in_either_order_keep_the_invariant`, `test_a_failure_committed_while_the_release_waits_on_the_row_lock_keeps_the_allocation`, `test_a_failed_leave_uncommitted_while_the_release_runs_keeps_the_allocation`); `services/execution/tests/test_a_joined_port_keeps_its_number_counted.py` (`test_what_keeps_a_number_counted_on_a_switch`, `test_a_reservation_s_own_row_keeps_no_number_from_it`, `test_a_save_takes_a_number_that_is_not_counted`, `test_the_count_ends_when_an_owed_removal_is_settled`, `test_every_joined_port_s_number_is_counted`, `test_a_number_that_is_counted_already_asks_for_no_switch`, `test_a_released_allocation_s_lists_are_read_again_under_the_lock`, `test_the_switch_of_many_joined_ports_is_answered_and_asked_for_once`, `test_a_joined_port_s_switch_with_no_answer_assigns_nothing`); `services/execution/tests/test_a_joined_port_keeps_its_number_counted_live_pg.py` (`test_what_keeps_a_number_counted_on_a_switch`, `test_a_join_recorded_before_the_read_is_counted`, `test_a_row_that_changes_between_the_reads_stays_counted`, `test_two_saves_at_once_beside_a_joined_port`, `test_the_picker_with_ten_thousand_joined_rows`); `tests/integration/test_vlan_assignment.py` (`test_a_joined_port_whose_cable_is_removed_keeps_its_number_counted`)
- **WIRE-VLAN-3.** When every number in reach is in use, held numbers of WIRE-VLAN-2
  included, allocation raises `NoFreeVlanNumber` (`No free VLAN IDs in fabric ...`) and
  inserts nothing; a free number is still found when every other one is in use, a held
  number that is also ACTIVE elsewhere counting once. A reservation holds one number per
  allocation it has there, normally one per component, however many of its ports a failed
  leave, a failed join, or its end with the switch unreachable leaves `FAILED`. \
  A refusal stops only the joins of its component, in a fork save (issue #2231) and in a
  retry (WIRE-RETRY-8) alike. The save drives its removals, its joins in other components,
  and its Layer 3 pass, and its version is stamped, so nothing is dead-lettered and the
  retry tick tries the refused joins up to `WIRING_RETRY_MAX_ATTEMPTS` (WIRE-RETRY-8), about
  ten minutes at the defaults. After that a number that becomes free is not used by itself,
  since the stamped version leaves the lag sweep nothing to apply: a person joins the port,
  with a manual retry or with a fork save that keeps it. No switch is asked for a refused join. One function
  records it for both passes, `record_refused_join`: the port has a row `FAILED` intended
  `ACTIVE`, unclaimed, with one more attempt and the fixed reason `no free VLAN number in the
  switch's cabling component`. A port with no pending join gets a new row that names no
  allocation (the nil allocation), beside a row that owes a removal when it has one. A
  pending join keeps its row and its allocation, and is written only while it is as the pass
  read it and no other pass holds it. When another pass, which may have read an older fork,
  has released that row or turned it to its removal meanwhile, a save records its refusal on
  the port as it stands then, on a new row or on another pending join of the port, and a
  retry records nothing. The one
  written is the port's oldest pending join. Two cases differ. When it names an `ACTIVE`
  allocation, which does not reach the component (one that does is the answer, WIRE-VLAN-1),
  the refusal is recorded on the port's pending join that names no allocation, and the oldest
  is left as it is; with no such row the oldest is parked there as an owed removal in the
  same commit as a new row, as the start of a join parks it (WIRE-L2-9), so the retry drives
  no join on it.
  A port that owes the removal of a lost join gets no row: that row becomes the pending join
  once the removal succeeded (WIRE-VLAN-4). \
  So a refused join holds no number. A new row names no allocation; one that keeps its
  allocation names one that is `RELEASED` or no longer exists, which no release considers
  and which a pending join does not hold (WIRE-VLAN-2). The refusal is recorded under the
  reservation's wiring state (`hold_wiring_state`), and on an ended reservation nothing is
  recorded: the teardown reads a row committed before the freeze and releases one that names
  no allocation with no driver call, since no switch was asked for the port, and settles one
  that keeps an allocation as any pending join (WIRE-TEARDOWN-6);
  a row written after it is read by no teardown and driven by no retry. Each refused
  join of a save logs one warning with the action `wiring_save_allocation_refused`,
  `reservation_id`, and `switch_id`. \
  The refusals are recorded after every number of the pass was resolved and before its first
  L2 driver call. On each switch the removals still come before the joins (WIRE-L2-3), and a
  refused join is no call, so it moves no other call. The removals of the save cannot free a
  number for its own refused joins: a reservation with a member in the component has its
  allocation there, and is answered with that instead of refused (WIRE-VLAN-1). \
  Enforced in: `services/execution/app/services/vlan_service.py` (`find_or_assign_allocation`, `NoFreeVlanNumber`); `services/execution/app/services/l2_join_numbers.py` (`resolve_add_allocations`, `drivable_joins`, `record_refused_join`); `services/execution/app/services/nats_consumer.py` (`_reconcile_l2_memberships`) \
  Pinned by: `services/execution/tests/test_vlan_service_edges.py` (`test_assign_vlan_raises_when_all_in_use`); `services/execution/tests/test_allocation_held_while_removal_owed.py` (`test_a_nearly_full_pool_still_assigns_its_last_free_number`, `test_a_pool_whose_last_free_number_is_held_refuses_with_a_permanent_error`, `test_each_ending_with_the_switch_down_holds_one_number`); `services/execution/tests/test_a_refused_number_stops_only_its_own_joins.py` (`test_every_part_of_a_save_but_the_refused_joins_is_applied`, `test_a_join_refused_again_is_recorded_on_the_same_row`, `test_a_pending_join_keeps_the_released_allocation_it_names`, `test_of_two_pending_joins_the_oldest_records_the_refusal`, `test_a_pending_join_on_a_number_out_of_reach_is_parked_there`, `test_a_pending_join_that_names_no_allocation_records_it_for_one_out_of_reach`, `test_an_owed_removal_keeps_its_row_beside_the_refused_join`, `test_a_port_that_owes_a_lost_join_s_removal_gets_no_second_row`, `test_a_join_another_pass_drives_is_left_to_it`, `test_a_save_without_the_port_settles_the_refused_join_undriven`, `test_at_the_attempts_cap_no_tick_drives_it_and_a_save_does`, `test_a_save_with_every_join_refused_still_defines_a_new_switch_between`, `test_the_end_after_the_refusal_settles_the_row_undriven`, `test_a_save_whose_reservation_ended_meanwhile_records_no_refusal`, `test_a_tick_that_wrote_the_row_after_the_refusal_is_not_overwritten`, `test_a_refusal_is_recorded_only_on_the_row_as_read`, `test_a_tick_that_read_an_older_fork_leaves_the_refused_port_a_join`, `test_the_port_s_other_pending_join_out_of_reach_is_parked_when_the_first_is_gone`, `test_an_unanswered_fabric_lookup_is_redelivered`, `test_each_refused_join_of_a_save_is_logged_once`); `services/execution/tests/test_refused_join_leaves_the_batch_going_live_pg.py` (`test_a_save_applies_everything_but_the_refused_joins`, `test_a_freeze_waits_for_the_record_of_a_refusal_and_the_teardown_reads_its_row`, `test_the_record_of_a_refusal_waits_for_a_freeze_and_writes_no_row`); `tests/integration/test_l2_reconcile.py` (`test_l2_save_refused_a_number_applies_the_rest_and_the_retry_joins_later`)
- **WIRE-VLAN-4.** An allocation is released when no membership row that is not `RELEASED`
  names it (`named_by_an_unreleased_membership`), read in the release's own `UPDATE`. One
  function decides it, `release_allocation_if_orphaned`, and nothing else is asked anywhere:
  a member (`ACTIVE`), an owed removal (`FAILED` intended `RELEASED`), and a join that was
  started or has failed (`FAILED` intended `ACTIVE`) each keep the allocation they name,
  whatever their reason, attempts, claim, or freeze, and a row on another allocation, or on
  none, keeps nothing here. That one question is enough because a row names the allocation
  before a switch is asked for a port in its number (WIRE-L2-9), and leaves that state only
  when the port's removal succeeded or was settled. \
  The checks differ only in which allocations they ask about. The per-pass check: after a
  membership pass (`_apply_l2_memberships`, shared by the reconcile, the teardown, and both
  retry channels), each allocation a removal in that pass touched; a port moved within one
  fabric keeps its allocation. The reservation-wide check (#1497, ADR 0018 D11),
  `_release_reservation_orphaned_allocations`, asks about every ACTIVE allocation of the
  reservation that one read finds named by no such row (`reservation_orphaned_allocations`): at
  the end of every full L2 reconcile (in the early return it takes when there is no membership
  delta, before its scope refresh and define step, so a memberless allocation is not defined
  and deleted in one pass), at the end of every terminal teardown's L2 step, including one that
  finds no L2 row, and, on a frozen reservation, after an admin's settle of an L2 row by hand
  (WIRE-RETRY-30) and after each retry pass's apply of the reservation's L2 rows, tick and
  manual alike, also when that apply raised an `Exception` (before the error is recorded as the
  reservation's skip or raised). The retry tick's check (#2563) asks about the allocations of
  every ended reservation that no such row names, a batch a tick (WIRE-RETRY-33), so one whose
  pass was cut off before its own check is released by a later tick. So an allocation a pass left with no member when it raised
  midway (a switch or template read failing after a removal on another switch) is released by
  the next of those passes to complete, and one a retry pass left so on a frozen reservation,
  which gets no later reconcile, by that same retry pass. A retry pass of a reservation that is
  not frozen runs only the per-pass check. A candidate read that fails raises before anything
  is released: the reconcile's or teardown's message is redelivered, and on a retry pass the
  exception is that reservation's, as one from its apply is (WIRE-RETRY-26). \
  The release is a compare-and-swap (#1357): the allocation row is locked `FOR UPDATE` in its
  own statement, then one `UPDATE` sets `RELEASED` and `released_at` only while the row is
  `ACTIVE` and no such membership row names it, and the row count decides the winner. The
  lock comes first (#1413), so the `UPDATE`'s snapshot is taken after any start or record that
  held the row has committed, and sees its membership row. A pass whose `UPDATE` matches
  nothing drives no `delete_vlan`, leaves `defined_switch_ids` alone, raises nothing, and goes
  on with the next allocation; one INFO line with the `vlan_assignment_id` says why
  (`_log_kept_allocation`): the action `vlan_release_held_for_failed_row` when a `FAILED` row
  names the allocation, `vlan_release_lost_race` when another pass released it. An allocation
  its members alone keep is the ordinary case and logs nothing, and the reservation-wide check
  logs nothing for one it did not take as a candidate. The winner's deletes (WIRE-VLAN-11)
  start from the row as re-read after the release, so a switch whose definition was committed
  before that re-read is undefined too. A row moves between `ACTIVE` and `FAILED`, and between
  the two directions of `FAILED`, in one write, so every snapshot sees it in a state that keeps
  the allocation it names. \
  What ends the hold is the row being `RELEASED`: its removal succeeded, or it was settled with
  no driver call (WIRE-LEDGER-16). A pending join becomes an owed removal first when its intent
  is gone, its reservation ended, or its port joined on another allocation (WIRE-STALE-2,
  WIRE-TEARDOWN-6, WIRE-RETRY-6, WIRE-LEDGER-3, WIRE-L2-8). The pass that settles the row then
  releases the allocation at its tail, or a later reservation-wide check does. \
  The join side (#1413): no membership is committed `ACTIVE` on an allocation that is not
  `ACTIVE`. Both the start of a join and its record lock the allocation row `FOR SHARE`
  while its status is `ACTIVE` (`hold_active_allocation`) and hold the lock to their commit;
  the lock is shared, so joins of one allocation do not wait for each other. A start that
  finds the allocation `RELEASED` drives nothing (WIRE-L2-9). A record finds it `RELEASED`
  only when the row its pass started has been released by another pass since, which a live
  claim does not allow (WIRE-L2-9). It then writes no `ACTIVE` row and parks nothing
  (WIRE-LEDGER-12): its session is rolled back, one WARNING line is logged with the action
  `l2_join_lost_to_allocation_release`, `reservation_id`, and `vlan_assignment_id`, and its
  add is undone in the same pass and the same logged-in switch session (`_undo_lost_join`,
  no lock held): when an ACTIVE membership on that exact (switch, port), of any reservation,
  sits on an ACTIVE allocation holding the same number, the port belongs in that number and
  nothing is driven (log action `l2_join_undo_superseded`); otherwise one `remove_from_vlan`
  of the port from the number the add used is driven, with its own execution run, and a
  failure is logged with the action `l2_join_undo_failed`. The outcome is written through
  `record_l2_failed` by the id of the row the pass started, one more attempt, its allocation
  kept: when the undo succeeded or was superseded, intended `ACTIVE` with the reason
  `VLAN allocation released before the join was recorded; pending re-allocation` (on a
  frozen reservation a pending release, WIRE-LEDGER-17), and the build retry re-allocates it
  (WIRE-RETRY-8); when the undo failed, or ended by an `Exception` or
  `asyncio.CancelledError`, intended `RELEASED` with the reason
  `VLAN allocation released after the join was driven; pending removal from its number`
  (`JOIN_UNDO_PENDING_REMOVAL`), and the undo's exception is raised again after that write.
  Before that write the session is rolled back, since the undo may have ended inside a flush
  or a commit. When the write itself raises an `Exception`, one line is logged at ERROR with
  the action `l2_join_undo_owed_write_failed` and the class name only, and the undo's
  exception, not the write's, is raised. `GeneratorExit`, `KeyboardInterrupt`, and
  `SystemExit` are not caught. \
  A row under `JOIN_UNDO_PENDING_REMOVAL` keeps naming its allocation until a removal
  succeeds: the release-direction retry channels drive it with that allocation's number, a
  release-direction failure write keeps the reason (by key and by row id) unless the
  failure's own reason is a pinned non-retryable one (WIRE-LEDGER-16), and its success
  (`settle_undone_join`, one `UPDATE` that also requires the row to be on the allocation the
  removal drove, the reservation not to be frozen, and, since #2132, no other live row of
  the port in the join direction, `ACTIVE` or a pending join; such a row is released
  instead) turns the row into a pending join, `FAILED` intended `ACTIVE`, attempts 0, the
  lost-join reason, which the build retry re-allocates on a later pass; on a frozen
  reservation the success releases the row as any removal does (WIRE-LEDGER-9). A settle
  whose `UPDATE` matches other than exactly one row writes nothing and rolls its session
  back. While the row owes that removal the apply drives no add, define, or build write for
  the port (`membership_owes_undo`), the FAILED flip of WIRE-LEDGER-2 refuses the row, a
  join recorded on a frozen reservation (WIRE-LEDGER-4) leaves it as it is and undoes its
  own add at once (a WARNING line with the action `l2_frozen_join_left_owed_row` names that
  join's allocation; an undo that fails or ends by any exception logs
  `l2_frozen_join_undo_failed` with the class name only), the stale-build park takes only a
  row still intended `ACTIVE`, a key-based build failure leaves it as it is, and the build
  retry does not drive it. The frozen park and a key-based build failure leave a row an
  earlier frozen join parked (`FROZEN_JOIN_PENDING_REMOVAL`) as it is in the same way. The
  terminal teardown removes the port of such a row too (WIRE-TEARDOWN-6). \
  A removal planned on another allocation (the retry's loaded copy, or the reconcile's delta,
  read before another writer moved the row) neither settles nor releases a row on a different
  one, `FAILED` or `ACTIVE` (`release_l2_membership` given the driven allocation,
  WIRE-LEDGER-9). The keyed writers that read a row and then write it by the ORM read it `FOR
  UPDATE` (`record_l2_failed` by key, `release_l2_membership`, `park_stale_l2_build`, and the
  frozen-holder park of WIRE-LEDGER-12), so one that waited on another's lock re-reads the row
  as committed and never rewrites a row released meanwhile. The returns of `record_l2_failed`
  that write nothing commit, so its lock is not held past the call. The existing-ACTIVE
  short-circuit of a record writes no ACTIVE row and takes no allocation lock. On SQLite the
  lock clauses render nothing. \
  Limits by decision: a row the retry tick does not drive keeps its allocation until something
  else ends the hold. A row at the attempts cap waits for a manual retry (WIRE-RETRY-13), but
  for a started join whose claim has ended, which the tick drives (WIRE-L2-9); a pending join
  of a live reservation also for a fork save, which drives it or, without its port, removes it.
  A pinned removal waits for the admin re-drive of the ended reservation when its reason is a
  broken package, a missing template, or withheld field data (WIRE-RETRY-21), and on a live
  reservation for a fork save that puts its port back; a removal owed on a switch that no
  longer exists waits, once the reservation has ended, for an admin's settle by hand
  (WIRE-RETRY-27). A pinned pending join waits for a fork save that keeps its port and, once
  the reservation has ended, for that settle too. `docs/OPERATIONS.md`, "VLAN numbers held by a
  failed membership", says what an operator sees and does. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_release_orphaned_allocations`, `_undo_lost_join`, `_apply_one_vlan_action`, `_apply_l2_memberships`, `_release_reservation_orphaned_allocations`, `_log_kept_allocation`, `_reconcile_l2_memberships`, `_teardown_from_ledgers`); `services/execution/app/services/vlan_service.py` (`release_allocation_if_orphaned`, `hold_active_allocation`, `reservation_orphaned_allocations`, `named_by_an_unreleased_membership`); `services/execution/app/services/l2_membership_service.py` (`record_l2_membership_active`, `record_l2_failed`, `settle_undone_join`, `release_l2_membership`, `membership_owes_undo`, `port_holds_number_live`, `JOIN_LOST_ALLOCATION_RELEASED`, `JOIN_UNDO_PENDING_REMOVAL`); `services/execution/app/services/wiring_due.py` (`reservation_frozen`); `services/execution/app/services/wiring_retry_service.py` (`_reattempt_l2_rows`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_reconcile_last_release_frees_allocation`, `test_reconcile_move_within_fabric_keeps_allocation`); `services/execution/tests/test_l2_membership_service.py` (`test_a_join_on_an_active_allocation_is_recorded_active`, `test_a_join_on_an_allocation_that_is_not_active_fails_the_row`, `test_the_lost_join_reason_is_retryable_and_names_no_pinned_prefix`, `test_a_lost_join_is_selected_by_the_build_retry`, `test_a_lost_join_logs_one_line_with_its_action`, `test_a_lost_join_parks_no_other_reservations_row`, `test_a_frozen_join_on_a_released_allocation_is_still_parked_for_removal`, `test_a_lost_retry_join_writes_by_row_id_and_never_inserts`, `test_a_lost_retry_join_writes_the_row_it_holds`); `services/execution/tests/test_vlan_service.py` (`test_release_cas_releases_an_active_orphan_and_nothing_else`, `test_release_cas_loses_on_a_row_that_is_not_active`, `test_release_cas_loses_when_a_membership_joined_since_the_check`, `test_release_cas_is_held_by_a_failed_member_in_either_direction`, `test_release_cas_second_release_of_one_row_loses`); `services/execution/tests/test_allocation_held_while_removal_owed.py` (`test_the_per_pass_check_keeps_an_allocation_while_a_failed_row_names_it`, `test_the_per_pass_check_still_releases_an_allocation_no_failed_row_names`, `test_the_per_pass_check_goes_on_after_an_allocation_it_keeps`, `test_the_guarded_release_itself_refuses_while_a_failed_row_names_it`, `test_a_failed_re_add_keeps_the_number_until_the_port_is_removed_or_joined`, `test_the_reservation_s_own_failed_rows_never_block_its_own_re_add`, `test_a_failed_leave_keeps_its_allocation_through_the_apply_s_tail`, `test_a_failed_teardown_removal_keeps_its_allocation_and_the_tick_then_frees_it`, `test_the_retry_s_successful_removal_frees_the_number`, `test_a_failed_retry_keeps_the_number_held`, `test_a_removal_beside_a_holder_in_another_number_is_driven_and_frees_the_number`, `test_the_admin_redrive_frees_a_number_held_by_a_pinned_package_failure`, `test_the_manual_retry_route_frees_a_held_number`, `test_a_row_at_the_attempts_cap_holds_the_number_until_a_manual_retry`, `test_a_row_whose_switch_is_gone_holds_the_number_and_the_warning_counts_it`, `test_a_fork_save_that_drops_a_pending_join_removes_the_port_and_frees_the_number`, `test_the_tick_parks_a_pending_join_no_longer_intended_and_the_next_one_frees_it`, `test_the_end_of_the_reservation_removes_a_pending_join_and_frees_the_number`, `test_a_pending_join_at_the_attempts_cap_is_joined_by_a_manual_retry_or_a_save`, `test_a_pinned_row_of_a_live_reservation_is_settled_by_joining_the_port_again`, `test_a_join_started_before_the_teardown_is_removed_once_its_claim_has_ended`); `services/execution/tests/test_allocation_held_while_removal_owed_live_pg.py` (`test_a_failed_re_add_keeps_the_number_until_the_port_is_removed_or_joined`, `test_a_failed_leave_keeps_the_number_from_another_reservation_until_it_is_settled`, `test_the_reservation_s_own_re_add_finds_its_allocation_and_takes_its_row_back`, `test_the_release_and_a_failure_write_in_either_order_keep_the_invariant`, `test_a_failure_committed_while_the_release_waits_on_the_row_lock_keeps_the_allocation`, `test_a_failed_leave_uncommitted_while_the_release_runs_keeps_the_allocation`); `tests/integration/test_l2_reconcile.py` (`test_l2_failed_leave_keeps_its_row_and_allocation_when_the_port_joins_again`, `test_l2_failed_leave_holds_its_number_until_the_retry_removes_it`, `test_l2_failed_re_add_keeps_the_allocation_until_the_port_joins_again`); `services/execution/tests/test_nats_consumer_vlan_definitions.py` (`test_release_lost_to_a_concurrent_release_drives_no_delete`, `test_release_lost_to_a_concurrent_join_keeps_the_allocation_active`, `test_release_loser_never_touches_a_reallocation_of_the_same_number`, `test_release_deletes_from_the_row_as_released_not_the_copy_read_before`, `test_two_interleaved_release_passes_release_and_undefine_once`, `test_a_held_allocation_logs_no_lost_race_line`, `test_an_allocation_already_released_is_left_with_one_line`, `test_joins_of_a_switch_whose_define_lost_are_parked_not_driven`); `services/execution/tests/test_vlan_release_cas_live_pg.py` (`test_two_concurrent_releases_of_one_allocation_have_exactly_one_winner`, `test_a_join_committed_after_the_orphan_check_keeps_the_allocation_active`, `test_the_loser_never_touches_a_new_allocation_of_the_same_number`); `services/execution/tests/test_vlan_join_release_race_live_pg.py` (`test_a_join_holding_its_lock_makes_the_release_wait_and_lose`, `test_a_release_holding_its_lock_makes_the_join_wait_and_lose`, `test_two_joins_of_one_allocation_do_not_wait_for_each_other`, `test_a_retry_join_whose_start_waits_on_a_release_that_wins_is_not_driven`, `test_a_removal_planned_on_one_number_leaves_a_row_owing_another_on_a_used_ledger`, `test_a_release_holding_its_row_lock_makes_a_keyed_owed_write_record_a_fresh_row`, `test_a_stale_build_park_waiting_on_a_release_never_rewrites_the_released_row`); `services/execution/tests/test_wiring_retry_l2.py` (`test_a_retry_join_that_loses_its_allocation_writes_only_the_row_it_loaded`, `test_a_lost_first_join_is_undone_and_left_for_re_allocation`, `test_a_lost_first_join_whose_undo_fails_owes_the_removal_on_the_old_number`, `test_a_lost_first_join_whose_undo_raises_owes_the_removal_and_raises`, `test_the_undo_is_skipped_only_when_a_live_membership_holds_the_number_on_the_port`, `test_a_lost_join_on_a_reservation_frozen_meanwhile_is_left_for_removal`, `test_a_lost_retry_join_is_undone_and_its_failed_undo_stays_owed`, `test_an_owed_removal_converges_remove_then_re_allocate_then_add`, `test_a_reconcile_add_for_a_port_that_owes_a_removal_is_not_driven`, `test_the_flip_and_the_failure_writes_keep_a_row_on_the_number_it_owes_a_removal_from`, `test_the_teardown_removes_a_port_that_owes_a_removal`, `test_an_owed_removal_is_superseded_only_by_a_live_holder_of_its_number`, `test_a_cancelled_undo_records_the_removal_as_owed_and_stays_cancelled`, `test_a_failed_owed_write_after_a_cancelled_undo_is_logged_and_the_cancel_wins`, `test_a_lost_join_rolls_back_its_park_of_a_frozen_holder_before_the_undo`, `test_a_failed_undo_written_by_key_leaves_a_concurrent_active_row_and_owes_its_own`, `test_a_frozen_join_never_moves_a_row_parked_for_a_landed_add_off_its_number`, `test_a_frozen_join_left_off_an_owed_row_still_parks_a_frozen_holder`, `test_a_removal_planned_on_one_number_never_settles_a_row_that_owes_another`, `test_the_release_skips_a_row_moved_onto_another_allocation`, `test_a_settlement_with_no_driver_call_spares_a_row_moved_onto_a_real_number`, `test_a_frozen_join_left_off_an_owed_row_is_undone_at_once`, `test_the_stale_build_park_leaves_a_row_already_in_the_release_direction`, `test_an_undo_interrupted_inside_a_flush_still_records_the_owed_removal`, `test_an_undo_ended_by_a_closing_or_exiting_exception_writes_nothing`, `test_a_key_based_build_failure_leaves_a_landed_add_or_active_row_as_it_is`, `test_a_removal_planned_on_one_number_leaves_a_row_recorded_active_on_another`); `services/execution/tests/test_reservation_wide_allocation_check.py` (`test_a_reconcile_that_raised_between_switches_leaks_no_allocation_on_redelivery`, `test_a_teardown_that_raised_between_switches_leaks_no_allocation_on_redelivery`, `test_a_teardown_with_no_l2_rows_left_still_releases_the_leaked_allocation`, `test_the_check_releases_exactly_when_the_condition_holds`, `test_a_failed_join_committed_after_the_candidate_read_keeps_the_allocation`, `test_a_failed_join_holds_the_allocation_it_names_and_no_other`, `test_an_expired_claim_holds_nothing_on_a_frozen_reservation`, `test_a_failed_release_row_holds_its_own_allocation_and_no_other`, `test_a_released_row_naming_the_allocation_holds_nothing`, `test_the_no_delta_check_runs_before_the_define_step`, `test_a_retry_pass_that_raised_between_switches_on_a_frozen_reservation_leaks_nothing`, `test_a_retry_pass_on_a_live_reservation_does_not_run_the_check`, `test_a_claimed_release_row_holds_nothing_on_a_frozen_reservation`, `test_a_join_ending_after_the_teardown_releases_only_what_it_holds`, `test_the_candidates_are_the_reservations_own_orphans_oldest_first`, `test_a_failed_candidate_read_releases_nothing`, `test_a_failed_join_in_the_same_pass_does_not_keep_the_leaked_allocation`, `test_a_redelivered_wiring_changed_leaves_no_memberless_allocation`); `services/execution/tests/test_reservation_wide_allocation_check_live_pg.py` (`test_a_join_committed_between_the_candidate_read_and_the_update_keeps_the_allocation`, `test_the_check_reads_its_own_reservation_on_a_used_ledger`, `test_a_failed_join_that_names_no_allocation_holds_none`, `test_a_failed_join_committed_while_the_release_waits_on_the_row_lock_is_seen`, `test_the_check_keeps_the_allocation_of_a_first_join_in_flight`, `test_a_first_join_holding_its_lock_makes_the_check_wait_and_lose`, `test_a_save_that_removes_the_port_of_a_retried_nil_join_waits_for_it`, `test_a_teardown_against_a_reconcile_whose_first_join_is_in_flight`, `test_a_row_owing_a_lost_joins_removal_holds_only_the_allocation_it_names`); `services/execution/tests/test_l2_ledger_predicates.py` (`test_settling_refuses_two_owing_rows_and_leaves_nothing_for_the_next_commit`); `services/execution/tests/test_l2_owed_removal_keeps_its_row.py` (`test_an_owed_undo_beside_a_tracked_join_is_released_not_turned_into_a_join`, `test_an_owed_undo_alone_still_becomes_a_pending_join`, `test_two_saves_keep_the_allocation_and_the_port_s_row_on_it`); `services/execution/tests/test_a_join_is_recorded_before_it_is_driven.py` (`test_a_number_is_held_until_its_last_port_is_out`, `test_random_histories_keep_every_number_a_port_is_in_and_no_other`)
- **WIRE-ORDER-1.** `stamp_last_applied` inserts the wiring state row or raises its
  version in one statement, a compare-and-swap (`INSERT ... ON CONFLICT DO UPDATE ...
  WHERE` the stored version is null or lower, issue #2107) decided by the database
  against the committed row, so two writers in either order leave the higher version;
  it never lowers the version and never touches `frozen` or `frozen_at`. \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`stamp_last_applied`) \
  Pinned by: `services/execution/tests/test_l1_assignment_service.py` (`test_stamp_last_applied_inserts_row_when_absent`, `test_stamp_last_applied_advances_existing_row`, `test_stamp_last_applied_never_regresses`, `test_stamp_last_applied_advances_a_row_another_session_inserted`, `test_stamp_last_applied_sets_a_row_whose_marker_is_null`, `test_stamp_last_applied_keeps_frozen_and_frozen_at`, `test_stamp_last_applied_does_not_lower_a_higher_value_another_session_wrote`); `services/execution/tests/test_wiring_lag_sweep_live_pg.py` (`test_two_stamp_writers_leave_the_higher_version`)
- **WIRE-FREEZE-1.** `freeze_reservation_wiring` sets `frozen` true, inserting the row if
  absent (an insert race flips the winner's row); no code sets it back to false. Since
  #1501 it also sets `frozen_at` to the current time, only on the transition to frozen
  (an insert, or a row it reads as not frozen, the insert race's winner included): a
  row already frozen keeps its `frozen_at`, so a redelivered terminal event does not
  move it, and a row frozen before the column existed keeps NULL. The write waits for each
  record of a build that holds the state row (WIRE-LEDGER-4), a few statements each, and
  holds no other lock while it waits. \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`freeze_reservation_wiring`, `_set_frozen`) \
  Pinned by: `services/execution/tests/test_l1_assignment_service.py` (`test_freeze_inserts_row_when_absent`, `test_freeze_is_idempotent`, `test_freeze_loses_race_flips_winners_row_frozen`); `services/execution/tests/test_frozen_wiring_warning.py` (`test_the_first_freeze_stamps_frozen_at_and_a_redelivery_keeps_it`, `test_freezing_a_row_that_was_not_frozen_stamps_it`, `test_a_row_frozen_before_the_column_existed_keeps_no_time`, `test_a_freeze_that_loses_its_insert_race_stamps_only_an_unfrozen_winner`); `services/execution/tests/test_wiring_record_under_state_live_pg.py` (`test_the_end_of_a_reservation_follows_a_record_that_read_it_as_not_ended`, `test_two_records_and_a_freeze_end_in_order`)
- **WIRE-CLAIM-1.** A claim is one `UPDATE` matching the row id, status `FAILED`, and
  `claimed_until` null or in the past, which sets `claimed_until` to now plus the
  budget (WIRE-CLAIM-3)
  only when the direction its call site is about to drive is admitted, and returns the row's
  `claimed_until` (#1496). The directions are ACTIVE for `connect_ports` and an L3 provision
  (an `add_to_vlan` is claimed by the write that starts it, WIRE-L2-9), and RELEASED for
  `disconnect_ports`, `remove_from_vlan`, and an L3 deprovision. A direction is admitted
  when the row's `intended` equals it, and RELEASED is also admitted when the row's
  reservation is frozen (`direction_admits`): a frozen reservation's wiring only ever
  leaves, so a release planned before a writer that does not compare direction moved the row
  to intended ACTIVE is still admitted, and it drives what the pass PLANNED. For L1 (one
  wire per row) that settles the row. For L3 and L2, content that writer added in the window
  (a newer route a key-based failure write recorded, a re-pointed allocation) is neither
  driven nor kept in the record, as before #1496: the pin is recorded RELEASED over a route
  that was never removed, or the stale VLAN's membership is removed and the re-pointed one
  is not. That is the stale-content window #1481 tracks (pinned as known limits). A build
  never gets the frozen exception. The frozen fact is a correlated EXISTS on
  `reservation_wiring_state` inside the same statement; freezing is forward-only
  (WIRE-FREEZE-1, WIRE-ORDER-1), so the one stale read is a freeze committed after the
  statement's snapshot, including one that commits while the claim waits on the row's lock
  (the re-check after the wait sees the row's new version, not the new freeze). It reads as
  not frozen and the release is refused: safe for exclusion (it never drives), but on a
  frozen reservation that refusal is the unsettled case, and the row waits FAILED intended
  ACTIVE like the rows below. No row returned means the claim is lost (the row joins
  `lost`). A row returned with a stamp other than this claim's is refused for direction: no
  value changes (the UPDATE still runs, so on Postgres it writes a new row version and holds
  the row lock until its commit, with the stamp written back as it was), no execution run
  and no driver call follow for it (an L1 or L2 switch's shared login and logout still run;
  an L3 pin is claimed before its login, so nothing runs for it), and the row joins
  `wrong_direction`, not `lost`, so it reads back by its status (`still_failed` while
  FAILED). The compare and the classification come from that one statement, so neither
  refusal can be mistaken for the other. A refused row stays claimable in the direction it
  then intends, and a later retry drives it there, except a FAILED intended-ACTIVE row on a
  frozen reservation, which no retry drives (the tick leaves it out as a frozen build and
  the manual retry reports it `frozen`, as before #1496). On every layer the teardown's read
  of FAILED rows parks and removes such a row (WIRE-TEARDOWN-6; L1 and L2 since #1501),
  unless it became FAILED intended ACTIVE after that read, and then nothing drives it. The
  teardown's exceptions, each left FAILED intended ACTIVE: an L1 or L2 row with a pinned
  reason, an L1 row under another retry pass's live claim (a holder that dies leaves it so),
  an L1 or L2 row whose key (and, on L2, allocation) also has an ACTIVE row, and an L3 pin
  the teardown parked over which a retry holder's partial-failure write then lands (section
  13). A key-based build failure written after the freeze is a pending release
  (WIRE-LEDGER-17), and one that read the reservation as not frozen commits before the
  freeze, so the teardown reads it. This closes a retry pass that planned a build from an
  older read claiming and connecting, adding, or provisioning a row another pass parked
  intended RELEASED since (the #1496 reproduction), and, with WIRE-CLAIM-10, that pass
  undoing the park with a failure it records before its claim; it also refuses a planned
  release over a row that intends ACTIVE again on a reservation that is not frozen. It does
  not close the two windows #1481 tracks, in which the direction still matches: a retry pass
  that validated intent before a save and connects after an apply that passed over the row
  without parking it (on L1 a save's apply did so before #2283, and parks it since,
  WIRE-STALE-1), and a retry planned from older content that drives it over a newer failed
  attempt. An expired stamp is reclaimable with no reaper. \
  Enforced in: `services/execution/app/services/wiring_claim.py` (`WiringRowClaims`, `unclaimed`, `direction_admits`); `services/execution/app/services/wiring_due.py` (`reservation_frozen`); `services/execution/app/services/nats_consumer.py` (`_apply_one_port_action`, `_apply_one_vlan_action`, `_apply_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_wiring_claim.py` (`test_claim_stamps_the_budget_and_a_second_claimant_loses`, `test_a_row_no_longer_failed_cannot_be_claimed`, `test_claim_expiry_lets_a_new_pass_take_a_dead_holders_row`); `services/execution/tests/test_wiring_claim_direction.py` (`test_the_claim_holds_a_row_only_in_the_direction_it_intends`, `test_a_row_another_pass_holds_is_lost_in_either_direction`, `test_a_row_no_longer_failed_is_lost_in_either_direction`, `test_an_apply_drives_a_row_only_in_the_direction_it_intends`, `test_a_build_planned_before_a_park_is_not_driven_over_it`, `test_the_manual_endpoint_reports_a_direction_refusal_still_failed`, `test_the_tick_counts_a_direction_refusal_still_failed_not_in_progress`, `test_on_a_frozen_reservation_a_release_is_claimed_whatever_the_row_intends`, `test_a_release_planned_before_a_flip_to_active_settles_only_when_frozen`, `test_a_build_over_a_released_row_is_refused_on_a_frozen_reservation`, `test_a_frozen_release_refused_by_a_flip_to_active_no_longer_strands_the_pin`, `test_a_removal_of_a_pin_that_gained_a_route_is_left_to_the_next_tick`); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_a_park_between_a_pass_plan_and_its_claim_refuses_the_build`, `test_the_direction_compare_and_its_frozen_exception_on_postgres`)
- **WIRE-CLAIM-2.** Every success flip, release, failure write (by key or by row id),
  stale park, frozen park of an own FAILED row, and park of a pending join whose port
  joins on another allocation (WIRE-LEDGER-3) sets `claimed_until` to null (a
  failure write by row id only when WIRE-CLAIM-8 lets it write, and a write by key only
  on a row no other pass holds, WIRE-STEP-2). The parks of the two passes that drive a parked row's removal themselves,
  with no claim, are the exception: the terminal teardown's (#1814) and the
  wiring_changed reconcile's stale parks (#1823). Called with `hold` (the pass's
  `ParkHolds`), a park of a row no other pass holds sets `claimed_until` to the park's
  time plus the hold (the teardown's one switch walk, renewed switch by switch, on L3 one
  row's claim budget, WIRE-TEARDOWN-6; the reconcile's one row's claim budget, WIRE-CLAIM-3,
  WIRE-STALE-1) and records the row and that stamp;
  a park with `hold` of a FAILED row already intended `RELEASED` under another pass's
  live claim writes nothing and answers None, and one of a row still intended `ACTIVE`
  under another pass's live build claim writes nothing and answers None too (WIRE-STEP-2).
  The start of a step writes the row and its claim together (WIRE-STEP-1), and the teardown
  that turns a started build into an owed removal keeps the claim. The teardown's renewal (`ParkHolds.renew`) writes a new stamp
  only over the stamp the pass last wrote, so it never extends or overwrites another
  pass's. The release or key-based failure write of the removal the
  pass then drives sets the stamp to null, and when the pass ends for any reason (it
  returned, raised an Exception, or was cancelled) `ParkHolds.clear` sets each recorded
  row's `claimed_until` to null where it still equals that exact stamp, so a stamp a
  later claim wrote is left as it is; a started step's only when the pass raised an Exception,
  since a cancelled one may still have its call on a worker thread. Only a process that dies mid-pass leaves a hold,
  which then expires by time. \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`record_l1_connect`, `release_l1_connection`, `record_l1_failed`, `park_stale_l1_build`); `services/execution/app/services/l2_membership_service.py` (`record_l2_membership_active`, `release_l2_membership`, `record_l2_failed`, `park_stale_l2_build`); `services/execution/app/services/route_service.py` (`record_route_active`, `release_route_membership`, `record_route_failed`, `park_stale_route_build`); `services/execution/app/services/wiring_claim.py` (`park_hold_stamp`, `ParkHolds`, `park_holds_cleared_at_end`); `services/execution/app/services/nats_consumer.py` (`_teardown_from_ledgers`, `handle_wiring_changed`) \
  Pinned by: `services/execution/tests/test_wiring_claim.py` (`test_l1_success_flip_clears_the_claim`, `test_l1_release_clears_the_claim`, `test_l1_row_identity_failure_write_clears_the_claim`, `test_l1_key_upsert_failure_write_clears_an_ended_claim`, `test_an_l2_stale_build_park_leaves_a_started_join_to_its_holder`, `test_l3_success_flip_clears_the_claim`, `test_l3_release_clears_the_claim`); `services/execution/tests/test_frozen_wiring_settles.py` (`test_only_a_holding_park_keeps_the_row_held`, `test_a_failed_teardown_removal_clears_the_hold_for_the_next_tick`, `test_an_l2_park_of_a_row_already_in_the_release_direction`, `test_a_teardown_that_raised_after_its_park_leaves_the_row_due_at_once`, `test_a_cancelled_teardown_keeps_the_claim_of_the_call_it_was_in`, `test_the_teardowns_clear_leaves_a_stamp_it_did_not_write`, `test_a_row_moved_during_its_removal_is_due_once_the_claim_has_ended`, `test_a_teardown_clear_that_fails_is_logged_and_raises_nothing`, `test_a_hold_nobody_cleared_expires_by_time`); `services/execution/tests/test_wiring_pass_park_holds.py` (`test_a_row_a_pass_parked_is_held_through_its_own_removal`, `test_a_park_of_a_row_another_pass_is_removing`, `test_a_holding_park_over_an_unclaimed_release_row_keeps_its_values`, `test_a_reconcile_that_raised_inside_the_removal_leaves_the_row_due_at_once`, `test_a_reconcile_hold_nobody_cleared_expires_after_one_row_budget`, `test_a_failed_reconcile_removal_clears_the_hold_for_the_next_tick`); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_a_claim_landing_inside_a_holding_l1_or_l2_park_waits_and_then_loses`)
- **WIRE-CLAIM-3.** The claim budget of a drive of N driver actions is three attempts
  times N times `EXECUTION_TIMEOUT_SECONDS`, plus N times the in-line backoff (0.6 s),
  plus, while `ALLOW_DRIVER_PIP_INSTALL` is on, N times the dependency install's 60
  seconds (one install per action, WIRE-DRIVER-8, #1495; counted for every action while
  the flag is on, whether or not the package needs it), rounded up to the next whole
  minute strictly after that sum, computed in whole milliseconds; there is no setting
  of its own. An L1 row and an L2 remove are three actions (the switch's login, the
  row's own op, the switch's logout): 5 minutes at the defaults (8 with the flag on),
  and for every whole-second timeout the plain round-up of the sum, as before #1482,
  with at least 1.2 seconds of slack whether the flag is on or off, except at the short
  timeouts named below. An L2 add is four, one more for the undo of a join that lost its
  allocation (#1413, WIRE-VLAN-4), written with the row the join starts on
  (`JOIN_DRIVER_ACTIONS`, `claim_budget(4)`, WIRE-L2-9): 7 minutes at the defaults (11 with the
  flag on). The row stays claimed while its call's result is tried for, up to 60 seconds
  (CFG-EXEC-25, #2386), so this budget is never less than the round-up of what the row is
  held for: every action but the login and the logout, each at its worst case and with 60
  seconds more. With the flag off that is 2 minutes in place of 1 for a timeout of 1 to 6
  seconds, and for an L2 add 3 in place of 1 or 2 for 1 to 9 seconds and 4 in place of 3 for
  10 to 14; at every other whole-second timeout, and with the flag on, it changes nothing.
  An L3 pin is claimed for the same three-action budget, whatever the number of its routes, and
  the pass that drives it renews the claim between its calls (WIRE-CLAIM-13). \
  The sum counts every attempt's sandbox timeout, every backoff sleep, and with the flag on each
  action's install timeout; time outside it is each action's time outside those timers (the two
  execution-run writes, of which the result's can take a minute, the worker-thread hops, the
  sandbox's temp-file I/O, the fork and exec of the install and driver children before their
  timers start, the kill and reap after a timeout). Before #1495 the install ran on every attempt
  and no budget counted it, so one action could spend 180 seconds outside the sum. A 60-second
  install per action adds a whole number of minutes to every row, so the slack figures in
  this rule hold with the flag on as with it off. \
  Every pass claims the row of each change it starts for the budget of that change (WIRE-STEP-1),
  a save and the teardown as a retry does. The wiring_changed reconcile's stale park, made at the
  row's own step, holds the row for the three-action budget on every layer (#1823, WIRE-STALE-1 to
  WIRE-STALE-3). The terminal teardown's park, made before its layer's first driver call, holds an
  L1 row or an L2 membership one switch's walk at a time (`switch_walk_budget`: the worst case of
  the switch's login, removals, and logout, each with an allowance of 1 second
  (`L3_ACTION_UNTIMED_OVERHEAD_ALLOWANCE_MS`, not a measured bound), plus two switches' reads and
  driver load, `switch_preparation_ms`, 251.6 s at the defaults; 13 minutes for a switch of
  one row, 88 for one of 50), renewed at the start of every switch, and an L3 pin for the
  three-action budget, renewed between the calls too (WIRE-TEARDOWN-6). \
  Enforced in: `services/execution/app/services/wiring_claim.py` (`claim_budget`, `install_ms_per_action`, `WiringRowClaims`, `switch_walk_budget`, `switch_preparation_ms`); `services/execution/app/services/nats_consumer.py` (`_apply_l3_adjacency`, `_run_driver_with_retry`); `services/execution/app/services/route_service.py` (`park_stale_route_build`) \
  Pinned by: `services/execution/tests/test_wiring_claim.py` (`test_with_pip_install_on_the_budget_counts_one_install_per_action`, `test_claim_budget_covers_one_row_worst_case_drive`, `test_claim_budget_scales_with_the_driver_timeout`, `test_the_one_row_budget_is_unchanged_for_l1_and_l2`, `test_a_rows_budget_outlives_its_calls_and_the_tries_for_their_results`, `test_no_other_pass_takes_a_row_while_its_result_is_tried_for`, `test_l1_and_l2_rows_claim_with_their_row_budget`); `services/execution/tests/test_frozen_wiring_settles.py` (`test_an_l3_holding_park_is_held_for_one_rows_budget_whatever_its_routes`); `services/execution/tests/test_wiring_pass_park_holds.py` (`test_the_switch_walk_budget_at_the_defaults`, `test_the_switch_walk_budget_covers_the_switch_and_never_less_than_a_row`)

## 5. API surface

| Method | Path | Auth | Answers | Rules |
|---|---|---|---|---|
| POST | `/reservations/{reservation_id}/wiring/redrive-pinned-releases` | admin or superadmin JWT (`require_admin`) | 200 `{reservation_id, results: [...]}`, each result carrying `outcome`; 401, 403, 409, 503 | WIRE-RETRY-21 to WIRE-RETRY-24 |

| POST | `/reservations/{reservation_id}/wiring/{layer}/{row_id}/settle` | admin or superadmin JWT (`require_admin`) | 200 `{reservation_id, layer, id, status, outcome, allocation_check, allocations}`; 401, 403, 404, 409, 422 | WIRE-RETRY-27 to WIRE-RETRY-31 |

The admin re-drive (issue #1199) and the settle by hand (issues #2177 and #2191) are
execution's only user-facing wiring routes. Users
read wiring status and retry failed rows through reservations' `GET /{id}/wiring-status`
and `POST /{id}/wiring/retry` (`reservations.md`, RES-FORK-4 and RES-FORK-18), which
forward to the internal routes in section 7. Execution's run-listing routes (`GET /runs`) belong to
`operations-and-observability.md`.

## 6. Events

This area publishes only dead-letter copies.

| Subject | Producer | Staged when | Consumers | Payload keys | Rules |
|---|---|---|---|---|---|
| `herd.reservations.dlq.execution` | execution consumer | a message is undecodable or not a JSON object, raises `PermanentEventError`, or fails at its fifth delivery (published directly, not through an outbox) | none; retained in the `HERD_DLQ` stream for inspection and replay | the original message bytes, unchanged | WIRE-CONSUME-8, WIRE-CONSUME-9, WIRE-CONSUME-11, WIRE-CONSUME-13 |

Events consumed from `HERD_RESERVATIONS` (all produced by reservations, section 6 of
`reservations.md`):

| Subject | What this area does | Rules |
|---|---|---|
| `herd.reservations.wiring_changed` | ordered apply of the fork's wiring | WIRE-ORDER-2 to WIRE-ORDER-14 |
| `herd.reservations.cancelled`, `completed`, `failed` | freeze, then tear down from the ledgers | WIRE-DISPATCH-3, WIRE-TEARDOWN-1 to WIRE-TEARDOWN-6 |
| `herd.reservations.created` | no wiring (health tiers only) | WIRE-DISPATCH-1 |
| `herd.reservations.updated` | no wiring (dynamic teardown of removed devices only) | WIRE-DISPATCH-2 |
| `herd.reservations.provision_requested` | not wiring; `dynamic-resources.md` | WIRE-GATE-1 |
| any other subject on the stream | logged and acked | WIRE-DISPATCH-4 |

## 7. Internal API

| Method | Path | Auth | Caller | Answers | Rules |
|---|---|---|---|---|---|
| GET | `/internal/reservations/{reservation_id}/wiring-status` | `X-Internal-Token` | reservations (wiring status proxy) | `{reservation_id, last_applied_fork_version, frozen, connections: [...]}`, each row with `switch_name`, `settle_token`, and `settled_by_hand` | WIRE-STATUS-1 to WIRE-STATUS-6, WIRE-STATUS-11, WIRE-STATUS-12, WIRE-STATUS-14 |
| POST | `/internal/reservations/{reservation_id}/wiring/retry` | `X-Internal-Token` | reservations (wiring retry proxy) | `{reservation_id, results: [...]}`, each result carrying `outcome` | WIRE-RETRY-1 to WIRE-RETRY-12, WIRE-STATUS-5, WIRE-STATUS-6 |
| POST | `/internal/wiring/unreleased-ports` | `X-Internal-Token` | cabling (before it makes a connection shared, ADR 0019) | `{held: [{device_id, port, reservation_id, layer}]}` | WIRE-PROT-8, WIRE-PROT-9 |

No route in this table is mounted on a replica started with `EXECUTION_POLLER_ONLY=true`
(WIRE-STATUS-7).

## 8. Features

### 8.1 Consuming reservation events

**What it does.** Execution listens to every reservation lifecycle event and processes
them one at a time, so wiring work happens in the order reservations announced it. A
message that cannot be processed is retried with a delay and, failing that, set aside
for an operator.

**Surfaces.** `start_nats_consumer` and `process_batch` in
`services/execution/app/services/nats_consumer.py`, started from
`services/execution/app/main.py`; the shared helpers in
`services/common/herd_common/jetstream.py`. Subjects are listed in section 6.

**Rules.**

- **WIRE-CONSUME-1.** One durable pull consumer, `execution-consumer`, reads
  `HERD_RESERVATIONS` filtered to `herd.reservations.*`, with `max_deliver` 5, `ack_wait`
  `NATS_ACK_WAIT_SECONDS`, and no `backoff`; its config is created or updated on the
  server before the subscription binds. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`start_nats_consumer`, `NATS_MAX_DELIVER`, `NATS_ACK_WAIT_SECONDS`); `services/common/herd_common/jetstream.py` (`ensure_consumer`) \
  Pinned by: `services/execution/tests/test_nats_consumer_full.py` (`test_start_nats_consumer_success`); `services/execution/tests/test_nats_consumer_heartbeat.py` (`test_ack_wait_is_the_real_effective_window_no_backoff_shrinks_it`); `services/execution/tests/test_config_ack_wait.py` (`test_consumer_module_derives_both_values_from_settings`); `tests/integration/test_nats_consumer_configs_live.py` (`test_consumers_have_real_ack_wait_and_no_backoff`); `services/execution/tests/test_nats_consumer_delivery_policy.py` (`test_the_durable_redelivers_exactly_as_often_as_the_consumer_counts`)
- **WIRE-CONSUME-2.** The loop fetches one message per pull with a 5 second wait; an
  empty wait fetches again, and any other fetch error waits 5 seconds and fetches again.
  Each database session the loop hands the handler is opened from the service's
  session maker and closed when the handler's block ends. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`start_nats_consumer`, `NATS_FETCH_TIMEOUT_SECONDS`) \
  Pinned by: `services/execution/tests/test_nats_consumer_full.py` (`test_start_nats_consumer_loop_fetches_one_message_at_a_time`); `services/execution/tests/test_nats_consumer_delivery_policy.py` (`test_every_fetch_waits_five_seconds`, `test_a_failed_fetch_pauses_five_seconds_before_the_next_fetch`, `test_every_session_handed_to_the_handler_comes_from_the_session_maker_and_is_closed`)
- **WIRE-CONSUME-3.** The consumer never writes the stream's config: it creates
  `HERD_RESERVATIONS` (with no `max_age`) only when the stream is missing, and a failure
  there is logged (`JetStream stream HERD_RESERVATIONS could not be checked or created
  (<class>); ...`) while the consumer setup goes on; when the stream is missing, the
  setup then fails with WIRE-CONSUME-4's setup warning. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`start_nats_consumer`); `services/common/herd_common/jetstream.py` (`ensure_stream_exists`) \
  Pinned by: `services/execution/tests/test_nats_consumer_full.py` (`test_start_nats_consumer_stream_create_failure`); `services/common/tests/test_jetstream.py` (`test_ensure_stream_exists_existing_stream_never_calls_add_stream`, `test_ensure_stream_exists_not_found_triggers_one_add_stream_with_no_max_age`)
- **WIRE-CONSUME-4.** A failed consumer start is logged through the
  `herd_common.jetstream` startup helpers that say nothing retries
  (`log_consumer_connect_failure`, `log_consumer_setup_failure`, and
  `log_consumer_stream_check_failure`, issue #1418; notifications and integration
  moved to the shared runtime, which retries and words its lines so, `integration.md`
  INTEG-CONSUME-3), with the exception class name only (plus a JetStream API error's integer `err_code` on the
  setup and stream-check lines), and the service runs without the consumer until it is
  restarted; nothing retries the connect or the setup in that process, and reservation
  events wait on `HERD_RESERVATIONS` and are processed after a restart that comes while
  they are still within the stream's max age. A cancellation raised by the connect or a
  setup step propagates unlogged. A failed
  connect (bounded, `operations-and-observability.md` OPS-NATS-1) logs `NATS connect
  failed (<class>); not running: execution-consumer. ...` and leaves no connection, so
  the HERD_HEALTH and HERD_DLQ ensures are skipped and the outbox relay publishes
  nothing. A connect that succeeds keeps the connection; a durable setup that raises
  logs `NATS consumer setup failed for durable execution-consumer on stream
  HERD_RESERVATIONS (<class>); not running: execution-consumer; still running: none.
  ...`, and the stream ensures and the outbox relay still use the kept connection. Once
  connected, the client reconnects without limit. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`start_nats_consumer`, `EXECUTION_STREAM`, `EXECUTION_DURABLE`); `services/execution/app/main.py` (`_start_consumer_and_streams`); `services/common/herd_common/jetstream.py` (`connect_nats`, `log_consumer_connect_failure`, `log_consumer_setup_failure`) \
  Pinned by: `services/execution/tests/test_nats_connect_real_client.py` (`test_start_nats_consumer_returns_when_broker_is_down`, `test_consumer_start_with_broker_down_skips_the_stream_ensures`); `services/execution/tests/test_nats_consumer_full.py` (`test_start_nats_consumer_connection_failure`, `test_setup_failure_after_a_good_connect_is_not_called_a_connect_failure`, `test_setup_failure_keeps_the_connection_for_the_stream_ensures`, `test_a_cancelled_start_propagates_the_cancellation`)
- **WIRE-CONSUME-5.** On a migration-managed schema that lacks a model table, the
  consumer start is deferred until the table appears, so events wait on the stream
  instead of failing. \
  Enforced in: `services/execution/app/main.py` (`lifespan`); `services/common/herd_common/consumer_schema_gate.py` (`start_consumer_when_schema_ready`) \
  Pinned by: `services/execution/tests/test_main.py` (`test_lifespan_defers_consumer_on_managed_schema_missing_tables`, `test_lifespan_starts_consumer_immediately_when_schema_ready`)
- **WIRE-CONSUME-6.** While a fetched message is being handled, every unsettled message
  of the batch gets an in-progress signal every half of `ack_wait`, so a slow wiring pass
  is not redelivered; the signal stops for a message as soon as it is settled. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`process_batch`, `NATS_HEARTBEAT_SECONDS`); `services/common/herd_common/jetstream.py` (`process_batch_with_heartbeat`, `heartbeat_interval`) \
  Pinned by: `services/execution/tests/test_nats_consumer_heartbeat.py` (`test_process_batch_heartbeats_a_slow_message_until_it_settles`, `test_heartbeat_interval_is_below_ack_wait`); `tests/unit/test_consumer_heartbeat_wiring.py` (`test_every_pull_consumer_module_uses_the_shared_heartbeat`)
- **WIRE-CONSUME-7.** Every driver call made while handling an event runs on a worker
  thread, so the event loop keeps sending heartbeats while a switch answers. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_run_sandbox`) \
  Pinned by: `services/execution/tests/test_nats_consumer_heartbeat.py` (`test_run_sandbox_runs_off_the_event_loop`)
- **WIRE-CONSUME-8.** A message whose body is not JSON, or is JSON but not an object, is
  published to `herd.reservations.dlq.execution` and acked, logged `nats_poison_message`,
  before the corroboration gate or any handler reads it. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`process_reservation_message`); `services/common/herd_common/jetstream.py` (`decode_event_object`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_process_message_poison_json_routes_to_dlq_and_acks`, `test_process_message_non_object_json_routes_to_dlq_and_acks`); `tests/integration/test_dlq_and_idempotency.py` (`test_poison_reservation_event_is_retained_in_dlq`, `test_non_object_json_event_is_dead_lettered_by_each_consumer`)
- **WIRE-CONSUME-9.** A `PermanentEventError` from the handler dead-letters the message on
  its first delivery and acks it, logged `nats_dlq_permanent` with the delivery count
  (`delivered`). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`process_reservation_message`); `services/execution/app/services/wiring/upstream.py` (`PermanentEventError`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_process_message_permanent_error_dlqs_on_first_delivery`); `services/execution/tests/test_nats_consumer_delivery_policy.py` (`test_a_permanent_failure_without_a_delivery_count_logs_delivery_one`, `test_a_permanent_failure_logs_the_delivery_it_failed_on`)
- **WIRE-CONSUME-10.** Any other exception before the fifth delivery naks the message with
  a delay taken from `NATS_NAK_BACKOFF_SECONDS`: delivery n gets entry n, clamped to the
  last entry. A message with no delivery count, or a count of 0, counts as delivery 1,
  in the delay and in the `delivered` field of this rule's and WIRE-CONSUME-9's log
  lines. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`process_reservation_message`, `NATS_NAK_BACKOFF_SECONDS`); `services/common/herd_common/jetstream.py` (`nak_delay`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_process_message_transient_error_naks_below_max_deliver`, `test_process_message_transient_error_first_delivery_uses_first_schedule_entry`, `test_process_message_transient_error_third_delivery_uses_third_schedule_entry`); `services/common/tests/test_jetstream.py` (`test_nak_delay_clamps_num_delivered_past_schedule_length`); `services/execution/tests/test_nats_consumer_delivery_policy.py` (`test_a_transient_failure_without_a_delivery_count_waits_the_first_delay`)
- **WIRE-CONSUME-11.** At the fifth delivery a failing message is dead-lettered and acked,
  logged `nats_dlq_exhausted`. Where at least one execution replica runs the wiring
  retry channel (`WIRING_RETRY_ENABLED` true, the default), a dead-lettered
  `reservation.wiring_changed` needs no replay: the wiring lag sweep, which runs only
  there, applies the reservation's newest fork version once it has been stored longer
  than the redelivery window and the upstream answers (WIRE-LAG-1 to WIRE-LAG-4, issue
  #2107). With the channel off on every replica no sweep runs, and the version waits
  for a replay or the reservation's next save. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`process_reservation_message`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_process_message_at_max_deliver_routes_to_dlq_and_acks`); `services/execution/tests/test_nats_consumer_delivery_policy.py` (`test_a_failing_message_is_naked_to_the_fourth_delivery_and_dead_lettered_at_the_fifth`)
- **WIRE-CONSUME-12.** A failed dead-letter publish is logged and the message is still
  acked. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_publish_to_dlq`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_process_message_dlq_publish_failure_does_not_propagate`)
- **WIRE-CONSUME-13.** The dead-letter subject has four tokens, so the consumer's
  three-token filter never redelivers it; startup creates or updates the `HERD_DLQ`
  stream over `herd.*.dlq.>` with `NATS_STREAM_MAX_AGE_SECONDS`, and a failure there is
  logged without stopping the service, with the exception class name only (issue
  #1418): `JetStream stream HERD_DLQ could not be created or updated (<class>); if it
  exists, dead-lettered messages are kept on it, and while it is missing a dead-letter
  publish fails and the original message is acked, so it is not dead-lettered and the
  consumer that failed it does not receive it again; it stays only on its source stream,
  up to that stream's max age` (the source streams use limits retention, so the ack
  removes nothing from them). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`NATS_DLQ_SUBJECT`); `services/execution/app/main.py` (`_ensure_dlq_stream`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_dlq_subject_not_redelivered_to_consumer`); `services/execution/tests/test_main.py` (`test_ensure_dlq_stream_binds_shared_stream`, `test_ensure_dlq_stream_swallows_broker_error`)
- **WIRE-CONSUME-14.** A handler that returns normally acks the message. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`process_reservation_message`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_process_message_happy_path_acks`)
- **WIRE-CONSUME-15.** The handler receives the payload's `event_id` as its dedupe key,
  else `<stream>:<sequence>`; the wiring handler does not use it, and a republished
  wiring event is made harmless by the version check and the ledger gates instead
  (WIRE-ORDER-3, WIRE-L1-1, WIRE-L2-3). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`process_reservation_message`, `handle_wiring_changed`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_process_message_keys_on_payload_event_id`, `test_process_message_falls_back_to_stream_sequence_without_event_id`); `tests/integration/test_dlq_and_idempotency.py` (`test_redelivery_does_not_rerun_succeeded_add_to_vlan`)

**Out of scope.** The outbox relay and the producer side of every event
(`reservations.md`, `operations-and-observability.md`); what a dead-lettered
`provision_requested` triggers (`dynamic-resources.md`).

### 8.2 Event corroboration

**What it does.** Because the message bus has no authentication, execution checks each
lifecycle event against the reservations service before it touches any hardware or
ledger, and ignores an event whose claim the reservation's current status does not
support.

**Surfaces.** `_verify_reservation_event` and `_EVENT_CORROBORATION_RULES` in
`services/execution/app/services/nats_consumer.py`; reservations
`GET /internal/{id}` (section 10).

**Rules.**

- **WIRE-GATE-1.** Before any handler runs, an event listed in the gate's table is
  checked against reservations' status for its `reservation_id`: `cancelled`,
  `completed`, and `failed` need any terminal status; `created` needs
  `PENDING_PROVISION` or `ACTIVE`; `updated` needs any non-terminal status;
  `provision_requested` needs `PENDING_PROVISION`; `wiring_changed` needs `ACTIVE`. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_EVENT_CORROBORATION_RULES`, `_verify_reservation_event`) \
  Pinned by: `services/execution/tests/test_nats_consumer_event_verification.py` (`test_event_status_table`, `test_updated_for_a_pending_reservation_is_verified`)
- **WIRE-GATE-2.** A 200 whose status does not corroborate, or a 404, acks the message
  without running the handler, logged `nats_event_unverified` with the reported status
  and a reason; no other answer does (WIRE-GATE-3). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_verify_reservation_event`, `process_reservation_message`) \
  Pinned by: `services/execution/tests/test_nats_consumer_event_verification.py` (`test_unverified_terminal_event_acks_without_running_the_handler`, `test_gate_404_acks_without_running_the_handler`, `test_created_for_a_cancelled_reservation_is_unverified`); `tests/integration/test_event_verification_gate.py` (`test_forged_cancelled_event_for_an_active_reservation_is_ignored`); `tests/integration/test_wiring_changed_reconcile.py` (`test_wiring_changed_for_completed_reservation_does_not_reconnect`)
- **WIRE-GATE-3.** A transport error (a read still incomplete at the 20 second total
  deadline, `INTERNAL_READ_DEADLINE_SECONDS`, included; issue #1498) or any other
  answer from that check (a 5xx, and since #1215 a 401 or 403 during an
  `INTERNAL_API_TOKEN` rotation, a 409, a 422 for a malformed id, or a 200 whose body is
  not a JSON object with a string `status`, issue #2032) raises `TransientUpstreamError`, so the message is nacked and retried,
  and dead-lettered after the backoff schedule when the answer persists (fail closed:
  the handler never runs on it, and the event is never acked unrun). A cancellation
  from outside the read, an outer deadline that expires first included, propagates as
  itself and is never turned into `TransientUpstreamError`. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_verify_reservation_event`); `services/execution/app/services/wiring/upstream.py` (`get_internal`, `INTERNAL_READ_DEADLINE_SECONDS`, `internal_record_found`) \
  Pinned by: `services/execution/tests/test_nats_consumer_event_verification.py` (`test_5xx_raises_transient_upstream_error`, `test_transport_error_raises_transient_upstream_error`, `test_gate_transport_failure_naks_like_any_other_transient_error`, `test_verifier_raises_transient_on_every_status_but_200_and_404`, `test_gate_auth_error_naks_and_never_runs_or_drops_the_event`); `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_cancelled_event_whose_check_is_refused_naks_then_tears_down`); `services/execution/tests/test_upstream_total_deadlines.py` (`test_get_internal_drip_is_cut_at_the_total_deadline`, `test_get_internal_under_the_deadline_returns_the_response`, `test_a_stalled_corroboration_read_naks_the_message`, `test_cancelling_an_internal_read_propagates_and_is_not_transient`, `test_an_outer_timeout_shorter_than_the_read_deadline_is_the_outer_one`); `services/execution/tests/test_peer_body_reads.py` (`test_an_unusable_body_is_transient_and_named_by_its_reason`)
- **WIRE-GATE-4.** An event with no table entry, or with no `reservation_id`, makes no
  call and goes straight to its handler. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_verify_reservation_event`) \
  Pinned by: `services/execution/tests/test_nats_consumer_event_verification.py` (`test_event_outside_the_table_is_not_gated`, `test_missing_reservation_id_skips_the_gate`)
- **WIRE-GATE-5.** Only the status is corroborated; device ids carried in a payload are
  not checked against reservations' record. By decision: the internal status answer
  carries no device list (comment above `_EVENT_CORROBORATION_RULES`). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_EVENT_CORROBORATION_RULES`) \
  Pinned by: none

**Out of scope.** Broker authentication (none exists; see section 13).

### 8.3 What each lifecycle event does here

**What it does.** Of the lifecycle events, only `wiring_changed` builds or changes
wiring, and only the three terminal events remove it.

**Surfaces.** `handle_reservation_event` in
`services/execution/app/services/nats_consumer.py`.

**Rules.**

- **WIRE-DISPATCH-1.** `reservation.created` drives no wiring; it only moves the devices'
  health polling tier. Initial wiring arrives as the `wiring_changed` reservations stages
  at activation (`reservations.md`, RES-FORK-3). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_reservation_event`, `HANDLED_RESERVATION_EVENTS`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_created_drives_only_health_tiers_no_wiring`, `test_retired_wiring_symbols_removed`)
- **WIRE-DISPATCH-2.** `reservation.updated` drives no wiring; an added device is wired
  only by a later fork save, and a removed device's wiring is released through the fork
  prune (WIRE-ORDER-13). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_reservation_event`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_updated_added_only_drives_no_teardown_no_wiring`, `test_updated_removed_devices_drive_dynamic_teardown_only`); `tests/integration/test_device_set_patch_wiring.py` (`test_patch_add_wires_nothing_until_fork_save_and_remove_releases`)
- **WIRE-DISPATCH-3.** A terminal event (`cancelled`, `completed`, `failed`) freezes the
  wiring, then tears down from the ledgers (section 8.12), then runs dynamic-instance
  teardown; one without `reservation_id` is logged and acked with no work. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_reservation_event`, `DYNAMIC_TEARDOWN_EVENTS`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_handle_cancelled_event_dispatches_ledger_teardown`); `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_terminal_event_none_reservation_id_warns_and_skips`)
- **WIRE-DISPATCH-4.** Any other event name, `expiring_soon` included, is logged as
  unknown and acked. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_reservation_event`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_handle_unknown_event`)
- **WIRE-DISPATCH-5.** A failure of the health-tier update never fails the message: the
  handler does not raise and the rest of the event's work still runs. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_reservation_event`) \
  Pinned by: `services/execution/tests/test_health_scheduler_scale.py` (`test_handle_reservation_event_survives_tier_failure`)
- **WIRE-DISPATCH-6.** That failure is logged as a warning,
  `health tier transition failed for reservation <id>`, with the exception attached. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_reservation_event`) \
  Pinned by: none

**Out of scope.** Health tiers (`operations-and-observability.md`); dynamic-instance
creation and teardown (`dynamic-resources.md`).

### 8.4 Ordered apply of fork changes

**What it does.** Every time a reservation's topology fork is saved, healed, or pruned,
execution brings the switches in line with it, applying fork versions in order and
falling back to a full comparison whenever it may have missed something.

**Surfaces.** `handle_wiring_changed` in
`services/execution/app/services/nats_consumer.py`; event
`herd.reservations.wiring_changed` (staged by reservations: RES-FORK-3, RES-FORK-8,
RES-FORK-13, RES-FORK-16); cabling `GET /internal/forks/{id}` (section 10). The wiring
state transitions are WIRE-ORDER-1 and WIRE-FREEZE-1.

**Rules.**

- **WIRE-ORDER-2.** An event missing `reservation_id` or `fork_version` is logged and
  acked with no work. The handler treats a `reservation_id` that is not a UUID the same
  way, before it takes the pass slot (WIRE-LAG-4, issue #2115); on the consumer such an
  event meets the corroboration gate first, whose status read reservations refuses, so
  the gate nacks it (WIRE-GATE-3). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_wiring_changed`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_missing_reservation_id_warns_and_returns_without_raising`, `test_missing_fork_version_warns_and_returns_without_raising`); `services/execution/tests/test_wiring_pass_lock.py` (`test_the_handler_ignores_an_event_whose_id_is_not_a_uuid`)
- **WIRE-ORDER-3.** On a frozen reservation the event is a no-op before any driver call
  and the version is not stamped; a version at or below the last applied one is a no-op. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_wiring_changed`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_frozen_reservation_is_noop_zero_driver_calls`, `test_stale_version_is_noop`, `test_replay_after_success_is_noop`); `tests/integration/test_wiring_changed_reconcile.py` (`test_wiring_changed_stale_replay_no_double_apply`)
- **WIRE-ORDER-4.** Every layer's pass is a full reconcile against the fork's intended set
  (WIRE-ORDER-6), at any version above the last applied one and whether or not the event
  carries `released` and `built`; no pass reads those two (issue #2283). They are the
  cables a save dropped and added, and a line's cross-connect needs every cable of the
  line: a save that moves one end of a line keeps the cable at its other end, so neither
  list holds the pair to disconnect or to connect. Before #2283 the L1 pass applied the
  two lists when the version was exactly one above the last applied, and such a save left
  the switch as it was. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_wiring_changed`, `_apply_wiring_changed`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_each_step_of_a_line_asks_the_switch_for_exactly_its_pairs`, `test_the_next_version_builds_the_forks_pair`, `test_gap_triggers_full_reconcile`, `test_missing_state_is_gap_then_stamped`, `test_heal_at_last_applied_plus_one_takes_full_reconcile`); `tests/integration/test_wiring_changed_reconcile.py` (`test_delta_less_heal_converges_after_initial_staging_failure`); `tests/integration/test_device_set_patch_wiring.py` (`test_moving_the_far_end_of_a_line_in_one_save_rewires_the_switch`)
- **WIRE-ORDER-5.** The L1 pass releases this reservation's ACTIVE pairs that are
  not in the fork's pairs and builds the fork's pairs that are not ACTIVE, but for a pair a
  retry pass is driving at that moment (WIRE-CLAIM-11), a failed one past the retry cap
  (WIRE-STALE-5), and a release settled with no driver call (WIRE-LEDGER-16). Each layer's
  pass reads the reservation's FAILED rows first and its ACTIVE rows after, so a row a retry
  builds between the two reads counts as `ACTIVE`, with the allocation or the routes the
  retry recorded. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_wiring_changed`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_gap_full_reconcile_releases_active_row_no_longer_desired`); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_a_row_a_retry_builds_between_the_two_reads_of_a_pass_is_seen`); `tests/integration/test_wiring_changed_reconcile.py` (`test_fork_save_release_drives_disconnect`)
- **WIRE-ORDER-6.** The fork is read from cabling on every apply, and every layer releases
  what the answer does not hold, so only an answer that says what the fork holds is read as
  intent. Cabling's own "no fork", a 404 whose JSON `detail` is `Fork not found`, reads as
  an empty intended set, so the apply converges everything to released. Any other 404 (a
  missing route, a gateway's page, a body that cannot be read) says nothing about the fork
  (issue #2283): like any other non-200, a 5xx, or a transport error it raises
  `TransientUpstreamError`, the message is nacked, no driver is called on any layer, and
  nothing is stamped. So does a 200 whose body is not readable intent (issue
  #2032): `read_json_body` refuses it, `wires_keyed_by_line` is not true (a cabling from
  before #2283, whose keys do not say which line a wire serves, TOPO-FORK-9),
  `connections` is not a list of objects, a `layer` is
  neither a string nor null, an `L1` hop lacks a UUID device id or a string port at either
  end, or `l3_routes` is neither null nor a list of objects with a UUID `device_id` and a
  string `destination` and `interface`. An id spelled any way but the canonical one
  (upper case, no dashes, braces) is not a UUID here (`is_uuid_text`), because the
  reconcile compares ids as text. Nothing of such an answer is kept and no driver is
  called. The retry channels read intent through the same function (WIRE-RETRY-7). \
  Enforced in: `services/execution/app/services/wiring/upstream.py` (`_fetch_fork_intended_wires`, `_says_no_fork`, `_fork_intent`) \
  Pinned by: `services/execution/tests/test_fork_answer_that_is_not_the_forks.py` (`test_an_answer_that_is_not_the_forks_releases_nothing_on_any_layer`, `test_cablings_own_no_fork_still_converges_every_layer_to_empty`, `test_a_retry_neither_builds_nor_parks_on_such_an_answer`); `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_fork_fetch_404_still_means_empty`, `test_fork_fetch_403_raises_transient`, `test_fork_fetch_422_raises_transient`, `test_upstream_error_on_fork_fetch_raises`, `test_fork_fetch_403_naks_heal_and_preserves_wiring`, `test_a_fork_answer_with_respelled_ids_naks_and_makes_no_driver_call`); `services/execution/tests/test_peer_body_reads.py` (`test_an_unusable_body_is_transient_and_named_by_its_reason`, `test_a_usable_fork_is_read_as_before`)
- **WIRE-ORDER-7.** Only connections whose `layer` is `L1` or absent are used as hops;
  the fork's `l3_routes` are grouped by switch id, and a missing `l3_routes` key means no
  routing intent. \
  Enforced in: `services/execution/app/services/wiring/upstream.py` (`_fetch_fork_intended_wires`, `ForkIntent`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_fetch_fork_intended_wires_200_filters_to_l1_and_defaults_layer`)
- **WIRE-ORDER-8.** The three passes of one apply reconcile against the same intended set,
  read once (WIRE-ORDER-6). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_wiring_changed`, `_reconcile_l2_memberships`, `_reconcile_l3_adjacency`) \
  Pinned by: `tests/integration/test_l2_reconcile.py` (`test_l2_membership_provisions_then_releases_on_fork_save`); `tests/integration/test_l3_intent_execution.py` (`test_fork_save_changing_one_route_drives_delta_and_pin_advances`)
- **WIRE-ORDER-9.** Within one apply the L1 pass runs first (releases before builds on
  each switch), then the L2 pass, then the L3 pass. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_wiring_changed`, `_apply_wiring_pairs`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_move_a_wire_releases_before_builds`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_l3_pass_runs_after_l2_within_one_apply`)
- **WIRE-ORDER-10.** After the three passes the version is stamped, even when rows were
  left FAILED; a raise before that point leaves the version unstamped, so the redelivery
  repeats the whole apply. One raise comes after the three passes: `WiringPairHeld`, for an
  L1 pair a retry pass was driving the other way (WIRE-CLAIM-11) or an L2 port another pass
  was driving to something else than the fork asks for (WIRE-L2-9, WIRE-L2-10). It is a
  `TransientUpstreamError`, so it is nacked and swept like one. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_wiring_changed`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_driver_failure_acks_and_does_not_raise`, `test_upstream_error_raises_for_nak`)
- **WIRE-ORDER-11.** A device or template lookup in inventory reads as not found only
  when inventory answers 404. Every other non-200 (a 401 or 403 during an
  `INTERNAL_API_TOKEN` rotation, a 409, a 422, a 5xx), a 200 whose body is not a JSON
  object, and a transport failure raise `TransientUpstreamError` with the text
  `fetch device <id>: upstream <status>` (or `fetch template <id>: ...`,
  `...: upstream answered with a malformed body (<reason>)`, the reason being
  `read_json_body`'s fixed code, `...: transport error: <message>`;
  a read still incomplete at its 20 second total deadline is a transport failure,
  `...: transport error: TimeoutError`, issue #1498),
  so the event is nacked and no row is pinned with `WIRING_UNRESOLVABLE_REASON`: a
  `wiring_changed` leaves the version unstamped and records nothing for the switch,
  and a terminal teardown leaves the ACTIVE rows of the failing layer and of every
  later layer unchanged (#1203). A FAILED intended-ACTIVE L3 pin is the exception
  that a 5xx shares: teardown parks it intended RELEASED before the switch is read
  (#1001), and the release-direction retry tick finishes it. The read of a switch or its
  template for an allocation's `delete_vlan` is the other exception: it stops only that
  allocation's deletes and is not re-raised (WIRE-VLAN-12). \
  Enforced in: `services/execution/app/services/wiring/upstream.py` (`_fetch_device`, `_fetch_template`, `_inventory_record_or_none`, `get_internal`, `INTERNAL_READ_DEADLINE_SECONDS`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_inventory_read_returns_the_body_on_200`, `test_inventory_read_returns_none_only_on_404`, `test_inventory_read_raises_transient_on_every_other_status`, `test_inventory_read_raises_transient_on_a_malformed_200_body`, `test_inventory_read_raises_transient_on_transport_error`); `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_teardown_inventory_auth_error_naks_and_never_pins`); `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_inventory_auth_error_on_switch_read_raises_and_pins_nothing`); `services/execution/tests/test_upstream_total_deadlines.py` (`test_switch_device_read_deadline_is_the_transient_error_not_absent`, `test_wiring_retry_with_a_stalled_switch_read_answers_503`); `services/execution/tests/test_peer_body_reads.py` (`test_an_unusable_body_is_transient_and_named_by_its_reason`)
- **WIRE-ORDER-12.** Within one upstream reader (`UpstreamReader`) each device, each
  switch's latest config, and each template read through `get_template` is fetched at
  most once when the read answers (a 404 included). A reader lives for one reservation
  event, or for one layer's pass of one retry tick, manual retry, or pinned-release
  re-drive: the entry points open it through `open_reader`, a new one per event or
  pass, or a `fresh()` copy with empty caches when their caller supplied a reader, and
  the retry tick, the manual retry, and the re-drive open none for a layer with no rows
  to drive. A
  read that raises is not remembered by the reader: the next read of that record, in
  the same reader or another, requests it again. The one place a failed read is
  remembered is a single allocation release pass (WIRE-VLAN-12). \
  Enforced in: `services/execution/app/services/wiring/upstream.py` (`UpstreamReader`, `open_reader`); `services/execution/app/services/wiring_retry_service.py` (`reattempt_reservation`, `redrive_pinned_releases`, `run_wiring_retry_tick`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_fetch_context_memoizes_device_and_config_fetches`, `test_fetch_context_caches_answers_and_never_remembers_a_failure`); `services/execution/tests/test_upstream_reader.py` (`test_get_methods_memoize_over_the_read_seam`, `test_fresh_reader_shares_the_client_and_starts_with_empty_caches`, `test_open_reader_without_a_reader_opens_and_closes_one_client`, `test_open_reader_with_a_reader_yields_a_fresh_copy_and_closes_nothing`, `test_manual_retry_given_a_reader_gives_each_pass_its_own_copy`, `test_pinned_release_redrive_given_a_reader_gives_each_pass_its_own_copy`, `test_manual_retry_with_no_reader_opens_one_client_per_pass`, `test_manual_retry_with_nothing_to_drive_opens_no_client`, `test_retry_tick_given_a_reader_gives_each_pass_its_own_fresh_copy`, `test_retry_tick_with_no_reader_opens_one_client_per_pass_and_closes_each`, `test_retry_tick_opens_no_client_for_a_layer_with_no_due_rows`); `services/execution/tests/test_wiring_retry_upstream_isolation.py` (`test_a_blip_in_one_reservations_apply_does_not_stop_anothers_superseded_delete`)
- **WIRE-ORDER-13.** A device removed from an ACTIVE reservation reaches execution as a
  `wiring_changed` at the version cabling's prune appended (RES-FORK-16, TOPO-FVER-4); it
  is applied like any other event, so every connection of a line that ended on the removed
  device is released at that step, and one the fork's lines ask for and the switch does
  not have yet is made. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_wiring_changed`) \
  Pinned by: `tests/integration/test_device_set_patch_wiring.py` (`test_patch_add_wires_nothing_until_fork_save_and_remove_releases`, `test_the_wires_of_a_line_drawn_again_are_released_whole`)
- **WIRE-ORDER-14.** A switch's latest-config lookup in inventory that answers 5xx or
  fails in transport raises `TransientUpstreamError` (nack), and since #1216 so does a
  401 or 403 (an `INTERNAL_API_TOKEN` rotation), and a 200 whose body is not a JSON
  object with an object `config` (issue #2032). A 409, which inventory answers for a
  latest version stored nested deeper than 63 levels (`device-configuration.md`
  CFG-VER-3, #1842), raises `StoredConfigRefused`, an outcome of its own: not
  transient, since a retry gets the same answer until a new version is created, and
  not no config, since the switch's routes are unknown rather than absent. Each of the
  three places that read the lookup refuses the switch with `l3_switch_unconfigured`
  and loads no driver. The drive gate, at either of its reads, answers that reason
  like any of its refusals (WIRE-L3-13, WIRE-L3-16: recorded with no attempt by the
  reconcile, with one by the retry tick). The reconcile's configured-routes read, for
  a newly adjacent switch with no intent and no pin that records routes, records the
  switch FAILED intended `ACTIVE` with no attempt through `record_route_failed`, and
  neither skips the switch nor releases its unapplied FAILED row (WIRE-L3-4). The retry
  channels' configured-routes read, for a FAILED row that records no routes, records
  that row the same way through `record_route_failed`'s compare-and-swap on the row,
  and does not release it. None of the three removes a route: a gate refusal of a
  staying switch keeps its pin (WIRE-L3-13), the reconcile reads the config only for a
  switch with no ACTIVE pin and no pin that records routes, and the retry read only
  for a row that records none. Any other non-200 reads as no config, by decision, since a misread
  there degrades one switch's routes and not a whole desired set (split from
  WIRE-ORDER-11 by #1203, which moved the device and template lookups to 404-only). \
  Enforced in: `services/execution/app/services/wiring/upstream.py` (`_fetch_latest_config`, `_raise_if_token_refused`, `StoredConfigRefused`); `services/execution/app/services/nats_consumer.py` (`_gate_l3_drive_routes`, `_reconcile_l3_adjacency`, `L3_SWITCH_UNCONFIGURED_REASON`); `services/execution/app/services/wiring_retry_service.py` (`_reattempt_l3_rows`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_fetch_latest_config_returns_json_on_200`, `test_fetch_latest_config_returns_none_on_404`, `test_fetch_latest_config_raises_on_5xx`, `test_fetch_latest_config_raises_stored_config_refused_on_409`, `test_sibling_read_raises_transient_on_a_token_refusal`, `test_sibling_read_keeps_reading_other_4xx_as_absent`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_reconcile_records_a_refused_stored_config_failed_never_skips_or_releases`, `test_intent_gate_records_a_refused_stored_config_unconfigured`, `test_retry_tick_records_a_refused_stored_config_failed_never_releases`); `services/execution/tests/test_peer_body_reads.py` (`test_an_unusable_body_is_transient_and_named_by_its_reason`)

**Out of scope.** When reservations stages the event and the ledger that guarantees it
(`reservations.md`, RES-EVENT-2, RES-EVENT-3); what the fork contains (`topology.md`).

### 8.5 Pairing hops into cross-connects

**What it does.** A drawn connection that passes through matrix switches is stored as a
chain of cables. Execution walks each chain to work out which two ports every matrix
switch on it must connect, and refuses to guess when the chain is ambiguous.

**Surfaces.** `_wires_to_switch_pairs` and `_chain_walk_group` in
`services/execution/app/services/nats_consumer.py`.

**Rules.**

- **WIRE-PAIR-1.** Hops are grouped by `edge_key`, which the fork read answers as the key
  of the line each hop serves now, whatever the row stores (TOPO-FORK-27); a cable listed
  twice in one group is one hop. Each group is walked from one end of its chain, and every interior `Layer 1 Switch` gets the pair (port it was entered on,
  port it was left on), with the hop's `physical_connection_id`. Two groups through the
  same switch give that switch two pairs. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_wires_to_switch_pairs`, `_chain_walk_group`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_multi_switch_chain_pairs_both_switches`, `test_two_edges_one_switch_keyed_pairs_correctly`, `test_two_edges_two_switches_both_pair`)
- **WIRE-PAIR-2.** All hops with a null `edge_key` form one group. Since #2283 cabling
  answers a null one only for a row stored with none whose line it cannot tell. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_wires_to_switch_pairs`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_two_edges_one_switch_null_edge_key_fails_safe`, `test_mixed_keyed_and_null_edge_keys`)
- **WIRE-PAIR-3.** A connected part of a group that has a device on more than two hops, or
  does not have exactly two ends, fails every hop in it with
  `WIRING_NOT_SIMPLE_CHAIN_REASON`; a hop from a device to itself fails the same way. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_chain_walk_group`, `_wires_to_switch_pairs`, `WIRING_NOT_SIMPLE_CHAIN_REASON`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_branch_is_not_a_simple_chain_fails_safe`, `test_two_edges_one_switch_null_edge_key_fails_safe`)
- **WIRE-PAIR-4.** A hop whose endpoint device inventory reports missing (a 404,
  WIRE-ORDER-11) fails with
  `WIRING_UNRESOLVABLE_REASON`; recorded hops are applied as recorded and never
  re-routed. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_wires_to_switch_pairs`, `WIRING_UNRESOLVABLE_REASON`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_unresolvable_hop_lands_failed_with_pinned_reason`)
- **WIRE-PAIR-5.** A failed hop is recorded FAILED with attempts 0, keyed on the hop's own
  `device_a_id`, `port_a`, and `port_b`, with intended `ACTIVE`: it is a hop of the intended
  set. On a key that a port pair's row holds it is logged and has no row (WIRE-RETRY-33). \
  Enforced in: `services/execution/app/services/owes_nothing.py` (`record_unpaired_hops`); `services/execution/app/services/nats_consumer.py` (`_apply_wiring_pairs`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_unresolvable_hop_lands_failed_with_pinned_reason`)
- **WIRE-PAIR-6.** When two or more groups each end on one Layer 1 switch, so that their
  hops there pair with nothing, one WARNING line `wiring_hops_pair_with_nothing` names the
  switch (`device_id`) and the `ports`; nothing is connected for them and no row is
  written (issue #2283). That is a canvas with lines drawn to the switch itself, or a fork
  whose lines cabling cannot tell, or three or more lines that share one cable of the
  switch. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_wires_to_switch_pairs`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_wires_that_pair_with_nothing_on_one_switch_are_logged`)

**Out of scope.** How cabling resolves a drawn edge into hops and stamps `edge_key`
(`topology.md`).

### 8.6 Layer 1 cross-connects

**What it does.** For each matrix switch, execution logs in once, disconnects the port
pairs the reservation no longer wants, connects the new ones, and logs out, recording
each confirmed change.

**Surfaces.** `_apply_wiring_pairs` and `_apply_one_port_action` in
`services/execution/app/services/nats_consumer.py`; the ledger functions in
`services/execution/app/services/l1_assignment_service.py`.

**Rules.**

- **WIRE-L1-1.** Per switch: one `login`, then `disconnect_ports` for each release pair
  still believed live, then `connect_ports` for each build pair not already ACTIVE for
  this reservation, then one `logout`. A pair is believed live when its row is ACTIVE or
  FAILED intended `RELEASED`. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_wiring_pairs`); `services/execution/app/services/l1_assignment_service.py` (`pair_needs_release`); `services/execution/app/services/wiring_step.py` (`_may_take`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_move_a_wire_releases_before_builds`, `test_release_of_absent_pair_is_noop`); `services/execution/tests/test_l1_assignment_service.py` (`test_pair_needs_release_true_for_failed_intended_released`, `test_pair_needs_release_false_for_failed_intended_active`); `services/execution/tests/test_l1_ledger_predicates.py` (`test_pair_needs_release_answers_only_for_its_own_live_row`)
- **WIRE-L1-2.** Port pairs are stored sorted, so (a, b) and (b, a) are one pair. \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`canonical_port_pair`) \
  Pinned by: `services/execution/tests/test_l1_assignment_service.py` (`test_canonical_port_pair_both_orders_collide`, `test_record_connect_reversed_order_is_idempotent`, `test_release_matches_reversed_port_order`)
- **WIRE-L1-3.** A switch inventory reports missing or a missing template (a 404,
  WIRE-ORDER-11), or a driver load
  that raises parks every build pair on it FAILED intended `ACTIVE` and every release pair
  still believed live FAILED intended `RELEASED`, attempts 0, with a reason starting
  `WIRING_UNRESOLVABLE_REASON`, and makes no driver call. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_wiring_pairs`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_driver_load_raise_parks_pairs_failed_without_nak`)
- **WIRE-L1-4.** A failed `login` parks the switch's pairs the same way with reason
  `driver login failed: ...` and the login's attempts, and makes no port call. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_wiring_pairs`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_login_failure_parks_pairs_failed_and_skips_port_ops`)
- **WIRE-L1-5.** A failed `logout` changes no pair's outcome. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_wiring_pairs`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_logout_failure_does_not_fail_the_pass`)
- **WIRE-L1-6.** One pair's failure lands its own FAILED row and the pass continues with
  the other pairs and switches. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_one_port_action`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_per_connection_failure_does_not_abort_siblings`)
- **WIRE-L1-7.** A confirmed connect records the pair ACTIVE (WIRE-LEDGER-2) and a
  confirmed disconnect releases it (WIRE-LEDGER-9); the driver receives `port_a` and
  `port_b`. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_one_port_action`) \
  Pinned by: `tests/integration/test_l1_provisioning.py` (`test_l1_ports_connected_on_reservation_create`, `test_l1_two_port_distinct_edges_drive_two_distinct_connect_calls`, `test_l1_ports_disconnected_on_reservation_cancel`)
- **WIRE-L1-8.** Since #2029 one (reservation, switch, canonical pair) key holds at most
  one non-RELEASED row (WIRE-LEDGER-3), and migration 0030 settled the keys that held
  more (WIRE-LEDGER-21); before, the active-pair index covered ACTIVE rows only, and a key
  could hold an ACTIVE and a FAILED row, or two FAILED rows. The order below is kept,
  and decides which row is meant should a key hold more than one (the tests seed such a
  key below the index). Every pick of one row of a key in
  `l1_assignment_service` takes the first in one order, `KEY_ROW_ORDER`: the ACTIVE row,
  then a FAILED row, then a row in any other status, by an explicit rank
  (`ROW_STATUS_RANK`) and never by the string order of the status names; rows of one rank
  oldest first by `created_at`, then by the smaller `id`, the order of WIRE-L3-21. The
  picks are the release gate `pair_needs_release`, the FAILED row a successful connect
  flips (`_find_reusable_failed`), and the row the key-based failure write, the frozen
  park, and the release `release_l1_connection` take (`_key_row_for_write`,
  WIRE-LEDGER-19). So a key holding an ACTIVE row and a FAILED build beside it is judged
  connected, its disconnect is driven, and the disconnect releases the ACTIVE row and
  leaves the FAILED build as it is; a failure by key is written on the ACTIVE row (a
  build failure then changes nothing, WIRE-LEDGER-7); and of two FAILED rows the oldest
  is flipped, parked, written, or released. A caller that knows which row it drove names
  it by id (the retry channels' failure writes, WIRE-LEDGER-8) (#2009). Two callers
  release by key a row they drove: the retry channel's successful disconnect and
  `supersede_release_if_reclaimed`. With one live row per key the key's live row is that
  row whenever it is still live, so neither can release another live row of the key
  instead, the state the #2029 review note described. \
  Enforced in: `services/execution/app/services/l1_assignment_service.py` (`ROW_STATUS_RANK`, `KEY_ROW_ORDER`, `_key_row_for_write`, `pair_needs_release`, `_find_reusable_failed`, `_park_frozen_build`, `record_l1_failed`, `release_l1_connection`) \
  Pinned by: `services/execution/tests/test_wiring_ledger_key_rows.py` (`test_the_release_gate_judges_the_first_row_in_the_key_order`, `test_a_release_failure_by_key_is_written_on_the_first_row_in_the_key_order`, `test_a_build_failure_by_key_changes_neither_row_of_a_key_with_an_active_row`, `test_a_build_over_two_failed_rows_flips_the_oldest_active`, `test_an_l1_connect_on_a_frozen_reservation_parks_the_oldest_of_two_failed_rows`, `test_an_l1_release_by_key_releases_the_first_row_in_the_key_order`); `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_l1_teardown_of_a_key_with_an_active_and_a_failed_row_disconnects_the_active_row`, `test_l1_teardown_of_an_active_row_with_a_failed_twin_releases_it_and_goes_on`); `services/execution/tests/test_wiring_ledger_key_writes_live_pg.py` (`test_the_release_gate_and_a_release_failure_by_key_take_the_first_row`, `test_a_build_failure_by_key_changes_neither_row_of_a_key_with_an_active_row`, `test_a_build_over_two_failed_rows_flips_the_oldest`, `test_a_release_by_key_releases_the_first_row`)

**Out of scope.** Matrix switch command syntax (the driver package, `DRIVERS.md`).

### 8.7 Layer 2 VLAN membership

**What it does.** When a reservation's device is cabled to a layer 2 switch, the switch
port joins a VLAN private to that reservation in the switch's fabric; when the cable
goes, the port leaves it.

**Surfaces.** `_derive_l2_memberships`, `_reconcile_l2_memberships`,
`_apply_l2_memberships`, and `_apply_one_vlan_action` in
`services/execution/app/services/nats_consumer.py`; the ledger functions in
`services/execution/app/services/l2_membership_service.py`.

**Rules.**

- **WIRE-L2-1.** A hop endpoint on a `Layer 2 Switch` whose other endpoint is not a
  `Layer 2 Switch` makes that (switch, port) a member, unless the port is protected,
  which makes no member whatever is at the far end (WIRE-PROT-3); a hop between two
  layer 2 switches (a trunk) makes no member; a hop with a missing endpoint makes none. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_derive_l2_memberships`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_derive_dut_to_l2_joins_switch_port`, `test_derive_l2_to_l2_trunk_contributes_nothing`, `test_derive_through_l1_joins_only_l2_side`, `test_derive_dedups_shared_membership`); `services/execution/tests/test_protected_port_wiring.py` (`test_a_protected_port_is_never_a_member_whatever_is_at_the_far_end`)
- **WIRE-L2-2.** The reconcile adds the intended members that are not ACTIVE and removes
  the ACTIVE members that are not intended. The removals are built from the rows, not
  from the ports (#2203): a port the save does not name gets one removal for each ACTIVE
  row it has, from that row's own number (WIRE-L2-4), also when the port has an ACTIVE
  row on each of two allocations (WIRE-LEDGER-3), oldest row first (`created_at`, then
  `id`; `active_memberships_for_reservation`). So after one save without the port whose
  removals succeed, the reservation has no ACTIVE row for it. A removal that fails is
  owed on its own row (`FAILED` intended `RELEASED`), and the port's other row is settled
  by its own removal. Two rows whose allocations hold one number are each removed, the
  second call a repeat of the first. A pending join of the dropped port on another
  allocation than its ACTIVE row's is settled in the same save too, after the ACTIVE
  rows' removals, under the rule for stale joins (WIRE-STALE-2), unless its reason is
  pinned, which leaves it as it is (WIRE-STALE-1). A save that names the
  port, whichever allocation its join would resolve, adds nothing and removes nothing for
  a port that is ACTIVE, and changes neither of two ACTIVE rows (section 13); a pending
  join beside an ACTIVE row is settled by it (WIRE-L2-8). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_reconcile_l2_memberships`); `services/execution/app/services/l2_membership_service.py` (`active_memberships_for_reservation`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_reconcile_joins_member_and_allocates_vlan`, `test_reconcile_move_a_port_moves_membership_same_vlan`); `services/execution/tests/test_l2_steps_act_on_every_row_of_a_port.py` (`test_each_row_of_a_port_is_settled_on_its_own_allocation`, `test_a_save_that_keeps_the_port_changes_neither_of_its_active_rows`, `test_two_active_rows_of_one_number_are_each_removed`, `test_a_switch_that_cannot_be_driven_owes_both_removals_each_on_its_row`, `test_a_dropped_port_s_pending_join_is_settled_in_the_same_save`, `test_a_dropped_port_s_pending_join_with_no_number_is_released_undriven`, `test_a_dropped_port_s_pinned_pending_join_is_left_as_it_is`, `test_active_rows_are_read_oldest_first_whatever_order_they_were_written_in`); `services/execution/tests/test_l2_steps_act_on_every_row_of_a_port_live_pg.py` (`test_each_row_of_a_port_is_settled_on_its_own_allocation`, `test_two_active_rows_left_by_a_race_are_both_removed_by_one_save`); `tests/integration/test_l2_reconcile.py` (`test_l2_membership_provisions_then_releases_on_fork_save`, `test_l2_membership_moves_to_new_port_same_vlan`, `test_l2_one_save_removes_a_port_from_both_of_its_allocations`)
- **WIRE-L2-3.** Per switch: one `login`, `remove_from_vlan` (`port`, `vlan_id`) for each
  removal still believed live, `add_to_vlan` (`port`, `vlan_id`, `tag` `tagged`) for each
  addition not already ACTIVE whose start was recorded (WIRE-L2-9), then one `logout`. A
  member is believed live when its row is ACTIVE or FAILED intended `RELEASED`. Every
  `remove_from_vlan` HERD drives relies on the driver contract that it touches only the VLAN
  it names ([DRIVERS.md](../DRIVERS.md), "A removal touches only the VLAN it names", #2202);
  HERD does not check a driver against it (section 13). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_l2_memberships`, `_apply_one_vlan_action`); `services/execution/app/services/l2_membership_service.py` (`membership_needs_remove`, `is_membership_active`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_apply_l2_memberships_add_already_active_is_skipped_no_driver_call`, `test_apply_l2_memberships_remove_not_live_is_skipped_no_driver_call`); `services/execution/tests/test_l2_membership_service.py` (`test_membership_needs_remove_true_for_failed_release`, `test_membership_needs_remove_false_for_failed_build`); `tests/unit/test_layer2_driver_contract.py` (`test_srl_l2_removal_touches_only_the_vlan_it_names`)
- **WIRE-L2-4.** A removal drives the VLAN number of the allocation its row points at,
  ACTIVE or already released. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_vlan_ids_for`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_reconcile_settles_stale_failed_join_through_remove`)
- **WIRE-L2-5.** A switch inventory reports missing, a missing template, a driver load
  that raises, or a failed `login` parks the switch's additions FAILED intended `ACTIVE`
  and its removals still believed live FAILED intended `RELEASED`, with no membership
  driver call. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_l2_memberships`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_apply_l2_memberships_switch_not_found_parks_adds_and_removes_failed`, `test_reconcile_template_not_found_parks_add_failed`, `test_reconcile_driver_load_raises_parks_add_failed_no_driver_call`, `test_reconcile_login_failure_parks_add_and_remove_failed_no_port_ops`)
- **WIRE-L2-6.** No `add_to_vlan` is driven without an allocation: `resolve_add_allocations`
  answers, for every switch with an addition, the allocation of its component or the fixed
  reason the component assigns no number (WIRE-VLAN-3), and raises when it can answer
  neither. A row an earlier release left `FAILED` with the nil allocation and the pinned
  reason `recorded hop unresolvable: no VLAN allocation for fabric` is read as any row with
  a pinned reason: a save that keeps the port joins it. \
  Enforced in: `services/execution/app/services/l2_join_numbers.py` (`resolve_add_allocations`, `JoinNumbers`) \
  Pinned by: `services/execution/tests/test_refused_join_leaves_the_batch_going.py` (`test_one_refusal_is_recorded_on_the_rows_of_both_switches_of_the_component`, `test_the_same_reservation_s_join_in_another_component_goes_on`)
- **WIRE-L2-7.** Since #2029 one (reservation, switch, port) holds more than one
  non-RELEASED membership row only on two allocations (WIRE-LEDGER-3: one live row per
  (reservation, switch, port, allocation)), which since #2132 every port whose owed
  removal keeps its row beside a later row of the port leaves, and otherwise only two
  writers racing on the port that named two allocations leave; before, the membership index covered ACTIVE rows
  only, and also an ACTIVE and a FAILED row, or two FAILED rows, on one allocation
  could share a port (migration 0030 settled those, WIRE-LEDGER-21). Every pick of one
  row of a port in `l2_membership_service` takes the first in one order, `KEY_ROW_ORDER`,
  the WIRE-L1-8 order (`ROW_STATUS_RANK`, then `created_at`, then `id`), after the
  port's row on the writer's allocation when the writer names one (`_allocation_first`:
  the FAILED row a join flips or a frozen join parks, and the key-based failure write),
  and, for those writers, among the rows they may take (`_may_serve_allocation`: never a
  row on another allocation that owes a removal, and for a release failure by key that
  names an allocation never an `ACTIVE` row on another allocation either, #2132). A
  picked row that is a pending join on another `ACTIVE` allocation is not written on
  as the writer's own: it keeps that allocation (WIRE-LEDGER-3).
  The picks are the
  remove gate `membership_needs_remove`, the FAILED row a successful join flips or a
  frozen join parks (`_find_reusable_failed`), the row a frozen join re-reads when its
  park matched nothing, the key-based failure write `record_l2_failed`, and the release
  `release_l2_membership` (among the rows its allocation and driver-call filters admit);
  the last two take that row with `LIMIT 1` under the row lock (WIRE-LEDGER-19). So a key
  holding an ACTIVE membership and a FAILED leave beside it has its removal recorded on
  the ACTIVE row, released after a removal or `FAILED` intended `RELEASED` after a failed
  one, and the FAILED leave is left as it is (#2009). The retry channel's writes by row
  id are not picks of this kind: since #2125 each op names the row it was built from
  (`row_id` in the op), so its claim, its failure write, and its read-back name that
  row, and on a port with live rows on two allocations each allocation's op writes
  its own row. Since #2125 the remove gate `membership_needs_remove` is given the
  allocation its removal names and judges the port's row on that allocation first
  (`_allocation_first`), so a row owing the removal from N1 beside a pending join of
  the port on N2 is judged itself, not the join; with no row on that allocation it
  judges the key's first row as before. The add gate `is_membership_active` stays per
  port by design (a port already joined on any allocation needs no add; the pending join
  it gates out is settled, WIRE-L2-8), and so does
  the apply's deferral of a port that owes a lost join's undo (`membership_owes_undo`). \
  Enforced in: `services/execution/app/services/l2_port_drive.py` (`ROW_STATUS_RANK`, `KEY_ROW_ORDER`); `services/execution/app/services/l2_membership_service.py` (`_allocation_first`, `membership_needs_remove`, `_find_reusable_failed`, `record_l2_membership_active`, `record_l2_failed`, `release_l2_membership`) \
  Pinned by: `services/execution/tests/test_wiring_ledger_key_rows.py` (`test_the_release_gate_judges_the_first_row_in_the_key_order`, `test_a_release_failure_by_key_is_written_on_the_first_row_in_the_key_order`, `test_a_build_failure_by_key_changes_neither_row_of_a_key_with_an_active_row`, `test_a_build_over_two_failed_rows_flips_the_oldest_active`, `test_an_l2_release_by_key_releases_the_first_row_in_the_key_order`, `test_a_frozen_l2_join_that_cannot_park_re_reads_the_first_row_in_the_key_order`); `services/execution/tests/test_l2_owed_removal_keeps_its_row.py` (`test_a_retry_failure_lands_on_the_row_of_its_own_allocation`, `test_the_remove_gate_judges_the_row_on_the_removal_s_allocation`, `test_only_an_owed_undo_defers_the_port_s_join`, `test_the_wiring_status_lists_the_owed_removal_and_the_join_of_one_port`); `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_a_reconcile_dropping_a_port_beside_a_failed_leave_records_the_active_row`); `services/execution/tests/test_wiring_ledger_key_writes_live_pg.py` (`test_the_release_gate_and_a_release_failure_by_key_take_the_first_row`, `test_a_release_by_key_releases_the_first_row`, `test_a_build_over_two_failed_rows_flips_the_oldest`)
- **WIRE-L2-8.** A pending join (`FAILED` intended `ACTIVE`) of a port that the reservation
  is ACTIVE on through another allocation is never driven, since the add gate of WIRE-L2-7
  skips it, so the pass that meets it settles it, with no driver call (#2176). Three steps
  do: a retry pass (tick or manual) for each such row it loaded, before it reads the
  fork's intent, resolves an allocation, or logs in to a switch, so it does so whatever
  state the switch is in; the add gate of the shared apply, for a retried row whose port
  joined on another allocation after that step (the other of two pending joins, once the
  first one's add landed in the same pass); and every full L2 reconcile, for every such
  row of the reservation whatever its attempts or reason, after its adds and before the
  reservation-wide allocation check, or before that check in its early return. The
  settlement (`settle_pending_join_beside_an_active_row`) runs inside `write_guard`
  (WIRE-CLAIM-8; the reconcile hands it an empty claim ledger), so a row another pass
  holds a live claim on is left to that pass, and it judges the row again under that lock:
  one joined, parked, or released since, or whose port's ACTIVE row has left, is left as it
  is. A row on the nil placeholder, or on an allocation that no longer exists, has no
  number and is released. A row whose number an ACTIVE membership holds live on the port,
  the port's own row on another allocation of the same number most often, is released with
  no removal (`settle_removal_if_number_held`, the own-number rule of WIRE-LEDGER-16), and
  the pass then checks its allocation for release (WIRE-VLAN-4). Any other row, one on a
  `RELEASED` allocation included, is parked as an owed removal on its own allocation, since
  its add may have landed there (a call that timed out, WIRE-CLAIM-9): the park of
  WIRE-LEDGER-3 (`_park_moved_join`), under the reason `LANDED_JOIN_PENDING_REMOVAL`, with
  one WARNING line under its action `l2_moved_join_parked`. A later retry pass, or the end
  of the reservation (WIRE-TEARDOWN-6), drives that removal, unless the port holds the
  row's own number live (WIRE-LEDGER-16), and the allocation is held until then
  (WIRE-VLAN-4). After a removal that failed with a pinned reason no retry pass drives it
  (WIRE-RETRY-14); the end of the reservation still does, and on an ended reservation the
  admin re-drive, for the reasons it takes (WIRE-RETRY-21). A reconcile runs this step
  before its reservation-wide check, so an
  allocation the settlement freed is released in the same save. An ACTIVE row on the
  pending join's own allocation is that row itself, joined since it was read
  (WIRE-LEDGER-3), and nothing is written. So a pending join that a tick selects beside an
  ACTIVE row is settled in that tick and is not selected as a join again. Of two pending
  joins on two allocations with no ACTIVE row, a pass drives both adds in turn until one
  lands, and settles the other then; one the pass did not load is settled by the next pass
  that loads it, or by the next save. No index refuses the second row: the rule settles the
  pair whichever writers left it. \
  Enforced in: `services/execution/app/services/l2_membership_service.py` (`pending_joins_beside_an_active_row`, `settle_pending_join_beside_an_active_row`, `settle_removal_if_number_held`); `services/execution/app/services/wiring_retry_service.py` (`_reattempt_l2_rows`); `services/execution/app/services/nats_consumer.py` (`_apply_l2_memberships`, `_settle_pending_joins_beside_active_rows`, `_reconcile_l2_memberships`) \
  Pinned by: `services/execution/tests/test_l2_steps_act_on_every_row_of_a_port.py` (`test_each_row_of_a_port_is_settled_on_its_own_allocation`, `test_a_pending_join_whose_number_the_port_holds_is_released_with_its_allocation`, `test_a_join_that_lands_in_the_pass_settles_a_twin_of_one_number`, `test_a_pending_join_with_no_number_is_released_and_no_allocation_is_made`, `test_a_pending_join_on_a_released_allocation_owes_its_number`, `test_a_pending_join_another_pass_holds_is_left_to_it`, `test_a_save_settles_before_it_checks_the_allocations`, `test_a_claim_taken_after_the_tick_loaded_the_row_is_respected`, `test_the_manual_retry_settles_a_pending_join_at_the_cap`, `test_a_tick_that_cannot_read_the_forks_intent_settles_it_all_the_same`, `test_the_gate_writes_nothing_when_the_row_itself_was_joined`, `test_only_an_active_row_on_another_allocation_settles_a_pending_join`, `test_an_active_row_of_another_key_settles_no_pending_join`, `test_a_row_that_changed_after_the_pass_read_it_is_judged_as_it_stands`); `services/execution/tests/test_l2_steps_act_on_every_row_of_a_port_live_pg.py` (`test_each_row_of_a_port_is_settled_on_its_own_allocation`, `test_a_pending_join_whose_number_the_port_holds_is_released`, `test_two_passes_at_once_settle_a_pending_join_once`, `test_a_save_waits_for_a_join_a_tick_has_started_on_another_allocation`); `tests/integration/test_l2_reconcile.py` (`test_l2_pending_join_beside_an_active_row_is_settled_by_the_retry`)


- **WIRE-L2-9.** A join is recorded before it is driven. `start_l2_join` commits a row of the
  port, `FAILED` intended `ACTIVE`, that names the allocation the pass resolved, under the
  pass's drive claim and the reason `join started; its result is not recorded yet`, and only
  then is `add_to_vlan` driven; when that commit does not succeed the add is not driven. It
  is the one way to an `add_to_vlan` in wiring: the reconcile, the tick, and the manual retry
  all come through it, and a run of an earlier wiring join is not retried as a run
  ([device-configuration.md](device-configuration.md), CFG-RUN-13). \
  The commit is made under the reservation's wiring state and then the allocation, both
  locked `FOR SHARE` (WIRE-LEDGER-4, WIRE-VLAN-4), and the port's rows, locked `FOR UPDATE`
  after them. A frozen reservation starts no join, and a freeze that comes after the start
  follows its commit, so the terminal teardown reads the row. An allocation released since
  the pass resolved it starts none either: the failure is recorded with one more attempt
  under the lost-join reason, and the build retry resolves another allocation
  (WIRE-RETRY-8). \
  The row it writes is the port's row on that allocation, an owed removal included, which a
  join of the same number turns back into a join; else the port's pending join, moved off an
  allocation that is `RELEASED`, unknown, or nil, or parked as an owed removal on an `ACTIVE`
  one in the same commit as this join's own new row (WIRE-LEDGER-3); else a new row. The
  attempts stay as they are and the reason is replaced, a pinned one too. A retry starts the
  join on the row it loaded or not at all: a row that owes a removal by then is refused for
  its direction, and one that would have to leave an `ACTIVE` allocation is left for a later
  pass (a retry whose join the allocation no longer reaches has moved the row before its
  start, WIRE-RETRY-32). A port that is `ACTIVE` is not joined. A first join costs one commit more than its
  record; a retried one costs none, since this commit takes the place of its claim. \
  A row in that state, under a live claim, is a started join (WIRE-STEP-1), and it is
  its holder's: no other pass writes, parks, releases, or drives it, or joins its port. A
  stale-build park answers None for it, a failure write by key and a release leave it, a
  retry reports it `in_progress`, and a save that meets it either wants the very join in
  flight and leaves it to the holder, or does everything else and raises `WiringPairHeld`
  before its stamp, so its event is applied again (WIRE-ORDER-10). The terminal teardown
  alone changes it, and only its direction (`owe_a_started_step`): intended `RELEASED`,
  attempts 0, `TEARDOWN_PENDING_VLAN_REMOVAL`, the claim kept, so that a retry removes the
  port once the claim has ended whether or not the holder records anything. The holder
  records its outcome by row id under its claim: a join that landed is `ACTIVE`, or owed as a
  removal on a frozen reservation (WIRE-LEDGER-4). \
  The claim lasts `claim_budget(4)` (WIRE-CLAIM-3), 420 seconds at the defaults and 660 with
  `ALLOW_DRIVER_PIP_INSTALL` on, counted from the start. It does not cover the wait of the
  driver call for a free worker thread (CFG-SBX-12): a call that waits while every worker is
  busy can start after the claim has ended. A port whose pass ended without recording an
  outcome waits until that stamp has passed, and the first retry tick after it drives the port,
  at most one `WIRING_RETRY_INTERVAL_SECONDS` later (60 at the default) when the tick is not
  behind; a save or a manual retry made after the stamp drives it too. A tick one second before
  the stamp drives nothing for it. That holds at the attempts cap too, where a save starts a
  join as it does below it: the tick selects a row whose reason is still that of a started join
  whatever its attempts (WIRE-RETRY-13), and the outcome it records replaces the reason. \
  Enforced in: `services/execution/app/services/l2_join_start.py` (`start_l2_join`, `JOIN_DRIVER_ACTIONS`); `services/execution/app/services/nats_consumer.py` (`_apply_one_vlan_action`, `_join_switch_ports`, `_park_l2_for_teardown`, `WiringPairHeld`); `services/execution/app/services/l2_port_drive.py` (`another_pass_drives`); `services/execution/app/services/l2_membership_service.py` (`park_stale_l2_build`, `record_l2_failed`, `release_l2_membership`); `services/execution/app/services/wiring_claim.py` (`claim_budget`, `WiringRowClaims`, `ParkHolds`); `services/execution/app/services/wiring_step.py` (`commit_start`, `owe_a_started_step`) \
  Pinned by: `services/execution/tests/test_l2_join_start.py` (`test_a_first_join_gets_a_row_of_its_own_under_the_pass_s_claim`, `test_a_pending_join_is_the_row_started`, `test_a_re_add_turns_the_owed_removal_on_this_allocation_into_the_join`, `test_an_owed_removal_on_another_allocation_keeps_its_row`, `test_a_pending_join_on_another_active_allocation_is_parked_in_the_same_commit`, `test_a_port_another_pass_has_in_hand_is_not_joined`, `test_an_ended_claim_holds_nothing`, `test_an_ended_reservation_starts_no_join`, `test_a_released_allocation_starts_no_join_and_the_failure_is_recorded`, `test_a_retry_whose_row_has_changed_since_it_was_read_drives_nothing`, `test_a_start_that_cannot_be_written_drives_nothing`, `test_a_port_whose_pass_died_is_driven_by_the_first_tick_after_its_claim`, `test_a_join_a_save_started_at_the_attempts_cap_is_driven_once_its_claim_has_ended`, `test_the_claim_outlives_the_call_and_the_tries_for_its_result`, `test_a_first_join_costs_one_commit_more_and_a_retry_none`, `test_every_add_in_the_product_is_driven_by_the_function_that_starts_it`); `services/execution/tests/test_a_join_is_recorded_before_it_is_driven.py` (`test_a_number_is_held_until_its_last_port_is_out`, `test_random_histories_keep_every_number_a_port_is_in_and_no_other`, `test_a_started_join_is_its_holder_s_while_the_add_is_on_the_wire`, `test_a_save_that_met_a_started_join_of_a_port_it_drops_is_not_done`); `services/execution/tests/test_a_join_is_recorded_before_it_is_driven_live_pg.py` (`test_a_number_is_held_until_its_last_port_is_out`, `test_random_histories_keep_every_number_a_port_is_in_and_no_other`, `test_a_release_waits_for_a_start_and_keeps_the_allocation`, `test_a_start_waits_for_a_release_and_drives_nothing`, `test_a_freeze_waits_for_a_start_and_the_teardown_reads_its_row`, `test_a_start_waits_for_a_freeze_and_starts_nothing`, `test_two_replicas_that_start_one_port_at_once_drive_it_once`, `test_a_save_and_a_tick_on_two_engines_drive_each_port_once`); `tests/integration/test_l2_reconcile.py` (`test_l2_join_is_on_the_status_before_the_switch_answers_and_keeps_its_vlan`)
- **WIRE-L2-10.** While one pass drives a port into a VLAN number, no other pass drives it out
  of that number, and the other way round, whichever row or allocation of the reservation each
  of them works on (#2528, #2529). \
  A pass holds a live claim on a row of the port while it drives it: a join from its start
  (WIRE-L2-9), a removal from its start, or, in a retry, from the claim right before it
  (WIRE-STEP-1, WIRE-CLAIM-1), a stale join a save removes from its park (WIRE-STALE-2). One function, `another_pass_drives`, reads the port's rows for
  such a claim. In the way of a join are a started join of any number and a removal from the
  same number; in the way of a removal is a started join in the same number. The comparison is
  by VLAN number and not by allocation, so two allocations of one number (a cable joined two
  components of the reservation, or a removed cable left an owed removal on an allocation that
  no longer reaches the switch) are one number here. A removal from another number holds
  nothing, since a removal touches only the VLAN it names (WIRE-L2-3). No join starts while the
  port has an `ACTIVE` row. \
  Four steps ask. The start of a join asks under the lock of all the port's rows, taken in id
  order, which no commit changes, so two passes that take them do not deadlock. A save's park
  of a stale join asks the same way, and then parks and removes nothing. A retry that has
  claimed a removal asks once its claim is committed, and gives the claim back
  (`WiringRowClaims.give_back`): the row reads `in_progress` in that pass, no attempt is
  counted, and a later pass drives the removal, or settles it when the join has landed
  (WIRE-LEDGER-16). A failure written by key asks of the row it would write: a save that could
  not log in to the switch, load its driver, define the VLAN, or start the join because its
  allocation was released. The terminal teardown does not ask: no join starts on an ended
  reservation, and one that was started before the end owes a removal of its own when it lands
  (WIRE-LEDGER-4), so the port is out in either order. The start, the park, and the failure
  write ask and write under the lock of the rows they read. A retry's
  removal commits its claim first and asks after, without the lock: a start committed before
  the claim is then read, and one after it finds the claim. So of a join and a removal begun at
  the same moment at most one is driven. \
  A save that meets a drive the other way writes nothing for that port, does everything else,
  the failures of the switch's other ports included, and raises `WiringPairHeld` before its
  stamp, so its event is applied again (WIRE-ORDER-10). A failure on another allocation than
  the one being removed from is recorded on a row of its own there: that row says that the port
  is wanted, the save is stamped, and the retry drives it. So a port the fork asks for is, at
  the end of any two passes, in its VLAN, on a row in the join direction, or in a version that
  is not stamped, also when one of them was cut off inside its removal (WIRE-STEP-1). \
  A row under another pass's live claim is written by that pass alone. A failure written by
  key, a release, the settlement of a lost join's undo, and the park of a moved join leave it
  (`not_held_by_another`); the writes by row id have that condition from WIRE-CLAIM-8. The
  exceptions change nothing the holder relies on: a join that landed is recorded `ACTIVE` on a
  row that still intends it, and the end of the reservation (WIRE-L2-9). A save whose join
  landed on a row another pass turned to its removal since, which takes a claim that ended
  while the call was still out, is applied again. \
  Live means that the claim ends later than the asking pass's clock. No claim of L2 is renewed
  but the holds of the terminal teardown (WIRE-TEARDOWN-6). A pass that died inside a removal
  holds a save until its claim ends, 300 seconds after it was taken at the defaults
  (WIRE-CLAIM-3): the save's event is delivered five times within 81 seconds, and then applied
  by the lag sweep once the fork is 231 seconds old, at every retry interval (WIRE-LAG-1,
  WIRE-LAG-3), so at the latest one interval after the claim ended. With the retry channel off
  nothing takes a claim but a manual retry, and the next Commit applies the save. A removal that
  the switch refuses at every retry holds a save only while a retry is inside the call: the
  sweep runs after the tick in the same loop, and the save it applies turns the owed removal
  into the join, or joins the port beside it, which settles it. Until then the Wiring tab shows
  the version as not applied (WIRE-STATUS-9) and the port's row as a removal that waits for a
  retry. \
  A save asks with the rows it reads for its own writes, so a pass that meets no other pass
  makes no statement more; a retry's removal makes one. \
  An upgrade needs no step: the claims an earlier release wrote have the same form and are read
  the same way, and every replica is stopped before one on this release starts
  (`docs/OPERATIONS.md`). \
  Enforced in: `services/execution/app/services/l2_port_drive.py` (`another_pass_drives`, `not_held_by_another`, `live_rows_of_port`); `services/execution/app/services/l2_join_start.py` (`start_l2_join`); `services/execution/app/services/l2_membership_service.py` (`record_l2_failed`, `release_l2_membership`, `settle_undone_join`, `park_stale_l2_build_unless_number_held`, `left_to_another_pass`); `services/execution/app/services/nats_consumer.py` (`_record_failed_joins`, `_record_vlan_removal`, `WiringPairHeld`); `services/execution/app/services/wiring_step.py` (`start_l2_removal`); `services/execution/app/services/wiring_claim.py` (`WiringRowClaims`, `ParkHolds`) \
  Pinned by: `services/execution/tests/test_one_pass_drives_a_port.py` (`test_a_save_beside_a_removal_keeps_the_port_wanted`, `test_the_other_ports_of_the_switch_get_their_failure`, `test_a_removal_waits_for_a_join_in_its_number`, `test_a_save_that_drops_a_port_waits_for_its_join_in_the_same_number`, `test_no_join_starts_while_a_save_removes_an_active_port`, `test_the_end_of_the_reservation_takes_the_port_out_beside_a_join`, `test_an_answer_that_is_lost_or_wrong_loses_no_port`, `test_a_read_with_no_answer_loses_no_port`, `test_a_save_is_held_no_longer_than_the_claim_of_a_pass_that_died`, `test_a_removal_that_always_fails_does_not_hold_the_save`, `test_what_is_in_the_way`, `test_a_drive_the_other_way_is_found_beside_other_rows`, `test_two_allocations_with_no_number_are_not_one_number`, `test_asking_costs_nothing_when_no_other_pass_drives_the_port`, `test_a_write_by_key_leaves_a_removal_another_pass_is_making`, `test_a_removal_leaves_a_join_another_pass_has_started`, `test_a_removal_is_recorded_under_the_pass_s_own_hold`, `test_a_write_under_a_claim_that_ended_leaves_a_later_claim_alone`, `test_a_join_another_pass_has_started_is_not_parked`, `test_a_claim_given_back_is_this_pass_s_alone`, `test_a_save_whose_join_landed_on_a_row_parked_since_is_applied_again`); `services/execution/tests/test_one_pass_drives_a_port_live_pg.py` (`test_a_save_beside_a_removal_keeps_the_port_wanted`, `test_a_join_and_a_removal_at_the_same_moment_never_both_go`, `test_a_removal_that_waited_for_a_start_reads_it`, `test_a_start_that_waited_for_a_claim_reads_it`, `test_a_failure_and_a_claim_at_the_same_moment`, `test_a_failure_that_waited_for_a_claim_leaves_the_row`, `test_a_claim_that_waited_for_a_failure_is_refused`, `test_a_claim_that_ends_while_the_writer_waits_holds_nothing`, `test_a_park_and_a_start_on_two_rows_of_one_number`, `test_a_rank_that_changes_while_a_pass_waits_deadlocks_nobody`, `test_a_save_and_a_tick_over_many_ports_join_each`); `services/execution/tests/test_every_l2_write_asks_who_holds_the_row.py` (`test_every_write_on_a_membership_row_asks_or_says_why_not`, `test_two_functions_ask_the_switch_for_a_port`); `services/execution/tests/test_l2_join_start.py` (`test_an_owed_removal_on_another_allocation_keeps_its_row`, `test_a_port_another_pass_has_in_hand_is_not_joined`)

**Out of scope.** VLAN numbers and definitions are section 8.8.

### 8.8 VLAN allocation and definition

**What it does.** Each reservation gets its own VLAN number in each fabric it uses, no
two live reservations whose switches can reach each other through cabling share a
number, and the VLAN is created on every
switch the traffic crosses and deleted when the last member leaves, from the switches
where HERD created it. HERD removes from a switch only what HERD put there: a VLAN that
was on a switch before HERD defined the same number is used and then left in place.

**Surfaces.** `services/execution/app/services/vlan_service.py`;
`services/execution/app/services/l2_join_numbers.py`; `_refresh_allocation_scopes`,
`_define_pending_for_allocations`, `_run_vlan_definition_op`,
`_release_orphaned_allocations`, and `_release_reservation_orphaned_allocations` in
`services/execution/app/services/nats_consumer.py`;
cabling `GET /fabric/internal`. The allocation transitions are WIRE-VLAN-1 to
WIRE-VLAN-4.

**Rules.**

- **WIRE-VLAN-5.** Only switches with an addition are allocated for, grouped by the
  fabric cabling reports for them now, one allocation per fabric. \
  Enforced in: `services/execution/app/services/l2_join_numbers.py` (`resolve_add_allocations`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_allocation_groups_switches_by_fabric`, `test_allocation_shares_one_vlan_within_a_fabric`); `tests/integration/test_vlan_assignment.py` (`test_vlan_ids_are_unique_within_same_fabric`)
- **WIRE-VLAN-6.** The fabric lookup fails closed (#1003): any non-200 answer, a
  transport error, or a body that is not a JSON object with a UUID `fabric_id` raises `TransientUpstreamError` with the text
  `cabling fabric lookup for device <id>: upstream <status>`, `...: transport error
  <ExceptionClass>`, or `...: unparseable answer (<reason>)`. Nothing is allocated for that
  component and no stand-in fabric is used: the reconcile nacks the event (WIRE-ORDER-11), the retry tick leaves
  the rows FAILED, and the manual retry answers 503. A failed lookup is not memoized. \
  Enforced in: `services/execution/app/services/vlan_service.py` (`fetch_fabric_id`, `FabricResolver`); `services/execution/app/services/l2_join_numbers.py` (`resolve_add_allocations`); `services/execution/app/services/nats_consumer.py` (`_refresh_allocation_scopes`) \
  Pinned by: `services/execution/tests/test_vlan_service_edges.py` (`test_fetch_fabric_id_non_200_raises_transient`, `test_fetch_fabric_id_transport_error_raises_transient`, `test_fetch_fabric_id_unparseable_answer_raises_transient`); `services/execution/tests/test_vlan_service.py` (`test_outage_during_allocation_raises_and_allocates_nothing`); `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_allocation_fails_closed_when_fabric_lookup_fails`); `services/execution/tests/test_wiring_retry_l2.py` (`test_nil_allocation_build_retry_fabric_outage_fails_closed`); `services/execution/tests/test_peer_body_reads.py` (`test_an_unusable_body_is_transient_and_named_by_its_reason`)
- **WIRE-VLAN-7.** The definition scope is every `Layer 2 Switch` on any intended hop,
  trunks included; on every reconcile it replaces `switch_device_ids` on each of the
  reservation's ACTIVE allocations with the scope switches whose current fabric id
  matches the current fabric id of one of the allocation's anchor switches or its
  stored `fabric_id` (so a cable change that re-keys the component does not empty the
  scope). The write is a plain ORM write of `switch_device_ids` only, with no lock and
  no status condition, by decision (#1413): it never writes `defined_switch_ids`, its
  value is a full recomputation rather than an addition another writer's change could be
  lost from (another refresh, which the reservation's pass slot keeps out of this one,
  WIRE-LAG-4, or a retry's widening, below), and a write landing on a row released after its
  read changes only the scope of a `RELEASED` row, whose number is held only while a removal is
  owed on it (WIRE-VLAN-2). A retry pass that assigns a number adds the switches the fork's
  wires use in the joins' components to that allocation alone, before it defines and joins
  (issue #2231): the save that was refused the number is stamped, so no later pass need come to
  define the VLAN on a switch the traffic only crosses. The retry holds no pass slot and waits
  for none. It only adds, under the allocation's row lock while it is `ACTIVE`
  (`widen_definition_scope`), so a scope that a save of a newer fork version stamps beside it
  keeps its switches; a switch of the older fork that it adds or defines stays until the next
  reconcile's stamp, and its VLAN until the allocation is released. It looks the components of
  the fork's switches up before it takes a number. When a lookup fails after that, the number is
  on an allocation no row names: an ended reservation's is released in that pass, and a live
  one's is used by its next join or released by its next reconcile or its end. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_derive_l2_definition_scope`, `_refresh_allocation_scopes`); `services/execution/app/services/wiring_retry_service.py` (`_number_joins`, `_release_orphans_if_ended`); `services/execution/app/services/vlan_service.py` (`widen_definition_scope`) \
  Pinned by: `services/execution/tests/test_a_refused_number_stops_only_its_own_joins.py` (`test_the_retry_defines_the_vlan_on_the_switches_between_the_ports`, `test_a_retry_adds_to_the_scope_a_newer_save_stamped_beside_it`, `test_a_retry_whose_lookup_of_a_switch_between_fails_takes_no_number`, `test_a_retry_widens_an_allocation_that_serves_two_components_for_both`, `test_a_retry_widens_the_allocation_of_each_component_it_joins_a_port_in`, `test_a_released_allocation_is_not_widened`, `test_a_number_taken_before_a_failed_lookup_is_released_or_named`); `services/execution/tests/test_refused_join_leaves_the_batch_going_live_pg.py` (`test_a_retry_that_waits_for_a_save_s_scope_adds_to_it`); `services/execution/tests/test_nats_consumer_vlan_definitions.py` (`test_scope_membership_only_switch`, `test_scope_includes_trunk_transit_switches`, `test_scope_through_l1_hop_credits_only_l2_side`); `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_cable_change_keeps_one_allocation_and_scope_for_one_reservation`)
- **WIRE-VLAN-8.** Before any membership call, `create_vlan` runs on each scope switch
  not yet in `defined_switch_ids`, each in its own login, call, and logout session; a
  success adds the switch to `defined_switch_ids`, once, keeping the list sorted, and
  also to `created_switch_ids` (the same way) when the driver's answer says it created
  the VLAN (#1769): the returned dict carries `created` with the JSON value `true`, read
  only by `vlan_create_reported_created`. Every other answer, `created` false, no
  `created` key (a driver written before the key existed), or any other value, records
  the switch as defined and not created: the VLAN was already on the switch, or the
  driver cannot tell. The record is written at define time, in the row, so a restart
  does not lose it. The define only adds to it: a record with `created` false never
  removes a switch from `created_switch_ids`, so of two defines of one switch that
  answered differently the switch stays created, in either order; what removes a switch
  from it is the release's trim, after that switch's `delete_vlan` succeeded
  (WIRE-VLAN-11). A switch already in `defined_switch_ids` is not pending, so a
  redelivered, healed, or retried define drives no second `create_vlan` there and
  cannot turn "already present" into "created". The reverse is not guarded: a
  `create_vlan` that created the VLAN but whose answer was never recorded is asked
  again, and the second answer finds HERD's own VLAN present and records the switch as
  not created, so the release leaves that VLAN on the switch (section 13). That happens
  in three ways: an in-line retry (WIRE-DRIVER-2) after an attempt that failed or timed
  out but did create the VLAN, since the answer read is the one of the attempt that
  succeeded; the next apply's or retry's `create_vlan` (WIRE-VLAN-9) after every
  in-line attempt failed and one of them did create the VLAN; and a crash, or a
  database error, between the driver's success and the commit of
  `record_allocation_defined`, which leaves the switch pending for the next pass. The
  add (#1413, `record_allocation_defined`) reads the row `FOR UPDATE`
  with its status `ACTIVE` and writes in the same transaction, so two defines of one
  allocation keep both switches and no switch is added to a `RELEASED` allocation. When
  the allocation was released after the pass read it, the switch is not added, and: its
  `create_vlan` is undone with a `delete_vlan` (`_undo_unrecorded_definition`) only when
  that `create_vlan` reported that it created the VLAN; otherwise nothing is undone,
  cabling is not asked, and one INFO line is logged with the action
  `vlan_define_undo_skipped_not_created` and `vlan_assignment_id`. An undo holds the
  allocation's number first (WIRE-VLAN-14) and is judged as a release's own delete is
  (WIRE-VLAN-11): none runs when another ACTIVE allocation
  holds the number in the switch's current component, or a membership row keeps it in use on
  the switch, and none when that cannot be
  judged, with the log action `vlan_define_undo_unjudged` and `error_class`; a failed
  undo is logged and the definition lingers; the allocation's pending switches not yet
  defined are not
  defined; one line is logged at WARNING with the action `vlan_define_lost_to_release`,
  `vlan_assignment_id`, and `switch_ids`; and that switch and those switches are
  returned as define failures with attempts 0 and the reason `VLAN allocation released
  before the join was recorded; pending re-allocation`, so their additions are parked
  FAILED intended `ACTIVE` under that reason (by key on a reservation frozen by then,
  intended `RELEASED` with attempts 0, WIRE-LEDGER-17), with no `create_vlan failed:`
  prefix and no driver call (WIRE-VLAN-9's parking). Additions on the allocation's switches that were
  already defined are not parked: they are driven on the released number, each loses at
  the join's guard, and each add is then undone, or its removal stays owed, like any
  lost join (WIRE-VLAN-4). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_define_pending_for_allocations`, `_run_vlan_definition_op`, `_undo_unrecorded_definition`, `_apply_l2_memberships`); `services/execution/app/services/vlan_service.py` (`record_allocation_defined`); `services/execution/app/services/execution_service.py` (`vlan_create_reported_created`) \
  Pinned by: `services/execution/tests/test_nats_consumer_vlan_definitions.py` (`test_define_runs_before_first_add_per_switch`, `test_a_define_that_lost_to_a_release_is_undone_and_stops_the_allocation`, `test_a_define_undo_is_skipped_when_the_number_was_reallocated_in_reach`, `test_a_define_undo_is_skipped_where_another_allocation_s_row_has_a_port_in_the_number`, `test_a_define_undo_that_cannot_be_judged_is_skipped_and_logged`, `test_a_failed_define_undo_is_logged_and_the_failures_stand`, `test_joins_of_a_switch_whose_define_lost_are_parked_not_driven`, `test_record_allocation_defined_appends_once_in_order_while_active`, `test_record_allocation_defined_refuses_an_allocation_that_is_not_active`, `test_record_allocation_defined_appends_to_the_row_as_it_stands_not_a_stale_copy`, `test_record_allocation_defined_only_adds_to_the_created_switches`, `test_vlan_create_reported_created_reads_only_a_literal_true`, `test_a_redelivered_define_does_not_turn_already_present_into_created`, `test_a_define_that_lost_to_a_release_leaves_a_vlan_it_did_not_create`); `services/execution/tests/test_vlan_join_release_race_live_pg.py` (`test_a_define_whose_create_ran_across_a_release_is_undone`, `test_a_define_holding_its_append_makes_the_release_wait_and_delete_it`, `test_two_defines_of_one_allocation_keep_both_switches`, `test_two_defines_of_one_switch_keep_it_created_whichever_records_first`); `tests/integration/test_vlan_assignment.py` (`test_vlan_assigned_on_reservation_create_with_l2_switch`)
- **WIRE-VLAN-9.** A failed `create_vlan` parks that switch's additions FAILED intended
  `ACTIVE` with reason `create_vlan failed: ...`, keeps the allocation, and is attempted
  again on the next apply or retry, or, where no port waits, by the retry of WIRE-VLAN-15. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_l2_memberships`, `_define_pending_for_allocations`) \
  Pinned by: `services/execution/tests/test_nats_consumer_vlan_definitions.py` (`test_create_failure_parks_membership_build_and_keeps_allocation`, `test_create_failure_retry_defines_then_joins`)
- **WIRE-VLAN-10.** A reconcile with no membership change still refreshes the scope and
  defines newly added transit switches. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_reconcile_l2_memberships`) \
  Pinned by: `services/execution/tests/test_nats_consumer_vlan_definitions.py` (`test_scope_grows_with_no_membership_delta_defines_new_transit_switch`, `test_heal_after_converged_apply_is_a_no_op`)
- **WIRE-VLAN-11.** HERD removes from a switch only what HERD put there (#1769). When an
  allocation is released, `delete_vlan` runs on each switch in its `defined_switch_ids`
  that is also in its `created_switch_ids` (WIRE-VLAN-8: its `create_vlan` reported that
  it created the VLAN); these are the delete targets. A switch where the VLAN was
  already present, or where the driver could not tell, is never asked to delete it: the
  VLAN stays on the switch with every membership HERD did not add, the switch stays in
  `defined_switch_ids`, and one INFO
  line is logged with the action `vlan_delete_skipped_not_created`, `vlan_assignment_id`,
  and `switch_ids` (those switches). HERD's own memberships have left the ACTIVE set by
  then (an allocation is released only once no ACTIVE and no FAILED membership names it,
  WIRE-VLAN-4), so a failed `remove_from_vlan` keeps the
  allocation, and its VLAN undeleted, until a retry of that removal succeeds or is
  settled. A row can still owe a removal on an allocation that is already `RELEASED`,
  when the release came before the row was written on it (a lost join's owed undo,
  WIRE-VLAN-4) or came from code before that rule: the row then names the number until its removal
  succeeds, whether or not the VLAN was deleted. An allocation with no
  delete target drives no
  delete and asks cabling nothing. By decision (the safe direction), an allocation made
  before `created_switch_ids` existed (execution migration 0024 gives every existing row
  an empty list) has no record either way, so its VLAN is left on every switch when it
  is released. A limit of the same rule: a VLAN HERD created and then left behind (a
  failed, unjudged, upstream-stopped, or superseded delete) is found present by a later
  allocation of the same number, which then leaves it in place too. What survives a
  restart, a retry, and a redelivered event is the "already present" record: no later
  pass turns it into "created" (WIRE-VLAN-8). A "created" answer is kept once it is
  recorded, but one that was never recorded is not recovered: a `create_vlan` that
  created the VLAN and is asked again (an in-line retry, a WIRE-VLAN-9 retry, or the
  next pass after a crash or database error before the record committed) records the
  switch as not created, and the release leaves HERD's own VLAN there (WIRE-VLAN-8,
  section 13). The opposite error is possible too, through the driver alone: a driver
  whose read-then-create is not atomic reports `created: true` for a VLAN another actor
  created between its read and its change, and HERD then deletes that VLAN at release
  (section 13). The delete targets
  are deleted unless a membership row on one of them is `ACTIVE` on, or owes its port's
  removal from, another allocation of the same number, whatever that allocation's status and
  list of switches, or another ACTIVE allocation now holds the number in the current connected
  component of any of them, in which case none runs. Only the delete targets
  are asked about: another allocation that reaches only the components of switches
  that keep the VLAN holds the number in no delete target's component, so it does not
  stop the deletes.
  Supersession is judged on the current cabling graph by the rule allocation uses
  (WIRE-VLAN-2): the other allocation reaches a switch's current fabric id through its
  stored id or the current fabric of any switch it is anchored at; the released row's own
  stored fabric id is never compared. With no other ACTIVE allocation holding the number, or
  with such a row, cabling is not asked. When a fabric lookup cannot be answered, no delete
  runs for that allocation, its switches stay in `defined_switch_ids`, the log action is
  `vlan_delete_unjudged`, and the pass continues with the next allocation. A failed
  delete is logged, the allocation stays released, and only the switches whose delete
  succeeded leave `defined_switch_ids` and `created_switch_ids`. They are removed from
  the lists as they stand (#1413, `settle_deletes`): the row is read `FOR
  UPDATE` and written in the same transaction, removing only those switches, so a switch
  listed after the winner's re-read stays listed. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_release_orphaned_allocations`); `services/execution/app/services/vlan_service.py` (`find_superseding_allocation`, `_keeps_its_number_in_use`, `allocation_reaches`, `delete_targets`, `settle_deletes`) \
  Pinned by: `services/execution/tests/test_allocation_held_while_removal_owed.py` (`test_a_release_leaves_the_vlan_where_another_allocation_s_row_has_a_port_in_it`); `services/execution/tests/test_a_joined_port_keeps_its_number_counted.py` (`test_what_keeps_a_number_counted_on_a_switch`, `test_a_release_leaves_the_vlan_of_a_joined_port`, `test_a_release_deletes_the_vlan_once_the_port_has_left`, `test_a_row_on_the_released_allocation_itself_stops_no_delete`, `test_a_release_with_a_joined_port_on_the_switch_asks_cabling_nothing`); `services/execution/tests/test_a_joined_port_keeps_its_number_counted_live_pg.py` (`test_a_join_recorded_before_the_release_s_check_keeps_the_vlan`, `test_a_started_join_keeps_the_vlan_before_and_after_its_record`, `test_a_release_leaves_the_vlan_of_a_joined_port`); `services/execution/tests/test_nats_consumer_vlan_definitions.py` (`test_delete_on_last_free_per_switch`, `test_delete_skipped_when_vlan_reallocated_on_fabric`, `test_delete_failure_logs_and_continues`, `test_delete_skipped_when_a_cable_joined_the_switch_to_the_winners_component`, `test_delete_runs_when_the_components_split_after_the_winner_was_allocated`, `test_supersession_lookup_failure_skips_the_delete_and_continues`, `test_no_same_number_allocation_asks_cabling_nothing`, `test_trim_removes_only_the_deleted_switches_from_the_row_as_it_stands`, `test_trim_of_an_absent_allocation_is_a_no_op`, `test_release_trim_keeps_a_switch_listed_after_the_winners_re_read`, `test_release_deletes_the_vlan_only_where_create_reported_created`, `test_a_driver_that_reports_neither_is_never_asked_to_delete`, `test_a_release_with_no_switch_herd_created_asks_cabling_nothing`, `test_supersession_is_judged_on_the_delete_targets_only`); `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_terminal_teardown_deletes_the_vlan_only_where_herd_created_it`); `services/execution/tests/test_vlan_join_release_race_live_pg.py` (`test_a_define_and_a_trim_during_the_winners_deletes`, `test_the_trim_reads_and_writes_in_one_critical_section`, `test_a_release_waiting_on_a_define_that_found_the_vlan_present_leaves_it`); `tests/integration/test_vlan_assignment.py` (`test_vlan_released_on_reservation_cancel`, `test_a_cancel_deletes_the_vlan_only_on_the_switch_herd_created_it_on`); `tests/nos_lab/test_srl_l2_via_stack_live.py` (`test_a_network_instance_configured_out_of_band_survives_the_reservation`)
- **WIRE-VLAN-12.** When the switch or template read of one of an allocation's deletes
  fails because inventory answered anything but the record or a 404 (a 5xx, a 401 or
  403 during an `INTERNAL_API_TOKEN` rotation, a malformed body) or could not be reached
  (`TransientUpstreamError`, raised before any driver call for that switch), the rest of that allocation's deletes are not attempted: the switches
  whose delete succeeded before it leave `defined_switch_ids`, the failing switch and
  every switch not yet tried stay listed, the allocation stays released, one line is
  logged with the action `vlan_delete_upstream_failed` carrying `error_class` (the
  exception's class name, never its text), `vlan_assignment_id`, `reservation_id`,
  `vlan_id`, and `switch_ids` (the switches left listed by this failure), and the pass
  continues with the next allocation without raising. The failed read is not repeated
  in the pass (#1358): each call of `_release_orphaned_allocations` reads through its
  own `ReleasePassReads` view of the upstream reader, which shares the reader's answered
  reads and starts with an empty memory of failed ones, so each later allocation of the
  pass defined on that switch, or on a switch with the same template, is stopped at once
  with its own `vlan_delete_upstream_failed` line and no new request: an outage costs one
  read timeout per switch per pass, not one per allocation. A failure seen outside the
  pass (an apply's read, or another reservation's read in the same retry tick) is never
  consulted, and none is carried to the next pass, even one on the same context, because
  a delete skipped here is never re-driven. So the reconcile still stamps its
  version, the terminal teardown goes on to L3, and both retry channels report their
  outcomes. By decision (#1209) HERD fails open here: the allocation is released rather
  than kept `ACTIVE`, the definition left on those switches is never re-driven, and
  leaving a switch in a known-good state is the L2 driver's responsibility for its
  network ([DRIVERS.md](../DRIVERS.md)). A delete that undoes a
  create which could not be recorded (WIRE-VLAN-8) is listed on the released allocation before
  anything is asked about it (`hold_released_number`) and taken off once it succeeded, so a VLAN
  that stays, one the undo leaves because its number is in use included, is listed there too. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_release_orphaned_allocations`, `_run_vlan_definition_op`); `services/execution/app/services/wiring/upstream.py` (`ReleasePassReads`) \
  Pinned by: `services/execution/tests/test_nats_consumer_vlan_definitions.py` (`test_release_upstream_failure_skips_only_that_allocation`, `test_release_upstream_failure_on_a_later_switch_keeps_what_is_not_proven_deleted`, `test_reconcile_release_tail_upstream_failure_still_stamps_the_version`, `test_release_pass_reads_a_failed_switch_once_however_many_allocations`, `test_release_pass_reads_each_of_two_failing_switches_once`, `test_next_release_pass_reads_the_failed_switch_again`); `services/execution/tests/test_nats_consumer.py` (`test_release_pass_reads_remember_a_failure_for_that_view_only`, `test_release_pass_reads_do_not_remember_other_exceptions`); `services/execution/tests/test_wiring_retry_upstream_isolation.py` (`test_a_blip_in_one_reservations_apply_does_not_stop_anothers_superseded_delete`, `test_a_failure_in_one_release_pass_does_not_reach_a_later_pass_in_the_same_tick`, `test_a_failed_intent_read_does_not_stop_the_same_reservations_release_tail`); `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_teardown_release_tail_upstream_failure_releases_every_other_allocation`); `services/execution/tests/test_wiring_retry_upstream_isolation.py` (`test_l2_superseded_allocation_release_failure_keeps_the_outcomes`, `test_manual_retry_superseded_release_switch_read_failure_reports_the_outcome`, `test_l2_apply_tail_delete_read_failure_is_not_a_reservation_skip`)
- **WIRE-VLAN-13.** Only `TransientUpstreamError` is caught that way: any other
  exception from the switch read of an allocation's delete propagates out of the pass,
  that allocation stays released with its switches listed, and the allocations after it
  are not reached and stay as they were. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_release_orphaned_allocations`) \
  Pinned by: `services/execution/tests/test_nats_consumer_vlan_definitions.py` (`test_release_does_not_catch_an_exception_other_than_transient_upstream`)
- **WIRE-VLAN-14.** A released number waits for its delete. From the write that releases an
  allocation until each switch it deletes the VLAN from has had its delete driven or given up, its
  number counts as in use in every component the allocation reaches (WIRE-VLAN-2), for the
  preferred number and the lowest free one alike, and for the reservation the allocation was of: that
  one is assigned another number meanwhile, and its preferred one again afterwards. \
  The record is `number_held_until` on the `RELEASED` allocation, a time on the clock of the row
  claims (WIRE-CLAIM-1). The release sets it in its own `UPDATE`, to one claim budget from then
  (`claim_budget`), when there is a VLAN to delete, and to nothing otherwise, so the number is
  never read as free in between. The pass renews it, under the row's lock, right before each
  delete (`keep_number_held`), and drives the delete only when its own hold stood without a break
  until the renewal was committed: then the answer to the question of WIRE-VLAN-11, asked after the
  release, still stands. After the login it looks at the hold once more, and drives the delete only
  when what is left of it is longer than the call's worst case (`NumberHold.outlasts_one_call`). The
  pass knows its hold by the release's own time (`NumberHold.of_the_release`), not by the time it
  finds on the row, which an undo may have written since. An undo (WIRE-VLAN-8) finds an allocation
  that is released already, whose number may be free, so it takes the hold under the allocation lock
  of WIRE-VLAN-2 before it asks that question: an assignment that read the number as free is
  committed by then, and is found. \
  The other path by which a number comes to a switch is a create: an `ACTIVE` allocation of the
  number whose definition scope gains the switch. Its `create_vlan` is not started while the delete
  is under way there. The scope is committed before the hold is read, and the hold before the
  question is asked, so either the create waits or the delete does not run. A create that waits is a
  define failure with attempts 0 and the reason `create_vlan failed: the VLAN is being deleted from
  the switch; waiting for the delete`. Where the switch has a port to join, the next tick tries it
  again (WIRE-VLAN-9), and on a switch the allocation only passes through so does the retry of
  WIRE-VLAN-15. \
  What ends the hold: the pass itself, in the write that trims the lists (`settle_deletes`), once
  its deletes are over, whether they succeeded, failed on a login or a call, were stopped by an
  inventory read, found the switch gone, or were skipped because the number is in use or cabling did
  not answer. A pass that was cut off, or that raised, leaves it to end with its time, 5 minutes at the
  defaults from the release or the last renewal; the VLAN then stays listed (WIRE-VLAN-12). A pass
  that comes to a delete after its hold's time drives no more of them, and one that has too little of
  it left after a login logs out without that delete and renews the hold for the next one. Each
  delete that is not driven is logged, and its switch stays listed. When an undo meets the live hold of the pass that released the allocation, neither
  ends it, since the other may still be deleting, and it ends with its time. \
  A release pass holds one number at a time, whatever the number of allocations it was given. So at
  most one number waits for each pass that runs, and one for each pass that, in the last 5 minutes
  at the defaults, was cut off, raised, or shared its hold with an undo. A save or a retry that finds
  no other number free is refused with the ordinary reason (WIRE-VLAN-3), and the tick assigns the
  number once it is free. \
  The cost: no statement for a save that removes no last port, one for each delete of a release, and
  three for an undo. The picker
  reads the held allocations in its read of the `ACTIVE` ones, through a partial index. Execution
  migration 0039 adds the column, empty. \
  Enforced in: `services/execution/app/services/vlan_service.py` (`release_allocation_if_orphaned`, `number_held`, `NumberHold`, `hold_released_number`, `keep_number_held`, `settle_deletes`, `_reachable_active`); `services/execution/app/services/wiring_step.py` (`start_vlan_create`, `_create_refusal`, `start_vlan_delete`, `CREATE_WAITS_FOR_A_DELETE`, `DELETE_WITHOUT_A_HOLD`); `services/execution/app/services/nats_consumer.py` (`_delete_freed_vlan`, `_run_vlan_definition_op`, `_undo_unrecorded_definition`, `_undo_definition`); `services/execution/app/models/vlan_assignment.py` (`number_held_until`) \
  Pinned by: `services/execution/tests/test_a_released_number_waits_for_its_delete.py` (`test_the_number_is_counted_at_every_step_of_its_delete`, `test_a_delete_that_is_given_up_frees_the_number`, `test_an_undo_that_is_given_up_ends_its_hold`, `test_a_pass_that_is_cut_off_frees_the_number_by_its_time`, `test_a_release_with_no_vlan_to_delete_holds_nothing`, `test_a_pass_slower_than_its_hold_deletes_nothing_more`, `test_a_delete_is_driven_only_when_its_hold_outlasts_it`, `test_a_delete_that_is_not_sent_leaves_the_next_one_a_renewed_hold`, `test_each_delete_renews_the_hold`, `test_a_create_waits_for_the_delete_of_its_number`, `test_a_create_waits_for_each_of_two_released_allocations`, `test_a_join_whose_create_waits_is_driven_by_a_later_tick`, `test_a_save_gets_the_last_number_once_its_delete_is_over`, `test_a_pass_holds_one_number_at_a_time`, `test_a_hold_that_met_no_other_ends_with_its_pass`, `test_a_hold_two_passes_share_ends_with_its_time`, `test_a_hold_whose_time_is_over_is_not_shared`, `test_a_hold_is_later_than_another_pass_s_of_the_same_instant`, `test_an_undo_beside_the_deletes_of_the_release_shares_the_hold`, `test_an_undo_that_deletes_before_the_release_pass_reads_the_row_shares_the_hold`, `test_a_delete_is_started_only_under_an_unbroken_hold`, `test_a_delete_is_not_started_when_the_hold_ends_before_the_renewal`, `test_no_hold_is_taken_on_an_allocation_that_is_not_released`, `test_the_reservation_s_own_number_is_assigned_again_after_its_delete`, `test_one_function_assigns_a_number_and_it_asks_what_is_counted`, `test_one_function_starts_each_change_of_a_definition`, `test_one_function_marks_an_allocation_released`); `services/execution/tests/test_wiring_claim.py` (`test_a_delete_s_margin_is_one_call_and_is_left_after_any_login`); `services/execution/tests/test_a_released_number_waits_for_its_delete_live_pg.py` (`test_the_number_is_counted_at_every_step_of_its_delete`, `test_a_delete_that_is_given_up_frees_the_number`, `test_a_pass_that_is_cut_off_frees_the_number_by_its_time`, `test_an_undo_s_hold_waits_for_an_assignment_under_way`, `test_a_release_agrees_with_the_switch_at_rest_whatever_runs_beside_it`, `test_the_picker_reads_the_held_rows_and_not_the_history`, `test_the_migration_adds_the_hold_to_rows_that_are_there`); `tests/integration/test_l2_reconcile.py` (`test_a_released_number_is_assigned_again_after_its_delete`)
- **WIRE-VLAN-15.** While a reservation is live, every switch its allocation names has the VLAN,
  or the create is owed, tried again without a save, and shown (#2664). \
  What is owed has no record of its own that could be missing: it is every switch of an
  `ACTIVE` allocation's `switch_device_ids` that `defined_switch_ids` does not hold
  (`owed_switches`), while a port is joined on the allocation or is to be (a row that is `ACTIVE`, or
  `FAILED` intended `ACTIVE`) and the reservation's wiring is not frozen (`owed_defines`). So a create that failed, one whose pass was
  cut off, and one from before the upgrade are all owed. \
  What is known of an owed create is in the allocation's `define_records`, by switch: its
  attempts, its last reason, and the claim of the pass that asks the switch now. The claim is taken
  in the start of every create, a save's, a retried join's, and a retry's, for one claim budget
  (WIRE-CLAIM-3), so no two passes ask one switch for one VLAN at once. A create another pass holds is a
  define failure with attempts 0 and the reason `create_vlan failed: another pass is creating the
  VLAN on the switch; waiting for it`, so a port there is joined by the next tick (WIRE-VLAN-9). A
  claim ends with the outcome, or with a pass that raised; a cancelled pass and a process that
  ended leave it to its time. A failure is written only under the pass's own claim, or, for a create that was
  not started, under no live one. A success is recorded whoever holds the claim, in the write that adds
  the switch to `defined_switch_ids`, which drops the record. Each write is under the allocation's
  row lock. \
  Who tries again: the next save (WIRE-VLAN-8, WIRE-VLAN-10) and every retry of a join on the
  allocation (WIRE-VLAN-9), as before; and, for a switch on which no such join waits (a `FAILED` row
  intended `ACTIVE` on that allocation and switch without a pinned reason), the retry channels
  themselves. Each retry tick reads what is owed before it drives anything, and takes at most
  `WIRING_RETRY_BATCH_SIZE` creates, oldest allocation first, by the rules of a `FAILED` row:
  attempts below `WIRING_RETRY_MAX_ATTEMPTS`, or a create that was started and never recorded, no
  pinned reason, and no live claim. At the defaults a switch that never answers is asked by the
  save and by the next three ticks, three calls each, and then no more until a manual retry or a
  save. The manual retry takes those at the cap too, and reports one outcome for each:
  `reconnected` when the VLAN is there, `released` when the allocation let go of the switch,
  `in_progress` when another pass has it, `not_retryable` for a pinned reason, else
  `still_failed`. \
  A retry asks a switch only when the fork's current wires still cross it, and nothing when the
  fork cannot be read (WIRE-RETRY-6, WIRE-RETRY-7). It holds the reservation's pass slot
  (WIRE-LAG-4) without waiting for it: while a save runs, its creates are left to it, and a save
  that arrives waits until the retry's calls are over. In one replica one manual retry at a time
  does so, since a slot is a database connection outside the pool. It starts nothing once the wiring is frozen, nor
  when the record was written since it was read, so what a retried join made or failed to make is
  not asked for twice in one tick. A create whose allocation is released meanwhile is undone, and
  one of a number that is being deleted there waits (WIRE-VLAN-8, WIRE-VLAN-14). A failed upstream
  read counts no attempt. What one reservation raises is logged by class name
  (`wiring_retry_define_failed`) and stops no other. \
  A switch that leaves the scope takes its record with it, so one that comes back starts with no
  attempts. \
  The reason holds no text of the driver or the switch, only that the login failed or the driver
  reported a failure, with the class of what was raised or the sandbox's word on a timeout; the
  execution run has the rest. \
  The cost: one statement a tick while nothing is owed, and no driver call; one `UPDATE` more for
  each create. Execution migration 0040 adds the column, which is NULL on the rows that are there
  and reads as never asked. \
  Enforced in: `services/execution/app/services/vlan_define.py` (`owed_switches`, `DefineRecord`, `DefineClaim`, `record_define_failed`, `claim_ended_if_raised`, `forget_left_defines`, `without_driver_text`); `services/execution/app/services/vlan_define_retry.py` (`owed_defines`, `due_defines`, `retry_due_defines`, `retry_owed_defines_of`, `drive_owed_defines`, `outcomes_of`); `services/execution/app/services/wiring_step.py` (`start_vlan_create`, `CREATE_IS_ANOTHER_PASS_S`, `CREATE_AFTER_THE_END`); `services/execution/app/services/vlan_service.py` (`record_allocation_defined`); `services/execution/app/services/nats_consumer.py` (`_define_pending_for_allocations`, `_refresh_allocation_scopes`); `services/execution/app/services/wiring_retry_service.py` (`run_wiring_retry_tick`, `reattempt_reservation`); `services/execution/app/models/vlan_assignment.py` (`define_records`) \
  Pinned by: `services/execution/tests/test_an_owed_vlan_is_created_without_a_save.py` (`test_a_create_that_failed_on_a_switch_between_is_made_without_a_save`, `test_a_switch_that_never_answers_is_asked_up_to_the_cap_of_a_row`, `test_of_two_switches_between_only_the_one_that_failed_is_asked_again`, `test_a_switch_where_a_port_waits_is_left_to_the_port_s_row`, `test_one_tick_asks_a_switch_once_whoever_comes_to_it`, `test_a_create_that_was_never_asked_reads_as_in_progress_and_is_made`, `test_a_pinned_reason_is_left_to_a_save`, `test_a_save_that_arrives_makes_it_and_the_tick_asks_nothing`, `test_a_switch_a_save_took_off_the_path_gets_nothing_and_starts_anew_when_it_is_back`, `test_a_switch_the_fork_uses_no_more_is_not_asked_before_the_save_is_applied`, `test_while_a_save_runs_its_creates_are_left_to_it`, `test_manual_retries_hold_one_pass_slot_at_a_time`, `test_an_upstream_that_does_not_answer_counts_no_attempt`, `test_a_healthy_lab_is_asked_nothing_over_a_hundred_ticks`, `test_nothing_is_created_for_a_reservation_that_ended`, `test_an_allocation_nothing_uses_is_owed_nothing`, `test_a_create_waits_for_the_delete_of_its_number_and_says_so`, `test_a_create_whose_allocation_is_released_meanwhile_is_undone`, `test_what_one_reservation_raises_keeps_no_other_from_its_turn`, `test_a_tick_takes_a_batch_and_leaves_the_allocation_s_other_switch`, `test_a_claimed_create_is_its_holder_s`, `test_a_claim_that_ran_out_is_work_again_at_the_cap_too`, `test_a_failure_is_written_only_while_the_create_is_owed`, `test_a_late_holder_writes_no_failure_over_another_pass`, `test_a_pass_that_raised_ends_its_claim_and_a_cancelled_one_keeps_it`, `test_a_claim_that_cannot_be_ended_hides_no_exception`, `test_what_is_known_of_a_switch_that_left_goes_unless_a_pass_holds_it`, `test_no_text_of_the_driver_or_switch_is_kept`); `services/execution/tests/test_an_owed_vlan_is_created_without_a_save_live_pg.py` (`test_a_create_that_failed_on_a_switch_between_is_made_without_a_save`, `test_two_passes_that_meet_on_a_create`, `test_a_tick_at_each_step_of_the_delete_of_its_vlan_waits_for_it`, `test_a_delete_that_comes_to_a_create_under_way_leaves_the_vlan`, `test_a_create_and_a_delete_of_one_vlan_never_meet_on_a_switch`, `test_a_tick_of_a_healthy_lab_sends_one_statement_more`, `test_what_is_owed_is_read_through_an_index_and_not_the_history`, `test_the_migration_adds_an_empty_record_to_rows_that_are_there`); `tests/integration/test_l2_reconcile.py` (`test_l2_vlan_refused_on_a_switch_between_is_created_without_a_save`)

**Out of scope.** How cabling computes a fabric (`topology.md`).

### 8.9 Layer 3 routes

**What it does.** When a reservation's device is cabled to a layer 3 switch, the switch
gets the reservation's routes: the routes drawn on the topology when there are any, else
the switch's stored config routes. Execution records exactly what it installed and
removes exactly that when the switch is no longer needed.

**Surfaces.** `_derive_l3_adjacency`, `_reconcile_l3_adjacency`, `_gate_l3_drive_routes`,
`_apply_l3_adjacency`, and `_drive_l3_route` in
`services/execution/app/services/nats_consumer.py`; the pin functions in
`services/execution/app/services/route_service.py`; the shared validator
`services/common/herd_common/l3_validation.py`; the shared route limit
`services/common/herd_common/l3_route_limit.py`.

**Rules.**

- **WIRE-L3-1.** A switch is adjacent when a hop endpoint lands on a `Layer 3 Switch`
  whose other endpoint is not a `Layer 3 Switch`; on a hop between two layer 3 switches,
  a side becomes adjacent only when the fork carries routing intent for it. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_derive_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_derive_dut_to_l3_joins_switch`, `test_derive_l3_to_l3_trunk_contributes_nothing`, `test_derive_through_l1_credits_the_l3_side`, `test_derive_l3_to_l3_trunk_with_intent_on_one_end_only`, `test_derive_l3_to_l3_trunk_with_intent_on_both_ends_is_adjacent`)
- **WIRE-L3-2.** Per switch, the reconcile provisions adjacent switches without an ACTIVE
  pin, deprovisions ACTIVE pins no longer adjacent, and considers the rest for a route
  delta; deprovisions run first, then provisions, then deltas. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_reconcile_l3_adjacency`, `_apply_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_reconcile_provisions_pinned_routes_on_first_adjacency`, `test_reconcile_deprovisions_on_last_adjacency_lost`, `test_reconcile_multi_hop_shared_adjacency_keeps_routes_until_last_hop`); `tests/integration/test_l3_reconcile.py` (`test_l3_routes_provision_on_gained_adjacency_and_release_on_lost`, `test_l3_shared_adjacency_keeps_routes_until_last_hop_leaves`)
- **WIRE-L3-3.** A provision installs the fork's routing intent for the switch when there
  is any; otherwise the routes of this reservation's existing non-RELEASED pin (the first
  in the key order of WIRE-L3-21, so ACTIVE before FAILED) when that row records any;
  otherwise the `routes` of the switch's latest
  config version. A row that records no routes is a drive-gate or route-limit refusal
  recorded before anything was applied, not an applied empty set, so it falls back to
  the config (ADR 0014 amendment for issue #1004). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_reconcile_l3_adjacency`); `services/execution/app/services/route_service.py` (`get_effective_pinned_routes`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_precedence_intent_beats_config_on_first_adjacency`, `test_precedence_no_intent_still_falls_back_to_config`, `test_precedence_decided_per_switch_in_one_reconcile`, `test_reconcile_reuses_pinned_set_not_edited_config_on_reprovision`, `test_refused_intent_then_removed_save_drives_the_configured_routes`, `test_refused_intent_then_fixed_save_drives_the_intent`, `test_failed_intent_provision_then_intent_removed_keeps_that_set_not_config`); `services/execution/tests/test_route_service.py` (`test_get_effective_pinned_routes_is_none_for_a_failed_row_with_no_routes`, `test_get_effective_pinned_routes_still_returns_a_failed_rows_routes`); `services/execution/tests/test_route_ledger_predicates.py` (`test_the_effective_pin_of_a_key_with_an_active_and_a_failed_row_is_the_active_rows`); `tests/integration/test_l3_intent_execution.py` (`test_reservation_with_intent_provisions_exactly_the_intent`)
- **WIRE-L3-4.** A switch for which that rule yields no routes is not provisioned and no
  pin is written; a FAILED row for it that records no routes is released with no driver
  call, unless a retry channel holds its drive claim. `_apply_l3_adjacency` drives and
  records nothing for a provision that carries no routes. A switch whose latest config
  version inventory refuses (WIRE-ORDER-14) is not such a switch: its routes are
  unknown, and it is recorded FAILED `l3_switch_unconfigured` instead. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_reconcile_l3_adjacency`, `_apply_l3_adjacency`); `services/execution/app/services/route_service.py` (`release_unapplied_route_pin`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_provision_skips_switch_whose_config_has_no_routes`, `test_refused_intent_removed_with_no_configured_routes_save_releases_the_row`, `test_apply_l3_adjacency_provision_with_no_routes_drives_and_records_nothing`); `services/execution/tests/test_route_service.py` (`test_release_unapplied_route_pin_releases_a_failed_row_with_no_routes`, `test_release_unapplied_route_pin_leaves_a_row_that_records_routes`, `test_release_unapplied_route_pin_leaves_an_active_row`, `test_release_unapplied_route_pin_leaves_a_claimed_row`, `test_release_unapplied_route_pin_matches_only_the_given_row_id`); `tests/integration/test_l3_route_provisioning.py` (`test_no_route_ops_when_l3_device_has_no_config`)
- **WIRE-L3-5.** A deprovision removes the pin's stored routes, never routes re-read from
  the config, and is skipped when the pin is not believed installed (ACTIVE, or FAILED
  intended `RELEASED`). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_l3_adjacency`); `services/execution/app/services/route_service.py` (`route_needs_remove`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_reconcile_deprovisions_on_last_adjacency_lost`); `tests/integration/test_l3_route_provisioning.py` (`test_route_removal_matches_provisioned_set_after_config_edit`); `services/execution/tests/test_route_ledger_predicates.py` (`test_route_needs_remove_is_true_only_for_a_pin_believed_installed`)
- **WIRE-L3-6.** A switch that stays adjacent with no routing intent is not touched, also
  when its intent was just removed. By decision (ADR 0014 phase 3 amendment, addendum
  X4). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_reconcile_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_intent_removed_keeps_the_applied_set`); `tests/integration/test_l3_intent_execution.py` (`test_save_removing_all_intent_leaves_the_applied_set`)
- **WIRE-L3-7.** A switch that stays adjacent with routing intent gets a delta by route
  identity: `remove_route` for pinned routes not in the intent, then `configure_route` for
  intent routes not pinned, in one login and logout; equal sets make no call. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_reconcile_l3_adjacency`, `_apply_l3_adjacency`, `_route_set_identity_keys`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_delta_add_only_configures_only_the_new_route`, `test_delta_remove_only_removes_only_the_dropped_route`, `test_delta_unchanged_intent_makes_no_driver_call`, `test_delta_call_order_removes_before_adds_one_login_logout`); `tests/integration/test_l3_intent_execution.py` (`test_fork_save_changing_one_route_drives_delta_and_pin_advances`)
- **WIRE-L3-8.** Route identity is the shared four-field key (destination, interface,
  next hop, virtual router) from `herd_common`, never raw dict equality. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_route_set_identity_keys`); `services/common/herd_common/l3_route_identity.py` (`route_identity_key`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_route_set_identity_uses_the_shared_herd_common_helper`)
- **WIRE-L3-9.** A switch's route calls run inside one login and logout, one execution
  run per route, identified by destination plus `interface|next_hop|virtual_router`, so
  routes differing only by next hop or virtual router are separate calls. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_drive_l3_route`, `_route_run_identity`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_provision_wraps_routes_in_one_login_logout`, `test_route_run_identity_packs_four_fields`, `test_route_run_identity_distinguishes_routes_that_differ_only_by_vrf`, `test_reconcile_ecmp_siblings_both_configured_not_collapsed`)
- **WIRE-L3-10.** A switch succeeds only when every route call succeeds. A clean provision
  pins ACTIVE (WIRE-LEDGER-2), a clean deprovision releases the pin (WIRE-LEDGER-9), and a
  clean delta stores the full new intent (WIRE-LEDGER-14). A failed provision records
  FAILED intended `ACTIVE` with the attempted routes plus any stored routes whose removal
  did not confirm (WIRE-L3-19); a failed deprovision records FAILED intended `RELEASED`
  keeping the pin; a failed delta goes through `record_route_reconcile_failed`
  (WIRE-LEDGER-15). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_reconcile_failed_provision_lands_failed_intended_active`, `test_delta_partial_failure_records_possibly_installed_routes_lands_failed`, `test_rebuild_whose_residue_removal_fails_keeps_the_residue_recorded`, `test_delta_mixed_removes_and_adds_in_one_reconcile`); `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_l3_teardown_driver_failure_keeps_pin_and_lands_failed_released`); `tests/integration/test_l2_l3_result_gating.py` (`test_l3_remove_route_result_failure_records_failed_and_keeps_pin`); `services/execution/tests/test_wiring_l3_attempt_count.py` (`test_a_failed_provision_records_the_attempts_its_failed_routes_spent`, `test_a_failed_deprovision_adds_the_attempts_its_failed_removals_spent`, `test_a_failed_reconcile_adds_the_attempts_its_failed_additions_spent`, `test_a_failed_login_records_the_login_attempts_and_drives_no_route`)
- **WIRE-L3-11.** A switch inventory reports missing, a missing template, a driver load
  that raises (with the reason WIRE-DRIVER-7 gives it), or a failed `login` records the
  switch FAILED in its direction (through `record_route_reconcile_failed` for a delta)
  with no route call. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_apply_l3_adjacency_switch_not_found_parks_provision_failed`, `test_apply_l3_adjacency_template_not_found_parks_provision_failed`, `test_apply_l3_adjacency_driver_load_raises_parks_provision_failed`, `test_apply_l3_adjacency_deprovision_switch_not_found_parks_failed`, `test_reconcile_login_failure_parks_provision_failed_no_configure_call`)
- **WIRE-L3-12.** Once the reservation's wiring is frozen no route call is started for a save,
  a delta's removals included: the pin keeps its routes, and the terminal teardown, which comes
  after the freeze, removes them all. A switch whose calls were started before the freeze is
  driven to the end of its set, and what it holds then is recorded as a pending release
  (WIRE-LEDGER-4). \
  Enforced in: `services/execution/app/services/wiring_step.py` (`start_l3_step`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_apply_l3_adjacency_drives_no_delta_once_the_reservation_has_ended`, `test_apply_l3_adjacency_frozen_reconcile_only_adds_is_noop`)
- **WIRE-L3-13.** Routing intent passes the drive gate before it is provisioned or used
  for a delta. A refused newly adjacent switch is recorded FAILED intended `ACTIVE` with
  the gate's reason, keeping the routes of an existing non-RELEASED row or, when there is
  none, storing an empty route list, which records that nothing is installed (WIRE-L3-3,
  WIRE-L3-4); a refused staying switch goes through `record_route_reconcile_failed`
  keeping its pin; neither makes a driver call. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_reconcile_l3_adjacency`, `_gate_l3_drive_routes`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_gate_missing_config_version_lands_unconfigured_failed_no_driver_call`, `test_gate_reconcile_failure_keeps_previous_pin_via_reconcile_failed_path`, `test_vrf_route_fails_switch_with_no_driver_call`)
- **WIRE-L3-14.** The gate refuses the whole switch with `l3_vrf_unsupported` when any
  route names a `virtual_router` and the switch's driver, loaded first, does not declare
  `supports_vrf`; a missing switch, a missing driver, or a broken package also refuses.
  A load refused over the package's SHA256 (`DriverDigestMismatchError` or
  `DriverDigestInvalidError`, CFG-LOAD-7 in
  [device-configuration.md](device-configuration.md)) refuses the switch with that
  load's text, `driver load failed: <ClassName>`, retryable: the retry tick records it
  with one attempt counted, so a refusal that persists stops at
  `WIRING_RETRY_MAX_ATTEMPTS` and its downloads with it, and a reconcile records it
  with none (WIRE-L3-13). Any other load failure (a failed package download) raises
  `TransientUpstreamError`, judged by `is_permanent_load_failure` (WIRE-DRIVER-7): the
  tick leaves the row undriven with no attempt counted and its reason as it was, and
  the reconcile nacks. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_gate_l3_drive_routes`, `_l3_driver_supports_vrf`); `services/execution/app/services/driver_loader.py` (`is_permanent_load_failure`, `driver_load_failure_text`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_vrf_route_fails_switch_with_no_driver_call`, `test_vrf_route_on_delta_fails_via_reconcile_failed_path`, `test_vrf_route_drives_when_the_driver_declares_supports_vrf`, `test_vrf_route_still_fails_when_the_driver_declares_only_dry_run`); `services/execution/tests/test_wiring_driver_load_classification.py` (`test_a_vrf_gate_digest_mismatch_counts_an_attempt_per_tick_and_stops_at_the_cap`, `test_the_reconcile_records_a_vrf_gate_refusal_over_the_sha256_with_no_attempt`, `test_an_outage_in_the_vrf_gate_leaves_the_tick_row_undriven_as_before`, `test_an_outage_in_the_vrf_gate_still_nacks_the_reconcile`); `tests/integration/test_l3_intent_execution.py` (`test_vrf_route_on_a_non_declaring_driver_parks_l3_vrf_unsupported`)
- **WIRE-L3-15.** The gate re-validates only when some route's
  `validated_config_version_id` is missing or differs from the id of the switch's current
  latest config version; when every stamp is current the routes are trusted as saved. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_gate_l3_drive_routes`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_gate_missing_validation_stamp_revalidates_and_drives_clean_route`, `test_gate_stale_validation_stamp_revalidates_against_current_config`, `test_gate_current_validation_stamp_trusts_verbatim_no_content_check`, `test_gate_current_validation_stamp_skips_the_interface_check_too`)
- **WIRE-L3-16.** Re-validation refuses with `l3_switch_unconfigured` when the switch has
  no config version or no usable interface, or inventory refuses its stored latest
  version (WIRE-ORDER-14, either of the gate's reads), and otherwise runs the shared per-route
  validator with the config's interfaces, virtual routers, and interface ports and the
  ports this fork's hops land on; the first failing route refuses the whole switch with
  its reason. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_gate_l3_drive_routes`, `_validate_route_at_drive_time`, `_wired_ports_by_device`); `services/common/herd_common/l3_validation.py` (`validate_one_route`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_gate_unknown_interface_among_intent_fails_whole_switch_no_driver_call`, `test_gate_route_on_an_unwired_interface_fails_the_switch`, `test_gate_route_on_a_logical_interface_drives_normally`, `test_gate_declared_port_is_what_the_interface_resolves_against`, `test_wired_ports_by_device_groups_both_endpoints_and_skips_malformed_rows`, `test_drive_time_revalidation_judges_a_route_against_the_declared_vrfs`)
- **WIRE-L3-17.** A driver that declares `supports_vrf` receives `virtual_router` on every
  route call (null for a default-table route); any other driver never receives the
  keyword. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_drive_l3_route`, `_apply_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_declaring_driver_receives_virtual_router_null_for_a_default_table_route`, `test_non_declaring_driver_is_never_handed_the_virtual_router_keyword`); `tests/integration/test_l3_intent_execution.py` (`test_vrf_route_reaches_a_declaring_driver_with_the_keyword`, `test_a_default_table_route_still_carries_no_vrf_to_a_non_declaring_driver`)
- **WIRE-L3-18.** A latest-config read that answers 5xx, fails in transport, or (since
  #1216) answers 401 or 403 raises `TransientUpstreamError`, so the message is nacked
  before any L3 driver call of that pass and the fork version is left unstamped. The
  switch whose read failed gets no route row written or changed: it is neither skipped
  as having no routes nor refused `l3_switch_unconfigured`, and the redelivery
  provisions it. What the same pass did before the read stays as it was left, as for any
  nack: the L1 and L2 layers, which run first; another switch the L3 pass already
  settled (recorded FAILED by the drive gate, or released by WIRE-L3-4); and a stale
  build row already parked FAILED intended `RELEASED`, which the retry channels then
  remove. A 404 (or any other non-200 below 500 but a 409, WIRE-ORDER-14) means the
  switch has no config. \
  Enforced in: `services/execution/app/services/wiring/upstream.py` (`_fetch_latest_config`, `_raise_if_token_refused`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_config_fetch_5xx_raises_transient_for_nak`, `test_config_fetch_404_returns_none`, `test_config_read_auth_error_without_intent_naks_then_installs_routes`, `test_config_read_auth_error_on_intent_gate_naks_not_unconfigured`)
- **WIRE-L3-19.** A provision of a switch that has a FAILED pin (a save rebuilding a
  switch whose provision or delta failed, or a build or release retry) first drives
  `remove_route` for the pin's stored routes that its own route set does not name, then
  `configure_route` for its set, in the same login and logout, so a rebuild never
  forgets a route an earlier failed pass may have left on the switch. A residue removal
  that fails leaves the switch FAILED and keeps that route stored next to the route set. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_l3_adjacency`); `services/execution/app/services/route_service.py` (`possibly_installed_routes`, `routes_not_in`, `union_routes`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_save_after_failed_delta_removes_the_routes_its_intent_drops`, `test_retry_after_failed_delta_removes_the_routes_its_intent_drops`, `test_rebuild_whose_residue_removal_fails_keeps_the_residue_recorded`); `services/execution/tests/test_route_service.py` (`test_possibly_installed_routes_reads_a_failed_row_of_either_direction`, `test_possibly_installed_routes_ignores_an_active_pin`, `test_union_routes_dedups_by_route_identity_keeping_first_occurrence`, `test_routes_not_in_compares_by_identity_not_raw_dict_equality`)
- **WIRE-L3-20.** One provision configures at most 1,000 distinct routes on a switch,
  per reservation pin (`MAX_ROUTES_PER_SWITCH`, one constant shared with cabling's save
  check, TOPO-L3-12; #1493), counted by the WIRE-L3-8 identity so a duplicate counts
  once. This bounds what a drive configures, not what a switch holds: a pin stored
  before the limit keeps its routes, a FAILED pin's record can grow past it
  (WIRE-L3-19), and inventory's config schema and config-apply jobs hold no route limit
  (a config is held to the bounds of its schema check alone, CFG-SCHEMA-17).
  Execution refuses a route set over the limit before any driver call, with the fixed
  reason `l3_too_many_routes`, in two places. The drive gate checks it first, before the
  VRF check and any inventory read, so intent stored before the limit existed is refused
  like any gate failure (WIRE-L3-13), from the reconcile and from a build retry. Every
  provision, whatever its route source (intent, a reused pin, the switch's configured
  routes, a retry's stored set), is first deduplicated by identity and then checked
  before its residue read, claim, switch read, or driver load; a refusal records FAILED
  intended `ACTIVE` keeping any routes an existing FAILED row records, or an empty list
  for a fresh switch, with no attempt from the reconcile and one from a retry. On the
  retry path the write is the row-id compare-and-swap of WIRE-CLAIM-10: a row that no
  longer intends `ACTIVE`, is no longer FAILED, or is held by another pass is not
  written. On the reconcile path it is the key-based write the gate's refusals use, so
  on a frozen reservation it records the teardown's park instead (WIRE-LEDGER-17):
  `FAILED` intended `RELEASED`, attempts 0, the reason `TEARDOWN_PENDING_REMOVAL`, the
  routes stored as above. A refusal that lands after the teardown parked the row
  therefore leaves it intended `RELEASED` with the routes it records, for the
  release-direction retry channels, apart from the stale read that section 13 states for
  every key-based write. Removals are never limited: a deprovision, a delta's removals,
  and a provision's residue (WIRE-L3-19) are driven whatever their count, since refusing
  one would leave routes installed. The reason is retryable. A refused row that records
  no routes falls back to the configured routes (WIRE-L3-3), so a config trimmed under
  the limit is driven by the next reconcile, a manual retry, or the background retry
  while the row is under `WIRING_RETRY_MAX_ATTEMPTS`; a refused row that records routes
  is re-driven from them, so a config trim does not help it, and new intent under the
  limit, the switch leaving the fork's wiring, or the teardown settles it. \
  Enforced in: `services/common/herd_common/l3_route_limit.py` (`MAX_ROUTES_PER_SWITCH`, `route_limit_exceeded`, `distinct_route_count`); `services/execution/app/services/nats_consumer.py` (`_gate_l3_drive_routes`, `_apply_l3_adjacency`, `_l3_route_set_over_limit`, `L3_TOO_MANY_ROUTES_REASON`) \
  Pinned by: `services/common/tests/test_l3_route_limit.py` (`test_the_limit_is_the_owners_one_thousand`, `test_at_the_limit_is_allowed_and_one_over_is_refused`, `test_distinct_route_count_counts_a_duplicate_once`, `test_distinct_route_count_uses_the_shared_identity_not_raw_dicts`, `test_limit_plus_duplicates_is_still_at_the_limit`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_gate_refuses_an_over_limit_stored_intent_with_no_driver_call_or_read`, `test_gate_refuses_an_over_limit_delta_and_keeps_the_previous_pin`, `test_gate_passes_an_intent_at_the_limit_counting_a_duplicate_once`, `test_configured_routes_over_the_limit_are_refused_with_no_driver_call`, `test_configured_routes_at_the_limit_drive_once_each_even_when_duplicated`, `test_a_retry_refuses_a_pin_stored_over_the_limit_and_keeps_it`, `test_a_reconcile_refusal_keeps_the_routes_a_failed_row_records`, `test_a_retry_refusal_writes_nothing_on_a_row_parked_since_it_was_planned`, `test_a_retry_refusal_writes_nothing_on_a_row_another_pass_holds`, `test_a_retry_refusal_writes_nothing_on_a_row_released_since_and_inserts_none`, `test_the_route_limit_refusal_comes_before_the_residue_read_claim_and_load`, `test_a_reconcile_route_limit_refusal_after_the_freeze_keeps_the_teardown_park`)
- **WIRE-L3-21.** Before #2007 one (reservation, switch) key could hold more than one
  non-RELEASED pin, since the one-pin index covered ACTIVE rows only: an ACTIVE and a
  FAILED pin, or two FAILED pins. Since #2007 the one-live-pin index refuses that
  (WIRE-LEDGER-3) and migration 0029 settled every such key (WIRE-LEDGER-20), so every
  pick below meets at most one pin; the order is kept as it was for a key that would
  hold more, and the tests of it seed such a key below the index. Every pick of one pin of a key in `route_service` takes the
  first in one order, `KEY_PIN_ORDER`: the ACTIVE pin, then a FAILED pin, then a pin in any other
  status, by an explicit rank and never by the string order of the status names; pins
  of one rank oldest first by `created_at`, then by the smaller `id`, so the answer is
  the same row on every run. So the effective pin (WIRE-L3-3), the deprovision gate
  (WIRE-L3-5), and the possibly installed routes (WIRE-L3-19) of a key holding an ACTIVE
  and a FAILED pin are read from the ACTIVE pin, and the terminal teardown's deprovision
  of that ACTIVE pin removes its own routes (#1987). The retry channel does not follow
  the order: `_reattempt_l3_rows` maps a switch to the last pin it loaded, so with two
  FAILED pins of one key each removal's release and failure write would name that pin
  by id, not the pin the removal was for; with one live pin per key (#2007) the map
  meets one pin per switch of a reservation. \
  Enforced in: `services/execution/app/services/route_service.py` (`PIN_STATUS_RANK`, `KEY_PIN_ORDER`, `get_effective_pinned_routes`, `route_needs_remove`, `possibly_installed_routes`) \
  Pinned by: `services/execution/tests/test_route_ledger_predicates.py` (`test_the_effective_pin_of_a_key_with_an_active_and_a_failed_row_is_the_active_rows`, `test_the_effective_pin_is_the_first_pin_in_the_key_order`, `test_route_needs_remove_judges_the_active_pin_of_a_key_that_also_holds_a_failed_build`, `test_route_needs_remove_judges_the_oldest_of_two_failed_pins`, `test_possibly_installed_routes_of_two_failed_pins_are_the_oldest_pins`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_teardown_of_a_key_with_an_active_and_a_failed_pin_removes_both_pins_routes`); `services/execution/tests/test_route_pin_key_order_live_pg.py` (`test_the_readers_take_the_first_pin_in_the_key_order`)
- **WIRE-L3-22.** Every key-based writer that takes one pin of a key takes the first in
  the WIRE-L3-21 order: `record_route_failed` without a row id, `release_route_membership`
  without a row id, the FAILED-pin flip and the frozen park of `record_route_active`, and
  `release_unapplied_route_pin` (of the unclaimed FAILED pins, read `FOR UPDATE`, and
  released only when it records no routes). So a
  build failure by key on a key holding an ACTIVE pin changes no pin of the key (the
  WIRE-LEDGER rule that a build failure never downgrades an ACTIVE row), a release
  failure by key is written on the ACTIVE pin, and a release by key releases the ACTIVE
  pin; a FAILED pin beside it is left as it is. Of two FAILED pins the oldest is the one
  written, flipped, parked, or released. The key-based failure write, the frozen park, and
  the release take their pin `FOR UPDATE` with `LIMIT 1` (WIRE-LEDGER-19). \
  Enforced in: `services/execution/app/services/route_service.py` (`KEY_PIN_ORDER`, `_key_pin_for_write`, `record_route_failed`, `release_route_membership`, `record_route_active`, `release_unapplied_route_pin`) \
  Pinned by: `services/execution/tests/test_route_ledger_predicates.py` (`test_a_build_failure_by_key_changes_neither_pin_of_a_key_with_an_active_pin`, `test_a_release_failure_by_key_is_written_on_the_active_pin_of_a_two_pin_key`, `test_a_release_failure_by_key_among_failed_pins_is_written_on_the_oldest`, `test_releasing_by_key_releases_only_the_first_pin_in_the_key_order`, `test_a_provision_over_two_failed_pins_settles_the_oldest_active`, `test_a_frozen_provision_over_two_failed_pins_parks_the_oldest`, `test_an_unapplied_pin_release_of_two_empty_failed_pins_releases_the_oldest`); `services/execution/tests/test_route_pin_key_order_live_pg.py` (`test_a_build_failure_by_key_changes_neither_pin_of_a_key_with_an_active_pin`, `test_a_release_failure_by_key_is_written_on_the_first_pin_in_the_key_order`, `test_a_release_by_key_takes_the_first_pin_and_by_row_id_exactly_that_pin`, `test_a_provision_over_two_failed_pins_settles_the_oldest_active`, `test_an_unapplied_pin_release_of_two_empty_failed_pins_releases_the_oldest`)
- **WIRE-L3-23.** After a successful deprovision the shared apply releases, by its id,
  the pin the deprovision item carries (a pin the terminal teardown parked) or else the
  pin a retry loaded, and only for neither (the reconcile's deprovisions, the teardown's
  ACTIVE pins) the key's first pin; the terminal teardown releases a parked pin that
  records no routes by its id too. So on a key
  that also holds an ACTIVE pin, a retry's removal of a FAILED pin releases the FAILED
  pin and leaves the ACTIVE pin as it was, and the teardown's ACTIVE pin keeps its own
  deprovision, which when it alone fails leaves that pin FAILED intended `RELEASED` with
  its routes (#1987). The deprovision gate and the failure writes of a teardown
  deprovision stay key-based (WIRE-L3-21, WIRE-L3-22). When a key holds an ACTIVE pin and
  a parked FAILED pin, both removals fail, and the ACTIVE pin is the older, the second
  failure write takes the oldest FAILED pin of the key, which is by then the former ACTIVE
  pin, and replaces that pin's routes with the parked pin's, so the former ACTIVE pin's
  routes are recorded on no row. Since #2007 no key holds two live pins (WIRE-LEDGER-3),
  so a teardown meets one pin per key and its failed removal keeps that pin's routes. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_l3_adjacency`, `_teardown_ledger_rows`); `services/execution/app/services/route_service.py` (`release_route_membership`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_teardown_releases_a_parked_pin_with_no_routes_by_its_id_not_the_active_pin`, `test_teardown_releases_the_parked_pin_its_removal_was_for_when_the_active_pins_failed`, `test_a_release_retry_on_a_key_that_also_holds_an_active_pin_releases_the_retried_pin`, `test_a_provision_racing_another_replicas_failed_build_reads_its_pin_and_keeps_no_route`); `services/execution/tests/test_route_ledger_predicates.py` (`test_releasing_by_row_id_releases_only_that_pin`)

**Out of scope.** What makes routing intent valid at save time (`topology.md`); config
versions (`device-configuration.md`).

### 8.10 Driver calls and how success is judged

**What it does.** Every switch command is run in an isolated process, retried briefly if
it fails, and counted as done only when the driver's own answer says so.

**Surfaces.** `_run_sandbox` and `_run_driver_with_retry` in
`services/execution/app/services/nats_consumer.py`; `execute_driver_method` in
`services/execution/app/services/driver_sandbox.py`; `driver_result_failed` and
`build_context` in `services/execution/app/services/execution_service.py`.

**Rules.**

- **WIRE-DRIVER-1.** Each driver action runs in its own sandboxed child process with
  `EXECUTION_TIMEOUT_SECONDS`; a driver exception comes back as the error
  `driver raised <ClassName>`, never its message. \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`execute_driver_method`, `_parse_driver_exception`, `driver_raised_text`) \
  Pinned by: `services/execution/tests/test_driver_sandbox.py` (`test_execute_failing_driver`, `test_execute_timeout`, `test_execute_connect_ports_via_method_kwargs`)
- **WIRE-DRIVER-2.** A failed action is retried in line, three attempts in all, sleeping
  0.2 seconds then doubling to at most 2 seconds; the attempts made are added to the row
  on failure. The tests pin the attempt count; no test asserts the backoff delays. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_run_driver_with_retry`, `WIRING_DRIVER_ATTEMPTS`, `WIRING_DRIVER_INITIAL_DELAY`, `WIRING_DRIVER_MAX_DELAY`) \
  Pinned by: `services/execution/tests/test_wiring_driver_install_once.py` (`test_a_failed_install_is_tried_once_per_action_not_once_per_attempt`, `test_every_attempt_is_run_without_the_sandbox_install`)
- **WIRE-DRIVER-3.** An action fails when the sandbox reports failure, or when its output
  is a dict with a `success` key whose value is falsy; output with no `success` key
  succeeds. \
  Enforced in: `services/execution/app/services/execution_service.py` (`driver_result_failed`); `services/execution/app/services/nats_consumer.py` (`_run_driver_with_retry`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_reconcile_present_key_falsy_result_is_failure`, `test_reconcile_bare_data_output_stays_success`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_reconcile_present_key_falsy_result_is_failure`, `test_reconcile_bare_data_output_stays_success`); `tests/integration/test_l2_l3_result_gating.py` (`test_l2_add_to_vlan_result_failure_records_failed`, `test_l3_configure_route_result_failure_records_failed`, `test_l3_remove_route_result_failure_records_failed_and_keeps_pin`)
- **WIRE-DRIVER-4.** A driver failure never nacks the message: it lands a FAILED row and
  the message is acked. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_one_port_action`, `_apply_one_vlan_action`, `_apply_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_driver_failure_acks_and_does_not_raise`)
- **WIRE-DRIVER-5.** Every login, logout, and change of a switch session writes one
  execution run with the action, its ports or route identity, its keyword arguments, the
  reservation id, the context with password fields redacted, a start time taken before
  its first attempt and an end time after its last, and either SUCCESS with the JSON of
  the last attempt's output or FAILED with the last attempt's error and no output. An
  attempt whose sandbox call raises is recorded by the exception's class name,
  `driver raised <ClassName>` (`driver_sandbox.driver_raised_text`, the form
  WIRE-DRIVER-1 gives a driver that raised in its child), on the run and in the reason
  of each wiring row the failure is written to (after `driver login failed: ` for a
  login, and after `create_vlan failed: ` on a join a failed definition parks), and its
  message goes to the log only. An
  empty output is stored as JSON `null` on a login, a port or VLAN change, and a VLAN
  definition op, and as no output on a logout or a route call. The acting user is the
  nil UUID and the initiator `wiring` (CFG-RUN-10). A VLAN definition op (`create_vlan`, `delete_vlan`) writes one run for the
  op alone: the login and logout of its own session write none, and a failed login is
  recorded on the op's run as `driver login failed: <error>`, the login's last error.
  Every attempt hands the sandbox exactly the loaded driver path, the action, the
  context unredacted, the keyword arguments, and the template's password keys, with
  `install_dependencies` false and no ports, timeout, dry-run flag, or metadata of its
  own. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`WIRING_SYSTEM_USER`, `_run_driver_with_retry`, `_apply_wiring_pairs`, `_apply_one_port_action`, `_apply_l2_memberships`, `_apply_one_vlan_action`, `_undo_lost_join`, `_run_vlan_definition_op`, `_apply_l3_adjacency`, `_drive_l3_route`); `services/execution/app/services/driver_sandbox.py` (`driver_raised_text`); `services/execution/app/services/execution_service.py` (`redact_context_for_logging`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_port_action_runs_carry_timestamps`, `test_every_l1_driver_action_writes_one_run_matching_its_sandbox_call`); `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_every_l2_driver_action_writes_one_run_matching_its_sandbox_call`, `test_lost_join_undo_writes_one_run_matching_its_sandbox_call`); `services/execution/tests/test_nats_consumer_vlan_definitions.py` (`test_vlan_definition_op_writes_one_run_matching_its_sandbox_call`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_every_l3_driver_action_writes_one_run_matching_its_sandbox_call`); `services/execution/tests/test_wiring_retry_service.py` (`test_retry_records_a_raised_driver_call_by_class_name`); `services/execution/tests/test_execution_service.py` (`test_redact_context`)
- **WIRE-DRIVER-6.** The driver's context carries every device `field_data` key prefixed
  `HERD_`, plus the device id, name, connection type, reservation id, and user id,
  written after the fields, so a field stored spelled exactly like one of those keys
  (INV-TPL-5 refuses adding one) reaches the driver as the metadata value;
  `docs/DRIVERS.md`, Execution metadata, states every other case (issue #1785). \
  Enforced in: `services/execution/app/services/execution_service.py` (`build_context`) \
  Pinned by: `services/execution/tests/test_execution_service.py` (`test_build_context`); `services/execution/tests/test_driver_context_metadata_keys.py` (`test_a_field_keyed_like_device_metadata_reaches_the_driver_as_the_metadata`, `test_a_field_keyed_like_device_metadata_in_upper_case_loses_in_the_child_environment`, `test_a_reserved_name_the_builder_does_not_write_collides_with_nothing`)
- **WIRE-DRIVER-7.** A driver load that raises parks the switch's rows in their own
  direction with no driver call, classified by the kind of failure. A broken package
  (`DriverPackageError`) is permanent: the reason is `WIRING_UNRESOLVABLE_REASON` followed
  by `driver load failed: DriverPackageError`, with no attempt counted, and neither retry
  channel retries it (WIRE-RETRY-4). Any other load failure, a failed package download
  in particular, is transient: the reason is `driver load failed: <ClassName>` (the
  wrapped cause's class, for example `ConnectError`, or `TimeoutError` for a download
  past its total deadline, CFG-LOAD-2, or `DriverDigestMismatchError` for a download
  that does not hash to the switch's SHA256, CFG-LOAD-7), with one attempt counted, and both
  retry channels drive the row again in its direction, builds and releases (a teardown's
  included) alike, until the row reaches `WIRING_RETRY_MAX_ATTEMPTS`. The L3 VRF
  capability check in the drive gate loads the driver before the apply does, and is
  bounded the same way for a digest refusal: the gate's reason is the same text, which
  the retry tick records with one attempt counted and a reconcile with none; a failed
  download there raises `TransientUpstreamError` instead (WIRE-L3-14). A transient failure in the L2 `create_vlan` pre-pass parks the
  dependent joins under `create_vlan failed: driver load failed: <ClassName>`. The stored
  text never carries the exception's message, which goes only to the log. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_wiring_load_failure`, `_apply_wiring_pairs`, `_run_vlan_definition_op`, `_apply_l2_memberships`, `_apply_l3_adjacency`, `_l3_driver_supports_vrf`); `services/execution/app/services/driver_loader.py` (`is_permanent_load_failure`, `driver_load_failure_text`); `services/execution/app/services/wiring_retry_service.py` (`is_retryable_failure`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_driver_load_raise_parks_pairs_failed_without_nak`); `services/execution/tests/test_wiring_driver_load_classification.py` (`test_wiring_load_failure_reason_and_attempts_by_kind`, `test_l1_transient_download_failure_parks_build_and_release_retryable`, `test_l1_broken_package_parks_build_and_release_permanent`, `test_l2_transient_download_failure_parks_add_and_remove_retryable`, `test_l2_transient_failure_during_vlan_define_parks_the_add_retryable`, `test_l3_transient_download_failure_parks_provision_and_deprovision_retryable`, `test_l3_broken_package_parks_provision_and_deprovision_permanent`, `test_l1_transient_rows_converge_on_the_next_retry_tick`, `test_l2_transient_remove_converges_on_the_next_retry_tick`, `test_l3_transient_rows_converge_on_the_next_retry_tick`, `test_l1_broken_package_rows_are_not_retried_by_the_tick`, `test_teardown_l1_removal_with_transient_download_failure_stays_retryable`, `test_a_digest_failure_is_transient_with_one_attempt_and_its_own_class_name`, `test_l1_digest_mismatch_parks_build_and_release_retryable`, `test_l2_digest_mismatch_parks_add_and_remove_retryable`, `test_l3_digest_mismatch_parks_provision_and_deprovision_retryable`, `test_a_digest_mismatch_that_persists_ends_at_the_retry_attempts_cap`, `test_a_vrf_gate_digest_mismatch_counts_an_attempt_per_tick_and_stops_at_the_cap`); `services/execution/tests/test_upstream_total_deadlines.py` (`test_wiring_retry_with_a_stalled_download_returns_the_transient_outcome`); `services/execution/tests/test_wiring_retry_service.py` (`test_is_retryable_classifies_pinned_reasons_not_retryable`)

- **WIRE-DRIVER-8.** A wiring driver action installs the package's dependencies at
  most once, before its first attempt: `_run_driver_with_retry` calls
  `prepare_driver_dependencies` (on a worker thread) and then runs each attempt with
  `install_dependencies=False`, so no attempt installs. The install runs only with
  `ALLOW_DRIVER_PIP_INSTALL` on, for a package that has a `requirements.txt` and no
  `_deps` yet (CFG-SBX-8), and is stopped at 60 seconds
  (`DRIVER_PIP_INSTALL_TIMEOUT_SECONDS`). An install that fails, times out, or exits
  non-zero is logged and not repeated by the remaining attempts, which run the driver
  child without the missing dependencies; the next action, and the next pass, try it
  once again. So one action's worst case is one install timeout plus three attempt
  timeouts plus the backoff, which is what the claim budget counts (WIRE-CLAIM-3).
  Before #1495 every attempt installed while `_deps` was missing. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_run_driver_with_retry`, `_prepare_driver_dependencies`); `services/execution/app/services/driver_sandbox.py` (`prepare_driver_dependencies`, `execute_driver_method`, `DRIVER_PIP_INSTALL_TIMEOUT_SECONDS`) \
  Pinned by: `services/execution/tests/test_wiring_driver_install_once.py` (`test_a_failed_install_is_tried_once_per_action_not_once_per_attempt`, `test_each_action_tries_the_install_once_again`, `test_an_install_that_succeeds_is_not_repeated_by_the_next_action`, `test_no_install_runs_when_none_is_due_or_enabled`, `test_every_attempt_is_run_without_the_sandbox_install`); `services/execution/tests/test_driver_sandbox.py` (`test_install_dependencies_false_never_runs_pip`, `test_the_install_timeout_is_sixty_seconds`)
- **WIRE-DRIVER-9.** A switch inventory answered with `field_data_withheld` true
  (INV-DEV-19: part of its stored `field_data` nests past the bound and was left out)
  is not driven: a driver given that context would run with fields missing. Every
  wiring apply judges its switch read through the one function
  `wiring_switch_read_failure` (the L1 cross-connects, the L2 memberships, the L2 VLAN
  definition op, and the L3 routes), which answers, in order, the switch not found
  (an inventory 404, WIRE-ORDER-11), the field_data withheld
  (`execution_service.device_field_data_withheld`, the check CFG-EXEC-17 uses), or
  the template not found. A withheld switch records every row of the switch in its
  own direction FAILED with `wiring_field_data_withheld_reason`, `recorded hop
  unresolvable: field_data of <switch label> <id> withheld by inventory` (label
  `switch`, `L2 switch`, or `L3 switch`), with no attempt counted, before any context
  is built, any driver is loaded, or any run is written, the way a missing template is
  recorded: the reason starts with `WIRING_UNRESOLVABLE_REASON`, so neither retry
  channel drives the row (WIRE-RETRY-4) and a release row stays where it was believed
  live, neither torn down nor driven; the admin re-drive takes such a release row up
  once the switch's field_data has been replaced (WIRE-RETRY-21). A dependent L2 add
  of a VLAN definition refused this way is parked under the same reason, not under a
  retryable `create_vlan failed` text. The L3 drive gate's VRF capability check loads
  no driver for such a switch and answers the same reason, which the reconcile and the
  retry tick record with no attempt counted, while the tick counts one for every other
  gate refusal. Only the switch's own
  record is judged: a hop endpoint read only for its connection type (a device the
  reservation wires to a switch) is classified as before, since its `field_data`
  reaches no driver. An answer with no `field_data_withheld` key reads as false. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`wiring_switch_read_failure`, `wiring_field_data_withheld_reason`, `_apply_wiring_pairs`, `_run_vlan_definition_op`, `_apply_l2_memberships`, `_apply_l3_adjacency`, `_l3_driver_supports_vrf`); `services/execution/app/services/execution_service.py` (`device_field_data_withheld`) \
  Pinned by: `services/execution/tests/test_device_field_data_withheld.py` (`test_l1_pins_a_withheld_switchs_build_and_release_with_no_driver_load`, `test_l1_drives_the_same_switch_when_nothing_is_withheld`, `test_l2_pins_a_withheld_switchs_add_and_remove_with_no_driver_load`, `test_l2_vlan_definition_on_a_withheld_switch_parks_the_add_with_no_driver_load`, `test_l2_drives_the_same_switch_when_nothing_is_withheld`, `test_l3_pins_a_withheld_switchs_provision_and_deprovision_with_no_driver_load`, `test_l3_drives_the_same_switch_when_nothing_is_withheld`, `test_the_l3_vrf_gate_refuses_a_withheld_switch_with_no_driver_load`, `test_the_l3_vrf_gate_loads_the_same_switchs_driver_when_nothing_is_withheld`); `services/execution/tests/test_wiring_pinned_release_redrive.py` (`test_a_withheld_switch_at_teardown_is_pinned_and_redriven_once_its_field_data_is_fixed`); `services/execution/tests/test_device_field_data_withheld.py` (`test_the_retry_tick_records_a_withheld_switch_with_no_attempt_counted`, `test_the_retry_tick_counts_the_attempt_of_another_gate_refusal`); `services/execution/tests/test_wiring_unreadable_switch.py` (`test_l1_rows_of_an_unreadable_switch_record_no_attempt`, `test_l2_rows_of_an_unreadable_switch_record_no_attempt`, `test_l3_rows_of_an_unreadable_switch_record_no_attempt`, `test_an_l3_reconcile_on_an_unreadable_switch_keeps_its_pin_and_counts_no_attempt`)
- **WIRE-DRIVER-10.** Each attempt of a wiring driver action (WIRE-DRIVER-2) that
  returns failure without raising, the sandbox reporting failure (a timeout among
  them) or the driver's output reporting it (WIRE-DRIVER-3), logs one WARNING on the
  `app.services.nats_consumer` logger, the last attempt included: the message
  `Wiring driver call <action> on device <device id> returned failure on attempt <n>
  of 3`, and the fields `action` (`wiring_driver_call_failed`), `driver_action`,
  `device_id`, and `attempt`. Nothing of the result reaches that record, its error
  included, and nothing of the context. An attempt that raised logs only its
  `wiring_driver_call_raised` line (WIRE-DRIVER-5), which carries the same
  `device_id` field, and a successful attempt logs neither. The device id in both
  lines is `str()` of the `device_id` argument of `_run_driver_with_retry`, a
  required keyword-only UUID that every call site passes as the id of the switch it
  drives (`switch_uuid`); nothing in the context is read for it. The run records only
  the last attempt, so these lines are the one trace of an earlier attempt that failed
  and may still have changed the switch (issue #1791; section 13). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_run_driver_with_retry`, `_apply_wiring_pairs`, `_apply_one_port_action`, `_run_vlan_definition_op`, `_apply_l2_memberships`, `_undo_lost_join`, `_apply_one_vlan_action`, `_drive_l3_route`, `_apply_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_wiring_driver_attempt_failure_log.py` (`test_each_attempt_that_returned_failure_logs_one_warning`, `test_every_retried_action_logs_its_returned_failures`, `test_the_device_id_is_a_required_keyword_only_argument`, `test_a_call_without_the_device_id_keyword_runs_no_attempt`, `test_the_context_changes_nothing_in_either_line`, `test_no_driver_or_device_text_reaches_the_log_record`); `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_each_failed_l1_attempt_line_names_the_switch_the_call_ran_on`); `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_each_failed_l2_attempt_line_names_the_switch_the_call_ran_on`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_each_failed_l3_attempt_line_names_the_switch_the_call_ran_on`); `services/execution/tests/test_nats_consumer_vlan_definitions.py` (`test_each_failed_definition_attempt_line_names_the_switch_the_call_ran_on`, `test_a_create_vlan_answered_on_a_retry_is_told_apart_by_its_failed_attempt_line`); `services/execution/tests/test_wiring_retry_l2.py` (`test_each_failed_attempt_line_of_a_lost_join_and_its_undo_names_the_switch`); `services/execution/tests/test_wiring_retry_service.py` (`test_retry_records_a_raised_driver_call_by_class_name`)

**Out of scope.** Driver package loading, caching, and validation (`inventory.md`,
`device-configuration.md`); the driver method contract (`DRIVERS.md`).

### 8.11 Settling builds whose intent is gone

**What it does.** If a change failed and the user then removed it from the topology,
execution stops trying to build it and instead makes sure nothing of it is left on the
switch.

**Surfaces.** The full reconciles in `services/execution/app/services/nats_consumer.py`.

**Rules.**

- **WIRE-STALE-1.** The L1 pass settles each FAILED intended-`ACTIVE` row whose
  pair is neither intended nor ACTIVE and whose reason is not a pinned one: it adds the
  pair to the release side; the build side still compares the intended set only with
  ACTIVE rows, so a failed pair that is still intended is built again (WIRE-STALE-5). The
  row is
  parked (intended `RELEASED`, attempts 0, `WIRING_STALE_BUILD_REASON`) at its own step
  in the apply, right before its pair's `pair_needs_release` gate on its switch (after
  that switch's login and the removals ahead of it; before the failure write on a
  switch that cannot be driven or whose login failed), not at the start of the pass
  (#1823). The park leaves the row held by this pass (`claimed_until` the park's time
  plus one row's claim budget, recorded in the pass's `ParkHolds`), so neither the retry
  tick's due select nor a claim takes it until its disconnect's release or failure
  write clears the stamp, or the pass ends and clears it, or, when the process died,
  the budget has passed; the manual retry reports it `in_progress` meanwhile. A park
  that finds the row already intended `RELEASED` and unclaimed (a retry's intent
  revalidation parked it since the read) holds it with its values kept; one that finds
  it under another pass's live claim in that direction, gone, or `RELEASED` is
  declined, and the pass drives and writes nothing for the pair. One that finds it
  `ACTIVE` (a retry that read the intent before the save built it since the read) parks
  and holds nothing, and the pair goes through the `pair_needs_release` gate, which
  admits it, so the reconcile disconnects it and releases the row, as before #1823; no
  retry channel selects or claims an ACTIVE row, so nothing else drives it meanwhile.
  On a switch that cannot be driven or whose login failed, the parked row's failure
  write records the load's or the login's reason and attempts (the park reset the
  build's), with no hold, due for the next tick. A row still intended `ACTIVE` under a
  retry pass's live build claim is left to its holder, and the version is applied again
  (WIRE-CLAIM-11); before #2283 its claim was cleared and the pass removed the pair at the
  same time. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_wiring_changed`, `_apply_wiring_pairs`, `NON_RETRYABLE_REASON_PREFIXES`); `services/execution/app/services/wiring_claim.py` (`RemovalParks`, `park_planned`, `park_holds_cleared_at_end`); `services/execution/app/services/l1_assignment_service.py` (`park_stale_l1_build`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_full_reconcile_settles_stale_failed_build_through_release`, `test_full_reconcile_still_rebuilds_failed_build_that_is_still_intended`, `test_a_build_row_with_a_pinned_reason_is_not_release_driven`); `services/execution/tests/test_wiring_pass_park_holds.py` (`test_a_row_a_pass_parked_is_held_through_its_own_removal`, `test_the_reconcile_parks_a_stale_row_only_at_its_own_step`, `test_a_tick_ahead_of_the_reconciles_step_leaves_one_removal`, `test_a_pass_whose_read_another_pass_then_parked_drives_nothing_for_it`, `test_a_holding_park_over_an_unclaimed_release_row_keeps_its_values`, `test_a_stale_row_built_since_the_reconciles_read_is_removed_once`, `test_a_stale_row_on_a_switch_whose_driver_cannot_load_goes_to_the_retry_channels`, `test_a_stale_row_on_a_switch_whose_login_fails_goes_to_the_retry_channels`); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_a_retry_inside_the_reconciles_removal_of_a_stale_row_drives_nothing`, `test_a_claim_landing_inside_a_holding_l1_or_l2_park_waits_and_then_loses`, `test_a_holding_park_of_an_active_row_answers_it_and_releases_its_lock`); `tests/integration/test_wiring_changed_reconcile.py` (`test_a_removed_failed_build_on_a_two_switch_reservation_is_disconnected_once`)
- **WIRE-STALE-2.** The L2 reconcile does the same for memberships, parking and holding
  each stale join right before its `membership_needs_remove` gate on its switch (after
  the define pre-pass, the switch's login, and the removes ahead of it); a declined park
  drives and writes nothing for that remove, and its allocation joins the pass's
  emptied-allocation check only through another remove of the pass (the reservation-wide
  check that follows still sees it). A row found `ACTIVE` at the park is removed
  through the `membership_needs_remove` gate, unheld, and its allocation is checked, as
  before #1823; the failure branches record as on L1. A stale join of a port the save read an
  `ACTIVE` row of, on another allocation, is parked under `LANDED_JOIN_PENDING_REMOVAL` in
  place of `WIRING_STALE_BUILD_REASON` (#2203): a removal refused in this save is then
  driven later under the own-number rule, as for a join WIRE-L2-8 settles. A stale row with
  a nil or unknown allocation is released directly with no driver call, whatever its reason;
  when a retry that read an older fork has started the join since the reconcile read the row,
  whatever came of it, nothing is released and the event is applied again (issue #2231).
  When such a retry has joined the port of a stale row on another allocation than the one
  the reconcile read, nothing is removed and the event is applied again too, since the
  reconcile's removal names the allocation it read. The reconcile does not remove a VLAN number from a port where a live membership holds
  that number at its check (#2092, the teardown's own-number rule of WIRE-TEARDOWN-6):
  at the row's step, before the park, `park_stale_l2_build_unless_number_held` reads
  the row `FOR UPDATE` and, when it is `FAILED`, checks with `port_holds_number_live`
  for the number of the allocation the reconcile read the row on, whatever the row's
  reason. When an ACTIVE membership of any reservation on that (switch, port) sits on
  an ACTIVE allocation holding that number, the row is not removed and its park is
  declined: a row under no live claim (`claimed_until` null or expired), neither
  parked nor removed, is released with no driver call through
  `settle_removal_if_number_held`, which clears its claim, while it is still `FAILED` on
  that allocation, and is otherwise (moved onto another allocation since the read) left as
  it stands. A row under another pass's live claim is left as it stands, its claim included:
  a removal a retry drives, or a join another pass has started, for which the reconcile's
  event is applied again (WIRE-L2-9). It is applied again too, and nothing is parked or
  removed, while another pass is joining the port in the same number under another row
  (WIRE-L2-10). With no such holder the row is parked as above. A
  membership in another number, on a released allocation, not `ACTIVE`, or on another port
  does not count. A stale join whose port the reservation is also `ACTIVE` on, through
  another allocation, is settled in the same way (#2203), after that row's own removal
  (WIRE-L2-2); only an `ACTIVE` row on the join's own allocation keeps it from being stale.
  The check runs at the row's own step, after the reconcile's read and, on a switch the pass
  drives, after its login (on a switch whose driver cannot load, or whose login failed, it
  runs at the park that precedes the failure write), so a holder committed before that step
  counts; the check and the `remove_from_vlan` after it are two steps (section 13). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_reconcile_l2_memberships`, `_release_stale_join_without_number`, `_apply_l2_memberships`); `services/execution/app/services/l2_membership_service.py` (`park_stale_l2_build`, `park_stale_l2_build_unless_number_held`, `settle_removal_if_number_held`, `release_l2_membership`); `services/execution/app/services/wiring_claim.py` (`claim_is_live`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_reconcile_settles_stale_failed_join_through_remove`, `test_reconcile_still_rebuilds_failed_join_that_is_still_intended`, `test_reconcile_stale_nil_allocation_join_flips_released_with_no_driver_call`, `test_a_wiring_change_keeps_a_number_another_reservation_holds_on_the_port`); `services/execution/tests/test_a_refused_number_stops_only_its_own_joins.py` (`test_a_save_without_the_port_is_applied_again_when_a_tick_joins_it_meanwhile`, `test_a_save_without_the_port_removes_it_when_a_tick_moved_its_join_to_a_new_number`); `services/execution/tests/test_wiring_retry_l2.py` (`test_the_reconcile_never_removes_a_number_another_membership_holds_live_on_the_port`, `test_the_reconcile_leaves_a_started_join_to_its_holder`, `test_a_save_that_drops_the_port_waits_for_a_join_in_flight`, `test_a_holder_committed_after_the_reconcile_read_still_keeps_the_port`, `test_a_holder_committed_at_the_rows_own_step_still_keeps_the_port`, `test_a_stale_row_moved_after_the_reconcile_read_is_left_as_it_stands`, `test_a_row_settled_for_a_live_holder_has_its_expired_claim_cleared`, `test_the_settlement_releases_the_row_it_checked_not_the_keys_first`); `services/execution/tests/test_vlan_join_release_race_live_pg.py` (`test_the_reconcile_keeps_a_number_a_foreign_membership_holds_live_on_a_used_ledger`, `test_a_holder_committed_after_the_reconcile_read_keeps_the_port_on_postgres`, `test_a_save_that_drops_the_port_waits_for_a_join_in_flight_on_postgres`, `test_the_reconciles_check_waits_for_a_claim_being_written_on_postgres`); `services/execution/tests/test_wiring_pass_park_holds.py` (`test_a_row_a_pass_parked_is_held_through_its_own_removal`, `test_the_reconcile_parks_a_stale_row_only_at_its_own_step`, `test_a_declined_l2_park_does_not_bring_its_allocation_into_the_pass_check`, `test_a_stale_row_built_since_the_reconciles_read_is_removed_once`, `test_a_stale_row_on_a_switch_whose_driver_cannot_load_goes_to_the_retry_channels`, `test_a_stale_row_on_a_switch_whose_login_fails_goes_to_the_retry_channels`)
- **WIRE-STALE-3.** The L3 reconcile does the same for pins of switches no longer
  adjacent, removing the routes the pin records when it is parked. The pin is parked
  and held (for one row's claim budget, WIRE-CLAIM-13) right after its switch's reads and
  driver load, where a retry pass would claim it, before the failure write of an
  undrivable switch or the login; its deprovision skips the `route_needs_remove` gate
  (the pin is still intended `ACTIVE` until the park). A pin still FAILED but no longer
  intended `ACTIVE` at the park (another pass parked it first), gone, or `RELEASED` is
  declined and left to that pass or the retry channels. A pin found `ACTIVE` (a retry
  built it since the read) is answered as it is, after a commit that releases its row
  lock, unparked and unheld, and deprovisioned with the routes it records, as before
  #1823. On a switch whose driver cannot load, the parked pin's failure write records
  the load's reason and attempts, with no hold. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_reconcile_l3_adjacency`, `_apply_l3_adjacency`); `services/execution/app/services/route_service.py` (`park_stale_route_build`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_reconcile_settles_stale_failed_provision_through_remove`, `test_reconcile_still_rebuilds_failed_provision_that_is_still_intended`); `services/execution/tests/test_wiring_pass_park_holds.py` (`test_a_row_a_pass_parked_is_held_through_its_own_removal`, `test_the_reconcile_parks_a_stale_row_only_at_its_own_step`, `test_the_reconciles_l3_park_removes_the_routes_the_parked_pin_records`, `test_a_stale_row_built_since_the_reconciles_read_is_removed_once`, `test_a_stale_row_on_a_switch_whose_driver_cannot_load_goes_to_the_retry_channels`)
- **WIRE-STALE-4.** A settlement whose removal fails leaves the row FAILED intended
  `RELEASED` with no hold (the failure write clears it), which the retry channels
  retry from the next tick. A reconcile that ends after a park without recording the
  removal (it raised, the message nacked, or was cancelled) clears the hold it wrote,
  so the parked row is due at once; a stale row the pass never reached is left
  unparked, FAILED intended `ACTIVE`, for the redelivered reconcile or a retry's intent
  revalidation (section 13). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_one_port_action`, `handle_wiring_changed`); `services/execution/app/services/wiring_claim.py` (`park_holds_cleared_at_end`) \
  Pinned by: `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_stale_build_release_failure_parks_failed_intended_released_retryable`); `services/execution/tests/test_wiring_pass_park_holds.py` (`test_a_failed_reconcile_removal_clears_the_hold_for_the_next_tick`, `test_a_reconcile_that_raised_inside_the_removal_leaves_the_row_due_at_once`, `test_a_reconcile_hold_nobody_cleared_expires_after_one_row_budget`, `test_a_reconcile_that_raised_ahead_of_the_row_leaves_it_unparked`)
- **WIRE-STALE-5.** A FAILED pair the fork still asks for is built again by each new version
  of the fork, three driver attempts each time and also with the retry channel off, until
  its attempts reach `WIRING_RETRY_MAX_ATTEMPTS` (issue #2283). From then on the L1 pass
  leaves it, as the tick does (WIRE-RETRY-13), and a manual retry drives it: the fork asked
  for that pair already when it failed, so the version did not change it. A row with a pinned
  reason is built whatever its attempts, since a re-save is its recovery (WIRE-RETRY-4), and
  so is one intended `RELEASED`, a pair the fork asks for again. A line moved to other ports
  is another pair, with a row of its own. On a switch where the line keeps its two ports the
  pair is the same one, and stays at the cap. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_wiring_changed`) \
  Pinned by: `services/execution/tests/test_l1_pass_beside_other_rows.py` (`test_a_wanted_pair_past_the_retry_cap_waits_for_a_manual_retry`, `test_a_wanted_pair_the_cap_does_not_hold_is_connected`, `test_a_line_moved_off_a_pair_past_the_cap_is_driven`, `test_commits_over_a_failing_pair_stop_at_the_cap`)

**Out of scope.** None.

### 8.12 Teardown when a reservation ends

**What it does.** When a reservation is cancelled, completes, or fails, execution first
blocks any further building for it, then removes every cross-connect, VLAN membership,
and route set it recorded as installed.

**Surfaces.** `handle_reservation_event` and `_teardown_from_ledgers` in
`services/execution/app/services/nats_consumer.py`. The freeze transition is
WIRE-FREEZE-1.

**Rules.**

- **WIRE-TEARDOWN-1.** The freeze is committed before the first teardown driver call; a
  failed freeze raises, the message is nacked, and nothing is torn down. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_reservation_event`) \
  Pinned by: `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_freeze_lands_before_teardown_releases`, `test_frozen_is_durable_before_first_teardown_driver_call`, `test_freeze_failure_raises_and_blocks_teardown`)
- **WIRE-TEARDOWN-2.** Teardown removes exactly this reservation's ACTIVE rows, and the
  FAILED intended-`ACTIVE` rows of WIRE-TEARDOWN-6, read on every layer after the freeze,
  the FAILED rows first and then the ACTIVE ones (as WIRE-ORDER-5): L1 pairs first, then L2 memberships
  (freeing and undefining their emptied allocations, then the reservation-wide
  allocation check of WIRE-VLAN-4, which runs even when no L2 row is left), then L3
  pins with their stored routes. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_from_ledgers`) \
  Pinned by: `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_terminal_event_releases_all_three_ledgers`, `test_partial_ledger_only_l2_tears_down_cleanly`, `test_partial_ledger_only_l3_pin_tears_down_cleanly`, `test_teardown_scoped_to_the_reservation`); `tests/integration/test_ledger_teardown.py` (`test_cancel_releases_all_three_ledgers`); `services/execution/tests/test_wiring_record_under_state.py` (`test_a_row_recorded_active_between_the_two_reads_of_the_teardown_is_removed`)
- **WIRE-TEARDOWN-3.** Teardown ignores the frozen flag, and empty ledgers make no driver
  call. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_from_ledgers`) \
  Pinned by: `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_teardown_not_blocked_by_preexisting_frozen`, `test_empty_ledgers_noop_without_driver_calls`)
- **WIRE-TEARDOWN-4.** A teardown driver failure lands FAILED intended `RELEASED` (an L3
  pin keeps its routes) and the release-direction retry channels finish it after the
  reservation ended. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_from_ledgers`) \
  Pinned by: `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_l1_teardown_driver_failure_lands_failed_intended_released`, `test_failed_teardown_row_converges_on_manual_retry`); `tests/integration/test_ledger_teardown.py` (`test_cancel_teardown_failure_converges_on_terminal_retry`); `tests/integration/test_wiring_changed_reconcile.py` (`test_cancelled_disconnect_failure_direction_aware_retry`)
- **WIRE-TEARDOWN-5.** An upstream failure during teardown nacks the message, rows not
  yet released stay ACTIVE (a FAILED build row already parked stays a pending release
  for the retry channels, WIRE-TEARDOWN-6), and the redelivery releases only what is
  left. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_from_ledgers`) \
  Pinned by: `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_teardown_upstream_error_naks_and_keeps_rows_active`, `test_redelivered_terminal_event_is_idempotent`); `tests/integration/test_failed_teardown.py` (`test_l3_failed_event_removes_pinned_routes_and_redelivery_is_idempotent`, `test_l1_failed_event_disconnects_applied_pairs_and_failed_builds`)
- **WIRE-TEARDOWN-6.** Teardown also removes what a FAILED intended-`ACTIVE` row may have
  left, on every layer, and on L2 the port of a row that owes the removal of a lost
  join's add (`JOIN_UNDO_PENDING_REMOVAL`, WIRE-VLAN-4), removed from its released
  allocation's number with the ACTIVE rows (the frozen reservation's success then
  releases it), and since #2176 the port of a row that owes the removal of a landed join
  (`LANDED_JOIN_PENDING_REMOVAL`, WIRE-L2-8, alone or after a pinned reason,
  WIRE-LEDGER-16), a pending join until a pass settled or parked
  it, unless that number is held live on the port (the own-number check below, #2081): a
  build that did not confirm may still have landed (a driver
  call that timed out, WIRE-CLAIM-9), and an L3 pin records the routes a failed
  provision or delta may have installed (WIRE-L3-10, WIRE-LEDGER-15). Before any driver
  call of its layer it parks each such row `FAILED` intended `RELEASED`, attempts 0
  (`park_stale_l1_build` under `TEARDOWN_PENDING_DISCONNECT`, `park_stale_l2_build`
  under `TEARDOWN_PENDING_VLAN_REMOVAL`, `park_stale_route_build` under
  `TEARDOWN_PENDING_REMOVAL`), then removes it with the ACTIVE rows: a disconnect, a
  `remove_from_vlan` against the row's own allocation (which then joins the emptied
  allocation check, WIRE-VLAN-4), or a deprovision of the stored routes. Each removal is
  started under its own claim when its turn comes (WIRE-STEP-1), and a parked row is the shape the retry channels drive on a frozen
  reservation, so since #1814 the park also leaves the row held. The parks run before
  the layer's first driver call (so a pass that dies before it reaches a row still
  leaves that row in the shape the retry channels finish on a frozen reservation), and
  the layer is then driven switch by switch, so a row may be reached only after every
  other switch of its layer. The hold is kept one switch at a time (#1823): the park
  writes the park's time plus one switch's walk of the layer's largest switch
  (`switch_walk_budget`, WIRE-CLAIM-3: that switch's login, removals, and logout at
  their worst case plus two switches' reads and driver load, counted from every row
  the layer may remove there, an L2 switch's owed rows included), and the shared apply,
  handed the pass's `ParkHolds`, renews at the start of every switch (on L3, every
  deprovision) the holds of the rows on that switch and every switch not started yet
  to the renewal's time plus that switch's walk (`ParkHolds.renew`), by a
  compare-and-swap on the stamp the pass last wrote. On L3 the park and each renewal write one
  row's claim budget instead, and the pins not reached yet are renewed between the calls of a
  switch too, when less than `l3_call_margin` is left (WIRE-CLAIM-13). A renewal that matches nothing
  means the row is no longer this pass's (its hold lapsed and another pass claimed or
  parked it, or a writer changed its stamp): the stamp is left as it is, and the apply
  drives and writes nothing for that row (`ParkHolds.is_lost`; on L2 it does not bring
  its allocation into the emptied-allocation check). While the hold lasts the retry
  tick's due select and every claim skip the row, and the manual retry reports it
  `in_progress`. The removal's
  release, or its key-based failure write, clears the stamp (WIRE-CLAIM-2), so a failed
  removal is due for the next tick. Each park records the row and its exact stamp in the
  pass's `ParkHolds`, and when the pass ends for any reason (it returned, raised an
  Exception such as an upstream failure that nacks the message, or was cancelled)
  `ParkHolds.clear` sets each recorded row's `claimed_until` back to null where it
  is still that stamp. So a row the pass parked and did not reach, or whose release
  matched nothing because another writer re-pointed it, is due for the next tick at
  once, and a stamp a later claim wrote is left as it is. A clear that fails is logged
  (`park_hold_clear_failed`, class name only) and raises nothing. Only a process
  that dies mid-pass (or a coroutine closed with GeneratorExit, KeyboardInterrupt, or
  SystemExit, which run no clear) leaves a hold, and the tick drives the row once it
  expires: at most one switch's walk after the start of the switch the pass died on,
  or after the park when it died before its layer's first switch (at the defaults 13
  minutes for a switch of one row, 88 for a switch of 50 rows), and on L3 at most one row's claim
  budget after the last renewal (5 minutes, whatever the number of routes), with the manual retry reporting the row `in_progress`
  meanwhile. On L2 a FAILED row another writer
  moved into the release direction between
  the teardown's read and its park, and a row that owes a lost or a landed join's removal,
  keeps its direction, attempts, and reason (but for a row under
  `LANDED_JOIN_PENDING_REMOVAL`, whose attempts start again at 0 as a pending join's do, so
  one the retry left at the cap is driven here and, if that fails, by the ticks after it),
  is held the same way (inside `write_guard` with an
  empty claim ledger, so a row a retry pass holds is left to that pass), and is removed
  with the others. On L3 the park reads the pin under its row lock: a pin no longer
  intended `ACTIVE` by then (another teardown of the reservation, on another replica,
  parked it first and holds it, or another writer moved it into the release direction)
  is left as it is and this teardown does not deprovision it; a pin still intended
  `ACTIVE` under a live claim is one a retry pass holds for a build (a hold of the
  teardown or the reconcile is only ever on a pin parked intended `RELEASED`), and is parked with that claim
  cleared and no hold, as before #1814 (section 13). A removal of
  something that was never built is the idempotent no-op the stale settlement already
  relies on (WIRE-STALE-1 to WIRE-STALE-3). With no driver call it releases an L2 row
  whose allocation is the nil placeholder or no longer exists, whatever its reason (no
  VLAN number to remove, and no join ever ran, as WIRE-STALE-2), and an L3 pin that
  stores no routes. On L1 and L2 it leaves three kinds of row as they are. (a) A
  pinned-reason row (WIRE-STALE-1): an unresolvable hop keyed on raw hop endpoints, or
  a switch whose driver package cannot load (#1199); neither can be driven. (b) A row
  whose key also has an ACTIVE row of the reservation (L1: switch and pair, where the
  skip only stops the FAILED twin from being parked, and such a twin, which only a
  concurrent-insert race creates, is left as it is while the ACTIVE row's own
  `release_l1_connection` releases the ACTIVE row, the first in the WIRE-L1-8 order;
  L2: switch, port, and allocation, whose ACTIVE row's removal drives the same VLAN). An L2 row on another
  allocation of an ACTIVE port is parked and removed, and one that is nil or dangling is
  settled at the start of the teardown, beside the ACTIVE row too (since #2176, WIRE-RETRY-33). (c) A row another
  pass holds a live claim on (`claimed_until` in the future): the park runs inside `write_guard` with an empty claim ledger, which locks the
  row only while it is unclaimed, so a claim taken after the teardown's read is
  respected too. That pass has started the build, and the switch may have made it by now, so the
  teardown turns the row, on every layer, into an owed removal under the holder's claim
  (`owe_a_started_step`, WIRE-STEP-2). The holder records its outcome, a success and a
  retryable failure alike, as a pending release (WIRE-LEDGER-4, WIRE-LEDGER-17), and the retry
  drives the removal once the claim has ended, a holder that died included. The row does not itself bring its allocation
  into the emptied-allocation check, and it keeps that allocation while it is not `RELEASED`
  (WIRE-VLAN-4); the reservation's other memberless allocations are released by the
  teardown's own check. An expired claim is no claim. A
  failed removal stays release-direction, which the retry channels drive while frozen
  (WIRE-TEARDOWN-4); a redelivered teardown reads a parked row as release-direction work and
  leaves it to them, so it makes no driver call for it. Every other L2 release-direction row
  (a failed leave, a frozen join) is left to them the same way; since #2132 such a row may
  sit beside an ACTIVE row of its port on another allocation, which the teardown removes,
  and the tick then removes the release row's own number, or settles the row with no driver
  call by WIRE-LEDGER-16. L1 and L2 rows are covered since #1501; before, they stayed FAILED
  intended `ACTIVE`, which no pass drives on a frozen reservation. The teardown does not
  remove a VLAN number from a port where a live membership holds that number at its check
  (#2081): before its park, inside the same `write_guard`, each L2 row the teardown would
  park and remove (one that owes a lost join's removal, and a FAILED intended-`ACTIVE` row
  with a resolvable allocation, such as a lost join whose undo a live holder skipped) is
  checked with `port_holds_number_live`, the check the lost join's undo and the retry's
  supersession of a landed add's removal make, for the number of the allocation the teardown
  read the row on. When an ACTIVE membership of any reservation on that (switch, port) sits
  on an ACTIVE allocation holding that number, the row is neither parked nor removed:
  `settle_removal_if_number_held` releases it with no driver call through
  `release_l2_membership`, matching its id, which clears its claim, while it is still
  `FAILED` on that allocation, and otherwise (moved onto another allocation since the read)
  leaves it as it stands for the retry channels. A membership of the reservation itself
  counts too; its own ACTIVE row on the port is removed in the same pass, so the number
  leaves the port all the same. A membership in another number, on a released allocation,
  not `ACTIVE`, or on another port does not count, and an owed row whose allocation has no
  resolvable number is parked and driven as before. The check runs in the transaction that
  holds the row's lock, after the teardown's read, so a holder committed between the two
  counts; the check and the `remove_from_vlan` after it are two steps (section 13). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_from_ledgers`); `services/execution/app/services/l1_assignment_service.py` (`park_stale_l1_build`, `TEARDOWN_PENDING_DISCONNECT`); `services/execution/app/services/l2_membership_service.py` (`park_stale_l2_build`, `release_l2_membership`, `TEARDOWN_PENDING_VLAN_REMOVAL`); `services/execution/app/services/route_service.py` (`park_stale_route_build`, `TEARDOWN_PENDING_REMOVAL`); `services/execution/app/services/wiring_claim.py` (`write_guard`, `park_hold_stamp`, `ParkHolds`, `park_holds_cleared_at_end`, `switch_walk_budget`); `services/execution/app/services/nats_consumer.py` (`_apply_wiring_pairs`, `_apply_l2_memberships`, `_apply_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_teardown_removes_every_route_a_failed_delta_may_have_left`, `test_teardown_removal_failure_parks_release_direction_and_tick_finishes_it`, `test_teardown_parks_failed_build_with_the_teardown_reason_before_driving`, `test_teardown_releases_a_failed_build_with_no_routes_without_a_driver_call`); `services/execution/tests/test_frozen_wiring_settles.py` (`test_teardown_releases_a_failed_build_row`, `test_teardown_park_before_the_driver_call_is_durable`, `test_a_failed_teardown_removal_counts_only_its_own_attempts`, `test_teardown_park_survives_an_undrivable_switch`, `test_a_failed_teardown_removal_is_finished_by_the_tick`, `test_a_redelivered_teardown_is_a_no_op`, `test_teardown_leaves_a_pinned_reason_build_row_alone`, `test_teardown_releases_an_unresolvable_allocation_join_without_a_driver_call`, `test_teardown_removes_a_failed_and_an_active_l1_row_in_one_login`, `test_after_the_teardown_and_a_tick_every_row_is_released`, `test_a_held_build_whose_failure_lands_late_is_a_pending_release`, `test_a_held_build_whose_success_lands_late_is_a_pending_release`, `test_a_build_whose_claim_expired_is_parked_and_removed`, `test_a_failed_build_twinned_by_an_active_row_of_its_key_is_left_alone`, `test_an_l2_failed_build_on_another_allocation_of_an_active_port_is_removed`, `test_while_the_teardown_drives_a_parked_row_no_retry_can_take_it`, `test_a_teardown_that_raised_after_its_park_leaves_the_row_due_at_once`, `test_a_hold_nobody_cleared_expires_by_time`, `test_a_cancelled_teardown_keeps_the_claim_of_the_call_it_was_in`, `test_the_teardowns_clear_leaves_a_stamp_it_did_not_write`, `test_a_row_moved_during_its_removal_is_due_once_the_claim_has_ended`, `test_a_failed_teardown_removal_clears_the_hold_for_the_next_tick`, `test_only_a_holding_park_keeps_the_row_held`, `test_an_l3_park_leaves_a_pin_another_pass_is_building`, `test_an_l3_teardown_park_leaves_a_pin_already_intended_released`, `test_a_teardown_that_read_a_pin_another_teardown_then_parked_drives_nothing`, `test_the_teardown_leaves_an_owed_l2_row_a_retry_pass_holds`, `test_an_l2_park_of_a_row_already_in_the_release_direction`); `services/execution/tests/test_wiring_pass_park_holds.py` (`test_a_row_a_pass_parked_is_held_through_its_own_removal`, `test_the_teardowns_hold_outlasts_one_row_budget_of_removals_ahead`, `test_a_pass_whose_read_another_pass_then_parked_drives_nothing_for_it`, `test_the_teardowns_park_holds_one_walk_of_the_layers_largest_switch`, `test_a_teardown_that_dies_on_a_switch_leaves_the_rows_ahead_held_one_switch_walk`, `test_a_teardown_slower_than_a_row_budget_per_switch_still_holds_the_last_row`, `test_a_slow_switch_is_reached_before_its_pin_s_hold_ends`, `test_a_teardowns_renewal_leaves_a_stamp_another_pass_wrote`, `test_a_teardowns_lost_l2_row_does_not_bring_its_allocation_into_the_pass_check`, `test_a_renewal_compares_the_stamp_this_pass_wrote`, `test_a_renewal_whose_session_close_is_cancelled_still_lets_the_clear_free_the_row`); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_a_retry_inside_the_teardowns_removal_of_a_row_it_parked_drives_nothing`, `test_a_claim_landing_inside_the_l3_teardown_park_waits_and_then_loses`, `test_a_tick_between_two_switches_of_a_teardown_drives_nothing`, `test_a_teardown_killed_mid_switch_leaves_its_rows_to_the_tick_after_one_switch_walk`); `services/execution/tests/test_wiring_retry_l2.py` (`test_the_teardown_removes_a_port_that_owes_a_removal`, `test_the_teardown_never_removes_a_number_another_membership_holds_live_on_the_port`, `test_an_owed_row_with_no_resolvable_number_is_removed_as_before`, `test_a_teardown_removal_that_fails_stays_due_and_a_held_one_is_never_driven`, `test_a_holder_committed_after_the_teardown_read_still_keeps_the_port`, `test_an_owed_row_moved_after_the_teardown_read_is_left_as_it_stands`, `test_a_terminal_event_keeps_a_number_another_reservation_holds_on_the_port`, `test_the_teardown_leaves_a_row_a_retry_pass_holds_even_when_its_number_is_held`, `test_a_row_settled_for_a_live_holder_has_its_expired_claim_cleared`, `test_the_settlement_releases_the_row_it_checked_not_the_keys_first`); `services/execution/tests/test_vlan_join_release_race_live_pg.py` (`test_the_teardown_keeps_a_number_a_foreign_membership_holds_live_on_a_used_ledger`, `test_a_holder_committed_after_the_teardown_read_keeps_the_port_on_postgres`); `services/execution/tests/test_nats_consumer_ledger_teardown.py` (`test_l1_teardown_of_an_active_row_with_a_failed_twin_releases_it_and_goes_on`, `test_a_teardown_over_a_key_with_two_live_rows_reaches_every_layer`); `tests/integration/test_l3_intent_execution.py` (`test_cancel_after_a_failed_route_change_removes_every_route_ever_configured`); `tests/integration/test_ledger_teardown.py` (`test_cancel_while_every_build_is_failed_releases_every_row`); `tests/integration/test_failed_teardown.py` (`test_l1_failed_event_disconnects_applied_pairs_and_failed_builds`); `services/execution/tests/test_l2_owed_removal_keeps_its_row.py` (`test_the_teardown_removes_the_join_and_the_tick_then_finishes_the_owed_removal`); `services/execution/tests/test_l2_steps_act_on_every_row_of_a_port.py` (`test_the_teardown_releases_a_join_with_no_number_beside_an_active_row`)

**Out of scope.** Dynamic-instance teardown, which runs after this (`dynamic-resources.md`);
the fork archive (`reservations.md`, RES-FORK-11).

### 8.13 Retrying failed wiring

**What it does.** A row that failed is retried automatically every minute until it
succeeds or reaches its attempt limit, and the owner can retry all failed rows of a
reservation at once from the Wiring tab. Each row is retried in the direction it was
going; a build whose intent has gone is never retried.

**Surfaces.** `reattempt_reservation`, `run_wiring_retry_tick`, and
`run_wiring_retry_loop` in `services/execution/app/services/wiring_retry_service.py`;
the tick's selection predicate `tick_would_drive` in
`services/execution/app/services/wiring_due.py`; the tick's frozen-wiring warning
`find_frozen_unsettled` in `services/execution/app/services/frozen_wiring.py`;
internal route `POST /internal/reservations/{reservation_id}/wiring/retry`; the user
interface in section 8.15.

**Rules.**

- **WIRE-RETRY-1.** A manual retry reads every FAILED row of the reservation in all three
  ledgers, and every VLAN the reservation is still owed on a switch (WIRE-VLAN-15), and ignores
  the attempts cap. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`reattempt_reservation`) \
  Pinned by: `services/execution/tests/test_wiring_retry_service.py` (`test_retry_flips_failed_build_to_active_on_success`, `test_retry_failed_reattempt_accumulates_attempts_and_updates_error`)
- **WIRE-RETRY-2.** On a frozen reservation with no release-direction FAILED row in any
  ledger, a manual retry raises `WiringReservationFrozen`, answered 409. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`reattempt_reservation`, `WiringReservationFrozen`); `services/execution/app/routers/executions.py` (`internal_wiring_retry`) \
  Pinned by: `services/execution/tests/test_wiring_retry_service.py` (`test_retry_frozen_reservation_refuses`, `test_retry_frozen_reservation_only_build_rows_still_raises`); `services/execution/tests/test_router_wiring_endpoints.py` (`test_wiring_retry_frozen_maps_to_409`); `services/execution/tests/test_wiring_retry_l2.py` (`test_frozen_pure_build_l2_raises`); `services/execution/tests/test_wiring_retry_l3.py` (`test_frozen_pure_build_l3_raises`)
- **WIRE-RETRY-3.** On a frozen reservation that has a release-direction FAILED row, each
  build-direction row is reported `frozen` with no driver call and the release rows are
  retried. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`reattempt_reservation`) \
  Pinned by: `services/execution/tests/test_wiring_retry_service.py` (`test_retry_frozen_reservation_processes_releases_reports_builds_frozen`); `services/execution/tests/test_wiring_retry_l2.py` (`test_frozen_processes_release_reports_build_frozen`); `services/execution/tests/test_wiring_retry_l3.py` (`test_frozen_processes_release_reports_build_frozen`)
- **WIRE-RETRY-4.** A row whose `last_error` starts with `WIRING_UNRESOLVABLE_REASON` or
  `WIRING_NOT_SIMPLE_CHAIN_REASON` is reported `not_retryable` with no driver call; a row
  with no error is retryable. Some pinned release rows of an ended reservation are driven
  by the admin re-drive instead (WIRE-RETRY-21), and any `FAILED` row of one can be
  settled by hand (WIRE-RETRY-27). \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`is_retryable_failure`, `reattempt_reservation`) \
  Pinned by: `services/execution/tests/test_wiring_retry_service.py` (`test_is_retryable_classifies_driver_failures_retryable`, `test_is_retryable_classifies_pinned_reasons_not_retryable`, `test_retry_non_retryable_pinned_reason_makes_no_driver_call`); `services/execution/tests/test_wiring_retry_l2.py` (`test_retry_non_retryable_pinned_reason_makes_no_driver_call`)
- **WIRE-RETRY-5.** Each retryable row is retried in its own direction through the same
  apply functions as the reconcile, and its outcome is read back by row id: `superseded`
  (WIRE-LEDGER-16), `reconnected` (now ACTIVE), `released` (now RELEASED), `in_progress`
  (another channel held it), else `still_failed`; a row deleted before the read-back is
  left out. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`_reattempt_rows`, `_reattempt_l2_rows`, `_reattempt_l3_rows`) \
  Pinned by: `services/execution/tests/test_wiring_retry_service.py` (`test_retry_mixed_directions_in_one_reservation`, `test_retry_release_direction_row_drives_disconnect_and_ends_released`, `test_retry_release_direction_repeat_failure_stays_failed_released`, `test_reattempt_rows_skips_id_deleted_before_refresh`); `services/execution/tests/test_wiring_retry_l2.py` (`test_build_direction_retry_drives_add_and_ends_active`, `test_release_direction_retry_drives_remove_and_frees_last_allocation`); `services/execution/tests/test_wiring_retry_l3.py` (`test_build_direction_retry_reconfigures_pinned_set_and_ends_active`, `test_release_direction_retry_removes_pinned_set_and_ends_released`)
- **WIRE-RETRY-6.** Before a build-direction row is driven, the fork's current intended
  set is read once per reservation and the row's key derived the reconcile's way; a row
  whose key is gone is parked stale (WIRE-LEDGER-13) and not driven, and an L2 row with a
  nil or unknown allocation is instead released directly. A row is settled either way only
  while no write was made on it since the pass read it (WIRE-CLAIM-12): a save that has written
  it since read a newer fork, and the row is then the only record that the link is wanted. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`_reattempt_rows`, `_reattempt_l2_rows`, `_settle_unwanted_join`, `_reattempt_l3_rows`); `services/execution/app/services/wiring_claim.py` (`settle_guard`) \
  Pinned by: `services/execution/tests/test_wiring_retry_service.py` (`test_retry_build_intent_gone_parks_and_makes_no_build_call`, `test_retry_mixed_intent_builds_present_pair_and_parks_absent_pair`, `test_parked_stale_build_settles_through_release_on_a_later_pass`); `services/execution/tests/test_wiring_retry_l2.py` (`test_l2_build_intent_gone_parks_and_makes_no_driver_call`, `test_l2_nil_allocation_stale_build_flips_released_and_mints_no_allocation`); `services/execution/tests/test_a_refused_number_stops_only_its_own_joins.py` (`test_a_tick_that_read_an_older_fork_leaves_the_refused_port_a_join`, `test_a_tick_that_read_an_older_fork_leaves_a_newer_save_s_failed_join`, `test_a_tick_leaves_an_unwanted_join_another_pass_holds`); `services/execution/tests/test_wiring_retry_l3.py` (`test_l3_build_intent_gone_parks_and_makes_no_driver_call`)
- **WIRE-RETRY-7.** When that read fails, no build-direction row of that reservation is
  driven or changed in that pass and each reads back `still_failed`; release rows still
  run, and other reservations are unaffected. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`_reattempt_rows`, `_reattempt_l2_rows`, `_reattempt_l3_rows`) \
  Pinned by: `services/execution/tests/test_wiring_retry_service.py` (`test_tick_fetch_failure_drives_nothing_for_that_reservation_only`); `services/execution/tests/test_wiring_retry_l2.py` (`test_l2_fetch_failure_blocks_builds_but_releases_still_run`); `services/execution/tests/test_wiring_retry_l3.py` (`test_l3_fetch_failure_leaves_build_row_untouched`)
- **WIRE-RETRY-8.** An L2 build row with a nil or unknown allocation, or (#1413) with an
  allocation that is not `ACTIVE` when the pass reads the rows' allocations, or with one that
  does not reach the row's switch (WIRE-RETRY-32), is
  re-allocated before it is driven, so `add_to_vlan` never names the number of an
  allocation the pass read as not `ACTIVE`. When its component is assigned no number, the
  refusal is that row's alone (#2190), recorded by the function that records a save's
  (WIRE-VLAN-3): the row is not driven, and it records by row id
  one failure with one more attempt, its allocation and direction kept (a row on an `ACTIVE`
  allocation is parked there as an owed removal, and a new row that names none records the
  failure), and a fixed
  reason, `no free VLAN number in the switch's cabling component` (WIRE-VLAN-3) or `VLAN
  allocation lost to concurrent writers` (WIRE-VLAN-2, the insert refused five times).
  Both reasons are retryable, because a number may be freed later: the tick tries the row
  again below the attempts cap (`WIRING_RETRY_MAX_ATTEMPTS`). At the cap no tick drives it,
  also when a number is freed later (WIRE-RETRY-13); a manual retry, or a save that keeps
  the port, does. The end of the reservation settles it as any pending join
  (WIRE-TEARDOWN-6). Everything else of the pass goes on,
  in the tick and in the manual retry alike: the same reservation's removals and its joins
  in other components, every other reservation's rows, and the release of the allocations
  the pass emptied, those of superseded rows included (WIRE-RETRY-10). The row reads
  back by its state like any other, `still_failed` unless another pass holds it or has
  settled it since, and the manual retry answers 200. Each pass logs one warning per row
  it was assigned no number for, with the action `wiring_retry_allocation_refused`,
  `reservation_id`, and `switch_id`, whether or not it then records the refusal on the
  row. Nothing is recorded on an ended reservation, whose teardown settles the row. The refusal is written only on the row the pass read: under the row's lock (`write_guard`,
  WIRE-CLAIM-8) its attempts, reason, and allocation must still be those the pass loaded,
  so of two passes refused at once one records it, and a save's or another pass's newer
  outcome stays. The pass resolves allocations before it drives any removal, so a number
  it frees is assigned by a later pass. The read is made in a session
  that closes before the driver call; the start of the join reads the allocation again under
  its lock (WIRE-L2-9), so one released in between is not driven, its failure is recorded
  with one more attempt, and a later pass re-allocates the row. A row that owes a lost
  join's removal is a release-direction row (WIRE-VLAN-4): the retry drives the removal and
  never re-allocates it while the removal is owed; once the removal succeeded the row is a
  pending join, which a later pass re-allocates. A build row whose intent is gone and whose
  allocation is `RELEASED` still has that allocation's number, so it is parked for the
  release channel like any row with an allocation; only a nil or unknown allocation is
  released directly with no driver call. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`_reattempt_l2_rows`, `_number_joins`); `services/execution/app/services/l2_join_numbers.py` (`record_refused_join`) \
  Pinned by: `services/execution/tests/test_wiring_retry_l2.py` (`test_nil_allocation_build_retry_reresolves_and_joins_real_vlan`, `test_a_failed_join_on_a_released_allocation_is_re_resolved_before_its_drive`, `test_a_stale_failed_join_on_a_released_allocation_is_removed_from_its_number`, `test_a_retry_join_that_loses_its_allocation_writes_only_the_row_it_loaded`, `test_a_lost_retry_join_is_undone_and_its_failed_undo_stays_owed`, `test_an_owed_removal_converges_remove_then_re_allocate_then_add`); `services/execution/tests/test_refused_join_leaves_the_batch_going.py` (`test_a_tick_records_the_refusal_and_drives_the_rest_of_the_batch`, `test_the_same_reservation_s_join_in_another_component_goes_on`, `test_one_refusal_is_recorded_on_the_rows_of_both_switches_of_the_component`, `test_every_refused_join_of_a_batch_is_recorded_once`, `test_two_pending_joins_of_one_port_each_record_their_own_refusal`, `test_an_allocation_lost_to_concurrent_writers_is_contained_the_same_way`, `test_the_refusal_is_logged_with_its_reservation_and_switch`, `test_a_manual_retry_reports_the_refused_join_and_drives_the_removals`, `test_a_manual_retry_releases_a_superseded_row_s_allocation_past_a_refusal`, `test_the_manual_retry_route_answers_200_with_the_refused_row_still_failed`, `test_the_tick_stops_at_the_attempts_cap_and_a_manual_retry_goes_on`, `test_the_end_of_the_reservation_settles_a_refused_join`, `test_a_refused_row_another_pass_holds_is_left_to_it`, `test_a_save_that_wrote_the_row_after_the_refusal_is_not_overwritten`); `services/execution/tests/test_refused_join_leaves_the_batch_going_live_pg.py` (`test_two_passes_at_once_record_the_refusal_once_and_drive_nothing_twice`, `test_a_failure_committed_while_the_record_waits_on_the_row_lock_stays`); `services/execution/tests/test_vlan_join_release_race_live_pg.py` (`test_the_retry_of_a_failed_join_on_a_released_allocation_drives_a_fresh_one`, `test_a_retry_join_whose_start_waits_on_a_release_that_wins_is_not_driven`)
- **WIRE-RETRY-9.** An L3 build row is driven with the fork's current routing intent for
  the switch when there is any, after the drive gate; a gate refusal re-records the row
  by row id with one more attempt and the reason, with no driver call; a gate transport
  failure skips only that row. With no intent the row's stored routes are driven; a row
  that stores none is driven with the switch's configured routes, or released with no
  driver call when those are empty too (WIRE-L3-4). A failed read of the configuration
  (a 5xx, a transport error, or since #1216 a 401 or 403) skips only that row, every
  column unchanged, and it reads back `still_failed` in the tick and in a manual retry;
  before #1216 a 401 or 403 read as no configured routes and released the row, a manual
  retry reporting `released`. The
  stored routes the driven set drops are removed first (WIRE-L3-19), and a success
  replaces the stored routes with those driven (WIRE-LEDGER-2). \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`_reattempt_l3_rows`); `services/execution/app/services/nats_consumer.py` (`_apply_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_retry_after_failed_delta_removes_the_routes_its_intent_drops`, `test_refused_intent_then_removed_retry_drives_the_configured_routes`, `test_refused_intent_then_fixed_retry_drives_the_intent`, `test_failed_intent_provision_then_intent_removed_retry_keeps_that_set`, `test_refused_intent_removed_with_no_configured_routes_retry_releases_the_row`, `test_retry_tick_config_read_token_refusal_skips_the_row_then_drives_it`, `test_manual_retry_config_read_token_refusal_reports_still_failed`); `services/execution/tests/test_wiring_retry_l3.py` (`test_l3_build_retry_with_current_intent_drives_intent_not_stale_pin`, `test_l3_build_retry_without_intent_drives_row_routes_verbatim`, `test_l3_build_retry_with_intent_gate_failure_makes_no_driver_call`, `test_l3_build_retry_gate_transient_failure_isolated_per_row`, `test_l3_build_retry_trunk_skipped_switch_still_retried_when_intent_present`)
- **WIRE-RETRY-10.** An L2 release settled as superseded also frees its allocation when
  no ACTIVE membership remains, undefining the VLAN where it was defined. On a frozen
  reservation the L2 retry, tick and manual alike, also runs the reservation-wide
  allocation check of WIRE-VLAN-4 after that reservation's apply, also when the apply raised
  an `Exception` or its joins could not be numbered (WIRE-VLAN-7), and only then records that error as the reservation's skip (WIRE-RETRY-13,
  WIRE-RETRY-26) or raises it (WIRE-RETRY-12); on a reservation that is not frozen it does
  not run that check (#1497). The superseded rows' allocations are released also when an
  apply raised (WIRE-RETRY-26). \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`_reattempt_l2_rows`, `_apply_l2_reservation`, `_release_orphans_if_ended`, `_release_superseded_allocations`) \
  Pinned by: `services/execution/tests/test_wiring_retry_l2.py` (`test_release_superseded_settles_without_driver_call`, `test_a_removal_beside_a_holder_in_another_number_is_driven_and_undefines_the_vlan`); `services/execution/tests/test_reservation_wide_allocation_check.py` (`test_a_retry_pass_that_raised_between_switches_on_a_frozen_reservation_leaks_nothing`, `test_a_retry_pass_on_a_live_reservation_does_not_run_the_check`, `test_a_join_ending_after_the_teardown_releases_only_what_it_holds`)
- **WIRE-RETRY-11.** A manual retry reports a row another channel holds as `in_progress`
  before any driver work, and classifies `not_retryable` and `frozen` before consulting
  claims. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`reattempt_reservation`); `services/execution/app/services/wiring_claim.py` (`claimable_row_ids`) \
  Pinned by: `services/execution/tests/test_wiring_claim.py` (`test_manual_retry_reports_in_progress_for_a_row_the_tick_holds`, `test_manual_retry_reports_in_progress_at_all_three_layers`, `test_manual_retry_still_reports_not_retryable_over_in_progress`)
- **WIRE-RETRY-12.** A `TransientUpstreamError` raised while a manual retry applies rows
  answers 503, also when the release of superseded L2 rows' allocations then raises
  another exception (WIRE-RETRY-26, which also covers any other exception of an L2 apply). \
  Enforced in: `services/execution/app/routers/executions.py` (`internal_wiring_retry`) \
  Pinned by: `services/execution/tests/test_router_wiring_endpoints.py` (`test_wiring_retry_upstream_maps_to_503`, `test_wiring_retry_relays_outcomes`); `services/execution/tests/test_wiring_retry_upstream_isolation.py` (`test_manual_retry_still_propagates_the_upstream_error`, `test_manual_retry_still_propagates_the_superseded_release_failure`)
- **WIRE-RETRY-13.** Each tick selects, per ledger, up to `WIRING_RETRY_BATCH_SIZE` (at
  least 1) unclaimed FAILED rows with attempts below `WIRING_RETRY_MAX_ATTEMPTS`, on L2
  also those at it whose reason is still that of a started join (WIRE-L2-9), that neither
  skip rule of WIRE-RETRY-14 sets aside, oldest first, skipping rows locked by another
  transaction. The select locks rows of its own ledger only, none in
  `reservation_wiring_state`. A selected row is not always driven: any upstream read that
  fails during a layer's retry (the intent: cabling's fork read or an inventory read in
  the derivation; the switch or its template from inventory; for L2 the fabric lookup),
  in either direction, raises `TransientUpstreamError` and leaves the rows it covers
  unchanged with no attempt counted. A build-direction row whose intent cannot be read
  is passed over on its own. A failed switch, template, or fabric read inside one
  reservation's layer apply is caught for that reservation alone (issue #1204): the
  tick leaves only that reservation's rows of that layer unchanged (no attempt counted,
  no claim stamp left), applies every other reservation in the batch as if that one were
  absent, whichever is applied first, counts the rows left unchanged in
  `skipped_upstream` (they also read back `still_failed` and count in `rows_retried`),
  and logs one warning per such reservation with the fixed action
  `wiring_retry_reservation_upstream_failed`, carrying `reservation_id`, `layer`,
  `error_class` (the exception's class name, never upstream text), and
  `rows_unchanged`. An L2 fabric lookup that fails while a reservation's pending joins
  are asked whether their allocations reach their switches (WIRE-RETRY-32), or while an
  allocation is re-resolved, leaves that reservation's joins for a later tick; its release
  rows need no lookup and are driven. Rows an apply drove before the read failed keep their
  new state and are not counted, and a row the other channel claimed reads back
  `in_progress` and is not counted. The L2 retry settles its read-back and these counts before it releases the
  allocations its superseded rows left orphaned. That release catches a failed
  `delete_vlan` switch or template read per allocation itself (WIRE-VLAN-12, #1209), so
  no TransientUpstreamError escapes it today; the tick keeps a backstop around it, and a
  TransientUpstreamError that still escapes the release leaves the outcomes standing
  and logs one warning with the action
  `wiring_retry_superseded_release_upstream_failed` and the class name only. Only
  TransientUpstreamError is caught this way, and only by the tick
  (the manual channel is WIRE-RETRY-12); a refused VLAN allocation is contained on its own
  row (WIRE-RETRY-8), any other exception of one reservation's L2 apply on that
  reservation (WIRE-RETRY-26), and an exception none of these catches takes drops the
  layer (WIRE-RETRY-15). Before
  #1204 the error escaped the layer and the tick left the layer's whole selection
  unchanged: twenty release rows on a switch whose inventory read failed hid a newer row
  on a healthy switch, every tick reporting `rows_due 20, rows_retried 0`. So while an
  upstream fails, a batch of such rows older than the rest of a ledger still keeps newer
  rows from being selected: twenty build rows with an unreadable intent older than one
  release-direction row kept that row from being selected for five ticks running, with
  no driver call, in each ledger. Known limit by decision: an outage counts no attempt,
  so it never retires rows, and the batch is not reordered (Limits by decision). \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`run_wiring_retry_tick`, `_reattempt_rows`, `_reattempt_l2_rows`, `_reattempt_l3_rows`, `_record_upstream_skips`); `services/execution/app/services/l1_assignment_service.py` (`due_failed_rows`); `services/execution/app/services/l2_membership_service.py` (`due_failed_l2_rows`); `services/execution/app/services/route_service.py` (`due_failed_route_rows`) \
  Pinned by: `services/execution/tests/test_wiring_retry_service.py` (`test_tick_respects_batch_cap`, `test_tick_skips_rows_past_max_attempts`); `services/execution/tests/test_wiring_claim.py` (`test_l1_claimed_row_is_invisible_to_the_tick_select`, `test_l1_expired_claim_is_reclaimable`); `services/execution/tests/test_wiring_due.py` (`test_due_statement_locks_the_ledger_table_only`, `test_unverifiable_build_rows_still_fill_the_batch_while_the_upstream_fails`); `services/execution/tests/test_wiring_retry_due_predicate_live_pg.py` (`test_due_select_locks_its_ledger_row_and_no_wiring_state_row`); `services/execution/tests/test_wiring_retry_upstream_isolation.py` (`test_failing_reservation_leaves_only_its_own_rows_unchanged`, `test_isolation_does_not_depend_on_which_reservation_is_applied_first`, `test_l2_fabric_lookup_failure_skips_only_that_reservation`, `test_rows_driven_before_the_apply_raised_are_not_counted_unchanged`, `test_a_row_the_other_channel_holds_is_in_progress_not_skipped_upstream`, `test_l2_superseded_allocation_release_failure_keeps_the_outcomes`, `test_l2_superseded_release_backstop_keeps_the_outcomes`); `services/execution/tests/test_wiring_retry_l2.py` (`test_nil_allocation_build_retry_fabric_outage_fails_closed`)
- **WIRE-RETRY-14.** The three selects leave out rows with a pinned reason and
  build-direction rows of frozen reservations, so neither kind counts toward a batch and a
  ledger full of them cannot keep a newer retryable row from being selected;
  release-direction rows are selected and retried on a frozen reservation. A row is
  selected exactly when neither rule sets it aside: its reason is absent, empty, or starts
  with none of `NON_RETRYABLE_REASON_PREFIXES` (compared case-sensitively), and it is
  release-direction or its reservation has no frozen wiring state row. \
  Enforced in: `services/execution/app/services/wiring_due.py` (`tick_would_drive`, `retryable_reason`, `frozen_build`); `services/execution/app/services/l1_assignment_service.py` (`due_failed_rows`); `services/execution/app/services/l2_membership_service.py` (`due_failed_l2_rows`); `services/execution/app/services/route_service.py` (`due_failed_route_rows`) \
  Pinned by: `services/execution/tests/test_wiring_due.py` (`test_due_query_returns_exactly_the_rows_the_tick_would_drive`, `test_due_query_follows_the_prefix_tuple`, `test_a_full_batch_of_stale_rows_does_not_hide_a_newer_retryable_row`, `test_one_tick_drives_the_retryable_row_behind_a_batch_of_stale_rows`, `test_release_row_of_a_frozen_reservation_is_selected_and_driven`); `services/execution/tests/test_wiring_retry_due_predicate_live_pg.py` (`test_due_query_returns_exactly_the_rows_the_tick_would_drive`, `test_due_query_follows_the_prefix_tuple`, `test_stale_rows_cannot_fill_the_batch`); `services/execution/tests/test_wiring_retry_service.py` (`test_tick_skips_frozen_reservation`, `test_tick_retries_frozen_release_and_skips_frozen_build`, `test_tick_skips_non_retryable_l2_and_l3_rows`, `test_tick_skips_frozen_l2_and_l3_build_rows`, `test_parked_post_freeze_build_converges_released_on_next_tick`)
- **WIRE-RETRY-15.** An exception from one layer's retry is logged, the rows it had not
  settled stay FAILED, and the other layers still run. A failed upstream read
  (WIRE-RETRY-13), a refused VLAN allocation (WIRE-RETRY-8), and an exception from one
  reservation's L2 apply (WIRE-RETRY-26) never get that far. On L1 and L3 any exception
  but a failed upstream read, also from one reservation's apply, does: the reservations
  after it are not driven by that tick. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`run_wiring_retry_tick`) \
  Pinned by: `services/execution/tests/test_wiring_retry_service.py` (`test_tick_l1_reattempt_exception_leaves_row_failed_and_does_not_raise`, `test_tick_l2_reattempt_exception_leaves_row_failed_and_does_not_raise`, `test_tick_l3_reattempt_exception_leaves_row_failed_and_does_not_raise`); `services/execution/tests/test_wiring_retry_upstream_isolation.py` (`test_an_exception_other_than_transient_upstream_still_drops_the_layer`, `test_l2_fabric_lookup_error_other_than_transient_still_drops_the_layer`); `services/execution/tests/test_refused_join_leaves_the_batch_going.py` (`test_another_runtime_error_from_the_picker_still_drops_the_layer`)
- **WIRE-RETRY-16.** The tick returns and logs (`wiring_retry_tick`, at its end) the
  totals `rows_due`, `rows_retried`, `reconnected`, `released`, `superseded`,
  `still_failed`, `in_progress`, `skipped_upstream` (WIRE-RETRY-13), `skipped_error`
  (WIRE-RETRY-26), the two skip counts
  (WIRE-RETRY-19), the two excluded counts (WIRE-RETRY-20),
  `frozen_unsettled_reservations` (WIRE-RETRY-25), the two counts of what ended
  reservations owed nothing for (WIRE-RETRY-33), per-layer retried counts, and, in none of
  the totals, `defines_due` and `defines_made`, the owed creates it took and those whose VLAN is
  there at its end (WIRE-VLAN-15). \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`run_wiring_retry_tick`) \
  Pinned by: `services/execution/tests/test_wiring_retry_service.py` (`test_tick_reports_released_stat_for_release_direction_rows`, `test_tick_reports_superseded_stat`); `services/execution/tests/test_wiring_retry_l2.py` (`test_tick_labels_layers_and_counts_per_layer`); `services/execution/tests/test_wiring_retry_l3.py` (`test_tick_labels_layers_and_counts_l3`)
- **WIRE-RETRY-17.** The loop ticks every `WIRING_RETRY_INTERVAL_SECONDS` (at least 1); a
  tick that raises doubles the wait up to the larger of ten intervals and 300 seconds, a
  healthy tick resets it, and a cancellation ends the loop. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`run_wiring_retry_loop`) \
  Pinned by: `services/execution/tests/test_wiring_retry_service.py` (`test_loop_sleeps_base_interval_on_healthy_tick`, `test_loop_backs_off_on_tick_failure`, `test_loop_propagates_cancellation_raised_from_inside_the_tick`)
- **WIRE-RETRY-18.** The loop starts only when `WIRING_RETRY_ENABLED` is true,
  independent of `EXECUTION_POLLER_ONLY`, so it runs in every replica that enables it. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`start_wiring_retry_scheduler`); `services/execution/app/main.py` (`lifespan`) \
  Pinned by: `services/execution/tests/test_wiring_retry_service.py` (`test_scheduler_start_respects_enable_flag`)
- **WIRE-RETRY-19.** The tick applies the two rules of WIRE-RETRY-14 again to the rows
  it loaded. A build-direction row whose reservation was frozen after the select is not
  driven, is left unchanged, and is counted `skipped_frozen`; the next tick's select
  leaves it out. A loaded row with a pinned reason is not driven and is counted
  `skipped_not_retryable`. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`run_wiring_retry_tick`, `is_retryable_failure`) \
  Pinned by: `services/execution/tests/test_wiring_due.py` (`test_row_frozen_after_the_select_is_skipped_once_then_excluded`, `test_tick_still_refuses_rows_its_select_should_not_have_returned`)
- **WIRE-RETRY-20.** `excluded_not_retryable` and `excluded_frozen` count, across the
  three ledgers, the FAILED rows under the attempts cap that the selects leave out
  (claimed rows included; a row with a pinned reason on a frozen reservation counts as
  not retryable). A count that cannot be read is logged, reports both as null, and does
  not fail the tick. The tick line is logged at INFO when `rows_due`, either excluded
  count, `settled_owing_nothing`, `ended_allocations` (WIRE-RETRY-33), or `defines_due`
  (WIRE-VLAN-15) is above zero, and at DEBUG otherwise. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`run_wiring_retry_tick`); `services/execution/app/services/wiring_due.py` (`count_tick_excluded`) \
  Pinned by: `services/execution/tests/test_wiring_due.py` (`test_count_tick_excluded_counts_failed_under_cap_rows_by_reason`, `test_tick_excluded_stats_sum_the_three_ledgers`, `test_tick_excluded_stats_leave_out_rows_at_and_above_the_cap`, `test_tick_log_level_follows_each_excluded_count`, `test_a_failed_exclusion_count_does_not_fail_the_tick`, `test_tick_log_stays_at_info_while_only_excluded_rows_exist`); `services/execution/tests/test_wiring_retry_due_predicate_live_pg.py` (`test_count_tick_excluded_counts_the_case_product`)

- **WIRE-RETRY-21.** The admin re-drive (`redrive_pinned_releases`, issue #1199) drives,
  once per call, exactly the rows of one reservation that are FAILED, intended
  `RELEASED`, and pinned by a switch-level failure recorded while the switch itself was
  read: a reason that starts with `WIRING_PACKAGE_UNLOADABLE_PREFIX` (a broken driver
  package, WIRE-DRIVER-7), or one equal to `wiring_template_missing_reason` for the
  row's own layer and switch, or one equal to `wiring_field_data_withheld_reason` for
  the row's own layer and switch (WIRE-DRIVER-9, issue #1842; a switch still withheld
  when the re-drive reads it is pinned again, undriven, and reported `still_failed`). On an
  L2 row that owes a landed join's removal, the reason compared is the pinned one before
  `; ` and `LANDED_JOIN_PENDING_REMOVAL` (WIRE-LEDGER-16).
  On L2 the row must also name an allocation that exists
  and is not the nil placeholder (a number to remove). Every other row is neither driven
  nor reported: build rows, release rows with a retryable reason (the tick's work), and
  the other pinned reasons, a switch that was not found (since #1203 only an inventory
  404 records it), an unresolvable hop, a hop set that is not a simple chain, and an L2
  row with no allocation. The tick and the manual retry are unchanged: they still leave
  these rows out (WIRE-RETRY-4, WIRE-RETRY-14), so a pinned load failure, which counts
  no attempt, cannot starve the tick's batches (#1190); a row the re-drive leaves FAILED
  waits for the next call, or for an admin's settle by hand, the ending of the rows it leaves
  out too (WIRE-RETRY-27). \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`redrive_pinned_releases`, `is_redrivable_pinned_release`); `services/execution/app/services/nats_consumer.py` (`WIRING_PACKAGE_UNLOADABLE_PREFIX`, `wiring_template_missing_reason`, `wiring_field_data_withheld_reason`) \
  Pinned by: `services/execution/tests/test_wiring_pinned_release_redrive.py` (`test_a_broken_package_at_teardown_pins_every_release_row_and_no_channel_drives_it`, `test_once_the_package_is_fixed_the_redrive_removes_every_layers_release`, `test_a_missing_template_at_teardown_is_redriven_once_the_template_is_back`, `test_a_withheld_switch_at_teardown_is_pinned_and_redriven_once_its_field_data_is_fixed`, `test_a_release_row_whose_switch_was_not_found_is_never_driven`, `test_build_rows_retryable_releases_and_unresolvable_hops_are_left_alone`, `test_an_l2_release_with_no_vlan_number_is_left_alone`, `test_the_redrive_predicate_over_every_reason_direction_status_and_layer`, `test_every_permanent_load_failure_reason_is_redrivable_and_no_transient_one_is`); `services/execution/tests/test_l2_owed_removal_keeps_its_row.py` (`test_the_admin_redrive_finishes_a_pinned_owed_removal_beside_the_join`); `services/execution/tests/test_l2_steps_act_on_every_row_of_a_port.py` (`test_each_row_of_a_port_is_settled_on_its_own_allocation`)
- **WIRE-RETRY-22.** The re-drive runs only on a reservation whose wiring is frozen (its
  terminal event was handled, WIRE-FREEZE-1, which is forward-only); otherwise it raises
  `WiringReservationNotFrozen` before any read of a switch, and the route answers 409.
  No wiring state row reads as not frozen. On a live reservation the recovery for a
  pinned row is a fork re-save. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`redrive_pinned_releases`, `WiringReservationNotFrozen`); `services/execution/app/routers/executions.py` (`redrive_pinned_release_rows`, `REDRIVE_NOT_ENDED_DETAIL`) \
  Pinned by: `services/execution/tests/test_wiring_pinned_release_redrive.py` (`test_a_reservation_whose_wiring_is_not_frozen_is_refused`, `test_the_route_answers_409_on_a_live_reservation`)
- **WIRE-RETRY-23.** The re-drive goes through the retry channels' own machinery
  (`_reattempt_rows`, `_reattempt_l2_rows`, `_reattempt_l3_rows` with a fresh
  `WiringRowClaims`): a row already claimed when the call starts is reported
  `in_progress` with no switch read and no driver call (`claimable_row_ids`); every
  other row is claimed in the release direction immediately before its own driver call
  (WIRE-CLAIM-1, WIRE-CLAIM-4), so of two concurrent calls only one drives a row and the
  other reports it `in_progress`, also when it read the row as free before the other's
  claim (refused inside the apply: on L1 and L2 first by the supersession check's
  `write_guard`, and by the claim's compare-and-swap on every layer); every failure
  write is a row-identity compare-and-swap under the claim (WIRE-CLAIM-8 to
  WIRE-CLAIM-10); an L1 or L2 release another reservation reclaimed is settled
  `superseded` with no driver call (WIRE-LEDGER-16); the switch, template, and driver
  are read fresh, so a switch deleted since is recorded with the not-found pin and a
  package still broken records its pin again (attempts unchanged), each with no driver
  call; and on L2 the frozen reservation's allocation check runs after the apply
  (WIRE-RETRY-10). A success flips the row `RELEASED`, so a second call finds nothing to
  do. The outcomes are `released`, `superseded`, `still_failed`, and `in_progress`, in
  the manual retry's result shape. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`redrive_pinned_releases`, `_reattempt_rows`, `_reattempt_l2_rows`, `_reattempt_l3_rows`); `services/execution/app/services/wiring_claim.py` (`WiringRowClaims`, `claimable_row_ids`, `write_guard`) \
  Pinned by: `services/execution/tests/test_wiring_pinned_release_redrive.py` (`test_a_package_still_broken_records_the_pin_again_and_drives_nothing`, `test_a_switch_deleted_since_the_pin_is_recorded_not_found_with_no_driver_call`, `test_a_second_call_after_success_finds_nothing_to_do`, `test_a_second_call_inside_the_first_ones_drive_reports_in_progress`); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_two_concurrent_pinned_release_redrives_drive_the_row_once`, `test_a_redrive_that_read_the_row_before_the_others_claim_loses_in_the_database`)
- **WIRE-RETRY-24.** `POST /reservations/{reservation_id}/wiring/redrive-pinned-releases`
  is gated by `require_admin`, the gate of execution's admin run retry: 401 without a
  valid token, 403 `Admin or superadmin role required` for a user, with nothing read or
  driven. It answers 200 with the outcomes (an empty list when no row qualifies), 409
  (WIRE-RETRY-22), and 503 `Upstream service unavailable` (fixed text) when an inventory
  read fails during the apply, and logs one line with the action
  `wiring_pinned_release_redrive`, the reservation, the caller's id, and the count of
  each outcome. Its driver runs are attributed to the nil UUID with initiator `wiring`
  like every wiring run (WIRE-DRIVER-5). \
  Enforced in: `services/execution/app/routers/executions.py` (`redrive_pinned_release_rows`) \
  Pinned by: `services/execution/tests/test_wiring_pinned_release_redrive.py` (`test_the_route_drives_the_rows_for_an_admin_and_relays_the_outcomes`, `test_the_route_refuses_anyone_but_an_admin`, `test_the_route_answers_503_when_an_inventory_read_fails`)
- **WIRE-RETRY-25.** Each tick, before it drives any row, counts the reservations whose
  wiring state row is frozen with `frozen_at` at or before the tick's time minus
  `FROZEN_UNSETTLED_AFTER` (one hour), or with `frozen_at` NULL, and that hold a row
  whose `status` is anything but `RELEASED` in any of the four ledgers: L1
  cross-connects (`l1`), L2 memberships (`l2`), VLAN allocations (`l2_allocation`), and
  L3 pins (`l3`). The direction, attempts, reason, and claim of a row are not read, and
  a row's own age is not either: the threshold runs from the freeze (#1501, the owner's
  piece 4). What owes nothing is settled earlier in the same tick and is not counted
  (WIRE-RETRY-33); any other row no channel drives leaves the count once an admin settles it by
  hand (WIRE-RETRY-27). One hour is past the teardown and the retry window for a reservation's own
  rows at the default settings (`WIRING_RETRY_MAX_ATTEMPTS` 10 at
  `WIRING_RETRY_INTERVAL_SECONDS` 60); a backlog larger than `WIRING_RETRY_BATCH_SIZE`,
  slow drives, or a raised interval or cap can keep a release retrying past it, so the
  line can name wiring the tick is still retrying (`docs/TROUBLESHOOTING.md`, step 2).
  The threshold is a constant. The warning is one WARNING line with the action `wiring_frozen_unsettled`,
  carrying `reservations` (the count), `l1_rows`, `l2_rows`, `l2_allocation_rows`, and
  `l3_rows` (the rows counted per ledger), `threshold_seconds` (3600), and
  `reservation_ids`: at most `FROZEN_UNSETTLED_LIST_LIMIT` (10) of them, the newest
  freeze first, ties by id, a NULL `frozen_at` after every timed one, so a reservation
  that has just crossed the threshold is listed however many older ones there are.
  Nothing else reaches the line: no reason text, port, or route. A tick logs at most one
  such line whatever the number of rows, and only when the count is above zero and
  either the line's count, rows per ledger, or listed ids differ from the last line
  logged, or `FROZEN_UNSETTLED_REPEAT` (one hour, on the monotonic clock) has passed
  since that line. A tick whose count is zero forgets the last line, so the same set
  coming back is logged again; a tick whose read fails neither logs nor forgets. That
  state is in process (`FrozenUnsettledReporter`, one default instance per process): each
  replica that runs the tick keeps its own and logs its own lines, and a restart starts
  it empty. The line drives, claims, and writes nothing.
  The counts are one statement and the ids a second one, read only when the count is
  above zero. Each reads the ledgers through their partial index on `reservation_id`
  where `status <> 'RELEASED'` (migration 0022) and applies the frozen test once per
  distinct reservation holding such a row, so the read costs in proportion to the rows
  that are not `RELEASED` plus, per such reservation, one primary-key probe of
  `reservation_wiring_state` (or one pass over that table where the planner finds the
  pass cheaper), never a read of the released history. The count is reported as the
  tick stat `frozen_unsettled_reservations`; a read that raises is logged as a warning,
  reports None, and does not fail the tick. The count is reported on every tick, the
  ticks that log no line included. \
  Enforced in: `services/execution/app/services/frozen_wiring.py` (`find_frozen_unsettled`, `counted_rows`, `frozen_past`, `log_frozen_unsettled`, `FrozenUnsettledReporter`, `report_signature`); `services/execution/app/services/wiring_retry_service.py` (`run_wiring_retry_tick`); `services/execution/app/models/l1_connection_assignment.py` (`_unreleased_l1_reservation`); `services/execution/app/models/l2_port_assignment.py` (`_unreleased_l2_reservation`); `services/execution/app/models/vlan_assignment.py` (`_unreleased_vlan_reservation`); `services/execution/app/models/route_assignment.py` (`_unreleased_route_reservation`); `services/execution/migrations/versions/0022_frozen_at_and_unreleased_indexes.py` (`upgrade`) \
  Pinned by: `services/execution/tests/test_frozen_wiring_warning.py` (`test_every_row_state_is_reported_unless_released`, `test_the_table_covers_every_layer_and_every_status_the_ledgers_write`, `test_every_table_of_reservation_state_is_a_layer_or_named_not_wiring`, `test_the_threshold_is_measured_from_the_freeze`, `test_the_threshold_is_one_hour_and_the_list_ten`, `test_the_repeat_interval_is_one_hour`, `test_one_bounded_line_per_tick_with_ids_and_counts_only`, `test_the_ids_are_newest_freeze_first_with_no_time_last_and_ties_by_id`, `test_the_same_report_on_three_ticks_is_logged_once`, `test_a_reservation_that_crosses_the_threshold_is_logged_at_once_and_named_first`, `test_a_changed_row_count_is_logged_at_once`, `test_an_unchanged_report_is_logged_again_once_the_repeat_interval_has_passed`, `test_a_tick_that_finds_nothing_resets_the_report`, `test_a_failed_read_between_two_identical_reports_neither_logs_nor_resets`, `test_the_tick_uses_the_module_reporter_when_given_none`, `test_every_part_of_the_line_is_in_the_signature`, `test_no_line_when_no_reservation_qualifies`, `test_a_failed_read_reports_none_and_the_tick_still_drives`, `test_the_read_happens_before_the_tick_drives`, `test_each_layer_has_the_partial_index_the_read_goes_through`, `test_the_read_tests_the_settled_status_and_the_freeze_only`, `test_a_pinned_build_left_by_the_teardown_is_reported_once_the_threshold_passes`, `test_a_reservation_whose_teardown_settles_every_row_is_never_reported`); `services/execution/tests/test_wiring_retry_due_predicate_live_pg.py` (`test_frozen_unsettled_predicate_on_postgres`, `test_frozen_unsettled_read_runs_on_postgres_and_counts_its_own_rows`, `test_frozen_unsettled_read_can_use_the_partial_indexes`)
- **WIRE-RETRY-26.** Any `Exception` raised while one reservation's L2 rows are applied
  (#2232: a ledger write that lost every round, WIRE-LEDGER-3, a database error, an
  exception from a lost join's undo) stops that reservation's L2 rows alone in the tick,
  as a failed upstream read does (WIRE-RETRY-13): every other reservation of the batch is
  applied, and after the read-back one warning per such reservation is logged with the
  fixed action `wiring_retry_reservation_apply_failed`, carrying `reservation_id`, `layer`
  (`l2`), `error_class` (the exception's class name, never its text or a traceback), and
  `rows_unchanged`. When the read-back itself raises, as it may while the database is
  failing, none of these warnings is logged and `skipped_error` is 0 for that tick, whose
  L2 batch is then logged as failed (WIRE-RETRY-15). The retry writes nothing for the
  exception: no attempt is counted for it and no reason recorded. The row it met holds
  what its own writers had committed: after lost rounds its attempts and reason are as
  loaded; after an undo that raised it owes the removal, with the attempt that write
  counts (WIRE-VLAN-4). The drive claim the pass took on that row stays until it expires
  unless such a write cleared it, so no tick selects the row before then. The
  reservation's rows left FAILED with the attempts and reason they were loaded with, and
  not held by another channel, count in `skipped_error`, never in `skipped_upstream`; they
  read back `still_failed`. Since no attempt is counted, a row whose apply raises on every
  pass is never retired by the attempts cap: every tick that finds it unclaimed selects it
  again, and it takes a batch slot. A manual retry, or an admin re-drive (WIRE-RETRY-23),
  drives one reservation, so there it raises the exception, as it raises a failed upstream
  read (WIRE-RETRY-12): the route answers 500 (503 through the reservations proxy of the
  manual retry, RES-FORK-18), and L3 rows are not driven by that call. \
  In both channels an apply that raised does not keep the pass from releasing the
  allocations of the rows it settled as superseded (WIRE-RETRY-10), nor, on a frozen
  reservation, from its reservation-wide check: a join the apply had started keeps its own
  allocation by its row, like any other (WIRE-VLAN-4). In a manual retry the release runs
  before the apply's exception is raised; an `Exception` from the release is then logged
  once with the action `wiring_retry_superseded_release_failed` (`layer`, `error_class`,
  `allocation_count`), and the apply's exception decides the answer. \
  A cancellation ends the pass and releases nothing more. Not contained: an exception
  raised before the first apply (the settles, the intent and fabric reads, a refusal's
  record), by the read-back after the applies, or by the superseded rows' release when no
  apply of a manual retry raised, and any such exception of an L1 or L3 apply
  (WIRE-RETRY-15). \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`_apply_l2_reservation`, `_release_superseded_allocations`, `_release_superseded_before_raising`, `_unchanged_rows`, `_record_apply_errors`, `_reattempt_l2_rows`) \
  Pinned by: `services/execution/tests/test_raised_apply_leaves_the_batch_going.py` (`test_a_tick_applies_the_other_reservations_past_a_raised_apply`, `test_the_raised_apply_is_logged_once_by_class_name`, `test_the_next_tick_leaves_the_claimed_row_and_drives_the_reservation_s_others`, `test_an_exception_from_a_frozen_reservation_s_check_is_contained_too`, `test_a_cancellation_during_an_apply_ends_the_tick`, `test_the_manual_retry_route_answers_500_with_the_superseded_allocation_released`, `test_the_manual_retry_route_answers_503_with_the_superseded_allocation_released`, `test_the_tick_counts_a_failed_upstream_read_apart_from_a_raised_apply`, `test_a_tick_keeps_the_number_of_a_join_it_could_not_record`, `test_a_manual_retry_keeps_the_number_of_a_join_it_could_not_record`, `test_every_reservation_whose_apply_raised_keeps_the_numbers_of_its_joins`, `test_a_raised_apply_keeps_the_number_of_the_join_it_started_and_no_other`, `test_a_frozen_reservation_s_check_keeps_the_number_of_an_unrecorded_join`, `test_when_the_apply_and_the_check_both_raise_the_apply_s_is_recorded`, `test_a_cancellation_during_a_frozen_reservation_s_check_ends_the_tick`, `test_a_row_is_left_as_loaded_only_with_its_status_attempts_and_reason`, `test_the_manual_retry_answers_the_apply_s_exception_when_the_release_raises_too`, `test_a_cancellation_during_the_manual_retry_s_release_goes_on`); `services/execution/tests/test_raised_apply_leaves_the_batch_going_live_pg.py` (`test_a_tick_applies_the_other_reservations_past_a_raised_apply`, `test_a_manual_retry_raises_with_the_superseded_allocation_released`, `test_a_join_that_could_not_be_recorded_keeps_its_number`, `test_two_raised_applies_keep_the_numbers_of_the_joins_they_started`)

- **WIRE-RETRY-27.** An admin settles by hand one `FAILED` row of a reservation whose
  wiring is frozen, on any layer and in either direction (`settle_wiring_row`, issues #2177
  and #2191). It is the ending of a row no channel drives: a removal owed on a switch
  inventory no longer has, a build the teardown left (WIRE-TEARDOWN-6), a removal at the
  attempts cap whose switch never answers. The admin checks the switch first. HERD drives no
  removal for the row. It becomes `RELEASED` intended `RELEASED`, its claim is cleared and
  its attempts are kept, and `last_error` holds, in this order, the fixed prefix
  `SETTLED_BY_HAND_PREFIX` (`settled by an admin, HERD drove no removal`), the admin's user
  id, the admin's reason, whether the row was a build that was not confirmed or a removal
  that was owed, and its earlier error. The text is at most `SETTLED_TEXT_MAX_LENGTH`
  (2,000) characters: only the earlier error is cut, at its end, which then reads ` [cut]`.
  No other writer writes the prefix. One line is logged with the action
  `wiring_row_settled_by_hand` (`reservation_id`, `layer`, `row_id`, `actor_id`, `outcome`),
  never the reason. No automatic pass settles a row this way, and a row HERD still drives is
  not refused: settled between the freeze and the teardown's park, the teardown skips it and
  the removal it would have driven never runs. A join that lands after its row was settled
  (a holder that outlived its claim) is recorded on a row of its own, owing the removal
  (WIRE-LEDGER-4). \
  Enforced in: `services/execution/app/services/wiring_settle.py` (`settle_wiring_row`, `settled_text`, `is_settled_by_hand`, `SETTLED_BY_HAND_PREFIX`, `SETTLED_TEXT_MAX_LENGTH`) \
  Pinned by: `services/execution/tests/test_admin_settles_a_wiring_row.py` (`test_an_l2_row_no_channel_drives_is_settled_and_its_number_freed`, `test_an_l1_or_l3_row_is_settled_with_no_allocation_check`, `test_the_row_records_who_settled_it_why_and_what_it_was`, `test_only_the_earlier_error_is_cut`, `test_the_reason_reaches_no_log_line_and_the_admin_s_id_does`, `test_a_settle_between_the_freeze_and_the_teardown_leaves_nothing_to_drive`, `test_a_teardown_that_read_the_row_before_the_settle_drives_nothing_for_it`, `test_a_join_that_lands_after_the_settle_is_recorded_as_a_removal_owed`); `services/execution/tests/test_admin_settles_a_wiring_row_live_pg.py` (`test_an_l2_row_no_channel_drives_is_settled_and_its_number_freed`, `test_a_row_with_no_error_is_settled_on_every_layer`); `tests/integration/test_admin_settles_a_wiring_row.py` (`test_a_row_whose_switch_was_deleted_is_settled`)
- **WIRE-RETRY-28.** The settle writes nothing unless the row is as the admin read it.
  `settle_token` is a keyed SHA-256 (HMAC under `AUTH_SECRET_KEY`, the message starting with
  the fixed label `TOKEN_PURPOSE`) of the row's id, reservation, layer, status, intended,
  attempts, and `last_error`, with its switch and, on L1, its ports and cable id, on L2 its
  port and allocation, on L3 its routes; one function makes it for the status answer
  (WIRE-STATUS-14) and for the settle, which compares it in constant time. A token read
  before `AUTH_SECRET_KEY` changed is refused as one of a row that changed. The row is read under its lock, judged, and written
  by one compare-and-swap that matches it only while it is `FAILED` with the values judged,
  under no live claim, on a frozen reservation. The settle takes no claim, since it drives
  nothing for the row: a pass that claims first makes it refuse, and a claim that comes after
  finds a row that is not `FAILED`. Refused, with nothing written: 409 when the reservation's
  wiring is not frozen or has no state row; 404 when the row is not this reservation's on
  this layer; 409 when the row is `ACTIVE`, when it was `RELEASED` by anything other than
  this route, when another pass holds a live claim on it, or when it changed since it was
  read. Two admins at once settle a row once: the second waits for the first and is answered
  as WIRE-RETRY-30 says. \
  Enforced in: `services/execution/app/services/wiring_settle.py` (`settle_token`, `TOKEN_PURPOSE`, `_judge`, `_settle_row`, `_write_settled`); `services/common/herd_common/webhooks.py` (`sign_body`) \
  Pinned by: `services/execution/tests/test_admin_settles_a_wiring_row.py` (`test_a_row_that_may_not_be_settled_is_refused_and_left_as_it_is`, `test_a_row_of_another_layer_or_reservation_or_none_is_not_found`, `test_a_row_that_changed_since_it_was_read_is_refused`, `test_the_token_covers_every_column_but_the_ones_no_check_depends_on`, `test_the_token_is_a_keyed_digest_of_the_row_s_facts`, `test_two_rows_that_differ_only_in_their_routes_have_different_tokens`, `test_a_token_made_under_another_key_is_refused_as_changed`, `test_a_token_that_is_no_digest_of_the_row_is_refused_as_changed`, `test_the_write_itself_refuses_a_row_changed_after_it_was_judged`); `services/execution/tests/test_admin_settles_a_wiring_row_live_pg.py` (`test_two_admins_at_once_settle_a_row_once`, `test_a_settle_that_waits_for_a_claim_is_refused`, `test_a_claim_that_waits_for_a_settle_finds_nothing_to_drive`)
- **WIRE-RETRY-29.** Withdrawn: it described a field of the settle's body that no release
  had. The settle asks for nothing beside the reason and the token; what it releases is
  WIRE-RETRY-30.
- **WIRE-RETRY-30.** Nothing undoes a settle. On L2 the reservation-wide allocation check of
  WIRE-VLAN-4 runs after the row's commit, in transactions of its own and through the one
  guarded release: the row's own allocation is released when no other row that is not
  `RELEASED` names it, and so is every other `ACTIVE` allocation of the reservation that none
  names. A release drives `delete_vlan` as every release does (WIRE-VLAN-11): a switch that is
  gone, does not answer, or refuses keeps its place in `defined_switch_ids`, and the
  allocation is `RELEASED` all the same. When the row's allocation was already `RELEASED`,
  nothing is written to it, and its number, held for the row alone (WIRE-VLAN-2), can be
  assigned again. An `Exception` from the check is logged by class name with the action
  `wiring_settle_allocation_check_failed` and answered 200 with `allocation_check` `failed`.
  That, or a call cut off after the commit, can leave the allocation `ACTIVE` with no row
  naming it. Then only another settle, or a retry pass that applies another row of the
  reservation (WIRE-VLAN-4), looks at it again, and either may never come. So the same call on
  a row this route settled is not refused: it answers `already_settled`, writes nothing on the
  row, does not compare the token, and runs the check again. It can be made any number of
  times and by two admins at once. A call cut off inside a `delete_vlan`, after the
  allocation's release, is not driven again: the second answer lists the switch in
  `defined_on`. \
  Enforced in: `services/execution/app/services/wiring_settle.py` (`settle_wiring_row`, `_judge`, `_check_allocations`); `services/execution/app/services/nats_consumer.py` (`_release_reservation_orphaned_allocations`) \
  Pinned by: `services/execution/tests/test_admin_settles_a_wiring_row.py` (`test_a_number_another_row_names_is_kept`, `test_a_deleted_switch_keeps_no_number_and_is_named_in_the_answer`, `test_a_switch_read_that_fails_leaves_the_row_settled_and_the_number_released`, `test_an_owed_row_on_a_released_allocation_stops_holding_the_number`, `test_the_answer_names_every_number_the_check_asked_about`, `test_a_settled_join_that_holds_no_number_frees_none_another_row_names`, `test_a_pending_join_that_names_no_number_keeps_none`, `test_a_join_whose_record_raised_keeps_its_number_until_its_own_row_is_settled`, `test_a_number_that_lost_its_last_row_after_the_settle_is_released_too`, `test_a_repeated_call_writes_nothing_and_can_be_made_any_number_of_times`, `test_a_check_that_raises_leaves_the_row_settled_and_the_repeat_finishes`, `test_a_started_join_keeps_the_number_until_its_own_row_ends`, `test_a_row_put_on_the_number_after_the_check_read_its_candidates_keeps_it`, `test_a_call_cancelled_after_the_settle_is_finished_by_a_second_one`, `test_a_cancelled_check_is_not_answered_as_failed`); `services/execution/tests/test_admin_settles_a_wiring_row_live_pg.py` (`test_a_settle_releases_every_number_no_row_names_and_no_other`, `test_two_admins_at_once_settle_a_row_once`); `tests/integration/test_admin_settles_a_wiring_row.py` (`test_a_settled_row_s_number_is_assigned_to_the_next_reservation_that_prefers_it`)
- **WIRE-RETRY-31.** `POST /reservations/{reservation_id}/wiring/{layer}/{row_id}/settle` is
  gated by `require_admin`: 401 without a valid token, 403 `Admin or superadmin role
  required` for a user. The body is `reason` (1 to 500 characters, not blank, with no
  control character and no line or paragraph separator, Unicode categories Cc, Zl, and Zp;
  format characters are allowed, as in a secret's name) and `settle_token` (64 characters);
  one outside these bounds is 422. A token whose subject is not a user id is 401. It answers
  200 with the row's id, layer, status, `outcome` (`settled` or `already_settled`),
  `allocation_check` (`done`, `failed`, or, on L1 and L3, `not_applicable`), and
  `allocations`: the row's own and every other one that no row named when the check began,
  each with its number, whether it is `released`, and `defined_on`, the switches the ledger
  still lists the VLAN on. The deletes run inside the request, so it can take minutes. \
  Enforced in: `services/execution/app/routers/executions.py` (`settle_wiring_row_by_hand`); `services/execution/app/schemas/wiring_settle.py` (`WiringRowSettleRequest`, `WiringRowSettleResponse`) \
  Pinned by: `services/execution/tests/test_admin_settles_a_wiring_row.py` (`test_only_an_admin_settles`, `test_a_body_outside_the_bounds_is_422`, `test_a_body_at_its_bounds_is_accepted`, `test_a_token_whose_subject_is_no_user_id_is_401`, `test_an_l1_or_l3_row_is_settled_with_no_allocation_check`); `tests/integration/test_admin_settles_a_wiring_row.py` (`test_an_admin_is_refused_with_409_for_a_reservation_that_has_not_ended`, `test_a_user_is_refused_with_403`, `test_no_token_is_refused_with_401`)
- **WIRE-RETRY-32.** A retry's join asks what a save's join asks about the allocation its row
  names: is it `ACTIVE`, and does it reach the row's switch on the current cabling graph
  (`allocation_reaches`, the test of WIRE-VLAN-2). The pass asks once for all the joins on a
  switch, after it has read which ports the forks ask for and before it drives anything. \
  When the allocation reaches the switch, the join is driven on it, also when another
  allocation of the reservation reaches the switch too. When it does not, the switch's
  component is resolved again as for a row on a `RELEASED` allocation (WIRE-RETRY-8), with
  lookups of its own: a cable put back since is seen, and the row then keeps its allocation.
  Else the row is moved to the allocation it was assigned, with its attempts and its reason, so
  the attempts cap counts on, and a row in its place owes the removal from the number it left
  (`JOIN_MOVED_PENDING_REMOVAL`, attempts 0), both in one commit before the join is started.
  The retry drives that removal in a later pass, or settles it when the port is a member of
  the same number again (WIRE-LEDGER-16). It is the join that keeps its row, so a save that
  read the row before the move finds the port claimed or joined on it and is applied again, or
  finds the join waiting or failed and parks that row for its removal (WIRE-L2-9,
  WIRE-STALE-2), and the manual retry's answer for the row says what became of the join. \
  The move is made under the reservation's wiring state, the new allocation, and the port's
  rows, locked in the order the start of a join locks them, and only while the row is as the
  pass read it (WIRE-CLAIM-12). Nothing is moved and nothing is driven on an ended reservation,
  on an allocation released since, for a port that is `ACTIVE`, and for a port with a row on the
  new allocation that owes a removal: a later pass joins it once that removal is settled. No tick
  drives a removal at the attempts cap, so there the join waits for a manual retry, which drives
  the removal, or for a fork save, which joins the port on that row. When
  the port has a pending join on the new allocation, that one stands for it, and the row read
  is parked as an owed removal. \
  When cabling does not answer, or answers in another shape (WIRE-VLAN-6), no join of the
  reservation is driven and none of their rows is written: the tick counts them in
  `skipped_upstream` and logs the exception's class (WIRE-RETRY-13), and the next one asks
  again. The reservation's removals ask cabling nothing and are driven, by the manual retry
  too, which then answers 503 (WIRE-RETRY-12). A cable removed after the question was
  asked is not seen, as section 13 says. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`_needs_a_number`, `_number_joins_anew`, `_join_op`); `services/execution/app/services/l2_join_numbers.py` (`move_pending_join`); `services/execution/app/services/vlan_service.py` (`allocation_reaches`) \
  Pinned by: `services/execution/tests/test_a_retry_asks_whether_its_join_is_reached.py` (`test_a_retry_joins_on_what_reaches_the_switch`, `test_a_join_that_is_reached_stays_beside_an_older_allocation_that_is_too`, `test_only_the_join_that_is_not_reached_moves`, `test_every_join_that_is_not_reached_moves`, `test_the_cable_goes_and_comes_back_between_two_ticks`, `test_the_number_can_be_the_same_one`, `test_a_port_that_owes_a_removal_there_joins_once_it_is_out`, `test_a_pending_join_the_port_has_there_already_stands_for_it`, `test_a_join_that_is_assigned_no_number_leaves_the_old_one_too`, `test_the_attempts_go_on_counting_and_the_tick_stops_at_the_cap`, `test_a_retry_that_ends_after_the_move_leaves_a_join_the_tick_takes_up`, `test_without_an_answer_a_tick_drives_and_writes_nothing`, `test_a_lookup_with_no_answer_leaves_the_next_reservation_s_join_asked`, `test_an_anchor_with_no_answer_is_no_answer`, `test_a_removal_is_driven_while_a_join_has_no_answer`, `test_the_port_s_own_removal_is_driven_while_its_join_has_no_answer`, `test_what_the_removals_raise_is_answered_before_the_lookup_with_no_answer`, `test_the_manual_retry_route_joins_the_port_where_it_is_reached`, `test_the_manual_retry_route_answers_503_with_nothing_driven`, `test_another_pass_beside_a_moving_join`, `test_a_save_that_read_the_rows_before_the_move_drops_the_port`, `test_a_cable_put_back_after_the_question_keeps_the_join_where_it_is`, `test_a_cable_removed_after_the_question_is_not_looked_at_again`, `test_a_join_is_not_moved_over_what_was_written_since`, `test_a_tick_asks_cabling_once_for_all_the_joins_on_a_switch`, `test_a_removal_asks_cabling_nothing`); `services/execution/tests/test_a_retry_asks_whether_its_join_is_reached_live_pg.py` (`test_a_retry_joins_on_what_reaches_the_switch`, `test_another_pass_beside_a_moving_join`, `test_a_save_that_read_the_rows_before_the_move_drops_the_port`, `test_two_passes_at_once_join_the_port_once`, `test_the_move_and_a_save_s_start_wait_for_each_other`, `test_a_move_that_waits_for_the_release_of_the_port_s_other_join_reads_it`, `test_a_move_that_waits_for_a_start_that_parks_the_port_s_other_join`); `tests/integration/test_l2_reconcile.py` (`test_l2_pending_join_moves_to_the_allocation_that_reaches_its_switch`)
- **WIRE-RETRY-33.** What a reservation's ledgers hold and owe a switch nothing for is settled
  by one module, `owes_nothing`, with no driver call for a row. Two kinds of `FAILED` row owe
  nothing, since no driver was asked for them: an unpaired hop that no driver was asked for
  (`undriven_hop`, below), and a pending join that names no stored allocation
  (`join_on_no_allocation`, WIRE-L2-9), whatever its reason and attempts. No other row is settled
  here, whatever its reason: a Layer 1 row with more after a hop's reason, or with an attempt
  counted, is a port pair's and may have been driven. \
  An unpaired hop's row is Layer 1, intended `ACTIVE`, attempts 0, with the bare reason of
  WIRE-PAIR-3 to WIRE-PAIR-5. A wiring pass that connects a port pair of the hop's key on the
  hop's own row puts its own reason there first (WIRE-STEP-1), so such a row is none of its. The
  run history is asked too, for a connect a person ran, and for one a pass of an earlier release
  had sent, which left the hop's reason until the switch had answered. The row stays `FAILED` when the reservation has
  a run on the row's switch whose two ports are its own, in either order (a hop with one port name
  at both ends is not named by a run of that port and another), or a `connect_ports` or
  `disconnect_ports` run there that no wiring pass started, whatever ports it names, since a
  person can give them in the arguments or spell them another way. A run is committed before its
  driver call (CFG-EXEC-24) and no code deletes one, so a call that was sent always has its run;
  a run that was cut off before its call counts as a call. The price: a hop whose key the
  reservation has driven before, connected or taken apart, keeps its row until a save connects
  its key, or until an admin settles it after the end (WIRE-RETRY-27). \
  When: after the Layer 1 apply of a save, each unpaired hop of the reservation that the wiring
  no longer holds unpaired (`settle_paired_hops`, #2294); a hop it still cannot pair keeps its
  row, an apply that raises first settles none, and neither does a save that lost its pass slot
  meanwhile, which is asked first. At the start of the terminal teardown, both
  kinds of the reservation; and at the start of every retry tick, before its selects and its
  counts, both kinds of every reservation whose wiring is frozen, oldest first, at most
  `WIRING_RETRY_BATCH_SIZE` a ledger (#2527). A row under a live claim is left for the tick after
  the claim has ended, and one that another transaction has locked for a later tick. The write is
  one `UPDATE` that asks everything again: `RELEASED`, intended `RELEASED`, the attempts kept, and
  `last_error` one of `HOP_PAIRED`, `HOP_ENDED`, and `JOIN_ENDED` with the reason the row had
  after it. The Wiring tab shows the row as `RELEASED`; the text is in the wiring status answer. \
  The same tick then reads at most `WIRING_RETRY_BATCH_SIZE` allocations, oldest first, that are
  `ACTIVE` on a frozen reservation and named by no row that is not `RELEASED`
  (`ended_orphaned_allocations`, #2563), and asks the release of WIRE-VLAN-4 about each alone.
  The release decides, in its own write, and drives the VLAN's delete as every release does, with
  its limits (WIRE-VLAN-12): a tick cut off between the release and the delete, or a delete that
  fails, leaves the VLAN on the switch, listed on the allocation, and no pass drives it again.
  An allocation that any `FAILED` or `ACTIVE` row names is not read, nor is one of a reservation
  that is not frozen. The check takes no pass slot, as the teardown takes none, so a save that
  was running when its reservation was frozen may still run. A port it has started to join is
  named by its row (WIRE-L2-9), which keeps the number; a join it has not started is not started
  any more, and a VLAN it then defines on the released number is undone as
  WIRE-VLAN-8 says. It starts no Layer 1 connect any more either
  (WIRE-STEP-2), whatever an earlier one may have left: every connect of a wiring pass has a row
  that names it from before its call, which the teardown and the retry act on, so the run history
  is not asked whether one may have landed. A pair that had no row then gets none. What the
  ledger does not see is a pair a person connected with a run of their own: it stays as it is, as
  before, when its reservation ends (section 13). What one allocation raises is logged by class name
  (`wiring_ended_reservation_check_failed`) and stops no other. The tick reports
  `settled_owing_nothing`, the rows it settled, and `ended_allocations`, the allocations it asked
  about; its line is INFO when either is above zero. Each ledger and the allocations are asked
  alone, so what one raises keeps no other from its turn and never fails the tick; it is logged
  by class name, and the count it belongs to is None, also when the other ledger settled rows. \
  A hop is recorded only on a key that no port pair's row holds (`record_unpaired_hops`); a row
  that reads as an unpaired hop's takes the new reason, driven or not. A port pair's row
  there is left as it is, and one warning says that the hop has none
  (`wiring_unpaired_hop_not_recorded`). \
  Enforced in: `services/execution/app/services/owes_nothing.py` (`unpaired_hop`, `undriven_hop`, `join_on_no_allocation`, `record_unpaired_hops`, `settle_paired_hops`, `settle_rows_of_the_ended`, `settle_ended_reservations`); `services/execution/app/services/vlan_service.py` (`ended_orphaned_allocations`, `release_allocation_if_orphaned`); `services/execution/app/services/nats_consumer.py` (`_apply_wiring_pairs`, `_apply_wiring_changed`, `_teardown_ledger_rows`); `services/execution/app/services/wiring_retry_service.py` (`run_wiring_retry_tick`) \
  Pinned by: `services/execution/tests/test_an_ended_reservation_owes_nothing.py` (`test_one_tick_releases_what_a_pass_was_cut_off_before_releasing`, `test_an_allocation_a_row_names_stays_and_so_does_the_row`, `test_a_live_reservations_allocation_is_not_looked_at`, `test_a_backlog_is_released_oldest_first_one_batch_a_tick`, `test_what_one_allocation_raises_keeps_no_other_from_its_release`, `test_the_tick_cut_off_at_a_step_is_finished_by_the_next`, `test_a_delete_that_is_not_confirmed_leaves_the_vlan_listed`, `test_a_switch_inventory_cannot_answer_for_is_read_once_a_tick`, `test_a_step_that_raises_is_logged_by_class_and_the_tick_goes_on`, `test_a_ledger_that_raises_keeps_no_other_from_its_turn`, `test_the_rows_that_owe_nothing_are_settled_once_the_reservation_ended`, `test_a_tick_settles_a_batch_of_rows_and_drives_nothing_for_them`, `test_the_ticks_line_is_logged_when_it_only_settled`, `test_a_join_claimed_when_the_reservation_ended_is_settled_once_the_claim_ends`, `test_a_claim_taken_between_the_read_and_the_write_is_respected`, `test_a_live_reservations_join_on_no_number_is_joined`, `test_the_teardown_settles_its_own_rows_and_no_other_reservations`, `test_the_save_that_connects_or_drops_a_line_settles_its_unpaired_hops`, `test_the_save_after_an_unpaired_one_may_connect_it_at_once`, `test_a_hop_that_still_cannot_be_paired_keeps_its_row`, `test_the_end_of_the_reservation_settles_its_unpaired_hops`, `test_a_hop_between_two_ports_of_one_name_is_settled_after_its_port_was_driven`, `test_an_apply_that_raises_settles_no_hop_until_it_is_applied_again`, `test_a_hop_with_the_key_of_a_port_pairs_row_leaves_that_row_as_it_is`, `test_a_hop_recorded_again_takes_the_new_reason_on_its_row`, `test_a_hop_that_was_settled_is_recorded_when_it_cannot_be_paired_again`, `test_a_key_that_is_taken_keeps_no_other_hop_from_its_row`, `test_the_oldest_rows_are_settled_first`, `test_the_rows_of_a_named_reservation_that_has_not_ended_stay`, `test_a_failed_connect_whose_line_was_dropped_is_still_disconnected`, `test_a_hops_row_a_connect_was_driven_on_is_not_written_off`, `test_the_run_history_says_whether_a_call_was_sent_for_a_hops_key`, `test_the_run_of_a_connect_is_stored_before_the_switch_is_asked`, `test_no_code_deletes_a_run`, `test_a_save_cut_at_every_step_writes_off_no_call_and_keeps_no_undriven_hop`, `test_a_hop_whose_key_was_connected_before_keeps_its_row_and_its_reason_is_current`, `test_a_save_that_lost_its_slot_settles_no_hop_a_newer_save_recorded`, `test_a_save_connects_no_pair_once_its_reservation_has_ended`, `test_a_connect_at_the_end_of_its_reservation_is_not_made_or_is_taken_apart`, `test_a_save_still_running_at_the_end_leaves_no_number_and_no_port`, `test_every_ledger_with_failed_rows_is_judged_here_or_named_as_left_out`); `services/execution/tests/test_an_ended_reservation_owes_nothing_live_pg.py` (`test_one_tick_releases_what_a_pass_was_cut_off_before_releasing`, `test_one_of_two_passes_drives_the_delete`, `test_passes_at_the_same_moment_release_once`, `test_an_admin_and_the_tick_settle_one_row_once`, `test_a_retry_that_numbers_a_join_as_its_reservation_ends_leaves_no_number`, `test_a_reservation_that_ends_after_the_read_is_left_to_a_later_tick`, `test_a_locked_row_is_passed_over_and_settled_by_the_next_tick`, `test_a_save_that_lost_its_slot_settles_no_hop_a_newer_save_recorded`, `test_a_save_connects_no_pair_once_its_reservation_has_ended`, `test_a_connect_at_the_end_of_its_reservation_is_not_made_or_is_taken_apart`, `test_a_claim_taken_while_the_settle_waits_to_write_is_respected`, `test_a_save_cut_at_every_step_writes_off_no_call_and_keeps_no_undriven_hop`, `test_a_save_still_running_at_the_end_leaves_no_number_and_no_port`); `services/execution/tests/test_joins_of_the_run_history.py` (`test_a_join_on_no_allocation_is_settled_after_the_upgrade_and_the_end`, `test_a_claimed_join_of_a_live_reservation_is_joined_after_the_upgrade`); `services/execution/tests/test_joins_of_the_run_history_live_pg.py` (`test_a_join_on_no_allocation_is_settled_after_the_upgrade_and_the_end`, `test_a_claimed_join_of_a_live_reservation_is_joined_after_the_upgrade`); `tests/integration/test_an_ended_reservation_owes_nothing.py` (`test_the_tick_settles_what_a_cut_off_pass_left_of_an_ended_reservation`); `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_a_build_row_with_a_pinned_reason_is_not_release_driven`); `services/execution/tests/test_frozen_wiring_settles.py` (`test_a_build_reached_after_the_freeze_is_not_driven`); `services/execution/tests/test_a_refused_number_stops_only_its_own_joins.py` (`test_a_join_never_started_when_its_reservation_ended_keeps_the_allocation_it_had`)

**Out of scope.** Reservations' status gate on the proxy (`reservations.md`,
RES-FORK-18).

### 8.14 Keeping two retry channels off the same row

**What it does.** The automatic retry and the owner's Retry button never send the same
command to a switch at the same time: whichever reaches a row first holds it for as long
as its claim lasts (a few minutes, renewed between the calls of a switch with many routes),
and the other skips it.

**Surfaces.** `services/execution/app/services/wiring_claim.py`; the claim calls in
`_apply_one_port_action`, `_apply_one_vlan_action`, and `_apply_l3_adjacency`. The stamp
transitions are WIRE-CLAIM-1 to WIRE-CLAIM-3 and WIRE-CLAIM-13.

**Rules.**

- **WIRE-CLAIM-4.** A retried row is claimed immediately before its own driver call (an
  L3 pin once, before its switch's login), never at selection. In every pass, a save and the
  terminal teardown included, the write that starts a change claims its row (WIRE-STEP-1,
  WIRE-L2-9). The reconcile also holds the stale rows it parks itself, through the park's hold,
  from the row's own step until that row's removal is started, and the teardown the rows it
  parked and has not reached (WIRE-STALE-1 to WIRE-STALE-3, WIRE-TEARDOWN-6, #1823). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_one_port_action`, `_apply_one_vlan_action`, `_apply_l3_adjacency`); `services/execution/app/services/wiring_claim.py` (`WiringRowClaims`) \
  Pinned by: `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_a_row_selected_before_it_was_claimed_loses_the_drive_time_cas`); `services/execution/tests/test_wiring_claim.py` (`test_claim_of_none_row_id_is_always_granted`)
- **WIRE-CLAIM-5.** A row whose claim is lost gets no execution run, no driver call, and
  no ledger write in that pass. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_one_port_action`, `_apply_one_vlan_action`, `_apply_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_l1_row_is_driven_exactly_once_across_both_channels`, `test_l2_row_is_driven_exactly_once_across_both_channels`, `test_l3_pin_is_driven_exactly_once_across_both_channels`, `test_the_manual_channel_reports_in_progress_when_the_tick_wins`)
- **WIRE-CLAIM-6.** A pass that reaches a row it already holds, in the direction it
  claimed it for, keeps its claim with no write; reached in the other direction, the
  row is refused into `wrong_direction` with no write and its stamp stays (#1496). The
  row's current `intended` is not re-read for a held row. \
  Enforced in: `services/execution/app/services/wiring_claim.py` (`WiringRowClaims`) \
  Pinned by: `services/execution/tests/test_wiring_claim.py` (`test_claim_is_idempotent_within_one_pass`); `services/execution/tests/test_wiring_claim_direction.py` (`test_a_held_row_reached_in_the_other_direction_is_refused_without_a_write`)
- **WIRE-CLAIM-7.** Only the retry-only reads filter out claimed rows; the
  per-reservation FAILED reads, shared by the reconcile's stale settlement and the manual
  retry's report, return every FAILED row. \
  Enforced in: `services/execution/app/services/wiring_claim.py` (`unclaimed`, `claimable_row_ids`); `services/execution/app/services/l1_assignment_service.py` (`failed_assignments_for_reservation`) \
  Pinned by: `services/execution/tests/test_wiring_claim.py` (`test_claimable_row_ids_answers_only_the_free_rows`, `test_manual_retry_reports_in_progress_for_a_row_the_tick_holds`)
- **WIRE-CLAIM-8.** No failure write and no settle a retry pass (tick or manual) makes
  changes or frees a wiring row another pass holds, and holding is judged by the
  database (WIRE-CLAIM-9). The pass hands its `WiringRowClaims` ledger to each such
  write, and `claim_write_clauses` gives the condition: the row's `claimed_until` equals
  this pass's stamp for it, or, for a row this pass does not hold, is null or in the
  past. The failure writes by row id (`record_l1_failed`, `record_l2_failed`,
  `record_route_failed` given `row_id`) add that condition to their own `UPDATE`, so it
  costs no extra query. The settles a pass makes on rows it loaded but never claimed
  run inside `write_guard`, which first selects the row `FOR UPDATE` under the same
  condition in the writer's transaction (one extra short select) and commits on exit,
  releasing the lock even when nothing was written: the stale-build parks, the L1 and
  L2 supersession releases (the check made at a row's own call runs in it too, under the
  claim the pass just took), the settlement of a pending join beside an ACTIVE row
  (WIRE-L2-8), the L2 nil-allocation release, and the L3 unapplied-pin release. The record of a refused VLAN allocation (WIRE-RETRY-8), a failure write by row
  id, runs inside `write_guard` too, to compare the row with what the pass read. A refused write changes nothing on the row (`status`, `intended`,
  `attempts`, `last_error`, and `claimed_until` stay as they were) and adds the row to
  the ledger's `lost`. The pass's read-back reports each row by its status first: an
  ACTIVE row reads `reconnected` and a RELEASED row `released` (also when the write was
  refused because the row had left FAILED), a FAILED row in `lost` reads `in_progress`,
  any other FAILED row reads `still_failed` (a row whose claim was refused for its
  direction is in `wrong_direction`, not `lost`, WIRE-CLAIM-1), and a row that was
  deleted is left out of the report. One write is wider: the L3
  holder's failure write after a switch whose route calls partly failed also lands when
  the row's claim is null or in the past (`holder_or_unclaimed`), because those calls
  may have configured routes only that write records (#1001); it is refused only while
  another retry pass holds a live claim. Limits: a holder's success
  flips after its drive on L1 and L2 (`record_l1_connect`, `record_l2_membership_active`)
  do not compare the claim, as before #1479, so a holder
  whose claim was taken over still records its success (issue #1481), but on L2 a
  join's flip of the pass's own row requires the row to still intend the join
  (WIRE-LEDGER-2), which compares the direction; on L3 a success is recorded only under
  the pass's own stamp (WIRE-CLAIM-13); a release after a removal
  leaves a row another pass has claimed since to that pass, on every layer; and no ACTIVE row is ever held, since a claim is taken only on
  a FAILED row and every flip out of FAILED clears it (#1479). \
  Enforced in: `services/execution/app/services/wiring_claim.py` (`claim_write_clauses`, `write_guard`); `services/execution/app/services/l1_assignment_service.py` (`record_l1_failed`); `services/execution/app/services/l2_membership_service.py` (`record_l2_failed`); `services/execution/app/services/route_service.py` (`record_route_failed`); `services/execution/app/services/wiring_retry_service.py` (`_reattempt_rows`, `_reattempt_l2_rows`, `_reattempt_l3_rows`); `services/execution/app/services/nats_consumer.py` (`_apply_l3_adjacency`) \
  Pinned by: `services/execution/tests/test_wiring_claim.py` (`test_failure_write_on_a_row_this_pass_holds_is_written`, `test_failure_write_on_a_row_another_pass_holds_changes_nothing`, `test_failure_write_on_an_unclaimed_row_is_written`, `test_failure_write_on_an_expired_claim_is_written`, `test_a_pass_whose_switch_load_fails_reports_a_held_row_in_progress`, `test_a_stale_build_park_skips_a_row_another_pass_holds`, `test_a_supersession_settle_skips_a_row_another_pass_holds`, `test_the_l2_nil_allocation_release_skips_a_row_another_pass_holds`, `test_the_l3_unapplied_pin_release_skips_a_row_another_pass_holds`, `test_write_guard_does_nothing_without_a_ledger`, `test_write_guard_ends_its_transaction_and_rolls_back_on_an_error`, `test_an_l1_holder_whose_claim_is_gone_records_its_success`, `test_an_l3_holder_whose_claim_is_gone_records_no_success`, `test_an_l3_holder_whose_claim_is_gone_records_what_may_be_installed`, `test_l1_key_upsert_failure_write_clears_an_ended_claim`, `test_l1_stale_build_park_clears_the_claim`); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_a_load_failure_from_an_early_pass_must_not_rewrite_a_held_row`, `test_a_login_failure_from_an_early_pass_must_not_free_a_held_row`, `test_a_stale_tick_cannot_park_a_row_the_manual_channel_is_driving`, `test_teardown_during_a_held_l3_provision_leaves_its_routes_recorded_for_removal`, `test_a_reconcile_failure_write_during_a_held_l1_connect_leaves_the_row_to_it`, `test_the_record_releases_the_row_lock_when_it_writes_nothing`)
- **WIRE-CLAIM-9.** Whether a pass still holds a row is judged by the database, not by
  the pass's memory: `WiringRowClaims.claim` records in `held` the exact
  `claimed_until` stamp it wrote, and the pass's later failure writes to that row
  require the row to still carry that stamp. A holder whose claim expired and was taken
  over by another pass, or whose claim a writer that does not claim cleared, is refused
  like any other pass (the refusal keeps the direction the other writer set and drops
  only this holder's attempt count and error text; a login or load failure changed
  nothing on the device, while an L1 or L2 call that timed out may still have landed,
  which the other writer's record already covers), except for the L3 partial-failure write of
  WIRE-CLAIM-8; a holder whose expired claim nobody took over still writes. The stamp
  round-trips exactly through Postgres `timestamptz` (microseconds and time zone). The
  holder's success and release flips do not consult the stamp, but for an L2 release
  (WIRE-CLAIM-8 limits). A
  superseded holder still makes the driver calls it had started: one row call on L1 and
  L2, and on L3 the rest of the switch's route sequence and its logout. \
  Enforced in: `services/execution/app/services/wiring_claim.py` (`WiringRowClaims`, `claim_write_clauses`) \
  Pinned by: `services/execution/tests/test_wiring_claim.py` (`test_a_superseded_holder_cannot_record_a_failure`, `test_a_holder_whose_expired_claim_nobody_took_still_writes`, `test_an_l1_holder_whose_claim_was_taken_over_during_its_call`, `test_a_removal_whose_claim_was_taken_over_during_its_call_is_not_recorded`, `test_an_l1_holder_whose_claim_is_gone_records_no_failure`); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_the_claim_stamp_round_trips_and_decides_who_holds_on_postgres`)
- **WIRE-CLAIM-10.** A retry pass's failure write by row id on a row it does not hold
  writes only where its direction is admitted, the WIRE-CLAIM-1 compare in the write's
  own `UPDATE`: the row still intends the direction the failure records, or the
  failure is a release and the reservation is frozen (#1496). These are the writes a
  pass makes before any per-row claim, on a row it planned from an older read, so the
  row may have been parked since: on L1 and on L2, in both directions, the switch
  read, the template read, the driver load, and the login, plus on L2 the
  create_vlan pre-pass and the re-allocation of a nil-allocation row; on L3 the switch
  read, the template read, and the driver load, the retry's drive-gate refusal, and the
  route-limit refusal (WIRE-L3-20) (an L3 login failure comes after the pin's claim). For a build-planned L1 or L2 row the
  apply's switch read answers from the pass's memoized revalidation read, so its
  switch-not-found write cannot follow a park in this window; a release-planned row is
  not revalidated, so its switch read can be fresh. Each value is written as
  `CASE WHEN admitted THEN value ELSE column END` and the write returns `intended`,
  which tells an admitted write from a refused one in the same statement. A refused
  write is rolled back before the writer returns, and that rollback is what leaves
  every value as it was; the CASE on the columns other than `intended` is a second line
  that no test can tell apart while the rollback is there. The writer returns None and
  adds the row to `wrong_direction`, not `lost` (with no ledger, `claims` None, a
  refused write is recorded nowhere and logs nothing, a known gap; no retry caller
  passes a row id without a ledger). The park it would have undone stands, and a later
  retry releases the row, on an active and a frozen reservation alike. A release
  failure write admitted on a frozen reservation records the pass's own routes (L3) or
  allocation (L2), so content a non-comparing writer added in the window leaves the
  record, as before #1496 (the WIRE-CLAIM-1 stale-content limit). A write on a row the pass holds takes no direction compare (its
  claim compared it; WIRE-CLAIM-8 and WIRE-CLAIM-9 still decide whether it lands), and
  the key-based writes (no row id, the reconcile's) take no direction compare; on a
  frozen reservation they, and an L1 or L2 write on a held row, record a build failure as a
  pending release instead (WIRE-LEDGER-17), so a late one leaves a park in place too. \
  Enforced in: `services/execution/app/services/wiring_claim.py` (`direction_admits`, `direction_guarded_values`); `services/execution/app/services/l1_assignment_service.py` (`_record_l1_failed_for_row`); `services/execution/app/services/l2_membership_service.py` (`_record_l2_failed_for_row`); `services/execution/app/services/route_service.py` (`_record_route_failed_for_row`) \
  Pinned by: `services/execution/tests/test_wiring_claim_direction.py` (`test_a_failure_recorded_before_the_claim_does_not_undo_a_park`, `test_a_teardown_park_survives_a_provision_load_failure_on_a_frozen_reservation`, `test_a_failure_write_on_a_row_the_pass_does_not_hold_compares_the_direction`, `test_a_failure_write_on_a_row_the_pass_holds_takes_no_direction_compare`, `test_a_refused_failure_write_is_rolled_back_in_the_callers_session`, `test_a_frozen_join_on_the_nil_row_survives_the_reallocation_failure`, `test_a_removal_that_failed_before_its_claim_keeps_the_pin_s_own_routes`); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_a_refused_failure_write_is_rolled_back_on_postgres`)
- **WIRE-CLAIM-11.** The wiring_changed reconcile and a retry pass never drive one line at the
  same time (issue #2283 on L1, #2528 and #2529 on L2, #2593 on L3). The reconcile compares the
  fork's whole set with the ledger, so it meets rows its version did not change. Every drive of
  either pass is under a claim on the line's row from before its call (WIRE-STEP-1), and a row
  under a live claim is left as it is (WIRE-STEP-2): the reconcile drives and writes nothing for
  it. When the holder builds what the fork asks for, the version is stamped: the holder does the
  pass's work, and its failure stays with the retry channels. When it drives the line to
  something else, the pass does everything else and then raises `WiringPairHeld` before its stamp
  (WIRE-ORDER-10), so the event is applied again once the holder is done. Each delivery repeats
  the pass, so a line that keeps failing beside it spends three attempts at each. A claim can
  outlast the five deliveries; the lag sweep then applies the version, and with the retry channel
  off the next Commit does. \
  Enforced in: `services/execution/app/services/wiring_step.py` (`_may_take`, `_may_take_pin`); `services/execution/app/services/nats_consumer.py` (`_apply_wiring_changed`, `WiringPairHeld`); `services/execution/app/services/wiring_claim.py` (`ParkHolds`, `held_by_another_pass`) \
  Pinned by: `services/execution/tests/test_l1_pass_beside_other_rows.py` (`test_a_wanted_pair_a_retry_is_connecting_is_left_to_it`, `test_a_pair_a_retry_drives_the_other_way_defers_the_version`, `test_a_pair_the_pass_connects_is_held_from_the_retry_channels`, `test_a_hold_is_cleared_when_the_pass_ends_inside_the_connect`); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py` (`test_a_wanted_pair_is_connected_once_by_the_reconcile_or_a_retry`, `test_a_pair_a_retry_drives_the_other_way_is_put_right_by_the_redelivery`); `services/execution/tests/test_every_change_is_recorded_before_it_is_driven.py` (`test_another_pass_beside_the_call`, `test_a_save_beside_a_provision_of_other_routes_is_applied_again`)
- **WIRE-CLAIM-12.** A retry pass writes no judgment on a row that was written since the pass
  read the row (#2577). Every row of the three ledgers has a `revision`, a count that every
  `UPDATE` of the service raises by one, an ORM flush and a statement alike (the column's
  `onupdate`), so no writer names it. Only raw SQL or an upsert would leave it out, and no
  writer of the ledgers is either. The pass reads its rows first
  and the fork after them; a save made in between read a newer fork, and the failure it wrote
  is then the only record that the link is wanted. The status, the attempts, and the reason
  cannot tell: a build that failed, was dropped, and was put back can hold the very values it
  had. So each settle that rests on what the pass read since goes through one function,
  `settle_guard`, which is `write_guard` (WIRE-CLAIM-8) with one condition more, in the same
  statement: the row has the revision the pass loaded. These settles are the park of a build
  whose key the fork no longer has, on every layer (WIRE-RETRY-6), the release of an L2 join
  with no number and of an L3 pin with no route, the record of a refused VLAN number
  (WIRE-VLAN-3), and the supersession releases of L1 and L2 (WIRE-LEDGER-16). A row written
  since is left as it is, one line is logged with the action `wiring_row_written_since_read`,
  and it is neither `lost` nor of the wrong direction: it reads back by its status, and a later
  pass judges it with what it reads then. A claim that was taken and given back, and one that
  was refused, raise the number too, which costs such a row one pass. \
  In both orders of the two writes the save's stands: a settle that came first is written over
  by the save's failure (WIRE-LEDGER-6). Execution migration 0038 adds the column with 0 on
  every row; no answer of the service shows it, and the token of a settle by hand leaves it out
  (WIRE-RETRY-28), since a claim raises it and changes nothing the admin checked. \
  Enforced in: `services/execution/app/services/wiring_claim.py` (`settle_guard`, `write_guard`); `services/execution/app/models/row_revision.py` (`RowRevision`); `services/execution/app/services/wiring_retry_service.py` (`_reattempt_rows`, `_reattempt_l2_rows`, `_settle_unwanted_join`, `_reattempt_l3_rows`); `services/execution/app/services/l2_join_numbers.py` (`record_refused_join`); `services/execution/migrations/versions/0038_wiring_rows_count_their_writes.py` (`upgrade`) \
  Pinned by: `services/execution/tests/test_a_row_written_since_a_retry_read_it.py` (`test_a_build_a_newer_save_still_wants_stays_a_build`, `test_a_build_no_newer_save_wrote_is_settled`, `test_a_pin_with_no_routes_a_newer_save_wrote_is_not_released`, `test_a_removal_written_since_is_not_judged_superseded`, `test_a_settle_is_refused_after_any_write`, `test_a_row_another_pass_holds_is_lost_as_before`, `test_no_answer_of_the_service_shows_the_revision`); `services/execution/tests/test_a_row_written_since_a_retry_read_it_live_pg.py` (`test_a_build_a_newer_save_still_wants_stays_a_build`, `test_the_save_s_failure_stands_in_both_orders`, `test_the_migration_adds_the_number_to_rows_that_are_there`); `services/execution/tests/test_a_refused_number_stops_only_its_own_joins.py` (`test_a_tick_that_read_an_older_fork_leaves_the_refused_port_a_join`)
- **WIRE-CLAIM-13.** The claim on an L3 pin lasts the three-action budget (`claim_budget()`, 5
  minutes at the defaults) from its start or from its last renewal, whatever the number of routes,
  and so does a hold that the teardown or the reconcile's stale park writes on one. So a pass
  that no longer runs keeps a pin for at most that time, and the next tick then drives it. \
  The pass that drives the pin asks `keep_l3_step` before the login, before each route call,
  before the logout, and before its record. While at least `l3_call_margin` is left of the claim,
  nothing is read or written. With less, the claim is renewed to now plus the budget, by one
  compare-and-swap `UPDATE` on the stamp the pass last wrote (`WiringRowClaims.renew`). The margin
  is two calls' worst case, or one call's and the 60 seconds its result is tried for
  (CFG-EXEC-25) when that is longer, each call with an allowance of 1 second for the time outside
  its timers: 183.2 seconds at the defaults. So the claim never ends under a call that keeps to
  its timeouts, a drive that ends within 116 seconds renews nothing, and a drive renews at most
  once for each of its calls and once for its record. A pass cannot renew while it waits for a
  call: the call's own timeout bounds that. \
  A renewal that finds another stamp, or none, has lost the pin. The pass starts no further call,
  the logout included, records no outcome, and logs one WARNING, `l3_pin_claim_lost`; so does one
  whose pin has another stamp when it records a success (`held` of `record_route_active`, read
  under the pin's row lock). Then a save is applied again (WIRE-STEP-2), and a retry reports the
  row `in_progress`. The pass that took the pin over read on it every route of the drive
  (WIRE-STEP-1). When that pass has released the pin already, the routes the first pass had asked the switch to configure are recorded as a `FAILED`
  pin intended `RELEASED` (`owe_routes_of_a_lost_drive`), since its last call may have landed after
  the removal. A claim past its end that nobody has taken is renewed like any other. \
  One clock judges every claim and dates every stamp and renewal: the UTC clock of the host
  execution runs on. Replicas on several hosts need clocks that agree to within the margin
  without one call's worst case, 91.6 seconds at the defaults (section 13). \
  Enforced in: `services/execution/app/services/wiring_claim.py` (`l3_call_margin`, `claim_left`, `WiringRowClaims`, `ParkHolds`, `renew`); `services/execution/app/services/wiring_step.py` (`keep_l3_step`, `lose_l3_step`, `start_l3_step`); `services/execution/app/services/nats_consumer.py` (`_drive_l3_switch`, `_keep_l3_pins`); `services/execution/app/services/route_service.py` (`record_route_active`, `owe_routes_of_a_lost_drive`, `park_stale_route_build`) \
  Pinned by: `services/execution/tests/test_a_route_drive_renews_its_claim.py` (`test_a_pass_cut_off_after_its_first_route_frees_the_pin_after_one_claim`, `test_a_slow_pass_cut_off_later_frees_the_pin_as_soon`, `test_a_drive_of_quick_calls_renews_nothing`, `test_the_claim_of_a_live_slow_pass_never_ends`, `test_random_histories_on_the_clock`, `test_another_pass_beside_a_renewal_of_a_retry`, `test_the_end_of_the_reservation_beside_a_renewal_of_a_save`, `test_a_save_that_lost_its_claim_stops_and_is_applied_again`, `test_a_lost_delta_owes_what_it_configured_and_not_what_it_removed`, `test_a_retry_that_lost_its_claim_says_in_progress`, `test_a_pass_that_lost_its_claim_after_the_last_check_records_nothing`, `test_a_renewal_the_database_refuses_stops_the_pass`, `test_the_margin_decides_to_the_microsecond_whether_a_claim_is_renewed`, `test_a_claim_past_its_end_is_renewed_while_nobody_has_taken_it`, `test_a_renewal_writes_only_over_its_own_stamp`, `test_a_renewal_writes_only_its_own_row`, `test_a_success_is_recorded_under_the_claim_of_its_own_row`, `test_the_routes_of_a_lost_drive_are_owed_only_when_no_pin_names_them`); `services/execution/tests/test_a_route_drive_renews_its_claim_live_pg.py` (`test_a_renewal_and_another_writer_one_after_the_other`, `test_a_renewal_and_another_writer_at_the_end_of_the_claim`, `test_nobody_writes_the_pin_between_the_check_of_a_record_and_its_write`, `test_whole_passes_at_the_same_moment`); `services/execution/tests/test_wiring_claim.py` (`test_the_margin_an_l3_holder_keeps_at_the_defaults`, `test_the_l3_margin_covers_a_call_and_its_result_and_is_shorter_than_a_claim`, `test_an_l3_pins_claim_is_still_held_when_its_last_driver_action_finishes`, `test_with_pip_install_on_an_l3_pins_claim_outlives_one_install_per_action`, `test_a_raised_driver_timeout_still_keeps_an_l3_pins_claim_through_its_drive`, `test_an_l3_claim_ends_after_one_rows_budget_whatever_its_routes`, `test_an_l3_pins_claim_outlives_its_drive_with_overhead_just_under_the_allowance`, `test_known_limit_one_call_that_outlives_the_margin_lets_a_rival_claim`); `services/execution/tests/test_wiring_pass_park_holds.py` (`test_a_teardown_that_dies_on_a_switch_leaves_the_rows_ahead_held_one_switch_walk`, `test_a_teardown_slower_than_a_row_budget_per_switch_still_holds_the_last_row`, `test_the_pins_after_a_switch_of_many_routes_stay_held`)

**Out of scope.** The L2 `create_vlan` pre-pass of a retry runs before any row claim (see
section 13).

### 8.15 Wiring status

**What it does.** The reservation's Wiring tab lists every cross-connect, VLAN
membership, and route set the reservation has had, with its state, the reason for any
failure, and a Retry button while the reservation is active.

**Surfaces.** User interface
`frontend/src/components/reservations/ReservationWiringTab.tsx`,
`frontend/src/api/reservations.ts`, and `frontend/src/lib/statusPolling.ts`; internal route
`GET /internal/reservations/{reservation_id}/wiring-status`, reached through
reservations' proxy.

**Rules.**

- **WIRE-STATUS-1.** The status answer lists every row of the reservation in all three
  ledgers, every status, L1 then L2 then L3 and each oldest first (`created_at`, which a
  connect renews on a FAILED L1 row, WIRE-LEDGER-2), with its layer, status,
  intended, attempts, `last_error`, and `retryable` (FAILED without a pinned reason), plus
  `last_applied_fork_version` and `frozen`. Each row also carries `in_progress`, true while it
  is `FAILED` under a live claim: a pass is asking the switch for the row's change, in the
  direction of `intended`, or is about to, and its result is not recorded yet (WIRE-STEP-1). A
  switch that still lacks the VLAN has a row that is in no ledger (WIRE-STATUS-15). \
  Enforced in: `services/execution/app/routers/executions.py` (`internal_wiring_status`, `WiringConnectionStatus`) \
  Pinned by: `services/execution/tests/test_router_wiring_endpoints.py` (`test_wiring_status_shape_includes_state_and_retryable`, `test_wiring_status_layered_l2_and_l3_rows`); `services/execution/tests/test_l1_assignment_service.py` (`test_all_assignments_returns_every_status_oldest_first`); `services/execution/tests/test_wiring_status_switch_names.py` (`test_a_row_is_in_progress_while_its_change_is_being_driven`)
- **WIRE-STATUS-2.** An L2 row reports its allocation's VLAN number, or null when the
  allocation is the nil placeholder or unknown; an L3 row reports `route_count`, the
  length of its stored routes. \
  Enforced in: `services/execution/app/routers/executions.py` (`internal_wiring_status`) \
  Pinned by: `services/execution/tests/test_router_wiring_endpoints.py` (`test_wiring_status_l2_unresolvable_allocation_reports_null_vlan`, `test_wiring_status_l3_route_count_reflects_applied_set_after_a_delta`)
- **WIRE-STATUS-3.** A reservation with no rows and no state row answers an empty list,
  a null version, and `frozen` false. \
  Enforced in: `services/execution/app/routers/executions.py` (`internal_wiring_status`) \
  Pinned by: `services/execution/tests/test_router_wiring_endpoints.py` (`test_wiring_status_empty_case`)
- **WIRE-STATUS-4.** The tab groups rows into L1, L2, and L3 sections (a row without a
  layer counts as L1), shows the frozen marker and a release-pending marker on a FAILED
  row intended `RELEASED`, shows a re-save hint instead of Retry on a non-retryable row
  while the wiring is not frozen, and offers Retry only on an ACTIVE reservation with a
  retryable FAILED row. Once the wiring is frozen, a FAILED row that is not retryable or is
  intended `ACTIVE` (HERD builds nothing then, whatever the reason) says instead that an admin
  can settle it after checking the switch by hand (WIRE-RETRY-27). On a row intended
  `RELEASED`, and on no other, it adds that an admin can drive a removal again once its broken
  driver package, missing template, or withheld field data is fixed (WIRE-RETRY-21); a removal
  with a retryable reason shows no hint. That is so at the attempts cap too, which the answer
  does not carry and past which only a manual retry drives the row. The hint says that it
  holds once HERD has finished releasing the wiring, since the tab cannot tell when the
  teardown is done. The tab has no control for either step. A row that is `in_progress` reads
  `CONNECTING`, or `DISCONNECTING` when it is intended `RELEASED`, with a line that says what the
  switch is being asked for (for a port that joins, `Adding this port to the VLAN on the
  switch.`), in place of its status, its reason, and any hint, and counts neither as failed nor
  for Retry. \
  Enforced in: `frontend/src/components/reservations/ReservationWiringTab.tsx` (`ReservationWiringTab`) \
  Pinned by: `frontend/src/test/components/ReservationWiringTab.test.tsx` (`groups layered rows into L1/L2/L3 sections with layer-specific detail`, `treats a row without a layer tag as L1 (pre-phase-8 backend tolerance)`, `shows the frozen marker when the wiring state is frozen`, `a FAILED row intended RELEASED shows the release-pending marker`, `a not_retryable FAILED row shows the re-save recovery hint and no retry button`, `a retryable failed row of a live reservation shows no re-save hint`, `%s names the admin's step and not a re-save`, `a removal with a retryable reason shows no hint, whatever its attempts`, `ACTIVE reservation with a retryable FAILED row shows the Retry button and last_error`, `an ended reservation renders read-only (no retry button) even with a retryable FAILED row`); `frontend/src/test/components/ReservationWiringTab.test.tsx` (`reads as connecting, with its VLAN, and not as failed`, `counts and offers to retry only the row that did fail`, `a port a switch is still being asked for reads as connecting, with no hint`); `tests/e2e/test_wiring_joining_port_playwright.py` (`test_a_port_being_joined_reads_connecting_until_the_switch_answers`)
- **WIRE-STATUS-5.** Both internal routes answer 403 to a missing or wrong
  `X-Internal-Token`. \
  Enforced in: `services/execution/app/routers/executions.py` (`_require_internal_token`) \
  Pinned by: `services/execution/tests/test_router_wiring_endpoints.py` (`test_wiring_status_requires_internal_token`, `test_wiring_retry_requires_internal_token`)
- **WIRE-STATUS-6.** Both internal routes answer 500 when `INTERNAL_API_TOKEN` is not
  configured. \
  Enforced in: `services/execution/app/routers/executions.py` (`_require_internal_token`) \
  Pinned by: none
- **WIRE-STATUS-7.** A replica with `EXECUTION_POLLER_ONLY=true` mounts neither internal
  route. \
  Enforced in: `services/execution/app/main.py` (`mount_api_routers`) \
  Pinned by: `services/execution/tests/test_health_scheduler_scale.py` (`test_mount_api_routers_poller_only_mounts_nothing`)
- **WIRE-STATUS-8.** After a retry the tab shows a summary counting every outcome kind
  and refreshes the list; a failed retry shows the error detail. \
  Enforced in: `frontend/src/api/reservations.ts` (`summarizeWiringRetry`, `useRetryReservationWiring`) \
  Pinned by: `frontend/src/test/api/reservationWiring.test.tsx` (`summarizeWiringRetry tallies every outcome kind so the parts sum to results.length`, `useRetryReservationWiring toasts a success summary and invalidates the panel query`, `useRetryReservationWiring toasts the error detail on failure`); `tests/e2e/test_wiring_failed_row_playwright.py` (`test_wiring_tab_failed_row_and_retry`); `tests/e2e/test_wiring_layered_playwright.py` (`test_wiring_tab_layered_l2_membership_retry_and_release`)

- **WIRE-STATUS-9.** While the tab is open it re-reads the status every 4 seconds as long
  as wiring is in flight, and stops once it is not and after a failed read (issue #1331).
  Wiring is in flight when the reservation is (`reservations.md`, RES-LIST-13), judged
  only on the detail modal's live read, which the modal makes for the owner and for an
  admin or superadmin (`reservations.md`, RES-VIEW-4, issue #2164; for a regular user who
  does not own it the reservation never counts), when a row's status is not `ACTIVE`,
  `RELEASED`, or `FAILED` (a status this build does not know polls), when a row is
  `in_progress` (WIRE-STATUS-1), or, on wiring that is not frozen, when the newest version
  of the fork, read once for an `ACTIVE` reservation with a topology and only by its owner
  or an admin (the route answers no one else, `reservations.md`, RES-FORK-4), is greater
  than `last_applied_fork_version` (a null counts as 0), since WIRE-ORDER-10 stamps a
  version only once its apply has run. Any other `FAILED` row counts at rest, as #1331's
  acceptance lists it: the background retry reattempts such a row once a minute up to an
  attempt limit the browser cannot see. Once all of the work in flight has been in flight
  for more than 15 minutes, the tab re-reads every 30 seconds instead (`reservations.md`,
  RES-LIST-14). The reservation's part is dated as RES-LIST-13 says; a pending apply from
  the newest fork version's `created_at` (recent when that is not known); a row carries no
  timestamp for its status, so rows in flight are dated from the first answer the open tab
  got that showed them so, a memory that survives refetches and resets when the rows come to
  rest or the tab shows another reservation. A saved version execution never stamps (its
  event dead-lettered) keeps an open tab polling, every 30 seconds once it is more than 15
  minutes old. \
  Enforced in: `frontend/src/components/reservations/ReservationWiringTab.tsx` (`ReservationWiringTab`); `frontend/src/components/reservations/ReservationDetailModal.tsx` (`ReservationDetailModal`); `frontend/src/api/reservations.ts` (`useReservationWiringStatus`); `frontend/src/lib/statusPolling.ts` (`WIRING_ROW_STATUSES_AT_REST`, `wiringInFlight`, `wiringInFlightSince`, `wiringRowsInFlight`, `wiringApplyPending`, `FirstSeenInFlight`, `pollWhileInFlight`, `statusPollInterval`) \
  Pinned by: `frontend/src/test/api/reservationPolling.test.tsx` (`refetches while a row has a status it does not know, and stops once every row is at rest`, `does not poll when every row is ACTIVE, RELEASED, or FAILED and nothing else is in flight`, `polls while the reservation is in flight even with every row at rest`, `polls until execution has applied the newest saved fork version`, `stops polling when a fetch fails, instead of looping on the error`, `never polls without a poll context`, `slows the Wiring rows once they have been seen in flight past the threshold, across refetches`, `dates the Wiring rows afresh for another reservation`); `frontend/src/test/lib/statusPolling.test.ts` (`holds exactly the three ledger statuses at rest`, `treats a row status it does not know as in flight`, `decides whether a fork apply is pending for %s`, `dates the Wiring tab's work from the most recent of its sources`, `remembers when it first saw something in flight, until it is at rest or the key changes`); `frontend/src/test/components/ReservationWiringTab.test.tsx` (`reads the fork of an ACTIVE reservation with a topology and passes its newest version`, `reads no fork for %s and says whether it is in flight`, `a status that does not refresh never counts the reservation in flight`, `reads no fork for a viewer who neither owns the reservation nor is an admin`, `reads the fork for a viewer with role %s who does not own the reservation`, `an ACTIVE reservation past its end is in flight (the sweep owes it completion)`); `frontend/src/test/components/ReservationDetailModal.test.tsx` (`does not poll the rows on a frozen copy for a viewer who does not own it`, `polls the rows while the owner's live read says PENDING_PROVISION`); `frontend/src/test/lib/statusPolling.test.ts` (`treats a FAILED row that is in progress as in flight, and one that is not as at rest`)
- **WIRE-STATUS-10.** A failed refresh keeps the rows already shown, under `Could not
  refresh wiring status.` with the reason and Retry; only a failed first load shows
  `Could not load wiring status.` with the reason and Retry (issue #1331). When the newest
  fork version could not be read (WIRE-STATUS-9), and no refusal says why, `Could not load
  the newest saved wiring.` stands above the rows with Retry, since a save made just now
  may not show in them. \
  Enforced in: `frontend/src/components/reservations/ReservationWiringTab.tsx` (`ReservationWiringTab`); `frontend/src/components/ui/LoadError.tsx` (`LoadErrorNotice`); `frontend/src/components/ui/ReadFailure.tsx` (`ReadFailure`) \
  Pinned by: `frontend/src/test/components/ReservationWiringTab.test.tsx` (`a failed refresh keeps the rows and says the refresh failed`, `a failed first load still shows the load failure`); `frontend/src/test/components/failedReadTable.test.tsx` (`%s: said with its reason, never as absent, and Retry brings it`)
- **WIRE-STATUS-11.** Every row of every layer carries `switch_name`, the name inventory
  holds for the row's switch, beside `switch_device_id` (issue #2139). The names come
  from ONE batched read per status answer, inventory's `POST /internal/devices/batch`
  with the internal token, naming each distinct switch once (more than 500 are asked
  500 at a time, one request after another); a status answer with no rows asks
  nothing. Only the name is taken from that answer, and a switch inventory does not
  return (deleted since) gets null. Reservations relays the field unchanged
  (RES-FORK-18), so the owner and an admin read it, and the owner reads the name of a
  switch their own device list does not show: by decision, the owner was promised the
  unit's name, which is what the row was always about; inventory's visibility rules do
  not change, and nothing else about the switch is answered. \
  Enforced in: `services/execution/app/routers/executions.py` (`internal_wiring_status`, `WiringConnectionStatus`); `services/execution/app/services/device_names.py` (`fetch_device_names`, `INVENTORY_BATCH_MAX_IDS`) \
  Pinned by: `services/execution/tests/test_wiring_status_switch_names.py` (`test_every_row_of_every_layer_carries_its_switch_name`, `test_the_row_shape_is_the_old_shape_plus_switch_name`, `test_a_switch_gone_from_inventory_answers_null_on_its_rows_only`, `test_an_empty_status_asks_inventory_nothing`, `test_the_route_asks_through_the_one_fetcher`, `test_names_come_from_one_internal_batch_read_of_the_distinct_ids`, `test_a_device_inventory_does_not_return_gets_no_name`, `test_a_device_the_read_did_not_ask_for_is_left_out`, `test_more_ids_than_one_batch_takes_are_asked_in_batches`); `services/reservations/tests/test_wiring_proxy_endpoints.py` (`test_status_relays_each_rows_switch_name_unchanged`); `tests/integration/test_wiring_status_switch_names.py` (`test_a_non_admin_owner_reads_the_switch_name_and_a_deleted_switch_reads_null`)
- **WIRE-STATUS-12.** The name read fails OPEN, by decision: a missing internal token, a
  transport error, any status other than 200, a body that is not a list of objects each
  with a UUID `id` and a non-empty string `name` (one bad item spoils the whole
  answer), or no answer within 5 seconds in all (`SWITCH_NAMES_DEADLINE_SECONDS`)
  leaves every row's `switch_name` null, and the status answer is still 200 with every
  other field as it was. One WARNING with `action` `wiring_switch_names_unavailable`
  names the failure by status, `read_json_body` reason, or exception class, never by
  inventory's body text. A name is a label no decision rests on, and the status read is
  how the owner sees what their wiring is doing, so a name that cannot be had must not
  cost them the rows. A device whose name is only white space (inventory's device name
  has a minimum length and is not stripped) gets null on its rows, as one deleted since
  does, and the other names still answer; any other name is passed on unchanged. The
  route closes its database session after its last database read and before the name
  read, so a slow inventory holds no pooled database connection while each poll waits
  for it. \
  Enforced in: `services/execution/app/services/device_names.py` (`fetch_device_names`, `_names_from_body`, `SWITCH_NAMES_DEADLINE_SECONDS`); `services/execution/app/routers/executions.py` (`internal_wiring_status`) \
  Pinned by: `services/execution/tests/test_wiring_status_switch_names.py` (`test_an_unusable_answer_gives_no_names_and_one_warning_without_body_text`, `test_a_name_of_only_white_space_is_no_name_and_the_others_still_answer`, `test_a_name_is_passed_on_exactly_as_inventory_holds_it`, `test_the_name_read_runs_with_no_database_transaction_open`, `test_one_bad_item_among_good_ones_gives_no_names`, `test_a_transport_error_gives_no_names`, `test_an_answer_past_the_deadline_gives_no_names`, `test_the_deadline_bounds_every_batch_together`, `test_no_internal_token_gives_no_names_and_asks_nothing`, `test_inventory_not_answering_usably_leaves_every_name_null_and_answers_200`, `test_inventory_unreachable_leaves_every_name_null_and_answers_200`)
- **WIRE-STATUS-13.** The tab heads each row with the row's `switch_name`; when that is
  null, absent, empty, or only white space, with the name from the viewer's device-name
  map (an admin's holds every device, a non-admin's no switch; a name there that is
  empty or only white space counts as none too); when neither has it, with `Switch name
  unavailable` in gray, whose tooltip is `Switch id <the full id>` for support. A name
  is shown as given, never trimmed. A failed row's reason (`last_error`) is shown with
  the row's own switch id left out of it (`L2 switch not found`), since the heading names
  the switch (`wiringErrorText`, issue #2152); the stored reason keeps it. No part of the
  row's switch id, and no part of the row's cable id, is text on the row. \
  Enforced in: `frontend/src/components/reservations/ReservationWiringTab.tsx` (`ReservationWiringTab`); `frontend/src/lib/deviceLabels.ts` (`wiringSwitchLabel`, `wiringErrorText`, `SWITCH_NAME_UNAVAILABLE_LABEL`) \
  Pinned by: `frontend/src/test/lib/deviceLabels.test.ts` (`takes the row's name first`, `takes the map's name when the row has none`, `treats an empty name on the row as none`, `treats a name of only white space as none, on the row and in the map`, `shows a name exactly as given, never trimmed`, `says the name is unavailable when neither has it`, `never answers any part of the id`); `frontend/src/test/components/ReservationWiringTab.test.tsx` (`a failed row's reason leaves out the switch's id, which the heading names (issue #2152)`, `a non-admin owner reads the row's switch name on every layer`, `the row's name is shown over the viewer's name map`, `an admin whose row came without a name reads it from the name map`, `with no name anywhere every layer's row says so in words, and the id is only in its tooltip`, `a server older than the field, with no map entry, says the name is unavailable`, `a named row carries no id tooltip`, `shows no part of the cable's id`); `tests/e2e/test_wiring_switch_name_playwright.py` (`test_a_regular_user_reads_the_switch_name_in_the_wiring_tab`)

- **WIRE-STATUS-14.** Every row carries `settle_token`, set on a `FAILED` row and null on
  any other, which an admin sends back to settle the row (WIRE-RETRY-28), and
  `settled_by_hand`, true only for a row the settle route released. A settled row's
  `last_error` holds the admin's user id and reason (WIRE-RETRY-27), so the reservation's
  owner reads both. The tab marks such a row `settled by hand` and shows that text, as text;
  a `RELEASED` row whose removal HERD drove, or that a migration settled, shows neither. \
  Enforced in: `services/execution/app/routers/executions.py` (`internal_wiring_status`, `_settle_fields`); `frontend/src/components/reservations/ReservationWiringTab.tsx` (`ReservationWiringTab`) \
  Pinned by: `services/execution/tests/test_admin_settles_a_wiring_row.py` (`test_the_status_answer_tells_a_settled_row_from_a_removed_one`, `test_a_failed_row_that_quotes_the_prefix_is_not_read_as_settled`); `frontend/src/test/components/ReservationWiringTab.test.tsx` (`a row settled by hand says so, with its text shown as text`, `a removed row that keeps a reason shows neither`); `tests/e2e/test_wiring_settled_by_hand_playwright.py` (`test_an_ended_reservation_names_the_admin_s_step_and_then_the_settled_row`)
- **WIRE-STATUS-15.** A switch that an allocation of the reservation names and its VLAN is not on
  has a row of its own in the status answer, after the membership rows, in layer `l2` with `port`
  null and the allocation's id and number, unless a port of the reservation waits for the VLAN there
  and its row says so (`owed_defines`, WIRE-VLAN-15). So while every port is `ACTIVE` and a switch
  between them lacks the VLAN, the tab does not read as wholly connected. It is `FAILED`, intended
  `ACTIVE`, with the attempts, the reason, and `retryable` of the owed create; it is `in_progress`
  while a pass asks the switch and before the first one has, so an ordinary save shows no failure
  for a switch it has not come to. Its id is the same in every answer, and its `settle_token` is
  null: the row is not stored, and is gone once the VLAN is there, the switch has left the path, or
  the reservation has ended. \
  The tab shows the row in the L2 section as `VLAN <n> on this switch`; in progress with `Creating
  the VLAN on the switch.`; and failed with its reason and the sentence that the switch is on the
  path between the reservation's ports and that HERD tries again a few times by itself, or, with a
  pinned reason, the re-save hint. It counts as failed and offers Retry as any row does
  (WIRE-STATUS-4). \
  Enforced in: `services/execution/app/routers/executions.py` (`_owed_define_row`, `internal_wiring_status`); `services/execution/app/services/vlan_define_retry.py` (`OwedDefine`, `owed_defines`); `frontend/src/components/reservations/ReservationWiringTab.tsx` (`ReservationWiringTab`) \
  Pinned by: `services/execution/tests/test_an_owed_vlan_is_created_without_a_save.py` (`test_a_create_that_failed_on_a_switch_between_is_made_without_a_save`, `test_a_create_that_was_never_asked_reads_as_in_progress_and_is_made`, `test_a_switch_where_a_port_waits_is_left_to_the_port_s_row`, `test_a_claimed_create_is_its_holder_s`, `test_nothing_is_created_for_a_reservation_that_ended`); `frontend/src/test/components/ReservationWiringTab.test.tsx` (`is failed beside joined ports, says what that means, and is retried`, `reads as connecting while the VLAN is created, and not as failed`, `says to save again when a retry does not help`, `a port that failed keeps its own line and no such hint`); `tests/integration/test_l2_reconcile.py` (`test_l2_vlan_refused_on_a_switch_between_is_created_without_a_save`); `tests/e2e/test_wiring_owed_vlan_playwright.py` (`test_the_wiring_tab_names_a_switch_that_lacks_the_vlan`)

**Out of scope.** Who may see the tab and the proxy's status gate (`reservations.md`,
RES-FORK-4, RES-FORK-18, RES-FORK-19).


### 8.16 Protected ports

**What it does.** A port at either end of a connection the lab marks `shared` (a trunk
many reservations use at once) is protected: wiring never adds it to a reservation's
VLAN, never cross-connects it, and removes HERD's own change from it only when its
wiring ledger says HERD made that change (ADR 0019 phase 1, BB-PROT-2 to BB-PROT-5).
Cabling decides which ports are protected; execution asks it before it drives a build.
Execution also answers cabling, before a connection is made shared, which of its ports
a wiring row still holds.

**Surfaces.** `clear_port_operation` and `PortClearance` in
`services/execution/app/services/protected_ports.py`; the read `fetch_protected_ports`
and `UpstreamReader.get_protected_ports` in
`services/execution/app/services/wiring/upstream.py`; `_run_driver_with_retry`,
`_apply_wiring_pairs`, `_apply_l2_memberships`, and `_derive_l2_memberships` in
`services/execution/app/services/nats_consumer.py`; `unreleased_port_holds` in
`services/execution/app/services/unreleased_ports.py`. The manual paths (`POST /execute`
and a run retry) are CFG-EXEC-19 to CFG-EXEC-21 in `device-configuration.md`.

**Rules.**

- **WIRE-PROT-1.** A wiring_changed pass reads the protected ports of every device its
  intended wires name in one
  `get_protected_ports` call right after the fork read, before any driver call; the
  layers below find them in the reader's memo, so a pass sends one request per 100
  devices. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_wiring_changed`, `_wire_device_ids`); `services/execution/app/services/wiring/upstream.py` (`get_protected_ports`, `PROTECTED_PORTS_BATCH`) \
  Pinned by: `services/execution/tests/test_protected_port_wiring.py` (`test_the_pass_reads_protected_ports_once_before_any_driver_call`, `test_the_pass_reads_the_protected_ports_of_the_intended_wires_alone`, `test_the_membership_walk_reads_protected_ports_once_for_its_switches`); `services/execution/tests/test_protected_ports.py` (`test_a_large_set_is_read_in_batches_of_one_hundred`, `test_the_reader_reads_each_device_once_and_covers_exactly_the_asked_set`)
- **WIRE-PROT-2.** The read fails closed: a transport error, any status but 200 (a 404
  included, so a cabling without the route defers wiring), or a body that does not hold
  exactly one entry, with a list of string port names, for each device asked raises
  `ProtectedPortsUnavailable`, a `TransientUpstreamError`. The wiring_changed event is
  nacked with nothing driven, written, or stamped, and no live row is released: an
  unanswered read is never taken as "nothing protected" nor as "protected". The pass's
  removals wait with its builds: they come from the fork's intended set, which cabling
  answers too, not from the ledger alone, so a pass whose fork read cabling answers but
  whose protected-port read it does not (a cabling older than the route, or the route
  failing) removes nothing either. The event is delivered again after 1, 5, 15, and 60
  seconds and dead-lettered at the fifth delivery (WIRE-CONSUME-10, WIRE-CONSUME-11).
  The retry channels do not perform the deferred removals (they select only FAILED
  rows, and the rows those removals would release are still `ACTIVE`); since issue
  #2107 the wiring lag sweep does, where at least one replica runs the retry channel
  (WIRE-LAG-1): once the version has been stored longer than the redelivery window
  (231 seconds at the defaults) and the reads answer again, its next tick runs the full
  reconcile, with no save or replay (WIRE-LAG-1 to WIRE-LAG-4). The same holds when the
  fork read itself fails. With the channel off on every replica the removals wait for a
  replay or the next save. Until then the reservation keeps the
  removed link wired and its Wiring tab shows it live, while cabling, which counts a
  port as claimed only while an active fork's connection names it, already lets another
  reservation claim the freed ports (section 8.17, out of scope). The terminal teardown
  never reads, so an ending reservation's removals never wait (WIRE-PROT-6). A failed
  read is not remembered. \
  Enforced in: `services/execution/app/services/wiring/upstream.py` (`fetch_protected_ports`, `_protected_ports_body`, `ProtectedPortsUnavailable`, `get_protected_ports`) \
  Pinned by: `services/execution/tests/test_protected_ports.py` (`test_any_status_but_200_fails_closed`, `test_a_transport_error_fails_closed`, `test_a_body_that_does_not_match_the_contract_fails_closed`, `test_one_failed_batch_fails_the_whole_read`, `test_the_reader_fails_closed_on_an_answer_missing_a_device`, `test_the_reader_remembers_nothing_from_a_failed_read`); `services/execution/tests/test_protected_port_wiring.py` (`test_a_cabling_outage_defers_the_pass_before_any_driver_call`, `test_a_cabling_outage_releases_nothing_that_is_live`, `test_the_membership_walk_fails_closed_when_cabling_gives_no_answer`); `services/execution/tests/test_wiring_lag_sweep.py` (`test_a_dead_lettered_removal_is_applied_by_the_sweep_once_cabling_answers`)
- **WIRE-PROT-3.** A protected port is never a VLAN member of a reservation, whatever
  device is at the far end of its hop (BB-PROT-2): the membership walk leaves it out, so
  no join is planned for it, while an ordinary port beside it joins as before. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_derive_l2_memberships`, `_wiring_port_decision`) \
  Pinned by: `services/execution/tests/test_protected_port_wiring.py` (`test_a_protected_port_is_never_a_member_whatever_is_at_the_far_end`, `test_the_pass_never_adds_a_protected_port_to_the_vlan`)
- **WIRE-PROT-4.** In the L1 apply (the reconcile and both retry channels), a
  `connect_ports` that names a protected port is not driven: before any
  switch is read or driver loaded it is dropped, and recorded FAILED intended `ACTIVE`,
  attempts 0, with the reason `recorded hop unresolvable: port <port> of switch <switch
  id> is protected`, unless its key already has a live row that still owes an undo, which
  is left exactly as it was: an `ACTIVE` row, a row intended `RELEASED`, or a FAILED
  intended-`ACTIVE` row with a retryable reason (a connect that may have landed). Such a
  row stays the teardown's (WIRE-TEARDOWN-6) or the release channels' to undo, and a
  retry tick that selects a FAILED one refuses it again at each run, with no driver call
  and no attempt counted; the refusal writes over only a FAILED intended-`ACTIVE` row with a pinned reason, a build
  that never reached a driver. The other builds go ahead, and a switch left with nothing
  to do loads no driver. The reason starts with `WIRING_UNRESOLVABLE_REASON`, so no
  retry channel drives the row (WIRE-RETRY-4), and neither the teardown nor a later save's
  stale settlement takes a pinned row (WIRE-STALE-1), so it stays FAILED and the
  unreleased-ports read reports its port held (WIRE-PROT-8). In phase 1 this cannot happen:
  cabling refuses to share a Layer 1 channel, so no Layer 1 switch port is protected.
  On L2 no caller plans a join on a protected port (WIRE-PROT-3); the L2 apply refuses
  one if it is handed one, under the same rule and with the reason `... of L2 switch
  <switch id> is protected`, as a second line of defence. In the L2 retry channel a
  FAILED join on a protected port is no longer an intended member, so it is parked stale
  (`build intent gone; pending release`, WIRE-RETRY-6), and a later release-direction
  pass drives its `remove_from_vlan` as a ledger undo (WIRE-PROT-6). A protected port
  therefore has no L2 row of its own, and the Wiring tab shows no membership for it and
  no reason why, as it shows none for a trunk between two Layer 2 switches. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_wiring_pairs`, `_apply_l2_memberships`, `_wiring_port_decision`, `wiring_protected_port_reason`, `_refusal_leaves_row`) \
  Pinned by: `services/execution/tests/test_protected_port_wiring.py` (`test_the_pass_refuses_a_cross_connect_on_a_protected_port_and_wires_the_rest`, `test_the_l2_apply_parks_an_add_on_a_protected_port_with_no_driver_call`, `test_the_l2_apply_joins_an_ordinary_port_beside_a_protected_one`, `test_a_retry_refuses_a_cross_connect_on_a_protected_port_and_the_teardown_undoes_it`, `test_an_l1_refusal_leaves_a_row_that_still_owes_an_undo`, `test_an_l2_refusal_leaves_a_row_that_still_owes_an_undo`, `test_a_retry_drives_a_cross_connect_on_an_ordinary_port`, `test_a_retry_never_adds_a_protected_port_to_a_vlan`)
- **WIRE-PROT-5.** A retry pass reads protected ports inside each reservation's
  build-intent check (WIRE-RETRY-7), for the switches of its L1 build rows and, on L2,
  through the membership walk (WIRE-PROT-3): when the read fails, no build row of that
  reservation is driven and each keeps its state, and its release rows are still
  driven. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`_reattempt_rows`, `_reattempt_l2_rows`) \
  Pinned by: `services/execution/tests/test_protected_port_wiring.py` (`test_a_retry_with_cabling_down_drives_no_build_and_still_drives_a_release`, `test_an_l2_retry_with_cabling_down_drives_no_join_and_still_drives_a_leave`)
- **WIRE-PROT-6.** A `disconnect_ports` or `remove_from_vlan` in wiring (the reconcile,
  the terminal teardown, both retry channels, the admin re-drive, the undo of a lost
  join) is driven only after the gate that finds the wiring-ledger row it undoes
  (`pair_needs_release`, `membership_needs_remove`, or the lost join's own row), with a
  ledger-undo clearance, and needs no protected-port read of its own, so it is driven on
  a protected port (BB-PROT-4). The terminal teardown, both retry channels, the admin
  re-drive, and the lost-join undo also drive it during a cabling outage; a
  wiring_changed pass does not, since its up-front read fails first and its removals
  wait with the rest of the pass (WIRE-PROT-2). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_apply_wiring_pairs`, `_apply_l2_memberships`, `_undo_lost_join`, `_wiring_undo_clearance`) \
  Pinned by: `services/execution/tests/test_protected_port_wiring.py` (`test_a_disconnect_undoing_a_ledger_row_is_driven_on_a_protected_port`, `test_a_vlan_removal_undoing_a_ledger_row_is_driven_on_a_protected_port`); `services/execution/tests/test_protected_port_call_sites.py` (`test_only_the_wiring_applies_ask_for_a_ledger_undo_clearance`)
- **WIRE-PROT-7.** `_run_driver_with_retry` starts no driver child, and installs no
  dependency, for a port action without a `PortClearance` from `clear_port_operation`
  that admits that action, that switch, and exactly the ports its `method_kwargs` name:
  it answers failure with 0 attempts and the reason `recorded hop unresolvable: <action>
  not cleared by the protected-port check`, and logs one ERROR
  `wiring_port_action_uncleared`. Only `protected_ports` builds a clearance, and a driver
  child is started only through this function, the manual path's `run_driver_action`
  (CFG-EXEC-19), the recipe step, the package validator's dry run, and the config-schema
  read, the last three with fixed actions that are not port actions. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_run_driver_with_retry`, `wiring_uncleared_port_action_reason`); `services/execution/app/services/protected_ports.py` (`clear_port_operation`, `PortClearance`, `named_ports`) \
  Pinned by: `services/execution/tests/test_protected_port_call_sites.py` (`test_the_wiring_choke_starts_no_child_without_the_right_clearance`, `test_the_wiring_choke_starts_the_child_with_the_clearance_the_decision_gave`, `test_the_sandbox_is_reached_only_through_the_known_paths`, `test_run_sandbox_is_called_only_by_the_wiring_choke_and_the_recipe_step`, `test_the_paths_that_bypass_both_chokes_run_only_fixed_non_port_actions`, `test_only_protected_ports_builds_a_clearance`, `test_every_wiring_driver_call_with_a_port_action_passes_a_clearance`); `services/execution/tests/test_protected_ports.py` (`test_a_build_on_a_protected_port_is_refused`, `test_an_ordinary_port_is_cleared_for_exactly_that_call`)
- **WIRE-PROT-8.** `POST /internal/wiring/unreleased-ports` answers, for 1 to 200
  ports given as `{device_id, port}`, one `held` entry per port, reservation, and layer
  with a wiring row in any status other than `RELEASED`: `L1` for a cross-connect row on
  that switch naming the port as either end, `L2` for a membership row on that switch
  and port, `L3` for a route pin on that device holding a route whose `interface` is the
  port. Entries are sorted by device id, port, layer, and reservation id, and the list is
  empty when nothing holds the ports. It is a read and changes nothing. \
  Enforced in: `services/execution/app/routers/executions.py` (`internal_unreleased_ports`, `UnreleasedPortsRequest`); `services/execution/app/services/unreleased_ports.py` (`unreleased_port_holds`) \
  Pinned by: `services/execution/tests/test_unreleased_ports_route.py` (`test_every_layer_holds_a_port_with_a_row_not_released`, `test_released_rows_and_other_ports_and_devices_hold_nothing`, `test_entries_are_sorted_and_each_appears_once`, `test_the_read_changes_nothing`, `test_two_hundred_ports_are_answered`)
- **WIRE-PROT-9.** The unreleased-ports route takes only `X-Internal-Token` (403
  `Invalid internal token` without it or with a wrong one) and answers 422 for no ports,
  more than 200, a `device_id` that is not a UUID, or a `port` that is missing, past 255
  characters, or holds a NUL. \
  Enforced in: `services/execution/app/routers/executions.py` (`internal_unreleased_ports`, `_require_internal_token`, `UNRELEASED_PORTS_MAX`, `WiringPortRef`) \
  Pinned by: `services/execution/tests/test_unreleased_ports_route.py` (`test_no_ports_or_more_than_two_hundred_is_422`, `test_a_malformed_body_is_422`, `test_the_route_takes_only_the_internal_token`)
- **WIRE-PROT-10.** Wiring (the reconcile, the membership walk, and both retry channels)
  compares a port name with a protected one exactly, as the wiring ledger and cabling
  compare names, and a ledger undo, the teardown's included, compares none
  (WIRE-PROT-6): inventory lets one device hold `ETH1` and `eth1` as two
  ports, so a live `eth1` is never left out of a VLAN, refused, or removed because `ETH1`
  became protected, and `eth1` becoming protected leaves `ETH1` alone. Only the manual
  paths compare without regard to case or surrounding spaces (CFG-EXEC-19), through the
  one caller that passes `fold_names=True` to `clear_port_operation`. \
  Enforced in: `services/execution/app/services/protected_ports.py` (`clear_port_operation`, `port_name_key`); `services/execution/app/services/nats_consumer.py` (`_wiring_port_decision`, `_wiring_undo_clearance`) \
  Pinned by: `services/execution/tests/test_protected_port_wiring.py` (`test_the_membership_walk_compares_port_names_exactly`, `test_a_live_member_is_not_cut_when_its_case_cousin_becomes_protected`, `test_a_retry_compares_port_names_exactly`); `services/execution/tests/test_protected_ports.py` (`test_exact_names_keep_a_case_cousin_of_a_protected_port_apart`); `services/execution/tests/test_protected_port_call_sites.py` (`test_only_the_manual_path_compares_port_names_without_case`)

**Out of scope.** Which ports are protected and the refusal to make a held port shared
(cabling, `topology.md`); a port's display as "backbone" (BB-PROT-6, a later phase).
Protection covers the four port actions only: a `configure` that changes a protected
port's settings, and Layer 3 routes on a protected interface (ADR 0019 phase 6), are not
checked.

**Known window.** A pass reads protected ports once, and a retry tick once a
reservation, and drives from that answer for as long as the pass runs; a ledger row is
written only after the driver confirms. Cabling asks for unreleased rows before it
makes a chain shared, and does not look at the forks that route through the chain. So a
chain an admin makes shared while a pass that read it as not shared is still running
can be passed: that pass may still join a port of the chain to a VLAN, and since the
join is then HERD's own row, the teardown's ledger undo later removes that VLAN from the
port, which on a trunk drops it from the backbone. The reverse change is harmless: a
port that stops being shared mid-pass joins nothing until the next pass. Closing the
window is cabling's: refuse to make a chain shared while an active fork's wire names
one of its ports, under the same keys a fork save takes (BB-PATH-6).

### 8.17 Applying a fork change whose pass was lost

**What it does.** When a fork save's wiring pass could not run (an upstream did not
answer and the event was dead-lettered, or the event never arrived), execution notices
on its own that the switches are behind the fork and brings them in line once the
upstream answers again, with no save, replay, or operator step (issue #2107).

**Surfaces.** `run_wiring_lag_sweep`, `lag_due`, `redelivery_window_seconds`, and
`fetch_live_forks` in `services/execution/app/services/wiring_lag_sweep.py`, run from
`run_wiring_retry_loop` in `services/execution/app/services/wiring_retry_service.py`;
`reconcile_lagging_wiring`, `handle_wiring_changed`, `wiring_pass_slot`, and
`wiring_pass_running` in `services/execution/app/services/nats_consumer.py`; cabling's
`GET /internal/forks` (`topology.md`, TOPO-LISTF-1); `session_lock`,
`session_try_lock`, and `session_unlock` in
`services/common/herd_common/advisory_lock.py`.

**Rules.**

- **WIRE-LAG-1.** After every retry tick, healthy or not, the retry loop runs one sweep
  (so only where `WIRING_RETRY_ENABLED` is true, WIRE-RETRY-18). The sweep walks
  cabling's active-fork listing to its end (a short page, or a `total` reached by the
  distinct reservations read), 1,000 forks a request and at most
  `LIST_WALK_MAX_PAGES` pages, and reads `reservation_wiring_state` for the listed
  reservations, 1,000 a statement. A reservation's lag is due exactly when its wiring is
  not frozen, its `last_applied_fork_version` is missing (no row, or a row with no
  version) or below the listed `latest_fork_version`, and the listed `latest_saved_at`
  is more than the redelivery window before the sweep's clock. The window is the nak
  delays of deliveries 1 to `NATS_MAX_DELIVER` - 1 plus `NATS_MAX_DELIVER` times
  `NATS_ACK_WAIT_SECONDS`: 231 seconds at the defaults. An entry with no
  `latest_saved_at` (null, or a cabling older than #2107 that sends no such key) is
  never due. A listing that repeats a reservation already read gives no answer, as one
  the page bound cuts, and the sweep does nothing that tick (issue #2021, for the reason
  RES-FORK-15 gives in `reservations.md`). So a lab with no lag costs one listing request per 1,000 live forks and one
  state read per 1,000 of them each tick, and nothing more. \
  Enforced in: `services/execution/app/services/wiring_retry_service.py` (`run_wiring_retry_loop`); `services/execution/app/services/wiring_lag_sweep.py` (`run_wiring_lag_sweep`, `fetch_live_forks`, `read_applied_states`, `lag_due`, `redelivery_window_seconds`, `ACTIVE_FORKS_PAGE`, `STATE_READ_CHUNK`) \
  Pinned by: `services/execution/tests/test_wiring_lag_sweep.py` (`test_the_window_is_the_consumers_redelivery_delays_plus_five_ack_waits`, `test_the_lag_decision`, `test_a_fork_whose_stored_time_is_unknown_is_never_due`, `test_a_lag_inside_the_window_is_left_to_the_consumer_and_reconciled_after_it`, `test_applied_frozen_and_untimed_reservations_are_never_reconciled`, `test_many_live_reservations_with_no_lag_cost_one_listing_and_one_state_read_per_1000`, `test_the_walk_stops_at_the_total_when_it_is_a_multiple_of_the_page`, `test_a_listing_that_repeats_its_first_page_is_no_answer`); `services/execution/tests/test_wiring_retry_service.py` (`test_loop_runs_the_lag_sweep_after_every_tick_and_its_failure_changes_no_backoff`, `test_loop_ends_on_a_cancellation_raised_inside_the_lag_sweep`)
- **WIRE-LAG-2.** A due reservation is reconciled by the consumer's own path, never a
  second version of it (`reconcile_lagging_wiring`): holding the reservation's pass slot
  (WIRE-LAG-4), the corroboration gate of WIRE-GATE-1 for a
  `reservation.wiring_changed` (reservations must answer `ACTIVE`), then the handler's
  pass for a delta-less event at the listed version, so the frozen and version checks
  (WIRE-ORDER-3), the full reconcile of every layer (WIRE-ORDER-4 to WIRE-ORDER-10,
  with the protected-port read of WIRE-PROT-1), and the stamp are the consumer's. Each reservation whose pass applied (the handler
  stamped the version) gets one INFO line with the action `wiring_lag_reconciled` and
  only `reservation_id`, `fork_version`, and `last_applied` (the version read before
  the pass, null when none). A pass that found the version already stamped or the
  wiring frozen logs nothing and is counted `already_applied`. The sweep never
  publishes to, reads, or acknowledges the dead-letter stream. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`reconcile_lagging_wiring`, `_apply_wiring_changed`, `WIRING_PASS_APPLIED`, `WIRING_PASS_UNVERIFIED`); `services/execution/app/services/wiring_lag_sweep.py` (`run_wiring_lag_sweep`) \
  Pinned by: `services/execution/tests/test_wiring_lag_sweep.py` (`test_the_sweeps_pass_is_the_consumers_gate_then_a_heal_pass_in_the_slot`, `test_a_reservation_reservations_does_not_call_active_is_not_reconciled`, `test_one_info_line_per_recovered_reservation_with_ids_only`, `test_an_outcome_that_applied_nothing_logs_no_recovery`, `test_a_dead_lettered_removal_is_applied_by_the_sweep_once_cabling_answers`)
- **WIRE-LAG-3.** At most `LAG_RECONCILES_PER_TICK` (5) due reservations are tried per
  tick, one after another: those never tried at their current version first, oldest
  `latest_saved_at` first, then the least recently tried. Each is tried on its own, so
  an exception one raises never stops the others (a cancellation ends the sweep). A listing that gives no usable answer (a
  transport error, any status but 200, a body or entry it cannot use, a walk the page
  bound cut) ends the tick before any state read, logged at DEBUG only; a
  `latest_saved_at` with no offset is read as UTC, and the walk stops at the listing's
  `total`. A reconcile
  that raises `TransientUpstreamError` (an upstream still down, a fork answer that is not
  cabling's own, or a pair a retry pass is driving, WIRE-CLAIM-11) is logged at DEBUG,
  changes nothing (WIRE-ORDER-6, WIRE-ORDER-10), and is tried again at the next tick.
  Any other exception (a `PermanentEventError`, or a
  bug) is logged at WARNING with the action `wiring_lag_reconcile_failed`, the
  reservation, the version, the exception's class name, the failure count, and the
  wait; the reservation then waits the retry interval times 2 to the power of its
  failures less one, capped at one hour, and is counted `waiting` meanwhile. A
  reservation reservations does not corroborate waits the same way, with no log above
  DEBUG. A reservation whose pass slot another pass holds (WIRE-LAG-4) is counted
  `busy`, not tried, and keeps its count and wait. A new fork version starts its count
  afresh, and a reservation no longer lagging is forgotten. This memory is per process: each replica keeps its own, and a restart
  starts it empty, which changes when a lag is due not at all (that comes from cabling)
  and gives a failing reservation one early try. \
  Enforced in: `services/execution/app/services/wiring_lag_sweep.py` (`run_wiring_lag_sweep`, `_sweep_one`, `LagSweepMemory`, `LAG_RECONCILES_PER_TICK`, `LAG_BACKOFF_CAP_SECONDS`) \
  Pinned by: `services/execution/tests/test_wiring_lag_sweep.py` (`test_at_most_five_a_tick_oldest_first_then_the_least_recently_tried`, `test_a_reservation_that_raises_never_stops_the_others_and_backs_off`, `test_a_permanent_failure_backs_off_up_to_one_hour_and_never_loops_hot`, `test_a_transient_failure_is_retried_at_the_next_tick_quietly`, `test_a_listing_with_no_answer_does_nothing_quietly`, `test_the_sweep_does_nothing_while_cabling_still_fails_and_applies_at_the_first_answer`, `test_many_lagging_reservations_cost_at_most_five_reconciles_a_tick`, `test_an_unverified_reservation_backs_off_like_a_failure`, `test_a_reservation_no_longer_lagging_is_forgotten`, `test_a_reservation_whose_pass_slot_is_taken_elsewhere_is_left_and_not_counted_tried`, `test_a_stored_time_without_a_zone_is_read_as_utc`, `test_a_malformed_listing_entry_makes_the_listing_unusable`, `test_the_walk_stops_at_the_total_when_it_is_a_multiple_of_the_page`)
- **WIRE-LAG-4.** No two wiring_changed passes of one reservation run at once, on one
  replica or across replicas, whether each is the consumer's or the sweep's, except in
  the window this rule names after a lost lock connection. Every pass holds the
  reservation's pass slot (`wiring_pass_slot`) from its frozen and version read to its
  stamp: first a per-reservation in-process lock, then a session-level Postgres
  advisory lock keyed on `herd-execution-wiring-pass:` and the reservation id. Both
  locks, and `wiring_pass_running`, key on the canonical form of the id (lower case,
  hyphenated: `_pass_slot_key`), so an upper-case or unhyphenated form of one id meets
  the same locks; an id that is not a UUID takes no lock (the slot raises ValueError,
  `wiring_pass_running` answers False, and the handler ignores the event, WIRE-ORDER-2).
  The advisory lock is taken on a connection of its own, opened outside execution's
  pool in AUTOCOMMIT mode (`herd_common.advisory_lock.dedicated_connection`), so no
  database transaction stays open across the pass's driver and HTTP calls and a pass
  holds no pooled connection for its lock: any accepted `DB_POOL_SIZE` and
  `DB_MAX_OVERFLOW` run it, and each running pass costs one Postgres connection beyond
  the pool, at most two per replica (the consumer's pass and the sweep's). The consumer
  waits for the slot (`handle_wiring_changed`). The sweep never waits: a reservation
  whose in-process lock is taken is skipped before anything is read, and
  `reconcile_lagging_wiring` tries the slot before its corroboration read and answers
  `WIRING_PASS_BUSY` when either lock is taken (counted `busy`, nothing read or
  driven). So a later pass reads cabling's intent and the ledger only after an earlier
  one stamped: a consumer pass of a newer save that arrives during the sweep's pass
  applies its version on top of it, and a sweep that arrives during a consumer pass
  leaves the reservation to it; a pass that ran since the listing read makes the
  sweep's a version no-op. When the block ends the lock is released with
  `session_unlock` and the connection closed, which ends its session; if the pass, the
  lock call, or the unlock raised (a cancellation included), or the close raises, the
  connection is invalidated instead, which ends the session too, so no lock outlives the
  slot on a live session. If the lock's connection is lost while a pass runs (a
  Postgres restart or failover, a network drop, a terminated backend, or
  `idle_session_timeout`), Postgres releases the session lock and another pass of the
  reservation can enter. The first pass asks `WiringPassSlot.ensure_held` (one
  `session_lock_held` read of `pg_locks` for the lock connection's backend; a read that
  raises counts as lost, and so does a read with no answer within
  `WIRING_PASS_HELD_READ_DEADLINE_SECONDS` (5 seconds), which is cut off and logged as
  `TimeoutError` once SQLAlchemy has closed its connection, in at most 2 more seconds; a
  cancellation from outside during the read stays a cancellation) before its L1 layer, before its L2 layer, before its L3 layer,
  and immediately before its stamp; at the first check that finds the lock gone it logs
  `wiring_pass_lock_lost` (the reservation, the step, and an exception's class name
  only) and raises `WiringPassLockLost`, so no later layer runs and the version is not
  stamped: the consumer naks the event (on its last delivery it dead-letters it, and
  the lag sweep heals the version, which stayed unstamped, WIRE-LAG-1) and the sweep
  counts the reservation `failed` and backs off. The checks do not close the window entirely: what the pass does
  between its last check and its next one (the rest of the layer it is in, every switch
  of that layer included) or between the check before the stamp and the stamp's commit
  still runs after a loss in that span, and for that span the two passes can interleave
  as before this rule, so a pass working from older intent can undo a newer build; the
  stamp still only rises (WIRE-ORDER-1). A frozen reservation is never due; a freeze
  that lands while the sweep's pass runs meets the handler's frozen check and the
  record-time freeze checks (WIRE-LEDGER-4) exactly as it meets the consumer's. The
  retry channels and the terminal teardown take no pass slot and meet the sweep's pass
  exactly as they meet the consumer's (the claims and parks of sections 8.11 and 8.14).
  On a database that is not Postgres the advisory lock and the checks are no-ops. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`wiring_pass_slot`, `_replica_pass_lock`, `_wiring_pass_lock`, `_pass_slot_key`, `wiring_pass_running`, `WiringPassSlot`, `WiringPassLockLost`, `handle_wiring_changed`, `_apply_wiring_changed`, `reconcile_lagging_wiring`, `WIRING_PASS_LOCK_PREFIX`, `WIRING_PASS_HELD_READ_DEADLINE_SECONDS`, `WIRING_PASS_BUSY`); `services/execution/app/services/wiring_lag_sweep.py` (`_sweep_one`); `services/common/herd_common/advisory_lock.py` (`dedicated_connection`, `session_lock_held`) \
  Pinned by: `services/execution/tests/test_wiring_lag_sweep.py` (`test_a_reservation_whose_pass_is_running_here_is_left_to_that_pass`, `test_a_taken_pass_slot_answers_busy_with_nothing_read`, `test_the_consumers_pass_waits_for_the_slot_and_runs_in_it`, `test_the_sweeps_pass_is_the_consumers_gate_then_a_heal_pass_in_the_slot`, `test_a_pass_that_lost_its_pass_lock_is_counted_failed_and_backs_off`); `services/execution/tests/test_wiring_pass_lock.py` (`test_every_form_of_one_id_meets_the_same_in_process_lock_and_running_check`, `test_an_id_that_is_not_a_uuid_takes_no_lock`, `test_every_form_of_one_id_takes_the_same_advisory_key`, `test_the_lock_is_taken_on_a_dedicated_connection_never_a_pooled_one`, `test_the_pass_checks_its_lock_before_each_layer_and_right_before_its_stamp`, `test_a_pass_that_lost_its_lock_drives_and_stamps_nothing_after_the_check`, `test_ensure_held_counts_a_read_with_no_answer_within_its_bound_as_lost`, `test_a_cancellation_from_outside_during_the_held_read_stays_a_cancellation`, `test_a_pass_whose_held_read_never_answers_drives_and_stamps_nothing_after_it`, `test_the_consumer_naks_an_event_whose_pass_lost_its_lock`); `services/execution/tests/test_wiring_lag_sweep_live_pg.py` (`test_a_consumer_pass_inside_the_sweeps_pass_waits_and_then_applies_on_top`, `test_a_sweep_that_finds_the_consumers_pass_running_leaves_the_reservation_to_it`, `test_two_replicas_sweeps_never_reconcile_one_reservation_at_once`, `test_another_replicas_consumer_pass_waits_for_the_sweeps_pass_and_keeps_its_build`, `test_a_sweep_leaves_a_reservation_whose_pass_runs_on_another_replica`, `test_a_pass_whose_lock_backend_is_terminated_before_l1_drives_nothing`, `test_a_pass_whose_lock_backend_is_terminated_inside_l1_stops_before_l2`, `test_the_consumers_and_the_sweeps_passes_complete_on_a_two_connection_pool`, `test_a_pass_ends_its_lock_session_when_it_ends`, `test_an_unlock_that_raises_on_a_live_connection_still_frees_the_lock`); `services/common/tests/test_advisory_lock_live_pg.py` (`test_session_lock_held_follows_the_lock_on_this_backend_only`, `test_session_lock_held_raises_once_the_backend_is_terminated`, `test_a_dedicated_connection_takes_no_pool_slot_and_holds_no_transaction`, `test_a_dedicated_connection_is_closed_when_its_block_ends`, `test_a_block_that_raises_ends_the_session_and_its_lock`, `test_a_close_that_raises_is_followed_by_an_invalidate_that_ends_the_session`); `services/common/tests/test_advisory_lock.py` (`test_the_dedicated_engine_is_a_nullpool_autocommit_engine_on_the_same_url`, `test_every_option_of_the_service_engine_is_one_the_lock_engine_handles`)
- **WIRE-LAG-5.** After an upgrade past the migration named below, each live reservation's
  current wiring is applied once. The migration lowers `last_applied_fork_version` by one on
  every wiring state row that is not frozen and has a version (a row with none is due
  already) and drives nothing. The sweep then finds each version due (WIRE-LAG-1) and
  applies it as any other (WIRE-LAG-2 to WIRE-LAG-4): at most `LAG_RECONCILES_PER_TICK` a
  tick on each replica that runs the retry channel, the oldest saved first, each stamped
  with its version again, which ends its lag. With the default interval that is five
  reservations a minute on one replica, 100 in about 20 minutes and 1,000 in about three
  and a half hours; a version whose own event was lost waits in the same order meanwhile,
  while the consumer applies every new save at once. An apply on ledgers that are as the
  fork asks calls no driver on any layer. A `FAILED` pair the fork asks for is tried as at any
  new version, up to the retry cap (WIRE-STALE-5), and a `FAILED` removal stays with the
  retry channel (WIRE-RETRY-13). A fork read with no answer defers that
  reservation to the next tick with nothing driven or stamped (WIRE-ORDER-6). Until its
  apply the Wiring tab shows the version one lower and goes on refreshing (WIRE-STATUS-9).
  Where the retry channel runs on no replica, the reservation's next save applies it. A
  fresh database runs no migration, and of two processes that start at once one runs it
  (OPS-SCHEMA-12). \
  Enforced in: `services/execution/migrations/versions/0035_each_live_wiring_applied_once.py` (`upgrade`); `services/execution/app/services/wiring_lag_sweep.py` (`run_wiring_lag_sweep`, `lag_due`) \
  Pinned by: `services/execution/tests/test_wiring_applied_once_after_upgrade.py` (`test_each_live_version_is_due_once`, `test_a_frozen_reservation_is_left_as_it_is`, `test_an_empty_schema_is_left_empty`); `services/execution/tests/test_wiring_applied_once_after_upgrade_live_pg.py` (`test_the_apply_after_the_upgrade_follows_the_forks`, `test_wiring_that_is_as_the_fork_asks_gets_no_driver_call`, `test_a_fork_read_with_no_answer_defers_the_apply`, `test_the_sweep_keeps_its_pace_over_many_reservations`)

**Out of scope.** Keeping a removed connection's port claim in cabling until execution
has applied the pass (option 3 of issue #2107, not built): during the redelivery window
and until the sweep runs, cabling still lets another reservation claim the freed ports.

**Known window.** The lag is measured on execution's clock against cabling's stored
time, so a clock difference between the two moves the window by that difference.
`latest_saved_at` is the time cabling's save transaction started, not its commit, so
the window starts early by as long as the save itself ran. The consumer takes one
`herd.reservations.*` message at a time, so a consumer that waits for the pass slot
holds up every reservation event on its replica (provisioning on activation and the
terminal teardown included), not only wiring messages, for as long as the pass it waits
on runs; the heartbeat keeps the waiting message in progress, so the wait causes no
redelivery and sends nothing to the DLQ. After a lost lock connection, the pass that
lost it stops at its next check, but what it does between its last check and that one
(the rest of a layer) or between the check before its stamp and the stamp's commit can
still overlap another pass of the reservation (WIRE-LAG-4).

### 8.18 A change is recorded before it is driven

**What it does.** A save, a retry, and the end of a reservation each ask switches for changes,
and each can be stopped between the moment a switch is asked and the moment its answer is
recorded. Whatever stops it, the Wiring tab goes on naming what may be on the switch, and the
next pass finishes it.

**Rules.**

- **WIRE-STEP-1.** From before a wiring pass asks a switch for a change until the outcome is
  recorded, a committed ledger row says what may be on the switch (#2619, #2594). One module owns
  the write, `wiring_step`, for every layer and both directions: `start_l1_step` (a connect or a
  disconnect), `start_l2_removal`, `start_l3_step` (all route calls of one switch), and
  `start_l2_join` of `l2_join_start` (WIRE-L2-9), which commits through the same function,
  `commit_start`. Each answers a `StartedStep`, or None when nothing may be driven.
  `_run_driver_with_retry`, the one way from a wiring pass to a driver, refuses every action but
  `login` and `logout` that has no step for that action, that switch, and those ports: no driver
  child is started, the answer is a pinned reason with no attempt, and an ERROR
  `wiring_action_without_a_start` is logged. When the write is refused by the database, the switch
  is not asked. \
  The row is the line's live row, or a new one when a build finds none: `FAILED`, intended in the
  direction of the call, under the pass's claim (WIRE-CLAIM-3), which the pass renews while it
  makes an L3 switch's route calls (WIRE-CLAIM-13). Its reason is one of
  `STARTED_REASONS` and replaces any other, a pinned one too, so no retry passes the row over;
  a removal that was owed already keeps the retryable reason why. An L3 pin also takes the routes
  the step configures, so it names every route that may be installed. Attempts are not counted
  and no line is logged, since an ordinary save makes one start for each change. \
  While the claim stands the row reads as in progress (WIRE-STATUS-1), and no tick, manual retry,
  re-drive, settle by hand, or settle of an ended reservation takes it. The claim ends with the
  record, and with a save or a teardown that raised, since its call is over
  (`ParkHolds.driven`). A retry that raised keeps it to its time. A pass that was cancelled
  leaves it, since the call may still run on its worker thread, and so does a
  process that ended. Once it has ended, the row is ordinary work in its direction: the next tick
  drives it, at the attempts cap too while its reason is a started step's (`due_again`,
  WIRE-RETRY-13), and so do a manual retry and a save. \
  The outcome is recorded on that row, by its id and under the claim (WIRE-CLAIM-8). \
  A VLAN's own create and delete have no row of theirs: the allocation says it. The start of a
  create finds the allocation `ACTIVE` with the switch in its definition scope, which an earlier
  commit wrote, and puts the switch's record there under the pass's claim (WIRE-VLAN-15); the
  start of a delete lists the switch on the `RELEASED`
  allocation among those where HERD created the VLAN (WIRE-VLAN-8, WIRE-VLAN-12). \
  The cost against a pass without it, for each change: nothing for a connect and for a join,
  one `UPDATE` for the create of a VLAN, one statement and its commit for a disconnect and for a removal from a VLAN, and for each L3
  switch three statements to provision it and two to deprovision it, with one commit. \
  A run a person starts, a health poll, a configuration apply, and a dynamic instance's recipe
  are no wiring pass and are outside this rule. \
  Enforced in: `services/execution/app/services/wiring_step.py` (`StartedStep`, `commit_start`, `start_l1_step`, `start_l2_removal`, `start_l3_step`, `start_vlan_create`, `start_vlan_delete`, `is_being_driven`); `services/execution/app/services/l2_join_start.py` (`start_l2_join`); `services/execution/app/services/nats_consumer.py` (`_run_driver_with_retry`, `_apply_one_port_action`, `_apply_one_vlan_action`, `_apply_l3_adjacency`, `_run_vlan_definition_op`); `services/execution/app/services/wiring_due.py` (`STARTED_REASONS`, `due_again`); `services/execution/app/services/wiring_claim.py` (`ParkHolds`, `claim_until`); `services/execution/app/services/vlan_service.py` (`keep_number_held`) \
  Pinned by: `services/execution/tests/test_every_change_is_recorded_before_it_is_driven.py` (`test_a_pass_that_ends_between_its_call_and_its_record`, `test_a_start_the_database_refuses_drives_nothing`, `test_the_answer_is_lost_or_an_error`, `test_an_ordinary_save_shows_nobody_a_failure`, `test_random_histories`); `services/execution/tests/test_started_steps.py` (`test_a_step_admits_its_own_calls_on_its_own_switch`, `test_a_step_admits_exactly_its_ports`, `test_a_start_keeps_the_longer_claim_of_its_own_pass`, `test_a_row_written_since_it_was_read_is_not_started`, `test_a_removal_that_was_owed_keeps_why`, `test_a_provision_names_what_the_pin_had_and_what_it_configures`, `test_a_vlan_is_created_only_where_its_allocation_says`, `test_a_vlan_is_deleted_only_where_its_released_allocation_lists_it`); `services/execution/tests/test_every_change_is_recorded_before_it_is_driven_live_pg.py` (`test_a_pass_that_ends_between_its_call_and_its_record`, `test_random_histories`, `test_two_passes_at_the_same_moment`, `test_two_starts_of_one_line_at_the_same_moment`); `services/execution/tests/test_protected_port_call_sites.py` (`test_the_wiring_choke_starts_no_child_for_a_change_without_its_step`, `test_the_sandbox_is_reached_only_through_the_known_paths`); `services/execution/tests/test_frozen_wiring_settles.py` (`test_a_cancelled_teardown_keeps_the_claim_of_the_call_it_was_in`); `tests/unit/test_every_switch_change_is_started.py` (`test_every_change_of_a_switch_is_started_first`, `test_a_change_without_its_start_is_refused`, `test_an_honest_drive_is_accepted`, `test_the_starters_are_the_ones_the_module_has`); `tests/integration/test_a_change_is_on_the_status_before_the_switch_answers.py` (`test_a_pair_is_listed_while_its_switch_is_being_asked`); `tests/e2e/test_wiring_change_in_progress_playwright.py` (`test_a_pair_reads_as_being_changed_until_the_switch_answers`)
- **WIRE-STEP-2.** A started step is its holder's. No other pass drives the row, and a failure
  written by key, a stale park, and a release leave it as it is, on every layer
  (`held_by_another_pass`). The start of a step asks the same under the row's lock, and starts
  nothing on a row another pass holds, nor on an `ACTIVE` one for a build, nor on one that owes
  nothing for a removal. \
  Two layers ask for more than the row. A port of a Layer 1 switch carries one cross-connect, so
  a connect is not started either while another pass drives a pair of the reservation on one of
  its two ports. An L3 pin is a whole switch: a drive that leaves out a route the pin has gained
  since the pass read it starts nothing. \
  A save is applied again (`ParkHolds.opposed`, `WiringPairHeld`, WIRE-CLAIM-11) when the other
  pass drives the line to something else than the fork asks for: the other way, another pair on
  one of its ports, or an L3 switch with other routes, recorded since the save read the pin or
  still being driven, a change that also removes routes included whatever the pin names. A retry that may not start gives its claim
  back, and the row reads `in_progress` in that pass. \
  Once a reservation's wiring is frozen no connect, join, or route call is started for it, by a
  save or by a retry: the start reads the wiring state under its share lock (WIRE-LEDGER-4), so a
  freeze comes after a start's commit, and the terminal teardown, which comes after the freeze,
  reads the row. The teardown alone writes on a row another pass holds, and only its direction
  (`owe_a_started_step`): intended `RELEASED`, attempts 0, the teardown's own reason, the claim
  kept. So what a started build leaves on the switch is removed by the retry, whether or not its
  holder records anything. A step that was started before the freeze is finished, an L3 switch's
  remaining route calls included. \
  Enforced in: `services/execution/app/services/wiring_step.py` (`_may_take`, `_a_port_is_being_driven`, `_may_take_pin`, `_not_started`, `owe_a_started_step`); `services/execution/app/services/wiring_claim.py` (`held_by_another_pass`); `services/execution/app/services/l1_assignment_service.py` (`record_l1_failed`, `release_l1_connection`, `park_stale_l1_build`); `services/execution/app/services/route_service.py` (`record_route_failed`, `release_route_membership`, `park_stale_route_build`); `services/execution/app/services/nats_consumer.py` (`_park_for_teardown`, `_park_l2_for_teardown`) \
  Pinned by: `services/execution/tests/test_every_change_is_recorded_before_it_is_driven.py` (`test_another_pass_beside_the_call`, `test_a_connect_waits_for_another_pass_on_its_ports`, `test_a_save_beside_a_provision_of_other_routes_is_applied_again`, `test_a_save_that_a_retry_overtook_is_applied_again`, `test_a_save_beside_a_removal_of_a_route_it_asks_for_is_applied_again`, `test_a_save_beside_a_removal_is_applied_again`); `services/execution/tests/test_started_steps.py` (`test_which_row_a_save_may_take`, `test_a_retry_s_row_is_taken_only_under_its_own_claim`, `test_a_connect_waits_while_another_pass_drives_one_of_its_ports`, `test_no_build_is_started_once_the_wiring_is_frozen`, `test_the_teardown_turns_a_started_build_and_nothing_else`, `test_a_drive_that_leaves_out_a_route_of_the_pin_starts_nothing`); `services/execution/tests/test_every_change_is_recorded_before_it_is_driven_live_pg.py` (`test_another_pass_beside_the_call`, `test_two_passes_at_the_same_moment`, `test_a_freeze_waits_for_a_start_and_the_teardown_reads_its_row`, `test_a_start_waits_for_a_freeze_and_drives_nothing`); `services/execution/tests/test_wiring_claim.py` (`test_a_failure_written_by_key_leaves_a_row_another_pass_holds`, `test_a_removal_whose_claim_was_taken_over_during_its_call_is_not_recorded`, `test_a_holder_whose_claim_was_taken_over_before_its_call_drives_nothing`); `services/execution/tests/test_wiring_claim_direction.py` (`test_a_removal_of_a_pin_that_gained_a_route_is_left_to_the_next_tick`, `test_a_removal_that_failed_before_its_claim_keeps_the_pin_s_own_routes`); `services/execution/tests/test_frozen_wiring_settles.py` (`test_a_build_reached_after_the_freeze_is_not_driven`, `test_a_build_failure_landing_after_the_teardown_is_released_by_the_next_tick`, `test_an_l3_park_leaves_a_pin_another_pass_is_building`)

**Out of scope.** Which pass notices a version nobody applied (section 8.17).

## 9. Errors

Only the internal routes, the admin re-drive, and the admin's settle return HTTP errors. The consumer returns nothing to a
caller: its outcomes are ack, nack with a delay, or dead-letter (section 8.1). FastAPI
validation errors (422) carry `detail` as a list.

| Status | Error key or detail | When | Rule |
|---|---|---|---|
| 401 | `Not authenticated` or `Could not validate credentials` | no valid bearer token on the admin re-drive or settle | WIRE-RETRY-24, WIRE-RETRY-31 |
| 403 | `Invalid internal token` | missing or wrong `X-Internal-Token` on an internal route | WIRE-STATUS-5, WIRE-PROT-9 |
| 403 | `Admin or superadmin role required` | the admin re-drive or settle called by a user | WIRE-RETRY-24, WIRE-RETRY-31 |
| 404 | `Wiring row not found` | a settle of a row that is not the reservation's on that layer | WIRE-RETRY-28 |
| 409 | `Reservation wiring is frozen; retry is not allowed` | manual retry on a frozen reservation with no release-direction FAILED row | WIRE-RETRY-2 |
| 409 | `Reservation wiring is not frozen; pinned release rows are re-driven only after the reservation has ended` | the admin re-drive on a reservation whose wiring is not frozen | WIRE-RETRY-22 |
| 409 | `Reservation wiring is not frozen; a wiring row is settled by hand only after the reservation has ended` | a settle on a reservation whose wiring is not frozen | WIRE-RETRY-28 |
| 409 | `Wiring row is ACTIVE; only a FAILED row is settled by hand`, `Wiring row is already RELEASED`, `Another pass is driving this wiring row; read its status again and retry later`, or `Wiring row changed since it was read; read its status again` | a settle of a row in that state | WIRE-RETRY-28 |
| 422 | validation list | `reservation_id` is not a UUID | WIRE-STATUS-1 |
| 422 | validation list | a settle body or path outside its bounds | WIRE-RETRY-31 |
| 422 | validation list | an unreleased-ports body with no ports, more than 200, a `device_id` that is not a UUID, or a `port` that is missing, past 255 characters, or holds a NUL | WIRE-PROT-9 |
| 500 | `Internal API token not configured` | `INTERNAL_API_TOKEN` empty in execution | WIRE-STATUS-6 |
| 500 | `Internal Server Error` (plain text) | any other exception while a manual retry or the admin re-drive applied rows | WIRE-RETRY-26 |
| 503 | `Upstream service unavailable` | an inventory or cabling call failed while a manual retry or the admin re-drive applied rows | WIRE-RETRY-12, WIRE-RETRY-24 |

Reservations relays these to the user as described in RES-FORK-18.

## 10. Interactions with other services

Events are in section 6; the internal routes this area serves are in section 7.

| Direction | Peer | Call | Purpose | On failure |
|---|---|---|---|---|
| Out | reservations | `GET /internal/{id}` (internal token, 10 s) | corroborate an event's status | Fail closed: a 404 or a non-corroborating 200 acks without acting (WIRE-GATE-2); any other answer (401, 403, 409, 422, 5xx) or a transport error nacks (WIRE-GATE-3) |
| Out | cabling | `GET /internal/forks/{id}` (internal token, 10 s) | the intended hops and routing intent | Fail closed: a 404 with the detail `Fork not found` is an empty set; any other answer that is not a readable fork, another 404 included, or a transport error nacks the event (WIRE-ORDER-6), and a retry drives no build row of that reservation (WIRE-RETRY-7) |
| Out | cabling | `GET /internal/protected-ports?device_id` (internal token, 10 s per phase, 20 s total, at most 100 ids a request) | the protected ports of the devices a pass can touch (ADR 0019) | Fail closed: any non-200 (404 included), transport error, or body that does not answer every device asked nacks the event with nothing driven (WIRE-PROT-2); in a retry the reservation's builds are not driven and its releases are (WIRE-PROT-5) |
| Out | cabling | `GET /fabric/internal?device_id` (internal token, 10 s) | the current fabric of an L2 switch, the reachability test for VLAN uniqueness | Fail closed: any non-200, transport error, or bad body nacks the event; in a retry the tick logs it and the manual route answers 503 (WIRE-VLAN-6) |
| Out | inventory | `GET /devices/{id}/internal`, `GET /templates/{id}/internal` (internal token, 10 s) | classify hop endpoints, load switch drivers | any non-200 other than 404, or a transport error, nacks the event (WIRE-ORDER-11); in a retry the tick logs it and the manual route answers 503; a 404 reads as missing (WIRE-PAIR-4, WIRE-L1-3); for an allocation's `delete_vlan` it stops only that allocation's deletes, logged and not re-raised (WIRE-VLAN-12) |
| Out | inventory | `GET /devices/{id}/config-versions/latest/internal` (internal token, 10 s) | L3 config routes and the drive gate | 5xx, 401, 403, or transport nacks (WIRE-ORDER-14, WIRE-L3-18); 409 (a stored version past the depth bound) records the switch FAILED `l3_switch_unconfigured`, no attempt, no driver load (WIRE-ORDER-14); 404 or another non-200 below 500 means no config (WIRE-L3-4, WIRE-L3-16) |
| Out | inventory | `GET /drivers/{id}/internal-download` (through the driver loader) | fetch a driver package on a cache miss | The switch's rows are parked FAILED and retryable by both retry channels; a broken package is parked non-retryable (WIRE-DRIVER-7); in the VRF capability check a failed download nacks instead, and a download that does not hash to the switch's SHA256 refuses the switch with its load text (WIRE-L3-14) |
| Out | inventory | `POST /internal/devices/batch` (internal token, 5 s in all, at most 500 ids a request) | the switch names on the wiring status rows | Fail open: every `switch_name` null and the status still answers, one WARNING (WIRE-STATUS-12) |
| Out | driver package | `login`, `connect_ports`, `disconnect_ports`, `create_vlan`, `delete_vlan`, `add_to_vlan`, `remove_from_vlan`, `configure_route`, `remove_route`, `logout` in the sandbox | change the switch | Three attempts in line, then a FAILED row; never nacks (WIRE-DRIVER-2, WIRE-DRIVER-4) |
| Out | NATS | `herd.reservations.dlq.execution` publish | dead-letter a message | Logged; the message is still acked (WIRE-CONSUME-12) |

## 11. Configuration

All are execution-service environment variables; [ENV_VARS.md](../ENV_VARS.md) has the
full list.

| Setting | Default | Effect |
|---|---|---|
| `NATS_ACK_WAIT_SECONDS` | `30` | The consumer's `ack_wait`; the heartbeat runs at half of it; values below 2 refuse to load |
| `NATS_NAK_BACKOFF_SECONDS` | `1,5,15,60,120` | Delay for the nth failed delivery (the dev and test override pins `0,1,1,1,1`) |
| `NATS_STREAM_MAX_AGE_SECONDS` | `604800` | Retention of the `HERD_DLQ` and `HERD_HEALTH` streams this service creates; `0` means no cap; a whole number from `0` to `9223372036`, bounded in `herd_common` with reservations (`operations-and-observability.md`, OPS-NATS-3) |
| `EXECUTION_TIMEOUT_SECONDS` | `30` | Timeout of each driver action, and the base of the claim budget |
| `WIRING_RETRY_ENABLED` | `true` | Run the background retry loop in this replica |
| `WIRING_RETRY_INTERVAL_SECONDS` | `60` | Seconds between retry ticks |
| `WIRING_RETRY_BATCH_SIZE` | `20` | Per tick: rows per ledger selected to retry; for ended reservations, rows per ledger settled as owing nothing, and VLAN allocations asked to release (WIRE-RETRY-13, WIRE-RETRY-33) |
| `WIRING_RETRY_MAX_ATTEMPTS` | `10` | Attempts after which the tick stops retrying a row (manual retry ignores it) |
| `EXECUTION_POLLER_ONLY` | `false` | When true, the internal routes are not mounted; the consumer and the retry loop still run |
| `INTERNAL_API_TOKEN` | empty | Token for the internal routes and every outgoing internal call; empty makes the internal routes answer 500 |

Fixed in code, not configurable: `max_deliver` 5; one message per fetch with a 5 second
wait; three in-line driver attempts with 0.2 s doubling to 2 s; 10 s per phase for every
call the consumer and the retry channels make to inventory, cabling, reservations, and
secrets, except two that take 30 s per phase: the dynamic device create
(`POST /devices/internal`) and the driver package download, which also ends at 120 s in
total (CFG-LOAD-2); 20 s in total for each read through `get_internal` (the event
check, and the device, template, latest config, hypervisor, secret, and fork reads;
`INTERNAL_READ_DEADLINE_SECONDS`, issue #1498), while the other calls (the fabric
lookup, the dynamic device create and delete, and the provision-result post) have no
total bound; VLAN range 2 to 4094 with five allocation
attempts; the claim budget (WIRE-CLAIM-3); the frozen-wiring warning's threshold of one
hour after the freeze, its list of at most 10 reservation ids, and its repeat interval
of one hour for an unchanged line (WIRE-RETRY-25).

## 12. Test coverage map

| Level | Where | Notes |
|---|---|---|
| Unit | `services/execution/tests/` (in-memory SQLite): `test_nats_consumer*.py`, `test_l1_assignment_service.py`, `test_l2_membership_service.py`, `test_route_service.py`, `test_vlan_service*.py`, `test_wiring_retry*.py`, `test_wiring_claim.py`, `test_wiring_driver_*.py`, `test_frozen_wiring_settles.py`, `test_frozen_wiring_warning.py`, `test_wiring_pass_park_holds.py`, `test_l1_pass_beside_other_rows.py`, `test_wiring_record_under_state.py`, `test_fork_answer_that_is_not_the_forks.py`, `test_protected_ports.py`, `test_protected_port_wiring.py`, `test_protected_port_call_sites.py` (an AST scan of every driver call path), `test_wiring_lag_sweep.py` (the lag sweep's decision, order, back-off, cost, and a dead-lettered pass recovered through the real consumer); `services/common/tests/test_jetstream.py`; `tests/unit/test_consumer_heartbeat_wiring.py`; `frontend/src/test/components/ReservationWiringTab.test.tsx`, `frontend/src/test/api/reservationWiring.test.tsx` | Driver calls are recorded fakes; `FOR UPDATE SKIP LOCKED` and row locks are no-ops on SQLite |
| Functional (through the service API) | `services/execution/tests/test_router_wiring_endpoints.py`, `services/execution/tests/test_wiring_status_switch_names.py`, `services/execution/tests/test_wiring_pinned_release_redrive.py`, `services/execution/tests/test_admin_settles_a_wiring_row.py`, and `services/execution/tests/test_unreleased_ports_route.py` (httpx against the app); `services/execution/tests/test_wiring_retry_claim_race_live_pg.py`, `services/execution/tests/test_wiring_record_under_state_live_pg.py`, `services/execution/tests/test_wiring_retry_due_predicate_live_pg.py`, `services/execution/tests/test_vlan_release_cas_live_pg.py`, `services/execution/tests/test_vlan_join_release_race_live_pg.py`, `services/execution/tests/test_reservation_wide_allocation_check_live_pg.py`, and `services/execution/tests/test_wiring_lag_sweep_live_pg.py` against a real Postgres | The live suites run in the `make master` and `make everything` gates |
| Integration (running stack) | `tests/integration/test_wiring_changed_reconcile.py`, `test_wiring_status_switch_names.py`, `test_l1_provisioning.py`, `test_l2_reconcile.py`, `test_vlan_assignment.py`, `test_l3_reconcile.py`, `test_l3_route_provisioning.py`, `test_l3_intent_execution.py`, `test_l2_l3_result_gating.py`, `test_ledger_teardown.py`, `test_failed_teardown.py`, `test_event_verification_gate.py`, `test_dlq_and_idempotency.py`, `test_device_set_patch_wiring.py`, `test_nats_consumer_configs_live.py`, `test_wiring_pinned_release_redrive.py` (the admin re-drive's gate and 409 only), `test_admin_settles_a_wiring_row.py`, `test_an_ended_reservation_owes_nothing.py` (one real tick on a ledger as a cut-off pass leaves it) | Drive the checked-in mock drivers; the NOS lab tiers (`tests/nos_lab/`) drive real FRR and SR Linux and are covered in `device-configuration.md` |
| Stress and load | `services/execution/tests/test_wiring_lag_sweep.py` (the two cost tests: 2,500 live reservations with no lag, 1,500 with 150 lagging, counting requests and state reads) | No load test drives fork saves, wiring retries, or teardown on a stack; `tests/load/locustfile.py` covers reservations and topology validation only |
| Browser end-to-end | `tests/e2e/test_reservation_wiring.py`, `test_wiring_switch_name_playwright.py`, `test_wiring_settled_by_hand_playwright.py`, `test_wiring_failed_row_playwright.py`, `test_wiring_layered_playwright.py`, `test_wiring_joining_port_playwright.py`, `test_l3_routing_playwright.py` | Run nightly and in the gates, not per pull request |

Not run for this document: nothing was checked against a running stack. The
live-Postgres claim suite, the integration suite, and the browser suite were read, not
run. The exception is WIRE-RETRY-13, WIRE-RETRY-14, WIRE-RETRY-19, and WIRE-RETRY-20
(issue #1190), whose live-Postgres suite
`test_wiring_retry_due_predicate_live_pg.py` was run against a used execution schema
and against an empty one, and WIRE-LEDGER-17 (issue #1501), whose tests in the
live-Postgres claim suite were run the same way on a throwaway Postgres 16, the
join side of WIRE-VLAN-4 with WIRE-VLAN-8, WIRE-VLAN-11, WIRE-RETRY-8, and the
frozen-holder read of WIRE-LEDGER-12 (issue #1413),
whose suite `test_vlan_join_release_race_live_pg.py` was run on a throwaway Postgres 16
holding foreign allocation and membership rows, and WIRE-VLAN-4's reservation-wide
check (issue #1497), whose live-Postgres suite
`test_reservation_wide_allocation_check_live_pg.py` was run on a throwaway Postgres 16
against an empty execution schema and then against one seeded with foreign rows.
The admin re-drive (WIRE-RETRY-23, issue #1199) has two live-Postgres tests in the claim
suite, run with the whole suite on a throwaway Postgres 16 against an empty execution
schema and then against one seeded with foreign rows (a frozen reservation's pinned
release rows at all three layers among them), which they left unchanged.
The admin's settle by hand (WIRE-RETRY-27 to WIRE-RETRY-31, issues #2177 and #2191) has the
unit and functional suite `test_admin_settles_a_wiring_row.py` and the live-Postgres suite
`test_admin_settles_a_wiring_row_live_pg.py`, which share the rows of
`services/execution/tests/_settle_stage.py`, and the integration file
`tests/integration/test_admin_settles_a_wiring_row.py`. No stack helper breaks a driver
package that was accepted, so a pinned pending join has no integration test. No load test
applies (one row for each call). `tests/e2e/test_wiring_settled_by_hand_playwright.py` drives
the tab's hint and the settled row.
The frozen-wiring warning (WIRE-RETRY-25, issue #1501) has three live-Postgres tests in
`test_wiring_retry_due_predicate_live_pg.py`, run on a throwaway Postgres 16 migrated
to head through migration 0022, against an empty execution schema and against one
seeded with foreign rows.
The creation record of WIRE-VLAN-8 and WIRE-VLAN-11 (issue #1769): migration 0024 was
run on a throwaway Postgres 16 whose execution schema was at 0023 and held allocations
with defined switches, which it gave an empty `created_switch_ids` with no default left
on the column; a downgrade and re-upgrade ran clean. Every execution live-Postgres
suite, `test_vlan_join_release_race_live_pg.py`, `test_vlan_release_cas_live_pg.py`,
and `test_reservation_wide_allocation_check_live_pg.py` among them, was then run on
that schema, each seeding foreign rows and asserting them unchanged. The SR Linux
driver's `created` answers were run against the NOS lab node
(`tests/nos_lab/test_srl_l2_driver_live.py`); its via-stack test and the mock-stack
integration test were not run.
The key order of WIRE-L3-21 and WIRE-L3-22 (issue #1987) has the live-Postgres suite
`test_route_pin_key_order_live_pg.py`, run on a throwaway Postgres 16 migrated to head,
seeding foreign pins and asserting every row it does not own unchanged.
The key orders of WIRE-L1-8 and WIRE-L2-7 (issue #2009) and the locked key-based writes
of WIRE-LEDGER-19 (issue #2008) have the live-Postgres suite
`test_wiring_ledger_key_writes_live_pg.py`, run on a throwaway Postgres 16 migrated to
head, seeding foreign rows on all three ledgers and asserting every row it does not own
unchanged.
The one live pin per L3 key of WIRE-LEDGER-3 and the settle step of WIRE-LEDGER-20
(issue #2007) have the live-Postgres suite `test_route_pin_one_live_per_key_live_pg.py`,
run on a throwaway Postgres 16 migrated to head through migration 0029, each test in a
scratch schema of its own seeded with pins of other keys, which it asserts unchanged;
migration 0029 itself was also run by `alembic upgrade` on that database's execution
schema at 0028 holding an ACTIVE and a FAILED pin of one key. Since #2007
`test_route_pin_key_order_live_pg.py` runs in a scratch schema too, below the index.
The one live row per L1 and L2 key of WIRE-LEDGER-3 and the settle step of
WIRE-LEDGER-21 (issue #2029) have the live-Postgres suite
`test_ledger_one_live_row_per_key_live_pg.py`, run on a throwaway Postgres 16 migrated to
head through migration 0030, each test in a scratch schema of its own seeded with rows
of other keys, which it asserts unchanged; migration 0030 itself was also run by
`alembic upgrade` on that database's execution schema at 0029 holding an L1 key with an
ACTIVE row and a pending removal, an L2 key with a pending build and an owed undo on one
allocation, and rows of another reservation and another allocation, which it left
unchanged. Since #2029 the #2009 layouts of `test_wiring_ledger_key_writes_live_pg.py`
run in a scratch schema too, below the index.
The one apply after an upgrade (WIRE-LEDGER-22, WIRE-LAG-5) has the unit suite
`test_wiring_applied_once_after_upgrade.py` and the live-Postgres suite
`test_wiring_applied_once_after_upgrade_live_pg.py`, which runs the migration and the
real sweep after it in a scratch schema of its own, on the cases both suites share
(`services/execution/tests/_wiring_applied_once.py`), against a simulated switch that keeps
its connections.
An owed L2 removal keeping its own row beside a later row of its port (issues #2132 and
#2125) has the unit suite `test_l2_owed_removal_keeps_its_row.py` (each writer, a release
failure by key beside an `ACTIVE` row of another allocation, the supersession rule, the retry channels, the teardown, the admin re-drive, the reconcile's
two saves, the per-op retry row ids, and the wiring status route), the live-Postgres
suite `test_l2_owed_removal_keeps_its_row_live_pg.py` (each writer, the release failure
by key beside an `ACTIVE` row, and the index on
PostgreSQL 16 in a scratch schema seeded with another reservation's rows and this
reservation's rows on another switch, which it asserts unchanged), the integration test
`tests/integration/test_l2_reconcile.py::test_l2_failed_leave_keeps_its_row_and_allocation_when_the_port_joins_again`
(the mock L2 driver's `remove_from_vlan` knob across two fork saves on a running stack;
since the allocation is held while the removal is owed, WIRE-VLAN-4, the second save's
join lands on the same allocation and records the same row `ACTIVE`, so the two-row
layout is staged only by the unit and live suites),
and the Wiring tab's component test of two rows of one port
(`frontend/src/test/components/ReservationWiringTab.test.tsx`). No browser end-to-end
test drives it: the state needs a switch that refuses a removal across two fork saves,
which the integration test stages through the API, and the tab renders one entry per
row with nothing merged by port, which the component test pins. No load test applies:
the change adds no query per tick beyond two indexed reads for an ordinary release row
that no other reservation reclaimed: its allocation's number by primary key, then
`port_holds_number_live`'s read of the port's `ACTIVE` rows (the partial index
`uq_l2_active_per_switch_port_vlan`) joined to their allocations by primary key.
A VLAN number held while a row still owes a removal from it (WIRE-VLAN-2, WIRE-VLAN-3,
WIRE-VLAN-4) has the unit suite `test_allocation_held_while_removal_owed.py` (the
per-pass check for each kind of FAILED row, an ordinary orphan, and a settled row; the
guarded release with no earlier read, in both directions; the apply's tail after a failed
leave and after a failed teardown removal; the four staged sequences of
`services/execution/tests/_held_allocation_stage.py`, a failed re-add on the held
allocation and then another port's removal; the reservation's own re-add; each ending
that frees the number: a removal by the tick and the manual channel on a live and an ended
reservation, a removal beside a holder in another number, the admin re-drive, the manual
retry route, a fork save, tick, or teardown that removes a pending join, an owed undo's
removal; each that does not: a row at the attempts cap until a manual retry or a save, a
pinned row of a live reservation until its port is joined again, a row whose switch is gone,
which the frozen-wiring warning counts; a join started before the teardown, whose port the
retry removes once the claim has ended; the picker's preferred and lowest-free picks, also
for a row at the attempts cap and a pinned one, a settled row and a pending join, the
reservation's own row, a number out of reach, reach on the current graph, reach through the
owing row's own switch, the one number each ending holds, a nearly full pool and one whose
last free number is held), the live-Postgres suite
`test_allocation_held_while_removal_owed_live_pg.py` (on PostgreSQL 16 in a scratch schema
seeded with another reservation's rows in and out of reach, asserted unchanged: a failed
leave, the per-pass check, and another reservation preferring the number, before and after
the removal is settled; the reservation's own re-add; the same four staged sequences,
through the real reconcile, tick, teardown, and picker; the state an earlier release left,
with and without the switch still listed; the release against a failure write in either
order, seen waiting on the row lock, and against one not yet committed), and three
integration tests in `tests/integration/test_l2_reconcile.py` on a running stack (the re-add
above; `test_l2_failed_leave_holds_its_number_until_the_retry_removes_it`: two reservations
on two cabled switches, no `delete_vlan` of the held number until the manual retry removes
the port; and `test_l2_failed_re_add_keeps_the_allocation_until_the_port_joins_again`: one
reservation on two cabled switches, one of which refuses the port's removal and its re-add,
no `delete_vlan` after the other switch's port left). No browser end-to-end test applies: no
page shows an allocation's status, and the Wiring tab's rows, which list the owed row,
render as before. No load test applies: the picker adds one read to each of its passes (one
before the allocation lock, one under it, WIRE-VLAN-2 has its cost), and the load suite's
paths make no L2 allocation. An owed removal whose port joins on another allocation
(WIRE-LEDGER-3, WIRE-LEDGER-4, WIRE-LEDGER-6, WIRE-LEDGER-8) has the unit suite
`test_owed_removal_survives_a_moved_join.py` (each writer over a pending join that is
retryable, with no reason, at the attempts cap, pinned, and claimed; the pending joins still
moved; a row that changes between a writer's read and its write; a refused insert; and the
staged sequences of `services/execution/tests/_moved_join_stage.py`: the save after the
cable with nothing refused and with the add, the define, the login, or every call refused, a
removal that keeps failing, the reservation ending, the cable first, two switches, and a
broken driver package mended or not), the live-Postgres suite
`test_owed_removal_survives_a_moved_join_live_pg.py` (the same sequences on PostgreSQL 16 in
a scratch schema seeded with another reservation's rows, asserted unchanged; two passes
writing the join at once, seen waiting on the pending join's row lock; the save against a
tick whose claim has ended and against a tick that read the row before the save; two ticks
at once), and the integration test
`tests/integration/test_l2_reconcile.py::test_l2_owed_removal_is_driven_after_a_cable_moves_the_ports_join`
(a cable created between two switches while the reservation is active). No browser
end-to-end test applies: the Wiring tab renders two rows of one port as before. No load test
applies: a write that finds a FAILED row of the port adds one read by primary key, and the
load suite's paths write no L2 membership. A port with live rows on two allocations
(WIRE-L2-2, WIRE-L2-8, WIRE-LEDGER-2, issues #2203 and #2176) has the unit and functional
suite `test_l2_steps_act_on_every_row_of_a_port.py` and the live-Postgres suite
`test_l2_steps_act_on_every_row_of_a_port_live_pg.py`, which share the staged sequences of
`services/execution/tests/_port_rows_stage.py`. The live suite adds a save that waits for a
join a tick has started, and two passes settling one pending join at once, in a scratch
schema seeded with foreign rows, asserted unchanged. The shared sequences refuse a landed
join's removal with each pinned reason a release can record, from each way the row comes to
owe it, with the cause mended before the reservation ends and after. Two integration tests
in `tests/integration/test_l2_reconcile.py` write the port's second row in the database,
since no API call leaves it on purpose
(`test_l2_one_save_removes_a_port_from_both_of_its_allocations`,
`test_l2_pending_join_beside_an_active_row_is_settled_by_the_retry`). No load test applies
(one more read per save and per retry batch, one more removal for a port in this state), and
no browser test (the Wiring tab lists one entry per row, as before). A pending join that is
assigned no VLAN number (WIRE-RETRY-8, issue #2190) has the unit and functional suite
`test_refused_join_leaves_the_batch_going.py` and the live-Postgres suite
`test_refused_join_leaves_the_batch_going_live_pg.py`, which share the staged batch of
`services/execution/tests/_refused_join_stage.py`: a full component, the refused join, and
removals, a join, and a superseded row of three reservations. The live suite adds two passes
at once, a save between a tick's refusal and its record of it, and a failure committed while
the record waits on the row lock, in a scratch schema seeded with another reservation's
rows, asserted unchanged. A fork save that is assigned no number (WIRE-VLAN-3, issue #2231)
has the unit and functional suite `test_a_refused_number_stops_only_its_own_joins.py`, whose
events come in through `process_reservation_message`: one to three components, each full or
not, with joins, a removal, or both in each, and the row the port had before. Its live tests
are in the same live suite and share `services/execution/tests/_refused_save_stage.py`. On a stack,
`tests/integration/test_l2_reconcile.py`
(`test_l2_save_refused_a_number_applies_the_rest_and_the_retry_joins_later`) writes the 4,093
allocations of one component in the database and removes them however it ends. No load
test applies (the batch size does not change), and no browser test applies (the Wiring tab
shows `last_error` as before, `frontend/src/test/components/ReservationWiringTab.test.tsx`). An exception from one reservation's L2 apply (WIRE-RETRY-26,
issue #2232) has the unit and functional suite `test_raised_apply_leaves_the_batch_going.py`
and the live-Postgres suite `test_raised_apply_leaves_the_batch_going_live_pg.py`, which
share the six-row batch of `services/execution/tests/_raised_apply_stage.py`. In the live
suite a second connection moves the row after each round's read, so the three rounds are
lost to real commits. No integration test applies (a stack cannot be made to lose three
rounds on demand), no load test (the batch size does not change), and no browser test (no
screen changes). The in-line retry's attempt count (WIRE-DRIVER-2) is asserted through the
real sandbox since #1495 (`test_wiring_driver_install_once.py`); its backoff delays are not.

The record of a build under the wiring state (WIRE-LEDGER-4) and the check of a release at its
call (WIRE-LEDGER-16) have the unit suite `test_wiring_record_under_state.py` and the
live-Postgres suite `test_wiring_record_under_state_live_pg.py`, which share the writers and
the staged batch of `services/execution/tests/_wiring_record_stage.py`. The live suite holds a
record, or a freeze, at its commit and starts the other side, for every writer on every
ledger, on a throwaway Postgres 16 whose ledgers held foreign rows, asserted unchanged. No
integration or browser test applies: no route holds a transaction open or chooses what one
retry batch loads, and no answer or screen changes. No load test applies: each round of a record
makes at most one read of the wiring state (two for a delta that finds no ACTIVE pin on a
frozen reservation), and the first record of a reservation makes an insert and one more read.

A join recorded before it is driven, and the one predicate of the release (WIRE-L2-9,
WIRE-VLAN-4), have three suites. `test_l2_join_start.py` is the write alone: the row it
takes, what refuses it, the length of its claim to the second, its commits, and a scan that
every `add_to_vlan` of the service is driven by the function that starts the join.
`test_a_join_is_recorded_before_it_is_driven.py` and
`test_a_join_is_recorded_before_it_is_driven_live_pg.py` share the stage of
`services/execution/tests/_started_join_stage.py`, whose switches are sets of (switch, port,
VLAN): seven interruptions of a join, from a start that is refused to a result that is not
stored, by fifteen passes over the reservation, and the random histories of
`services/execution/tests/_join_histories.py`, asking after every step that each number a
port is in is held, and at the end that nothing is. The live suite adds the lock orders of
the start against a release and a freeze, two replicas, and a save beside a tick. The
integration test
`test_l2_join_is_on_the_status_before_the_switch_answers_and_keeps_its_vlan` reads the row
on a running stack while a slow mock switch is inside the call; it does not wait out a
claim, whose shortest length is minutes. The browser test
`tests/e2e/test_wiring_joining_port_playwright.py` reads `CONNECTING` on the Wiring tab. No
load test drives fork saves; a first join adds one commit, which `test_l2_join_start.py`
pins. The rows an upgrade writes (WIRE-LEDGER-23) have the unit suite
`test_joins_of_the_run_history.py` and the live-Postgres suite
`test_joins_of_the_run_history_live_pg.py`, on the run histories of
`services/execution/tests/_run_history_rows.py`, through the real migration and then the
real retry. No integration or browser test applies: a stack starts at the head.

One pass at a time on a port (WIRE-L2-10) has two suites and a scan.
`test_one_pass_drives_a_port.py` drives a save through the consumer's handler beside a retry,
each held at any driver call by `services/execution/tests/_one_pass_stage.py`: the allocation
of the owed removal, the step the save stops at, and the order of the switch's answers and of
the records, as one table; each request of both passes lost or answered wrongly; the writers by
key, one by one. `test_one_pass_drives_a_port_live_pg.py` runs the same table with an engine
for each pass and adds the row locks: both parties at the same moment, and each held at its
commit while the other waits. `test_every_l2_write_asks_who_holds_the_row.py` reads the source
for a function that writes on a membership row and names no question of who holds it; its
docstring lists the writes it does not see. No integration test holds a removal of a
running stack open for a save; the live suite runs the same functions on the same locks. No
load test applies, since no request or driver call is added, and no browser test, since the
Wiring tab renders rows and a version it already knows.

A retry's join on an allocation that may not reach the switch (WIRE-RETRY-32) has the unit and
functional suite `test_a_retry_asks_whether_its_join_is_reached.py` and the live-Postgres suite
`test_a_retry_asks_whether_its_join_is_reached_live_pg.py`, on the stage of
`services/execution/tests/_reach_stage.py`, a reservation on two switches whose cable is removed
and put back: every state of the allocation through the tick, the manual retry, and its route;
each way cabling's answer is lost or misshapen; and a save, another retry, and the end of the
reservation at each step of the move. The live suite adds two passes begun at the same moment
over many rounds, and the move and a save's start in both orders on the rows' locks. The
integration test `test_l2_pending_join_moves_to_the_allocation_that_reaches_its_switch` in
`tests/integration/test_l2_reconcile.py` removes a cable of a running stack under two joins that
wait, and writes the switches the allocation lists in the database. No load test
applies: a pass makes one request to cabling more for each switch with a pending join, and one
for each other switch the allocation lists when its stored fabric is not the current one. No
browser test applies: the Wiring tab shows rows of a kind it already knows.

An owed create (WIRE-VLAN-15, WIRE-STATUS-15) has the unit and functional suite
`test_an_owed_vlan_is_created_without_a_save.py` and the live-Postgres suite
`test_an_owed_vlan_is_created_without_a_save_live_pg.py`, on the stage of
`_owed_define_stage.py`: a reservation whose ports are joined across switches on which it has none,
through the service's own save, tick, manual retry, and status route. The live suite puts a tick
beside every other pass, with the pass slot and with the claim alone between them, and beside the
delete of the same VLAN. The mock driver's `mock_fail_actions` refuses the create on a stack
(`tests/integration/test_l2_reconcile.py`), and one browser test reads the tab. There is no load
test: a tick sends one statement more when nothing is owed, which both suites count.

A released number that waits for its delete (WIRE-VLAN-14) has the unit and functional suite
`test_a_released_number_waits_for_its_delete.py` and the live-Postgres suite
`test_a_released_number_waits_for_its_delete_live_pg.py`, on the stage of
`services/execution/tests/_number_hold_stage.py`, whose switches keep the VLANs they were told:
every pass that releases an allocation, and the undo, with the number asked for at each step; each
way a delete is given up; and a pass cut off at each step. Three tests read the service's source: one
function assigns a number, one starts each of the two changes of a definition, and one releases an
allocation. The live suite adds an undo's hold beside an assignment that is not committed, a release
beside other passes over many rounds, the plan of the picker's read, and the migration. The
integration test `test_a_released_number_is_assigned_again_after_its_delete` in
`tests/integration/test_l2_reconcile.py` runs two saves and the end of one reservation on a stack. No load test
applies: an ordinary save makes no statement more, and a delete one. No browser test applies: the
Wiring tab shows rows of a kind it already knows.

A joined port's number, counted on its own switch (WIRE-VLAN-2, WIRE-VLAN-11), has the unit
and functional suite `test_a_joined_port_keeps_its_number_counted.py` and the live-Postgres suite
`test_a_joined_port_keeps_its_number_counted_live_pg.py`, on the stage of
`services/execution/tests/_joined_number_stage.py`: a table of every state of an allocation and
the row on it, each with the picker's two choices, the release's check, and what ends the count;
the same rows as the asking reservation's own; and, through the real handler and the teardown, a
save beside a port that is joined, the release of a second allocation of the number, and each
way the port leaves. The live suite adds a writer on another engine between the picker's reads
and before a release's check, two saves begun at the same moment over many rounds, and the
picker's statements, results, and lookups with 10,000 joined rows. The integration test
`test_a_joined_port_whose_cable_is_removed_keeps_its_number_counted` in
`tests/integration/test_vlan_assignment.py` removes a cable of a running stack under a joined
port, and writes the number and the switches the allocation lists in the database. The load
suite has no case of its own for it: its paths make no L2 allocation. No browser test applies:
no page changes.

A row written since a retry read it (WIRE-CLAIM-12) has the unit suite
`test_a_row_written_since_a_retry_read_it.py` and the live-Postgres suite
`test_a_row_written_since_a_retry_read_it_live_pg.py`, on the stage of
`services/execution/tests/_older_fork_stage.py`: for each layer a retry whose read of the fork
is followed by newer saves, through the real handler and the real retry, and on PostgreSQL the
settle and the save's failure in both orders and the migration on tables that hold rows. No
integration, load, or browser test applies: the window is inside one read of the fork, no
driver call or request is added, and no answer changes.

## 13. Known limits and gaps

### Open defects

- Not yet filed, what #1413 leaves of an owed removal (WIRE-VLAN-4):
  - A removal that keeps failing keeps the row owing it until its attempts reach the
    retry cap; from then on the tick does not drive it (WIRE-RETRY-13), while a manual
    retry (WIRE-RETRY-1) and the terminal teardown still do. Each successful removal
    turns the row into a pending join with attempts 0, so a row whose joins keep losing
    to releases never reaches the cap. A removal that fails with a pinned
    non-retryable reason (a deleted switch, a broken driver package) records that reason in
    place of the landed add's: the row still names the number, but the tick no longer
    selects it; on an ended reservation only the admin re-drive drives it (WIRE-RETRY-21,
    #1199), and only when that reason is a broken package (a deleted switch is never
    re-driven). Such a row no
    longer counts as owing a lost join's undo either: the apply drives joins on the
    port again (`membership_owes_undo` is false), and the terminal teardown no longer
    removes its port (of these reasons its owed-row filter selects
    `JOIN_UNDO_PENDING_REMOVAL`). This item is about the two reasons of #1413: a row under
    `LANDED_JOIN_PENDING_REMOVAL` keeps that reason behind a pinned one, so the teardown still
    drives it (WIRE-LEDGER-16). A row of this item still owes a removal from its number, so
    no writer moves it off that number: a later join records a row of its own.
  - The check for a live membership holding the number on the port and the
    `remove_from_vlan` after it are two steps, as in WIRE-VLAN-11: a membership of that
    number joined on that port between them loses its port. In a lost join's undo, the
    reconcile's removal of a stale join (WIRE-STALE-2, #2092), and a retry (WIRE-LEDGER-16)
    the check runs at the row's own step, right before its removal. In the terminal teardown
    (WIRE-TEARDOWN-6, #2081) it runs at the row's park, before the layer's first driver call,
    so there the window runs from the park to the row's turn in the switch walk.
  - An exception from the undo, or from the frozen park's undo (after its
    `l2_frozen_join_undo_failed` line), ends the rest of that pass after the row's
    write: the switch's remaining operations and its logout, the later switches, and
    the pass's allocation releases are not driven; the event is redelivered as for any
    other exception in it, and a retry pass stops that reservation's L2 rows (WIRE-RETRY-26).
  - The two device models of WIRE-LEDGER-16, and an uploaded driver that ignores the
    contract of WIRE-L2-3. Since #2202 the driver contract requires that
    `remove_from_vlan` touch only the VLAN it names, whichever model the switch follows
    ([DRIVERS.md](../DRIVERS.md), "A removal touches only the VLAN it names"). In this
    repository `drivers/srl_l2` is pinned to it through the shared checks of
    `drivers/layer2_contract.py`, in `tests/unit/test_layer2_driver_contract.py`
    (`test_srl_l2_removal_touches_only_the_vlan_it_names`) against an in-memory switch
    and in `tests/nos_lab/test_srl_l2_driver_live.py`
    (`test_a_removal_touches_only_the_vlan_it_names`) on the lab node; the two seeded
    stubs contact no device, and only their recorded text is pinned to the safe shape
    (`test_a_seeded_stub_records_the_read_before_the_change`); `drivers/mock_l2` keeps
    no state, so it has no other membership to touch. HERD cannot enforce the contract on
    an uploaded package: no upload or load check looks for it, and HERD does not know
    which model a switch follows. So each effect below on a one-access-VLAN device needs
    a driver that ignores the contract; with one that keeps it, a removal naming a
    number the port is not in leaves the port where it is. The order of the passes and the
    ledger are the same either way. A removal owed on one number is driven while the port is
    in another number, of the same reservation or of another one (WIRE-LEDGER-16): on a
    per-number device it takes the port out of the first and leaves the second, and on a
    one-access-VLAN device with a driver that sends `no switchport access vlan <N>` without
    reading the port's access VLAN first it resets that VLAN under the `ACTIVE` membership,
    unless the device ignores or rejects a number the port is not in (not verified here);
    the ledger then names a membership the device no longer has, and no pass drives an
    `ACTIVE` row again. When the two numbers are equal the removal is not driven.
  - A replica on code from before WIRE-L2-9 does not follow it, so every execution replica
    is stopped before one on this release starts (`docs/OPERATIONS.md`, "L2 memberships left
    by an earlier release").

### Limits by decision

- Issue #2026 retries an L1 connect's lost insert once (WIRE-LEDGER-11). A connect whose
  insert loses twice in a row (another connect of the pair committed inside its one
  retry) records no row for its reservation, as every insert lost to another
  reservation did before #2026, and logs `l1_connect_insert_lost_twice`. The
  cross-connect both connected is then named only by the second winner's row: that
  reservation's teardown disconnects it, and this reservation's releases nothing for
  the pair; when that row too has left `ACTIVE` by the second re-read, no `ACTIVE` row
  names the pair. It needs three reservations driving one matrix pair at once, which
  cabling's port claims do not allow in ordinary operation; an unbounded retry could
  loop for as long as connects of the pair keep landing. A re-read that finds no
  `ACTIVE` row cannot say whose the winning row was: when it was this same
  reservation's, from another pass connecting the pair at the same time, and this
  reservation's own disconnect released it before the re-read, the record runs once
  more and records the pair `ACTIVE` with its intent gone, for the next full reconcile
  or the reservation's teardown to remove.
- A row the retry tick selects but cannot drive because an upstream read fails during
  its layer's retry (intent, switch, template, or fabric; either direction) is left
  unchanged with no attempt counted, so during that outage a batch of such rows delays
  newer rows of its ledger. A failed switch, template, or fabric read stops only its own
  reservation's rows of that layer for the tick, counted in `skipped_upstream`, while
  the rest of the batch is driven (WIRE-RETRY-13). Recorded in issue #1190, PR #1198,
  issue #1204, and the module docstrings of `wiring_due.py` and
  `wiring_retry_service.py`.
- What still ends more than one row of an L2 pass (issues #2190 and #2231 contained a
  component with no free number, WIRE-VLAN-3):
  - a fork save whose allocation lost to concurrent writers five times (WIRE-VLAN-2) ends its
    event before the L2 pass drives anything, so that save's removals and its L3 pass wait
    for the redelivery, or, after the fifth delivery, for the lag sweep (WIRE-LAG-1);
  - an exception that is neither a refusal nor a failed upstream read (a database error,
    a ledger write that lost every round, WIRE-LEDGER-3, an exception from a lost join's
    undo), raised while a reservation's rows are applied, ends a save's pass at the row it
    met, and in a retry the L2 rows of that one reservation (a manual retry answers 500);
    the tick applies the other reservations, and both channels release the allocations of
    the rows they settled as superseded (WIRE-RETRY-26). Rows already recorded keep their
    state. The tick counts no attempt, so a row whose apply raises on every pass is tried
    for good and takes a batch slot each time, and its line names the exception's class with
    no traceback (a manual retry that drives the row and meets the exception raises it, and
    the server logs its traceback; while the row's drive claim is live a manual retry reads
    it `in_progress` and does not drive it). When the read-back raises too, the tick logs
    none of these lines and `skipped_error` is 0;
  - such an exception raised by an L2 retry pass outside the applies ends the pass, the
    tick's whole L2 batch included. Raised before the applies (a settle, the intent or
    fabric reads, a refusal's record) or by the read-back after them, it also leaves
    unreleased the allocations of the rows the pass had settled as superseded: those rows
    are `RELEASED`, so no later tick selects them, and the reservation's next full
    reconcile or its teardown releases the allocation, or, on an ended reservation, a
    later retry pass that applies another row of it.
- The reservation-wide allocation check (WIRE-VLAN-4) runs at the end of a full L2
  reconcile or a terminal teardown that completes, and, on a frozen reservation, after
  each retry pass's apply of the reservation's rows (also one that raised an `Exception`).
  An allocation a raised pass left with no member stays ACTIVE until the next such pass
  completes: the redelivery, a later save or heal, or the teardown, and on a frozen
  reservation the retry pass itself. A retry pass of a reservation that is not frozen does
  not run it; the next full reconcile or the teardown does. What can still leave a
  memberless allocation ACTIVE for good on an ended reservation:
  - a retry pass whose apply raised after a removal committed and whose check then raised
    too (the database not answering), or that was cancelled or whose process died, when no
    FAILED row of the reservation is left for a later retry pass to select (the tick
    selects rows, not reservations);
  - the allocation a FAILED row names when no pass drives that row: a pinned-reason build
    row left FAILED intended `ACTIVE` on a frozen reservation, whose add may have landed on
    that number, and a release row with a pinned reason until the admin re-drive removes it
    (WIRE-RETRY-21, #1199; never for a deleted switch). Each waits for an admin to settle it
    by hand (WIRE-RETRY-27), and so does an allocation of the item above, while the
    reservation has a row to settle or one settled so. The number stays allocated rather than
    handed out while the port may still be in it.

 Recorded in issue #1497, ADR 0018 (D11, draft), and the docstring of
 `_release_reservation_orphaned_allocations`.
- A line whose pass died while the switch was asked for it waits for the end of that pass's
  claim before any other pass drives it (WIRE-STEP-1): at the defaults up to 300 seconds from the
  start for a port pair or a removal from a VLAN, 420 for a join, and for an L3 switch 300 from
  the start or from the last renewal, whatever the number of routes (WIRE-CLAIM-13). Then the next
  retry tick drives it. Until then the Wiring tab
  reads `CONNECTING` or `DISCONNECTING`, the event that is delivered again leaves the line to
  that claim, and neither a manual retry nor an admin's settle takes the row. A restart of
  execution during a save ends the save so. By the owner's decision
  of 2026-12-28 on joins the wait is not shortened: the claim covers the worst case of the driver
  call once a worker thread has taken it, and the call may still be running. Recorded in the
  docstrings of `start_l2_join` and `wiring_step`.
- What a switch holds that no ledger row ever named stays there. A pair a person connected with
  a run of their own, for the reservation or not, is in no ledger, so neither the end of the
  reservation nor a save takes it apart unless the save connects the same pair first
  (WIRE-RETRY-33). Giving such a run a row would make HERD undo by itself what a person did by
  hand, which is the owner's to decide.
- A build that may have landed and then failed for a reason no retry drives (a broken driver
  package, a missing template, withheld fields) has that reason on its row, which does not say
  that a switch was asked before. A save that drops the line and the end of the reservation leave
  such an L1 or L2 row `FAILED` (WIRE-STALE-1, WIRE-TEARDOWN-6), and an admin settles it after
  checking the switch.
- A retry of a live reservation that is cut off between the release of an allocation's last row
  and the release of the allocation leaves the number assigned. Nothing is on a switch then and
  no row is due, so the next save or the end of the reservation frees it (WIRE-VLAN-4).
- A create_vlan whose pass was cut off before it was recorded leaves the VLAN on the switch with
  the allocation naming the switch in its scope, so the next pass creates it again, finds it
  there, and does not count it as HERD's own (WIRE-VLAN-10). It is then never deleted. An empty
  VLAN stays; no row can tell whether it was there before.
- An allocation is held from the write that records a row on it (WIRE-VLAN-4),
  and the number of a `RELEASED` one from the write that makes a row owe a removal from
  it (WIRE-VLAN-2). An assignment made before that write is not changed, and the row is
  driven like any other. WIRE-VLAN-2 is judged when an allocation is made, so a cable
  added later is not re-checked. During a rolling deploy, a replica
  on code from before this rule does not apply it. Recorded in the docstrings
  of `release_allocation_if_orphaned` (a row written after the release) and
  `vlan_service.py` (a cable added later).
- When a cable change put two allocations of one reservation in one component, a port's
  next join resolves the older one (WIRE-VLAN-1), and its pending join on the other is
  parked there as an owed removal (WIRE-LEDGER-3). The retry drives that removal, not
  the save, so after a join that landed, as for every owed removal beside a join (Open
  defects, the two device models): on a one-access-VLAN device whose driver ignores the
  contract of WIRE-L2-3 it may reset the port's access VLAN under the `ACTIVE` membership
  when the two numbers differ; when they are equal it is settled with no driver call once
  the join is `ACTIVE`. The row does not record whether it owed a removal, so this holds as
  well for a pending join that owed
  none, one whose add was never driven or whose reason is pinned included: on such a
  device with such a driver its port's join can end `ACTIVE` on the older allocation with
  the port's access VLAN reset, where moving the row, as before, drove no removal. It holds
  too for a pending join parked because its port is `ACTIVE` on another allocation
  (WIRE-L2-8), whose removal no pass drove before the reservation ended or a save dropped
  the port. By decision the order stays: the save does not drive the removal before the
  join. A
  pending join on a `RELEASED` allocation is moved with no removal. On code that keeps an
  allocation while a `FAILED` row names it, such a row owes none; for one an earlier
  release left, the row does not record whether it owed one (`docs/OPERATIONS.md`, "L2
  memberships left by an earlier release"). Recorded in the docstrings of
  `_pending_join_elsewhere` and `_park_moved_join`.
- A port may have an `ACTIVE` row on each of two allocations: left by an earlier release, or
  by a pass that recorded its join after its claim had ended and another pass had joined the
  port. No pass changes the two rows while a save keeps the port, by decision (#2203):
  settling them would need a rule for which row leaves and for the order of the calls on the
  switch. One save without the port (WIRE-L2-2) or the end of the reservation removes the
  port from both numbers.
- A pending join of a port that is `ACTIVE` on another allocation is settled by the pass
  that meets it (WIRE-L2-8), not refused when it is written: until a retry pass loads it or
  a save's reconcile runs, both rows stand. One at the attempts cap waits for a manual retry
  or a save, and one with a pinned reason for a save that keeps the port (one that drops it
  leaves the row, WIRE-STALE-1), since no tick selects either (WIRE-RETRY-13,
  WIRE-RETRY-14); the end of the reservation settles the first, and leaves the second as it
  leaves every pinned pending join (WIRE-TEARDOWN-6).
- Cabling's own "no fork" (a 404 with the detail `Fork not found`) converges a
  reservation's wiring to nothing (WIRE-ORDER-6), while every other answer that is not a
  readable fork, any other 404 included, defers. Recorded in the docstring of
  `_fetch_fork_intended_wires` and in issues #460 and #2283.
- The check of WIRE-LEDGER-16 is made at each release's own driver call: by the reconcile
  and the teardown on L1, and by a retry pass on L1 and, by the own-number rule, on L2. A
  retry pass also asks the rule of its whole batch before the first drive. The check is
  made once for the attempts of a call (WIRE-DRIVER-2): a row recorded after it is not
  read. A `FAILED` row settles nothing, and on L1 rows of one reservation are not compared
  with each other
  (`test_retry_no_supersession_when_active_row_same_reservation_fires_driver`).
  `created_at` is the time a row was recorded, or the time a later connect was recorded on
  it while it was `FAILED`.
- A pair past the retry cap has no automatic path, with the retry channel on or off
  (WIRE-STALE-5): it waits for a manual retry or for its line to change. Recorded in ADR
  0007 (the amendment for issue #2283).
- The fork version is stamped even when rows were left FAILED (WIRE-ORDER-10); the
  failed rows are the retry channels' work. Recorded in ADR 0007 (Decision 6).
- A pinned-reason row is never retried and never
  settled by the stale-intent pass (WIRE-RETRY-4, WIRE-STALE-1); recovery is a fork
  re-save, which needs an ACTIVE reservation. An unpaired hop is settled by the save that
  pairs or drops it, or by the end (WIRE-RETRY-33); a build row of a switch that could not be
  driven stays `FAILED` after a save that drops its pair, since the row does not say whether
  an earlier connect of the pair may have landed. On an ended reservation an admin can
  re-drive a release row pinned by a broken package or a missing template once that is
  fixed (WIRE-RETRY-21, issue #1199, owner decision 2026-11-25: a manual action, never
  the tick); every other pinned row, a deleted switch's in particular, is driven by nothing
  in HERD: an admin checks the device by hand and settles the row (WIRE-RETRY-27,
  TROUBLESHOOTING.md). A pinned build row the
  teardown leaves FAILED intended `ACTIVE` (WIRE-TEARDOWN-6 (a)) is not re-driven either,
  since the re-drive only removes, and ends the same way. Recorded in ADR 0007 (Decision 5), the comment on
  `NON_RETRYABLE_REASON_PREFIXES`, and the docstring of `redrive_pinned_releases`.
- What is left of a frozen reservation's unsettled wiring after #1501 (WIRE-LEDGER-17,
  WIRE-TEARDOWN-6), each recorded in issue #1501. By the owner's decision (piece 4) no
  further pass settles these; each one that leaves a row not `RELEASED` (the second
  and the fifth) is reported, an hour after the freeze, on the
  `wiring_frozen_unsettled` line until the row settles (WIRE-RETRY-25;
  `docs/TROUBLESHOOTING.md` has what an operator does next). The line does not see: a
  row that reads `RELEASED` while the device disagrees (the first item below); a VLAN
  definition left on a switch under a `RELEASED` allocation (`defined_switch_ids`,
  WIRE-VLAN-11 and the `vlan_delete_*` lines; a delete skipped because the number was
  re-allocated keeps the list by design, and so does a switch where the VLAN was
  already present or the driver did not answer `created` (#1769), so the list cannot
  tell a leak from a superseded or pre-existing definition); a reservation whose terminal event was never handled, so
  never froze (a dead-lettered terminal event, "Inspecting the NATS DLQ" in
  `docs/OPERATIONS.md`); and dynamic instances, which have
  their own ledger. It has no acknowledgement: a row no channel can settle (a deleted
  switch's pinned row, a held build left FAILED intended `ACTIVE`) is reported for as
  long as it is not `RELEASED`, on a line repeated once an hour while nothing changes,
  until an admin settles it by hand (WIRE-RETRY-27). HERD does not check what that admin
  says, so the switch is checked first (`docs/OPERATIONS.md`, "Settling a wiring row by
  hand"). An `ACTIVE` row of an ended reservation
  (a terminal event that was dead-lettered after the freeze) is not settled by hand; replay
  the event ("Inspecting the NATS DLQ" in `docs/OPERATIONS.md`).
  - The teardown does not park a FAILED intended-`ACTIVE` L1 row whose key is in the
    ACTIVE list it read. Before #2029 that was the twin of an ACTIVE row of one
    key, which only a concurrent-insert race created, left `FAILED` intended `ACTIVE`
    over a pair the ACTIVE row's disconnect had cleared (and before #2009 the release
    raised `MultipleResultsFound` on such a key, which aborted the teardown before L2
    and L3). Since #2029 a key holds one live row (WIRE-LEDGER-3), and the teardown reads
    the FAILED rows first, so the skip meets only a row recorded ACTIVE between the two
    reads, which is disconnected with the ACTIVE ones.
  - Moving the reconcile's park to the row's own step (#1823) widens that build-claim
    window (the #1481 limit). Before, the park at the start of the pass flipped the row
    to the release direction, so a retry that read the intent before the save could
    claim it as a build only before the pass started; now the row stays a FAILED
    build, unclaimed, until the reconcile reaches its step, and such a retry can claim
    and connect it any time before that. The window is everything the reconcile does
    ahead of the row, with no fixed bound: at the defaults each switch ahead costs up
    to 251.6 s of reads and driver load and 90.6 s per login, removal, build, and
    logout, so an L1 row reached last on the tenth of ten switches of 50 pairs waits up
    to about 13.7 hours (49,446.8 s), and an L2 or L3 row also waits for the whole L1
    pass, and the L2 pass, ahead of it. The outcome: a build that finishes before the
    step leaves the row `ACTIVE`, and the reconcile's park answers it as it is and the
    pass removes it through the release gate (one connect, then one removal, the row
    `RELEASED`; before the fix for this the park declined an `ACTIVE` row and the wire,
    membership, or route stayed on the switch). A build still running at the step is left to
    its holder on every layer, and the version is applied again (WIRE-CLAIM-11).
 - The teardown's hold is kept one switch's walk at a time, sized from worst cases
    (`switch_walk_budget`, renewed at the start of each switch by `ParkHolds.renew`): a
    switch whose actions spend longer outside their timers than the per-action
    allowance, or a database far slower than the allowance assumes, can outlast it, as
    a claim can (WIRE-CLAIM-3), and a renewal then finds the rows another pass took
    and skips them. A process that dies mid-teardown leaves the rows it had not
    finished held until one switch's walk after the start of the switch it died on (or
    after the park, before the layer's first switch), and the tick removes them only
    then, while the manual retry reports them `in_progress`. At the defaults that is 13
    minutes for a switch of one row and 88 minutes for a switch of 50 rows (where one
    hold for a layer of ten such switches was about 14 hours). An L3 pin is held for 5
    minutes from the last renewal, whatever the number of routes (WIRE-CLAIM-13). With
    `EXECUTION_TIMEOUT_SECONDS` under 20 and `ALLOW_DRIVER_PIP_INSTALL` off, its default, that
    hold is shorter than the worst case of one switch's reads and driver load, in which nothing
    is renewed, so a retry may take a pin the teardown has not reached; the teardown then finds
    it lost and leaves it to that retry.
  - Nothing can renew an L3 pin's claim while its pass waits for one driver call. A call that
    waits for a free worker thread, or whose process is paused, past the end of the claim lets
    another pass take the pin and drive it. The first pass starts nothing more, but that one call
    may land after the other pass's. The switch then has a route that no pin names, when the other
    pass built other routes, or removed them all and recorded that only after the first pass had
    looked; or it misses a route that an `ACTIVE` pin names, when the call was a removal. Nothing
    repairs that by itself (WIRE-CLAIM-13). A second execution host whose clock is ahead by more
    than the margin without one call's worst case, 91.6 seconds at the defaults, can take a pin in
    the same way while its holder waits for a call that keeps to its timeouts.
  - The reconcile parks a stale row only when it reaches the row (#1823), so a pass
    that ends before that leaves the row FAILED intended `ACTIVE` with its attempts.
    The redelivered reconcile settles it again, and so does a retry's intent
    revalidation while the row is under the tick's attempts cap. A row at or over the
    cap is settled by the next wiring_changed reconcile that reaches it (any save), by the manual retry (which ignores the cap), or, when the reservation
    ends, by the terminal teardown, which parks and removes it (WIRE-TEARDOWN-6, unless
    its reason is a pinned one). So no automatic path settles it only while the
    reservation stays active and no such reconcile comes. Before #1823 the park at the
    start of the pass reset its attempts first.
  - A removal doubled in either of these windows (the held L3 pin of the teardown, and
    a held L3 build the reconcile parks) is idempotent on the device. When the
    pass that takes no claim (the teardown or the reconcile) is the later of the two
    and its removal fails after the tick's released the row, its key-based failure
    write finds no row of the key that is not `RELEASED` and inserts a new FAILED
    intended-`RELEASED` row, which the tick then removes again. When the tick is the
    later and its removal fails after the other released the row, its failure write is
    by row id, matches no FAILED row, and writes nothing.
- Only an event's status is corroborated, not its device ids (WIRE-GATE-5), and NATS
  itself has no authentication. Recorded in the comment above
  `_EVENT_CORROBORATION_RULES` and in [SECURITY.md](../../SECURITY.md).
- A switch that keeps adjacency but loses its routing intent keeps its installed routes
  (WIRE-L3-6). Recorded in the ADR 0014 phase 3 amendment (addendum X4).
- A failed `delete_vlan` leaves an empty VLAN defined on the switch while the allocation
  is released (WIRE-VLAN-11), and a switch that leaves the definition scope keeps its
  definition until last-free. Recorded in issue #442 and the docstrings of
  `_release_orphaned_allocations` and `_refresh_allocation_scopes`.
- The L2 `create_vlan` pre-pass runs before any per-row retry claim, so two channels may
  both define a VLAN; `create_vlan` must succeed on an already-defined VLAN. Recorded in
  [DRIVERS.md](../DRIVERS.md) and the docstring of `_define_pending_for_allocations`.
- An L3 route pin is per reservation and has no supersession settlement
  (WIRE-LEDGER-16). Recorded in the docstring of `_reattempt_l3_rows`.
- VLAN uniqueness is checked when an allocation is made (WIRE-VLAN-2). A cable added
  later that joins two components already holding the same number, or removed under a
  live allocation, is not re-checked; there is no reconcile. What is asked again is whether
  the reservation's allocation reaches a switch before a port of it is joined, by a save
  (WIRE-VLAN-1) and by a retry (WIRE-RETRY-32). A port that is joined, or whose join is on
  its way when the cable is removed, stays on its allocation. From the write that starts the
  join its number is counted as in use on its switch, whatever the allocation lists
  (WIRE-VLAN-2), until the row is settled. Recorded in issue
  #1003 and the module docstring of `vlan_service.py`.
- An owed create is tried by the tick up to the attempts cap of a row (WIRE-VLAN-15), which a
  switch that is down for some minutes uses up. The Wiring tab goes on showing it as failed, and a
  manual retry or a save creates the VLAN. A pass that was killed while it asked a switch
  for the VLAN leaves its claim, so for at most 5 minutes at the defaults the redelivered save leaves that switch and
  the ports on it to the tick. A create that was under way when a save took its switch off the
  path is not undone: the VLAN is recorded, stays, as on any switch that leaves the scope, and is
  deleted when the allocation is released.
- A released number is held for a delete by a time (WIRE-VLAN-14), on the clock of the host that
  runs the pass, as the row claims are: a second execution host whose clock is ahead by minutes reads
  the hold as over that much sooner. An execution replica on code from before migration 0039 neither
  sets a hold nor counts one, so every replica is upgraded before the rule holds. Both are recorded in
  the docstring of `NumberHold`. A process that is suspended between its last look at the hold and the
  delete, for longer than what is left of it, still sends the delete; and a switch may carry out a
  delete whose call has timed out after the hold has ended.
- A release whose supersession cannot be judged (cabling unreachable while another
  allocation holds the number) leaves the VLAN defined on its switches (WIRE-VLAN-11);
  nothing re-drives that delete. Recorded in issue #1065 and the docstring of
  `_release_orphaned_allocations`.
- A release leaves the VLAN defined on its switches while a membership row on one of them
  keeps the number in use through another allocation (WIRE-VLAN-11). Nothing re-drives that
  delete, also once the row is settled. A later allocation given the number finds the VLAN
  present, joins its ports to it, and leaves it defined at its own release. Recorded in the
  docstring of `find_superseding_allocation`.
- A release whose switch or template read fails (inventory answered anything but the
  record or a 404, such as a 5xx, a 401 or 403 during an `INTERNAL_API_TOKEN` rotation,
  or a malformed body, or could not be reached) leaves the VLAN defined on the switches
  its deletes did not reach, with the allocation released (WIRE-VLAN-12); nothing
  re-drives that delete. The owner chose to fail open and release rather than keep the
  allocation `ACTIVE` until a delete can run: a VLAN definition left on a switch after a
  failed, unjudged, or upstream-stopped delete is accepted, and leaving the switch in a
  known-good state is the L2 driver author's responsibility for their network, for
  example a driver that defaults its ports and prunes VLANs it finds unused when it
  first logs in to the switch.
  Recorded in issue #1209, [DRIVERS.md](../DRIVERS.md), and the docstring of
  `_release_orphaned_allocations`.
- The switch name read of the wiring status fails open (WIRE-STATUS-12): with inventory
  down or answering something unusable, every row's `switch_name` is null and the tab
  says `Switch name unavailable`, never the id. A non-admin owner reads the name of a
  switch their own device list does not show (WIRE-STATUS-11), and the name only.
  Recorded in issue #2139 and the docstring of
  `services/execution/app/services/device_names.py`.
- HERD removes from a switch only what HERD put there (WIRE-VLAN-11, #1769), so a VLAN
  is left on a switch at release whenever its `create_vlan` there did not answer
  `created: true`: the VLAN was already there, the driver does not answer `created` (any
  driver written before the key existed), or the allocation was made before execution
  migration 0024 recorded creation. One consequence: a VLAN HERD created and then left
  behind (the case above) is found present by a later allocation of the same number and
  is left again. Each such release logs `vlan_delete_skipped_not_created` with the
  switches; removing a VLAN HERD made is an operator task (`docs/TROUBLESHOOTING.md`).
- The creation record of WIRE-VLAN-8 is only as good as the answer it records, and it
  errs both ways (#1769). It leaks, leaving HERD's own VLAN on the switch at release,
  whenever a `create_vlan` that did create the VLAN is asked again before its answer is
  recorded, since the second answer finds the VLAN present: an in-line retry after an
  attempt that failed or timed out but landed (the answer read is the one of the
  attempt that succeeded), the WIRE-VLAN-9 retry on a later apply after every in-line attempt failed
  but one landed, and a crash or database error between the driver's success and the
  commit of `record_allocation_defined` (the switch stays pending and the next pass finds
  the VLAN present). These err in the safe direction. The run of an in-line retry
  records only the attempt that succeeded, so the earlier attempt is told apart by its
  `create_vlan` log line, which names the switch in `device_id`, inside that run's
  window: `wiring_driver_call_failed` when it returned failure, a timeout included, or
  `wiring_driver_call_raised` when it raised (WIRE-DRIVER-10, #1791);
  `docs/TROUBLESHOOTING.md` (`vlan_delete_skipped_not_created`) says how to read them,
  the log's whole-second timestamp against the run's window included. Neither line
  carries the VLAN number, so two runs for different VLANs that overlap on one switch
  cannot be told apart by device and time. A switch recorded this way is
  named in the release's `vlan_delete_skipped_not_created` line; in the crash case, an
  allocation released before any later pass records the switch has it in neither list,
  and no line names it. The record fails toward deleting in one known way: a driver
  whose read before the change and the change itself are not atomic reports
  `created: true` for a VLAN another actor created between the two, and HERD then deletes that
  VLAN, with what the other actor bound to it, at release. This is the one known way
  WIRE-VLAN-11's rule fails toward deleting. The checked-in `srl_l2` driver is such a
  driver: it reads the running configuration, then stages and commits the network
  instance, and nothing in the driver holds the two together. Recorded in issue #1769,
  [DRIVERS.md](../DRIVERS.md), the docstring of `_run_vlan_definition_op` (the in-line
  retry), and the `srl_l2` driver's module docstring (the window).
- The database sessions of the wiring paths set no `lock_timeout` (and no
  `statement_timeout`): execution's engine, built by `herd_common.database.make_database`,
  sets neither, so a wiring write that meets a row lock, or the VLAN allocation advisory
  lock, held by a stuck transaction waits without a bound. A bound would raise
  `LockNotAvailable`, which each caller would have to map (a NAK on the consumer, a
  per-reservation skip in the retry tick, a 503 on the manual retry route); that mapping
  belongs to ADR 0018 phase 3, which the 2026-11-25 decision on issue #1481 stopped.
  Recorded in issue #1498 (item 5).

### Rules with no test

- WIRE-GATE-5: payload device ids are not cross-checked.
- WIRE-DISPATCH-6: the warning logged when the health-tier update fails.
- WIRE-STATUS-6: the internal routes answer 500 with no token configured.
