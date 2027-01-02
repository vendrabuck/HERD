# Decision: Fork Reconcile-on-Save and As-Built Archive, Issue #25 P3

Status: Accepted; P3a delivered, including its former remainder (fork version
preview, diff, and restore, issue #622). Extends ADR 0001 (accepted), whose P1-P2
(fork schema and fork-on-activation) shipped in migration `0007_reservation_forks.py`.
Resolves ADR 0001's open risks 1, 2, 4, and 5, and phases risk 3. P3a shipped in
phases 1 to 5 (PRs #349, #353, #359, #360, and this docs sweep): the cabling
internal fork surface, the reservations user-facing fork endpoints with teardown
archive and the standing reconciler, and the frontend fork-editing switch. P3b
(execution consumes fork wiring deltas, Decision 7) is delivered for L1 under ADR
0007 (`0007-connection-driven-reconcile.md`, issue #345 phases 1 to 5) and for L2/L3
under ADR 0009 (`0009-l2-l3-connection-driven-reconcile.md`, issue #416, phases 1 to
8), so P3b is delivered in full. No code in this doc.
Context verified against the live HERD-public tree on
2026-07-09; ADR 0001's `reservation_service.py` line references predate the
file's growth and are stale, so this doc re-cites current lines.

## Context

The fork exists but is orphaned. The only fork endpoint is the internal,
idempotent `POST /internal/forks` (`services/cabling/app/routes/forks.py:29-57`),
called best-effort after activation
(`services/reservations/app/services/reservation_service.py:774-781`) and by the
expiry activation path (`tasks/expiration.py:196-199`). After creation nothing
reads, edits, or archives a fork: there is no GET, no save, no archive, and
`ForkStatus_ARCHIVED` (`services/cabling/app/models/fork.py:39`) is never
assigned. Reservations does not store a `fork_id`.

Meanwhile the shipped live-edit flow still mutates the shared parent: the
frontend's commit-to-reservation performs a `PUT /cabling/topologies/{id}` on
the parent topology and then a reservation PATCH for the device set
(`frontend/src/pages/TopologyEditorPage.tsx:440-469`). Every live edit appends a
real `TopologyVersion` to the master. This is the disease issue #25 exists to
cure, and P3a cures it.

Two facts about provisioning bound the design:

- Provisioning is device-set-driven, never connection-driven. The execution
  consumer acts on `added_device_ids`/`removed_device_ids`
  (`services/execution/app/services/nats_consumer.py:2345-2417`) and re-resolves
  L1 operations from the global physical `connections` graph per device
  (`nats_consumer.py:322-405`); `fork_connections` is consumed by nothing.
- Provisioned state is keyed to reservation, device, and fabric, not to
  connections: `route_assignments (reservation_id, device_id)`
  (`services/execution/app/models/route_assignment.py:21-28`),
  `vlan_assignments (fabric_id, vlan_id)` (`vlan_assignment.py:18-25`), and L1
  has no assignment table at all.

Making a fork save drive hardware is therefore not a wiring change; it is a new
provisioning model for the execution service. That observation forces the
phasing decision below.

## Decision 1: Two phases; P3a is cabling-complete, P3b is execution-aware

P3a (this ADR's implementable scope) ships the full cabling-side reconcile and
the frontend switch, with hardware provisioning left exactly as today
(device-set-driven via the reservation PATCH):

- Fork read, loose edit, save-reconcile, and archive endpoints (Decision 2).
- Release-before-build set arithmetic over `fork_connections` with a
  transactional save and a new `fork_versions` row per save (Decision 3).
- Cross-reservation port-claim enforcement at save (Decision 4).
- Teardown archive producing the immutable as-built record (Decision 5).
- Frontend live-edit mode edits the fork and stops mutating the parent
  (Decision 6).

P3b (follow-up issue, contract sketched in Decision 7, designed and shipped
separately) makes execution consume fork wiring deltas so a save reconciles
physical device state connection-by-connection.

Rationale: the user-visible wins (master stays clean, per-reservation editing
with history, as-built records) require none of the execution rework, and the
execution rework (new event, connection-keyed applied state, an L1 assignment
table, hardware-failure compensation) is a full design of its own. Interplay
with issue #24 is also preserved for free: device-set changes remain
PATCH-driven in P3a, so `reservation.updated` events and the health-poll tier
transitions they drive (`nats_consumer.py:2321-2337`) are untouched.

## Decision 2: API surface and routing

All fork endpoints stay cabling-internal (`X-Internal-Token`), with reservations
as the user-facing authority that enforces ownership before forwarding, exactly
as ADR 0001 Decision 2 prescribed. The booking owner does not necessarily own
the parent topology, so user JWTs never hit cabling's fork routes directly.

New cabling internal endpoints (extending `routes/forks.py`):

1. `GET /internal/forks/{reservation_id}`: fork metadata, current canvas,
   current `fork_connections`, and version list. 404 when no fork exists.
2. `PUT /internal/forks/{reservation_id}/canvas`: loose edit. Stores
   `canvas_data` on the fork row only; validates route shape (reuse
   `_run_topology_validation`, `services/cabling/app/routes/topologies.py:200-268`)
   but runs no reconcile and appends no version. Drafts are cheap.
3. `POST /internal/forks/{reservation_id}/save`: the reconcile (Decision 3).
   Returns `{fork_id, version_number, released: [...], built: [...],
   unchanged_count}`.
4. `POST /internal/forks/{reservation_id}/archive`: teardown freeze
   (Decision 5). Idempotent.

New reservations user-facing endpoints, owner-or-admin gated like the PATCH
(`routers/reservations.py:429-437`), each forwarding to the matching cabling
internal endpoint after the ownership check: `GET /{id}/fork`,
`PUT /{id}/fork/canvas`, `POST /{id}/fork/save`. Archive has no user-facing
route; it is invoked only by the lifecycle transitions (Decision 5). A fork that
does not exist yet on first edit is created lazily through the existing
idempotent `POST /internal/forks` (ADR 0001 Decision 3 Case A), which also
covers the activation-time fork-create failure fallback (ADR 0001 open risk 4:
the lazy path IS the sweeper).

## Decision 3: Reconcile semantics

Identity and arithmetic are as ADR 0001 committed
(`docs/design/0001-editable-reservation-topologies.md:233-239`): connection
identity is `(device_a_id, port_a, device_b_id, port_b, layer)` with endpoints
normalized to a canonical order before comparison, `to_release = old MINUS new`,
`to_build = new MINUS old`, `unchanged` untouched. The save:

1. Parses the submitted canvas's committed (non-proposal) edges to the new
   intended set, resolving multi-hop physical paths exactly like fork creation
   does (`fork_service.py:93-194`), so saved rows carry
   `physical_connection_id` backing where resolvable.
2. In one transaction: deletes `to_release` rows first, inserts `to_build` rows
   second (release-before-build, which also sidesteps unique-constraint
   collisions when a wire moves between ports), updates `fork.canvas_data`, and
   appends one `fork_versions` row.
3. On any failure the transaction rolls back wholesale: the fork, its
   connections, and its version history are unchanged, and the caller gets a
   409 or 422 with a structured detail. Never a half-applied save.

Version allocation generalizes the existing retry discipline rather than
duplicating it: `commit_with_new_version`
(`services/cabling/app/services/version_service.py:33-85`) is refactored to
parametrize the version model and scope column so both `TopologyVersion`
(topology_id) and `ForkVersion` (fork_id) allocate `max+1` under their unique
constraints with the same rollback-recompute-retry loop. Fork creation's direct
v1 insert (`fork_service.py:236-242`) migrates to the same helper. The existing
`diff_canvas` (`version_diff.py:30-48`) is exposed for forks via the GET
endpoint's version list so the frontend History/diff UI can point at fork
versions unchanged.

Concurrent saves of the same fork are serialized by the database: the second
save's version allocation retries onto `max+2` and its set arithmetic recomputes
against the first save's committed rows inside the retry loop, mirroring the
VLAN TOCTOU discipline (`services/execution/app/services/vlan_service.py:124-131`).

## Decision 4: Port claims are enforced at save, 409 on conflict

A physical port wired by one ACTIVE reservation must not be claimable by
another. Inside the save transaction, after computing `to_build`, cabling
queries `fork_connections` rows of OTHER forks whose parent `reservation_fork`
has `status = ACTIVE` for any overlapping `(device_id, port)` endpoint pair in
`to_build`. Any hit fails the save with 409 and a structured detail listing the
conflicting `reservation_id`(s) and ports; the fork is unchanged.

Notes and boundaries:

- The check runs inside the save transaction, so two simultaneous saves cannot
  both pass it against each other's uncommitted rows on Postgres read-committed
  only if one commits first; the loser's version-allocation retry (Decision 3)
  re-runs the check against the winner's now-committed rows. The residual
  window (both commit before either retries) is closed by the retry loop
  re-executing the conflict query, not by a cross-fork unique constraint, which
  the schema cannot express while `status` lives on the parent fork row.
- ARCHIVED forks never block: as-built records are history, not claims.
- The parent topology's own wiring is not a claim either; only other ACTIVE
  forks contend. Physical-graph capacity modeling (ADR 0001 open risk 2) stays
  out of scope; this decision enforces exclusivity between reservations, which
  is the collision a lab tool must catch.

## Decision 5: Archive and the as-built record

The as-built record is the intended wiring as last reconciled, cabling-side
only. `POST /internal/forks/{reservation_id}/archive`:

1. Flips `reservation_fork.status` to `ARCHIVED` (first actual use of
   `ForkStatus_ARCHIVED`, `fork.py:39`).
2. Retains `fork_connections` and all `fork_versions` rows untouched and
   read-only: every mutating fork endpoint (canvas, save) refuses ARCHIVED
   forks with 409.
3. Discards nothing physically but semantically drops unsaved drafts: a
   `canvas_data` edited via loose PUT but never saved is NOT the as-built; the
   as-built truth is the last saved version plus the reconciled
   `fork_connections` set. Archive therefore appends no new version. What was
   never reconciled was never built, and the record must not claim otherwise.
4. Is idempotent: archiving an ARCHIVED fork returns 200 with the existing
   state; archiving a nonexistent fork returns 204 (nothing to freeze).

Reservations calls archive best-effort with `retry_with_backoff` from the same
three teardown paths that release devices: `release_reservation`
(`reservation_service.py:1302-1332`), `cancel_reservation` (`:1207-1246`), and
the expiry sweep's auto-complete (`tasks/expiration.py:263-277`), mirroring the
fork-create failure posture (log-and-continue; an archive failure must never
strand a teardown). A FAILED transition also archives: the fork records what
was intended even when provisioning failed. Execution-side provisioning
outcomes (what was actually configured) stay out of the as-built record; they
remain queryable in `execution_runs` and the assignment tables, and an enriched
as-built is explicitly future work if audit needs it.

## Decision 6: Frontend edits the fork; the master stays clean

Live-edit mode (`?reservationId=`, `TopologyEditorPage.tsx:83-89`) is repointed
at the fork through the new reservations endpoints: load from `GET /{id}/fork`
(lazy-creating on first edit), draft-save via `PUT /{id}/fork/canvas`, commit
via `POST /{id}/fork/save`, surfacing the `{released, built}` result and the
409 port-conflict detail. The parent-topology `PUT` is removed from the
commit-to-reservation path (`TopologyEditorPage.tsx:440-469`); the device-set
PATCH remains, and with it provisioning and the reservation lock's owner
carve-out semantics. This is a deliberate behavior change and the acceptance
test for the epic's core promise: after P3a, a reservation owner's edits create
fork versions and the parent's `TopologyVersion` history stays byte-for-byte
unchanged. The reservation detail modal navigates to the fork view instead of
`topology_id` (`ReservationDetailModal.tsx:91`), satisfying ADR 0001 open risk
5 with the dedicated GET.

## Decision 7: P3b contract sketch (execution-aware reconcile, follow-up)

Deferred to its own issue and design pass, bounded here so P3a builds toward
it:

- Trigger: after a successful cabling save, reservations (already in the
  forwarding path, already owning an outbox) stages a
  `reservation.wiring_changed` event on the existing `HERD_RESERVATIONS`
  stream carrying `{reservation_id, fork_version, released: [...],
  built: [...]}`. Cabling stays event-free. The save-then-stage gap (cabling
  committed, reservations crashed before staging) is the known at-least-once
  hole; P3b's design must close it (candidates: reservations-side ledger keyed
  by fork_version, or a reconcile sweeper comparing latest fork_version against
  last-provisioned version).
- Execution: consumes the event, performs release-before-build against
  hardware (L1 disconnect released pairs, then connect built pairs; L2/L3
  adjusted analogously), keyed by a new L1 assignment table so applied state
  becomes connection-addressable (today it is inferred from `execution_runs`,
  `execution_service.py:103-137`).
- Failure posture: partial hardware failure must not roll back the fork save
  (the intent is already durable); it lands in a per-connection status the UI
  surfaces, with retry, mirroring the provisioning state machine rather than
  inventing a new one.

## Phased delivery (P3a)

1. Cabling: fork GET + loose canvas PUT; `version_service` generalization; unit
   tests for both.
2. Cabling: save-reconcile (set arithmetic, release-before-build transaction,
   port-claim 409, version append) plus archive. The heart; heaviest tests.
3. Reservations: user-facing fork endpoints (ownership forwarding), archive
   wiring into the three teardown paths, lazy-create on first edit.
4. Frontend: fork editing flow, history/diff against fork versions, save-result
   and conflict UX, detail-modal navigation.
5. Docs sweep: USER_GUIDE, TOPOLOGY_EDITOR, EXTERNAL_API if the integration
   facade exposes fork reads, FEATURES/PLANNED_FEATURES status flip, ADR 0001
   status line pointed at this doc.

Each phase is independently mergeable, matching the #32 delivery pattern.

## Test plan

- Unit (cabling): set-arithmetic pure functions including the move-a-wire case
  (release and build touch the same port pair across layers); transactional
  rollback on injected failure between release and build (no half-apply, no
  orphan version); port-conflict 409 detail shape; archive idempotency and the
  ARCHIVED write-refusal; generalized `commit_with_new_version` against both
  version models (mirroring `test_topology_versions.py`, including the
  concurrent-save winner/loser interleaving pinned the same way
  `test_forks.py` pins create_fork's IntegrityError race).
- Unit (reservations): ownership forwarding (owner yes, other-user 403, admin
  yes); lazy fork creation on first edit; archive called on all three teardown
  paths with retry-and-continue on failure.
- Integration (live stack): reserve and activate, edit loosely, save a moved
  connection (assert released-then-built rows, version 2, parent
  `TopologyVersion` history unchanged); conflicting save from a second
  reservation (409 names the first reservation); complete the reservation
  (fork ARCHIVED, mutations refused, versions readable); FAILED reservation
  still archives.
- e2e (selenium): open a running reservation, re-wire, save, read the
  released/built toast; verify parent topology history unchanged in the UI;
  complete and verify the as-built view is read-only.
- Load: no new load path in P3a (saves are user-driven, low rate); revisit at
  P3b when events fan out.

## Open risks

1. Multi-hop path re-resolution at save time can produce a different physical
   path than activation resolved (graph changed underneath). The save records
   what it resolves; P3b must treat path drift explicitly when it starts
   driving hardware.
2. CLOSED by issue #721 (see the amendment below). This risk originally read:
   "the port-claim check's contention story relies on the version-allocation
   retry loop re-running the conflict query; a direct test of two concurrent
   conflicting saves is required, not optional." That mitigation was never
   real: the version-allocation retry loop only ever serializes a SAME-fork
   version collision, which the claim check excludes by construction, so it
   never closed the cross-fork write-skew window this risk named. The required
   direct test now exists (`test_fork_port_claim_race_live_pg.py`) and, more to
   the point, so does the actual fix (`lock_port_claims`).
3. `version_service` generalization touches the shipped topology-version path;
   its existing tests must pass unchanged, and the refactor lands in phase 1
   where the blast radius is smallest.
4. Frontend removal of the parent PUT changes live-edit behavior users may
   have internalized; the release notes and USER_GUIDE must call it out.

## Addendum: fork version preview, diff, and restore-to-draft (issue #622, 2026-08-28)

P3a shipped the fork history panel read-only: a version list with no
preview, diff, or restore, because those endpoints did not exist yet. Issue #622
closed that gap, deciding restore as **restore-to-draft, never
restore-and-reconcile**: restoring version K copies K's `canvas_data` onto
the fork's DRAFT canvas and records that the draft came from K
(`ReservationFork.draft_restored_from_id`, cleared again once the next Save
runs). It does not itself append a `fork_versions` row and it drives no
hardware. Nothing is wired until the user runs the existing Save, which
already performs the set-arithmetic reconcile, the cross-reservation
port-claim 409s, and the atomic `fork_wiring_ledger` advance plus
`reservation.wiring_changed` staging: restore is a canvas operation that
reuses that whole path unchanged, so a history-panel click can never drive
hardware. The version that carries the "restored" marker
(`ForkVersionSummary.restored_from_id`, the same column the parent-topology
restore at `services/cabling/app/routes/versions.py:113-165` already used as
precedent) is the NEW version that Save creates from the restored draft, not
a version restore appends on its own.

This shape was chosen over the initial draft, which had `POST
.../restore` append a version directly (mirroring the parent-topology
restore exactly): a version that appears before any reconcile ran would
misrepresent what is actually wired, and would let a discarded restore (the
user restores, then edits further, then commits something else entirely)
leave a phantom version in the fork's audit trail that was never really
"the" state at any point Save ran. Tying the marker to Save keeps the
invariant "every fork_versions row is something Save actually reconciled to
hardware" true without exception.

Preview and diff are simpler: both are read-only renders of already-fetched
version snapshots (`GET
/reservations/{id}/fork/versions/{version_id}` = `ForkVersionSummary` plus
`canvas_data`), with diff computed client-side as a set difference of nodes
and edges (the same arithmetic the save path's reconcile does server-side
for wires, keyed on a wire's (source, target, source_port_name,
target_port_name) identity rather than the canvas edge's own id, since a
redrawn identical wire gets a fresh client-generated id). No new
cabling/reservations read surface was needed beyond the one version-detail
endpoint; diffing two already-fetched payloads client-side was judged
sufficient rather than adding a server-side diff endpoint (out of scope,
recorded in the issue).

Contract (implemented in `services/cabling/app/routes/forks.py` and
`services/reservations/app/routers/reservations.py`):

- `GET /internal/forks/{reservation_id}/versions/{version_id}` (internal) and
  `GET /reservations/{id}/fork/versions/{version_id}` (user-facing, any
  reservation status, owner-or-admin, mirroring `GET /{id}/fork`): the
  version's `canvas_data` alongside its summary fields. 404 for a version
  that does not belong to that reservation's fork.
- `POST /internal/forks/{reservation_id}/versions/{version_id}/restore` and
  `POST /reservations/{id}/fork/versions/{version_id}/restore` (user-facing,
  ACTIVE only, owner-or-admin, mirroring the canvas PUT and save write
  guards; 409 `{"error": "reservation_not_active"}` otherwise): sets the
  fork's draft `canvas_data` to the version's payload and
  `draft_restored_from_id` to the version's id; returns the loose-draft
  canvas-update shape (`id`, `valid`, `invalid_edges`) plus
  `draft_restored_from_id`. 404 for a foreign version, 409 when the fork is
  archived.

Frontend: `frontend/src/hooks/useForkVersionPreview.ts` owns the
preview/diff/restore canvas state (a temporary store swap, restored on
exit, the same technique the pre-existing parent-topology version preview
used); `frontend/src/lib/forkDiff.ts` is the pure client-side diff;
`ForkHistoryPanel.tsx` renders per-version Preview/Diff/(ACTIVE-only)
Restore plus a "Draft restored from version N (unsaved)" chip derived from
`draft_restored_from_id` while a restore is pending its Save.

### Follow-up: the fork row lock (issue #626, closed)

The addendum above left one race unaddressed: restore and save both
read-modify-write `draft_restored_from_id` and `canvas_data` with no
coordination, so a restore that committed between a save's own read and its
own commit could be silently overwritten by the save's stale in-memory
copy, dropping the restore's freshly set marker on the floor. The invariant
is that a restore marker is either consumed by exactly one appended
`fork_versions` row or still present on the fork row, never lost.

Issue #626 closed this with a row lock rather than a version column:
`app/routes/forks.py`'s `_load_fork` takes an optional `for_update` flag
that issues `SELECT ... FOR UPDATE` (a no-op on SQLite, since SQLAlchemy
only emits it on dialects that support it). Every route that mutates the
fork row loads it locked and holds that lock from the load through its own
final commit or rollback: restore, the loose canvas PUT, save, and
prune-devices. The two GET routes stay unlocked. Canvas overwrites remain
last-writer-wins by design; the lock's job is only to stop the marker field
from being lost mid-flight, not to change that. A writer is one editing
session. Within a session the newest canvas wins, whatever order its writes
arrive in. (Since 2027-01-02 this holds for a draft; a Commit is judged by the version it was
made from, see the last amendment.)

Tests: `services/cabling/tests/test_fork_restore_save_race_live_pg.py`
proves the lock genuinely serializes two independent Postgres sessions in
both commit orders (a live database is required, since SQLite cannot
exercise real blocking); `test_fork_mutating_routes_load_the_fork_row_for_update`
in `test_forks.py` is a source-level guard pinning that each of the four
mutating routes actually passes `for_update=True`, closing the gap a live
concurrency test alone would leave (it drives the loader directly and would
keep passing even if a route's own call site regressed).

## Amendment: endpoint-device membership enforcement (2026-09-04 review sweep)

Decision 4's port-claim check is fork-versus-fork only: it stops one reservation
from claiming a port another ACTIVE fork already holds, but it never compared a
canvas's endpoint devices to the reservation that owns the fork at all. Since ADR
0009 phase 7 made the fork the sole driver of provisioning, that gap meant a user
could name a device they do not hold as a canvas node (`node_to_device_map`
resolves it, `resolve_canvas_wiring` pathfinds from it over the entire connection
graph, and nothing objected), and a resolved path through a driver-backed interior
switch would drive real `connect_ports`/`add_to_vlan` calls onto that device.
Before ADR 0009 phase 7 the reservation's own device set was the authorization
boundary; the sink moved to the fork without carrying the constraint with it.

The fix, membership is now an enforced invariant at both fork write entry points:

- Cabling's `ForkCreate` (`POST /internal/forks`) and the save request
  (`POST /internal/forks/{reservation_id}/save`) both gain a REQUIRED
  `member_device_ids`. Required, not optional: a caller that omits it gets 422,
  never a permissive create or save. Reservations is the only caller.
- `assert_endpoints_are_members` (`fork_save_service.py`) computes
  `node_to_device_map(canvas).values()` and raises 409
  `{"error": "fork_device_not_member", "device_ids": [...]}` when any entry falls
  outside `member_device_ids`. It runs in `save_fork` inside the `reconcile()`
  closure, BEFORE Decision 4's port-claim check, so it re-runs on the
  version-allocation retry path exactly like the port-claim query does; and in
  `create_fork`, before the fork row is even added to the session, so a rejected
  activation snapshot writes no `reservation_fork`, `fork_connections`, or
  `fork_versions` row.
- The check is endpoint-devices-only, by design, and deliberately asymmetric with
  Decision 4's own reasoning: it NEVER inspects a resolved `WireSpec`'s hop
  devices. Transit gear on a resolved path is legitimately outside the
  reservation (an off-canvas patch panel, a shared core switch), exactly as
  Decision 3's connection-driven reconcile always allowed; widening the check to
  hop devices would break that legitimate case. A network element node
  (`networkElementNode`, ADR 0012) is not a device at all: `node_to_device_map`
  never includes one, so it is never checked, and a canvas node whose device id
  fails to parse as a UUID is already dropped the same way.
- Admins are NOT exempt. PATCH-add is the way to bring a device into a
  reservation; an admin fork save naming a non-member endpoint gets the same 409.
  An existing fork in the wild whose canvas already carries a non-member endpoint
  (created before this fix) 409s on its next save; the detail names the
  offending device ids so the owner can PATCH-add or remove them.
- Reservations forwards `member_device_ids` from the reservation's own
  `device_ids` association on every create/save call, which already includes
  materialized dynamic instances (`apply_provision_result` appends those before
  the fork-create call that follows). The loose canvas PUT, restore, prune, and
  archive routes are unchanged: none of them resolve wiring, so none of them
  need the check. Reservations fails closed too: the device list is read off an
  already-loaded `Reservation` (a plain in-memory association proxy), so there is
  no separate unreachable-dependency case to guard against.
- Activation's fork-create is best-effort (`_create_reservation_fork_best_effort`,
  Decision 3's phase-7 initial-provisioning path): a cabling 409 here
  (`ForkMembershipRefused`) is treated as a DEFINITIVE refusal, not a transient
  failure, so it is never retried the way a transport error or a 5xx is, and the
  reservation stays ACTIVE with fork_id null exactly like the pre-existing
  "fork creation failed" posture. The expiration sweep's missing-fork backstop
  (`_backstop_missing_forks`) marks a refused reservation in a process-local set
  and skips it on every later tick with no create call, rather than spending its
  bounded give-up-counter retries (issue #448 item 1) on a conflict a retry
  cannot resolve.

Execution is unchanged: it keeps applying whatever intent cabling hands it. The
guard belongs at the two places that write the intent, not at the consumer that
already trusts it.

## Amendment: early refusal at reservation create/update (issue #701 phase 2)

The fork-write membership check above is the authorization boundary's last line:
it fires only once a reservation already exists and something tries to fork or
save wiring against it. Phase 2 moves the same check to the front door, on
`create_reservation` and `update_reservation`'s device-set path, so a
`topology_id` naming a device outside the booking never gets far enough to
create a reservation, a fork, or any row at all.

- Cabling's `POST /topologies/{id}/validate/internal` (already the create path's
  one call to cabling, used since before this fix to reject unreachable canvas
  edges) gains an additive `device_ids` field on `TopologyValidationResponse`:
  the canvas's device node ids, deduplicated and sorted, computed from the same
  node-to-device resolution `_run_topology_validation` already builds for its
  edge walk. A dynamic placeholder or network element node never appears (`data`
  carries no `device.id` for either), so neither is ever miscounted as a device.
  The field defaults to an empty list rather than being required, so it is
  purely additive to the contract.
- Reservations' `_validate_topology_connectivity` (renamed in spirit, not in
  name) now takes the caller's own device set alongside `topology_id`, and
  compares it against the response's `device_ids` before looking at `valid`:
  any canvas device outside the caller's set raises `TopologyDeviceNotMember`
  (a `ValueError` subclass carrying the sorted offending ids), which the create
  route maps to `422` and the update route to `400`, both with the pinned
  `{"error": "topology_device_not_member", "device_ids": [...]}` detail. This
  rides the existing single validate/internal round trip; it does not add a
  second cabling call.
- `create_reservation` checks against `data.device_ids` (the booking being
  created); `update_reservation` checks against the NEW `data.device_ids` when
  a PATCH changes the device set, mirroring the create-path check so PATCHing a
  device out from under a topology-bound reservation cannot reopen the same
  gap phase 1 closed at the fork.
- Fail-closed is unchanged: an unreachable cabling service still raises
  `RuntimeError` mapped to `503`, exactly as the pre-existing connectivity check does;
  a 404 (topology deleted between selection and submit) is still treated as no
  validation, not a hard failure, since there is no canvas left to check
  membership against.
- This is a genuine belt-and-suspenders pair, not a duplicate: phase 1 guards
  every fork write (including a fork re-save against a topology whose canvas
  changed after the reservation was created, which this create-time check
  cannot see), while phase 2 guards the booking itself so the common case
  (naming a foreign device at reserve time) is refused immediately with a
  clearer, request-scoped error instead of surfacing later as a fork 409 on
  activation.

**Superseded in part (issue #2240, 2026-12-23).** The device-set check above no longer
applies to an `ACTIVE` reservation that has its fork; see the last amendment.

## Amendment: the port-claim check gets a lock, and runs at activation too (issue #721, 2026-09-05)

The 2026-09-04 review sweep found that Decision 4's port-claim check was a
save-boundary guard in practice, not the invariant the decision claims, in two
independent ways.

**A plain SELECT cannot see an uncommitted conflict.** `save_fork` locked only
its own `reservation_fork` row and ran the claim check as a bare SELECT against
other ACTIVE forks' committed rows. The engine runs at Postgres default READ
COMMITTED with no override, so two concurrent saves on two DIFFERENT forks each
run that SELECT against the other's still-uncommitted insert: textbook write
skew, and `uq_fork_connections_endpoints` is scoped to `fork_id`, so nothing
fails at commit either. Decision 4's own text named the version-allocation
retry loop as the backstop for this, but that mitigation was void from the
start: the retry only fires on `uq_fork_versions_fork_version`, a SAME-fork
collision, and the claim check explicitly excludes the fork's own rows
(`ReservationFork.id != fork_id`), so the one collision the retry loop
serializes is exactly the one the claim check never flags. Open risk 2's
"required, not optional" concurrent-saves test was consequently never written,
because the mitigation it would have exercised was never real.

**Activation snapshots never ran the check at all.** `fork_service.create_fork`
snapshotted the parent canvas's resolved wiring into `fork_connections` with no
call to the claim check whatsoever. Two reservations forking the same topology,
or two topologies sharing a trunk, both materialize the same physical hops at
activation, unchecked, with ZERO concurrency involved: this is not a race, it
is a straightforward gap.

**The fix** closes both. `fork_save_service.lock_port_claims` acquires a
transaction-scoped, blocking Postgres advisory lock
(`herd_common.advisory_lock.xact_lock`) over the sorted canonical strings
`f"forkport:{device_id}:{port}"` for both endpoints of every `to_build` wire,
keyed via `advisory_key_from_string` exactly like reservations'
`_acquire_device_locks` (issue #513): sorted order avoids deadlocks between two
writers claiming overlapping port sets in different orders, and the shared key
derivation means both a save and an activation snapshot lock the same physical
port identically regardless of which code path is doing the locking. It runs
immediately before `assert_no_port_claims` (the renamed `_assert_no_port_claims`,
promoted out of module-private status so both call sites below can share it)
inside `save_fork`'s `reconcile()` closure, so it re-runs on the
version-allocation retry path exactly like the claim query itself: the second
writer blocks at the database until the first writer's transaction commits or
rolls back, and its own claim-check SELECT then reads the winner's committed
rows and 409s correctly instead of racing past it. Since the lock is
transaction-scoped it auto-releases on commit or rollback with no explicit
unlock, and self-gates to a no-op on SQLite (`xact_lock`'s own dialect check),
so the unit suite needs no branch.

`fork_service.create_fork` now runs the identical `lock_port_claims` then
`assert_no_port_claims` pair, against the SAME resolved `WireSpec` list
`_snapshot_connections` goes on to materialize (resolved once via
`resolve_canvas_wiring` and threaded through, rather than re-resolved), before
any `reservation_fork`, `fork_connections`, or `fork_versions` row is written.
A parent canvas whose resolved wiring claims a port another ACTIVE fork already
holds gets the same 409 shape the save path returns, and the create writes
nothing, mirroring the endpoint-membership check's existing refusal posture
(`assert_endpoints_are_members`, the 2026-09-04 amendment above). The fork's id
is pre-generated (`uuid.uuid4()`, matching the model's own default) rather than
left to flush, so the claim check's cross-fork exclusion has a real id to
compare against before the row is added to the session; this changes nothing
observable, since a brand-new fork has no `fork_connections` rows to exclude
regardless of what id it is given.

Reservations' `_create_reservation_fork` and `_create_reservation_fork_best_effort`
generalize accordingly: `ForkMembershipRefused` (D3 of the 2026-09-04 fix) is no
longer raised only for the `fork_device_not_member` detail shape, it is raised
for ANY 409 cabling's fork-create route returns, activation's port-claim
conflict included. `device_ids` stays populated only for the membership shape
(empty for a port-claim conflict, which names ports and reservations instead);
the exception now also carries the raw structured `detail` body so the caller
can log whatever shape it actually got. The best-effort wrapper's treatment is
unchanged in substance for either 409: definitive, not retried, logged at
WARNING, the reservation stays ACTIVE with `fork_id` null, and the reservation
is marked in the process-local `_fork_membership_refused` set so the expiration
sweep's backstop stops re-attempting a conflict a retry cannot resolve (a
claimed port is still claimed on the next tick, exactly like a foreign device
is still foreign).

**Test.** `services/cabling/tests/test_fork_port_claim_race_live_pg.py`
(wired into the Makefile's `_gate-pg-live-tests`, alongside the issue #626 fork
row lock test it is modeled on) is the concurrent-saves proof open risk 2
called for: two ACTIVE forks, one shared physical hop, and an
`asyncio.Barrier` instrumenting the claim check so that if it ever runs with
nothing blocking it, it waits briefly for a second concurrent check to also
land before either save proceeds, deterministically forcing the write-skew
window rather than leaving it to scheduler luck. Confirmed to fail on main
(both saves succeed, and a third session finds two `fork_connections` rows for
the contested port instead of one) with `lock_port_claims`'s call temporarily
commented out, and to pass with it restored. `services/cabling/tests/test_forks.py`
adds the zero-concurrency create-time proof (a parent canvas resolving to an
already-claimed port 409s with no row written), the ARCHIVED-does-not-block
mirror for `create_fork`, and a pure unit test pinning `lock_port_claims`'s
call order over the sorted, de-duplicated canonical key set (SQLite, `xact_lock`
patched). `services/reservations/tests/test_reservation_service_unit.py` adds
the generalized-409 proof at both `_create_reservation_fork` (raises with an
empty `device_ids` and the raw conflict detail) and
`_create_reservation_fork_best_effort` (same definitive, not-retried, marked-
and-True-returned treatment as the membership shape).

## Amendment: hidden transit on the fork read, and skipped constrained lines on save (2026-10-07, issues #1008 and #1007)

**Fork read (issue #1008).** Decision 2 says user JWTs never reach cabling's fork
routes. That still holds for authority: the internal token authorizes the call and
reservations still enforces ownership first. On the fork GET only, reservations now
also forwards the caller's own bearer beside the internal token
(`InternalTokenAuth.on_behalf_of` in `herd_common.internal_client`). When that header is
present, `get_fork_internal` verifies it with the same JWT verifier the user routes use,
resolves visibility through `resolve_caller_visibility`, and returns each connection end
on a device the caller cannot see with `device_*_id` and `port_*` null,
`physical_connection_id` null, and `hidden: true`, the redaction pathfind already applies
to a hidden transit hop (issue #763). Admins are unfiltered, an unanswerable visibility
lookup is a 503 that reservations relays, and a forwarded bearer that does not verify is
a 401. A caller that forwards no bearer (execution's `_fetch_fork_intended_wires`,
ai-orchestrator) gets the internal payload unchanged, so the wiring reconcile never sees
a redacted row. Only `connections` is redacted; the canvas and `l3_routes` name the
reservation's own booked devices.

**Save (issue #1007).** Decision 3 resolves each committed edge to wiring. Since issue
#531 an edge that names its ports is resolved only on those ports, with no fallback, and
an unsatisfiable one builds nothing. The save still answers 200 in that case, by
decision, but it no longer does so silently: `ForkSaveResponse` carries the additive
`constrained_edges_skipped` (edge id, both device ids, both chosen port names, null for an
unconstrained side, in canvas edge order), and the editor's save toast lists each such
line. An unconstrained edge with no path is not listed there; validation reports it as
`no_path`. The validator and the save share one port reader, `edge_port_constraints`, so
`validate_canvas_edges` refuses an unsatisfiable port-constrained edge with the reason
`no_port_path` everywhere the edge pass runs (both validate routes, reservation create,
import, and the fork canvas PUT and restore), before the save is attempted.

## Amendment: a port claim at activation is retried, and the refusal is shown (2026-12-16)

The issue #721 amendment above made every 409 from cabling's fork create final at
activation, the port claim included, on the reasoning that "a claimed port is still
claimed on the next tick, exactly like a foreign device is still foreign". That holds
for the next tick but not for the reservation's life: the other booking ends, its fork
is archived, and the port is free, yet the refused reservation stayed `ACTIVE` with no
wiring until the reservations service restarted, and nothing told its owner. The
refusal also lived only in process memory and a WARNING line.

**The change.** A port claim is no longer final. `_create_reservation_fork_best_effort`
still does not retry any 409 or 422 within its call, but it adds only the final
refusals (the endpoint-membership 409, a 422, any other 409, and a refusal whose body
cannot be read) to `_fork_membership_refused`. The expiration sweep's missing-fork
backstop asks cabling again for a port-claimed reservation at its turn while it is
`ACTIVE`; a refusal is cabling's answer, not a failure, so it never spends the backstop's
give-up counter, and once the port is free the create succeeds and stages the initial
wiring through the existing path.

**The cost of asking again.** The backstop used to give every forkless reservation the
activation create (three tries, 10 seconds each, with backoff) on every tick, bounded only
by the give-up counter. A port-claimed reservation never gives up, so a cabling that hung
or failed would have held the expiration loop (activation, auto-complete, the
provisioning backstops) for about 31.5 seconds per such reservation per tick, without
end. The backstop now asks at most 5 reservations a tick, each with one try and no
backoff, cancelled after 10 seconds, taking the reservations never asked first and then
the least recently asked, so a tick waits on cabling for at most 5 x 10 = 50 seconds and
a reservation cabling keeps refusing cannot keep the others waiting. A port claim is recognised only by its shape: a 409
whose detail is an object with a non-empty `conflicts` list of well-formed entries
(`_claimed_ports`); anything else is the reason `other` and stays final as before.

**The record.** Every refusal is stored on the reservation (migration 0025):
`wiring_refusal` holds a fixed reason (`port_claimed`, `device_not_in_reservation`,
`topology_gone` since issue #2553, `other`) and, for a port claim, the conflicting ports as validated
`{device_id, port}` pairs, at most 50, the rest counted, never cabling's message and
never the id of the booking that holds the port; `wiring_refused_at` is when the value
last changed. The row is written only while `ACTIVE` and only when the value changes,
so a retry every tick neither moves `updated_at` nor warns every tick (a repeated
refusal logs at INFO). A record that changes the stored reason stages
`reservation.wiring_refused` in the same transaction, and notifications tells the owner
once per refusal; the record is read under a row lock so that two writers take turns
and the owner is not told twice. The record is cleared when a fork is created
(activation, the sweep, a lazy create on read) and when the sweep's active-fork listing
names the reservation. Writing it is best-effort, in its own session, so a database
failure never breaks activation, the sweep, or the fork read. The reservation answers
it as `wiring_refusal` to its owner and admins only; `ports` names only conflicts on the
reservation's own devices, and conflicts on other gear (the hidden transit of the
issue #1008 amendment above) are only counted.

**The race the retry opens.** A reservation that ends between the backstop's select and
its create can still get an `ACTIVE` fork: the terminal transition's own archive call
may have run before the fork existed. The standing reconciler of Decision 5 already
closes it: the next tick's archive step archives every `ACTIVE` fork whose reservation is
terminal, and it runs before that tick's backstop, so a port the orphan held is free for
that tick's retries. The initial `reservation.wiring_changed` staged for the orphan is
not acted on, because execution acts on that event only for an `ACTIVE` reservation.
No new code was needed for it; `test_wiring_refusal.py` pins the sequence.

**Rules.** `docs/specs/reservations.md` RES-FORK-2, RES-FORK-14, and the new RES-FORK-21
(the record and the answer), RES-FORK-22 (the user interface), and RES-FORK-23 (the
owner's notification); `docs/specs/integration.md` INTEG-ROUTE-8 (its text).

## Amendment: the fork judges a device-set change once it exists (2026-12-23, issue #2240)

Phase 2 of issue #701 judged every device-set PATCH by the topology the reservation was
booked from. Its reason holds while the fork is still to be copied from that topology: a
device that leaves first would be copied in and refused. It does not hold once the fork
exists, because the fork and not the topology then decides the wiring. The effect was that
live edit could not take off a device the topology draws: the Commit stored the canvas and
released the device's wires, the PATCH after it answered 400, the device stayed booked, and
every retry was refused the same way. An add was refused too when a line of the topology
had lost its cable, even one the fork no longer drew.

- **Which canvas judges.** A `PENDING` reservation, and an `ACTIVE` one with no fork yet, is
  still judged by its topology. An `ACTIVE` reservation with a fork is judged by the fork.
  Whether it has one is cabling's answer to the new
  `POST /internal/forks/{reservation_id}/validate`: a 404 whose detail is `Fork not found`
  is "no fork". Any other failure, another 404 included (a gateway's page, a cabling
  without the route), refuses the edit with 503, with one exception: a 409, a fork whose
  saved canvas cannot be read, refuses an add and not a removal. A fork is never deleted,
  so an answer that there is one cannot go stale before the edit commits.
- **What is judged.** Membership needs no comparison: a save refuses a canvas naming a
  device outside the reservation, and a removed device is recorded for pruning in the
  edit's own transaction. A removal alone is therefore never refused for a canvas. An add
  keeps the connectivity check it had, against the fork's last saved canvas: a line the
  fork wires between two devices of the new set must still have a path. Lines the save
  accepted and left unwired are not judged, since the fork save itself allows them. Which
  lines are wired is read by the line, never by its id (the next amendment).
- **What is not changed.** The editor still sends two requests, the fork save and the PATCH,
  in the order issue #701 fixed. The PATCH after a save can still be refused for another
  reason (the reservation ended, a kept device is no longer visible to the caller, a
  service is down). The editor then says what stands and offers a retry only where one can
  succeed. Making the two one judged request in reservations would close that gap and was
  not taken here.

**Rules.** `docs/specs/reservations.md` RES-PATCH-8; `docs/specs/topology.md` TOPO-FORK-26
and TOPO-UIFORK-2.


## Amendment: a wire is matched to its line, never to an edge id (2026-12-23, issue #2283)

Each wire row carries the id of the canvas edge it was built for, so that execution can
group the cables of one line. The editor gives a line that is deleted and drawn again a new
id, and Decision 3 keeps a row whose cable is still wanted as it is, its old id included. So
a row's id could name a line the canvas no longer draws, or one it now draws elsewhere, and
every reader that matched by it could go wrong: execution could not pair a line whose far
end had moved, and any other reader could match the wrong line.

- **Decided.** A line is its two devices and its chosen ports, the identity path choice
  already uses (ADR 0019, BB-PATH-2). A row serves the line whose stored path holds its
  cable. One matcher in cabling answers which lines a fork wires, which cables a line has,
  and which key a row has now; path choice, the fork read, the device-set check, and the
  prune use it. A line drawn again on the same ports is the same line. A line moved to
  other ports is another line: the save releases what the old one alone used and builds
  what the new one lacks.
- **The stored id is a cache.** A save, an activation, and a prune write each row's present
  key; the fork read answers it whatever is stored. The id stays outside the identity of a
  wire (Decision 3), so a line drawn again still disconnects nothing.
- **Rows stored before.** No migration. They read right at once, through the paths the
  latest version stores or, for a version older than those, through the fallback path
  choice has for it. The fork read says so (`wires_keyed_by_line`), and execution applies
  nothing from an answer that does not. Execution applied some of them wrongly, though, and applies a fork
  again only for a newer version. The next save gives it one, whatever it changes. A prune
  appends one too when the stored ids group the rows into other lines than the canvas draws
  (TOPO-FVER-4).
- **A line with no id**, or with one another line has, gets a key made from the line, so
  execution never sees two lines as one group.

**Rules.** `docs/specs/topology.md` TOPO-FORK-19, TOPO-FORK-26, TOPO-FORK-27, TOPO-FVER-4,
and TOPO-PRUNE-1.

## Amendment: a reservation's device set has a number (2026-12-29)

A fork save, a fork create, and a prune are each made for one device set: the first two
send it as `member_device_ids`, the third names the devices that left it. Reservations owns
the set and cabling owns the fork. A number says which set a call was made for.

- **Decided.** Reservations keeps one number for each reservation's device set. Every change
  of the set raises it, in the transaction of the change, so a number names one set. Each of
  the three calls carries the number of the set it was made for. Cabling keeps the highest
  number it was told for each reservation and refuses a lower one with 409
  `fork_device_set_changed`, in the transaction of the write.
- **An edit tells cabling first.** An edit of an `ACTIVE` reservation's devices sends its new
  number to cabling (`PUT /internal/forks/{reservation_id}/device-set`) as its last step
  before it commits, under its row lock. When cabling does not take it, the edit answers 503
  and changes nothing. So an edit that only takes devices off needs cabling too, with or
  without a topology.
- **A refused call is sent again** for the set there is by then, at most three times. When
  the refusal names a number the reservation never had, the edit that told it did not
  commit, and the reservation's number goes past it. A number that only goes up therefore
  holds nothing back for good.
- **The number goes up with the set, not with an attempt.** Two prunes for one set carry one
  number, and both are taken; the second finds nothing to release.
- **It is kept by reservation, not on the fork's row.** An edit can tell it before there is a
  fork, and the fork's create is judged by it like every other write.
- **What it does not decide.** Which of one page's canvases is the newest, and whether a
  caller still waits for its save, stay with the session mark and the time limit
  (TOPO-ORDER-1, TOPO-ORDER-2). A draft and a restore carry no number: they wire nothing. The
  end of a reservation raises none: the archive freezes the fork, and a save already on its
  way is stored until then, at most 20 seconds after it was sent.
- **Not taken.** Cabling could ask reservations for the set inside the save, but then
  the two services would call each other in a circle. Cabling could keep the set itself
  instead of its number; that changes which wires a prune releases, and can still follow,
  since the number stays the same.

**Rules.** `docs/specs/reservations.md` RES-FORK-17, RES-FORK-27, and the new RES-FORK-28;
`docs/specs/topology.md` TOPO-PRUNE-5 and the new TOPO-ORDER-3.

## Amendment: a Commit names the version it was made from (2027-01-02, issue #2387)

Decision 3 lets two saves of one fork take turns: the second one's set arithmetic runs against
the first one's committed rows. So the second releases each line it does not draw, also one
the first had wired a moment before. The follow-up of issue #626 kept that on purpose for the
canvas: "Canvas overwrites remain last-writer-wins by design". For a draft this replaces a
drawing. For a Commit it took live wiring down with no word to either person, when two editors
were open on one reservation. A plain topology had been protected from the same since issue
#1813.

- **Decided then.** The last save stored wins, whatever it was made from.
- **Decided now.** A Commit names the version its canvas was made from, and cabling refuses it,
  under the fork's lock and in the save's own transaction, when a newer version changed what is
  wired. The editor then offers Reload, which takes the newer version, and Overwrite. Before
  Overwrite can be chosen, the editor lists by name each line the newer version wired and each
  route it holds that the canvas does not draw, and each device the Commit takes off. Overwrite
  names the version that was shown, so a still newer one that changed the wiring is refused
  again.
- **Only a change of the wiring refuses.** A version that moved a node, one whose new line got
  no cable, and one a prune appended when a device left the reservation ask nobody anything. So
  somebody's notes, positions, network elements, and devices without a line are replaced with no
  question, and the history keeps them. A line that got its cable later counts as a change once a
  version wires it, for a canvas that no longer draws it. The prune needs the rule: a person
  alone who takes a device off with Edit Resources and then commits from the editor would
  otherwise be told of a version that nobody committed. A newer version that took a line off
  does refuse, although nothing would be released: the older canvas would wire the line again.
- **The person's own versions do not count as newer.** A Commit can be stored and its answer
  lost. Each version keeps the random id of the page canvas it was saved from, and the next
  Commit from that canvas is taken.
- **The fork says what its draft was made from.** The draft stays last-writer-wins: it wires
  nothing, and refusing one would stop the autosave of a person who is still drawing. But an
  editor opens on the draft there is, whoever drew it, so the draft carries the version it was
  made from, and a Commit of it is judged by that. That version is the one its drawer had seen:
  the person who opens somebody else's draft is not told what it lacks (issue #2692).
- **A caller that names no version is stored as before.** The reservations route is open to
  scripts, and a refusal would break each one that does not send the field yet. In the
  repository that is the seed of the manual (`seedtools/manual.py`), which saves the fork of a
  reservation it made, and the test suites. No service saves a fork for a person: not the
  integration facade, and not the assistant.
- **Not taken.** Refusing on any newer version number alone is simpler, and refuses the person
  alone in the case above. Merging the two canvases would release nothing and ask nothing, but
  it commits a drawing neither person has seen.

**Rules.** `docs/specs/topology.md` TOPO-ORDER-4 and TOPO-UIFORK-20, and the changed
TOPO-ORDER-1, TOPO-UIFORK-16, and TOPO-INST-7; `docs/specs/reservations.md` RES-FORK-26.
