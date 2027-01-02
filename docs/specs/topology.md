# Topology specification

| | |
|---|---|
| Area prefix | `TOPO` (used in rule identifiers, for example `TOPO-CONN-1`) |
| Last full review | 2026-10-05 |
| Owning services | cabling (`services/cabling/`); the topology editor and its pages in `frontend/` |
| Other services involved | inventory (device-group membership, device visibility, device names, device type and Layer 3 config), reservations (the reservation lookup behind the edit lock and the delete guard; the only caller of the fork write routes), execution (reads fork wiring, fabric membership), ai-orchestrator (pathfind, the user-facing validate route, fork reads), auth (JWT only) |
| Design records | [ADR 0001](../design/0001-editable-reservation-topologies.md), [ADR 0006](../design/0006-fork-reconcile-and-as-built.md), [ADR 0012](../design/0012-network-element-objects.md), [ADR 0014](../design/0014-first-class-layer-3-routing.md) |
| Related guides | [TOPOLOGY_EDITOR.md](../TOPOLOGY_EDITOR.md), [BULK_IMPORT_EXPORT.md](../BULK_IMPORT_EXPORT.md), [ROLES.md](../ROLES.md), [ARCHITECTURE.md](../ARCHITECTURE.md), [USER_GUIDE.md](../USER_GUIDE.md), [ENV_VARS.md](../ENV_VARS.md) |

All API paths below are the cabling service's own paths. Through the gateway they are
prefixed with `/api/cabling` (for example `GET /api/cabling/topologies`).

## 1. Purpose

Cabling records which device port is physically cabled to which, finds the paths
those cables make between two devices, and stores topologies: diagrams a person draws
of the devices they need and how those devices should be wired. It checks a diagram
against the real cabling, keeps a version history of every diagram, and, while a
reservation is live, keeps that reservation's private editable copy (the fork) and the
wiring that copy asks for. It does not drive hardware, book devices, or own devices
and ports: execution, reservations, and inventory do.

## 2. Actors and permissions

The endpoint matrix is in [ROLES.md](../ROLES.md). Ownership and visibility rules
beyond role are numbered rules in section 8; section 5 names the caller condition for
each route.

| Actor | May | May not |
|---|---|---|
| User | Read every topology, template, and version; create topologies, clones, templates, and imports; edit, restore, validate, and delete topologies they created; edit and delete templates they created; list and read cabling (the list filtered to devices they can see); pathfind between devices they can see | Create or delete cabling; edit, restore, validate, or delete another user's topology; update another user's topology through import; learn anything about a device outside their device-group visibility through validate, pathfind, the connection list, or import |
| Admin | Everything a user may, unfiltered by device visibility; create and delete cabling; edit, validate, restore, and delete any topology and template | Bypass the topology delete guard (TOPO-DEL-2) or the fork membership check (TOPO-FORK-13) |
| Superadmin | Same as admin | Same as admin |
| Another service (internal token) | Create, read, edit, save, restore, prune, and archive forks; list active forks; ask what still names a device; read fork device sets; read the unfiltered connection list; validate a topology without a user; read a device's fabric (section 7) | Anything through the user-facing routes |

## 3. Concepts and data

| Concept | Meaning | Owner | Stored in |
|---|---|---|---|
| Connection | One physical cable or link between `device_a_id`/`port_a` and `device_b_id`/`port_b`. Device ids are bare inventory ids, no foreign key; port names are free text, not checked against inventory. `sharing` is `exclusive` or `shared` (section 8.23) | cabling | `connections` (`Connection` in `services/cabling/app/models/connection.py`) |
| Path | A sequence of devices joined by connections between two devices, with the port each cable leaves and enters on | cabling (computed) | not stored |
| Fabric | The connected component of the cabling graph a device belongs to, named by a deterministic id | cabling (computed) | not stored |
| Topology | A named diagram: `canvas_data` holds React Flow `nodes` and `edges`. `created_by` is a bare auth user id. `revision` counts the writes to the row, the precondition a canvas save names (TOPO-EDIT-7) | cabling | `topologies` (`Topology` in `services/cabling/app/models/topology.py`) |
| Topology version | An immutable snapshot of a topology's canvas, numbered per topology | cabling | `topology_versions` (`TopologyVersion`) |
| Device node | A canvas node whose `data.device` is an object; `data.device.id` is a bare inventory id | cabling (canvas content) | inside `canvas_data` |
| Network element | A canvas node of type `networkElementNode` standing for a VLAN segment, subnet, external cloud, or patch trunk; it has no device and no ports | cabling (canvas content) | inside `canvas_data` |
| Dynamic placeholder | A canvas node standing for N hypervisor instances; frontend only, never stored by cabling | frontend | not stored |
| Routing intent | `data.l3.routes` on a device node: Layer 3 routes the user wants on a Layer 3 switch | cabling (canvas content) | inside `canvas_data` |
| Topology template | A reusable canvas whose device nodes carry role labels instead of devices | cabling | `topology_templates` (`TopologyTemplate` in `services/cabling/app/models/template.py`) |
| Fork | One reservation's editable copy of its topology, keyed by a bare reservation id, with a draft canvas, a status, and a pin to the parent version | cabling | `reservation_fork` (`ReservationFork` in `services/cabling/app/models/fork.py`) |
| Fork connection | One physical hop of the wiring the fork's last save asks for (its intended set), with the key of the line it serves (`edge_key`, TOPO-FORK-27) and the backing connection id | cabling | `fork_connections` (`ForkConnection`) |
| Fork version | An immutable snapshot of a fork canvas at create, save, or prune, with the id of the page canvas it was saved from, when one was named (`canvas_id`, TOPO-ORDER-4) | cabling | `fork_versions` (`ForkVersion`) |
| Draft's version | `draft_from_version`: the newest version whose wiring the person who drew the current draft had seen (TOPO-ORDER-4). It names no person | cabling | `reservation_fork.draft_from_version` (migration 0021) |
| Canvas mark | The number of the newest canvas a fork has stored from one page session (TOPO-ORDER-1): a random session id, the number, and when it was last raised. It names no person | cabling | `fork_canvas_marks` (`ForkCanvasMark`, migration 0018) |
| Told device set number | The highest number of a reservation's device set that cabling was told (TOPO-ORDER-3), kept by reservation, also before it has a fork | cabling | `fork_device_sets` (`ForkDeviceSet`, migration 0019) |
| Fork instance | A device one of the reservation's dynamic requests made, as its node stores it, and whether the reservation still holds it (TOPO-INST-1) | cabling | `fork_instances` (`ForkInstance`, migration 0020) |
| Fork route | One resolved route of the fork's routing intent, keyed by device and route identity | cabling | `fork_l3_routes` (`ForkL3Route`) |
| Restore marker | `draft_restored_from_id`: the fork version the current draft was restored from, until the next save | cabling | `reservation_fork.draft_restored_from_id` |
| Port claim | A physical `(device, port)` endpoint held by a fork connection of an `ACTIVE` fork, unless it is an end of a `shared` connection | cabling (derived) | `fork_connections` joined to `reservation_fork` |

## 4. State model

The fork has a lifecycle; topologies and templates do not. Fork and topology version
numbering and the restore marker are state written here too, so their rules live in
this section.

**Statuses (fork).**

- `ACTIVE`: the reservation is live or has not been archived yet; the draft can be
  edited, saved, restored, and pruned, and its connections are port claims.
- `ARCHIVED`: the immutable as-built record. Readable, never writable, never a claim.

**Transitions.**

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | `ACTIVE` | `POST /internal/forks` | no fork exists for the reservation; canvas devices are members; no port claim collides | nothing | TOPO-FSTATE-1, TOPO-FORK-3, TOPO-CLAIM-1 |
| `ACTIVE` | `ARCHIVED` | `POST /internal/forks/{reservation_id}/archive` | none | nothing | TOPO-FSTATE-2 |
| `ARCHIVED` | `ARCHIVED` | `POST /internal/forks/{reservation_id}/archive` | none (idempotent) | nothing | TOPO-FSTATE-2 |

Cabling publishes no event. The `reservation.wiring_changed` event a save leads to is
staged by reservations (`reservations.md`, RES-FORK-8).

**Concurrency.** A second fork create for one reservation loses on the unique
`reservation_id` and returns the winner (TOPO-FSTATE-1). Every fork writer locks the
fork row `FOR UPDATE` from its load to its commit (TOPO-MARKER-3). Version numbers are
allocated as `max + 1` under a unique constraint with a bounded retry (TOPO-FVER-5,
TOPO-TVER-4). Archive takes no explicit lock: on Postgres its update waits on a
writer's row lock. A topology save is one compare-and-swap UPDATE on the topology row
naming the revision the caller read, so of two saves naming one revision exactly one is
written (TOPO-EDIT-7); every other write of the row moves the revision (TOPO-EDIT-8).

**Rules.**

- **TOPO-FSTATE-1.** Fork create makes one `ACTIVE` fork per reservation; a repeat call,
  or the loser of a concurrent create (its `IntegrityError` at flush or commit), returns
  the existing fork unchanged and is not re-validated. \
  Enforced in: `services/cabling/app/services/fork_service.py` (`create_fork`); `services/cabling/app/models/fork.py` (`ReservationFork`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_create_fork_is_idempotent`, `test_create_fork_returns_winner_on_flush_integrity_error`, `test_create_fork_returns_winner_on_commit_integrity_error`, `test_reservation_fork_unique_reservation`)
- **TOPO-FSTATE-2.** Archive sets an `ACTIVE` fork to `ARCHIVED` and appends no version;
  archiving an `ARCHIVED` fork answers 200 with its state, and archiving a reservation
  with no fork answers 204. \
  Enforced in: `services/cabling/app/routes/forks.py` (`archive_fork_internal`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_archive_fork_freezes_and_is_idempotent`, `test_archive_fork_appends_no_version`, `test_archive_fork_absent_returns_204`)
- **TOPO-FSTATE-3.** `ARCHIVED` is final: canvas PUT, save, restore, and prune on an
  archived fork answer 409 `Fork is archived and cannot be edited` and change nothing;
  no route moves a fork back to `ACTIVE`. \
  Enforced in: `services/cabling/app/routes/forks.py` (`update_fork_canvas_internal`, `save_fork_internal`, `restore_fork_version_internal`, `prune_fork_devices_internal`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_update_fork_canvas_refuses_archived`, `test_save_fork_refuses_archived`); `services/cabling/tests/test_fork_versions.py` (`test_restore_409_when_fork_archived`); `services/cabling/tests/test_fork_prune.py` (`test_prune_refuses_archived`)
- **TOPO-FSTATE-4.** Save checks `ARCHIVED` twice: on a first unlocked load, and again
  after re-loading the row `FOR UPDATE` with a forced refresh, so an archive committed
  while the save was making inventory calls refuses the save with no version appended. \
  Enforced in: `services/cabling/app/routes/forks.py` (`save_fork_internal`, `_load_fork`) \
  Pinned by: `services/cabling/tests/test_fork_versions.py` (`test_save_archived_during_gate_window_is_refused_with_no_version`); `services/cabling/tests/test_fork_restore_save_race_live_pg.py` (`test_save_route_refuses_archived_in_the_gap_live_pg`)
- **TOPO-FVER-1.** Fork create writes fork version 1 holding the forked canvas. \
  Enforced in: `services/cabling/app/services/fork_service.py` (`create_fork`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_create_fork_deep_copies_canvas_and_pins_version`)
- **TOPO-FVER-2.** Every accepted save appends exactly one fork version, whether or not
  any wiring changed. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`save_fork`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_save_fork_builds_new_wire`, `test_save_fork_unchanged_wire_is_not_rewritten`); `services/cabling/tests/test_route_handlers_direct.py` (`test_save_fork_handler_builds_wire_and_bumps_version`)
- **TOPO-FVER-3.** Canvas PUT and version restore append no fork version. \
  Enforced in: `services/cabling/app/routes/forks.py` (`update_fork_canvas_internal`, `restore_fork_version_internal`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_update_fork_canvas_stores_draft_without_reconcile_or_version`); `services/cabling/tests/test_fork_versions.py` (`test_restore_appends_no_version_and_sets_marker`, `test_restore_twice_still_appends_no_version`)
- **TOPO-FVER-4.** Prune appends a version when it released wiring or routes, and in one
  more case (issue #2283): when the fork's rows, grouped by their stored `edge_key`, are
  not the lines the canvas draws (TOPO-FORK-27), as a save before #2283 could leave them.
  Execution paired such a fork's cables wrongly and applies only a newer version
  (WIRE-ORDER-3), so the prune stores the right keys and appends one, with nothing in
  `released`; it does so once. A line that was only drawn again has its old id on all its
  rows alike, and appends nothing. The version holds the last saved canvas with the
  removed devices pruned, never the draft. Any other prune that releases nothing appends
  nothing, even when it scrubbed the draft. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`prune_fork_devices`) \
  Pinned by: `services/cabling/tests/test_fork_prune.py` (`test_prune_releases_removed_device_rows_and_bumps_version`, `test_prune_is_idempotent_on_replay`, `test_prune_scrubs_draft_only_content_without_a_version`); `services/cabling/tests/test_fork_lines.py` (`test_two_lines_stored_under_one_id_get_their_version_from_a_prune`, `test_a_line_moved_before_the_change_reads_right_and_a_prune_applies_it`, `test_a_prune_of_a_line_only_drawn_again_appends_nothing`)
- **TOPO-FVER-5.** A fork version number is `max + 1` for that fork under the unique
  `(fork_id, version_number)`; a collision rolls back, reapplies the canvas, the restore
  marker, and the whole reconcile, and retries, at most 5 attempts, then the
  `IntegrityError` propagates. \
  Enforced in: `services/cabling/app/services/version_service.py` (`commit_fork_with_new_version`, `_commit_with_new_version`, `_MAX_ALLOCATE_RETRIES`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_commit_fork_with_new_version_allocates_next_number`, `test_commit_fork_with_new_version_retries_on_conflict`, `test_commit_fork_with_new_version_exhausts_retries_and_raises`, `test_fork_versions_unique_number`)
- **TOPO-MARKER-1.** Restore sets the fork's `draft_restored_from_id` to the restored
  version; a canvas PUT leaves it as it is. \
  Enforced in: `services/cabling/app/routes/forks.py` (`restore_fork_version_internal`, `update_fork_canvas_internal`) \
  Pinned by: `services/cabling/tests/test_fork_versions.py` (`test_restore_appends_no_version_and_sets_marker`, `test_canvas_put_between_restore_and_save_keeps_marker`)
- **TOPO-MARKER-2.** The next save copies the marker onto its new version's
  `restored_from_id` and clears it on the fork in the same transaction; a version-race
  retry reapplies both, so the marker is never resurrected. A save with no marker writes
  `restored_from_id` null. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`save_fork`); `services/cabling/app/services/version_service.py` (`commit_fork_with_new_version`) \
  Pinned by: `services/cabling/tests/test_fork_versions.py` (`test_save_after_restore_carries_marker_and_clears_it`, `test_second_save_after_restore_carries_no_marker`); `services/cabling/tests/test_forks.py` (`test_commit_fork_with_new_version_reapplies_restore_marker_on_retry`)
- **TOPO-MARKER-3.** Restore, canvas PUT, save, and prune load the fork row
  `FOR UPDATE` and hold it to their own commit, so a restore marker is consumed by exactly
  one saved version or is still on the fork. The read routes never lock. On SQLite the
  lock is a no-op. \
  Enforced in: `services/cabling/app/routes/forks.py` (`_load_fork`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_fork_mutating_routes_load_the_fork_row_for_update`); `services/cabling/tests/test_fork_restore_save_race_live_pg.py` (`test_save_holds_lock_so_a_racing_restore_waits_and_wins_last`, `test_restore_holds_lock_so_a_racing_save_consumes_the_fresh_marker`, `test_save_route_consumes_restore_committed_in_the_gap_live_pg`)
- **TOPO-TVER-1.** A topology PUT whose canvas changed (TOPO-STRIP-4) appends a topology
  version (`name`, optional `description`, author id and name) holding the stripped canvas
  as sent, what the editor derived on load included; a PUT with the same canvas, with a
  canvas that differs only in what TOPO-STRIP-4 leaves out, with no canvas, or with only a
  name appends none. The version diff compares whole stored nodes and lines, so a node
  whose device name or status moved between two versions is listed as modified
  (TOPO-VER-3). \
  Enforced in: `services/cabling/app/routes/topologies.py` (`update_topology`) \
  Pinned by: `services/cabling/tests/test_topology_versions.py` (`test_first_save_creates_version_one`, `test_second_distinct_save_creates_version_two`, `test_identical_save_is_deduped`, `test_name_only_save_does_not_create_version`, `test_a_save_differing_only_in_load_derived_fields_appends_no_version`, `test_a_save_with_a_real_change_appends_a_version_holding_the_body`, `test_a_status_only_save_then_a_real_change_diffs_unprojected`); `tests/e2e/test_topology_version_restore_playwright.py` (`test_a_save_after_a_device_rename_in_inventory_appends_no_version`)
- **TOPO-TVER-2.** `POST /topologies` writes no version; clone, template instantiate, and
  an import that creates a topology each write version 1 with a fixed description
  (`Cloned from <name>`, `Instantiated from template <name>`, `Imported via bulk import`). \
  Enforced in: `services/cabling/app/routes/topologies.py` (`create_topology`, `clone_topology`); `services/cabling/app/routes/templates.py` (`instantiate_template`); `services/cabling/app/services/bulk_service.py` (`import_topologies`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_clone_topology_writes_v1_snapshot`); `services/cabling/tests/test_templates.py` (`test_instantiate_substitutes_devices_and_creates_v1_snapshot`); `services/cabling/tests/test_topology_versions.py` (`test_first_save_creates_version_one`)
- **TOPO-TVER-3.** Restoring a topology version always appends a new version carrying
  `restored_from_id`, described `Restored from v<N>` unless the caller supplies a
  description, even when the restored canvas equals the current one. \
  Enforced in: `services/cabling/app/routes/versions.py` (`restore_version`) \
  Pinned by: `services/cabling/tests/test_topology_versions.py` (`test_restore_applies_snapshot_and_creates_new_version`); `services/cabling/tests/test_route_handlers_direct.py` (`test_versions_restore_default_description`)
- **TOPO-TVER-4.** A topology version number is `max + 1` for that topology under the
  unique `(topology_id, version_number)`, with the same 5-attempt retry as forks: for a
  save through `commit_topology_save`, whose retry runs its compare-and-swap again before
  it renumbers (TOPO-EDIT-7), and for a restore and an import through
  `commit_with_new_version`. \
  Enforced in: `services/cabling/app/services/version_service.py` (`_commit_with_new_version`, `commit_topology_save`, `commit_with_new_version`) \
  Pinned by: `services/cabling/tests/test_topology_versions.py` (`test_update_topology_retries_on_version_number_conflict`, `test_restore_retries_on_version_number_conflict`, `test_commit_with_new_version_exhausts_retries_and_raises`)
- **TOPO-TVER-5.** Deleting a topology deletes its versions. \
  Enforced in: `services/cabling/app/models/topology.py` (`TopologyVersion`) \
  Pinned by: `services/cabling/tests/test_topology_versions.py` (`test_delete_topology_cascades_versions`)

## 5. API surface

| Method | Path | Who may call | Success | Rules |
|---|---|---|---|---|
| GET | `/connections` | any signed-in user; a non-admin sees only rows touching a visible device, `notes` null | 200 | TOPO-CONN-6, TOPO-CONN-7, TOPO-CONN-8, TOPO-CONN-9, TOPO-CONN-15, TOPO-VIS-1 |
| GET | `/connections/{id}` | any signed-in user; a non-admin reads `notes` as null | 200 | TOPO-CONN-9 |
| POST | `/connections` | admin | 201 | TOPO-CONN-1 to TOPO-CONN-5, TOPO-BOUND-1 to TOPO-BOUND-3, TOPO-BOUND-6, TOPO-SHARE-1, TOPO-SHARE-8 |
| POST | `/connections/bulk` | admin | 200 | TOPO-CONN-12, TOPO-CONN-13, TOPO-CONN-14, TOPO-BOUND-4, TOPO-BOUND-5, TOPO-SHARE-8 |
| PATCH | `/connections/{id}` | admin | 200 | TOPO-SHARE-2 to TOPO-SHARE-7 |
| GET | `/connections/{id}/sharing-chain` | admin | 200 | TOPO-SHARE-9 |
| DELETE | `/connections/{id}` | admin | 204 | TOPO-CONN-10, TOPO-CONN-11 |
| POST | `/pathfind` | any signed-in user; a non-admin only between visible devices | 200 | TOPO-PATH-1 to TOPO-PATH-5, TOPO-PATH-8, TOPO-PATH-9, TOPO-PATH-11 |
| POST | `/pathfind/batch` | any signed-in user; a non-admin's hidden pairs are refused per pair | 200 | TOPO-PATH-7, TOPO-PATH-10, TOPO-PATH-11 |
| GET | `/topologies` | any signed-in user | 200 | TOPO-LIST-1 to TOPO-LIST-7 |
| POST | `/topologies` | any signed-in user | 201 | TOPO-CRUD-1, TOPO-TVER-2 |
| GET | `/topologies/{id}` | any signed-in user | 200 | TOPO-CRUD-2, TOPO-STRIP-3, TOPO-SHAPE-6 |
| PUT | `/topologies/{id}` | creator, or any admin | 200 | TOPO-EDIT-1 to TOPO-EDIT-8, TOPO-TVER-1, TOPO-STRIP-2, TOPO-STRIP-4, TOPO-SHAPE-5, TOPO-SHAPE-6 |
| DELETE | `/topologies/{id}` | creator, or any admin | 204 | TOPO-DEL-1, TOPO-DEL-2, TOPO-DEL-3, TOPO-TVER-5 |
| POST | `/topologies/{id}/clone` | any signed-in user | 201 | TOPO-CLONE-1, TOPO-TVER-2, TOPO-SHAPE-6 |
| POST | `/topologies/{id}/validate` | creator, or any admin | 200 | TOPO-VAL-1 to TOPO-VAL-11, TOPO-VAL-13, TOPO-SHAPE-6 |
| GET | `/topologies/{id}/versions` | any signed-in user | 200 | TOPO-VER-1 |
| GET | `/topologies/{id}/versions/diff?a&b` | any signed-in user | 200 | TOPO-VER-3, TOPO-STRIP-3, TOPO-SHAPE-6 |
| GET | `/topologies/{id}/versions/{vid}` | any signed-in user | 200 | TOPO-VER-2, TOPO-STRIP-3, TOPO-SHAPE-6 |
| POST | `/topologies/{id}/versions/{vid}/restore` | creator, or any admin | 200 | TOPO-VER-4, TOPO-VER-5, TOPO-TVER-3, TOPO-SHAPE-6 |
| GET | `/topologies/export?format` | any signed-in user | 200 | TOPO-BULK-1 to TOPO-BULK-5, TOPO-BULK-24, TOPO-BULK-26 |
| POST | `/topologies/import?format&dry_run` | any signed-in user; updates creator or admin per row | 200 | TOPO-BULK-5 to TOPO-BULK-19, TOPO-BULK-21, TOPO-BULK-22, TOPO-BULK-25 |
| GET | `/templates` | any signed-in user | 200 | TOPO-TMPL-1 |
| POST | `/templates` | any signed-in user | 201 | TOPO-TMPL-2, TOPO-TMPL-3, TOPO-SHAPE-5 |
| POST | `/templates/from-topology/{topology_id}` | any signed-in user | 201 | TOPO-TMPL-5, TOPO-TMPL-6, TOPO-TMPL-7, TOPO-SHAPE-6 |
| GET | `/templates/{id}` | any signed-in user | 200 | TOPO-TMPL-1, TOPO-STRIP-3, TOPO-SHAPE-6 |
| PUT | `/templates/{id}` | creator, or any admin | 200 | TOPO-TMPL-4, TOPO-SHAPE-5, TOPO-SHAPE-6 |
| DELETE | `/templates/{id}` | creator, or any admin | 204 | TOPO-TMPL-4 |
| POST | `/templates/{id}/instantiate` | any signed-in user | 201 | TOPO-TMPL-8, TOPO-TMPL-9, TOPO-TVER-2, TOPO-SHAPE-6 |

`/topologies/export` and `/topologies/import` are declared before `/topologies/{id}`, so
the literal paths are never read as an id. `GET /connections` and the version list take
`skip` (default 0) and `limit` (1 to 500, default 50); `GET /connections` also takes
`device_id`. A missing or invalid bearer token is 401 on every route; a non-admin on an
admin route is 403 (section 9).

## 6. Events

None. Cabling publishes no event. Reservations stages `reservation.wiring_changed` from
a save's answer (`reservations.md`, RES-FORK-8).

## 7. Internal API

Every row is guarded by `X-Internal-Token` (TOPO-FORK-1).

| Method | Path | Auth | Caller | Answers | Rules |
|---|---|---|---|---|---|
| GET | `/connections/internal` | `X-Internal-Token` | no caller in `services/` today | the unfiltered connection page | TOPO-CONNINT-1 |
| GET | `/connections/internal/by-port?device_id&port_name` | `X-Internal-Token` | inventory (port delete and rename guard) | `{connection_count, connection_ids}` | TOPO-CONNINT-2 |
| GET | `/fabric/internal?device_id` | `X-Internal-Token` | execution (VLAN allocation scope) | `{device_id, fabric_id, component_size, device_ids}` | TOPO-FABRIC-1 |
| GET | `/internal/protected-ports?device_id&device_id` | `X-Internal-Token` | execution (protected-port check, ADR 0019; not yet called on main) | `{devices: [{device_id, ports}]}` | TOPO-SHARE-10 |
| POST | `/topologies/{id}/validate/internal?l3` | `X-Internal-Token` | reservations (create, and a device-set PATCH while there is no fork) | `StoredTopologyValidationResponse` | TOPO-VAL-12, TOPO-VAL-14, TOPO-VAL-16, TOPO-SHAPE-6 |
| POST | `/internal/forks` | `X-Internal-Token` | reservations (activation, sweep backstop, lazy read) | `{fork_id, version_number}` (201) | TOPO-FSTATE-1, TOPO-FVER-1, TOPO-FORK-2 to TOPO-FORK-8, TOPO-ORDER-3, TOPO-SHAPE-8, TOPO-SHAPE-11, TOPO-PCHOICE-1 to TOPO-PCHOICE-5, TOPO-INST-1, TOPO-INST-5 |
| GET | `/internal/forks?skip&limit` | `X-Internal-Token` | reservations (archive reconcile, wiring heal) | `{reservation_ids, forks, total, skip, limit}` | TOPO-LISTF-1 |
| GET | `/internal/forks/by-device/{device_id}` | `X-Internal-Token` | inventory (device delete guard) | `{reservation_ids, connection_count, connection_ids}` | TOPO-BYDEV-1, TOPO-BYDEV-2 |
| POST | `/internal/forks/devices/batch` | `X-Internal-Token` | reservations (utilization report) | `{devices: {reservation_id: [device_id]}}` | TOPO-DEVB-1 |
| GET | `/internal/forks/{reservation_id}` | `X-Internal-Token` | reservations (fork read), execution (intended wiring), ai-orchestrator (purpose signals) | fork detail | TOPO-FORK-9, TOPO-FORK-25, TOPO-ORDER-4, TOPO-SHAPE-8 |
| GET | `/internal/forks/{reservation_id}/versions/{version_id}` | `X-Internal-Token` | reservations | one fork version with its canvas | TOPO-FORK-10, TOPO-SHAPE-8 |
| POST | `/internal/forks/{reservation_id}/versions/{version_id}/restore` | `X-Internal-Token` | reservations | `{id, valid, invalid_edges, draft_restored_from_id}` | TOPO-FORK-12, TOPO-ORDER-1, TOPO-ORDER-2, TOPO-ORDER-4, TOPO-MARKER-1, TOPO-FVER-3, TOPO-FSTATE-3, TOPO-SHAPE-8, TOPO-INST-2, TOPO-INST-3 |
| PUT | `/internal/forks/{reservation_id}/canvas` | `X-Internal-Token` | reservations | `{id, valid, invalid_edges}` | TOPO-FORK-11, TOPO-ORDER-1, TOPO-ORDER-2, TOPO-ORDER-4, TOPO-FVER-3, TOPO-FSTATE-3, TOPO-SHAPE-5, TOPO-SHAPE-8, TOPO-INST-2, TOPO-INST-3 |
| POST | `/internal/forks/{reservation_id}/save` | `X-Internal-Token` | reservations | `ForkSaveResponse` | TOPO-FORK-13 to TOPO-FORK-24, TOPO-ORDER-1 to TOPO-ORDER-4, TOPO-CLAIM-1 to TOPO-CLAIM-4, TOPO-PCHOICE-1 to TOPO-PCHOICE-5, TOPO-FVER-2, TOPO-MARKER-2, TOPO-FSTATE-4, TOPO-SHAPE-5, TOPO-SHAPE-8, TOPO-SHAPE-11, TOPO-INST-2, TOPO-INST-7 |
| POST | `/internal/forks/{reservation_id}/validate` | `X-Internal-Token` | reservations (device-set PATCH of an `ACTIVE` reservation) | `TopologyValidationResponse` | TOPO-FORK-26 |
| PUT | `/internal/forks/{reservation_id}/device-set` | `X-Internal-Token` | reservations (an edit of an `ACTIVE` reservation's devices, before it commits) | 204 | TOPO-ORDER-3 |
| POST | `/internal/forks/{reservation_id}/prune-devices` | `X-Internal-Token` | reservations (device removal) | `{fork_id, version_number, changed, released}` | TOPO-PRUNE-1 to TOPO-PRUNE-5, TOPO-ORDER-3, TOPO-FVER-4, TOPO-SHAPE-8, TOPO-INST-3 |
| POST | `/internal/forks/{reservation_id}/archive` | `X-Internal-Token` | reservations (terminal transitions, sweep) | `{fork_id, reservation_id, status}` or 204 | TOPO-FSTATE-2 |

## 8. Features

### 8.1 Physical connections

**What it does.** An admin records a cable between two device ports, singly or up to 200
at once; anyone signed in can list and read cables, a non-admin only those touching
devices they can see. These records are what pathfinding, validation, and fork wiring
run on.

**Surfaces.** User interface `frontend/src/pages/admin/ConnectionsPage.tsx` (section
8.17); routes `GET /connections`, `GET /connections/{id}`, `POST /connections`,
`POST /connections/bulk`, `DELETE /connections/{id}`.

**Rules.**

- **TOPO-CONN-1.** Creating a connection is admin or superadmin only and answers 201
  with the row. \
  Enforced in: `services/cabling/app/routes/connections.py` (`create_connection_endpoint`) \
  Pinned by: `services/cabling/tests/test_connections.py` (`test_create_connection`, `test_user_cannot_create`)
- **TOPO-CONN-2.** Port names are 1 to 255 characters, `notes` at most 2000, and
  `connection_type` at most 50 with default `ethernet`; the type is not checked against a
  vocabulary (issue #130). \
  Enforced in: `services/cabling/app/schemas/connection.py` (`ConnectionCreate`) \
  Pinned by: `services/cabling/tests/test_schema_bounds.py` (`test_connection_port_empty_rejected`, `test_connection_port_at_cap_accepted`, `test_connection_port_over_cap_rejected`, `test_connection_notes_over_cap_rejected`)
- **TOPO-CONN-3.** A connection from a port to the same port of the same device is 422
  `Cannot connect a port to itself`; two different ports of one device (a loopback) are
  allowed. \
  Enforced in: `services/cabling/app/services/connection_service.py` (`_validate_connection_row`) \
  Pinned by: `services/cabling/tests/test_connections.py` (`test_create_connection_same_port_self_loop`, `test_create_connection_self_loop`)
- **TOPO-CONN-4.** Cabling does not check that a port exists in inventory, and does not
  refuse an exact duplicate, a reverse duplicate, or a second cable on a port that
  already has one. By decision (the docstring of `create_connections_bulk` and the "warn,
  never block" comment in `MultiConnectDialog.tsx`). \
  Enforced in: `services/cabling/app/services/connection_service.py` (`create_connection`, `create_connections_bulk`) \
  Pinned by: `services/cabling/tests/test_connections.py` (`test_create_duplicate_connection`, `test_create_reverse_duplicate_connection`); `services/cabling/tests/test_connections_bulk.py` (`test_bulk_duplicates_all_created_none_rejected`)
- **TOPO-CONN-5.** `created_by` is the JWT `username` claim, or `unknown` when absent. \
  Enforced in: `services/cabling/app/routes/connections.py` (`create_connection_endpoint`, `create_connections_bulk_endpoint`) \
  Pinned by: `services/cabling/tests/test_connections.py` (`test_create_connection`)
- **TOPO-CONN-6.** The list is unfiltered for an admin, with no visibility lookup. For a
  non-admin it holds only connections with at least one endpoint in the caller's visible
  device set, applied in SQL so `total` is the filtered count; an empty visible set
  answers an empty page without a query. \
  Enforced in: `services/cabling/app/routes/connections.py` (`list_connections_endpoint`); `services/cabling/app/services/connection_service.py` (`list_connections`) \
  Pinned by: `services/cabling/tests/test_connections.py` (`test_non_admin_sees_only_connections_touching_visible_device`, `test_non_admin_visible_set_total_matches_filtered_count`, `test_admin_list_connections_never_calls_the_visibility_lookup`, `test_non_admin_empty_visible_set_returns_empty_page`)
- **TOPO-CONN-7.** When the visibility lookup fails for a non-admin, the list answers 503
  and returns nothing (fail closed). \
  Enforced in: `services/cabling/app/routes/connections.py` (`list_connections_endpoint`) \
  Pinned by: `services/cabling/tests/test_connections.py` (`test_non_admin_list_connections_inventory_unreachable_503`); `services/cabling/tests/test_visibility_oracle.py` (`test_list_connections_non_admin_fails_closed_when_visibility_unavailable`)
- **TOPO-CONN-8.** `device_id` filters to connections naming the device on either side;
  the list is ordered newest first, and connections created at the same instant (every
  row of one bulk create shares its transaction's `created_at`) are ordered by id
  ascending, so `skip` and `limit` pages never overlap or skip (issue #1589). \
  Enforced in: `services/cabling/app/services/connection_service.py` (`list_connections`) \
  Pinned by: `services/cabling/tests/test_connections.py` (`test_filter_connections_by_device_id`, `test_list_connections_pagination`); `services/cabling/tests/test_list_order_tiebreak.py` (`test_connections_list_breaks_created_at_ties_by_id`, `test_connections_device_filter_breaks_created_at_ties_by_id`); `services/cabling/tests/test_connection_list_order_live_pg.py` (`test_one_transaction_really_ties_created_at`, `test_page_walk_over_the_tie_returns_every_cable_once_in_id_order`); `tests/integration/test_connection_list_paging.py` (`test_bulk_created_cables_page_through_once_each_in_id_order`)
- **TOPO-CONN-9.** `GET /connections/{id}` follows the list's visibility rule
  (TOPO-CONN-7): an admin reads any row; a non-admin reads a row when at least one end is
  visible, and a row with no visible end answers the same 404 `Connection not found` an
  unknown id gets (issue #1008). Visibility is resolved first, so an unanswerable lookup
  is 503 `Could not verify device visibility; the connection was not returned. Retry the
  request.` for every id. On this read and on the list, an admin or superadmin reads
  every field of the row, and any other caller reads every field but `notes`, which is
  null for them whether or not the connection has notes; `created_by` and `modified_by`
  are answered to both. One function builds both answers from the visibility the caller
  was resolved to, as a copy, so the stored row keeps its notes. Notes are written by the
  two creates alone, which are admin only (section 5), and no route replaces them:
  `PATCH /connections/{id}` takes the sharing and refuses any other field (TOPO-SHARE-7).
  The answers of the single create and of that PATCH go to an admin and
  carry the notes. \
  Enforced in: `services/cabling/app/routes/connections.py` (`get_connection_endpoint`, `list_connections_endpoint`); `services/cabling/app/services/connection_service.py` (`answered_connection`); `services/cabling/app/services/visible_devices.py` (`resolve_caller_visibility`) \
  Pinned by: `services/cabling/tests/test_connections.py` (`test_user_can_get_connection`, `test_get_connection_not_found`, `test_user_get_connection_with_no_visible_end_is_404`, `test_user_get_connection_visibility_unavailable_is_503`, `test_admin_get_connection_never_calls_inventory`); `services/cabling/tests/test_connection_notes.py` (`test_every_answer_that_declares_notes_is_in_the_table`, `test_a_caller_who_is_not_an_admin_reads_null_notes`, `test_an_admin_reads_the_notes`, `test_a_page_answers_null_notes_on_every_row`, `test_the_answer_is_a_copy_and_the_row_keeps_its_notes`, `test_no_write_of_a_non_admin_reaches_the_stored_notes`); `tests/integration/test_connection_notes.py` (`test_a_regular_user_reads_a_cable_with_null_notes_and_an_admin_reads_them`)
- **TOPO-CONN-10.** Deleting a connection is admin only; an unknown id is 404. \
  Enforced in: `services/cabling/app/routes/connections.py` (`delete_connection_endpoint`) \
  Pinned by: `services/cabling/tests/test_connections.py` (`test_delete_connection`, `test_user_cannot_delete`, `test_delete_connection_not_found`)
- **TOPO-CONN-11.** Deleting a connection consults no fork and no reservation: a cable a
  live fork's wiring uses can be deleted, and the fork's rows keep its id as a bare
  `physical_connection_id`. By decision: ADR 0007 (Decision 5) accepts a graph change
  under a live reservation, with a re-save as the recovery. \
  Enforced in: `services/cabling/app/services/connection_service.py` (`delete_connection`) \
  Pinned by: none
- **TOPO-CONN-12.** A bulk request carries 1 to 200 items; anything else, or a malformed
  item, is 422 for the whole request. \
  Enforced in: `services/cabling/app/schemas/connection.py` (`ConnectionBulkCreate`) \
  Pinned by: `services/cabling/tests/test_connections_bulk.py` (`test_bulk_cap_enforcement_over_200_rejected`, `test_bulk_empty_items_rejected`, `test_bulk_at_cap_200_accepted`, `test_bulk_malformed_row_rejected_at_schema_level`)
- **TOPO-CONN-13.** Bulk applies the single-create row rules to every row; a rejected
  row never blocks the others, and the answer is always 200 with `created`, `rejected`,
  and one `rows` entry per item in request order (`index`, `status`, `connection_id`,
  `error`). \
  Enforced in: `services/cabling/app/services/connection_service.py` (`create_connections_bulk`, `_validate_connection_row`) \
  Pinned by: `services/cabling/tests/test_connections_bulk.py` (`test_bulk_happy_path_all_created`, `test_bulk_mixed_batch_indexes_line_up`, `test_bulk_self_loop_rejected_siblings_created`)
- **TOPO-CONN-14.** All accepted bulk rows are inserted in one commit; a batch with no
  accepted row commits nothing. \
  Enforced in: `services/cabling/app/services/connection_service.py` (`create_connections_bulk`) \
  Pinned by: `services/cabling/tests/test_connections_bulk.py` (`test_bulk_single_commit_not_per_row`, `test_bulk_all_rejected_no_commit`)
- **TOPO-CONN-15.** Each cable `GET /connections` answers carries, for both ends, the
  device's name (`device_a_name`, `device_b_name`) and whether the caller may read that
  device (`device_a_visible`, `device_b_visible`: always true for an admin, else whether
  it is in the visible set that filtered the list). By decision (issue #2154, owner
  decision 2026-12-22): a device the caller may read is always named; one they may not
  read is named only when the row's other end is a device under test they may read, so a
  user reads what their own device under test is cabled to, and a switch they share with
  others does not name the hidden devices behind it. Whether a device is a device under
  test is `connection_type_is_dut` of the connection type inventory answers, the
  definition its `dut_only` filter keeps (`inventory.md`, INV-LIST-3): true for
  `Management` alone. Every other end withholds the name: a switch of any layer; a
  `Hypervisor` one, which HERD makes only as a dynamic instance (`inventory.md`,
  INV-TPL-13), so the virtual machine of the user's own reservation too; one with no
  driver, which only an old row can be, since a device template can be neither created
  without a driver nor updated to have none (INV-TPL-9, INV-TPL-16); one of a type HERD
  does not know. The rule is the row's: a hidden device named on its cable to the
  user's device under test is null on its cable to a switch they share. A withheld name is
  null in the answer; the row is answered either way. Of a device the caller may not read, a row carries its id and the
  port the cable is on, as it did before that decision, the false flag, and its name when
  the rule gives it, and nothing else about that device. Only the ends of the rows
  already chosen for the page (TOPO-CONN-6, TOPO-CONN-8) are named, so no id a caller
  sends is ever named by itself:
  a `device_id` with no cable the caller may see answers an empty page and asks for no
  name, and a deleted cable takes its names with it. The names come from inventory's
  `POST /internal/devices/batch` with the internal token, each distinct device once, at
  most 500 ids a request, so a page costs one request, or two past 500 devices; only
  `id`, `name`, and `connection_type` are read, and the last decides the rule and is not
  answered. A name is answered exactly as inventory holds it, white space
  included. The name read fails open, for the name only: a missing internal token, a
  transport error, a status other than 200, a body that cannot be read, or more than 4
  seconds for the whole page leaves the names not yet read null, logs
  `cable_device_names_unavailable` with a class name or fixed reason, and answers every
  cable as before; a device inventory does not return is null too, and a hidden device is
  not named while the connection type of the row's other end was not read. No pooled
  database connection is held during it. `GET /connections/{id}`, the writes, and
  `GET /connections/internal` carry no names. \
  Enforced in: `services/cabling/app/routes/connections.py` (`list_connections_endpoint`); `services/cabling/app/services/device_types.py` (`fetch_cable_ends`, `answered_name`, `DEVICE_NAMES_DEADLINE_SECONDS`, `INVENTORY_BATCH_MAX_IDS`); `services/common/herd_common/connection_types.py` (`connection_type_is_dut`, `DUT_CONNECTION_TYPES`); `services/cabling/app/schemas/connection.py` (`ListedConnectionResponse`) \
  Pinned by: `services/cabling/tests/test_connection_end_names.py` (`test_a_regular_user_reads_the_far_ends_name_and_nothing_else_about_it`, `test_a_hidden_far_end_is_named_only_when_the_near_end_is_a_device_under_test`, `test_with_both_ends_hidden_neither_is_named`, `test_a_cable_between_two_hidden_devices_is_an_admins_only`, `test_one_device_is_named_on_the_dut_s_cable_and_not_on_the_switch_s`, `test_a_kind_that_was_not_answered_withholds_the_hidden_name_only`, `test_a_near_end_whose_batch_failed_withholds_the_hidden_name`, `test_a_far_end_the_caller_may_read_is_marked_visible`, `test_no_request_names_a_device_the_caller_has_no_cable_to`, `test_a_name_goes_with_its_cable`, `test_a_caller_who_loses_the_device_loses_the_name`, `test_an_admin_reads_every_name_with_no_visibility_lookup`, `test_a_device_inventory_does_not_return_is_null_and_a_blank_name_is_kept`, `test_a_failed_name_read_costs_the_name_and_never_the_cable`, `test_no_internal_token_costs_the_name_only`, `test_a_name_read_that_hangs_is_given_up_at_the_deadline`, `test_forty_cables_cost_one_name_read`, `test_more_ends_than_a_batch_takes_are_named_in_two_and_one_failing_keeps_the_other`, `test_the_deadline_is_four_seconds_for_every_batch_together`, `test_no_database_connection_is_held_during_the_name_read`, `test_the_internal_list_and_the_single_read_carry_no_names`); `tests/integration/test_device_names_for_regular_users.py` (`test_the_cable_list_names_a_switch_only_to_a_user_cabled_to_it_now`, `test_a_regular_users_reads_name_the_granted_switch_and_the_one_they_may_not_see`)
- **TOPO-CONN-16.** The device page's Ports table, the Inventory list's expanded row, and
  a reservation's Inventory tab say what a port is connected to from that list alone,
  through one helper and one component: `<device>, <port>`, the name a link to the
  device's page when the caller may read it and plain text when they may not. A null name
  reads `Hidden device` when the caller may not read the device (its name was withheld or
  not read, or the device is gone: the answer does not tell them apart) and `Unknown
  device` when they may; a name that is empty or only white space reads `Unnamed device`;
  each in gray, with the id in the words' tooltip only; the cable's port is still shown, and a
  device the caller may read keeps its link. No part of an id is ever the text. A port
  with two cables shows both, and a cable between two ports of the device shows on both.
  Each table sends one connections read per 500 cables of the device and no read for
  names. A port is said not to be cabled (`-`, on the Inventory list `Not connected`) only
  once that read has answered. While it is out, the two expanded rows show
  `Loading ports...` in place of the table and the device page shows it in the column.
  When it fails, each place shows the shared load error, on the device page above the
  table, whose column then reads `Could not load`. When only a refresh fails, `Could not
  refresh this device's connections.` stands above the far ends already read. Renaming
  or deleting a device reads the connections again in the browser tab that did it, so its
  tables do not keep the old name. \
  Enforced in: `frontend/src/lib/cableFarEnds.ts` (`cableFarEndsByPort`, `farEndLabel`); `frontend/src/components/devices/CableFarEnds.tsx` (`CableFarEnds`); `frontend/src/components/devices/PortsSection.tsx` (`NO_CABLE_TEXT`); `frontend/src/api/inventory.ts` (`useUpdateDevice`, `useDeleteDevice`, `useBulkDeleteDevices`); `frontend/src/lib/nameLabels.ts` (`resolvedDeviceLabel`) \
  Pinned by: `frontend/src/test/components/cableFarEnds.test.tsx` (`a far end the viewer may read is a link to its page, named (far end on side %s)`, `one the viewer may not see is its name as plain text, with no link (far end on side %s)`, `a name of %j reads %s, with the cable's port, and never the id`, `a readable far end whose name could not be read keeps its link, under the words`, `a cable from a cabling service that answers no names reads Unknown device, with no link`, `two cables on one port both show`, `a cable between two ports of the device shows on both`, `forty cables cost one cable read and no name read`, `no port reads as not cabled while the cable read is out`, `no port reads as not cabled when the cable read fails, and the shared error shows`, `a port with no cable reads as not cabled once the cable read has answered`, `a failed refresh keeps the far ends and says so`); `frontend/src/test/api/inventory.test.tsx` (`%s has the cables read again, so no table keeps the old name`); `tests/e2e/test_device_names_regular_user_playwright.py` (`test_a_regular_user_reads_the_far_end_of_a_cable_by_name_on_the_inventory_list_and_device_page`, `test_a_shared_switch_does_not_name_the_hidden_devices_behind_it`, `test_a_regular_user_reads_device_names_on_the_calendar_routes_and_inventory_tabs`)
- **TOPO-CONNINT-1.** `GET /connections/internal` takes the same parameters as the
  user-facing list and answers unfiltered, with every field of a row. \
  Enforced in: `services/cabling/app/routes/connections.py` (`list_connections_internal`) \
  Pinned by: `services/cabling/tests/test_connections.py` (`test_internal_list_connections_valid_token`, `test_internal_list_connections_invalid_token_403`, `test_internal_list_connections_missing_token`, `test_internal_list_connections_device_filter`); `services/cabling/tests/test_connection_notes.py` (`test_the_internal_list_needs_the_token_whoever_the_caller_is`)
- **TOPO-CONNINT-2.** `GET /connections/internal/by-port` answers how many connections
  name one device port: a row counts when its A end is (`device_id`, `port_name`) or its
  B end is, by exact name, a loopback naming the port on both ends once.
  `connection_count` is the true total and `connection_ids` at most 10 ids sorted by
  their text; a port no row names, or a device or name cabling has never seen, answers
  zero and empty, not 404. An empty `port_name` or a missing token header is 422 and a
  wrong token 403 `Invalid internal token`. \
  Enforced in: `services/cabling/app/routes/connections.py` (`list_connections_by_port_internal`); `services/cabling/app/services/connection_service.py` (`connections_naming_port`) \
  Pinned by: `services/cabling/tests/test_connections_by_port.py` (`test_a_end_and_b_end_both_count`, `test_same_port_name_on_another_device_does_not_count`, `test_port_name_match_is_exact`, `test_loopback_naming_the_port_on_both_ends_counts_once`, `test_sample_is_capped_while_count_is_the_true_total`, `test_uncabled_port_is_zero_and_empty`, `test_wrong_token_is_403`, `test_missing_token_is_422`, `test_empty_port_name_is_422`)

**Out of scope.** Ports, devices, and device groups themselves are inventory's
(`inventory.md`). Inventory's device delete guard reads this area's by-device route
(TOPO-BYDEV-1), and its port delete and rename guard reads the by-port route
(TOPO-CONNINT-2); both guards are specified there.

### 8.2 The device-group boundary on cabling

**What it does.** With the boundary on (the default), an admin cannot cable two devices
that belong to different labs, meaning device-group sets that share no group. A device
in no group can be cabled to anything.

**Surfaces.** Routes `POST /connections` and `POST /connections/bulk`; inventory
`GET /device-groups/device/{id}` with the caller's JWT (section 10); setting
`ENFORCE_DEVICE_GROUP_BOUNDARIES`.

**Rules.**

- **TOPO-BOUND-1.** With the boundary on, a connection whose two devices both have
  groups and share none is 422 `Devices belong to different device groups and share none;
  cross-group cabling is disabled.`; an ungrouped device on either side, or one shared
  group, allows it. \
  Enforced in: `services/cabling/app/services/connection_service.py` (`_enforce_device_group_boundary`) \
  Pinned by: `services/cabling/tests/test_service_unit.py` (`test_rejects_cross_group_connection`, `test_allows_shared_group_connection`, `test_allows_when_either_device_ungrouped`)
- **TOPO-BOUND-2.** Membership is read from inventory with the caller's own JWT (5 s); a
  404 for either device refuses the row with 422 `Device A does not exist` or `Device B
  does not exist`, the end as the body and the create forms name it, never the device's
  id (issue #2152; `Device A` when both are gone, since A is looked up first). The
  existence check runs only while the boundary is on. \
  Enforced in: `services/cabling/app/services/device_group_guard.py` (`fetch_device_group_ids`, `DeviceNotFoundError`); `services/cabling/app/services/connection_service.py` (`_enforce_device_group_boundary`) \
  Pinned by: `services/cabling/tests/test_service_unit.py` (`test_rejects_connection_when_device_does_not_exist`); `services/cabling/tests/test_route_handlers_direct.py` (`test_device_group_guard_404_raises_device_not_found`, `test_device_group_guard_returns_group_ids`)
- **TOPO-BOUND-3.** On single create, membership that cannot be read (transport error, or
  a status of 400 or above other than 404) lets the connection through and logs
  `device_group_boundary_unverified` (fail open). By decision (the docstring of
  `_enforce_device_group_boundary`, issue #392). A 200 whose body is not a list of
  objects each with a UUID `id` (TOPO-CALL-1) is 503 `Could not verify device-group
  membership; the connection was not created. Retry the request.` and creates nothing. \
  Enforced in: `services/cabling/app/services/device_group_guard.py` (`fetch_device_group_ids`, `DeviceGroupsUnreadableError`); `services/cabling/app/services/connection_service.py` (`_enforce_device_group_boundary`) \
  Pinned by: `services/cabling/tests/test_service_unit.py` (`test_allows_when_inventory_unavailable_fail_open`); `services/cabling/tests/test_route_handlers_direct.py` (`test_device_group_guard_unreachable_returns_none`, `test_device_group_guard_bad_response_returns_none`); `services/cabling/tests/test_peer_answers_that_cannot_be_used.py` (`test_a_group_list_that_cannot_be_used_is_not_known`, `test_a_single_create_on_such_group_lists_creates_nothing`, `test_a_single_create_beside_a_failed_call_is_still_the_503`, `test_a_single_create_after_a_failed_call_goes_through_and_is_logged`, `test_usable_group_lists_still_decide_both_creates`)
- **TOPO-BOUND-4.** On bulk create, membership that cannot be read for any device in the
  batch, for any reason TOPO-BOUND-3 names, refuses the whole request with 503 and
  creates nothing (fail closed). By decision (the docstring of
  `_resolve_group_cache_for_batch`). \
  Enforced in: `services/cabling/app/services/connection_service.py` (`create_connections_bulk`, `_resolve_group_cache_for_batch`) \
  Pinned by: `services/cabling/tests/test_connections_bulk.py` (`test_bulk_unverifiable_device_fails_closed_creates_nothing`, `test_bulk_unverifiable_device_503_creates_nothing_http`); `services/cabling/tests/test_peer_answers_that_cannot_be_used.py` (`test_a_bulk_create_on_such_group_lists_creates_nothing`, `test_usable_group_lists_still_decide_both_creates`)
- **TOPO-BOUND-5.** Bulk reads each distinct device once, concurrently, before any row is
  judged; a device inventory answers 404 for rejects only the rows that name it. \
  Enforced in: `services/cabling/app/services/connection_service.py` (`_resolve_group_cache_for_batch`, `_cached_fetch_group_ids`) \
  Pinned by: `services/cabling/tests/test_connections_bulk.py` (`test_bulk_resolves_group_ids_once_per_distinct_device_id`, `test_bulk_memoizes_group_lookups_across_batch`, `test_bulk_confirmed_not_found_rejects_only_its_rows_siblings_created`, `test_bulk_cached_device_not_found_rejects_every_row`)
- **TOPO-BOUND-6.** With the boundary off, no inventory call is made and neither the
  boundary nor device existence is checked. \
  Enforced in: `services/cabling/app/services/connection_service.py` (`_enforce_device_group_boundary`, `create_connections_bulk`) \
  Pinned by: `services/cabling/tests/test_service_unit.py` (`test_disabled_enforcement_skips_membership_fetch`)

**Out of scope.** Device-group membership itself is inventory's (`inventory.md`).

### 8.3 Pathfinding

**What it does.** Given two devices, HERD lists every shortest chain of cables between
them, including the ports each cable uses. A non-admin cannot ask about a device they
cannot see, and a hop through such a device comes back blanked.

**Surfaces.** Routes `POST /pathfind` and `POST /pathfind/batch`; the editor's edge
status (section 8.15) and ai-orchestrator (`ai-features.md`) call them.

**Rules.**

- **TOPO-PATH-1.** Pathfind answers every shortest-hop path between the two devices, each
  hop carrying `device_id`, `port_in`, and `port_out`; `hop_count` is the number of
  devices on a path, endpoints included. With no path it answers `reachable` false,
  `hop_count` 0, `paths` empty. \
  Enforced in: `services/cabling/app/routes/pathfind.py` (`pathfind_endpoint`); `services/cabling/app/services/pathfind_service.py` (`find_all_shortest_paths`) \
  Pinned by: `services/cabling/tests/test_pathfind.py` (`test_direct_connection`, `test_linear_chain`, `test_no_path`, `test_shortest_path_wins`, `test_path_includes_ports`)
- **TOPO-PATH-2.** The cabling graph is undirected: a cable recorded A to B is walkable
  both ways. \
  Enforced in: `services/cabling/app/services/pathfind_service.py` (`build_adjacency_graph`) \
  Pinned by: `services/cabling/tests/test_pathfind.py` (`test_bidirectional`, `test_cycle_does_not_loop`)
- **TOPO-PATH-3.** A device paired with itself answers one path of one hop. \
  Enforced in: `services/cabling/app/services/pathfind_service.py` (`find_all_shortest_paths`) \
  Pinned by: `services/cabling/tests/test_pathfind.py` (`test_same_device`)
- **TOPO-PATH-4.** Paths through the same sequence of intermediate devices collapse to
  one (parallel cables are one route); distinct sequences are separate paths, at most 256. \
  Enforced in: `services/cabling/app/services/pathfind_service.py` (`find_all_shortest_paths`, `_enumerate_paths`, `MAX_ENUMERATED_PATHS`) \
  Pinned by: `services/cabling/tests/test_pathfind.py` (`test_parallel_cables_through_same_intermediate_collapse`, `test_parallel_paths_via_distinct_intermediates`, `test_path_count_cap_truncates_on_dense_mesh`, `test_path_count_cap_does_not_truncate_collapsed_parallel_cables`)
- **TOPO-PATH-5.** The graph is loaded only for the connected components of the
  requested devices, and that includes intermediate devices that are not themselves
  requested, so scoping never loses a path. \
  Enforced in: `services/cabling/app/services/pathfind_service.py` (`build_adjacency_graph`) \
  Pinned by: `services/cabling/tests/test_pathfind.py` (`test_scoped_graph_loads_only_in_scope_component`, `test_scoped_graph_includes_off_scope_intermediates`, `test_scoped_results_match_unscoped`)
- **TOPO-PATH-6.** In-process callers (validation, fork wiring) can require a path to
  leave the source on one port and reach the target on one port; the filter applies
  during the search, never falls back to an unconstrained answer, can pick a longer path,
  and is ignored when both devices are the same. The HTTP routes take no port. \
  Enforced in: `services/cabling/app/services/pathfind_service.py` (`find_all_shortest_paths`, `find_all_shortest_paths_async`) \
  Pinned by: `services/cabling/tests/test_pathfind.py` (`test_port_constraint_selects_between_two_direct_cables`, `test_port_constraint_no_match_on_source_returns_empty`, `test_port_constraint_no_match_on_target_returns_empty`, `test_port_constraint_can_select_longer_than_unconstrained_shortest`, `test_port_constraint_same_device_ignores_ports`)
- **TOPO-PATH-7.** Batch takes up to 2000 pairs (more is 422), builds the graph once,
  and answers one result per pair in request order, each the single route's shape plus
  the echoed pair; an empty list answers an empty list. \
  Enforced in: `services/cabling/app/routes/pathfind.py` (`pathfind_batch_endpoint`); `services/cabling/app/schemas/pathfind.py` (`MAX_BATCH_PAIRS`, `PathfindBatchRequest`) \
  Pinned by: `services/cabling/tests/test_pathfind.py` (`test_batch_multiple_pairs_single_graph_build`, `test_batch_preserves_request_order_and_echoes_pairs`, `test_batch_result_matches_single_endpoint_shape`, `test_batch_over_cap_returns_422`, `test_batch_at_cap_accepted`, `test_batch_empty_pairs_returns_empty_results`)
- **TOPO-PATH-8.** For a non-admin, a request whose source or target is outside the
  caller's visible devices is 404 `Device not found`, the same answer an unknown device
  gets, and nothing is resolved. \
  Enforced in: `services/cabling/app/routes/pathfind.py` (`pathfind_endpoint`, `DEVICE_NOT_FOUND`) \
  Pinned by: `services/cabling/tests/test_visibility_oracle.py` (`test_pathfind_non_admin_refuses_hidden_endpoint`, `test_pathfind_non_admin_refuses_unknown_device_identically`)
- **TOPO-PATH-9.** For a non-admin, every hop through a device outside the visible set
  comes back with `device_id` null, `hidden` true, and no port names, in its position, so
  `hop_count` and reachability equal an admin's answer. In-process callers always get
  whole hops. \
  Enforced in: `services/cabling/app/routes/pathfind.py` (`_redact_paths`); `services/cabling/app/schemas/pathfind.py` (`PathHop`) \
  Pinned by: `services/cabling/tests/test_visibility_oracle.py` (`test_pathfind_non_admin_redacts_hidden_transit_hop`, `test_pathfind_admin_sees_the_transit_hop`)
- **TOPO-PATH-10.** In a batch, a non-admin's pair naming a hidden device is answered in
  place as unreachable with `error` `Device not found`, its devices never seed the graph,
  and the other pairs resolve; a genuinely unreachable pair has `error` null. \
  Enforced in: `services/cabling/app/routes/pathfind.py` (`pathfind_batch_endpoint`) \
  Pinned by: `services/cabling/tests/test_visibility_oracle.py` (`test_batch_non_admin_refuses_hidden_pair_and_resolves_the_rest`, `test_batch_unreachable_pair_stays_distinguishable_from_a_refused_one`, `test_batch_admin_resolves_the_hidden_pair`)
- **TOPO-PATH-11.** When the visibility lookup fails for a non-admin, both routes answer
  503 and resolve nothing (fail closed). \
  Enforced in: `services/cabling/app/routes/pathfind.py` (`_VISIBILITY_UNAVAILABLE`) \
  Pinned by: `services/cabling/tests/test_visibility_oracle.py` (`test_pathfind_non_admin_fails_closed_when_visibility_unavailable`, `test_batch_non_admin_fails_closed_when_visibility_unavailable`)
- **TOPO-VIS-1.** One helper decides visibility for the connection list, validate,
  pathfind, import, and export (for the device names it writes, TOPO-BULK-26): an admin or superadmin gets no filter and causes no visibility
  lookup; anyone else gets the set inventory's `GET /device-groups/visible-devices` returns
  for their own id with their own JWT (5 s); a transport error or a non-200 is a 503 with
  the route's own wording, and a missing `Authorization` header is a 500. On the
  connection list the same set, with the connection type of a row's visible end, also
  decides which device names the row carries (TOPO-CONN-15); on the list and on
  `GET /connections/{id}`, no filter also means `notes` is answered (TOPO-CONN-9). \
  Enforced in: `services/cabling/app/services/visible_devices.py` (`resolve_caller_visibility`, `fetch_visible_device_ids`) \
  Pinned by: `services/cabling/tests/test_visibility_oracle.py` (`test_validate_admin_never_calls_the_visibility_lookup`, `test_list_connections_admin_never_calls_the_visibility_lookup`); `services/cabling/tests/test_connections.py` (`test_non_admin_list_connections_missing_authorization_header`)

**Out of scope.** Which device groups a user sees is inventory's (`inventory.md`).

### 8.4 Listing and creating topologies

**What it does.** Everyone signed in sees every saved topology, can search by name,
filter to their own, and sort by name, owner, created, or updated. Anyone can create an
empty topology and draw on it.

**Surfaces.** User interface `frontend/src/pages/TopologyPage.tsx` (section 8.14);
routes `GET /topologies`, `POST /topologies`, `GET /topologies/{id}`.

**Rules.**

- **TOPO-LIST-1.** Every role reads every topology; the list filters only narrow it. By
  decision ([ROLES.md](../ROLES.md), Get a topology, issue #763). \
  Enforced in: `services/cabling/app/routes/topologies.py` (`list_topologies`, `get_topology`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_other_user_can_read_topology`); `services/cabling/tests/test_topology_list_controls.py` (`test_owner_all_equals_the_default`)
- **TOPO-LIST-2.** `search` (at most 255 characters) is a case-insensitive substring of
  the name with `%` and `_` literal and surrounding whitespace ignored; blank means no
  filter. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`list_topologies`) \
  Pinned by: `services/cabling/tests/test_topology_list_controls.py` (`test_search_is_case_insensitive_substring_and_total_is_filtered`, `test_search_treats_like_wildcards_literally`, `test_search_ignores_surrounding_whitespace`, `test_blank_search_is_no_filter`, `test_search_at_the_length_cap_is_accepted`)
- **TOPO-LIST-3.** `owner=mine` keeps topologies whose `created_by` is the caller's JWT
  `sub`, for admins too; `all` is the default. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`list_topologies`, `TopologyOwnerFilter`) \
  Pinned by: `services/cabling/tests/test_topology_list_controls.py` (`test_owner_mine_returns_only_the_callers_topologies`, `test_owner_mine_for_an_admin_is_the_admins_own`, `test_owner_mine_with_nothing_owned_is_empty`)
- **TOPO-LIST-4.** `sort_by` is one of `name`, `owner_name`, `created_at`, `updated_at`
  (default `updated_at`) and `sort_dir` one of `asc`, `desc` (default `desc`); an unknown
  `owner`, `sort_by`, or `sort_dir` is 422. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`TopologySortField`, `TopologySortDir`) \
  Pinned by: `services/cabling/tests/test_topology_list_controls.py` (`test_default_order_is_updated_at_desc`, `test_each_sort_field_ascending`, `test_each_sort_field_descending`, `test_bad_values_are_422`)
- **TOPO-LIST-5.** Text fields sort by `lower(coalesce(column, ''))` with the byte-order
  `C` collation on Postgres only, so a missing owner sorts as empty and both databases
  agree; every ordering ends with id ascending. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`_topology_order_by`) \
  Pinned by: `services/cabling/tests/test_topology_list_controls.py` (`test_null_owner_name_sorts_as_empty`, `test_full_tie_falls_back_to_id_ascending`, `test_tiebreak_keeps_pages_disjoint_and_complete`, `test_order_by_uses_byte_order_collation_on_postgres_only`); `services/cabling/tests/test_topology_list_order_live_pg.py` (`test_name_order_is_case_folded_byte_order_on_postgres`, `test_owner_name_order_places_null_as_empty_on_postgres`)
- **TOPO-LIST-6.** `total` counts the filtered set; `limit` is 1 to 500 (default 50). \
  Enforced in: `services/cabling/app/routes/topologies.py` (`list_topologies`) \
  Pinned by: `services/cabling/tests/test_topology_list_controls.py` (`test_total_is_filtered_not_the_page_size`, `test_search_owner_sort_and_page_combined`)
- **TOPO-LIST-7.** `id`, repeated, at most 100 (`TOPOLOGY_LIST_MAX_IDS`), keeps only the
  topologies with one of those ids, for any role (TOPO-LIST-1), and narrows with the
  other filters; an id with no topology is left out of the answer and a repeated id
  counts once. More than 100, or an id that is not a UUID, is 422; no `id` is no filter.
  The Reservations list reads the names of a page's topologies through it in one request
  (RES-LIST-15, issue #2140). \
  Enforced in: `services/cabling/app/routes/topologies.py` (`list_topologies`, `TOPOLOGY_LIST_MAX_IDS`) \
  Pinned by: `services/cabling/tests/test_topology_list_controls.py` (`test_id_filter_returns_only_the_named_topologies`, `test_id_filter_reads_another_users_topologies`, `test_id_filter_leaves_out_an_id_with_no_topology`, `test_id_filter_counts_a_repeated_id_once`, `test_id_filter_narrows_with_the_other_filters`, `test_id_filter_with_no_id_is_no_filter`, `test_id_filter_takes_100_ids_and_refuses_101`, `test_id_filter_refuses_an_id_that_is_not_a_uuid`); `tests/integration/test_topology_names_by_id.py` (`test_a_regular_user_reads_names_by_id_and_a_deleted_topology_is_left_out`)
- **TOPO-CRUD-1.** Any signed-in user creates a topology from a name of 1 to 100
  characters; `created_by` is the JWT `sub`, `owner_name` the `username` claim (empty
  when absent), and the canvas starts null. The body carries no canvas. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`create_topology`); `services/cabling/app/schemas/topology.py` (`TopologyCreate`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_create_topology`, `test_create_topology_empty_name`, `test_owner_name_in_list`); `services/cabling/tests/test_schema_bounds.py` (`test_topology_name_at_cap_accepted`, `test_topology_name_over_cap_rejected`)
- **TOPO-CRUD-2.** `GET /topologies/{id}` answers any signed-in user with the full
  canvas, reduced by the device node allowlist (TOPO-STRIP-3); an unknown id is 404. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`get_topology`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_get_topology`, `test_get_topology_not_found`, `test_other_user_can_read_topology`)

**Out of scope.** Topology names are not unique. AI-generated topologies are created by
ai-orchestrator (`ai-features.md`).

### 8.5 Editing a topology and the reservation edit lock

**What it does.** The creator or an admin saves a new name or canvas. While a reservation
someone else holds still references the topology, its drawing cannot be changed by
anyone but that reservation's owner or an admin.

**Surfaces.** User interface `frontend/src/pages/TopologyEditorPage.tsx` (Save); route
`PUT /topologies/{id}`; reservations `GET /internal/by-topology/{topology_id}`
(`reservations.md`, RES-INTERNAL-5).

**Rules.**

- **TOPO-EDIT-1.** Only the creator, an admin, or a superadmin may update; anyone else
  gets 403 `Not authorized to update this topology`, after the 404 for an unknown id. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`update_topology`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_update_topology_by_creator`, `test_update_topology_by_admin`, `test_update_topology_by_superadmin`, `test_update_topology_forbidden_for_other_user`, `test_update_topology_not_found`)
- **TOPO-EDIT-2.** `name` (1 to 100), `canvas_data`, and `description` (at most 2000)
  are optional; a missing canvas keeps the stored one, and `description` is written only
  to the version a canvas change appends. \
  Enforced in: `services/cabling/app/schemas/topology.py` (`TopologyUpdate`); `services/cabling/app/routes/topologies.py` (`update_topology`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_update_topology_null_canvas_preserves_existing`, `test_update_topology_name_only`, `test_update_topology_canvas_only`); `services/cabling/tests/test_schema_bounds.py` (`test_topology_update_name_empty_rejected`, `test_topology_description_over_cap_rejected`)
- **TOPO-EDIT-3.** Every update sets `modified_by` to the caller and keeps `owner_name`. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`update_topology`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_topology_modified_by_set_on_update`, `test_owner_name_preserved_on_update`)
- **TOPO-EDIT-4.** When the canvas changes (TOPO-STRIP-4) and the caller is not an admin, cabling asks
  reservations for every reservation on the topology; any `PENDING`,
  `PENDING_PROVISION`, or `ACTIVE` one owned by another user refuses the update with 409
  `{message, reservations}`, each entry as in the restore's refusal (TOPO-VER-5): `{id,
  status, end_time, purpose, owner_name}` for a reservation the caller may see, and
  `{status}` for a holder they may not, or whose name or visibility cannot be read. The
  caller's own reservations never block and are not listed. The editor's toast is the
  `message`, `Topology is in use by an active reservation owned by another user; editing
  its wiring is blocked`, then a colon and the reservations, as a refused configuration
  restore names them (`formatRestoreBlocked`): at most three, each by its purpose and
  owner or as `another user's reservation`, with its status, then `and N more` (issue
  #2344). \
  Enforced in: `services/cabling/app/routes/topologies.py` (`update_topology`); `services/cabling/app/services/reservation_guard.py` (`find_blocking_reservations`, `blocking_reservations_for_caller`, `_BLOCKING_STATUSES`); `services/common/herd_common/reservation_names.py` (`name_blocking_reservations`); `frontend/src/api/topologies.ts` (`useUpdateTopology`); `frontend/src/lib/errors.ts` (`restoreBlockedDetail`, `formatRestoreBlocked`) \
  Pinned by: `frontend/src/test/api/topologies.test.tsx` (`useUpdateTopology toasts %s (issues #1865, #2344)`); `frontend/src/test/lib/errors.test.ts` (`shows the caller's sentence for a refusal with none of its own`); `tests/e2e/test_topology_lost_save_playwright.py` (`test_a_save_refused_by_the_edit_lock_says_why_and_which_reservation_holds_the_topology`); `services/cabling/tests/test_topology_versions.py` (`test_a_creators_save_refusal_says_what_the_restore_refusal_does`); `tests/integration/test_restore_refusals_name_reservations.py` (`test_a_refusal_names_only_the_bookings_the_reader_may_see`); `services/cabling/tests/test_topologies.py` (`test_update_topology_canvas_blocked_by_other_users_reservation`, `test_update_topology_canvas_allowed_for_reservation_owner`, `test_a_load_derived_only_save_skips_the_lock_under_another_users_reservation`); `services/cabling/tests/test_route_handlers_direct.py` (`test_reservation_guard_filters_blocking_status`); `tests/integration/test_topology_delete_guard.py` (`test_owner_no_op_save_under_another_users_reservation_is_not_locked`)
- **TOPO-EDIT-5.** Admins skip the lock, and a name-only or description-only update never
  consults it. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`update_topology`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_update_topology_canvas_admin_bypasses_reservation_lock`, `test_update_topology_name_only_skips_reservation_lock`)
- **TOPO-EDIT-6.** The lock fails open: a transport error, a status of 400 or above, or
  a body from reservations that is not a list of objects (TOPO-CALL-1) means no blocking
  reservation; a row naming another topology, or with no usable status or topology id, is
  ignored and does not hide the others. By decision (the docstring of `find_blocking_reservations`; [ROLES.md](../ROLES.md),
  Delete a topology). \
  Enforced in: `services/cabling/app/services/reservation_guard.py` (`find_blocking_reservations`) \
  Pinned by: `services/cabling/tests/test_route_handlers_direct.py` (`test_reservation_guard_unreachable_fails_open`, `test_reservation_guard_bad_response_returns_empty`); `services/cabling/tests/test_failure_wording.py` (`test_a_fault_that_is_not_the_calls_own_logs_its_traceback`); `services/cabling/tests/test_peer_answers_that_cannot_be_used.py` (`test_a_reservation_list_that_cannot_be_used_blocks_nothing`, `test_a_row_without_a_usable_status_or_topology_does_not_hide_another`, `test_a_canvas_save_on_such_a_reservation_list_goes_through`, `test_a_usable_reservation_list_still_blocks_a_canvas_save`); `services/cabling/tests/test_topology_delete_guard.py` (`test_edit_lock_lookup_still_fails_open_on_the_same_answers`, `test_edit_lock_lookup_still_skips_other_topology_rows`)

- **TOPO-EDIT-7.** Every topology answer carries `revision`, the count of writes to the
  topology (0 at create). An update naming `expected_revision` is written only while the
  stored topology still holds that revision; otherwise it is refused with 409
  `{"error": "topology_changed", "message": "The topology was changed after this canvas
  was read; read it again, or save again naming the current revision to replace it",
  "current_revision": <the stored revision>}` and nothing is written: no canvas, no name,
  no version, no `modified_by`. An update that sends `canvas_data` and names no revision
  is written only while the topology has no stored canvas (null, as `POST /topologies`
  leaves it; a stored `{"nodes": [], "edges": []}` is a canvas); otherwise it is refused
  with 428 `{"error": "revision_required", "message": "This topology already has a
  canvas; send expected_revision, the revision the canvas was read at, to replace it"}`
  and nothing is written. A rename or description sent with no canvas and no revision
  has no precondition. `expected_revision` is a whole number from 0 to 2147483647 (422
  otherwise; an explicit null is the field left out). The precondition is checked after
  the 404, the 403, and the stored canvas's shape check (TOPO-SHAPE-6), and before the
  edit lock asks reservations (TOPO-EDIT-4); the same condition is judged again by the
  write itself, one `UPDATE ... SET revision = revision + 1 WHERE id = :id AND revision =
  :expected` (or `AND` no stored canvas), so a writer that commits between the check and
  the write still refuses the update, and a row deleted in between answers 404. Of two
  updates naming one revision, exactly one is written: on Postgres the second UPDATE
  waits on the first one's row lock and then matches no row. A version-number collision
  (TOPO-TVER-4) rolls the UPDATE back and runs it again before it renumbers. This route
  answers three 409s, told apart by `detail`: the precondition's is an object carrying
  `"error": "topology_changed"`; the edit lock's (TOPO-EDIT-4) is an object carrying
  `message` and `reservations` and no `error`; the unreadable stored canvas's
  (TOPO-SHAPE-6, a PUT that carries no canvas) is a string, with `current_revision`
  beside it. No refusal carries canvas content. By decision (issue
  #1813, owner's option 3 of 2026-12-08). \
  Enforced in: `services/cabling/app/routes/topologies.py` (`update_topology`, `_topology_changed`, `_revision_required`, `TOPOLOGY_CHANGED_MESSAGE`, `REVISION_REQUIRED_MESSAGE`); `services/cabling/app/services/version_service.py` (`commit_topology_save`, `TopologySaveRefused`, `no_stored_canvas`); `services/cabling/app/schemas/topology.py` (`TopologyUpdate`, `TopologyResponse`); `services/cabling/app/models/topology.py` (`Topology`) \
  Pinned by: `services/cabling/tests/test_topology_save_precondition.py` (`test_a_save_naming_the_stored_revision_is_written_once_and_moves_it`, `test_a_revision_ahead_of_the_stored_one_is_409_too`, `test_a_no_op_save_naming_the_stored_revision_appends_no_version_and_moves_it`, `test_a_canvas_naming_no_revision_is_the_first_write_onto_a_new_topology`, `test_a_canvas_naming_no_revision_over_a_stored_canvas_is_428`, `test_a_rename_naming_no_revision_is_written_and_one_naming_a_stale_revision_is_409`, `test_an_expected_revision_outside_a_whole_number_from_0_is_422`, `test_the_404_and_the_403_come_before_the_precondition`, `test_a_write_committed_after_the_check_still_refuses_the_save`, `test_a_canvas_stored_after_the_check_refuses_a_first_write_naming_no_revision`, `test_a_topology_deleted_after_the_check_is_404`, `test_the_precondition_409_and_the_edit_lock_409_are_told_apart`); `services/cabling/tests/test_topology_versions.py` (`test_update_topology_retries_on_version_number_conflict`); `services/cabling/tests/test_topology_save_precondition_live_pg.py` (`test_of_two_saves_naming_one_precondition_the_second_waits_then_is_refused`, `test_a_rename_naming_no_revision_waits_then_is_written_after_the_save`); `tests/integration/test_topology_save_precondition.py` (`test_two_saves_from_one_stale_read_store_the_first_and_refuse_the_second`, `test_two_saves_sent_at_once_from_one_read_take_exactly_one`, `test_a_canvas_naming_no_revision_over_a_stored_canvas_is_428`)
- **TOPO-EDIT-8.** Every write of a topology row moves its revision by one: a save
  (TOPO-EDIT-7), a rename, a version restore that changes the row, and an import that
  updates it (TOPO-BULK-14), through the column's `onupdate` for the ORM writers. A
  restore that leaves every column as it was (the version's canvas and name already
  stored, by the user who last wrote it) appends its version (TOPO-TVER-3) and leaves
  the revision. So a save built from a canvas read before any of them is refused. The
  writers and their preconditions, by decision (issue #1813): the editor's Save names
  the revision its canvas was read at (TOPO-UI-37); the AI commit names none, since it
  writes the first canvas of the topology it just created, which TOPO-EDIT-7 accepts
  only while no canvas is stored; the seed tools name the revision their read or create
  answered; version restore (TOPO-VER-4) and import (TOPO-BULK-14) take no precondition,
  since they write a stored version or a file's canvas rather than a canvas the
  caller read, and both move the revision; the integration facade (`/api/v1`) writes no
  topology. \
  Enforced in: `services/cabling/app/models/topology.py` (`Topology`, `revision`); `services/cabling/app/services/version_service.py` (`commit_topology_save`); `services/ai-orchestrator/app/services/committer.py` (`_update_topology_canvas`); `seedtools/topologies.py` (`get_or_create_topology`); `seedtools/frr_demo.py` (`expected_revision`) \
  Pinned by: `services/cabling/tests/test_topology_save_precondition.py` (`test_every_read_answers_the_revision_and_every_write_adds_one`, `test_a_save_built_before_another_write_is_409_and_writes_nothing`, `test_a_restore_that_changes_nothing_on_the_row_leaves_the_revision`); `tests/integration/test_topology_save_precondition.py` (`test_a_restore_from_another_tab_refuses_a_save_built_before_it`); `tests/unit/test_seed_failures.py` (`test_a_topology_without_a_canvas_gets_one_and_one_with_a_canvas_is_kept`); `tests/unit/test_seed_frr_driver.py` (`test_seed_frr_topology_builds_two_node_chain`)

**Out of scope.** A live reservation's own wiring is edited through its fork (section
8.12), not the parent topology; the fork pins the parent version at activation.

### 8.6 Cloning and deleting a topology

**What it does.** Anyone can copy any topology under a new name and own the copy. The
creator or an admin can delete a topology, but not while a reservation that has not
finished still references it.

**Surfaces.** User interface `frontend/src/pages/TopologyPage.tsx` (Clone, Delete, bulk
Delete); routes `POST /topologies/{id}/clone` and `DELETE /topologies/{id}`.

**Rules.**

- **TOPO-CLONE-1.** Any signed-in user may clone any topology; the clone takes the new
  name (1 to 100), belongs to the caller, carries an independent deep copy of the
  stripped canvas, and gets version 1 (TOPO-TVER-2). \
  Enforced in: `services/cabling/app/routes/topologies.py` (`clone_topology`); `services/cabling/app/schemas/topology.py` (`TopologyClone`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_clone_topology_happy_path`, `test_clone_topology_independent_canvas`, `test_clone_topology_null_canvas`, `test_clone_topology_not_found`, `test_clone_topology_missing_name`)
- **TOPO-DEL-1.** Only the creator or an admin may delete; an unknown id is 404 and a
  non-owner is 403, both answered before reservations is asked. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`delete_topology`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_delete_topology`, `test_delete_topology_by_admin`, `test_delete_topology_forbidden_for_other_user`); `services/cabling/tests/test_topology_delete_guard.py` (`test_unknown_topology_is_404_without_asking_reservations`, `test_non_owner_is_403_without_asking_reservations`)
- **TOPO-DEL-2.** While any `PENDING`, `PENDING_PROVISION`, or `ACTIVE` reservation
  references the topology, delete is refused with 409
  `{"error": "topology_in_use", "reservation_ids": [...]}`, ids sorted and distinct;
  `COMPLETED`, `CANCELLED`, and `FAILED` reservations do not block. There is no force
  flag. \
  Enforced in: `services/cabling/app/services/reservation_guard.py` (`assert_topology_deletable`, `find_blocking_reservations_strict`) \
  Pinned by: `services/cabling/tests/test_topology_delete_guard.py` (`test_live_reservation_blocks_delete_with_its_id`, `test_terminal_reservation_does_not_block`, `test_no_reservation_deletes`, `test_mixed_rows_report_only_live_ids_sorted_and_deduped`, `test_http_409_body_shape`)
- **TOPO-DEL-3.** The delete guard fails closed: a transport error, a non-200, a body that
  is not a list of objects with string `id` and `status`, an unknown status, or a row
  naming another topology answers 503 `Could not verify topology is not in use` and
  nothing is deleted. \
  Enforced in: `services/cabling/app/services/reservation_guard.py` (`find_blocking_reservations_strict`, `_KNOWN_STATUSES`, `TOPOLOGY_DELETE_UNVERIFIABLE_DETAIL`) \
  Pinned by: `services/cabling/tests/test_topology_delete_guard.py` (`test_unverifiable_answer_is_503_and_nothing_deleted`)

**Out of scope.** Deleting a topology does not touch any fork: a fork keeps its own copy
of the canvas and its pin to a version id.

### 8.7 Topology versions, diff, and restore

**What it does.** Every saved drawing change becomes a numbered version. Anyone can list
versions, open one, and compare two; the creator or an admin can roll the topology back
to an older version, which itself becomes a new version.

**Surfaces.** User interface `frontend/src/components/topology-editor/HistoryPanel.tsx`
and `frontend/src/components/topology-editor/VersionDiffDialog.tsx`; the four
`/topologies/{id}/versions` routes in section 5. Version numbering is TOPO-TVER-1 to
TOPO-TVER-5 (section 4).

**Rules.**

- **TOPO-VER-1.** Any signed-in user lists a topology's versions, newest number first,
  without canvases; an unknown topology is 404. \
  Enforced in: `services/cabling/app/routes/versions.py` (`list_versions`) \
  Pinned by: `services/cabling/tests/test_topology_versions.py` (`test_list_omits_canvas_data_detail_includes_it`, `test_versions_list_pagination`, `test_version_on_missing_topology`)
- **TOPO-VER-2.** A version is read only through its own topology; a version of another
  topology is 404 `Version not found`. \
  Enforced in: `services/cabling/app/routes/versions.py` (`_load_version`, `get_version`) \
  Pinned by: `services/cabling/tests/test_topology_versions.py` (`test_version_detail_wrong_topology`); `services/cabling/tests/test_route_handlers_direct.py` (`test_versions_get_handler_and_wrong_topology`)
- **TOPO-VER-3.** Diff compares the nodes and the edges of versions `a` and `b` by `id`:
  `added`, `removed`, and `modified` (with `before` and `after`) for each; an entry that
  is not an object or has no `id` is ignored. \
  Enforced in: `services/cabling/app/services/version_diff.py` (`diff_canvas`, `diff_collection`, `_index_by_id`); `services/cabling/app/routes/versions.py` (`diff_versions`) \
  Pinned by: `services/cabling/tests/test_topology_versions.py` (`test_diff_detects_add_remove_modify`, `test_diff_identical_versions_empty`); `services/cabling/tests/test_route_handlers_direct.py` (`test_version_diff_index_skips_non_dict_and_missing_id`, `test_version_diff_reports_modified_edge`)
- **TOPO-VER-4.** Restore is creator or admin (403 `Not authorized to modify this
  topology` otherwise); it copies the version's stripped canvas onto the topology, also
  its name when `restore_name` is true, and sets `modified_by`. \
  Enforced in: `services/cabling/app/routes/versions.py` (`restore_version`, `_require_mutator`) \
  Pinned by: `services/cabling/tests/test_topology_versions.py` (`test_restore_applies_snapshot_and_creates_new_version`, `test_non_creator_can_read_but_not_restore`, `test_admin_can_restore`, `test_restore_with_description_and_restore_name`)
- **TOPO-VER-5.** Restore is refused with 409 `{message, reservations}` while any
  `PENDING`, `PENDING_PROVISION`, or `ACTIVE` reservation references the topology,
  including the caller's own and for admins; the lookup fails open. The entry of a
  reservation the caller may see is `{id, status, end_time, purpose, owner_name}`, the
  purpose one line of at most 120 characters or null (issue #2153): every one for an
  admin, and for the topology's creator their own and those all of whose devices are
  visible to them (`may_see_reservation`, the calendar's rule). A holder the caller may
  not see is described by its status only: its entry is `{status}`. The names are read
  after the refusal is decided (`POST /internal/names`, `reservations.md`
  RES-INTERNAL-9). When they, or the caller's visibility, cannot be read, every other
  user's entry is `{status}` for the creator; when the names cannot be read an admin's
  entries keep `id`, `status`, and `end_time`; and the caller's own always carries their
  name. The Restore dialog lists each by its purpose and owner, either one alone when the
  other is blank, with its status; for an admin the first 8 characters of its id follow
  the name, and stand alone when the server sent none; for anyone else one without a name
  reads `another user's reservation`. By decision
  ([USER_GUIDE.md](../USER_GUIDE.md) and [TOPOLOGY_EDITOR.md](../TOPOLOGY_EDITOR.md):
  restore is blocked while a reservation still references the topology). \
  Enforced in: `services/cabling/app/routes/versions.py` (`restore_version`); `services/cabling/app/services/reservation_guard.py` (`find_blocking_reservations`, `blocking_reservations_for_caller`); `services/common/herd_common/reservation_names.py` (`name_blocking_reservations`); `frontend/src/components/topology-editor/RestoreConfirmDialog.tsx` (`RestoreConfirmDialog`); `frontend/src/lib/connectionSharing.ts` (`refusedByReservationLabel`) \
  Pinned by: `services/cabling/tests/test_topology_versions.py` (`test_restore_blocked_by_active_reservation`, `test_an_admins_restore_refusal_names_every_blocking_reservation`, `test_a_creators_restore_refusal_names_theirs_and_what_the_calendar_shows_them`, `test_a_creator_who_sees_every_device_reads_all_and_one_who_sees_none_their_own`, `test_an_admin_keeps_every_key_when_no_name_can_be_read`, `test_a_creator_is_told_no_other_users_name_when_a_read_fails`); `frontend/src/test/components/RestoreConfirmDialog.test.tsx` (`says another user's reservation to a regular user the server hid one from`, `says it of an entry that holds only a status, whoever reads`, `gives an admin the short id after the name, and alone without one`, `tells an admin two bookings of one purpose, owner, and status apart, and nobody else by an id`); `frontend/src/test/pages/TopologyEditorPage.ErrorText.test.tsx` (`lists the blocking reservations by the name the server sent, one with only a status included`); `tests/e2e/test_topology_version_restore_playwright.py` (`test_a_blocked_restore_names_the_reservation_by_its_purpose_and_owner`); `tests/integration/test_restore_refusals_name_reservations.py` (`test_a_refusal_names_only_the_bookings_the_reader_may_see`); `services/cabling/tests/test_route_handlers_direct.py` (`test_versions_restore_blocked_by_active_reservation`)
- **TOPO-VER-6.** The editor's History panel lists every version of the topology, newest
  first, read across all pages of the list route (500 a page), so the oldest version of
  a long history can be viewed, compared, and restored; a failed read of any page, before
  any list has arrived, shows `Could not load versions.` with the reason and Retry and no rows, never the newest
  page alone. A failed refresh while the rows are shown (a refetch on window focus, after
  a save, or after a restore) keeps those rows and shows `Could not refresh versions.`
  with the reason and Retry above them, never the load error beside them. A
  version saved between two page reads, which repeats the boundary version on the next
  page, still lists each version once. By decision (issue #1591, owner option 1 of
  2026-11-28: walk every page rather than add a Load older control). \
  Enforced in: `frontend/src/components/topology-editor/HistoryPanel.tsx` (`HistoryPanel`); `frontend/src/api/topologies.ts` (`useAllTopologyVersions`); `frontend/src/api/paging.ts` (`uniqueById`); `frontend/src/components/ui/LoadError.tsx` (`LoadErrorNotice`) \
  Pinned by: `frontend/src/test/components/HistoryPanel.test.tsx` (`a short history is one request and lists every version`, `201 versions, past the old 200 cap, list version 1 and version 201`, `501 versions, past one page, walk two pages and list the oldest and the newest`, `a version saved between two page reads is listed once, not twice`, `a failed second page shows the load error, never the first page alone`, `a failed refresh keeps the rows under a refresh notice, never the load error beside them`, `a restore through the editor's mutation walks the list again and shows the new version`, `View, Restore, and Compare reach the oldest version of a long history`)
- **TOPO-VER-7.** The version diff names each added, removed, and modified node as
  TOPO-UI-36 says and each line by its layer and ports (`unnamed ports` when it has
  neither), a modified one as version `b` holds it, never by its id; opening a row shows
  the stored entry as JSON, ids included (issue #2152). \
  Enforced in: `frontend/src/components/topology-editor/VersionDiffDialog.tsx` (`VersionDiffDialog`); `frontend/src/components/topology-editor/diffLabels.tsx` (`edgeLabel`, `named`); `frontend/src/lib/canvasNodes.ts` (`canvasNodeLabel`) \
  Pinned by: `frontend/src/test/components/VersionDiffDialog.test.tsx` (`names an added node, never by its id, and reveals the payload when a row is expanded (issue #2152)`, `names a line by its layer and ports, and nameless nodes in words, never by id (issue #2152)`)

**Out of scope.** Fork versions are section 8.12.

### 8.8 The device node allowlist

**What it does.** A device's record can hold credentials. Whatever a caller sends, a
device node in a stored or returned canvas keeps only the few device fields the editor
needs.

**Surfaces.** Every canvas write and read in cabling; the frontend's
`frontend/src/lib/canvasNodes.ts`; cabling migration
`services/cabling/migrations/versions/0013_scrub_device_node_field_data.py`.

**Rules.**

- **TOPO-STRIP-1.** A node is a device node when `data.device` is an object, whatever its
  `type`; its `data.device` keeps only `id`, `name`, `topology_type`, `connection_type`,
  `status`, `template_name`, `template_icon`, and `role`. Other nodes, edges, and other
  canvas keys pass through; the input is never mutated and a second pass changes nothing. \
  Enforced in: `services/cabling/app/services/canvas_nodes.py` (`strip_device_nodes`, `DEVICE_NODE_ALLOWED_KEYS`) \
  Pinned by: `services/cabling/tests/test_canvas_nodes_strip_device_nodes.py` (`test_strips_field_data_and_non_allowlisted_keys`, `test_keeps_allowlisted_keys_byte_for_byte`, `test_other_node_types_and_edges_untouched`, `test_does_not_mutate_input`, `test_idempotent`, `test_legacy_node_with_no_type_tag_still_stripped`, `test_role_only_template_device_dict_survives`)
- **TOPO-STRIP-2.** The allowlist is applied before storing at every canvas write:
  topology PUT, clone, version restore, import, template create, update, from-topology,
  and instantiate, and fork create, canvas PUT, save, and restore. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`update_topology`, `clone_topology`); `services/cabling/app/routes/versions.py` (`restore_version`); `services/cabling/app/services/bulk_service.py` (`import_topologies`); `services/cabling/app/routes/templates.py` (`create_template`, `update_template`, `create_template_from_topology`, `instantiate_template`); `services/cabling/app/services/fork_service.py` (`create_fork`); `services/cabling/app/routes/forks.py` (`update_fork_canvas_internal`, `save_fork_internal`, `restore_fork_version_internal`) \
  Pinned by: `services/cabling/tests/test_device_node_field_data_scrub_http.py` (`test_topology_put_scrubs_field_data`, `test_topology_clone_scrubs_field_data`, `test_topology_import_json_scrubs_field_data`, `test_topology_restore_version_scrubs_field_data`, `test_fork_canvas_put_scrubs_field_data`, `test_fork_save_scrubs_field_data`, `test_fork_create_scrubs_a_dirty_parent_topology_canvas`, `test_template_create_and_instantiate_scrub_field_data`)
- **TOPO-STRIP-3.** The allowlist is applied again on every canvas read (topology,
  topology version, both sides of a diff, fork, fork version, template, and JSON export)
  to the response only; a stored row that predates the fix is returned clean and is not
  rewritten. CSV export applies no strip but writes only names, ports, and layer. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`get_topology`); `services/cabling/app/routes/versions.py` (`get_version`, `diff_versions`); `services/cabling/app/routes/forks.py` (`get_fork_internal`, `get_fork_version_internal`); `services/cabling/app/routes/templates.py` (`get_template`); `services/cabling/app/services/bulk_service.py` (`topology_to_record`) \
  Pinned by: `services/cabling/tests/test_device_node_field_data_scrub_http.py` (`test_topology_get_strips_a_dirty_row_without_rewriting_it`, `test_topology_version_get_strips_a_dirty_row_without_rewriting_it`, `test_topology_version_diff_strips_dirty_rows_on_both_sides`, `test_fork_get_strips_a_dirty_row_without_rewriting_it`, `test_fork_version_get_strips_a_dirty_row_without_rewriting_it`, `test_template_get_strips_a_dirty_row_without_rewriting_it`, `test_topology_export_json_and_csv_scrub_field_data`)
- **TOPO-STRIP-4.** A topology PUT and an import update judge "the canvas changed" by
  comparing the save projection of the stripped canvas sent with that of the stored one
  (issue #1658); an equal pair is unchanged without projecting. A canvas that differs
  only in a device key outside the allowlist, or only in the fields the editor writes
  from inventory, the path check, React Flow, or its layer tool, appends no version and
  never consults the edit lock; the PUT still stores it as sent (TOPO-BULK-16 for the
  import). The projection drops the top-level `selectedEdgeLayer` and `viewport`;
  `selected`, `dragging`, `resizing`, `measured`, `width`, and `height` on every node,
  and `selected`, `animated`, `style`, and `zIndex` on every line; `pathValid` and
  `pathHopCount` from a line's `data`; and, on a node the editor's load hydrates (a device
  node whose `data.device.id` is a non-empty string, never a network element), every key
  of `data.device` but `id` (the load replaces the whole object with the inventory
  record, so a stored key it does not carry, such as the `role` an instantiated topology
  holds, is the load's too), `label` and `topologyType` from `data`, and the node's
  `type`, whatever it is (the load sets it to `deviceNode`). Everything else counts: a
  node added, removed, reordered, or moved by any amount, its id, `data.device.id`,
  `data.l3`, `isProposal`, a network element's `type` and `data.element`, any other
  node key, a line added, removed, or reordered, and its id, endpoints, handles, `type`,
  layer, port ids and names, `portsCabled`, and `isProposal`. A node the load does not
  hydrate keeps every device and data field and its `type`. A repository-root test holds
  each dropped list to the frontend code that writes it (`hydrateCanvasNodes`,
  `PERSISTABLE_DEVICE_KEYS`, `updateEdgePathStatuses`, `NODE_VIEW_FIELDS`,
  `EDGE_VIEW_FIELDS`, `persistableCanvasOf`). \
  Enforced in: `services/cabling/app/services/canvas_nodes.py` (`canvas_save_projection`, `canvas_save_changed`, `HYDRATED_DEVICE_KEPT_KEYS`, `LOAD_DERIVED_DEVICE_NODE_KEYS`, `LOAD_DERIVED_DEVICE_NODE_DATA_KEYS`, `PATH_CHECK_EDGE_DATA_KEYS`, `NODE_VIEW_KEYS`, `EDGE_VIEW_KEYS`, `EDITOR_VIEW_CANVAS_KEYS`); `services/cabling/app/routes/topologies.py` (`update_topology`); `services/cabling/app/services/bulk_service.py` (`import_topologies`) \
  Pinned by: `services/cabling/tests/test_canvas_save_projection.py` (`test_a_dropped_field_alone_leaves_the_projection_equal`, `test_every_dropped_field_together_leaves_the_projection_equal`, `test_a_kept_field_alone_makes_the_projection_differ`, `test_a_kept_field_with_every_dropped_field_still_differs`, `test_each_dropped_field_with_a_real_change_still_differs`, `test_key_order_does_not_count`, `test_drops_exactly_the_listed_fields_and_keeps_the_rest`, `test_a_hydrated_device_is_compared_by_its_id_alone`, `test_an_instantiated_node_and_the_save_after_its_load_compare_equal`, `test_canvas_save_changed_compares_projections_and_short_circuits_equal_canvases`, `test_a_node_the_load_does_not_hydrate_keeps_every_field`, `test_a_device_node_with_no_type_is_hydrated_and_compares_equal_to_a_typed_one`, `test_a_canvas_of_any_shape_projects_without_raising_and_is_kept`, `test_does_not_mutate_input`, `test_idempotent`); `tests/unit/test_canvas_save_projection_parity.py` (`test_a_hydrated_device_is_compared_by_its_id_alone`, `test_node_type_and_data_keys_dropped_are_what_hydration_writes`, `test_edge_data_keys_dropped_are_what_the_path_check_writes`, `test_view_keys_dropped_are_the_view_fields_a_save_strips`, `test_top_level_keys_a_save_sends_beside_nodes_and_edges_are_dropped`); `frontend/src/test/api/inventory.test.tsx` (`hydration writes type on the node and device, label, and topologyType on its data, and nothing else (issue #1658)`); `frontend/src/test/stores/topologyStore.test.ts` (`updateEdgePathStatuses writes pathValid and pathHopCount on the line's data and nothing else (issue #1658)`); `services/cabling/tests/test_topology_versions.py` (`test_a_save_differing_only_in_load_derived_fields_appends_no_version`, `test_a_load_derived_only_save_still_records_its_caller_as_modified_by`); `services/cabling/tests/test_topologies.py` (`test_a_save_of_an_instantiated_topology_skips_version_and_lock`)
- **TOPO-STRIP-5.** Migration 0013 scrubs every stored canvas in the five canvas tables
  with a frozen copy of the allowlist, which a test holds equal to the live set. \
  Enforced in: `services/cabling/migrations/versions/0013_scrub_device_node_field_data.py` (`upgrade`) \
  Pinned by: `services/cabling/tests/test_scrub_device_node_field_data_migration.py` (`test_frozen_allowlist_matches_live_module`, `test_frozen_strip_function_matches_live_behavior_on_fixtures`, `test_scrub_fixture_rows_idempotent`)
- **TOPO-STRIP-6.** The editor sends only `id`, `name`, `topology_type`,
  `connection_type`, `status`, `template_name`, and `template_icon` for a device node,
  while its in-memory store keeps the full device for display. \
  Enforced in: `frontend/src/lib/canvasNodes.ts` (`persistableDevice`, `persistableCanvasNodes`) \
  Pinned by: `frontend/src/test/lib/canvasNodes.test.ts` (`drops field_data and every other non-allowlisted key`, `keeps the allowlisted keys byte-for-byte`, `a PUT payload built from a hydrated store node contains no field_data`)

**Out of scope.** The device record itself is inventory's (`inventory.md`).

### 8.9 Validating a topology against the cabling

**What it does.** HERD checks that every line drawn between two devices has a real cable
path, that every element attachment names a port, and that any routing intent is
valid. The editor shows the answer; a reservation made from the topology is refused
when the answer is not valid (`reservations.md`, RES-TOPO-1 to RES-TOPO-6).

**Surfaces.** Routes `POST /topologies/{id}/validate` and
`POST /topologies/{id}/validate/internal`; the edge pass alone also runs on fork canvas
PUT and restore (TOPO-FORK-11, TOPO-FORK-12), and over a fork's wired lines on
`POST /internal/forks/{reservation_id}/validate` (TOPO-FORK-26).

**Rules.**

- **TOPO-VAL-1.** An edge's endpoints are canvas node ids; a node names a device through
  `data.device.id`, and an id that does not parse as a UUID names no device. \
  Enforced in: `services/cabling/app/services/canvas_nodes.py` (`node_to_device_map`) \
  Pinned by: `services/cabling/tests/test_route_handlers_direct.py` (`test_validate_skips_malformed_device_uuid`, `test_fork_node_to_device_map_skips_malformed_nodes`)
- **TOPO-VAL-2.** An edge with `data.isProposal` set is not judged. \
  Enforced in: `services/cabling/app/services/topology_validation.py` (`validate_canvas_edges`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_validate_topology_skips_proposal_edges`)
- **TOPO-VAL-3.** An edge whose endpoint is neither a device node nor a network element is
  `missing_device`. \
  Enforced in: `services/cabling/app/services/topology_validation.py` (`validate_canvas_edges`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_validate_topology_missing_device_reference`)
- **TOPO-VAL-4.** An edge between two device nodes with no path in the cabling graph is
  `no_path`; one with a path is valid. \
  Enforced in: `services/cabling/app/services/topology_validation.py` (`validate_canvas_edges`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_validate_topology_reachable_edge`, `test_validate_topology_unreachable_edge`)
- **TOPO-VAL-5.** The edge pass judges a port-constrained edge by the fork save's rule
  (TOPO-FORK-17, TOPO-FORK-18): when the edge names `source_port_name` or
  `target_port_name`, the path must leave and arrive on those ports, with no fallback to
  the device pair, and an edge no such path satisfies is `no_port_path`. Both judges read
  the ports through one helper, so validation never calls valid an edge the save builds
  nothing for (issue #1007). This applies wherever the edge pass runs: both validate
  routes, reservation create, import, and the fork canvas PUT and restore. \
  Enforced in: `services/cabling/app/services/topology_validation.py` (`validate_canvas_edges`); `services/cabling/app/services/canvas_nodes.py` (`edge_port_constraints`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_validator_and_save_judge_port_constrained_edges_alike`); `services/cabling/tests/test_topologies.py` (`test_validate_topology_reports_uncabled_chosen_ports`)
- **TOPO-VAL-6.** `invalid_edges` lists problems in canvas edge order, each with
  `edge_id`, both device ids when known, the edge's `layer`, and `reason`. \
  Enforced in: `services/cabling/app/services/topology_validation.py` (`validate_canvas_edges`); `services/cabling/app/schemas/topology.py` (`InvalidEdge`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_validate_topology_multi_edge_mix_preserves_order`)
- **TOPO-VAL-7.** `device_ids` lists the canvas's device node ids, distinct and sorted;
  element and placeholder nodes never appear. \
  Enforced in: `services/cabling/app/services/topology_validation.py` (`validate_canvas_edges`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_validate_topology_device_ids_field_lists_canvas_devices`, `test_validate_topology_device_ids_empty_canvas`, `test_validate_topology_device_ids_excludes_element_nodes`)
- **TOPO-VAL-8.** `valid` is true when there is no invalid edge and no routing problem
  other than the informational `l3_duplicate_route`. \
  Enforced in: `services/cabling/app/services/topology_validation.py` (`run_full_topology_validation`); `services/cabling/app/services/l3_validation.py` (`route_causes_invalid`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_validate_topology_empty_canvas`); `services/cabling/tests/test_l3_validation.py` (`test_duplicate_route_reported_as_informational_and_does_not_invalidate`)
- **TOPO-VAL-9.** The user-facing validate is creator or admin (403 `Not authorized to
  validate this topology` otherwise), after the 404 for an unknown topology. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`validate_topology`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_validate_topology_forbidden_for_non_owner`, `test_validate_topology_admin_can_validate_any`, `test_validate_topology_not_found`)
- **TOPO-VAL-10.** For a non-admin, device nodes outside the visible set are removed from
  the canvas before validation, so their edges report `missing_device` and their routing
  intent is never judged; admins are judged on the whole canvas. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`validate_topology`); `services/cabling/app/services/canvas_nodes.py` (`redact_invisible_device_nodes`) \
  Pinned by: `services/cabling/tests/test_visibility_oracle.py` (`test_validate_non_admin_reports_hidden_node_as_missing_device`, `test_validate_admin_sees_the_real_l3_reasons`)
- **TOPO-VAL-11.** When the visibility lookup fails for a non-admin, validate answers 503
  (fail closed). \
  Enforced in: `services/cabling/app/routes/topologies.py` (`validate_topology`) \
  Pinned by: `services/cabling/tests/test_visibility_oracle.py` (`test_validate_non_admin_fails_closed_when_visibility_unavailable`)
- **TOPO-VAL-12.** The internal validate takes no user, applies no visibility filter, and
  runs both passes. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`validate_topology_internal`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_validate_topology_internal_endpoint_with_token`, `test_validate_topology_internal_endpoint_rejects_wrong_token`); `services/cabling/tests/test_route_handlers_direct.py` (`test_topology_validate_internal_not_found`)
- **TOPO-VAL-13.** The routing pass runs only when some node carries a `data.l3` key; a
  canvas with none makes no inventory call for it (the placement of TOPO-VAL-15 reads
  device types on its own terms). \
  Enforced in: `services/cabling/app/services/topology_validation.py` (`run_full_topology_validation`); `services/cabling/app/services/l3_intent.py` (`canvas_has_l3`) \
  Pinned by: `services/cabling/tests/test_l3_validation.py` (`test_no_l3_data_makes_no_inventory_call`, `test_empty_routes_list_is_no_intent_makes_no_inventory_call`)
- **TOPO-VAL-14.** On the internal validate, `l3=0` skips the routing pass and the
  placement of TOPO-VAL-15 entirely: no wiring resolution, no inventory call, and
  `invalid_routes` empty. \
  Enforced in: `services/cabling/app/routes/topologies.py` (`validate_topology_internal`); `services/cabling/app/services/topology_validation.py` (`run_full_topology_validation`) \
  Pinned by: `services/cabling/tests/test_validate_says_what_it_judged.py` (`test_l3_0_skips_the_routing_pass_and_the_placement`)
- **TOPO-VAL-15.** Every judgment through `run_full_topology_validation` (both validate
  routes, the internal one unless `l3=0`, and import) also places the canvas's edges as
  an activation with nothing held would (TOPO-PCHOICE-1, TOPO-PCHOICE-4: in canvas
  order, a new edge never taking a cable with a Layer 1 switch end that an edge between
  another device pair placed before it uses). An edge that has a cable path but is left
  with none is `layer1_path_taken`, merged into `invalid_edges` in canvas edge order in
  the same form as the edge pass's reasons. Claims of other reservations are not read,
  so validation stays blind to them (BB-PATH-1). Device types are read from inventory
  only when edges of two device pairs meet on one cable, then in one round for every
  device of the cabling graph (TOPO-PCHOICE-4); inventory unable to answer is
  503 `Could not read device types from inventory to check the wiring paths. Retry the
  request.` The edge pass alone (fork canvas PUT and restore) does not place edges. \
  Enforced in: `services/cabling/app/services/topology_validation.py` (`run_full_topology_validation`, `VALIDATION_DEVICE_TYPES_UNAVAILABLE_DETAIL`); `services/cabling/app/services/fork_save_service.py` (`ForkPathContext`, `resolve_canvas_wiring`, `unwireable_as_invalid_edges`) \
  Pinned by: `services/cabling/tests/test_path_choice.py` (`test_validation_reports_a_link_layer1_leaves_without_a_path`, `test_validation_of_layer1_paths_is_blind_to_claims_and_skipped_with_l3_0`, `test_validation_with_inventory_down_when_pairs_meet_is_503`)
- **TOPO-VAL-16.** The internal validate also answers which stored state of the topology it
  judged: `name`, `revision` (TOPO-EDIT-7), and `version_id`, the version with the highest
  number, null when the topology has none. The three and the canvas are read by one
  statement, and every writer stores the canvas, the revision, and the version, if it makes one
  (TOPO-TVER-1), in one transaction, so they are of one moment, whatever is saved before or during the judgment.
  A restore reads the row again under its lock before it writes, so a save that lands while
  it asks for the edit lock cannot leave the newest version with another canvas than the row.
  The physical cables and the device types the judgment reads are of their own moments. The
  person's validate answers none of the three. Reservations holds a booking to the revision
  and makes its fork from the version (RES-TOPO-7, RES-TOPO-9 in `reservations.md`).
  A caller may name a `version_id` to be judged in place of what the topology holds now, for
  a reservation whose fork is still to be made from it (RES-PATCH-8): the answer's `name` and
  `version_id` are then that version's, and its `revision` is null, since a version does not
  keep the count it was made at. A version the topology does not have is the 404 of a
  topology that is not stored. \
  Enforced in: `services/cabling/app/services/version_service.py` (`read_stored_topology`, `read_topology_version`); `services/cabling/app/routes/topologies.py` (`validate_topology_internal`); `services/cabling/app/routes/versions.py` (`restore_version`); `services/cabling/app/schemas/topology.py` (`StoredTopologyValidationResponse`) \
  Pinned by: `services/cabling/tests/test_validate_says_what_it_judged.py` (`test_it_names_the_state_each_kind_of_write_leaves`, `test_the_newest_version_is_the_topologys_own`, `test_canvas_and_revision_come_from_one_statement`, `test_a_save_during_the_judgment_changes_nothing_it_answers`, `test_a_save_under_a_restore_leaves_the_newest_version_the_stored_canvas`, `test_a_topology_deleted_under_a_restore_is_a_404`, `test_a_topology_that_is_not_stored_is_a_404_reservations_knows_by_its_detail`, `test_the_answer_only_adds_to_what_an_older_reservations_reads`); `services/cabling/tests/test_the_version_a_fork_is_made_from.py` (`test_the_validation_judges_the_version_named_and_answers_no_revision_for_it`, `test_a_version_the_topology_does_not_have_is_a_404_not_the_newest`); `services/cabling/tests/test_topology_save_precondition_live_pg.py` (`test_a_save_beside_a_restore_waits_and_the_newest_version_stays_the_stored_canvas`)

**Out of scope.** What reservations does with the answer is `reservations.md`
(RES-TOPO-1 to RES-TOPO-6, RES-PATCH-8). The AI commit flow's use of the user-facing
validate is `ai-features.md`.

### 8.10 Network elements

**What it does.** A user can drop a VLAN segment, subnet, external cloud, or patch trunk
onto a diagram and attach device ports to it. An attachment is a note on the drawing:
it is never wired.

**Surfaces.** User interface `frontend/src/components/topology-editor/nodes/NetworkElementNode.tsx`
and `frontend/src/components/topology-editor/ElementAttachDialog.tsx` (section 8.15);
the shared classifier in `services/cabling/app/services/canvas_nodes.py`.

**Rules.**

- **TOPO-ELEM-1.** A node of type `networkElementNode` is an element; its element id is
  `data.element.id`, or the node id when that is absent. \
  Enforced in: `services/cabling/app/services/canvas_nodes.py` (`node_to_element_map`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_node_to_element_map_reads_element_id`, `test_node_to_element_map_falls_back_to_node_id_when_element_id_absent`, `test_node_to_element_map_ignores_non_element_nodes`); `services/cabling/tests/test_topologies.py` (`test_validate_topology_element_node_missing_element_id_falls_back_to_node_id`)
- **TOPO-ELEM-2.** An edge between two elements is `element_to_element`. \
  Enforced in: `services/cabling/app/services/canvas_nodes.py` (`classify_element_edge`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_validate_topology_element_to_element`)
- **TOPO-ELEM-3.** An edge between an element and a device node whose device-side port
  name is missing or empty is `element_edge_no_port`; the device-side port is
  `source_port_name` when the device is the source and `target_port_name` when it is the
  target. \
  Enforced in: `services/cabling/app/services/canvas_nodes.py` (`classify_element_edge`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_validate_topology_element_edge_no_port`, `test_validate_topology_element_edge_empty_port`)
- **TOPO-ELEM-4.** An element edge with a device-side port is a valid attachment in
  either direction and is never pathfound; an element edge whose other end is not a
  device node is `missing_device`. \
  Enforced in: `services/cabling/app/services/canvas_nodes.py` (`classify_element_edge`); `services/cabling/app/services/topology_validation.py` (`validate_canvas_edges`) \
  Pinned by: `services/cabling/tests/test_topologies.py` (`test_validate_topology_element_attachment_valid_no_bfs`, `test_validate_topology_element_attachment_valid_element_first`, `test_validate_topology_element_edge_unknown_device_side`)
- **TOPO-ELEM-5.** An element edge never becomes a fork connection; fork save and create
  count the valid attachments they skipped in `element_attachments_skipped` and do not
  count invalid element edges. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`resolve_canvas_wiring`, `CanvasWiringResolution`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_resolve_canvas_wiring_element_edge_yields_no_specs_and_reports_count`, `test_resolve_canvas_wiring_element_edge_either_direction_skipped`, `test_resolve_canvas_wiring_element_to_element_not_counted`, `test_resolve_canvas_wiring_element_edge_no_port_not_counted`, `test_save_fork_element_attachment_reports_skip_count_and_builds_nothing`, `test_create_fork_skips_element_attachment_in_parent_canvas`)
- **TOPO-ELEM-6.** Element nodes are not devices for the fork membership check and never
  carry routing intent that is read. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`assert_endpoints_are_members`); `services/cabling/app/services/l3_intent.py` (`walk_l3_nodes`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_save_fork_element_node_ignored_by_membership_check`); `services/cabling/tests/test_l3_intent.py` (`test_element_node_l3_is_never_read`)

**Out of scope.** Provisioning anchored VLANs from an element is not built (ADR 0012
phase 2). AI-proposed elements are `ai-features.md`.

### 8.11 Layer 3 routing intent in cabling

**What it does.** A user can list routes on a Layer 3 switch in the diagram. Cabling
reads that list, checks its shape, and checks each route against the switch's latest
configuration and against the wiring the diagram actually asks for.

**Surfaces.** `services/cabling/app/services/l3_intent.py` (parsing),
`services/cabling/app/services/l3_validation.py` and
`services/common/herd_common/l3_validation.py` (validation); used by both validate
routes, by fork save (TOPO-FORK-21), and tolerantly by fork create (TOPO-FORK-6); the
editor's Routing panel (section 8.16).

**Rules.**

- **TOPO-L3-1.** `data.l3` must be an object whose only key is `routes`, a list of
  objects with only `destination`, `next_hop`, `interface`, `virtual_router`;
  `destination` and `interface` are required non-empty strings, the other two optional
  strings or null, all at most 64 characters and none holding a NUL character (each is
  written to a `varchar(64)` column of the fork's route rows), and `destination` holds
  no `%`: an IPv6 zone id names the link of one link-local address, has no meaning in
  a route's destination prefix (the route's egress is `interface`), and the canonical
  form of TOPO-L3-2 keeps it and appends `/128`, so a 64-character `fe80::1%<zone>`
  became 68 characters, which PostgreSQL refused in `fork_l3_routes.destination`
  (SQLSTATE 22001) at fork activation or save before issue #1803. Such a destination
  is malformed, `'destination' must not hold an IPv6 zone id ('%')`, in the strict
  parser, the tolerant one, and validation alike (TOPO-L3-6). Without a zone id the
  canonical form is at most 43 characters. Anything else is malformed. \
  Enforced in: `services/cabling/app/services/l3_intent.py` (`_parse_node_l3_full`, `_require_string`, `_ALLOWED_ROUTE_KEYS`, `_MAX_FIELD_LENGTH`, `ZONE_ID_REFUSAL`) \
  Pinned by: `services/cabling/tests/test_l3_intent.py` (`test_a_destination_holding_a_zone_id_is_malformed`, `test_a_zone_id_canonical_form_was_longer_than_the_column`, `test_every_destination_the_parser_passes_fits_its_column`, `test_a_zone_id_destination_is_malformed_in_every_parse_path`, `test_malformed_route_field_holding_a_nul`, `test_malformed_l3_not_an_object`, `test_malformed_l3_extra_top_level_key`, `test_malformed_routes_not_a_list`, `test_malformed_route_unexpected_key`, `test_malformed_route_missing_destination`, `test_malformed_route_empty_destination`, `test_malformed_route_destination_too_long`, `test_malformed_route_interface_wrong_type`, `test_malformed_route_next_hop_null_is_allowed`); `services/cabling/tests/test_l3_route_key_width_live_pg.py` (`test_a_zone_id_destination_never_reaches_the_route_row`)
- **TOPO-L3-2.** An empty optional field is stored as null, and a parseable destination
  is rewritten to its canonical network; an unparseable one is kept as written. \
  Enforced in: `services/cabling/app/services/l3_intent.py` (`_require_string`, `_parse_node_l3_full`) \
  Pinned by: `services/cabling/tests/test_l3_intent.py` (`test_next_hop_empty_string_normalizes_to_null`, `test_virtual_router_empty_string_normalizes_to_null`, `test_destination_canonicalized_when_parseable`, `test_destination_kept_verbatim_when_not_parseable`)
- **TOPO-L3-3.** A route's identity is a JSON packing of all four fields, shared with
  execution, so routes differing only in `virtual_router` are distinct. \
  Enforced in: `services/cabling/app/services/l3_intent.py` (`RouteSpec`); `services/common/herd_common/l3_route_identity.py` (`route_identity_key`) \
  Pinned by: `services/cabling/tests/test_l3_intent.py` (`test_route_key_packs_all_four_fields_as_json`, `test_routes_differing_only_by_virtual_router_are_distinct_not_deduped`); `services/cabling/tests/test_l3_route_key_width_live_pg.py` (`test_worst_case_virtual_router_round_trips_through_save_and_internal_get`)
- **TOPO-L3-4.** A duplicate route within one node collapses to its first occurrence and
  is reported as the informational `l3_duplicate_route` at its original index; every
  reported index is the route's original position. \
  Enforced in: `services/cabling/app/services/l3_intent.py` (`_parse_node_l3_full`); `services/cabling/app/services/l3_validation.py` (`validate_canvas_l3`) \
  Pinned by: `services/cabling/tests/test_l3_intent.py` (`test_duplicate_route_key_collapses_to_first_occurrence`, `test_source_index_is_original_position_not_post_collapse`); `services/cabling/tests/test_l3_validation.py` (`test_original_index_survives_a_collapse_for_a_later_bad_route`)
- **TOPO-L3-5.** Only device nodes are read; an empty `routes` list is no intent at all,
  and two nodes naming one device merge their routes, first occurrence winning. \
  Enforced in: `services/cabling/app/services/l3_intent.py` (`walk_l3_nodes`, `merge_candidates_by_device`) \
  Pinned by: `services/cabling/tests/test_l3_intent.py` (`test_parse_l3_intent_empty_routes_list_is_absent_not_empty_list`, `test_parse_l3_intent_merges_routes_across_two_nodes_same_device`, `test_parse_l3_intent_merge_dedupes_on_full_identity_first_wins`, `test_node_with_no_device_id_is_skipped`)
- **TOPO-L3-6.** Validation reports a malformed node as `l3_malformed` with the parser's
  message and keeps judging the other switches; the strict parser used by save raises on
  the first malformed node; the tolerant parser used by fork create drops it with a
  warning naming the node. \
  Enforced in: `services/cabling/app/services/l3_intent.py` (`parse_l3_intent`, `parse_l3_intent_tolerant`); `services/cabling/app/services/l3_validation.py` (`validate_canvas_l3`) \
  Pinned by: `services/cabling/tests/test_l3_validation.py` (`test_malformed_shape_reports_l3_malformed_and_suppresses_per_route`); `services/cabling/tests/test_l3_intent.py` (`test_parse_l3_intent_raises_on_first_malformed_node_in_canvas_order`, `test_parse_l3_intent_tolerant_drops_malformed_node_keeps_others`, `test_parse_l3_intent_tolerant_logs_warning_naming_the_node`)
- **TOPO-L3-7.** Per switch, the first that applies stops further checks for it:
  `l3_not_a_router` (inventory type is not `Layer 3 Switch`, or inventory did not return
  the device), `l3_switch_unconfigured` (no latest config version, or no usable
  interface name), `l3_switch_unattached` (no resolved hop touches the switch). \
  Enforced in: `services/cabling/app/services/l3_validation.py` (`validate_switch_l3`, `LAYER_3_SWITCH_CONNECTION_TYPE`) \
  Pinned by: `services/cabling/tests/test_l3_validation.py` (`test_not_a_router_suppresses_per_route_reasons`, `test_not_a_router_when_device_missing_from_batch_response`, `test_unconfigured_when_no_config_version_404`, `test_unconfigured_when_config_has_no_interfaces`, `test_unconfigured_when_interfaces_entries_are_not_dicts`, `test_unattached_when_no_valid_edge_touches_switch`)
- **TOPO-L3-8.** Attachment is judged on the resolved fork wiring of the canvas: port
  constraints are honored, a transit device on a multi-hop path counts as attached, and
  an element attachment does not. \
  Enforced in: `services/cabling/app/services/topology_validation.py` (`run_full_topology_validation`); `services/cabling/app/services/fork_save_service.py` (`touched_devices_from_specs`, `wired_ports_from_specs`) \
  Pinned by: `services/cabling/tests/test_l3_validation.py` (`test_transit_device_on_multi_hop_path_counts_as_attached`, `test_port_constrained_edge_with_no_cable_leaves_switch_unattached`, `test_unattached_when_only_element_attachment_touches_switch`, `test_touched_devices_is_exactly_the_wired_ports_key_set`)
- **TOPO-L3-9.** Each route of an attached switch gets the first reason that applies, in
  order: `l3_bad_destination`, `l3_bad_next_hop`, `l3_unknown_interface`,
  `l3_interface_unwired` (a physical interface whose port, its declared `port` or else
  its name, carries no resolved hop; a `logical` interface is exempt), then the three
  virtual router reasons, then `l3_next_hop_unverifiable` and
  `l3_next_hop_outside_interface` (both skipped for a route with no next hop). \
  Enforced in: `services/common/herd_common/l3_validation.py` (`validate_one_route`, `usable_interface_attachments`); `services/cabling/app/services/l3_validation.py` (`_validate_one_route`) \
  Pinned by: `services/cabling/tests/test_l3_validation.py` (`test_validate_one_route_bad_destination`, `test_validate_one_route_bad_next_hop`, `test_validate_one_route_unknown_interface`, `test_route_on_an_unwired_physical_interface_is_refused`, `test_route_on_a_logical_interface_is_exempt_from_the_wiring_check`, `test_declared_port_resolves_an_interface_named_unlike_its_port`, `test_validate_one_route_next_hop_outside_interface`, `test_validate_one_route_interface_route_skips_next_hop_checks`); `services/common/tests/test_l3_validation.py` (`test_unknown_virtual_router`, `test_interface_outside_virtual_router`, `test_interface_bound_to_virtual_router`, `test_the_unwired_check_precedes_every_vrf_reason`)
- **TOPO-L3-10.** Device types come from inventory's `POST /internal/devices/batch` in
  chunks of 500 fetched concurrently, and configs from
  `GET /devices/{id}/config-versions/latest/internal` at most 8 at once, only for
  confirmed Layer 3 switches, each with the internal token and a 4 s timeout, the whole
  pass under 12 s. \
  Enforced in: `services/cabling/app/services/l3_validation.py` (`L3InventoryContext`, `_INVENTORY_BATCH_CHUNK_SIZE`, `_CONFIG_FETCH_CONCURRENCY`, `_INVENTORY_CALL_TIMEOUT_SECONDS`, `_L3_PASS_DEADLINE_SECONDS`) \
  Pinned by: `services/cabling/tests/test_l3_validation.py` (`test_inventory_call_timeout_constant_is_pinned`, `test_l3_pass_deadline_constant_is_pinned`, `test_valid_route_reports_no_invalid_routes`)
- **TOPO-L3-11.** A transport error, a non-2xx other than the config route's 404, or the
  12 s deadline fails the whole pass closed with 503 `{"error": "l3_config_unavailable"}`. \
  Enforced in: `services/cabling/app/services/l3_validation.py` (`validate_canvas_l3`, `L3ConfigUnavailable`) \
  Pinned by: `services/cabling/tests/test_l3_validation.py` (`test_503_on_device_batch_transport_error`, `test_503_on_device_batch_5xx`, `test_503_on_config_fetch_5xx`, `test_503_on_missing_internal_token_short_circuits_to_l3_config_unavailable`, `test_l3_pass_deadline_trips_into_503`)
- **TOPO-L3-12.** Routing intent gives one switch at most 1,000 distinct routes (#1493),
  counted over every node naming it, merged and deduplicated by the TOPO-L3-3 identity
  as TOPO-L3-5 stores them, so a duplicate counts once and two nodes cannot each stay
  under the limit while their switch goes over it. A plain topology save does not
  parse routing intent, so a topology can still be stored over the limit; validating
  or reserving it, or saving its fork, refuses it. Every node of a switch over the
  limit is malformed with the message `switch <device id> has <count> distinct
  routes; a switch carries at most 1000`, in canvas node order with the shape refusals, so TOPO-L3-6
  applies to it: save answers 422 (TOPO-FORK-14), validation reports `l3_malformed`
  with no inventory call, and fork create drops the switch's intent. The limit is one
  constant shared with execution's drive-time check (WIRE-L3-20), compared through one
  function, so this check is exactly as strict as execution's. The message keeps the id
  for machine readers; the editor puts the switch's name on the canvas in its place
  (`routingSentence`, through the refusal's `node_id`) in the fork save toast and in the
  Routing panel's reason line, `Unknown device` for a node no longer on the canvas (issue
  #2152). \
  Enforced in: `services/cabling/app/services/l3_intent.py` (`walk_l3_nodes`, `_refuse_switches_over_the_route_limit`, `route_limit_message`); `services/common/herd_common/l3_route_limit.py` (`MAX_ROUTES_PER_SWITCH`, `route_limit_exceeded`); `frontend/src/lib/l3.ts` (`routingSentence`) \
  Pinned by: `frontend/src/test/lib/l3.test.ts` (`puts the switch's name where the route-limit sentence holds its id`, `leaves every other sentence as it is`); `frontend/src/test/components/RoutingPanel.test.tsx` (`names the switch in the route-limit detail, never by its id (issue #2152)`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`a route-limit refusal names the switch as the canvas does, never by its id (issue #2152)`); `services/cabling/tests/test_l3_intent.py` (`test_a_switch_at_the_route_limit_parses`, `test_a_switch_one_route_over_the_limit_is_malformed_with_the_exact_message`, `test_duplicates_do_not_count_against_the_route_limit`, `test_the_route_limit_counts_a_switch_merged_across_its_nodes`, `test_routes_two_nodes_of_one_switch_share_count_once_toward_the_limit`, `test_a_shape_malformed_node_after_an_over_limit_switch_keeps_canvas_order`, `test_the_tolerant_parser_drops_an_over_limit_switch_and_keeps_the_others`); `services/cabling/tests/test_l3_validation.py` (`test_a_switch_over_the_route_limit_reports_l3_malformed_naming_it`); `services/cabling/tests/test_fork_l3_routes.py` (`test_save_route_422_when_a_switch_is_over_the_route_limit`, `test_save_route_stores_a_switch_at_the_route_limit`)

**Out of scope.** Driving routes onto switches and drive-time re-validation are
execution's (`provisioning-and-wiring.md`). Switch configuration versions are
`device-configuration.md`.

### 8.12 The reservation fork in cabling

**What it does.** When a reservation goes live, cabling copies its topology into a
private fork, works out which cable hops that drawing needs, and claims those ports so
no other live reservation can use them. The owner then edits the fork's draft; a save
recomputes the wiring, releases what left, builds what arrived, and records a version.
Removing a device from the reservation releases its wiring. When the reservation ends,
the fork is archived as the as-built record.

**Surfaces.** The internal fork routes in section 7, called by reservations, which
decides when to create, save, prune, and archive (`reservations.md`, RES-FORK-1 to
RES-FORK-17). Fork status, versions, and the restore marker are section 4.

**Rules.**

- **TOPO-FORK-1.** Every internal route compares `X-Internal-Token` in constant time and
  refuses a wrong or unconfigured token with 403 `Invalid internal token`; a missing
  header is 422. \
  Enforced in: `services/cabling/app/routes/forks.py` (`_check_internal_token`); `services/common/herd_common/internal_auth.py` (`internal_token_matches`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_create_fork_requires_internal_token`, `test_save_fork_requires_internal_token`); `services/cabling/tests/test_fork_by_device.py` (`test_wrong_token_is_403`, `test_missing_token_is_422`)
- **TOPO-FORK-2.** Create forks from the explicit `parent_version_id` and pins it. A named
  version that is not stored is 409 `{"error": "fork_parent_version_gone", "message": "The
  topology version this reservation was booked from is gone"}` and writes nothing, whatever
  the topology holds now (RES-TOPO-9 in `reservations.md`). With none named it forks from the parent topology's latest version, pinned; otherwise from
  the topology's live canvas, unpinned; with no topology at all, from a null canvas. \
  Enforced in: `services/cabling/app/services/fork_service.py` (`_resolve_parent_canvas`) \
  Pinned by: `services/cabling/tests/test_route_handlers_direct.py` (`test_fork_resolve_explicit_version_pins_it`, `test_fork_resolve_topology_without_versions_uses_live_canvas`, `test_fork_resolve_unknown_topology_returns_none`); `services/cabling/tests/test_forks.py` (`test_create_fork_no_topology_creates_empty_fork`); `services/cabling/tests/test_the_version_a_fork_is_made_from.py` (`test_the_fork_is_made_of_the_version_named_and_pins_it`, `test_a_version_that_is_gone_makes_no_fork_of_another`)
- **TOPO-FORK-3.** Create requires `member_device_ids` (422 without it); a forked canvas
  naming a device node outside it is 409 `{"error": "fork_device_not_member",
  "device_ids": [...]}` and writes nothing. Transit devices are not checked and admins
  are not exempt. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`assert_endpoints_are_members`); `services/cabling/app/schemas/fork.py` (`ForkCreate`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_create_fork_non_member_endpoint_409_writes_nothing`, `test_create_fork_missing_member_device_ids_422`)
- **TOPO-FORK-4.** Create writes the forked canvas's resolved wiring with the same
  resolver as save (TOPO-FORK-15 to TOPO-FORK-18), in the same transaction as the fork
  row and version 1. \
  Enforced in: `services/cabling/app/services/fork_service.py` (`create_fork`, `_snapshot_connections`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_create_fork_snapshots_physical_path`, `test_create_fork_skips_unreachable_edge`, `test_create_fork_snapshot_persists_edge_key`); `services/cabling/tests/test_route_handlers_direct.py` (`test_fork_create_snapshots_multi_hop_path_and_dedupes`, `test_fork_snapshot_skips_proposal_and_unresolvable_edges`)
- **TOPO-FORK-5.** Create runs the port-claim lock and check (TOPO-CLAIM-1, TOPO-CLAIM-2)
  on that wiring before writing any row. \
  Enforced in: `services/cabling/app/services/fork_service.py` (`create_fork`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_create_fork_409_on_cross_reservation_port_claim`, `test_create_fork_archived_other_fork_does_not_block`)
- **TOPO-FORK-6.** Create never judges routing intent: it parses tolerantly, writes every
  well-formed route with `validated_config_version_id` null, and makes no inventory
  call. By decision (ADR 0014 phase 1 review fix R4, recorded in the module docstring of
  `fork_service.py`). \
  Enforced in: `services/cabling/app/services/fork_service.py` (`create_fork`); `services/cabling/app/services/l3_intent.py` (`parse_l3_intent_tolerant`) \
  Pinned by: `services/cabling/tests/test_fork_l3_routes.py` (`test_create_fork_inserts_l3_routes`, `test_create_fork_drops_malformed_node_with_warning_writes_other_routes`, `test_create_fork_makes_no_inventory_call`, `test_create_fork_leaves_validated_config_version_id_null`)
- **TOPO-FORK-7.** Create answers 201 with the fork id and its highest version number,
  also when it returned an existing fork, whose parent version may be gone by then. Creates
  of one reservation at the same moment make one fork: the second reads again once it has
  the row of the device set number (TOPO-ORDER-3), which each takes and holds to its commit,
  so it answers the first one's fork and never refuses its own reservation's ports as another
  booking's. \
  Enforced in: `services/cabling/app/routes/forks.py` (`create_fork_internal`); `services/cabling/app/services/fork_service.py` (`create_fork`) \
  Pinned by: `services/cabling/tests/test_route_handlers_direct.py` (`test_forks_route_handler_returns_version_number`); `services/cabling/tests/test_the_version_a_fork_is_made_from.py` (`test_a_create_sent_again_answers_the_fork_there_is_though_its_version_is_gone`, `test_two_creates_of_one_reservation_at_once_make_one_fork_and_refuse_neither`); `services/reservations/tests/test_booked_revision_live_pg.py` (`test_the_steps_race_for_one_reservation_beside_a_save`)
- **TOPO-FORK-8.** Fork create records the request's `created_by` on the rows it writes,
  `system` when absent. \
  Enforced in: `services/cabling/app/routes/forks.py` (`create_fork_internal`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_create_fork_threads_created_by`)
- **TOPO-FORK-9.** The fork read answers its metadata, stripped draft canvas, restore
  marker, connections in creation order, each with its line's present key (TOPO-FORK-27)
  and `wires_keyed_by_line` always true, which says so (execution applies no answer without
  it, WIRE-ORDER-6), the version the draft was made from (`draft_from_version`, TOPO-ORDER-4),
  versions newest first, and routes sorted by device then route identity; no fork is 404 `Fork not found`. Any fork status is
  readable. \
  Enforced in: `services/cabling/app/routes/forks.py` (`get_fork_internal`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_get_fork_returns_metadata_canvas_connections_versions`, `test_get_fork_404_when_absent`); `services/cabling/tests/test_fork_l3_routes.py` (`test_internal_get_carries_l3_routes`); `services/cabling/tests/test_fork_versions.py` (`test_get_fork_detail_exposes_draft_restored_from_id`); `services/cabling/tests/test_fork_lines.py` (`test_the_fork_read_says_its_wires_are_keyed_by_line`)
- **TOPO-FORK-10.** A fork version read answers that version's own canvas; an unknown
  fork, an unknown version, and another fork's version are each 404. \
  Enforced in: `services/cabling/app/routes/forks.py` (`get_fork_version_internal`, `_load_fork_version`) \
  Pinned by: `services/cabling/tests/test_fork_versions.py` (`test_get_fork_version_returns_canvas_data`, `test_get_fork_version_404_when_fork_absent`, `test_get_fork_version_404_when_version_id_unknown`, `test_get_fork_version_404_for_a_foreign_forks_version`)
- **TOPO-FORK-11.** Canvas PUT stores the stripped canvas as the draft, and no wiring, no
  routes, and no version. It answers the edge pass's verdict without gating on
  it and never runs the routing pass or calls inventory. \
  Enforced in: `services/cabling/app/routes/forks.py` (`update_fork_canvas_internal`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_update_fork_canvas_stores_draft_without_reconcile_or_version`, `test_update_fork_canvas_reports_invalid_without_gating`, `test_update_fork_canvas_404_when_absent`)
- **TOPO-FORK-12.** Restore copies the version's stripped canvas onto the draft
  unchanged, its instances aside (TOPO-INST-2), touches no fork connection or route, and answers the edge pass's verdict;
  the next save wires it. \
  Enforced in: `services/cabling/app/routes/forks.py` (`restore_fork_version_internal`) \
  Pinned by: `services/cabling/tests/test_fork_versions.py` (`test_restore_replaces_draft_canvas_byte_for_byte`, `test_restore_does_not_touch_fork_connections`, `test_restore_404_for_a_foreign_version`); `services/cabling/tests/test_route_handlers_direct.py` (`test_restore_fork_version_handler_sets_marker_and_reports_validation`)
- **TOPO-FORK-13.** Save requires `member_device_ids` (422 without it) and refuses a
  canvas naming a device node outside it with 409 `fork_device_not_member` before any
  inventory call, and again inside every version-race retry. \
  Enforced in: `services/cabling/app/routes/forks.py` (`save_fork_internal`); `services/cabling/app/services/fork_save_service.py` (`assert_endpoints_are_members`, `save_fork`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_save_fork_non_member_endpoint_409`, `test_save_fork_transit_device_need_not_be_member`, `test_save_fork_missing_member_device_ids_422`); `services/cabling/tests/test_fork_l3_routes.py` (`test_save_route_membership_checked_before_gate_no_inventory_call`)
- **TOPO-FORK-14.** Save refuses malformed routing intent with 422
  `{"error": "l3_intent_malformed", "node_id", "message"}` before any inventory call. \
  Enforced in: `services/cabling/app/routes/forks.py` (`save_fork_internal`) \
  Pinned by: `services/cabling/tests/test_fork_l3_routes.py` (`test_save_route_422_on_malformed_intent`, `test_save_route_422_when_a_switch_is_over_the_route_limit`)
- **TOPO-FORK-15.** The resolver turns each committed edge between two device nodes into
  the path section 8.23 chooses (TOPO-PCHOICE-1 to TOPO-PCHOICE-4) and records each cable on it as one hop with its backing
  connection id and the key of its line (TOPO-FORK-27); a hop two edges share, whichever
  way each crosses it, is recorded once, under the first edge. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`resolve_canvas_wiring`, `WireSpec`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_save_fork_resolves_multi_hop_path`, `test_save_fork_dedups_shared_hop`, `test_save_fork_delta_carries_physical_connection_id`, `test_save_persists_edge_key_on_built_wire`, `test_save_groups_hops_per_edge`, `test_save_tolerates_edge_without_id`); `services/cabling/tests/test_fork_lines.py` (`test_two_lines_drawn_opposite_ways_over_one_cable_store_it_once`)
- **TOPO-FORK-16.** Every hop is recorded at layer `L1`; the edge's drawn layer is not
  read. By decision (ADR 0009 option C; the module docstring of `fork_save_service.py`). \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`resolve_canvas_wiring`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_create_fork_snapshots_physical_path`)
- **TOPO-FORK-17.** An edge's `source_port_name` and `target_port_name`, when non-empty,
  constrain its path to those ports, so N edges between one pair with distinct ports
  resolve to N wires; without ports, N edges between one pair resolve to one wire. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`resolve_canvas_wiring`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_save_fork_two_same_pair_edges_with_ports_resolve_to_two_wires`, `test_save_fork_two_same_pair_edges_without_ports_resolve_to_one_wire`, `test_save_fork_empty_string_port_names_treated_as_absent`, `test_save_fork_distinct_source_ports_share_common_final_hop`); `tests/integration/test_fork_save_port_resolution.py` (`test_activation_fork_resolves_two_port_distinct_edges_to_two_connections`)
- **TOPO-FORK-18.** An edge with no path, or with port constraints no path satisfies,
  contributes no hop and never falls back to an unconstrained path; the save or create
  still succeeds (200 by decision: the no-fallback rule of issue #531 stands and the
  rest of the canvas is still reconciled). Validation reports such an edge before the
  save (`no_path` or `no_port_path`, TOPO-VAL-5). The save's answer lists every
  port-constrained edge it built nothing for in `constrained_edges_skipped`, in canvas
  edge order, each with `edge_id`, both device ids, and both chosen port names (null for
  an unconstrained side); an unconstrained edge with no path is not listed there
  (issue #1007). An edge that has a path but is left with none by TOPO-PCHOICE-4 is not
  one of these: validation reports it as `layer1_path_taken` (TOPO-VAL-15), a save with
  it is refused with 409 before anything is built, and an activation builds the other
  edges and logs one warning (TOPO-PCHOICE-4). \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`resolve_canvas_wiring`, `SkippedConstrainedEdge`, `save_fork`); `services/cabling/app/schemas/fork.py` (`SkippedConstrainedEdgeResponse`, `ForkSaveResponse`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_save_fork_unresolvable_port_pair_does_not_fall_back`, `test_save_fork_constrained_edges_skipped_scope`, `test_resolve_canvas_wiring_lists_skipped_constrained_edges_in_edge_order`, `test_create_fork_skips_unreachable_edge`)
- **TOPO-FORK-19.** A wire's identity is its two `(device, port)` endpoints in canonical
  order plus its layer; the edge id and connection id are not part of it. Save deletes
  the old wires missing from the new set, then inserts the new ones missing from the old
  set, and keeps the rest as they are but for the key of the line each serves, which it
  writes (TOPO-FORK-27, issue #2283). So a line that is only drawn again, with a new id
  and on the same ports, reads as unchanged; and a line whose one end moved keeps the
  cable at its other end, so such a save releases one cable and builds one. A cable an
  activation before #2283 stored twice, once each way round, goes with both its rows. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`connection_identity`, `reconcile_connection_sets`, `reconcile_by_identity`, `save_fork`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_connection_identity_normalizes_orientation`, `test_reconcile_sets_release_build_unchanged`, `test_save_fork_moves_wire`, `test_save_fork_unchanged_wire_is_not_rewritten`, `test_save_fork_removes_all_wiring`, `test_save_edge_id_only_change_reconciles_as_unchanged`); `services/cabling/tests/test_fork_lines.py` (`test_a_save_changes_no_cable_and_stores_each_lines_present_key`, `test_a_moved_far_end_groups_the_kept_cable_with_the_new_one`, `test_a_cable_stored_twice_goes_with_both_its_rows`)
- **TOPO-FORK-20.** A save is all or nothing: any refusal or error rolls back every
  deletion, insertion, and route change, and appends no version. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`save_fork`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_save_fork_rolls_back_between_release_and_build`); `services/cabling/tests/test_fork_l3_routes.py` (`test_save_route_409_on_invalid_intent_appends_no_version`)
- **TOPO-FORK-21.** Save judges routing intent only when the canvas has some and its
  route set per device differs from the stored routes; it then runs the routing pass
  before the fork row lock and refuses any blocking reason with 409
  `{"error": "l3_intent_invalid", "invalid_routes": [...]}` (the list includes
  informational entries). \
  Enforced in: `services/cabling/app/routes/forks.py` (`save_fork_internal`); `services/cabling/app/services/fork_save_service.py` (`gate_l3_intent`, `l3_intent_changed`) \
  Pinned by: `services/cabling/tests/test_fork_l3_routes.py` (`test_save_route_unchanged_l3_intent_never_calls_validation`, `test_save_route_adding_a_route_calls_validation`, `test_save_route_removing_all_routes_never_calls_validation`, `test_save_route_gate_runs_before_for_update_load`, `test_gate_l3_intent_409_exact_shape_on_invalid_routes`, `test_gate_l3_intent_ignores_duplicate_route_entries_for_refusal`)
- **TOPO-FORK-22.** Routes built by a judged save carry the config version they were
  judged against in `validated_config_version_id`. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`gate_l3_intent`, `l3_row_from_spec`) \
  Pinned by: `services/cabling/tests/test_fork_l3_routes.py` (`test_gate_l3_intent_returns_validated_config_version_ids`, `test_save_route_stamps_validated_config_version_id`)
- **TOPO-FORK-23.** Save reconciles routes by `(device_id, route identity)` the way it
  reconciles wires, and reports `l3_routes_built` and `l3_routes_released`. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`reconcile_l3_route_sets`, `save_fork`) \
  Pinned by: `services/cabling/tests/test_fork_l3_routes.py` (`test_save_fork_builds_l3_routes_and_counts`, `test_save_fork_second_save_releases_and_builds`, `test_save_fork_resaving_the_same_intent_is_unchanged`, `test_save_fork_move_across_devices_end_to_end`, `test_save_fork_duplicate_route_in_canvas_collapses_to_one_row`)
- **TOPO-FORK-24.** Save resolves the canvas once; a version-race retry recomputes only
  the set arithmetic and claims against committed rows, with no second resolve or
  inventory call, except that it starts again from path choice when the fork's wires
  it reads differ from those path choice read, or when its claim check refuses a port
  path choice did not see held (TOPO-PCHOICE-5). \
  Enforced in: `services/cabling/app/routes/forks.py` (`save_fork_internal`); `services/cabling/app/services/fork_save_service.py` (`save_fork`) \
  Pinned by: `services/cabling/tests/test_fork_l3_routes.py` (`test_save_route_resolves_canvas_wiring_exactly_once`, `test_save_fork_l3_reconcile_reapplies_on_version_race_retry`); `services/cabling/tests/test_forks.py` (`test_save_fork_retries_on_version_conflict`)
- **TOPO-FORK-25.** The user-facing fork read is redacted to the caller's device
  visibility (issue #1008). Reservations forwards the caller's bearer beside the internal
  token (`on_behalf_of`); for a non-admin, cabling resolves visibility through
  `resolve_caller_visibility` and every connection end on a hidden device comes back with
  its device id and port null, the row's `physical_connection_id` null, and `hidden`
  true, the redaction pathfind applies to a hidden transit hop (TOPO-PATH-9). An admin is
  unfiltered; an unanswerable lookup is 503 `Could not verify device visibility; the fork
  was not returned. Retry the request.`, relayed by reservations; a forwarded bearer that
  does not verify is 401. A service caller that forwards no bearer (execution,
  ai-orchestrator) gets every row as stored. \
  Enforced in: `services/cabling/app/routes/forks.py` (`get_fork_internal`, `_redact_fork_connection`, `_decode_on_behalf_of`); `services/reservations/app/routers/reservations.py` (`get_reservation_fork`); `services/reservations/app/services/reservation_service.py` (`_cabling_fork_call`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_get_fork_on_behalf_of_non_admin_redacts_hidden_transit`, `test_get_fork_on_behalf_of_admin_and_service_callers_unredacted`, `test_get_fork_on_behalf_of_visibility_unavailable_is_503`, `test_get_fork_on_behalf_of_bad_bearer_is_401`); `services/reservations/tests/test_fork_endpoints.py` (`test_get_fork_owner_forwards_200`, `test_get_fork_lazy_create_rereads_on_behalf_of_caller`, `test_get_fork_relays_cabling_visibility_503`, `test_cabling_fork_call_sends_on_behalf_of_beside_internal_token`, `test_lazy_create_posts_the_reservations_own_parent_topology_and_rereads`); `services/reservations/tests/test_fork_and_wiring_routes.py` (`test_the_owner_or_any_admin_reaches_the_upstream_for_the_reservation_named`)
- **TOPO-FORK-26.** `POST /internal/forks/{reservation_id}/validate` answers, for the
  device set in `member_device_ids` (422 without it), whether the fork's wiring still
  holds (issue #2240). It runs the edge pass (TOPO-VAL-5) over the latest saved version's
  canvas, never the draft, without the devices outside the set and the lines that end on
  them, and over only the lines the fork holds wiring for, matched by the line and never
  by its id (TOPO-FORK-27), so a line that was drawn again is judged under its new id, and
  a line a save accepted and left unwired (TOPO-FORK-18) is not judged. For a version that
  stored no link paths the wired lines are read from the fork's rows, as TOPO-FORK-27
  says. The answer is `TopologyValidationResponse`,
  `device_ids` holding the canvas's devices of the set and `invalid_routes` always empty.
  A reservation with no fork is 404 `Fork not found`, a saved canvas without the shape is
  409 (TOPO-SHAPE-6's answer), and a fork whose saved canvas is null is valid. It reads
  only, in either fork status, and calls no other service. \
  Enforced in: `services/cabling/app/routes/forks.py` (`validate_fork_internal`); `services/cabling/app/services/topology_validation.py` (`validate_fork_wiring`); `services/cabling/app/schemas/fork.py` (`ForkValidateRequest`) \
  Pinned by: `services/cabling/tests/test_fork_validate.py` (`test_a_reservation_with_no_fork_is_404`, `test_a_wired_line_that_lost_its_cable_is_named`, `test_a_device_outside_the_new_set_and_its_lines_are_left_out`, `test_a_line_the_save_left_unwired_is_not_judged`, `test_a_line_drawn_again_is_judged_under_its_new_id`, `test_a_line_moved_to_unjoined_ports_is_not_judged_for_the_line_on_its_old_ones`, `test_only_this_forks_wires_say_which_lines_are_judged`, `test_the_latest_saved_canvas_is_judged_never_the_draft`, `test_a_fork_saved_with_no_canvas_is_valid_and_names_nothing`, `test_a_saved_canvas_without_the_shape_is_409`, `test_the_answer_changes_nothing`, `test_the_device_set_is_required`); `services/cabling/tests/test_fork_lines.py` (`test_an_add_is_judged_by_the_wired_lines`, `test_a_replace_is_judged_without_the_device_that_leaves`)
- **TOPO-FORK-27.** A fork's wiring row and a line of its canvas are matched by the line,
  which is its two devices and its chosen ports, either way round (TOPO-PCHOICE-3), and
  never by the row's stored `edge_key`: the editor gives a line that is drawn again a new
  id (issue #2283). A row serves a line when its cable is on the path the latest version
  stores for that line (`fork_versions.link_paths`); a cable two lines share serves the
  first in canvas order. So of two lines from one port of a device to two ports of
  another, the first has the cable they share, and drawing it again, which puts it last on
  the canvas, gives the cable to the other. For a version that stored no paths (written before migration
  0017) the paths are read from the fork's rows by the fallback of TOPO-PCHOICE-3, which
  is where the stored ids still count; when that version holds no canvas that can be read
  either, no line is known, which is not the same as a canvas with no lines. A line's key is the id of its first edge or, when that edge
  has no id or another line of the canvas already has it, `line:` and 40 hexadecimal
  digits made from the line, so no two lines share a key. A save, an activation, and a
  prune that appends a version store on each row the key of the line it serves; the fork
  read answers it for every row whatever is stored, so the rows of a fork last saved
  before #2283 read right with no save in between. Path choice, the fork read, the device-set validation
  (TOPO-FORK-26), and the prune (TOPO-PRUNE-1) all match this way. A row whose cable
  serves no known line answers its stored key. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`ForkLines`, `load_fork_lines`, `resolve_canvas_wiring`, `save_fork`, `prune_fork_devices`); `services/cabling/app/services/canvas_lines.py` (`device_lines`, `link_identity`, `line_keys`); `services/cabling/app/routes/forks.py` (`_fork_lines`, `get_fork_internal`, `validate_fork_internal`); `services/cabling/app/services/topology_validation.py` (`validate_fork_wiring`) \
  Pinned by: `services/cabling/tests/test_fork_lines.py` (`test_the_fork_read_groups_the_wires_as_the_canvas_draws_them`, `test_a_save_changes_no_cable_and_stores_each_lines_present_key`, `test_a_device_taken_off_releases_every_cable_of_its_lines`, `test_a_commit_without_the_device_leaves_nothing_for_the_prune`, `test_the_end_keeps_the_record_grouped_as_drawn`, `test_a_moved_far_end_groups_the_kept_cable_with_the_new_one`, `test_a_line_moved_before_the_change_reads_right_and_a_prune_applies_it`, `test_a_cable_two_staying_lines_share_reads_as_a_save_stores_it`); `services/cabling/tests/test_fork_lines_live_pg.py` (`test_a_line_drawn_again_keeps_its_cables_and_goes_whole_with_its_device`, `test_a_moved_far_end_is_one_line_at_once_and_after_an_old_save`)
- **TOPO-ORDER-1.** Within one page session the newest canvas of a fork stays, whatever
  order its writes arrive in (issues #2425 and #2426). A canvas PUT, a save, and a restore
  may each carry `write_order`: `session_id`, a UUID one page load gives itself, and
  `number`, a whole number from 1 to 2,147,483,647 that is higher for a newer canvas and
  the same for the same canvas sent again (TOPO-UIFORK-19); anything else there is 422. The
  fork keeps, for each session, the highest number it has stored. A write with a lower one
  is refused with 409 `{"error": "fork_canvas_superseded", "message": "This canvas was not
  stored, because a newer one from the same editor is already stored."}`; one with the same
  or a higher number is taken. The comparison and the raise are one statement, made under the
  fork's row lock and in the write's own transaction, again on each version-race retry, which
  takes the row lock again first. So a write refused for this or any other reason changes
  nothing: no draft, restore marker, wiring, route, or version, and no mark.
  Numbers of two sessions are never compared, and a write that carries no `write_order` is
  compared with nothing and leaves no mark: between these the write stored last stays
  (ADR 0006), unless it is a save that TOPO-ORDER-4 refuses. The order grants nothing and is no part of any permission: whoever may write
  the fork may send any session id and number, and the most that does is to refuse later
  writes sent under the same session id, or to make the fork forget another session's mark.
  A fork keeps the marks of the 32 sessions that wrote last, and none once it is archived; a
  session whose mark is gone starts again at its next write. \
  Enforced in: `services/cabling/app/services/fork_write_order.py` (`take_turn`, `_raise_mark`, `forget_marks`, `MAX_MARKS_PER_FORK`, `FORK_CANVAS_SUPERSEDED_DETAIL`); `services/common/herd_common/fork_write_order.py` (`WriteOrder`, `MAX_CANVAS_NUMBER`); `services/cabling/app/models/fork.py` (`ForkCanvasMark`); `services/cabling/app/services/fork_save_service.py` (`save_fork`); `services/cabling/app/services/version_service.py` (`commit_fork_with_new_version`); `services/cabling/app/routes/forks.py` (`update_fork_canvas_internal`, `restore_fork_version_internal`, `archive_fork_internal`); `services/cabling/migrations/versions/0018_fork_canvas_marks.py` (`upgrade`) \
  Pinned by: `services/cabling/tests/test_fork_write_order.py` (`test_every_arrival_order_leaves_the_newest_canvas_of_the_session`, `test_the_same_canvas_sent_twice_is_taken_twice`, `test_between_two_sessions_the_last_one_stored_stays`, `test_a_caller_that_names_no_session_is_the_last_writer`, `test_a_restore_with_no_body_is_taken_as_before`, `test_a_save_made_before_a_restore_does_not_take_its_marker`, `test_a_save_refused_for_another_reason_leaves_no_mark`, `test_a_save_that_tries_again_is_compared_again`, `test_an_order_or_a_time_out_of_shape_is_422`, `test_the_highest_number_is_stored`, `test_a_fork_keeps_the_sessions_that_wrote_last_and_no_more`, `test_an_archived_fork_keeps_no_mark`); `services/cabling/tests/test_fork_write_order_live_pg.py` (`test_a_save_held_before_the_row_lock_does_not_replace_a_newer_draft`, `test_an_older_write_queued_behind_a_newer_one_is_refused`, `test_a_write_of_another_session_queued_behind_one_is_taken_after_it`, `test_a_save_that_tries_again_holds_the_row_before_its_mark`, `test_an_archive_queued_behind_a_write_leaves_no_mark`, `test_of_twenty_drafts_at_once_the_newest_stays`); `tests/integration/test_reservation_fork_flow.py` (`test_an_older_canvas_of_one_session_is_refused_and_changes_nothing`)
- **TOPO-ORDER-2.** A canvas PUT, a save, and a restore may each carry `apply_by`, a time of
  day with a zone (422 without one), and no such write starts its commit after it (issue
  #2425). The time is read once the write has the fork's row lock, and again when everything
  is written and only the commit is left, since a save can have waited for a port-claim lock
  in between. Past it the write is refused with 409 `{"error": "fork_write_expired",
  "message": "The server took too long, so this attempt was not stored. Try again."}` and changes
  nothing, as in TOPO-ORDER-1; a canvas that is also older than the stored one is answered
  with that rule's 409. Each refusal for expiry logs one `fork_write_expired` warning with
  the `fork_id`, `seconds_late` and the stage (`row_lock` or `before_commit`), without
  canvas content (issue #2473). A write with no `apply_by` has no limit. Reservations sends it on
  every canvas write it forwards (`reservations.md`, RES-FORK-26, which says what the two
  services' clocks must share). \
  Enforced in: `services/cabling/app/services/fork_write_order.py` (`take_turn`, `refuse_expired`, `commit_in_time`, `FORK_WRITE_EXPIRED_DETAIL`); `services/cabling/app/schemas/fork.py` (`ForkWriteLimits`); `services/cabling/app/services/version_service.py` (`_commit_with_new_version`) \
  Pinned by: `services/cabling/tests/test_fork_write_order.py` (`test_a_write_past_its_time_changes_nothing`, `test_a_write_whose_time_runs_out_while_it_works_changes_nothing`, `test_a_write_whose_time_runs_out_as_it_is_sent_to_the_database_changes_nothing`, `test_the_second_try_of_a_save_is_held_to_its_time_too`, `test_a_save_that_chooses_its_paths_again_is_judged_again`, `test_a_save_already_late_at_the_row_lock_does_not_wait_for_ports`, `test_an_older_canvas_that_is_also_late_is_answered_as_older`, `test_an_order_or_a_time_out_of_shape_is_422`); `services/cabling/tests/test_fork_write_order_live_pg.py` (`test_a_save_that_waits_for_its_ports_past_its_time_stores_nothing`)
- **TOPO-ORDER-3.** Cabling takes a fork write for a device set only when it was told no
  higher number for that reservation. The comparison is made in the transaction of the write.
  - A save, a fork create, and a prune may each carry `device_set_number`, the number of the
    reservation's device set they were made for (`reservations.md`, RES-FORK-28), and
    `PUT .../device-set` tells one alone, before the edit it belongs to commits. Cabling
    keeps the highest for each reservation, also before there is a fork, and never drops it.
    A save and a create that name a device outside their `member_device_ids` are compared
    first: `fork_device_not_member` (TOPO-FORK-3, TOPO-FORK-13) answers only a number that is
    not lower, and keeps none.
  - A lower one is refused with 409 `{"error": "fork_device_set_changed", "message": "The
    reservation's devices changed, so this was not stored.", "number": <the highest told>}`
    and changes nothing: no draft, restore marker, wiring, route, or version, and no mark of
    TOPO-ORDER-1. The same or a higher one is taken.
  - One statement compares, raises, and locks the reservation's number to the commit. So a
    higher number waits for a write under way, and a write that waited for it is refused
    once it is told. A write that fails leaves the number as it was. A save and a prune that
    try again after a version race take it again, and a save and a create take it before the
    port locks of TOPO-CLAIM-2.
  - A create that finds the fork made already and names no instance answers it whatever its
    number: it writes nothing. One that names some is compared (TOPO-INST-1). A draft and a restore carry no number: neither wires anything.
  - A write that carries none is compared with nothing, as from a reservations service from
    before this rule. A number is a whole number from 0 to 2,147,483,647; anything else is
    422, and so is a `PUT .../device-set` with none. \
  Enforced in: `services/cabling/app/services/fork_device_set.py` (`take_device_set`); `services/cabling/app/models/fork.py` (`ForkDeviceSet`); `services/cabling/app/schemas/fork.py` (`NamesDeviceSet`, `DeviceSetTold`); `services/cabling/app/services/fork_save_service.py` (`assert_endpoints_are_members_of_the_newest_set`, `save_fork`, `prune_fork_devices`); `services/cabling/app/services/fork_service.py` (`create_fork`); `services/cabling/app/routes/forks.py` (`save_fork_internal`, `tell_device_set_internal`); `services/common/herd_common/fork_device_set.py` (`FORK_DEVICE_SET_CHANGED_ERROR`, `MAX_DEVICE_SET_NUMBER`); `services/cabling/migrations/versions/0019_fork_device_sets.py` (`upgrade`) \
  Pinned by: `services/cabling/tests/test_fork_device_set.py` (`test_the_highest_number_is_kept`, `test_a_lower_number_is_refused_and_the_highest_named`, `test_the_numbers_come_in_any_order_and_the_highest_stays`, `test_a_number_belongs_to_the_transaction_that_took_it`, `test_an_edit_tells_the_number_with_or_without_a_fork`, `test_an_edits_call_needs_the_token`, `test_an_edits_call_that_names_no_number_is_refused`, `test_a_save_for_an_older_device_set_stores_nothing`, `test_a_save_for_the_newest_device_set_or_that_names_none_is_stored`, `test_a_save_that_fails_leaves_the_number_as_it_was`, `test_the_first_fork_is_judged_by_a_number_told_before_there_was_one`, `test_a_create_that_chooses_its_paths_again_takes_the_number_again`, `test_a_number_is_judged_before_the_devices_and_both_before_the_write`, `test_a_create_asked_for_again_answers_the_fork_there_is`, `test_every_body_that_is_judged_by_the_device_set_carries_its_number`, `test_a_number_no_column_holds_is_refused`); `services/cabling/tests/test_fork_device_set_live_pg.py` (`test_a_write_waits_for_a_higher_number_and_is_refused_once_it_is_told`, `test_a_write_that_waited_for_a_number_given_up_is_carried_out`, `test_a_higher_number_waits_for_a_write_under_way`, `test_a_write_that_lost_its_version_number_takes_the_number_again`, `test_a_save_and_a_create_take_the_number_before_the_ports`, `test_of_twenty_numbers_at_once_the_highest_stays`); `services/cabling/tests/test_fork_prune.py` (`test_a_prune_for_an_older_device_set_changes_nothing`, `test_a_prune_for_the_newest_device_set_is_carried_out_each_time_it_comes`, `test_a_prune_that_finds_nothing_leaves_its_number`, `test_a_prune_that_carries_no_number_is_carried_out`); `services/cabling/tests/test_migration_chain.py` (`test_head_is_0021_fork_canvas_origin`)
- **TOPO-ORDER-4.** A save releases a line only when the person could see it on the version
  their canvas was made from, or was told of a newer one and named it (issue #2387).
  - A canvas PUT, a save, and a restore may each carry `made_from`: `version`, a whole number
    from 1 to 2,147,483,647, the newest version whose wiring the person has seen; and
    `canvas_id`, a UUID the page gives each canvas it reads from the server, which may be left
    out. Anything else there is 422.
  - Cabling keeps `canvas_id` with the version a save stores. The version a canvas counts as
    made from is the higher of the one it names and the newest one of the fork saved under its
    `canvas_id`. So a Commit whose answer was lost does not refuse the person's next one.
  - A save is refused when the fork's newest version is another one than that and changed what
    is wired: it wired a line the canvas's version does not draw, or one that version drew with no
    cable and the canvas sent lacks; it no longer draws a line that one wired; or its routes are
    not the same. A line is its two devices and its chosen ports (TOPO-FORK-27), and one that got
    no cable counts as not wired. Lines and routes of a device outside `member_device_ids` count
    on neither side, so the version a prune appends
    (TOPO-FVER-4) refuses nobody. A named version the fork does not have refuses too, and one of
    the two whose canvas fails the shape check counts as one that draws nothing. Any other newer
    version is replaced with no question, and the history keeps it: it changed the drawing alone
    (a note, a position, a network element, a device with no line), or the lines it wired anew
    are ones the canvas's version drew with no cable and the canvas sent draws too.
  - The refusal is 409 `{"error": "fork_version_changed", "message": "A newer version of this
    reservation's wiring was committed after this canvas was made, so nothing was stored. Read
    the newer version, or save again naming it to replace it.", "current_version",
    "current_version_id", "released_lines": [{"device_a_id", "port_a", "device_b_id",
    "port_b"}], "released_routes": [{"device_id", "destination"}]}`. The two lists are each line
    the newest version wired and each route it holds that the canvas sent does not draw, so that
    the save would release it. A port nobody chose is null. Nothing is stored: no draft,
    marker, wiring, route, version, or mark.
  - It is judged under the fork's row lock in the save's own transaction, and again on each
    version-race retry, after the device set's number (TOPO-ORDER-3) and before everything else
    that is judged there: membership, the order and the time of the write, the instances
    (TOPO-INST-7), and the port claims. So of two saves made from one version, each wiring
    something else, exactly one is stored. What a save is refused for before the lock (an archived
    fork, a device outside the set, malformed or refused routes, a line with no path) is said
    first.
  - A save that names no version is not judged, by decision: it is stored as before the rule, and
    can release what somebody else committed since its canvas was read. The editor always names
    one (TOPO-UIFORK-20).
  - A draft and a restore are never refused for it: they wire nothing. The fork keeps what its
    draft was made from, and the fork read answers it as `draft_from_version`: the version the
    draft counts as made from; for a restored one the higher of that and the restored version;
    after a save the version it stored; for the version answered in place of an unreadable draft
    (TOPO-SHAPE-8) that version; and 1 for a new fork and for a write that named none, since no
    canvas of a fork is older than its first version. It is what the person who DREW the draft
    had seen: somebody else who opens that draft and commits it is not asked about a line its
    drawer took off (issue #2692).
  - Migration 0021 gives the draft of each `ACTIVE` fork the version it names itself
    (`draftOfVersion`), else the newest one it is an exact copy of, else 1. \
  Enforced in: `services/cabling/app/services/fork_canvas_origin.py` (`version_seen`, `refuse_unseen_wiring`, `drawn_by`, `Wiring`, `FORK_VERSION_CHANGED_MESSAGE`); `services/common/herd_common/fork_canvas_origin.py` (`CanvasOrigin`, `MAX_FORK_VERSION`, `FORK_VERSION_CHANGED_ERROR`); `services/cabling/app/services/fork_save_service.py` (`save_fork`); `services/cabling/app/services/version_service.py` (`commit_fork_with_new_version`); `services/cabling/app/routes/forks.py` (`update_fork_canvas_internal`, `restore_fork_version_internal`, `save_fork_internal`, `get_fork_internal`, `_answered_draft`); `services/cabling/app/schemas/fork.py` (`ForkWriteLimits`, `ForkDetailResponse`); `services/cabling/app/models/fork.py` (`ReservationFork`, `ForkVersion`); `services/cabling/migrations/versions/0021_fork_canvas_origin.py` (`upgrade`) \
  Pinned by: `services/cabling/tests/test_fork_canvas_origin.py` (`test_a_save_from_an_older_version_is_refused_when_the_wiring_changed`, `test_the_version_a_save_names`, `test_naming_the_newer_version_releases_exactly_what_the_refusal_listed`, `test_a_newer_version_than_the_refusal_named_is_refused_again`, `test_the_ports_of_a_released_line_are_named_and_a_free_choice_is_null`, `test_a_line_that_got_no_cable_is_not_a_change_of_the_wiring`, `test_a_line_wired_since_that_the_named_version_drew_without_a_cable_is_listed`, `test_a_route_committed_since_is_listed_too`, `test_a_route_taken_off_since_refuses_and_lists_nothing`, `test_a_route_of_a_device_given_up_refuses_no_save`, `test_a_route_that_stands_is_not_a_change`, `test_a_version_that_cannot_be_read_is_taken_for_a_change`, `test_a_version_from_before_paths_were_stored_counts_each_line_it_draws`, `test_an_origin_out_of_shape_is_422`, `test_a_lone_editor_commits_again_and_again`, `test_a_commit_whose_answer_was_lost_does_not_refuse_the_next_one`, `test_two_commits_whose_answers_were_lost_do_not_refuse_the_next_one`, `test_the_newer_version_is_said_before_a_canvas_older_than_the_stored_one`, `test_a_version_saved_from_another_canvas_is_not_the_persons_own`, `test_an_own_version_does_not_hide_a_later_one_of_somebody_else`, `test_an_own_version_older_than_the_named_one_does_not_hide_it`, `test_an_own_version_of_another_fork_is_no_reason`, `test_a_device_given_up_with_edit_resources_refuses_no_save`, `test_a_line_to_a_device_given_up_refuses_no_save_before_its_release_either`, `test_a_line_committed_before_the_device_was_given_up_still_refuses`, `test_a_new_fork_is_made_from_its_first_version`, `test_a_draft_says_what_it_was_made_from_and_is_taken_all_the_same`, `test_a_draft_that_arrives_after_its_own_commit_keeps_the_new_version`, `test_a_restored_draft_says_the_newest_version_the_person_saw`, `test_a_draft_that_cannot_be_read_is_answered_as_the_newest_version`, `test_the_newer_version_is_said_before_a_missing_instance`, `test_a_save_that_tries_again_is_judged_again`, `test_the_draft_keeps_the_number_the_second_try_got`, `test_what_the_comparison_costs`); `services/cabling/tests/test_fork_canvas_origin_live_pg.py` (`test_of_two_commits_at_once_exactly_one_is_stored`, `test_a_commit_queued_behind_another_is_judged_once_it_ended`, `test_a_version_stored_before_the_row_lock_refuses_the_save`, `test_the_release_of_a_device_beside_a_commit_refuses_nothing`, `test_an_own_first_try_stored_late_does_not_refuse_the_second`, `test_the_draft_always_says_what_it_was_made_from`, `test_the_migration_says_what_each_draft_was_made_from`); `tests/integration/test_a_commit_names_its_version.py` (`test_after_reload_nothing_of_the_first_commit_was_released`, `test_overwrite_releases_the_lines_that_were_listed_and_execution_follows`, `test_of_two_commits_sent_at_once_from_one_version_one_is_stored`, `test_a_commit_that_names_no_version_is_stored_whatever_came_before`, `test_a_lone_editor_gives_a_device_up_with_edit_resources_and_commits_on`)
- **TOPO-INST-1.** A reservation's instances, the devices its dynamic requests made (ADR 0004),
  are drawn in its fork, each exactly once, since no topology draws them (issue #2652). A
  fork create names them in `instances`, each with its name, types, and template name.
  - A new fork draws those among `member_device_ids` in its draft and in version 1, in a
    canvas of their own when there is no topology.
  - A create of a fork that exists draws those its draft lacks. What is there stays as it is:
    nodes, places, lines, and every version. It is judged by its `device_set_number`
    (TOPO-ORDER-3), and it changes no archived fork. A draft without the shape is left as it
    is, and the version the fork read answers in its place (TOPO-SHAPE-8) is answered with
    them.
  - Cabling keeps which devices are instances in `fork_instances`, so a repeated create, two at
    one moment, and a restart draw none twice.
  - A device that is not an instance is never drawn by this rule, and the parent topology is
    never written. A create that names none stores what it stored before this rule.
  - The node stores the device's name, which the as-built record shows once the device is
    deleted. \
  Enforced in: `services/cabling/app/services/fork_instances.py` (`canvas_with_instances`, `keep_instances`, `draw_in_existing_fork`); `services/cabling/app/services/fork_service.py` (`create_fork`, `_make_fork`); `services/cabling/app/models/fork.py` (`ForkInstance`); `services/cabling/app/schemas/fork.py` (`InstanceDevice`, `ForkCreate`); `services/cabling/app/routes/forks.py` (`_answered_draft`); `services/cabling/migrations/versions/0020_fork_instances.py` (`upgrade`) \
  Pinned by: `services/cabling/tests/test_fork_instances.py` (`test_a_new_fork_draws_each_instance_once_and_its_first_version_too`, `test_the_parent_topology_is_never_written`, `test_a_physical_device_nobody_drew_is_not_drawn`, `test_an_instance_the_reservation_does_not_hold_is_not_drawn`, `test_a_reservation_with_no_instance_gets_the_fork_it_always_got`, `test_an_existing_fork_gets_them_and_keeps_what_the_person_left`, `test_an_existing_fork_with_no_canvas_gets_them`, `test_an_instance_the_person_placed_stays_where_it_is`, `test_an_archived_fork_is_left_as_it_is`, `test_a_create_for_an_older_device_set_draws_nothing`, `test_a_draft_that_cannot_be_read_is_left_and_the_answer_draws_them`, `test_a_fork_with_no_canvas_that_can_be_read_still_says_so`); `services/cabling/tests/test_fork_instances_live_pg.py` (`test_two_creates_at_once_draw_each_instance_once`); `tests/integration/test_reservation_instances_in_the_fork.py` (`test_each_instance_is_drawn_once_and_no_save_loses_one`, `test_a_fork_from_before_is_completed_at_its_next_read`, `test_an_ended_reservation_still_names_its_instances`)
- **TOPO-INST-2.** Every canvas a fork stores draws every instance the reservation holds. A
  draft and a restored version that lack one are stored with it, whoever sent them, and the
  answer does not say so; a save that lacks one is refused (TOPO-INST-7). A second node of
  one instance goes and its lines go to the first. A node of an instance sent with no name
  gets the device's. This is done under the fork's row lock, so an instance drawn while a
  canvas is on its way stays drawn. A save is judged by those among its `member_device_ids`.
  No version that is stored changes. \
  Enforced in: `services/cabling/app/services/fork_instances.py` (`draw_instances`, `canvas_with_instances`); `services/cabling/app/routes/forks.py` (`update_fork_canvas_internal`, `restore_fork_version_internal`); `services/cabling/app/services/fork_save_service.py` (`save_fork`) \
  Pinned by: `services/cabling/tests/test_fork_instances.py` (`test_a_canvas_is_stored_with_every_instance`, `test_a_restored_version_without_them_is_stored_with_them`, `test_a_restored_version_of_no_canvas_is_stored_with_them`, `test_a_second_node_of_an_instance_goes_and_its_lines_go_to_the_first`, `test_a_second_node_of_any_other_device_stays`, `test_a_node_sent_without_a_name_gets_the_devices`); `services/cabling/tests/test_fork_instances_live_pg.py` (`test_a_canvas_without_them_never_undoes_the_drawing`)
- **TOPO-INST-3.** An instance the reservation gave up (Edit Resources, RES-FORK-16) leaves the
  draft with the prune, and no draft or restore brings it back: a canvas that still draws it is
  stored without it and its lines. A save that names it is refused like any device outside the
  set (TOPO-FORK-13). \
  Enforced in: `services/cabling/app/services/fork_instances.py` (`release_instances`, `canvas_with_instances`); `services/cabling/app/services/fork_save_service.py` (`prune_fork_devices`) \
  Pinned by: `services/cabling/tests/test_fork_instances.py` (`test_an_instance_given_up_goes_and_no_older_canvas_brings_it_back`, `test_an_instance_that_was_given_up_goes_with_its_lines`, `test_a_save_for_the_set_without_it_does_not_draw_it_before_the_prune`, `test_an_instance_that_joins_again_is_drawn_again`); `services/cabling/tests/test_fork_instances_live_pg.py` (`test_a_canvas_that_still_has_it_never_undoes_the_prune`); `tests/integration/test_reservation_instances_in_the_fork.py` (`test_an_instance_given_up_with_edit_resources_goes_and_stays_gone`)
- **TOPO-INST-7.** A save whose canvas lacks an instance the reservation holds, of those among
  its `member_device_ids`, answers 409 `This canvas does not show every dynamic instance of the
  reservation, so nothing was saved. Reload the page, then commit again.` and stores nothing. An
  editor sends its device change only after its save was stored, so the page of a release from
  before instances were drawn can destroy none with a Commit. The editor of today meets it on a
  page that could not read its canvas back after a restore, or that was opened before an
  instance was drawn, and only when no newer version refuses the save first (TOPO-ORDER-4): its draft is stored with them, so a reload shows them. As with any
  reload, an edit whose draft was not sent yet (TOPO-UIFORK-4) is lost. \
  Enforced in: `services/cabling/app/services/fork_instances.py` (`require_instances_drawn`); `services/cabling/app/services/fork_save_service.py` (`save_fork`) \
  Pinned by: `services/cabling/tests/test_fork_instances.py` (`test_a_canvas_is_stored_with_every_instance`, `test_a_save_that_draws_an_instance_twice_is_stored_with_it_once`, `test_a_save_for_the_set_without_it_does_not_draw_it_before_the_prune`); `services/cabling/tests/test_fork_instances_live_pg.py` (`test_a_canvas_without_them_never_undoes_the_drawing`); `tests/integration/test_reservation_instances_in_the_fork.py` (`test_each_instance_is_drawn_once_and_no_save_loses_one`); `tests/integration/test_dynamic_resources.py` (`test_an_instance_a_commits_canvas_lacks_stays_booked_and_drawn`)
- **TOPO-INST-5.** The nodes cabling adds stand right of everything drawn, its top as theirs,
  in rows of five in the order of their names. A column is as wide as the longest of the names
  needs, by an estimate of the font, so none lies on another or on the drawing, for all fifty a
  booking can make. Nothing that is there moves. A node more than 1,000,000,000 out takes no
  part in it. \
  Enforced in: `services/cabling/app/services/fork_instances.py` (`_nodes_beside`, `_corner_beside`, `_width_for`) \
  Pinned by: `services/cabling/tests/test_fork_instances.py` (`test_no_instance_lies_on_another_or_on_the_drawing`, `test_the_instances_stand_in_rows_of_five_in_the_order_of_their_names`, `test_a_node_too_far_out_to_be_seen_takes_no_instance_with_it`, `test_a_place_the_editor_cannot_read_is_the_origin`, `test_a_node_id_that_is_taken_is_not_used_again`)
- **TOPO-CLAIM-1.** A wire to build whose `(device, port)` endpoint is already in a wire
  of another `ACTIVE` fork refuses the save or create with 409
  `{message, conflicts: [{reservation_id, device_id, port}]}`, conflicts sorted;
  `ARCHIVED` forks and the fork's own rows never block. An endpoint that is an end of a
  `shared` connection is never claimed and never checked (BB-SHARE-1); the sharing is
  read after the lock of TOPO-CLAIM-2. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`assert_no_port_claims`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_save_fork_409_on_cross_reservation_port_claim`, `test_save_fork_archived_other_fork_does_not_block`); `services/cabling/tests/test_link_sharing.py` (`test_two_forks_wire_one_trunk_only_when_shared`)
- **TOPO-CLAIM-2.** Immediately before that check, a writer takes one transaction-scoped
  Postgres advisory lock per claimed endpoint, keyed `forkport:<device_id>:<port>`,
  distinct and sorted, so two concurrent writers on different forks serialize. On
  SQLite the lock is a no-op. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`lock_port_claims`); `services/common/herd_common/advisory_lock.py` (`xact_lock`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_lock_port_claims_locks_sorted_deduped_canonical_keys`, `test_lock_port_claims_noop_on_empty_to_build`); `services/cabling/tests/test_fork_port_claim_race_live_pg.py` (`test_concurrent_saves_on_two_forks_cannot_both_claim_the_same_port`)
- **TOPO-CLAIM-3.** Only wires being built are claim-checked, so a prune, which builds
  nothing, can never be refused by a claim. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`assert_no_port_claims`, `prune_fork_devices`) \
  Pinned by: `services/cabling/tests/test_fork_prune.py` (`test_prune_never_409s_on_foreign_port_claims`)
- **TOPO-CLAIM-4.** A version-race retry re-runs the claim query against the committed
  rows. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`save_fork`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_save_fork_port_claim_query_reruns_on_retry`)
- **TOPO-PRUNE-1.** Prune judges a wire by the lines of the last saved version that run
  over it (TOPO-FORK-27), never by its stored edge id. A wire on the path of a line that
  does not end on a removed device stays, also when it touches one, which then sits
  mid-path. Any other wire releases when it is on the path of a line that ends on a
  removed device (every hop of the line, far ones too) or when it touches a removed
  device. So a line that was drawn again, or has no id, or whose rows carry an old id
  releases whole. The wires that stay take their line's key. When no line is known (the version stored no
  link paths and holds no canvas that can be read) a wire releases when it touches a removed
  device, and so does every wire that shares its stored edge id. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`_rows_released_by_prune`, `ForkLines`, `prune_canvas_for_devices`) \
  Pinned by: `services/cabling/tests/test_fork_prune.py` (`test_prune_releases_removed_device_rows_and_bumps_version`, `test_prune_keeps_through_hop_serving_remaining_edge`, `test_prune_releases_far_hops_of_pruned_edges`, `test_prune_releases_stale_and_null_edge_key_rows`); `services/cabling/tests/test_fork_lines.py` (`test_a_device_taken_off_releases_every_cable_of_its_lines`, `test_a_cable_two_lines_share_stays_for_the_line_that_stays`, `test_an_unreadable_saved_canvas_still_releases_whole_lines`, `test_two_prunes_over_an_unreadable_canvas_each_release_whole_lines`); `services/cabling/tests/test_fork_lines_live_pg.py` (`test_a_line_whose_rows_carry_an_old_id_goes_whole_with_its_device`); `tests/integration/test_device_set_patch_wiring.py` (`test_the_wires_of_a_line_drawn_again_are_released_whole`)
- **TOPO-PRUNE-2.** Prune decides from the stored wires and the last saved version's
  canvas, never the draft; it removes the removed devices' nodes and their edges from the
  draft and keeps every other unsaved edit. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`prune_fork_devices`) \
  Pinned by: `services/cabling/tests/test_fork_prune.py` (`test_prune_ignores_draft_and_preserves_unsaved_edits`, `test_prune_scrubs_draft_only_content_without_a_version`)
- **TOPO-PRUNE-3.** Prune deletes every route of a removed device, also when the device
  had no wiring. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`prune_fork_devices`) \
  Pinned by: `services/cabling/tests/test_fork_l3_routes.py` (`test_prune_deletes_removed_devices_l3_routes`, `test_prune_l3_only_device_with_no_wiring_still_releases`)
- **TOPO-PRUNE-4.** A prune that appends no version (TOPO-FVER-4) answers `changed` false
  with the current version number. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`prune_fork_devices`, `ForkPruneResult`) \
  Pinned by: `services/cabling/tests/test_fork_prune.py` (`test_prune_is_idempotent_on_replay`); `services/cabling/tests/test_route_handlers_direct.py` (`test_prune_fork_devices_no_release_no_draft_change_is_a_pure_replay`)
- **TOPO-PRUNE-5.** A prune is carried out for the device set its devices were judged
  against, and for no older one: it carries that set's number, and TOPO-ORDER-3 decides
  (issue #2379). So a prune that waited for the fork's row, after its caller gave up for
  example, is judged by the highest number told when it gets there. The same prune sent
  twice is taken twice, and the second finds nothing to release (TOPO-PRUNE-4). A fork that
  does not exist is 404 and an archived one 409, before the number is read. Which devices a
  prune may name is reservations' to judge (RES-FORK-27). \
  Enforced in: `services/cabling/app/routes/forks.py` (`prune_fork_devices_internal`); `services/cabling/app/services/fork_save_service.py` (`prune_fork_devices`) \
  Pinned by: `services/cabling/tests/test_fork_prune.py` (`test_a_prune_for_an_older_device_set_changes_nothing`, `test_a_prune_for_the_newest_device_set_is_carried_out_each_time_it_comes`, `test_a_prune_that_carries_no_number_is_carried_out`); `services/cabling/tests/test_fork_device_set_live_pg.py` (`test_a_write_waits_for_a_higher_number_and_is_refused_once_it_is_told`, `test_a_write_that_lost_its_version_number_takes_the_number_again`); `services/cabling/tests/test_forks.py` (`test_fork_mutating_routes_load_the_fork_row_for_update`)
- **TOPO-LISTF-1.** The active fork listing holds only `ACTIVE` forks, oldest first
  (forks created at the same instant by fork id ascending, issue #1589), with each
  fork's latest version number (0 when none) and `latest_saved_at`, the latest
  `created_at` among its versions (null when it has none; issue #2107, read by
  execution's wiring lag sweep, `provisioning-and-wiring.md` WIRE-LAG-1), `limit` 1 to
  1000 (default 200), and the total. \
  Enforced in: `services/cabling/app/routes/forks.py` (`list_active_forks_internal`); `services/cabling/app/schemas/fork.py` (`ActiveForkEntry`) \
  Pinned by: `services/cabling/tests/test_forks.py` (`test_list_active_forks_excludes_archived`, `test_list_active_forks_pagination`, `test_list_active_forks_reports_latest_fork_version`, `test_list_active_forks_empty`); `services/cabling/tests/test_list_order_tiebreak.py` (`test_active_fork_listing_breaks_created_at_ties_by_id`); `services/cabling/tests/test_route_handlers_direct.py` (`test_list_active_forks_handler_reports_when_each_forks_newest_version_was_stored`)
- **TOPO-BYDEV-1.** The by-device lookup answers the reservation ids, distinct and
  sorted, of every non-archived fork with a wire naming the device at either end and any
  layer, transit hops included; an unknown device answers empty, not 404. \
  Enforced in: `services/cabling/app/routes/forks.py` (`list_forks_by_device_internal`) \
  Pinned by: `services/cabling/tests/test_fork_by_device.py` (`test_device_as_source`, `test_device_as_target`, `test_device_as_middle_hop_only`, `test_archived_fork_does_not_count`, `test_two_active_forks_sorted_and_archived_excluded`, `test_no_forks_is_empty`)
- **TOPO-BYDEV-2.** The same answer carries `connection_count`, the true number of
  connections naming the device at either end (a loopback once), and `connection_ids`,
  at most 10 ids sorted by their text. \
  Enforced in: `services/cabling/app/routes/forks.py` (`list_forks_by_device_internal`, `CONNECTION_ID_SAMPLE_LIMIT`) \
  Pinned by: `services/cabling/tests/test_fork_by_device.py` (`test_connections_named_at_either_end_are_reported`, `test_loopback_connection_counts_once`, `test_connection_id_sample_is_capped_but_count_is_true_total`, `test_uncabled_or_unknown_device_has_zero_connections`)
- **TOPO-DEVB-1.** The devices batch takes 1 to 500 reservation ids and answers, for each
  with a fork of either status, the distinct sorted devices its wires name; a reservation
  with no fork is absent. \
  Enforced in: `services/cabling/app/routes/forks.py` (`get_fork_devices_batch_internal`); `services/cabling/app/schemas/fork.py` (`ForkDevicesBatchRequest`) \
  Pinned by: `services/cabling/tests/test_fork_devices_batch.py` (`test_batch_returns_sorted_distinct_ids_active_and_archived`, `test_batch_id_with_no_fork_is_absent`, `test_batch_empty_list_is_422`, `test_batch_over_cap_is_422`, `test_batch_exactly_at_cap_is_accepted`)

**Out of scope.** When reservations creates, saves, prunes, or archives a fork, and the
user-facing forwarding, are `reservations.md` (RES-FORK-1 to RES-FORK-23). What execution
builds from the wires and routes is `provisioning-and-wiring.md`.

### 8.13 Topology templates

**What it does.** A user can save a diagram as a reusable template whose devices become
roles, then create a new topology from it by picking a device for each role.

**Surfaces.** User interface `frontend/src/pages/TopologyTemplatesPage.tsx` and the
editor's Save as Template; the seven `/templates` routes in section 5.

**Rules.**

- **TOPO-TMPL-1.** Any signed-in user lists templates (most recently updated first, ties
  by id ascending, issue #1589) and reads one with its stripped canvas; an unknown id is
  404 `Template not found`. \
  Enforced in: `services/cabling/app/routes/templates.py` (`list_templates`, `get_template`) \
  Pinned by: `services/cabling/tests/test_templates.py` (`test_list_templates_paginated`, `test_get_template_not_found`); `services/cabling/tests/test_route_handlers_direct.py` (`test_template_create_and_list_and_get`); `services/cabling/tests/test_list_order_tiebreak.py` (`test_templates_list_breaks_updated_at_ties_by_id`)
- **TOPO-TMPL-2.** Any signed-in user creates a template, owned by the caller, with an
  optional stripped canvas; template names are unique across all users and a duplicate
  is 409 `Template name '<name>' already exists`. \
  Enforced in: `services/cabling/app/routes/templates.py` (`create_template`); `services/cabling/app/models/template.py` (`TopologyTemplate`) \
  Pinned by: `services/cabling/tests/test_templates.py` (`test_create_blank_template`, `test_unique_template_name`); `services/cabling/tests/test_route_handlers_direct.py` (`test_template_create_duplicate_name_409`)
- **TOPO-TMPL-3.** Template `name` takes the topology name bound (1 to 100 characters)
  and `description` the topology description bound (2000 characters) on create, update,
  and from-topology; the instantiate `name` names a topology and takes the same name
  bound. A value outside the bound is 422. \
  Enforced in: `services/cabling/app/schemas/template.py` (`TemplateCreate`, `TemplateUpdate`, `TemplateFromTopologyRequest`, `InstantiateRequest`) \
  Pinned by: `services/cabling/tests/test_schema_bounds.py` (`test_template_name_bounds`, `test_template_description_bounds`, `test_template_update_name_bounds`, `test_instantiate_name_bounds`); `services/cabling/tests/test_templates.py` (`test_template_name_bounds_are_422_on_every_write_route`, `test_template_name_at_cap_accepted`)
- **TOPO-TMPL-4.** Updating or deleting a template is creator or admin (403 otherwise); an
  update changes only the fields sent and a duplicate name is 409. \
  Enforced in: `services/cabling/app/routes/templates.py` (`update_template`, `delete_template`, `_can_manage`) \
  Pinned by: `services/cabling/tests/test_templates.py` (`test_update_template_owner`, `test_update_template_other_user_forbidden`, `test_update_template_admin_can_edit`, `test_delete_template_owner`, `test_delete_template_other_user_forbidden`); `services/cabling/tests/test_route_handlers_direct.py` (`test_template_update_duplicate_name_409`)
- **TOPO-TMPL-5.** Any signed-in user may make a template from any topology: every device
  node's `data.device` becomes `{role}`, the role being the device's `template_name` (else the
  node label, else `device`) lowercased with spaces as hyphens plus a per-name counter;
  edges are copied unchanged, and a null canvas gives an empty template. \
  Enforced in: `services/cabling/app/routes/templates.py` (`create_template_from_topology`, `_extract_role_template`) \
  Pinned by: `services/cabling/tests/test_templates.py` (`test_from_topology_extracts_roles`, `test_from_topology_not_found`); `services/cabling/tests/test_route_handlers_direct.py` (`test_template_from_topology_empty_canvas`)
- **TOPO-TMPL-6.** Only device nodes become roles (`is_device_node`: an object under
  `data.device` on a node that is not a network element). Network element nodes and every
  other node pass through unchanged, so element attachments survive the round trip. A
  template stored before #1005 may carry a role on an element node: template reads and
  writes drop that `data.device`, and instantiate neither demands nor assigns a device
  for it, so no data migration is needed. \
  Enforced in: `services/cabling/app/routes/templates.py` (`_extract_role_template`, `_instantiate_canvas`, `_normalize_template_canvas`); `services/cabling/app/services/canvas_nodes.py` (`is_device_node`, `is_element_node`) \
  Pinned by: `services/cabling/tests/test_templates.py` (`test_element_survives_save_as_template_and_instantiate`, `test_legacy_template_role_on_element_is_ignored`)
- **TOPO-TMPL-7.** Every template write route (create, update, from-topology) answers a
  taken name with the same 409 `Template name '<name>' already exists`. \
  Enforced in: `services/cabling/app/routes/templates.py` (`create_template_from_topology`, `_duplicate_name`) \
  Pinned by: `services/cabling/tests/test_templates.py` (`test_duplicate_name_is_409_from_every_write_route`)
- **TOPO-TMPL-8.** Instantiate requires an assignment for every role on the canvas (422
  `missing assignment for role '<role>'` otherwise), writes the assigned id into each
  role node's `data.device.id`, leaves nodes without a role unchanged, and creates a
  topology owned by the caller with version 1. \
  Enforced in: `services/cabling/app/routes/templates.py` (`instantiate_template`, `_instantiate_canvas`) \
  Pinned by: `services/cabling/tests/test_templates.py` (`test_instantiate_substitutes_devices_and_creates_v1_snapshot`, `test_instantiate_missing_role_assignment`, `test_instantiate_not_found`); `services/cabling/tests/test_route_handlers_direct.py` (`test_template_instantiate_empty_canvas`)
- **TOPO-TMPL-9.** Instantiate does not check the assigned device ids against inventory
  or the caller's visibility. \
  Enforced in: `services/cabling/app/routes/templates.py` (`instantiate_template`) \
  Pinned by: none
- **TOPO-TMPL-10.** The editor's Save as Template name input takes at most 100 characters
  (the TOPO-TMPL-3 bound), and a refused save shows the server's text inside the dialog
  through `errorDetail`: a string detail as is, a 422 validation list as `field: message`
  per entry. The editor stays mounted; the list is never rendered as an object (#1314). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`errorDetail`); `frontend/src/lib/errors.ts` (`detailText`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.ErrorText.test.tsx` (`caps the name input at the 100-character limit of cabling`, `shows a 422 validation list as readable text and the editor stays mounted`); `frontend/src/test/lib/errors.test.ts` (`errorDetail and detailText shapes (issue #1314)`)

**Out of scope.** Inventory device and port templates (`/api/inventory/templates`) are a
different thing (`inventory.md`).

### 8.14 Topology import and export

**What it does.** Anyone signed in can download every topology as JSON (lossless) or
CSV (one row per drawn line), and upload such a file to create topologies or update
their own by name. A dry run reports what would happen without writing.

**Surfaces.** User interface `frontend/src/components/ui/BulkImportExport.tsx` on the
topologies page; routes `GET /topologies/export` and `POST /topologies/import`; inventory
`POST /devices/resolve-by-name` and `POST /internal/devices/batch` (section 10). [BULK_IMPORT_EXPORT.md](../BULK_IMPORT_EXPORT.md)
is the user guide. The dialog is shared with inventory, so how it shows a refused import
(the server's detail for a 409, 413, or 422, a fixed sentence for anything else, inside the
dialog) is INV-BULK-17 in `inventory.md`, not a rule here.

**Rules.**

- **TOPO-BULK-1.** Export answers every topology, ordered by name and then id, as an attachment named
  `topologies.json` or `topologies.csv`; `format` other than `csv` or `json` is 422. \
  Enforced in: `services/cabling/app/routes/bulk.py` (`export_topologies`) \
  Pinned by: `services/cabling/tests/test_route_handlers_direct.py` (`test_bulk_export_handler_json_and_csv`)
- **TOPO-BULK-2.** JSON export is `{resource: "topologies", version: 1, items: [{id, name,
  canvas}]}`, `id` being the topology's own, with each device node's `id` removed and its `name` the one TOPO-BULK-26 gives, then stripped. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`records_to_json`, `topology_to_record`, `canvas_ids_to_names`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_export_json_rewrites_device_id_to_name`, `test_export_then_import_full_roundtrip`, `test_an_export_of_names_an_import_could_confuse_changes_nothing_stored`)
- **TOPO-BULK-3.** CSV export writes one row per canvas edge with columns
  `topology_name, source_device, source_port, target_device, target_port, layer,
  topology_id`, device names those of TOPO-BULK-26; nodes with no edge are not
  exported, so a topology with no edge is not in the file at all. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`records_to_csv`, `topology_to_csv_rows`, `TOPOLOGY_CSV_COLUMNS`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_export_csv_flattens_edges`); `services/cabling/tests/test_route_handlers_direct.py` (`test_records_to_csv_null_canvas_emits_header_only`)
- **TOPO-BULK-4.** CSV port cells read the edge's `data.source_port_name` and
  `data.target_port_name` (what the editor writes and the fork resolver honors,
  TOPO-FORK-17), else the legacy `data.sourcePort` and `data.targetPort`, else empty; the
  React Flow `sourceHandle` and `targetHandle` are handle ids, never read. CSV import
  writes a non-empty port cell to `source_port_name` or `target_port_name` and leaves an
  empty cell's side unconstrained, so export then import keeps every chosen port. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`topology_to_csv_rows`, `_edge_port_name`, `parse_csv_topologies`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_export_csv_writes_editor_port_names_not_handles`, `test_export_csv_port_precedence_and_empty_cells`, `test_csv_export_import_preserves_ports_through_fork_resolve`, `test_parse_csv_empty_port_cell_leaves_side_unconstrained`)
- **TOPO-BULK-5.** Every CSV text cell is written through `csv_safe_cell` and read back
  through `csv_unsafe_cell`, so a formula-led name is neutralized on export and
  round-trips exactly; `topology_id` is a UUID and is written as it is. A topology,
  device, or port name is read from its cell exactly, the spaces at its ends included
  (issue #2382), as a JSON import reads it: HERD keeps those spaces, so `led` and `led `
  can be two devices, and a device cell with a stray space is an unresolved name
  (TOPO-BULK-10). Only the `layer` and `topology_id` cells are trimmed. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`topology_to_csv_rows`, `parse_csv_topologies`); `services/common/herd_common/csv_safety.py` (`csv_safe_cell`, `csv_unsafe_cell`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_export_csv_neutralizes_formula_trigger_cells`, `test_export_then_import_csv_roundtrips_formula_name`, `test_an_export_of_names_an_import_could_confuse_changes_nothing_stored`, `test_an_export_imported_back_changes_no_canvas_of_any_kind`, `test_a_csv_device_name_with_a_stray_space_is_unresolved`)
- **TOPO-BULK-6.** Import is open to any signed-in user; `dry_run=true` runs every check
  and returns the full report but writes nothing. The dry run is a rehearsal: every row
  runs through the same create and update path as a committing import on a session whose
  commits are savepoint releases inside one outer transaction that is always rolled back,
  so a later row sees an earlier row's write (`Lab ` after a row that creates `Lab` is
  rejected by both, TOPO-BULK-25) and the dry-run report equals the committing report row for row
  on the same starting data. \
  Enforced in: `services/cabling/app/routes/bulk.py` (`import_topologies_endpoint`); `services/cabling/app/services/bulk_service.py` (`import_topologies`, `_import_topology_rows`); `services/common/herd_common/rehearsal.py` (`rehearsal_session`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_import_json_creates_topology`, `test_dry_run_writes_nothing`, `test_dry_run_update_writes_nothing`, `test_dry_run_sees_an_earlier_rows_create_as_the_commit_does`, `test_dry_run_csv_matches_commit_row_for_row`); `services/common/tests/test_rehearsal.py` (`test_commits_are_visible_inside_and_discarded_after`, `test_rollback_returns_to_the_last_commit_only`, `test_an_exception_inside_still_rolls_everything_back`)
- **TOPO-BULK-7.** JSON import takes an object with an `items` list or a bare list;
  invalid JSON, another shape, or a non-list `items` is 422 for the whole request, and
  nothing is written, dry run included. A syntax error answers `Invalid JSON: `
  followed by the decoder's message, which names a line, column, and character offset
  and no content. A document the parser refuses for its shape answers the fixed
  `Invalid JSON: the document is nested too deeply or holds a number too long to read`,
  which names no part of the file or the exception: one nested deeper than the parser's
  C recursion budget (the interpreter's bound, not a HERD setting; just under 10,000
  levels on the service image's Python 3.12), or one holding an integer literal longer
  than Python's integer string conversion limit (4,300 digits, sign not counted). Both
  were 500s before issue #1511, reachable by any signed-in user; inventory's importers give the same answer
  (INV-BULK-4 in `inventory.md`). \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`parse_json_topologies`, `IMPORT_JSON_UNREADABLE_DETAIL`) \
  Pinned by: `services/cabling/tests/test_route_handlers_direct.py` (`test_parse_json_invalid_json_raises_422`, `test_parse_json_bare_list_accepted`, `test_parse_json_wrong_shape_raises_422`, `test_parse_json_items_not_a_list_raises_422`); `services/cabling/tests/test_bulk.py` (`test_the_bounds_these_tests_rest_on`, `test_parse_json_topologies_refuses_an_unreadable_document_with_the_fixed_detail`, `test_parse_json_topologies_reads_a_document_just_under_the_depth_bound`, `test_parse_json_topologies_reads_an_integer_at_the_digit_limit`, `test_parse_json_topologies_keeps_the_decoder_position_for_a_syntax_error`, `test_an_unreadable_json_import_is_a_fixed_422_and_writes_nothing`, `test_a_json_import_just_under_the_parser_bounds_imports`); `tests/integration/test_bulk_import_export.py` (`test_topology_import_the_parser_refuses_is_a_fixed_422_for_a_non_admin`)
- **TOPO-BULK-8.** CSV import groups lines into topologies by `topology_id` and
  `topology_name` together, and lines with no id by their exact name alone; a line with
  neither is skipped. So the lines of two topologies are never one row when they carry
  ids, whatever the names: lines that give one id two names are two rows, both rejected
  (TOPO-BULK-25), and a line with no id is never joined to the lines of its name that
  have one: both rows are rejected (TOPO-BULK-25), since the topology would be written
  without lines that may be its own. An id's spelling (upper or lower case) and the
  spaces around its cell do not matter. Lines of two topologies of one name in a file without ids cannot be told
  apart; that row is rejected too (TOPO-BULK-14). Each row's canvas has one node per
  distinct device name with id `node-<name>`, and one edge per line that names two
  devices, carrying `layer`, `source_port_name`, and `target_port_name`. The report
  counts these rows, not the file's lines. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`parse_csv_topologies`) \
  Pinned by: `services/cabling/tests/test_route_handlers_direct.py` (`test_parse_csv_groups_rows_into_topologies`, `test_parse_csv_merges_same_name_topology_rows`); `services/cabling/tests/test_bulk.py` (`test_import_csv_roundtrip`, `test_the_lines_of_one_id_are_one_topology_however_it_is_spelled`, `test_two_topologies_of_one_file_never_write_the_same_one`, `test_an_export_of_an_older_release_changes_nothing_stored`)
- **TOPO-BULK-9.** All device names in the file are resolved, before any row is
  processed, by inventory's resolve-by-name with the internal token, in batches of at
  most 32 KiB sent one after another, each with a 10 s timeout; one honest batch holds
  about 990 names of 30 characters. All the batches share one deadline,
  `RESOLVE_DEADLINE_SECONDS` (40; issue #2016): a name takes more bytes in the file than
  in a batch, so the 10 MiB file bound makes at most about 320 batches, and at t
  seconds a batch the deadline holds 40 / t batches, all 320 at 125 milliseconds each.
  A failure of any batch, an answer that is not an object whose `resolved` is an object
  of UUID strings and nulls (TOPO-CALL-1), or the deadline passing (class
  `TimeoutError`), is 503 `Could
  not resolve device names; the import was not processed. Retry the request.` for the
  whole request, with no name resolved so far used. The answer names nothing of the
  failure; the warning logged for it names the exception's class only, or for an answer
  that cannot be used the reader's fixed reason. \
  Enforced in: `services/cabling/app/services/device_resolver.py` (`resolve_device_names`, `RESOLVE_DEADLINE_SECONDS`); `services/cabling/app/services/bulk_service.py` (`import_topologies`, `IMPORT_RESOLVE_UNAVAILABLE_DETAIL`) \
  Pinned by: `services/cabling/tests/test_route_handlers_direct.py` (`test_import_resolver_failure_raises_503`, `test_device_resolver_returns_resolved_map`, `test_device_resolver_raises_on_transport_failure`, `test_device_resolver_empty_names_short_circuits`, `test_the_resolve_deadline_is_forty_seconds`, `test_device_resolver_past_its_deadline_raises_timeout`, `test_device_resolver_under_its_deadline_is_unchanged`); `services/cabling/tests/test_failure_wording.py` (`test_the_import_503_names_nothing_of_the_failure`, `test_an_import_whose_name_resolution_passes_its_deadline_is_503`); `services/cabling/tests/test_peer_answers_that_cannot_be_used.py` (`test_a_name_answer_that_cannot_be_used_is_raised_with_its_reason`, `test_a_later_batch_that_cannot_be_used_gives_no_names_at_all`, `test_an_import_on_such_a_name_answer_is_the_503`)
- **TOPO-BULK-10.** A row with no name is rejected `missing required field: name`, and so
  is one whose name is nothing but blanks when it would create a topology (one that is
  stored with such a name is still updated by it); a row
  naming devices that did not resolve is rejected `unresolved device names: <names>`, a
  name with a blank at either end in quotes, since `sw-a ` would look like `sw-a`. A
  device name longer than 255 characters or holding a NUL character cannot name a
  device, so it is never sent to inventory and its row is rejected so. A topology name
  is held to the topology routes' bound, judged as the file writes it, spaces at its
  ends included, since it is stored so: one longer than `NAME_MAX_LENGTH` (100) characters is rejected `name: must
  be at most 100 characters`, and one holding a NUL character `name: must not hold a
  NUL character`, in a JSON or a CSV import alike. The bound holds for a name that
  matches an existing topology too, one stored with a longer name before the routes
  held this bound included: the row is rejected and the stored topology is left as it
  was. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`import_topologies`, `rewrite_canvas_names_to_ids`, `_shown_name`, `_record_shape_reason`, `_row_target`, `MISSING_NAME_REASON`, `NAME_TOO_LONG_REASON`, `NAME_HOLDS_NUL_REASON`); `services/cabling/app/services/device_resolver.py` (`name_batches`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_missing_name_rejected`, `test_a_row_updates_the_topology_it_names_and_no_other`, `test_unresolved_device_name_is_rejected`, `test_a_csv_device_name_with_a_stray_space_is_unresolved`, `test_a_reason_quotes_only_the_names_with_a_blank_at_an_end`, `test_a_topology_name_is_held_to_the_topology_routes_bound`, `test_a_long_name_is_refused_even_when_it_names_an_existing_topology`, `test_a_topology_name_past_the_field_limit_is_read`); `services/cabling/tests/test_route_handlers_direct.py` (`test_import_missing_name_and_unresolved_rejected`, `test_device_resolver_drops_a_name_no_device_can_have`, `test_import_of_a_device_name_holding_a_nul_rejects_its_row_without_a_lookup`)
- **TOPO-BULK-11.** For a non-admin, visibility is read once per request (503 and nothing
  processed when it fails); a name resolving to a hidden device is reported exactly like
  an unknown name, and a device node carrying a raw id with no name is redacted before
  validation. Admins cause no visibility call. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`import_topologies`, `_hidden_names_in_canvas`); `services/cabling/app/services/canvas_nodes.py` (`redact_invisible_device_nodes`) \
  Pinned by: `services/cabling/tests/test_visibility_oracle.py` (`test_import_non_admin_hidden_device_matches_nonexistent_device_report`, `test_import_non_admin_hidden_l3_switch_via_smuggled_id_is_redacted`, `test_import_non_admin_non_dry_run_hidden_device_creates_nothing`, `test_import_non_admin_fails_closed_when_visibility_unavailable`, `test_import_admin_never_calls_the_visibility_lookup`, `test_import_csv_hidden_device_matches_json_report`)
- **TOPO-BULK-12.** Each row is fully validated (both passes) before any write; an
  invalid row is rejected `topology validation failed: ` followed by
  `<reason>(<name> to <name>)` and `<name>[<index>] (<reason>)` entries, each node
  named from the file, never by its id (issue #2152): its device's name, else its
  label, else `unnamed device` or `unnamed element`, and `unknown device` for a node
  the file does not hold; a name with a blank at either end is in quotes, as in
  TOPO-BULK-10. Lines of one row that share an id, or that have none when
  more than one lacks it, are each `an unnamed line`. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`import_topologies`, `_validation_reasons`, `_node_names`, `_shown_name`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_unreachable_edge_rejected_by_validator`, `test_a_reason_quotes_only_the_names_with_a_blank_at_an_end`); `services/cabling/tests/test_route_handlers_direct.py` (`test_import_validation_failure_rejects_row`, `test_an_import_reason_names_lines_and_switches_and_never_an_id`, `test_import_route_reasons_included_in_reject_message`)
- **TOPO-BULK-13.** A 503 raised while judging a row (`l3_config_unavailable`) stops the
  whole request with that 503. Previously committed rows keep their writes. A group of
  CSV records still being judged (TOPO-BULK-25) rolls back together. A dry run rolls back
  the whole rehearsal as always.
  Known gap, see #2644. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`import_topologies`, `_import_topology_groups`, `_import_topology_rows`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_a_failure_validating_the_second_csv_record_rolls_back_its_group`); `services/cabling/tests/test_route_handlers_direct.py` (`test_import_l3_config_unavailable_aborts_whole_request`)
- **TOPO-BULK-14.** A row updates only the topology it came from, or none (issue #2382).
  A row with an `id` (`topology_id` in a CSV), which every export writes, updates the
  topology that has that id and no other, and only under that topology's own name: a row
  that gives it another name is rejected, so an import never renames, and a row copied
  to start a new topology with its id left in never overwrites the one it was copied
  from. A row with no id updates the one topology that has its name exactly as the file
  writes it, spaces at its ends and upper and lower case included, and that the caller may
  update; when more than one is, it is rejected, and so is a CSV row whose name more than
  one topology has, whoever owns them, since its lines may come from any of them. A row
  that names no topology here creates one owned by the caller, its name as the file writes
  it, unless TOPO-BULK-25 refuses it. So HERD's own export, imported back unchanged by
  anyone while no topology has been edited, renamed, or deleted since, and no device
  renamed or deleted, changes no stored canvas, creates no topology, and adds no version,
  whatever names the topologies have and whichever of their devices were renamed before the
  export (TOPO-BULK-26); a stored id in another spelling is the one exception (section 13,
  "Limits by decision"). Three kinds of device can still change, all of which the export
  writes under the name the canvas stores: one that was deleted, one that whoever made the
  export may not see and that was renamed since the canvas was saved, and one whose stored
  id is not a UUID, which the topology PUT stores as sent and no device can have. A file
  names its devices by name (TOPO-BULK-9), so when a device the importer may see has that
  name, the import joins the topology to it, with a version, which is how a
  device deleted and registered again under its name is found; when none has, the row is
  rejected (TOPO-BULK-10). A node that stores a device name and no id, or an empty one, is
  written under that name too; its row is rejected in the same case, and otherwise the
  import leaves the node as it is stored (TOPO-BULK-16). An older export is a
  file like any other: a topology edited since gets what the file holds, with a version,
  one renamed since is rejected, and one deleted since is created again, owned by the
  caller, unless TOPO-BULK-25 refuses it. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`_row_target`, `_import_topology_rows`, `NAME_AMBIGUOUS_REASON`, `NAME_IS_ANOTHERS_REASON`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_an_export_of_names_an_import_could_confuse_changes_nothing_stored`, `test_a_row_updates_the_topology_it_names_and_no_other`, `test_an_export_of_an_older_release_changes_nothing_stored`, `test_a_device_name_that_another_device_took_points_the_topology_at_it`, `test_owned_match_preferred_over_older_foreign_topology`, `test_an_admins_own_topology_is_not_preferred_over_another_of_its_name`, `test_mixed_create_and_update_batch`); `services/cabling/tests/test_bulk_export_names.py` (`test_an_export_after_a_rename_imported_back_changes_nothing_stored`, `test_a_device_deleted_and_registered_again_is_joined_by_its_name`, `test_a_deleted_device_whose_name_is_free_rejects_its_row`, `test_a_canvas_of_any_kind_is_unchanged_after_every_device_is_renamed`); `services/cabling/tests/test_bulk_round_trip_live_pg.py` (`test_an_export_imported_back_by_anyone_changes_nothing_stored`); `tests/integration/test_bulk_import_export.py` (`test_topologies_of_one_name_exported_and_imported_back_keep_their_canvases`); `tests/e2e/test_flows_effects_playwright.py` (`test_bulk_topology_import_dialog_names_the_row_no_topology_can_be_told_for`)
- **TOPO-BULK-15.** A non-admin whose row has the id of another user's topology, or whose
  name only topologies of other users have, is rejected with the reason starting
  `not_authorized:`, before the edit lock is consulted; admins may update any. An id the
  caller may not update is never treated as an unknown one, which could create a
  topology: the export holds every user's topologies, so an unchanged one would then copy
  them all. The answer tells the caller nothing new, since any signed-in user may read
  every topology with its id, name, and owner (TOPO-LIST-1, TOPO-CRUD-2). \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`_row_target`, `_NOT_OWNED_TOPOLOGY_REASON`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_cross_owner_update_rejected_for_nonadmin`, `test_cross_owner_update_succeeds_for_admin`, `test_self_update_succeeds_for_nonadmin`, `test_ownership_gate_precedes_reservation_lock`, `test_dry_run_reports_cross_owner_rejection_identically`, `test_a_row_updates_the_topology_it_names_and_no_other`)
- **TOPO-BULK-16.** An update whose canvas is unchanged by TOPO-STRIP-4 (equal to the
  stored one, or differing only in what the projection leaves out) is reported `update`
  with no write, no version, and no lock lookup: unlike the PUT, the import does not
  store those fields, as a file's display fields are as old as its export. Nor does what
  the file cannot carry count (issue #2382). In a JSON file that is the id of a device
  node with no name, and that a named node has no id. In a CSV it is everything but the
  edges: a row is unchanged when its lines are, in any order and as often as each is
  drawn, the edges the topology's own export would write, each compared by the devices'
  ids, its two ports, and its `layer` without the spaces at its ends, and the devices its
  lines name are the same ones; a line that names one device only (in an export, its other
  end is a network element or a device with no name) counts for no more than that name. So
  an unchanged CSV leaves a topology its positions, its devices with no line, and its
  network elements. A changed canvas is written whole, as the file gives it, with a
  version described `Updated via bulk import`; a CSV that adds, removes, or changes one
  line between two devices therefore replaces the canvas with one that has none of those. A stored canvas without the shape (TOPO-SHAPE-7) is
  never unchanged. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`_row_changes_canvas`, `_stored_as_imported`, `_csv_wiring`, `_import_topology_rows`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_reimport_identical_is_noop_update`, `test_reimport_changed_canvas_updates_in_place`, `test_reimport_differing_only_in_load_derived_fields_skips_version_and_lock`, `test_admin_reimport_differing_only_in_load_derived_fields_writes_nothing`, `test_reimport_with_a_real_change_beside_load_derived_fields_appends_a_version`, `test_an_export_imported_back_changes_no_canvas_of_any_kind`, `test_a_csv_whose_lines_were_sorted_changes_nothing`, `test_a_csv_that_says_something_else_rewires_its_topology`, `test_a_row_replaces_a_stored_canvas_no_export_could_hold`)
- **TOPO-BULK-17.** A non-admin's changed canvas on a topology another user's live
  reservation references is rejected with the pinned lock reason; the caller's own
  reservation does not block, admins skip the check, and the lookup fails open. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`import_topologies`, `_LOCKED_TOPOLOGY_REASON`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_update_blocked_by_other_users_active_reservation`, `test_update_allowed_when_reservation_is_own`, `test_admin_bypasses_reservation_lock`, `test_reimport_with_a_real_change_beside_load_derived_fields_is_still_locked`)
- **TOPO-BULK-18.** Each row commits on its own except for CSV records of the same
  exact name (TOPO-BULK-25). Any other error rolls back the row or group, and the
  batch continues. The report counts `created`, `updated`,
  `skipped`, and `rejected`. A row whose handling raised something other than an
  `HTTPException` is rejected `row could not be imported: <class>`, the exception's class
  name and nothing it carries, and logged at warning with the row's index and the class.
  If the group transaction itself fails, every record in the group is rejected. A record
  with a reason keeps it. The others get the class of the group failure. A dry run that
  loses its connection in a CSV group starts a fresh rehearsal for the remaining names. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`import_topologies`, `_import_topology_groups`, `_failed_csv_group`, `_tally`, `ROW_FAILED_REASON_PREFIX`); `services/common/herd_common/rehearsal.py` (`savepoint_connection`, `rehearsal_session`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_one_bad_topology_does_not_abort_batch`, `test_a_failure_validating_the_second_csv_record_rolls_back_its_group`, `test_a_lost_csv_group_connection_rejects_the_group_and_imports_the_next_name`, `test_a_failed_csv_group_commit_leaves_both_canvases_and_versions_untouched`); `services/cabling/tests/test_route_handlers_direct.py` (`test_import_unexpected_exception_rejects_row`, `test_import_http_exception_inside_loop_rejects_row`); `services/cabling/tests/test_failure_wording.py` (`test_an_unexpected_row_failure_is_reported_by_class_only`)
- **TOPO-BULK-19.** A file, CSV or JSON, that is not valid UTF-8 (a Latin-1 file, or a
  surrogate written as raw bytes) answers 422 `Import file must be UTF-8 encoded; re-save
  it as UTF-8 and retry`, the wording inventory's importers use (INV-BULK-20 in
  `inventory.md`), and nothing is written; it was a 500. A JSON file whose parsed
  document holds a lone surrogate (an escape such as `\ud800` with no pair) anywhere
  answers 422 `Import file holds a lone surrogate escape, which is not valid text; fix
  it and retry` and nothing is written: the upload is multipart, which the shared body
  check (OPS-VALID-6 in `operations-and-observability.md`) passes through, so the
  importer checks the JSON it parses itself. A character outside the BMP written as an
  escaped pair is imported. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`_decode_import`, `parse_json_topologies`, `parse_csv_topologies`, `IMPORT_NOT_UTF8_DETAIL`, `IMPORT_NOT_TEXT_DETAIL`); `services/common/herd_common/validation_errors.py` (`holds_lone_surrogate`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_a_non_utf8_import_file_is_422_naming_the_encoding`, `test_a_json_import_holding_a_lone_surrogate_is_a_fixed_422`, `test_a_json_import_with_a_surrogate_pair_escape_is_not_refused`)
- **TOPO-BULK-20.** A topology import upload larger than `IMPORT_UPLOAD_BYTES` (10 MiB)
  answers 413 with the body limit's one item, `{"type": "body_too_large", "loc": ["body"],
  "msg": "Request body is larger than <limit> bytes"}`, and nothing is parsed or written.
  The route's own `extends_body_limit` bound covers the whole multipart envelope; this is
  the exact per-file bound, applied to the bytes read: the read asks for one byte past
  the bound, so a file one byte over it is refused, and the cap does not grow when an
  operator raises `MAX_REQUEST_BODY_BYTES` the way the envelope does. The same holds
  for a file sent chunked with no `Content-Length`. Before the route runs, the body
  limit (OPS-VALID-9 in `operations-and-observability.md`) has already refused a body
  over the envelope, the default limit plus `IMPORT_UPLOAD_BYTES`, with the same 413
  naming that larger limit, however the body was sent: one that declares more is
  refused before any of it is read, and one sent chunked, or declaring less than it
  sends, once the app has read past the limit, so at most the limit plus the one chunk
  that crossed it is read. An urlencoded body is read as a form through that limit;
  any other body that is not a form (JSON included) is not read at all, and the
  route's authentication answers. Starlette spools an upload within the envelope to a
  temporary file before the route reads it, so this per-file bound bounds what is
  copied out of the spool into memory. The same rule on inventory is INV-BULK-23. \
  Enforced in: `services/cabling/app/routes/bulk.py` (`IMPORT_UPLOAD_BYTES`, `_read_capped`); `services/common/herd_common/validation_errors.py` (`LimitRequestBody`, `extends_body_limit`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_a_topology_upload_over_the_bound_is_a_413`, `test_the_bound_is_exact_one_byte_over_is_refused`, `test_the_read_asks_for_exactly_one_byte_past_the_bound`, `test_a_streamed_upload_with_no_length_is_held_to_the_exact_file_bound`); `services/cabling/tests/test_request_body_limit.py` (`test_the_import_route_takes_its_own_limit`, `test_an_import_body_over_its_limit_is_413_however_it_is_sent`, `test_a_raw_form_body_over_the_import_limit_is_413_and_read_no_further`, `test_a_raw_body_that_is_not_a_form_is_never_read`)
- **TOPO-BULK-21.** A JSON import item the importer cannot read is a rejected row with
  a fixed reason, `<field>: <message>` naming a path and never a value, and the rest of
  the batch runs (TOPO-BULK-18): an item that is not an object (a list, string, number,
  boolean, or null) is `row is not an object`; a `name` present, not null, and not a
  string is `name: must be a string`; an `id` present, not null, and not a string that
  is a UUID is `id: must be a topology id as an export writes it; without one, the row is
  matched by its name`, for a CSV's `topology_id` too, whose empty cell is no id; then a
  `canvas` that does not have the shape
  of TOPO-SHAPE-1 to TOPO-SHAPE-3 is rejected `canvas.<path>: <message>` with that
  rule's path and message, for example `canvas: must be an object`,
  `canvas.nodes: must be a list`, `canvas.nodes.<i>: must be an object`,
  `canvas.nodes.<i>.data.device.name: must be a string`,
  `canvas.edges.<i>.source: must be a string`, or
  `canvas.nodes.<i>: is nested deeper than 64 levels`, where `<i>` is the node's or
  edge's index. A null or absent `canvas`, and a null or absent part TOPO-SHAPE-1 names,
  passes this check; a null node or edge does not. A row whose `canvas` is absent or null
  changes no stored canvas (issue #2443): when it names a topology it could update
  (TOPO-BULK-14), it is rejected `the row has no canvas, so it does not say what the
  topology holds; ...` (`NO_CANVAS_REASON`), in a dry run as in a commit, after the
  refusals of TOPO-BULK-15 and TOPO-BULK-25; when it names none, it creates an empty
  topology. A canvas written under another key, such as `canvas_data`, is not read, so its
  row is one with no canvas. A `canvas` that the file writes out empty, `{"nodes": [],
  "edges": []}` or `{}`, still empties the topology it updates. A CSV row always has a
  canvas, the one its lines give, so a topology whose only line names no device is emptied.
  A value of the wrong type is rejected even when
  it is empty, zero, or false (`0`, `false`, `""`, `[]`, or `{}`, whichever is the wrong
  type for that part). The row carries the name, as the file writes it, as its identity
  when the name is a string that is not blank, else none, as every row of the report
  does. Such a record is checked before the one pass
  that collects every record's device names for TOPO-BULK-9, and that pass leaves it
  out, so none of its names is sent to inventory. The same reasons for an item and its
  name are inventory's (INV-BULK-26 in `inventory.md`). Before issue #1573, to any signed-in user: an item that is not an
  object, a node that is not an object, a device name that is a non-empty list or
  object, or a `canvas`, `canvas.nodes`, node `data`, or `data.device` of the wrong
  type that is not empty, zero, or false answered 500 from the device-name pass, before
  any row ran, so nothing was written; a `name` that is a nonzero number, `true`, or a
  non-empty list or object answered 500 after the rows before it had committed. A device
  name that is a number or `true` was not refused by type: beside a string device name
  in the same file it stopped the request with the TOPO-BULK-9 503, and otherwise it was
  passed to the name lookup. A wrong-typed `canvas`, `canvas.nodes`, `data`,
  `data.device`, or device name that is empty, zero, or false was read as absent and the
  topology imported, and a `name` of `0`, `false`, `[]`, or `{}` was rejected `missing
  required field: name`; each of those is now rejected with the reason above. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`_record_shape_reason`, `_identity`, `_topology_id`, `import_topologies`, `_import_topology_rows`, `ROW_NOT_AN_OBJECT_REASON`, `NAME_NOT_A_STRING_REASON`, `ID_NOT_AN_ID_REASON`, `NO_CANVAS_REASON`); `services/cabling/app/services/canvas_shape.py` (`canvas_problem`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_an_item_that_is_not_an_object_is_a_rejected_row`, `test_an_item_whose_name_is_not_a_string_is_a_rejected_row`, `test_an_id_that_is_not_one_rejects_its_row`, `test_a_canvas_the_name_pass_cannot_read_is_a_rejected_row`, `test_a_rejected_record_is_left_out_of_the_name_resolution`, `test_a_non_admin_with_a_visibility_filter_gets_the_same_rejected_row`, `test_a_null_or_absent_part_passes_the_shape_check`, `test_an_edge_list_of_the_wrong_shape_is_a_rejected_row`, `test_a_committing_import_reports_the_topology_before_a_bad_item`, `test_a_row_with_no_canvas_never_updates_a_topology`, `test_a_row_with_no_canvas_still_creates_an_empty_topology`, `test_an_empty_canvas_that_the_file_writes_out_empties_the_topology`, `test_a_row_with_no_canvas_for_another_users_topology_is_refused_as_not_theirs`, `test_a_csv_that_says_something_else_rewires_its_topology`); `services/cabling/tests/test_route_handlers_direct.py` (`test_record_shape_reason`); `services/cabling/tests/test_canvas_shape_routes.py` (`test_an_import_row_with_a_bad_canvas_is_rejected_and_the_rest_imports`); `tests/integration/test_bulk_import_export.py` (`test_topology_import_item_that_is_not_an_object_is_a_rejected_row_for_a_non_admin`, `test_a_topology_row_with_no_canvas_leaves_the_topology_as_it_was`)
- **TOPO-BULK-22.** A CSV import is read through the shared reader `read_csv_rows`, the
  one inventory's importers use (INV-BULK-25 in `inventory.md`), before any row is
  grouped. A file that is not well formed is refused whole with the 422 of INV-BULK-25, which
  names the line its broken row begins on, whichever topology that row belongs to: nothing is
  written, a dry run answers the same, and every stored topology keeps its canvas and its
  versions. What INV-BULK-25 says is read, and what cannot be told from a good file, holds here
  too: `\n`, `\r\n`, and bare `\r` line endings are all read, and a cell may be as long as the
  file. Anything else the csv module refuses answers 422 `Invalid CSV: line <n> could not be
  read; fix it and retry`. Two reads at
  once take turns under the reader's lock, as INV-BULK-25 describes. Before issue
  #1574 a cell over 131,072 characters or a bare `\r` outside quotes answered 500 to any
  signed-in user. Before issue #2611 an open quotation mark, a bare `\r` inside a cell, or a
  comma too many could make the import answer `update` and store a topology without some of its
  lines. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`parse_csv_topologies`); `services/common/herd_common/csv_import.py` (`read_csv_rows`, `CSV_MALFORMED_DETAIL`, `CSV_UNREADABLE_DETAIL`, `_FIELD_LIMIT_LOCK`) \
  Pinned by: `services/cabling/tests/test_bulk_malformed_csv.py` (`test_one_slip_in_any_cell_of_an_export_is_refused_and_every_topology_kept`, `test_a_quoted_cell_after_an_open_mark_names_both_lines`, `test_a_good_file_of_the_same_lines_still_updates_its_topology`, `test_an_export_of_any_names_is_read_back_as_it_was`); `services/cabling/tests/test_bulk.py` (`test_a_device_cell_past_the_field_limit_is_judged_not_a_500`, `test_a_topology_name_past_the_field_limit_is_read`, `test_every_line_ending_imports_the_same_topologies`, `test_a_cr_only_csv_with_edges_imports_its_wiring`, `test_csv_the_module_reads_leniently_is_judged_not_a_500`, `test_a_csv_the_module_refuses_is_a_fixed_422_and_writes_nothing`); `services/cabling/tests/test_route_handlers_direct.py` (`test_parse_csv_reads_a_cr_only_file`, `test_parse_csv_a_csv_error_is_the_fixed_422`); `tests/integration/test_bulk_import_export.py` (`test_topology_import_of_a_cr_only_csv_imports_for_a_non_admin`, `test_a_topology_csv_with_an_open_mark_is_refused_and_the_topology_kept`); `services/common/tests/test_csv_import.py` (`test_a_file_that_is_not_well_formed_is_refused_with_the_line_and_the_reason`, `test_two_overlapping_reads_never_put_the_limit_back_under_each_other`)
- **TOPO-BULK-23.** The import's file work and the export's rendering run off the
  event loop, so the service answers other requests between their steps; a single C call within that work still holds the loop for its own length: each
  whole-file JSON decode and the lone surrogate scan's serialization of the parsed
  document (from about 20 ms to about 130 ms and from about 35 ms to about 75 ms for a 10 MiB file on one core, more the smaller and more numerous its items; on Python 3.13 and later a JSON export's render is one such call as well). The decode, the
  CSV or JSON parse, the lone surrogate scan, the shape check of every record and the
  file's own refusals (TOPO-BULK-25; each record's reason is computed there once, and the
  row loop rejects by it without judging the canvas again), and the collection of the device names to resolve run on
  a worker thread before the
  visibility lookup and the first query; the export checks its canvases, collects the
  devices to name (TOPO-BULK-26), and builds its records and its body
  the same way, reading only each topology's `id`, `name`, and `canvas_data`, which its query
  loaded; the route closes its database session first, so it holds no pooled
  connection while it waits for a slot, asks inventory, or renders. The threads are the shared `run_bulk_work`'s, the ones inventory's importers
  use (INV-BULK-27 in `inventory.md`): never asyncio's default executor, and at most
  two bulk parses or renders at once in the process. Each row's canvas rewrite,
  validation, and writes stay on the event loop in the request's session, as an
  interactive topology save's do, so every row's outcome and reason are unchanged. A row
  sends at most three queries to find its topology and loads at most two topologies by
  name, however many have it. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`import_topologies`, `_read_import`, `_row_target`, `read_export`, `render_export`); `services/cabling/app/routes/bulk.py` (`export_topologies`); `services/common/herd_common/bulk_work.py` (`run_bulk_work`, `BULK_WORK_THREADS`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_another_request_is_served_while_an_import_parse_is_held`, `test_the_device_names_are_collected_with_the_parse`, `test_each_record_is_judged_once_with_the_parse`, `test_the_import_never_takes_the_default_executor`, `test_an_export_is_rendered_off_the_loop`, `test_an_export_holds_no_connection_while_it_renders`, `test_a_row_reads_at_most_two_topologies_of_its_name`); `services/common/tests/test_bulk_work.py` (`test_at_most_the_bound_runs_at_once_and_a_third_waits`, `test_the_work_never_takes_the_default_executor`)
- **TOPO-BULK-24.** The export leaves out every topology whose stored canvas does not
  have the shape of TOPO-SHAPE-1 to TOPO-SHAPE-3, logs each one as TOPO-SHAPE-7
  describes, and exports every other topology; the response carries
  `X-Export-Skipped: <n>`, the number left out (`0` when none is), for JSON and CSV
  alike. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`read_export`, `_readable_topologies`); `services/cabling/app/routes/bulk.py` (`export_topologies`, `EXPORT_SKIPPED_HEADER`) \
  Pinned by: `services/cabling/tests/test_canvas_shape_routes.py` (`test_the_export_leaves_out_a_bad_stored_canvas_and_exports_the_rest`, `test_an_export_with_nothing_bad_skips_nothing`, `test_a_skipped_topology_is_logged_by_id_and_problem_only`)

- **TOPO-BULK-25.** The rows that name no topology the import may write (issue #2382),
  each rejected with a fixed reason, in a dry run as in a commit, and nothing written.
  Judged from the file alone, before any device name is resolved, so that no two rows of a
  file ever write one topology: every row whose id another row has (`more than one topology
  in this file has this id; ...`), and every row with no id whose exact name another row
  has, with an id or without (`another topology in this file is also named '<name>', and
  this one has no id to tell them apart; ...`); and in a CSV every row with an id whose
  exact name lines with no id also have, or lines with one that is not a UUID (`other
  lines of this file are also named '<name>' and have no valid topology_id, so they may
  belong to this topology; ...`); a row counts here also when it is rejected for something
  else. Judged after the row's validation (TOPO-BULK-12), against the stored
  topologies: a row with an id under another name than its topology's (`the id is that of
  the topology named '<stored>', not '<name>'; ...`); a row with no id whose name could be
  more than one topology's (TOPO-BULK-14; `more than one topology is named '<name>', and
  this row has no id to say which one it is; ...`); and a row that would create a topology
  but whose name, once the spaces at its ends are removed, one has (`no topology is named
  '<name>', but one is named '<stored>', and the names differ only by a space at the start
  or end; ...`). A row whose id no topology here has came from another HERD, or from a
  topology deleted since, so it never updates one that has its name: it is rejected when a
  topology the caller may update has it (`no topology here has this row's id, but one is
  named '<name>'; ...`) or only other users' do (TOPO-BULK-15), and otherwise creates one.
  The topologies that earlier rows of the same file created do not count against such a
  row, whose id tells it apart from them. So a file from another HERD creates each of its
  topologies once, those that share a name too, and importing it again changes nothing. A
  row with no id is judged against those earlier rows like any stored topology.
  In a CSV a wrong but valid id can split the lines of one topology into two records
  (issue #2497). Records of the same exact name are judged together at the first
  occurrence of that name. Each keeps its own id. If any is rejected, no change to
  that group is kept. Each row that would have written a topology is rejected with
  `other lines named '<name>' were rejected and may belong to this topology;
  correct them, or remove them if they belong to another topology, and import again`.
  This includes lines rejected because another user owns that topology. The original
  refusals and updates that write nothing keep their outcomes. The report lists the
  rows in file order. This rule applies to a dry run too. Two valid ids with one name
  still import independently of each other when neither record is rejected. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`_file_refusals`, `_row_target`, `_import_topology_rows`, `_import_topology_groups`, `REJECTED_LINES_REASON`, `ID_REPEATED_REASON`, `NAME_REPEATED_REASON`, `LINES_WITHOUT_ID_REASON`, `NAME_IS_ANOTHERS_REASON`, `NAME_AMBIGUOUS_REASON`, `NAME_TAKEN_REASON`, `NAME_DIFFERS_BY_OUTER_SPACE_REASON`) \
  Pinned by: `services/cabling/tests/test_bulk.py` (`test_a_row_updates_the_topology_it_names_and_no_other`, `test_two_topologies_of_one_file_never_write_the_same_one`, `test_a_csv_topology_is_never_written_without_its_lines_that_have_no_id`, `test_a_rejected_csv_line_cannot_remove_a_connection`, `test_a_rejected_csv_group_leaves_an_interleaved_topology_its_update`, `test_a_csv_change_blocked_by_another_owners_lines_can_be_imported_without_them`, `test_csv_lines_with_no_name_are_told_so_and_not_that_they_share_one`, `test_a_json_file_with_one_name_twice_and_no_id_writes_neither`, `test_a_file_from_another_herd_creates_each_topology_once`, `test_a_file_never_overwrites_a_topology_that_took_the_name_since`, `test_dry_run_sees_an_earlier_rows_create_as_the_commit_does`); `tests/integration/test_bulk_import_export.py` (`test_topology_csv_roundtrip_preserves_chosen_ports`)
- **TOPO-BULK-26.** An export, JSON or CSV, names each device as inventory names it now,
  not as the canvas does (issue #2442): a canvas stores a device's id and the name it had
  when the canvas was saved, and the editor shows the current one. Inventory is asked by
  id, through `POST /internal/devices/batch` with the internal token, each distinct device
  of the exported topologies once, at most 500 ids a request, one request after another,
  and none when there is no device to name. The export writes the name the canvas stores for:
  a device inventory no longer has, so that one registered again under its name is joined by
  an import (TOPO-BULK-14); a device the caller may not see, since any signed-in user may
  export every topology and `GET /topologies/{id}` answers them the stored name already, so
  the file tells nobody a name they could not read before; and a node whose device id is
  absent, empty, or not a UUID. A non-admin's visible devices are read first (TOPO-VIS-1)
  and only those are asked about, so a hidden device and a deleted one are exported alike; the file
  does not say which names are stored ones. A node with no name is exported without one
  (TOPO-BULK-16), and a node's `label` as it is stored. The export fails closed, with no
  file: 503 `Could not verify device visibility; nothing was exported. Retry the request.`
  when the visible devices cannot be read, and 503 `Could not read device names from
  inventory; nothing was exported. Retry the request.` when any name request fails, answers
  a status other than 200 or a body that is not a list of objects each with a UUID `id` and
  a `name` that is a string and not empty, or when the name requests have not all answered
  within `EXPORT_NAMES_DEADLINE_SECONDS` of the first (20; at t seconds a request it holds
  20 / t of them, so 100,000 devices at 100 milliseconds each). That deadline bounds the
  name requests only, not the export: a non-admin's visibility lookup comes before them and
  has its own timeout (TOPO-VIS-1). The warning `export_device_names_unavailable` logged for
  the second carries a class name, a status (`status 500`), or a fixed reason. No pooled
  database connection is held during either read. \
  Enforced in: `services/cabling/app/services/bulk_service.py` (`current_device_names`, `_named_devices`, `_exported_name`, `canvas_ids_to_names`, `topology_to_csv_rows`, `EXPORT_NAMES_UNAVAILABLE_DETAIL`, `EXPORT_VISIBILITY_UNAVAILABLE_DETAIL`); `services/cabling/app/services/device_types.py` (`fetch_device_names`, `EXPORT_NAMES_DEADLINE_SECONDS`, `INVENTORY_BATCH_MAX_IDS`); `services/cabling/app/routes/bulk.py` (`export_topologies`) \
  Pinned by: `services/cabling/tests/test_bulk_export_names.py` (`test_an_export_after_a_rename_imported_back_changes_nothing_stored`, `test_a_canvas_of_any_kind_is_unchanged_after_every_device_is_renamed`, `test_a_node_with_no_name_gets_none_from_a_named_node_of_its_device`, `test_a_device_deleted_and_registered_again_is_joined_by_its_name`, `test_a_deleted_device_whose_name_is_free_rejects_its_row`, `test_a_device_the_caller_may_not_see_keeps_its_stored_name`, `test_a_hidden_device_and_a_deleted_one_are_exported_alike`, `test_every_device_is_asked_about_once_in_batches_the_route_takes`, `test_an_export_that_names_no_device_asks_inventory_nothing`, `test_an_export_whose_names_cannot_be_read_is_a_503`, `test_a_later_batch_that_fails_gives_no_file_of_the_names_read_so_far`, `test_a_name_read_that_hangs_is_given_up_at_the_deadline`, `test_an_export_whose_callers_devices_cannot_be_read_is_a_503`, `test_an_export_holds_no_connection_while_it_asks_inventory`); `tests/integration/test_bulk_import_export.py` (`test_an_export_after_device_renames_imported_back_changes_nothing`)
- **TOPO-BULK-27.** Dry runs of the topology import take turns (issue #2600), by the rule of
  INV-BULK-33 in `inventory.md`: one at a time in the service, in the order of arrival within
  a process; 409 `Other dry runs are still running, so this one was not started and nothing
  was stored. Send it again in a minute.` after 60 seconds without a turn; and ended, its turn
  given back, when the client leaves. So no row of one is refused or judged otherwise for
  what another one holds. The turn is not inventory's: a dry run here never waits for one
  there. A dry run that goes on in a fresh rehearsal (TOPO-BULK-18) gives its turn back and
  waits for a new one, and a new one that does not come answers the whole request with
  that 409.
  Any signed-in user can rehearse, so any of them can keep the turn from the others. A dry
  run asks other services while it has the turn: inventory, for a canvas that holds layer 3,
  and reservations, once for each row that changes a stored topology, when the caller is no
  administrator. While reservations takes requests and does not answer, each such row lasts 5
  seconds more, so a dry run of twelve or more changed topologies can make the others wait past
  their 60 seconds, and they answer the 409.
  An import that commits takes no turn; a row of it that changes a topology a dry run has
  changed waits until the dry run ends, and then ends as it would have alone. The CSV records
  of one name, which commit together, are judged in the order of their ids, whatever order the
  file has, so that two requests that change the same topologies of one name never each hold
  what the other needs. One case is left in which PostgreSQL can refuse a commit's row
  beside a dry run: a JSON dry run that changes two topologies of one name in the opposite
  order of their ids, beside a CSV commit of both. \
  Enforced in: `services/common/herd_common/rehearsal.py` (`rehearsal_session`, `while_client_waits`); `services/cabling/app/services/bulk_service.py` (`import_topologies`, `_import_topology_groups`, `REHEARSAL_TURN`); `services/cabling/app/routes/bulk.py` (`import_topologies_endpoint`) \
  Pinned by: `services/cabling/tests/test_rehearsals_take_turns_live_pg.py` (`test_two_dry_runs_at_once_each_say_what_they_say_alone`, `test_a_commit_beside_a_dry_run_gets_what_it_gets_alone`, `test_topologies_of_one_name_are_locked_in_one_order`, `test_a_dry_run_that_lost_its_connection_takes_a_new_turn`, `test_a_turn_that_does_not_come_and_a_client_that_leaves`); `tests/unit/test_rehearsal_turns.py` (`test_each_service_has_one_turn_of_its_own`)

**Out of scope.** Device and inventory template import is `inventory.md`.

### 8.15 Fabric lookup

**What it does.** Execution asks which physical fabric a device is in, so a VLAN number
can be reused in fabrics that share no cable. Two devices are reachable from each other
through cabling exactly when this route answers the same `fabric_id` for both on the
same graph; execution's VLAN allocation compares current answers this way and never
trusts a stored id alone (`provisioning-and-wiring.md`, WIRE-VLAN-2).

**Surfaces.** Route `GET /fabric/internal` (section 7).

**Rules.**

- **TOPO-FABRIC-1.** The fabric is the device's connected component in the cabling graph
  (just the device when it has no cable); `fabric_id` is the UUID5 of the sorted member
  ids joined by `|`, so every member gets the same id.
  `device_ids` names every member as the same read found them, the device included, and
  `component_size` is their number. A cable made or removed anywhere in the component changes the
  id, so a caller that compares several devices takes them from one answer. \
  Enforced in: `services/cabling/app/services/fabric_service.py` (`find_connected_component`, `compute_fabric_id`); `services/cabling/app/routes/fabric.py` (`get_fabric_internal`) \
  Pinned by: `services/cabling/tests/test_fabric.py` (`test_fabric_id_deterministic`, `test_fabric_id_same_from_any_member`, `test_fabric_endpoint_same_component`, `test_fabric_endpoint_different_components`, `test_fabric_endpoint_unknown_device`, `test_fabric_endpoint_invalid_token`, `test_fabric_updates_after_connection_added`)

**Out of scope.** VLAN allocation is execution's (`provisioning-and-wiring.md`).

### 8.16 The topologies page

**What it does.** The topologies page lists every topology with search, an owner filter,
sortable headings, clone, and delete, singly or for several selected rows at once.

**Surfaces.** `frontend/src/pages/TopologyPage.tsx`, `frontend/src/lib/topologyFilters.ts`,
`frontend/src/lib/topologyBulk.ts`; routes `GET /topologies`, `POST /topologies`,
`POST /topologies/{id}/clone`, `DELETE /topologies/{id}`.

**Rules.**

- **TOPO-UILIST-1.** A heading click cycles ascending, descending, then back to the
  default (updated, newest first), resets to page 1, and persists under the preference
  key `sort:topologies`; a stale saved field falls back and is never sent. \
  Enforced in: `frontend/src/lib/topologyFilters.ts` (`nextTopologySort`, `parseTopologySort`, `TOPOLOGY_SORT_PAGE_KEY`) \
  Pinned by: `frontend/src/test/pages/TopologyPageListControls.test.tsx` (`a heading cycles ascending, descending, then back to the default, resetting to page 1`, `persists the choice under extras sort:topologies`, `a stale persisted sort field falls back to the default and is never sent`)
- **TOPO-UILIST-2.** Search is debounced, trimmed, and persisted, and whitespace alone
  sends nothing; Owner Mine sends `owner=mine` and persists, and a stale saved owner
  falls back to All. \
  Enforced in: `frontend/src/lib/topologyFilters.ts` (`parseSavedTopologyFilter`, `serializeTopologyFilter`); `frontend/src/pages/TopologyPage.tsx` (`TopologyPage`) \
  Pinned by: `frontend/src/test/pages/TopologyPageListControls.test.tsx` (`search is debounced, trimmed, sent, resets to page 1, and persisted`, `a whitespace-only search sends nothing`, `Owner Mine sends owner=mine and persists it; All removes it`, `a stale saved owner falls back to All and is never sent`)
- **TOPO-UILIST-3.** A filter change made before the saved preferences are read is held,
  not sent, whether their read is still out or has failed: when a read succeeds, only the
  fields the user changed are applied over the stored filter and the merged value is
  saved once, so a change of the owner alone never saves an empty search over the saved
  one; only an emptied search box (INV-LIST-8) and Clear filters do (OPS-PREF-12; issues
  #985 and #2253). \
  Enforced in: `frontend/src/stores/preferencesStore.ts` (`usePreferencesStore`, `mergeUnsavedFilter`) \
  Pinned by: `frontend/src/test/stores/preferencesStore.test.ts` (`a status change before the load keeps the saved search (the issue's observation)`, `a search typed before the load wins over the saved search`, `nothing is sent while the load is pending, however many writes are made`); `frontend/src/test/pages/preferencesNotRead.test.tsx` (`is not sent while the read is %s, then saved once over what was stored`)
- **TOPO-UILIST-4.** The selection covers the current page only and clears on any page,
  sort, search, or owner change; a search counts from its first keystroke. No selection,
  bulk delete, or row's own Delete is taken on rows that do not answer the filters shown
  (issue #2252). They do not from the first keystroke that makes the search box's text
  differ from the search applied until it is applied, 300 ms after the last keystroke, and
  then, as after a changed owner, sort, or page, while the request is out, its automatic
  retry and a Retry after a failure included. In that time the row checkboxes, the heading
  one, and each row's Delete are `aria-disabled` and ignore a click or a key, so one with
  the focus keeps it, and Delete selected is not offered. While the request is out the
  previous view's rows are also dimmed and `aria-busy`, under a `Loading topologies...`
  status only a screen reader gets; before it is sent they look as before. A text erased
  before it applies makes the same rows live again, with nothing selected; when a saved
  search has arrived meanwhile, only once the empty text applies (INV-LIST-8). An empty
  previous view shows `Loading topologies...` instead of saying that nothing matches, once
  the request is out. A failed read shows `Could not load topologies.` with Retry, and no
  row. A row's link and Clone stay live throughout. A background read of the same view (a
  return to the window) dims nothing and keeps the selection, except that a topology the
  new answer no longer has leaves the selection for good. \
  Enforced in: `frontend/src/lib/rowsOnScreen.ts` (`rowsOnScreen`); `frontend/src/pages/TopologyPage.tsx` (`TopologyPage`) \
  Pinned by: `frontend/src/test/pages/TopologyPageListControls.test.tsx` (`a row checkbox selects without navigating, and select-all takes the page`, `clears on a page change`, `clears on a sort change`, `clears on a search change`, `clears on an Owner filter change`); `frontend/src/test/pages/rowsDuringTypedSearch.test.tsx` (`%i ms after a keystroke nothing is selected or sent, and the rows that answer it act`, `a confirmation opened before the keystroke sends nothing %i ms after it`, `a text erased before it applies makes the same rows live again, with nothing selected`, `a saved search that arrives after a text was typed and erased does not leave the rows inert`, `a row control that destroys nothing stays live`, `acts on its own row while the rows answer the filters shown`, `closes at a keystroke, and an erased one does not open it again`); `frontend/src/test/pages/preferencesNotRead.test.tsx` (`is no search, applied and saved, when the first read answers $when`, `is no search, applied and saved, when the first read ends in $how and $again reads again`, `a text $what ends as the last one, applied and saved once`); `frontend/src/test/pages/TopologyPageRowsAnswerFilters.test.tsx` (`a selection of several rows does not carry a match into the view of a search`, `a change of the sort's direction alone clears the selection for good`, `while an answer is out a row's own Delete is inert, and its link and Clone are not`, `while the answer to a %s change is out nothing can be selected, and then only its rows are deleted`, `the automatic retry and a Retry keep the old rows inert, and a failed read leaves none`, `an empty previous view says it is loading, not that nothing matches`, `a background read of the same view dims nothing and keeps the selection, except a topology that is gone`); `frontend/src/test/lib/rowsOnScreen.test.ts` (`the previous view's rows are dimmed and busy, none is actionable, and nothing acts on them`, `a search text that is not applied yet (%s) makes the rows inert and leaves them undimmed`, `a destructive row action on rows that are %s`); `tests/e2e/test_topologies_list_playwright.py` (`test_rows_that_do_not_answer_the_search_cannot_be_deleted`)
- **TOPO-UILIST-5.** Delete is offered to the creator or an admin, through one predicate
  shared by the row button and the bulk action. \
  Enforced in: `frontend/src/lib/topologyBulk.ts` (`canDeleteTopologyAs`, `partitionTopologies`) \
  Pinned by: `frontend/src/test/pages/TopologyPageListControls.test.tsx` (`the row Delete and the bulk eligibility share one rule: a non-admin non-owner gets neither`); `frontend/src/test/pages/TopologyPage.test.tsx` (`a non-admin sees Delete only on their own topology row`, `an admin sees Delete on every row regardless of owner`); `frontend/src/test/lib/topologyBulk.test.ts` (`undefined user is refused`, `an empty user id never matches an empty created_by`)
- **TOPO-UILIST-6.** Bulk delete sends one DELETE per eligible row and folds each row by
  the delete route's rule (TOPO-UILIST-8): a refused row (a 4xx, a 503) stays selected
  with the server's reason, the in-use refusal worded from its reservation ids; a row
  with no usable answer (no answer, an unreadable one, a 500, a gateway 502, 503, or 504)
  stays selected, counted apart. The summary quotes one shared reason or else gives
  counts only (`Deleted 2, failed 1: reason`), and, for rows with no usable answer,
  adds `No usable answer came back for 1 topology, so it may have been deleted. Check
  the list before trying again.` in a toast that stays until dismissed (issue #1782).
  The list is read again whatever the outcome, and the summary does not wait for that
  read (issue #1799). After a bulk delete that took at least one topology, Delete
  selected is held (`aria-disabled`, its click ignored) from that success until the list
  read after it (the one it started, or the next one when the page was left before the
  answer) has landed or failed, whenever the rows shown were stored before that success,
  the page left and opened again meanwhile included, so a deleted topology is never sent
  again from the old list; before a success, and after that read, no read of the list
  holds it (`useReadAfterAction`, issue #1799). \
  Enforced in: `frontend/src/lib/topologyBulk.ts` (`summarizeDelete`); `frontend/src/lib/reservationBulk.ts` (`applySettled`, `summarizeBulk`); `frontend/src/lib/removalOutcome.ts` (`toastBulkOutcome`); `frontend/src/api/topologies.ts` (`useBulkDeleteTopologies`); `frontend/src/lib/errors.ts` (`topologyDeleteErrorText`, `topologyInUseDetail`); `frontend/src/pages/TopologyPage.tsx` (`listRead`) \
  Pinned by: `frontend/src/test/pages/TopologyPageListControls.test.tsx` (`a partial failure keeps the failed row selected with the server's reason; invalidates once`, `a topology in use by a live reservation stays selected with the in-use reason (#977)`, `different failure reasons give counts only and keep every failed row`); `frontend/src/test/lib/topologyBulk.test.ts` (`a shared reason is quoted`, `a topology with no usable answer may have been deleted (issue #1782)`); `frontend/src/test/removal/removalPages.test.tsx` (`a removal the server takes shows no error and reads the list again`, `%s shows its text while the read it starts is held, then the list is read again`); `frontend/src/test/removal/refetchWait.test.tsx` (`a success settles, and leaves isPending, while the read it starts is still held`, `a failure reaches the caller while the read it starts is still held`); `frontend/src/test/removal/removalPages.test.tsx` (`after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`); `frontend/src/test/hooks/useReadAfterAction.test.tsx` (`an unmount and remount while the read is out still holds the old rows, until the read lands`, `the page left while the action was out (no query active at the success): the old rows are held when shown again, until the next read lands`, `a key change before the read lands holds the new key until its data is newer; after the read lands a key change holds nothing`, `the read after a success fails: nothing is held, and a later read that lands replaces the rows, holding nothing`, `before any success, a read (a refetch, another component's invalidation) holds nothing`)
- **TOPO-UILIST-7.** Clone pre-fills `<name> (copy)` and opens the new topology on
  success. \
  Enforced in: `frontend/src/pages/TopologyPage.tsx` (`TopologyPage`) \
  Pinned by: `frontend/src/test/pages/TopologyPage.test.tsx` (`pre-fills the clone name as '<name> (copy)' and submits it`, `keeps the clone modal open and does not navigate when clone fails`)
- **TOPO-UILIST-8.** A row's Delete shows its outcome and then what is stored (issue
  #1782). Cabling answers its 401, 403, 404, 409 `topology_in_use`, 422, and fail-closed
  503 before it deletes, and deletes in one commit, so a refusal shows the server's text
  (`Topology not deleted.` and the in-use reason for the structured 409, else `Failed to
  delete topology` when it has none), and a delete with no usable answer says, in a toast
  that stays until dismissed, `No usable answer came back, so the topology may have been
  deleted. Check the list before trying again.` The confirmation closes after any
  outcome, and the list is read again whatever the outcome, without the message waiting
  for it. After a delete the server took (this one or a bulk one), every row's Clone and
  Delete are held (`aria-disabled`, their click ignored) from that success until the
  list read after it (the one it started, or the next one when the page was left before
  the answer) has landed or failed, whenever the rows shown were stored before that
  success, the page left and opened again meanwhile included, so a deleted topology is
  never deleted or cloned again from the old list; before a success, and after that
  read, no read of the list holds them (`useReadAfterAction`, issue #1799). \
  Enforced in: `frontend/src/api/topologies.ts` (`useDeleteTopology`, `TOPOLOGY_DELETE_ANSWER_LOST_TEXT`); `frontend/src/pages/TopologyPage.tsx` (`handleDelete`); `frontend/src/pages/TopologyPage.tsx` (`TopologyRow`, `listRead`) \
  Pinned by: `frontend/src/test/removal/removalPages.test.tsx` (`a removal the server takes shows no error and reads the list again`, `%s shows its text while the read it starts is held, then the list is read again`); `frontend/src/test/pages/TopologyPage.test.tsx` (`closes the confirm dialog when the delete mutation fails, as after a success (issue #1782)`); `frontend/src/test/api/topologies.test.tsx` (`useDeleteTopology toasts on failure`, `useDeleteTopology toasts the in-use reason for the structured 409 (#977)`); `frontend/src/test/removal/removalPages.test.tsx` (`after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`); `frontend/src/test/removal/refetchWait.test.tsx` (`a failure reaches the caller while the read it starts is still held`); `frontend/src/test/removal/readAfterAction.test.tsx` (`after a delete the server took, Clone on the deleted row and on the others is held until the read lands`); `frontend/src/test/hooks/useReadAfterAction.test.tsx` (`an unmount and remount while the read is out still holds the old rows, until the read lands`, `the page left while the action was out (no query active at the success): the old rows are held when shown again, until the next read lands`, `a key change before the read lands holds the new key until its data is newer; after the read lands a key change holds nothing`, `the read after a success fails: nothing is held, and a later read that lands replaces the rows, holding nothing`, `before any success, a read (a refetch, another component's invalidation) holds nothing`)
- **TOPO-UILIST-9.** The topologies page is where a sign-in lands (`DEFAULT_AFTER_LOGIN`).
  For an admin or superadmin it asks inventory for one row of the device list and one
  row of the template list (every type) and, only when both answer a paged list with
  `total` 0 and no items, shows one line above the list: `No devices or templates yet.
  For demo data, run make seed in the HERD checkout. For your own gear, add a driver,
  then a template, then a device.`, with `make seed` as code and the last three phrases
  linked to `/admin/drivers`, `/templates`, and `/admin/add-device`. A loading, failed,
  or malformed answer, or any device or template, shows nothing. Any other role, or no
  account loaded, sees nothing new and sends neither request. The topology list's own
  empty line is unchanged. \
  Enforced in: `frontend/src/pages/TopologyPage.tsx` (`EmptyLabNote`, `isAdminRole`); `frontend/src/components/devices/EmptyLabNote.tsx` (`EmptyLabNote`, `answeredEmpty`); `frontend/src/lib/firstRun.ts` (`EMPTY_LAB_TEXT`, `EMPTY_LAB_LEAD`, `EMPTY_LAB_SEED_COMMAND`) \
  Pinned by: `frontend/src/test/pages/TopologyPageEmptyLab.test.tsx` (`a %s on a stack with no devices and no templates reads the note, with its three links`, `an admin reads no note once %s`, `an admin reads no note when the inventory reads fail`, `an admin reads no note when an answer is not a paged list`, `a viewer with role %s reads no note and sends no request for it`)
- **TOPO-UILIST-10.** The bulk confirmation counts what will be deleted and what is
  skipped, and lists the name of each topology it will delete, never an id (issue #2252).
  It is drawn from the selection at every render, so when a read of the list drops a
  selected topology it counts and names again, and when nothing is left to delete, or the
  view changes, it closes; the first keystroke of a new search is such a change. Confirm
  sends only the topologies the dialog names, and only when the list's current answer, for
  the filters, sort, and page applied, still has every one of them; otherwise it sends
  nothing and the dialog stays, naming what is left, to be confirmed again. The
  confirmation of a row's own Delete names the topology whose Delete was pressed, and
  closes when the view changes or a read of the list no longer has that topology.
  Confirm of either acts only while its dialog is open, and both show `Unnamed topology`
  for a blank name. \
  Enforced in: `frontend/src/lib/topologyBulk.ts` (`bulkDeleteDescription`, `allStillListed`); `frontend/src/pages/TopologyPage.tsx` (`BulkDeleteDescription`, `RowDeleteDescription`, `TopologyName`, `runBulkDelete`, `handleDelete`) \
  Pinned by: `frontend/src/test/pages/TopologyPageRowsAnswerFilters.test.tsx` (`names each topology it will delete, not the skipped ones, and shows no id`, `closes at the first keystroke of a search, and stays closed when the answer lands`, `counts and names again when a read of the list drops a topology it named, and closes when none is left`, `Confirm sends nothing for an answer that already lost a named topology, and asks again without it`, `names the topology it deletes, in its own isolate, and shows no id`, `says Unnamed topology for a blank name, never the id`, `closes for good when a read of the list no longer has its topology, and only then`, `a delete answered after a read closed its dialog leaves another row's dialog open`); `frontend/src/test/pages/rowsDuringTypedSearch.test.tsx` (`Confirm of the closed bulk confirmation sends nothing, and of the open one acts`, `its Confirm sends nothing once %s closed it`); `frontend/src/test/lib/topologyBulk.test.ts` (`is true only when the current answer has every topology to delete`, `no current answer has none of them`); `frontend/src/test/pages/TopologyPageListControls.test.tsx` (`the confirmation counts what will be deleted and what is skipped, and Keep aborts`)

**Out of scope.** The shared left filter panel component is
`frontend/src/components/ui/ListFilterPanel.tsx`, specified with the other list pages.

### 8.17 The topology editor

**What it does.** The editor is a canvas: a user drags devices, dynamic placeholders, and
network elements from a palette (or adds them with each card's "Add to canvas" button),
draws lines between them (or connects two selected nodes from the toolbar), sees each line
turn green or red against the real cabling, saves the drawing as a new version, and
reserves it. Every step works from the keyboard alone (issue #1323).

**Surfaces.** `frontend/src/pages/TopologyEditorPage.tsx`,
`frontend/src/components/equipment-browser/EquipmentBrowser.tsx`,
`frontend/src/stores/topologyStore.ts`, `frontend/src/api/inventory.ts`
(`hydrateCanvasNodes`), `frontend/src/components/topology-editor/edges/edgeStatus.ts`,
`frontend/src/lib/canvasAdd.ts`, `frontend/src/lib/canvasPlacement.ts`,
`frontend/src/lib/canvasConnect.ts`, `frontend/src/lib/deviceEmptyState.ts`,
`frontend/src/lib/canvasRenderTypes.ts`, `frontend/src/lib/networkElements.ts`,
`frontend/src/lib/canvasValues.ts`,
`frontend/src/components/topology-editor/canvasTypes.ts`, `frontend/src/index.css`,
`frontend/src/components/topology-editor/TopologyChangedDialog.tsx`,
`frontend/src/lib/topologySaveConflict.ts`;
routes `GET` and `PUT /topologies/{id}`, `POST /pathfind/batch`,
`POST /topologies/{id}/validate`, `POST /templates/from-topology/{id}`.

**Rules.**

- **TOPO-UI-1.** On load, every node with a device id is refreshed from inventory in one
  batch and typed `deviceNode`, also when its device is missing from the answer; a failed
  batch keeps the stored data. A network element node is left as it is, also when it
  carries a stray `data.device` (issue #1653). The batch has a client-side bound,
  `HYDRATION_TIMEOUT_MS` (15 seconds, the refresh call's bound): a batch that has not
  answered by then counts as failed, and its signal is aborted, so a request still in
  flight is cancelled; nothing else between the browser and inventory sets a timeout
  (issue #1659). The wait ends at the bound also when the batch got a 401 and waits on the
  API client's token refresh, which the signal does not reach and which keeps its own
  bound (`REFRESH_TIMEOUT_MS`); when that refresh answers after the bound, the batch's
  retry is never sent. A batch that answers before the bound is used as before. No other
  request takes this bound: the device-list query that reads the same endpoint
  (`useDevicesByIds`) is unbounded. \
  Enforced in: `frontend/src/api/inventory.ts` (`hydrateCanvasNodes`, `HYDRATION_TIMEOUT_MS`, `fetchDevicesByIds`); `frontend/src/api/client.ts` (`withClientTimeout`); `frontend/src/lib/canvasHydration.ts` (`hydrateAndLoadCanvas`) \
  Pinned by: `frontend/src/test/api/inventory.test.tsx` (`fills thin nodes with the fetched name, topology_type, and label`, `sets type 'deviceNode' on a typeless device node so it renders, not as a blank box`, `sets type 'deviceNode' even when the device is omitted (typeless stale node)`, `leaves a network element with a stray data.device untouched: not typed deviceNode, not fetched (issue #1653)`, `bounds the batch at 15 seconds, the refresh call's bound`, `a batch that never answers is aborted at HYDRATION_TIMEOUT_MS and every node keeps its stored data, typed deviceNode`, `a batch that answers just before HYDRATION_TIMEOUT_MS hydrates as usual and is not aborted`, `a batch whose 401 waits on a token refresh that never answers settles at HYDRATION_TIMEOUT_MS with the stored data`, `a token refresh that answers after HYDRATION_TIMEOUT_MS sends no second batch`, `passes the caller's signal to every chunk's request, so aborting it aborts them all (issue #1659)`, `without a signal sends the request exactly as before, with no request config`); `frontend/src/test/lib/canvasHydration.test.ts` (`falls back to loading the original canvas when hydrateCanvasNodes rejects`)
- **TOPO-UI-30.** Every stored canvas the editor puts on screen goes through that one
  load, `hydrateAndLoadCanvas`: the initial load, the live-edit fork load, a plain version
  preview and restore, and the fork history's preview, diff, and restore. It leaves out the
  items of an AI proposal the stored canvas still holds, but not a device the reservation
  holds (TOPO-UI-40). A plain restore
  therefore shows what a reload of the restored topology shows (inventory names,
  statuses, and topology types, every node with a device id typed `deviceNode`), not the
  raw restore answer. A restore whose load resolves after a later preview or an exit
  writes nothing, by the same request token a preview takes, and nor does one that
  resolves after the editor unmounted (TOPO-UI-13). The restore takes a new token when
  its answer arrives, so a preview whose load is still in flight then writes nothing over
  the restored canvas and leaves no preview on screen (issue #1653). None of these loads
  waits on its inventory batch for longer than `HYDRATION_TIMEOUT_MS`: once that bound
  has passed since it sent the batch, it goes on with the stored data (TOPO-UI-1), also
  when the batch never answers or waits on a token refresh after a 401. A load that goes on that way is dropped by the same
  checks as one whose batch answers late: superseded, or after the editor unmounted, it
  writes no canvas (issue #1659). \
  Enforced in: `frontend/src/lib/canvasHydration.ts` (`hydrateAndLoadCanvas`); `frontend/src/pages/TopologyEditorPage.tsx` (`handleRestoreConfirm`, `handlePreviewVersion`, `previewRequestRef`); `frontend/src/hooks/useForkVersionPreview.ts` (`useForkVersionPreview`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.UnsavedChangesCanvas.test.tsx` (`a Restore puts on screen the canvas a reload shows, and leaves the page clean, with no question on Reserve`, `a stored canvas the load rewrote (labels, node type, line status) and React Flow rendered is clean`, `the first load clears Loading canvas... at the bound with every node's stored data, and Save and History work`, `an editor unmounted while its first load waits writes nothing when the bound passes and logs no React error`, `a Restore puts the restored canvas on screen at the bound, toasts once, closes its dialog, and the next dialog offers Restore`, `a Restore cancelled and then superseded by a preview drops its landing at the bound and says so; the preview lands at its own bound`); `frontend/src/test/pages/TopologyEditorPage.preview.test.tsx` (`a Restore loads its canvas through hydrateAndLoadCanvas: the restore answer goes in, the hydrated canvas lands`, `a Restore whose hydration resolves after a later preview writes nothing: the preview stays on screen`, `a preview whose hydration resolves after a Restore answered writes nothing: the restored canvas stays, no preview`, `a Restore whose hydration resolves after the editor unmounted writes nothing to the store`, `previews a version through hydrateAndLoadCanvas: the stored canvas goes in, the hydrated canvas lands in the store as a preview`); `frontend/src/test/hooks/useForkVersionPreview.test.tsx` (`preview loads the fetched version's canvas, ghosted as a preview, hydrated first`, `restoreVersion fetches the version's canvas, calls restore, then loads the restored (hydrated) canvas`, `a preview lands at the bound with the version's stored data`, `a diff lands at the bound with the compared version's stored data`, `a restore loads the restored canvas at the bound and settles`); `frontend/src/test/pages/TopologyEditorPage.CanvasIdentity.test.tsx` (`a fork hydration that resolves after leaving live edit never reaches the next editor`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`with an inventory batch that never answers, the fork loads at the hydration bound with its stored data and Commit is enabled`); `frontend/src/test/pages/TopologyEditorPage.HistoryAndSave.test.tsx` (`the preview lands with the version's stored data once HYDRATION_TIMEOUT_MS passes, not before`); `tests/e2e/test_topology_version_restore_playwright.py` (`test_restore_shows_the_canvas_a_reload_shows_without_a_reload`, `test_a_batch_that_never_answers_holds_the_load_and_a_restore_only_until_the_bound`)
- **TOPO-UI-31.** The load drops React Flow's view state from a stored canvas:
  `hydrateAndLoadCanvas` removes `selected`, `dragging`, `resizing`, `measured`, `width`,
  and `height` from every node and `selected`, `animated`, `style`, and `zIndex` from every
  line, on its fallback branch too, so a row saved before TOPO-UI-32 opens with nothing
  selected. Exit preview puts back the canvas it preserved without that load, so the
  selection the live canvas had comes back (issue #1655). \
  Enforced in: `frontend/src/lib/canvasHydration.ts` (`hydrateAndLoadCanvas`); `frontend/src/lib/canvasPersist.ts` (`withoutViewState`, `stripTransientNodeFields`, `stripTransientEdgeFields`); `frontend/src/pages/TopologyEditorPage.tsx` (`handleExitPreview`) \
  Pinned by: `frontend/src/test/lib/canvasHydration.test.ts` (`drops React Flow's view state from the hydrated canvas before loading it (issue #1655)`, `drops React Flow's view state on the fallback branch too (issue #1655)`); `frontend/src/test/lib/canvasPersist.test.ts` (`withoutViewState: what the load drops from a stored canvas (issue #1655)`); `frontend/src/test/pages/TopologyEditorPage.UnsavedChangesCanvas.test.tsx` (`a stored canvas that holds React Flow's view state opens with nothing selected (issue #1655)`, `Exit preview puts back the selection the live canvas had (the load's view-state drop does not reach it)`); `tests/e2e/test_topology_keyboard_building_playwright.py` (`test_keyboard_only_add_two_devices_connect_and_save`)
- **TOPO-UI-2.** A stored node typed as a device node but with no `data.device` opens
  in the editor: it is not a device node for any editor logic (`isDeviceNode` requires a
  device object), renders as an "Unknown device" box with its handles, and a new
  connection to it is refused with a toast; the validator reports its edges as
  `missing_device` (issue #989). \
  Enforced in: `frontend/src/lib/canvasNodes.ts` (`isDeviceNode`); `frontend/src/components/topology-editor/nodes/DeviceNode.tsx` (`DeviceNode`); `frontend/src/pages/TopologyEditorPage.tsx` (`TopologyEditorPage`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorDeviceLessNode.test.tsx` (`opens the seeded half-wired chain without reaching the error boundary`, `refuses a new connection to the device-less node with a toast instead of throwing`, `selecting, moving, and deleting the node and its edges does not throw`); `frontend/src/test/components/DeviceNode.test.tsx` (`renders an unknown-device placeholder with its handles when data has no device`)
- **TOPO-UI-35.** No string in a stored canvas keeps the editor from drawing it (issue
  #1784). A node or line whose stored `type` is neither one of the editor's own
  (`deviceNode`, `dynamicPlaceholderNode`, `networkElementNode`; `layerEdge`,
  `bundledEdge`) nor one React Flow draws itself is handed to React Flow with no type,
  so it draws as React Flow's default node or line, a name every JavaScript object
  inherits (`constructor`, `toString`, `__proto__`, and the rest) included; the store
  keeps the stored type, and a save sends it back unchanged. A network element whose
  `element_type` is not one of the four draws a generic icon with the stored type as its
  label (`Unknown element` when the type is missing, empty, or not a string), and the
  attach dialog for it shows the same generic icon. A line layer the editor does not
  list draws with the `L2` style (a single line also with the `L2` label; a bundle's
  member row shows the stored text), and a device's unknown topology type with the
  neutral colors (docs/specs/CONVENTIONS.md, Frontend, issue #1772). Cabling stores
  each of these as sent (TOPO-SHAPE-10). \
  Enforced in: `frontend/src/lib/canvasRenderTypes.ts` (`withDrawableType`, `REACT_FLOW_NODE_TYPES`, `REACT_FLOW_EDGE_TYPES`); `frontend/src/components/topology-editor/canvasTypes.ts` (`CANVAS_NODE_TYPES`, `CANVAS_EDGE_TYPES`, `drawableNode`, `drawableEdge`); `frontend/src/lib/networkElements.ts` (`elementIcon`, `elementTypeLabel`, `UNKNOWN_ELEMENT_LABEL`); `frontend/src/components/topology-editor/ElementTypeIcon.tsx` (`ElementTypeIcon`); `frontend/src/components/topology-editor/nodes/NetworkElementNode.tsx` (`NetworkElementNode`); `frontend/src/components/topology-editor/ElementAttachDialog.tsx` (`ElementAttachDialog`); `frontend/src/pages/TopologyEditorPage.tsx` (`TopologyEditorPage`); `frontend/src/components/topology-editor/edges/layerStyles.ts` (`LAYER_STYLES`); `frontend/src/components/topology-editor/nodes/DeviceNode.tsx` (`DeviceNode`) \
  Pinned by: `frontend/src/test/components/unknownCanvasTypes.test.tsx` (`a stored node or edge type the editor does not register draws as React Flow's default (issue #1784)`, `a network element whose stored type the editor does not know (issue #1784)`); `frontend/src/test/pages/TopologyEditorNetworkElements.test.tsx` (`TopologyEditorPage stored node and edge types it does not register (issue #1784)`); `frontend/src/test/components/ElementAttachDialog.test.tsx` (`ElementAttachDialog with an element type it does not know (issue #1784)`); `frontend/src/test/components/inheritedMemberFallbacks.test.tsx` (`lookup tables give their fallback for a key named like an inherited member`)
- **TOPO-UI-36.** No stored canvas value that cabling's check lets through keeps the
  editor from drawing the canvas (issue #1784). Cabling refuses, on write and on read
  (TOPO-SHAPE-1, TOPO-SHAPE-6), a node's `data`, `data.device`, or `data.element` that
  is not an object and a label, device field, element field, or line field it names that
  is not a string. What reaches the editor from cabling is null or no value at each of
  those parts, any value at a part of `data` it does not name (a placeholder's
  `templateId`, `templateName`, `templateIcon`, and `count`, an element's `attrs`, a
  line's `members`, `status`, `pathHopCount`, and `serverInvalidReason`, `isProposal`),
  and any value at a top-level node or line field React Flow reads (`position`,
  `style`, `handles`, a line's `label`, and the rest). Each node or line component, and
  each page helper that names a node, reads a stored part through `canvasRecord` (an
  object that is not a list as itself, anything else as an empty object) or
  `canvasText` (a string as itself, a finite number or a boolean as its text, anything
  else as a fallback). A node with no `data` draws as its kind holding nothing: an
  element as one of unknown type (the generic icon, `Unknown element`) named `Unnamed
  element`, a placeholder named `Unknown template` with an empty count, and a device
  node as the unknown device of TOPO-UI-2. A placeholder's stored count that is not a
  finite number (a numeric string, NaN, an infinity, null, a boolean, a list, or an
  object) draws an empty count input, and its stored template name that is not a
  string, a finite number, or a boolean draws as `Unknown template` (a finite number
  or a boolean as its text). An element label, a device name, or a
  placeholder's template name with no text draws as `Unnamed element`, `Unnamed
  device`, or `Unknown template`; a device's template name, topology type, or status
  with no text draws empty; a placeholder icon that is not a non-empty string draws the
  plain box; a single line's port name that is not a string is not drawn, and a hop
  count with no text shows as `0 hops`; a bundled line's `members` that is not a list
  draws as no members, a member that is not an object as one with no data, a member's
  layer or port name with no text as `L2` or `?`, and each member's row is keyed by its
  index and its id, so members with no id or with the same id each draw. React Flow is handed a
  copy of a node whose `position` is not an object with a finite `x` and `y` placed at
  `{x: 0, y: 0}`, and with a present `style` that is not an object, `handles` that is
  not a list, `extent` that is neither `parent` nor two pairs of finite numbers,
  `origin` that is not a pair of finite numbers, or `width`, `height`, `initialWidth`,
  or `initialHeight` that is not a finite number left out (`withDrawableNodeFields`),
  and a copy of a line with a present `label` that is not a string, `style`,
  `labelStyle`, or `labelBgStyle` that is not an object, or `labelBgPadding` that is not
  a pair of finite numbers left out (`withDrawableEdgeFields`); a node or line with
  none of these is handed over as the same object. The page reads a stored position the
  same way (`canvasPosition`) where it places a node added with the Add button and picks
  the handles of a Connect selected line. The fallbacks for a wrong type at a part
  cabling names (an object, a list, a number, or a boolean as `data`, a label, or a
  name) are a second line behind that check: no canvas the editor loads from cabling
  holds one. Such a label or name draws as the fallback above (a finite number or a
  boolean as its text), and any node whose `data.label` is an object or a list is
  handed to React Flow with an empty label (`withDrawableLabel`). The page names each
  node as the canvas draws it (`nodeDisplayName`): the accessible name of TOPO-UI-17,
  the names the attach and wiring dialogs show, the Routing panel's heading, and each
  device's name in the fork save toast. The routing problems, the fork history, and the
  version diff name a node by its stored `data.label`, then its device's name or its
  element's label, each only when it is text and not blank, then in words, never by its
  id (issue #2152): `Unnamed device`, `Unnamed element`, or `Unknown device` for a node
  that is not on the canvas (`canvasNodeLabel`). The fork history and the version diff
  name a line by its stored layer and port names, which cabling holds to text or null. A rename of an element
  writes the trimmed draft only when it is not empty and differs from the text of the
  stored label, keeps every other stored value of the node, its `data`, and its
  element, and over a stored `data` or `data.element` that is not an object writes an
  element holding the new label. A placeholder whose template id is not a string or
  whose count is not a finite number is left out of the reservation prefill. Only what
  is drawn changes: the store keeps each stored value, and a save sends it as it sends
  any other (TOPO-UI-7, TOPO-UI-32), React Flow's view fields aside, which the load
  drops (TOPO-UI-1). Not covered: React Flow draws a node's or line's `ariaRole` and
  `domAttributes`, and a line's `interactionWidth` and `labelBgBorderRadius`, as
  stored, and React logs a development warning for some values (measured with React
  Flow 13.0.3: a boolean `ariaRole`, `interactionWidth`, or `labelBgBorderRadius`, and
  a string `domAttributes`); none of them fails the render. \
  Enforced in: `frontend/src/lib/canvasValues.ts` (`canvasRecord`, `canvasText`, `canvasPosition`, `UNNAMED_DEVICE_LABEL`, `UNNAMED_ELEMENT_LABEL`, `UNKNOWN_TEMPLATE_LABEL`); `frontend/src/lib/canvasRenderTypes.ts` (`withDrawableLabel`, `withDrawableNodeFields`, `withDrawableEdgeFields`, `NODE_FIELD_CHECKS`, `EDGE_FIELD_CHECKS`); `frontend/src/components/topology-editor/canvasTypes.ts` (`drawableNode`, `drawableEdge`); `frontend/src/components/topology-editor/nodes/NetworkElementNode.tsx` (`NetworkElementNode`); `frontend/src/components/topology-editor/nodes/DynamicPlaceholderNode.tsx` (`DynamicPlaceholderNode`); `frontend/src/components/topology-editor/nodes/DeviceNode.tsx` (`DeviceNode`); `frontend/src/components/topology-editor/edges/LayerEdge.tsx` (`LayerEdge`); `frontend/src/components/topology-editor/edges/BundledEdge.tsx` (`BundledEdge`); `frontend/src/components/topology-editor/edges/edgeStatus.ts` (`resolveEdgeStroke`); `frontend/src/components/topology-editor/RoutingPanel.tsx` (`RoutingPanel`); `frontend/src/lib/canvasConnect.ts` (`nodeDisplayName`, `facingHandles`); `frontend/src/lib/canvasPlacement.ts` (`findFreeCanvasPosition`); `frontend/src/lib/canvasNodes.ts` (`canvasNodeLabel`); `frontend/src/stores/topologyStore.ts` (`useTopologyStore`); `frontend/src/pages/TopologyEditorPage.tsx` (`TopologyEditorPage`) \
  Pinned by: `frontend/src/test/components/unknownCanvasTypes.test.tsx` (`a stored node of any shape draws (issue #1784)`, `a stored line of any shape draws (issue #1784)`, `withDrawableLabel (issue #1784)`, `what each node and line type draws with no data or a null name (issue #1784)`, `what a placeholder draws for each stored count and template name (issue #1784)`, `renaming a network element (issue #1784)`, `a stored top-level node or line field React Flow reads (issue #1784)`, `withDrawableNodeFields and withDrawableEdgeFields (issue #1784)`); `frontend/src/test/lib/canvasValues.test.ts` (`canvasRecord`, `canvasText`, `canvasPosition`); `frontend/src/test/pages/TopologyEditorNetworkElements.test.tsx` (`TopologyEditorPage stored nodes and lines of any shape (issue #1784)`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`the save toast names each device as the canvas draws it, one stored with no name included (issue #1784)`); `frontend/src/test/pages/TopologyEditorPage.L3Routing.test.tsx` (`the Routing panel names a device stored with no name as the canvas draws it (issue #1784)`, `marks a node with a blocking route problem and hands React Flow a usable copy of its stored fields (issue #1784)`); `frontend/src/test/components/RoutingPanel.test.tsx` (`RoutingPanel names the device as the canvas draws it (issue #1784)`); `frontend/src/test/pages/TopologyEditorPage.HistoryAndSave.test.tsx` (`TopologyEditorPage reservation prefill from stored placeholders (issue #1784)`); `frontend/src/test/stores/topologyStore.test.ts` (`setNetworkElementLabel keeps every other stored value of the node, its data, and its element (issue #1784)`); `frontend/src/test/lib/canvasPlacement.test.ts` (`findFreeCanvasPosition over a stored position React Flow cannot use (issue #1784)`); `frontend/src/test/lib/canvasConnect.test.ts` (`nodeDisplayName reads a stored node of any shape`, `facingHandles (issue #1323: a Connect selected line joins facing sides)`); `frontend/src/test/lib/canvasNodes.test.ts` (`canvasNodeLabel reads only text`)
- **TOPO-UI-3.** The palette lists only `dut_only` devices, hides devices already on the
  canvas, can hide exclusive `RESERVED` devices, refuses to drag an unavailable device,
  and offers dynamic templates and the four network element types as separate sections. In
  live edit, for an admin or superadmin on another user's `ACTIVE` reservation, it marks
  each device the draft's autosave and Commit would be refused for because the
  reservation's owner cannot see it (`reservations.md`, RES-FORK-4, RES-PATCH-7, issue
  #2169): one that is not on the reservation and is outside the ids of RES-PATCH-16's
  answer. A marked card starts no drag and its title is
  `<owner_name> cannot see this device` (`The owner cannot see this device` for an empty
  or blank name, never any part of an id), before any `Not available: <status>`. Marking
  hides no card. While the answer is loading nothing is marked and nothing is said; after
  the read failed nothing is marked and the line `Could not check which devices
  <owner_name> can see. The save checks it.` stands above the list. The marks are as of
  the last read, as in Edit Resources (RES-PATCH-14). Outside live edit, for the
  owner, and on a reservation that is not `ACTIVE` or `PENDING`, nothing is read, marked,
  or said. \
  Enforced in: `frontend/src/components/equipment-browser/EquipmentBrowser.tsx` (`EquipmentBrowser`); `frontend/src/lib/ownerDeviceAccess.ts` (`ownerDeviceAccess`, `ownerCannotSeeText`); `frontend/src/hooks/useOwnerDeviceAccess.ts` (`useOwnerDeviceAccess`); `frontend/src/pages/TopologyEditorPage.tsx` (`ownerAccess`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorOwnerDeviceAccess.test.tsx` (`marks for an %s exactly the devices the owner cannot see and the reservation does not hold`, `marks nothing when the owner is an admin`, `%s asks nothing and marks nothing`); `frontend/src/test/components/EquipmentBrowser.test.tsx` (`marks exactly the devices outside the answer that are not on the reservation`, `starts no drag of a marked card, and says why on it`, `while the answer is %s, marks nothing, and shows the line only for a failure`, `marks nothing and shows no line when nothing is judged, or outside live edit`, `excludes devices already placed on the canvas`, `hides exclusive reserved devices when the show-reserved toggle is off`, `refuses to start a drag for an unavailable device card`, `renders dynamic templates in their own section as drag sources`, `drags a card with the application/herd-network-element MIME carrying element_type and a default label`)
- **TOPO-UI-4.** Dropping a device already on the canvas adds nothing; a dynamic template
  adds one placeholder per template (a re-drop is a no-op, and none in live edit); a
  network element always adds a new node with a fresh element id. A drop places its node
  exactly at the pointer, even onto another node (only an "Add to canvas" press searches
  for a free slot), and a template re-drop toasts nothing. A drop during a plain
  topology's version preview adds nothing, as on a read-only canvas. A drop and an "Add to
  canvas" press go through the same placement function (TOPO-UI-15), which also refuses a
  device the palette marks for the reservation's owner (TOPO-UI-3, issue #2169), with the
  toast `<owner_name> cannot see this device`, so a drag begun before the answer came, or
  in another window, places nothing. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`onDrop`, `placeCanvasItem`, `isPaletteLocked`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorOwnerDeviceAccess.test.tsx` (`refuses a drop of a marked device with the reason, and takes the others`, `while %s, takes every device, and shows the line only after a failure`); `frontend/src/test/pages/TopologyEditorPage.ElementAttachAndDrop.test.tsx` (`dropping a device creates a deviceNode at the drop position`, `a device dropped onto an occupied spot still lands exactly on the pointer`, `dropping a device already on the canvas is a no-op (no duplicate node)`); `frontend/src/test/pages/TopologyEditorPage.KeyboardBuilding.test.tsx` (`a version preview withdraws Add to canvas and Connect selected and refuses a drop; Exit preview brings all three back`); `frontend/src/test/pages/TopologyEditorDynamicPlaceholders.test.tsx` (`dropping a dynamic template creates one placeholder with count 1; re-dropping the same template is a no-op`); `frontend/src/test/pages/TopologyEditorNetworkElements.test.tsx` (`dropping a network element creates a networkElementNode with a fresh client-minted UUID element id`, `allows multiple elements of the same type, unlike the one-placeholder-per-template rule`)
- **TOPO-UI-5.** A line is refused with a toast when either end is a dynamic placeholder or
  a dynamic instance (TOPO-INST-6), when both ends are network elements, or when two devices
  differ in topology type; a device-to-element line opens the attach dialog instead of the
  wiring dialog. One function holds these refusals, shared with "Connect selected"
  (TOPO-UI-16). \
  Enforced in: `frontend/src/hooks/useLineRefusals.ts` (`useLineRefusals`); `frontend/src/pages/TopologyEditorPage.tsx` (`handleConnect`); `frontend/src/lib/canvasConnect.ts` (`connectionRefusal`) \
  Pinned by: `frontend/src/test/hooks/useLineRefusals.test.ts` (`is refused with the reason, %s to %s`, `is taken between two devices of one type and from a device to an element, in silence`); `frontend/src/test/pages/TopologyEditorDynamicPlaceholders.test.tsx` (`refuses a connection to a placeholder with a toast and creates no edge`); `frontend/src/test/pages/TopologyEditorNetworkElements.test.tsx` (`isValidConnection refuses element-to-element with the exact toast text and creates no edge`, `connecting a device to an element opens ElementAttachDialog with the right device and element props`); `frontend/src/test/pages/TopologyEditorPage.HistoryAndSave.test.tsx` (`refuses connecting two devices of different topology types with the exact toast text`)
- **TOPO-UI-6.** A line shows red `uncabled port` when a chosen port has no cable, red
  `no path` when the batch pathfind finds none, and green with the hop count otherwise;
  pairs beyond 2000 go in sequential batches. \
  Enforced in: `frontend/src/components/topology-editor/edges/edgeStatus.ts` (`resolveEdgeStroke`); `frontend/src/api/connections.ts` (`usePathfindPairs`, `PATHFIND_BATCH_LIMIT`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.HistoryAndSave.test.tsx` (`reconciles pathValid and hopCount from a pathfind response onto matching edges`); `frontend/src/test/api/connections.test.tsx` (`usePathfindPairs issues ONE batch request and maps results by pair`, `usePathfindPairs splits pair lists beyond the batch cap into chunks`)
- **TOPO-UI-7.** Save sends the canvas without dynamic placeholders (the toast says so
  when there were some), without an AI proposal under review (TOPO-UI-39), and with
  network elements kept. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`handleSave`, `persistableCanvas`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorDynamicPlaceholders.test.tsx` (`saving the parent topology excludes placeholder nodes from canvas_data`, `saving without placeholders keeps the plain success toast`); `frontend/src/test/pages/TopologyEditorNetworkElements.test.tsx` (`persistableCanvas KEEPS network element nodes and their edges (the placeholder-opposite rule)`)
- **TOPO-UI-32.** The canvas a plain Save, a fork save, and the fork autosave send carries
  no React Flow view state: no `selected`, `dragging`, `resizing`, `measured`, `width`, or
  `height` on a node and no `selected`, `animated`, `style`, or `zIndex` on a line,
  whatever the user selected, dragged, or React Flow measured before. Two canvases that
  differ only in view state are sent byte-equal, so a Save after only selecting, a drag
  that ends exactly where it began, or a re-measure sends what the Save before it sent
  (unless the path check answered differently in between), and cabling appends no version
  for it (TOPO-TVER-1). A Save sends each device's fields as inventory answered the load
  that put the canvas on screen (its name and status among them) and each line's path
  status as the path check last answered; cabling leaves those, the layer tool, a
  `viewport`, a `type` the load gave a device node, and React Flow's view state out when it
  judges whether the canvas changed (TOPO-STRIP-4, issue #1658). So a Save that changed
  nothing on the canvas appends no version and takes no edit lock, also after a device was
  renamed or changed status in inventory, after a line's path status changed, on a canvas
  an API create, an import, or a raw PUT wrote, and on one saved from the editor before
  this rule with `measured` on its nodes; the stored canvas then takes the fields it sent. \
  Enforced in: `frontend/src/lib/canvasPersist.ts` (`persistableCanvasOf`, `stripTransientNodeFields`, `stripTransientEdgeFields`, `NODE_VIEW_FIELDS`, `EDGE_VIEW_FIELDS`); `frontend/src/pages/TopologyEditorPage.tsx` (`persistableCanvas`, `strippedEdges`) \
  Pinned by: `frontend/src/test/lib/canvasPersist.test.ts` (`stripTransientNodeFields (issue #1655)`, `stripTransientEdgeFields`, `persistableCanvasOf: the canvas a Save sends (issue #1655)`); `frontend/src/test/pages/TopologyEditorPage.UnsavedChangesCanvas.test.tsx` (`a Save sends no React Flow view field on any node or line, and the saved canvas reads clean when opened again (issue #1655)`, `a Save after only selecting, dragging a node back, and a re-measure sends the same canvas as the Save before it (issue #1655)`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`the fork autosave and the fork save send no React Flow view field on a node or a line (issue #1655)`); `tests/e2e/test_topology_version_restore_playwright.py` (`test_a_save_that_only_follows_a_selection_appends_no_version`); `tests/e2e/test_topology_keyboard_building_playwright.py` (`test_keyboard_only_add_two_devices_connect_and_save`)
- **TOPO-UI-8.** After a save, when the canvas carries routing intent, the editor
  validates and toasts the blocking problems only, as
  `Routing intent has <N> problems: <label>, <label>, <label>` (`problem` for one), N
  counting every blocking problem and the list naming the first three; with no intent it
  does not validate. Each problem is labelled `<device>[<index>] <reason>`, the device's
  name through `isolated` (`containedText` of it between U+2068 and U+2069; CONVENTIONS,
  Toasts), and the toast takes `BREAK_ANYWHERE_CLASS` (issue #1854). The Save is done
  without waiting for this check, whose answer says and marks nothing once a newer Save
  was stored or a Restore or Reload replaced the canvas (issue #2343). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`saveNaming`, `checkSavedRoutes`); `frontend/src/lib/l3.ts` (`routeProblemLabel`); `frontend/src/lib/operatorText.ts` (`isolated`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.L3Routing.test.tsx` (`does not call validate after a save when the canvas carries no data.l3`, `calls validate after a save when the canvas carries data.l3, and toasts the problem count with device[index] reason labels`, `does not toast an error or mark the badge invalid for a duplicate-only validate result`, `keeps the badge while a later check fails, naming an inventory outage, and drops it with the last route`, `names the first three problems of four and counts all four in the toast (issue #1854)`, `the problem toast holds a device name with a stray U+2069, an open isolate, or a separator inside its isolate (issue #1854)`); `frontend/src/test/lib/l3.test.ts` (`holds a device name with %s inside its isolate, the label around it exact (issue #1854)`); `frontend/src/test/pages/TopologyEditorReserveAsks.test.tsx` (`a route check answered after its canvas was replaced says nothing: %s`, `of two saves whose route checks are both out, only the newer one's answer counts, once: the older %s`, `Save and reserve does not wait for the check of the saved routes, which still names a bad one`)
- **TOPO-UI-9.** Reserve is enabled for a canvas with devices or placeholders and
  disabled while any line is invalid; it sends placeholders as dynamic requests, count
  per template. An AI proposal under review counts for none of it (TOPO-UI-39). While a
  version is previewed it is not available (TOPO-UI-41), and its count, its devices, and
  its dynamic requests are the person's own canvas's, never the version's, also in a
  reservation dialog opened before the version landed (issue #2242). \
  A booking takes its devices from the form and its lines and routes from the topology as
  stored (RES-TOPO-1, TOPO-FORK-2), so the form opens at once only when the person's
  canvas (`persistableCanvas`) and the stored one give the same booking (issue #2343). One
  comparison decides, `bookingDiffers`: the devices, each id once, whatever node holds it,
  a network element that carries one included, since the server counts it (issue #1005);
  the lines, each as often as it is drawn, by the device or network element at each end,
  the port named on each, and the layer, whichever way round the line was drawn; and the
  distinct routes of each device. The wiring does not read the layer, but the
  reservation's drawing shows it. The order of the lines and the way round one was drawn
  are not compared, though the cables chosen under a line can depend on them
  (TOPO-PCHOICE-1, TOPO-PCHOICE-4); the reservation gets the stored canvas's. Nothing else
  counts: a moved node, a renamed network element or one with no line, a dynamic
  placeholder, a proposal under review, a selection, the selected layer. A stored device
  still marked as proposed counts, since the server counts it and the load leaves it off
  the canvas (TOPO-UI-40). \
  When they differ, Reserve Topology asks first and nothing is sent until it is answered:
  `Save before you reserve?`, `The canvas on screen is not the saved topology. A
  reservation gets the devices, lines, and routes of the saved one.`, with `Save and
  reserve` and `Keep editing`. Save and reserve is a plain Save (TOPO-UI-37), then the
  form, which does not wait for the check of the saved routes (TOPO-UI-8); when a Save
  already out has settled the difference, it sends none. A save that fails opens no form
  and says why; one refused because the topology changed opens that dialog instead. A
  person who may not save the topology (TOPO-EDIT-1) is asked `You cannot save this
  topology`, `The canvas on screen is not the saved topology, and a reservation gets the
  devices, lines, and routes of the saved one. Only the person who created this topology
  or an admin can save it. Clone it to keep this canvas as a topology of your own, then
  reserve the clone.`, with `Clone topology` and `Keep editing`. `To reserve the saved one
  instead, reload the page first.` follows unless the saved canvas this page last read
  shows that a reload would not help (`reloadHelps`, `isReservableAsSaved`): it holds no
  device, a line of it is stored with no path or on an uncabled port, as the lines that
  disable Reserve are, or the load or the form leaves out something of it that the server
  counts, as a device still marked as proposed or one a network element carries. Clone
  topology clones it as `<name> (copy)`, the name cut so that the whole is at most 100
  characters, saves the canvas on screen in the clone with the version description typed,
  if any, and opens the clone.
  When that save is refused, or got no usable answer and was not found stored
  (TOPO-UI-42), the editor stays, and a message that stays until dismissed names
  the clone and says that it holds either that canvas or the topology as last saved, since
  a save whose answer was lost can still be stored; pressing Clone topology again makes
  another clone. While the account is not read yet the save is offered, and cabling judges
  it. \
  Create reads the topology again before it books: when it no longer gives the booking on
  screen the form closes and the question is asked, and when it cannot be read, is
  gone, or is answered with no topology (`isTopologyAnswer`), nothing is booked, the form stays, and a toast reads `Nothing was reserved,
  because the saved topology could not be read. Try again.` Cancel while that read is out
  books nothing, and its answer then says and changes nothing. The booking names the
  revision that was read, so a write after the read refuses it (TOPO-UI-43). The drawing
  and the lines are those of the topology booked when the reservation starts at once, and
  of the topology as stored at its start when it starts later (RES-TOPO-9). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`allDeviceIds`, `dynamicPrefill`, `heldByVersion`, `canvasIsBookable`, `maySaveTopology`, `handleSaveAndReserve`, `reloadHelps`, `handleCloneToReserve`, `savedTopologyIsBookable`); `frontend/src/hooks/useSavedTopologyCheck.ts` (`useSavedTopologyCheck`); `frontend/src/lib/bookedCanvas.ts` (`bookingDiffers`, `isReservableAsSaved`); `frontend/src/lib/reserveQuestion.ts` (`SAVE_TO_RESERVE_TEXT`, `CLONE_TO_RESERVE_TEXT`, `RELOAD_TO_RESERVE_TEXT`, `SAVED_TOPOLOGY_UNREAD_TEXT`, `cloneNameOf`, `clonedToReserveText`, `clonedWithoutCanvasText`); `frontend/src/components/topology-editor/ReserveQuestionDialog.tsx` (`ReserveQuestionDialog`); `frontend/src/components/reservations/CreateReservationModal.tsx` (`beforeCreate`) \
  Pinned by: `frontend/src/test/lib/bookedCanvas.test.ts` (`bookingDiffers: a booking would hold something else (issue #2343)`, `bookingDiffers: a booking would hold the same`, `isReservableAsSaved: the topology, read again, can be reserved with no save (issue #2343)`); `frontend/src/test/lib/canvasLoadComparisons.test.ts` (`a stored canvas and its loaded form read as the same canvas (issue #1653)`); `frontend/src/test/lib/reserveQuestion.test.ts` (`names %s so that cabling takes it`, `says what the clone holds, with the name isolated, and which planned instances it does not`); `frontend/src/test/pages/TopologyEditorReserveAsks.test.tsx` (`Reserve Topology asks before it books a canvas that is not the saved one (issue #2343)`, `Save and reserve stores the canvas, then opens the form, which books what was stored`, `Save and reserve does not wait for the check of the saved routes, which still names a bad one`, `a save that fails (%s) says why, opens no form, and books nothing`, `a save refused because the topology changed opens that dialog, not the form`, `a Save already out when the question opens settles it: no second save is sent`, `planned instances are kept through Save and reserve`, `a stored device still marked as proposed, which the load leaves off the canvas, is asked about`, `Create reads the topology again, books nothing, and asks`, `a save elsewhere that only moved a node does not stop the booking`, `a topology that cannot be read (%s) books nothing, says so, and keeps the form`, `Cancel while the topology is read again books nothing and asks nothing`, `a read that fails after Cancel says nothing`, `a read answered after Cancel does not replace the topology saved from here since`, `is told so and offered Clone, never a save; the clone holds the canvas on screen and opens`, `is asked when only the owner changed the topology, and told how to reserve it as saved`, `is not told to reload when that would not help: the saved topology %s`, `is told to reload when the only line with no path is a proposed one, which the load leaves out`, `the clone opens with a message that names it: with an edit %s`, `a person who left the editor while the clone was being saved is not taken to it`, `reserves an unchanged canvas with no question`, `an %s may save it, and is asked to`, `a clone that fails says why and changes nothing`, `a clone whose save failed is named once, with what it may hold, and the canvas stays: %s`, `a person who left the editor before the clone's save failed is told of the clone, not of a page they left`); `frontend/src/test/components/CreateReservationModal.test.tsx` (`waits for it, asks once for two presses, and then books once`, `books nothing when it answers null, and may be pressed again`, `books nothing when the dialog is gone before it answers`); `tests/e2e/test_reserve_books_the_saved_canvas_playwright.py` (`test_a_device_added_and_not_saved_is_saved_before_it_is_booked`, `test_a_topology_saved_elsewhere_while_the_form_is_open_is_not_booked`, `test_a_person_who_may_not_save_is_offered_a_clone_of_the_canvas_on_screen`); `frontend/src/test/pages/TopologyEditorPage.UnsavedChangesCanvas.test.tsx` (`Reserve in the window asks, and with the restored canvas on screen opens the form and saves nothing`, `Save and reserve in the window opens no form once the restored canvas landed before the save was answered`); `frontend/src/test/pages/TopologyEditorVersionViewWrites.test.tsx` (`Reserve, Save, and Save as Template say why, keep focus, and do nothing until Exit`, `a reservation dialog opened before the version lands books the person's devices and planned instances`); `tests/e2e/test_version_view_writes_playwright.py` (`test_reserve_during_a_preview_books_nothing_and_after_exit_the_persons_canvas`); `frontend/src/test/pages/TopologyEditorDynamicPlaceholders.test.tsx` (`enables Reserve for a placeholder-only canvas (dynamic-only booking)`, `reserving sends device_ids plus dynamic_requests expanded count-per-template`)
- **TOPO-UI-10.** Save as Template sends the topology id and name; a failure shows the
  server's detail and keeps the dialog open. \
  Enforced in: `frontend/src/api/topologyTemplates.ts` (`useCreateTemplateFromTopology`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.HistoryAndSave.test.tsx` (`submitting creates a template, closes the modal, and clears the name field`, `a failed submit shows the server's detail message and keeps the modal open`)
- **TOPO-UI-22.** A successful Save as Template closes the dialog and shows a success
  toast reading `Template "<name>" saved.` (the trimmed name sent) with a `View topology
  templates` link to `/topology-templates`, for 6 seconds instead of the 2-second default.
  The link in the toast is a pointer convenience: the toaster sits before the page in tab
  order and pauses only while hovered, so a keyboard user cannot count on reaching it; the
  `Topology templates` link in the Topologies page header (TOPO-UI-23) is the path every
  user has. The templates page cannot address one template, and the list's newest-first
  order (TOPO-TMPL-1) puts the new one first. A refused save toasts nothing and keeps its
  text inside the dialog (TOPO-UI-10, TOPO-TMPL-10) (issue #1328). The name in the toast
  goes through `isolated` (`containedText` of it between U+2068 and U+2069; CONVENTIONS,
  Toasts), and the toast takes `BREAK_ANYWHERE_CLASS` (issue #1854). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`TemplateSavedToast`, `TEMPLATE_SAVED_TOAST_MS`); `frontend/src/components/topology-editor/TemplateSavedToast.tsx` (`TemplateSavedToast`); `frontend/src/lib/topologyTemplateLinks.ts` (`templateSavedText`, `VIEW_TOPOLOGY_TEMPLATES_LABEL`, `TEMPLATE_SAVED_TOAST_MS`); `frontend/src/lib/operatorText.ts` (`isolated`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.HistoryAndSave.test.tsx` (`a successful save toasts the template's name with a link to the topology templates page (issue #1328)`, `a failed submit shows the server's detail message and keeps the modal open`); `tests/e2e/test_topology_templates_ui.py` (`test_save_as_template_toast_leads_to_the_new_template_and_back`); `frontend/src/test/pages/TopologyEditorPage.HistoryAndSave.test.tsx` (`the saved toast holds a name with a stray U+2069, an open isolate, or a separator inside its isolate (issue #1854)`)
- **TOPO-UI-11.** A version restore refused for live reservations shows the blocking
  list instead of restoring. A restore that succeeds loads its canvas as TOPO-UI-30 says.
  From the dialog's Restore click until the restore's canvas load has finished or the
  restore has failed, the dialog's button reads `Restoring...` and is disabled, also in a
  dialog closed and opened again in that time, and a second confirm sends no second
  restore, also one that lands before the dialog re-renders. The restore's canvas load
  sends its inventory batch as the answer is handled and waits on it for at most
  `HYDRATION_TIMEOUT_MS` (TOPO-UI-1), so the window ends when that bound has passed,
  also when the batch never answers. Cancel and Escape still close the dialog; the restore already sent
  carries on and, once it succeeds, loads its canvas as TOPO-UI-30 says and toasts (issue
  #1653). A restore's outcome changes only the dialog it was confirmed in (issue #1659):
  once that dialog is closed (Cancel, Escape, or the editor unmounting), a refusal for live reservations is a toast, `Restore of vN
  refused: the topology is in use by K active reservations` (`reservation` for one), and a
  dialog open by then, for any version, lists nothing; a success closes no dialog opened
  since, which then offers Restore. The success toast reads `Restored vN` only when the
  restored canvas went on screen (or the editor unmounted first, when no canvas is on
  screen to contradict it); a restore whose load was dropped as superseded (TOPO-UI-30)
  says `Restored vN, but View or Exit preview was clicked before its canvas loaded; the
  canvas on screen is not the restored one` (it names the click, as a View whose version
  fetch then fails supersedes it too and opens nothing), and one whose answer carries no canvas loads nothing, ends no
  preview, keeps the canvas kept for Exit, and says `Restored vN, which has no canvas; the
  canvas on screen was not changed`. A restore with no usable answer (no answer, an
  unreadable one, a JSON answer that is not a topology: no string `id`, no whole-number
  `revision`, or a `canvas_data` missing or neither an object nor null; a 5xx, a gateway 502, 503, or 504; the
  route refuses only with a 4xx before it writes) may have been stored, so the editor
  reads the topology and the restored version again, the dialog reading `Restoring...`
  until both reads are done, and the version list is read again too (issue #1813). The
  reads and their judgment are the Save's too (`judgeLostTopologyWrite`, TOPO-UI-42). When
  the stored canvas is the version's, both null included, it is handled as a restore's
  answer would be, with the toasts above. When it is not, the restore was not stored
  when the topology was read, but it may still be: the read can land before cabling
  commits a restore it is still working on, or after another writer replaced the
  restored canvas. A toast that stays until dismissed (CONVENTIONS, Toasts; issue
  #1887) says only that, `Restore of vN was not stored when the
  topology was read again, and it may still be applied. The canvas on screen was not
  changed; if the restore is applied, Save will say the topology changed instead of
  replacing it. Open History again to check the version list before restoring vN
  again.`, the canvas and the dialog stay, and the dialog offers Restore again (a
  second Restore of a restore that was applied after all appends a second version).
  When either read fails, the topology read is no topology, or the two take longer than
  `LOST_WRITE_READ_TIMEOUT_MS` (15 seconds), a toast
  that stays until dismissed reads `No usable answer came back, so vN may have been
  restored, and the topology could not be read again. The canvas on screen was not
  changed; if the restore went through, Save will say the topology changed.`, and the
  next Save names the revision the canvas on screen was read at, which cabling refuses if
  the restore was stored (TOPO-UI-37). A restored canvas that lands sets that revision to
  the stored one; one that does not land leaves it. The dialog's offer to restore the topology's name too
  names the stored name in a `<bdi>` holding `containedText` of it and broken anywhere
  (`BREAK_ANYWHERE_CLASS`; CONVENTIONS, Toasts); that label still names the checkbox
  (issue #1854). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`handleRestoreConfirm`, `landRestoredTopology`, `recheckLostRestore`, `toastRestoreLanding`, `restoreLoading`, `restoreLoadingRef`, `restoreDialogRef`, `openRestoreDialog`, `closeRestoreDialog`); `frontend/src/api/topologies.ts` (`useRestoreVersion`, `isTopologyAnswer`, `judgeLostTopologyWrite`, `LOST_WRITE_READ_TIMEOUT_MS`); `frontend/src/lib/topologySaveConflict.ts` (`restoreNotTakenText`, `restoreAnswerLostText`, `isStoredCanvas`); `frontend/src/lib/toastUntilDismissed.ts` (`toastErrorUntilDismissed`); `frontend/src/api/inventory.ts` (`HYDRATION_TIMEOUT_MS`); `frontend/src/components/topology-editor/RestoreConfirmDialog.tsx` (`RestoreConfirmDialog`); `frontend/src/lib/operatorText.ts` (`containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.HistoryAndSave.test.tsx` (`Restore blocked by active reservations (409) surfaces the blocking list instead of restoring`, `Restore succeeds: loads the returned canvas, shows a success toast, and clears the restore target`, `a refusal with no dialog open is one toast naming the version and the reservation count`, `a refusal with the dialog opened again for the same version is a toast too, and that dialog lists nothing it was not refused`, `a refusal with a dialog open for another version is a toast, and that dialog stays as it was`, `a success with a dialog open for another version leaves that dialog open, now offering Restore`, `a success with the dialog opened again for the same version leaves that dialog open, now offering Restore`, `a success with no dialog open restores and toasts, and opens no dialog`, `a refusal in the dialog it was confirmed in lists the reservations there and shows no toast`, `a refusal that answers after the editor unmounted, with its dialog still open, is one toast`, `keeps the preview on screen and its Exit puts back the live canvas, and the toast says nothing was loaded`, `after %s, a stored restore goes on screen as a success would, and the next Save names its revision`, `after %s, a restore that was not stored says so, keeps the canvas, and the next Save names the revision read before`, `until the reads after a lost answer are done, the dialog reads Restoring... and sends no second restore`, `when the reads after a lost answer fail too, it says the restore may have happened, until dismissed, and keeps the canvas`, `when the topology read again is no topology, it says the restore may have happened`, `a read of the topology already out when the restore is sent does not judge it`, `a restore found stored reads clean from the topology that was read, not only once it is read once more`, `a refusal with no text of its own (a 4xx before the write) shows the fallback and reads nothing again`, `after a lost answer the version list is read again`, `after a lost answer, a restore of a version with no canvas is judged by the stored canvas (%s)`); `frontend/src/test/pages/TopologyEditorPage.UnsavedChangesCanvas.test.tsx` (`until the restored canvas is on screen the dialog reads Restoring... and is disabled, and no second click sends a second restore`, `Cancel or Escape in the window closes the dialog, a dialog opened again still reads Restoring..., and once the canvas lands Restore is offered again`, `an editor unmounted in the window writes nothing when the load lands and logs no React error`, `a Restore puts the restored canvas on screen at the bound, toasts once, closes its dialog, and the next dialog offers Restore`, `a Restore cancelled, with its dialog opened again, lands at the bound and leaves that dialog open offering Restore`, `a Restore cancelled and then superseded by a preview drops its landing at the bound and says so; the preview lands at its own bound`); `tests/e2e/test_topology_version_restore_playwright.py` (`test_a_batch_that_never_answers_holds_the_load_and_a_restore_only_until_the_bound`, `test_a_restore_stored_behind_a_lost_answer_goes_on_screen_and_the_next_save_names_it`, `test_a_restore_lost_before_cabling_says_it_was_not_stored_when_read_again_and_keeps_the_canvas`); `frontend/src/test/lib/topologySaveConflict.test.ts` (`sameJson`, `the lost-answer texts`); `frontend/src/test/components/RestoreConfirmDialog.test.tsx` (`offers to restore the stored name, quoted, as the checkbox's name`, `holds a stored name with a stray U+2069, an open isolate, and a separator contained in its <bdi>, the sentence around it exact (issue #1854)`)
- **TOPO-UI-37.** A plain Save names, as `expected_revision` (TOPO-EDIT-7), the revision
  the canvas on screen was read at: the topology's revision when the editor's load landed,
  then the revision each taken Save answered, a landed Restore's (TOPO-UI-11), or
  Reload's. A Save's answer, taken or refused, changes the editor and the cached
  topology only when no landing (the load, a landed Restore, a Reload; counted by
  `canvasLandingRef`) happened while that Save was out (issue #1887): a Save cabling took
  before a restore whose canvas then landed answers a revision older than the canvas on
  screen. After a landing, a taken Save's answer sets neither that revision nor the
  topology's cached entry (`useUpdateTopology` asks the Save's `adoptsAnswer` before it
  writes the answer there; the topologies are still read again), nor the stored canvas
  compared while another Restore is out (TOPO-UI-24), and runs no routing check (ADR 0014).
  The Save is still reported with the Save's
  usual success toast (`Topology saved`, or `Topology saved. Dynamic placeholders are not
  saved; reserve to keep them` with dynamic placeholders on the canvas). After any taken
  Save, on time or late, the description field stays editable while the Save is out and is
  cleared only while it still holds the text the Save sent; text typed since then stays.
  After a landing, a 409 `topology_changed`
  opens no dialog and is the toast `That Save stored nothing; the canvas on screen was
  replaced before its answer came back.`; every other failure is said as any failed
  Save's is. A later read of the topology that leaves the screen as it was (a refetch on
  window focus) does not change it. When cabling answers 409 `topology_changed`, nothing
  was stored: no toast is shown and a dialog titled `Topology changed` reads `This
  topology was saved, restored, renamed, or imported after this canvas was loaded, so
  Save stored nothing. Reload shows the stored canvas and drops the changes on this
  screen. Overwrite saves this canvas in place of the stored one.`, with `Keep editing`,
  `Reload`, and `Overwrite`. Keep editing (or Escape) closes it and sends nothing; the
  canvas and what the unsaved-changes guard compares it with stay as they were
  (TOPO-UI-24). Overwrite sends the same Save naming the `current_revision` the 409
  answered; when that one is refused again the dialog stays and the next Overwrite names
  the newer revision; when it is refused otherwise, the toast is any refused Save's
  (the server's text, `Failed to save topology` when it has none), and one with no usable
  answer is judged as any Save's (TOPO-UI-42); unless it was found stored, the dialog
  stays, and the next Overwrite names the same revision; when it is taken the dialog closes and the page reads clean, as
  after any Save. Reload reads the topology, puts its stored canvas on screen in place
  of the screen's, and closes the dialog; the read replaces the topology the guard
  compares with, so the page reads clean once the canvas lands, and the next Save names
  the revision read. The canvas on screen and that revision are one unit: a landed Restore
  and a Reload set both through one function (`landStoredCanvas`), which also ends any
  version preview and closes this dialog, so no canvas read at an older revision can come
  back with Exit, or be sent by Overwrite, under the newer one. The canvas the dialog
  speaks of is the person's own: a refusal that arrives while a version is on screen ends
  that preview as the dialog opens, and one that arrives while a version is still loading
  drops that version, so Overwrite sends the canvas behind the dialog and the person sees
  what they overwrite with (issue #2241). A Restore already under way is not dropped. A failed Reload read is a toast with the server's text (`Could not
  read the topology again` when it has none) and keeps the dialog and the edits. While
  Overwrite or Reload is out, every button of the dialog is disabled and Escape does
  nothing. The edit lock's 409 (TOPO-EDIT-4) and every other refusal are a toast and
  open no dialog. By decision (issue #1813, owner's option 3 of 2026-12-08). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`handleSave`, `saveNaming`, `baseRevisionRef`, `canvasLandingRef`, `topologyChanged`, `endViewForRefusedSaveRef`, `landStoredCanvas`, `handleConflictReload`, `handleConflictOverwrite`); `frontend/src/components/topology-editor/TopologyChangedDialog.tsx` (`TopologyChangedDialog`); `frontend/src/lib/topologySaveConflict.ts` (`TOPOLOGY_CHANGED_TITLE`, `TOPOLOGY_CHANGED_TEXT`, `RELOAD_LABEL`, `OVERWRITE_LABEL`, `KEEP_EDITING_LABEL`, `RELOAD_FAILED_FALLBACK`, `SAVE_REFUSED_AFTER_LANDING_TEXT`); `frontend/src/lib/errors.ts` (`topologyChangedDetail`); `frontend/src/api/topologies.ts` (`useUpdateTopology`, `TopologySaveRequest`); `frontend/src/types/topology.types.ts` (`TopologySave`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.HistoryAndSave.test.tsx` (`a Save names the revision the canvas was loaded at, then the revision each Save answered`, `a read of the topology that brings a newer revision does not change what the next Save names`, `a 409 topology_changed opens the dialog with no toast and keeps the canvas and its unsaved edits`, `Keep editing closes the dialog, sends nothing, and the edits stay unsaved`, `Overwrite saves the same canvas naming the revision the 409 answered, closes the dialog, and reads clean`, `an Overwrite refused again keeps the dialog open, and the next Overwrite names the newer revision`, `Reload puts the stored canvas on screen, drops the edits, reads clean, and the next Save names its revision`, `a Reload whose read fails says so and keeps the dialog and the edits`, `the edit lock's 409 is a toast with its sentence and the reservations it names, never the dialog`, `a Restore answered 200 sets what the next Save names to the answer's revision`, `a Save answered after a Restore landed leaves what the next Save names at the restore's revision`, `an Overwrite that fails otherwise is the failure's toast, keeps the dialog open, and the next Overwrite names the same revision`, `while %s is out, Keep editing is disabled and Escape leaves the dialog open`, `after %s, a Save answered %s leaves the cache, the page's clean reading, and the next Save's revision to the landing, and opens no dialog`, `a Save answered 200 after a Restore landed, with a second Restore out, leaves what the page compares with to the landing`, `a Save answered 200 after a Restore landed does not validate the routing of the canvas it sent`, `a Save answered 200 %s clears the description field that still holds the text it sent`, `a Save answered 200 %s keeps the text typed into the description field while it was out`); `frontend/src/test/api/topologies.test.tsx` (`useUpdateTopology with adoptsAnswer %s writes the answer into the cache only when adopted`); `frontend/src/test/lib/topologySaveConflict.test.ts` (`says the Save stored nothing and the canvas was replaced`); `frontend/src/test/components/dialogCentring.test.tsx` (`TopologyChangedDialog carries the centring class (issue #1813)`); `tests/e2e/test_topology_save_conflict_playwright.py` (`test_a_stale_save_is_refused_and_reload_shows_the_stored_canvas`, `test_a_stale_save_is_refused_and_overwrite_stores_this_canvas`); `frontend/src/test/pages/TopologyEditorVersionViewWrites.test.tsx` (`a refusal %s: the dialog stands over the person's canvas, and Overwrite stores that one`, `a refusal %s: Reload leaves no preview over the stored canvas, and a later change is refused, never replaced`, `Keep editing leaves the person on their own canvas, its edit still unsaved`, `a restored canvas that lands while the dialog is open closes it: no Overwrite is offered for the canvas it replaced`, `a Save taken while the version is on screen leaves the view, and Exit's canvas is saved on the new revision`); `tests/e2e/test_version_view_writes_playwright.py` (`test_an_overwrite_after_a_save_refused_under_a_preview_stores_the_persons_canvas`)
- **TOPO-UI-42.** A plain Save with no usable answer may have been stored, so the editor
  finds out before it says anything (issue #1865). No usable answer is every failure but a
  4xx: no answer, a 5xx (a gateway's 502, 503, and 504 included), and a 2xx that is not a
  topology (unreadable, empty, null, no string `id`, no whole-number `revision`, a
  `canvas_data` missing or neither an object nor null). The topology is then read once,
  past the query cache, for at most `LOST_WRITE_READ_TIMEOUT_MS` (15 seconds), as part of
  the Save: until it is judged, Save reads `Saving...` and is disabled, `Save and reserve`,
  `Clone topology`, and the `Topology changed` dialog wait as for any Save that is out, and
  the canvas stays editable. Exactly one of three things follows. \
  Stored: the stored revision is past the one the Save named and the stored canvas equals
  the one it sent. The Save is then handled in every way as one that was answered with the
  topology read (TOPO-UI-37): `Topology saved`, the page reads clean, and the next Save
  names the revision read. \
  Not stored: the topology was read and one of the two does not hold. A toast that stays
  until dismissed reads `The topology was read again and did not hold this save. The save
  may be stored after that read, or may have been stored before it and then replaced. It
  changed nothing on this screen. You can save again: if the topology changed in the
  meantime, Save says so instead of replacing it.` \
  Not known: the read failed, answered no topology, or passed the bound. The toast, which
  stays too, reads `No usable answer came back, so the topology may have been saved, and it
  could not be read again. The save changed nothing on this screen. You can save again: if
  the topology changed in the meantime, Save says so instead of replacing it.` \
  In the last two the canvas, what it is compared with, the description, and the revision
  the next Save names stay as they were, so another person's save in between, or this one
  stored after all, still refuses the next Save. The next Save of the topology takes the
  toast down. A person who left the editor before the Save was judged reads, in place of
  either, `No usable answer came back to your save of <name>, so it is not known to be
  stored. Open the topology to see whether it holds your changes.` The cached topology is
  dropped then, unless an editor is open on it, so the next editor opens on what is stored.
  The save of a clone (TOPO-UI-9) is judged the same way and, when it is not found stored,
  says so in the message that names the clone. \
  Equal means the same JSON value, key order aside, once the sent canvas is what its JSON
  text says (`isStoredCanvas`). It is exact, not the save projection of TOPO-STRIP-4,
  because cabling stores a canvas as it was sent but for the device keys the editor never
  sends (TOPO-STRIP-1, TOPO-STRIP-6). The one judgment, `judgeLostTopologyWrite`, is the
  Restore's too (TOPO-UI-11), which names no revision, since a restore that changes nothing
  moves none (TOPO-EDIT-8). \
  A refusal, any 4xx, is an answer: nothing is read again, and the toast is the server's
  text, the `message` of a `detail` that is an object included (the edit lock's 409,
  TOPO-EDIT-4; the 428 `revision_required`, TOPO-EDIT-7), else `Failed to save topology`. \
  Enforced in: `frontend/src/api/topologies.ts` (`updateTopology`, `judgeLostTopologyWrite`, `usableTopology`, `isTopologyAnswer`, `TopologySaveUnconfirmed`, `LOST_WRITE_READ_TIMEOUT_MS`, `useUpdateTopology`); `frontend/src/lib/topologySaveConflict.ts` (`isStoredCanvas`, `sameJson`, `SAVE_UNCONFIRMED_TEXT`, `saveUnconfirmedAfterLeavingText`, `saveUnconfirmedToastId`); `frontend/src/lib/removalOutcome.ts` (`REFUSES_WITH_4XX_ONLY`); `frontend/src/lib/errors.ts` (`detailText`); `frontend/src/pages/TopologyEditorPage.tsx` (`saveNaming`) \
  Pinned by: `frontend/src/test/api/lostTopologyWrite.test.ts` (`judgeLostTopologyWrite`, `is unread when the read gets %s`, `is unread when the sent canvas cannot be read`, `is unread once %s has not answered for the bound, not before`); `frontend/src/test/lib/topologySaveConflict.test.ts` (`isStoredCanvas`, `say what became of a Save, and hold whatever is on screen by then`, `a Save's stands under an id of its topology's own, so another topology's Save leaves it`); `frontend/src/test/pages/TopologyEditorPage.LostSave.test.tsx` (`after %s, a stored Save reads as saved, and the next Save meets no change of its own`, `after %s, a Save that was not stored says so until dismissed, and the edits stay unsaved`, `after %s, a topology that cannot be read again may have been saved, and the next Save names the revision on screen`, `a refusal is an answer: the topology is not read again`, `another person's save that came first is not adopted: the next Save is refused`, `a stored Save that another write of the row followed is adopted at the revision read`, `a Save that changed nothing and was not stored is not taken for a stored one`, `until the topology is read again the button reads Saving... and sends no second Save, and an edit made then stays unsaved`, `a read of the topology already out when the Save is sent does not judge it`, `the description is cleared when the Save was stored, and kept when it was not`, `the next Save takes the message down before it is sent`, `that was stored closes the dialog and reads as saved`, `that %s says so and keeps the dialog, whose next Overwrite names the same revision`); `frontend/src/test/pages/TopologyEditorPage.HistoryAndSave.test.tsx` (`after %s, a Save answered %s leaves the cache, the page's clean reading, and the next Save's revision to the landing, and opens no dialog`); `frontend/src/test/pages/TopologyEditorReserveAsks.test.tsx` (`a save stored behind a lost answer opens the form, as one that was answered`, `a person who left the editor before their save %s is told of the topology, which opens as it is stored`, `a save judged once another topology is open leaves that one's canvas, edits, and revision`, `a clone whose save was stored behind a lost answer opens, as one whose save was answered`, `a clone whose save failed is named once, with what it may hold, and the canvas stays: %s`); `tests/integration/test_topology_save_stores_what_was_sent.py` (`test_a_saved_canvas_reads_back_as_it_was_sent`); `tests/e2e/test_topology_lost_save_playwright.py` (`test_a_save_stored_behind_a_lost_answer_reads_as_saved_and_the_next_save_is_taken`, `test_a_save_lost_before_cabling_says_it_was_not_stored_and_the_next_save_stores_it`, `test_a_save_that_cannot_be_read_again_may_have_been_saved_and_the_next_save_asks`, `test_a_save_judged_after_the_person_left_names_the_topology_which_opens_as_it_is_stored`)
- **TOPO-UI-33.** A plain version preview keeps the canvas Exit puts back only once the
  version's canvas lands on screen, and keeps the live canvas as the canvas store holds it
  at that moment: the canvas stays editable while the version loads, so an edit made after
  the View click and before the version lands is on the canvas Exit puts back, with the
  selection the live canvas had when the version landed. A preview that never lands keeps
  nothing (one whose version fetch fails, whose version holds no canvas, or that is
  exited, superseded, or overtaken by a Save's `Topology changed` refusal (TOPO-UI-37)
  before its canvas lands, its late load being dropped), so an edit made
  after it is still on the canvas Exit puts back after the next preview. A preview asked
  for while another is on screen keeps the canvas the first one kept. The kept canvas,
  the version's canvas, and the preview itself go on screen in one render (TOPO-UI-24).
  A preview whose inventory batch never answers still lands, with the version's stored
  data, once `HYDRATION_TIMEOUT_MS` has passed since the batch was sent (TOPO-UI-1, issue
  #1659). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`handlePreviewVersion`, `handleExitPreview`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.preview.test.tsx` (`TopologyEditorPage parent-topology preview that never loads`, `a preview exited before its late hydration lands keeps nothing: an edit made after the Exit survives the next preview's Exit`, `TopologyEditorPage parent-topology preview: an edit made while it loads`, `discards a late hydration result once Exit preview has already run`, `a preview asked for while another is on screen keeps the canvas the first kept: Exit puts back the live canvas`); `frontend/src/test/pages/TopologyEditorPage.UnsavedChanges.test.tsx` (`edits made before a preview are still at stake while it shows`); `frontend/src/test/pages/TopologyEditorPage.HistoryAndSave.test.tsx` (`the preview lands with the version's stored data once HYDRATION_TIMEOUT_MS passes, not before`)
- **TOPO-UI-12.** The template page derives a template's roles from its canvas, text roles
  only (a stored role that is a number or `true` is left out, and cabling's own check
  refuses the instantiate, TOPO-TMPL-8), and refuses to instantiate until every role has a
  device. A role's device is read only from the dialog's own assignments, so a role named
  like a member every JavaScript object inherits (`toString`, `constructor`, `__proto__`),
  which a caller-authored template canvas may carry, shows an empty picker and blocks
  instantiation until a device is picked, and the picked device is sent under the role's
  name (issue #1772). The instantiate dialog's title, `Instantiate "<name>"`, holds the
  template's name in a `<bdi>` holding `containedText` of it and broken anywhere
  (`BREAK_ANYWHERE_CLASS`; CONVENTIONS, Toasts), and the `Pick a device for role <role>`
  toast puts the role through `isolated` and takes `BREAK_ANYWHERE_CLASS` (issue #1854).
  Each device option's label, which takes text only, puts the device's name and its
  template's name through `isolated` (`?` for no template), and its value stays the
  device's id (issue #1854). \
  Enforced in: `frontend/src/pages/TopologyTemplatesPage.tsx` (`TopologyTemplatesPage`); `frontend/src/lib/ownValue.ts` (`ownValue`); `frontend/src/lib/operatorText.ts` (`containedText`, `isolated`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/pages/TopologyTemplatesPage.test.tsx` (`derives unique roles from canvas_data nodes, filtering out nodes with no role`, `blocks submit with a toast when a role has no device assigned`, `submits name and role_assignments once every role has a device, then navigates`); `frontend/src/test/pages/TopologyTemplatesRoleKeys.test.tsx` (`TopologyTemplatesPage instantiate roles named like inherited members (issue #1772)`, `lists and demands only the text role, and Create toasts its name instead of throwing`, `names each device and its template through their isolates, the value the device's id`); `frontend/src/test/pages/TopologyTemplatesPage.test.tsx` (`holds a template name and a role name with a stray U+2069, an open isolate, or a separator inside their isolates (issue #1854)`)
- **TOPO-UI-23.** The topology templates page is reached and left by clicking: the
  Topologies page header carries a `Topology templates` link to `/topology-templates`
  beside New Topology in every load state, and the templates page header carries a `Back
  to topologies` link to `/topology` in every load state. With no template at all the
  page reads `No templates yet. To make one, open a topology and choose Save as Template.
  The template copies the topology's last saved canvas, with each device replaced by a
  role.`, where `open a topology` links to `/topology`; it shows that text only for a
  successful empty answer, never while loading, after a failed load, or with rows (issue
  #1328). \
  Enforced in: `frontend/src/pages/TopologyPage.tsx` (`TOPOLOGY_TEMPLATES_LINK_LABEL`); `frontend/src/pages/TopologyTemplatesPage.tsx` (`BACK_TO_TOPOLOGIES_LABEL`, `NO_TOPOLOGY_TEMPLATES_LEAD`); `frontend/src/lib/topologyTemplateLinks.ts` (`TOPOLOGY_TEMPLATES_PATH`, `TOPOLOGIES_PATH`, `NO_TOPOLOGY_TEMPLATES_REST`) \
  Pinned by: `frontend/src/test/pages/TopologyPage.test.tsx` (`TopologyPage link to the topology templates page (issue #1328)`); `frontend/src/test/pages/TopologyTemplatesPage.test.tsx` (`shows the exact empty-state text with the how-to-create hint`, `the empty state is not shown while loading, on an error, or with rows (issue #1328)`, `TopologyTemplatesPage way back (issue #1328)`, `shows the exact error text on a failed fetch`); `frontend/src/test/pages/topologyTemplatesReachable.test.tsx` (`the topology templates page is reachable by clicking (issue #1328)`); `tests/e2e/test_topology_templates_ui.py` (`test_topology_templates_page_reached_by_clicking_and_back`, `test_topology_templates_page_shows_list_or_empty`)
- **TOPO-UI-34.** A template delete confirmed on the topology templates page shows any
  failure and leaves no unhandled rejection: the handler catches every failure, so the
  promise `ConfirmDialog` waits on always fulfils. A refusal (a 4xx that reaches the page,
  or a 503) shows the server's text through `errorDetail` in a toast (`Failed to delete
  template` when it has none, a 422 list as `field: message`); any other failure (no
  answer, an unreadable one, a 500, a gateway 502, 503, or 504) says, in a toast that stays
  until dismissed, `No usable answer came back, so the template may have been deleted.
  Check the list before trying again.` (`toastWriteFailure`: the route answers its 401,
  403, 404, and 422 before the delete, and answers no 503 of its own). A delete
  the server takes shows no toast. While the request is out the confirmation stays open
  with both buttons disabled; it closes once the answer is in, whatever the outcome, as
  on the device templates page. The list is refetched whatever the outcome, so a refused
  row stays and a template already gone (a 404, another tab deleted it) or deleted
  behind a lost answer leaves the list (issue #1765). After a delete the server took,
  every row's Delete is held (`aria-disabled`, its click ignored) from that success
  until the list read after it (the one it started, or the next one when the page was
  left before the answer) has landed or failed, whenever the rows shown were stored
  before that success, the page left and opened again meanwhile included, so a deleted
  template is never deleted again from the old list; before a success, and after that
  read, no read of the list holds it (`useReadAfterAction`, issue #1799). \
  Enforced in: `frontend/src/pages/TopologyTemplatesPage.tsx` (`handleDelete`, `DELETE_ANSWER_LOST_TEXT`); `frontend/src/api/topologyTemplates.ts` (`useDeleteTopologyTemplate`); `frontend/src/lib/removalOutcome.ts` (`toastWriteFailure`); `frontend/src/components/ui/ConfirmDialog.tsx` (`ConfirmDialog`); `frontend/src/pages/TopologyTemplatesPage.tsx` (`listRead`) \
  Pinned by: `frontend/src/test/pages/TopologyTemplatesPage.delete.test.tsx` (`a delete the server takes removes the row, shows no error, and leaves no unhandled rejection`, `the confirmation stays open, its buttons waiting, until the server answers, and closes after`, `a delete refused with %s shows the server's text, closes the confirmation, keeps the row, and leaves no unhandled rejection`, `a refusal with no text of its own (%s) shows the fallback and keeps the row`, `a 404 (another tab deleted it) shows the server's text and refetches the list, so the stale row goes`, `a refused delete refetches the list too`, `a delete with no usable answer (%s) says it may have happened, until dismissed, refetches the list, and leaves no unhandled rejection`); `frontend/src/test/removal/removalPages.test.tsx` (`after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`); `frontend/src/test/hooks/useReadAfterAction.test.tsx` (`an unmount and remount while the read is out still holds the old rows, until the read lands`, `the page left while the action was out (no query active at the success): the old rows are held when shown again, until the next read lands`, `a key change before the read lands holds the new key until its data is newer; after the read lands a key change holds nothing`, `the read after a success fails: nothing is held, and a later read that lands replaces the rows, holding nothing`, `before any success, a read (a refetch, another component's invalidation) holds nothing`)
- **TOPO-UI-24.** The plain editor counts its canvas as unsaved exactly when Save would
  store something the user changed in it: `canvasHasUnsavedEdits` finds the canvas a save
  would send differs from the stored one by a node added or removed (by id); a line added
  or removed, or its layer changed, lines being counted per source,
  target, port names, and layer (so a line deleted and redrawn on the same
  ports with another layer counts, and one redrawn with the same layer does not); or, on
  a node kept on both sides, a position moved by more than 0.001 flow units on either
  axis, a network element's label edited, or a route added,
  removed, or edited (the order of the rows aside; a route listed twice counts twice),
  with routes read whatever the node's `type`. An edit put back the way it was stored
  reads clean again. By decision these are not unsaved edits: an AI proposal under review,
  which Save does not send, and the items of one that a stored canvas still holds
  (TOPO-UI-39, TOPO-UI-40, issue #2228; Modify makes its items ordinary, and they count);
  and (issue #1342) the selected layer (a tool
  setting); React Flow's view fields (`selected`, `dragging`, `measured`, `width`,
  `height`); what the load writes (a device node's label, device, and topology type from
  inventory, a node's `type`) or the editor computes (a line's path and cabling status); a
  line's id, handles, and port ids; key and array order; and dynamic placeholders (never
  saved, TOPO-UI-7). The question Reserve Topology asks compares something else, what a
  booking takes (TOPO-UI-9).
  During a plain version preview the canvas preserved for Exit is compared, not the
  version on screen. While a version Restore is in flight, from its confirm until its
  canvas lands or it ends another way (it fails, or its load is dropped as superseded),
  the topology's stored canvas from before the Restore is compared, not the restored one
  its answer has already put in the page (`storedBeforeRestore`): the canvas on screen is
  still the one it replaces. A Save that succeeds in that time replaces that baseline
  with the canvas its PUT answers, as a Save outside a Restore replaces the stored
  canvas compared, unless a canvas landed while that Save was out (TOPO-UI-37). A canvas swap that is not an edit (a version preview
  landing, Exit preview, a Restore landing) commits in one render with the state that
  says what to compare it with, so no render reads it as unsaved (issues #1342 and
  #1653). A Save refused because the topology changed (TOPO-UI-37) stores nothing, so the
  canvas and its baseline stay as they were while the dialog is open and after Keep
  editing; Reload replaces both with the stored topology it read. Nothing counts before the editor's own load lands (TOPO-UI-13), in
  live edit (TOPO-UI-29), or while signed out (TOPO-UI-28). A successful Save leaves
  nothing unsaved: the stored canvas the PUT answers is the one compared, or, when a
  canvas landed while the Save was out, the landed one stays compared (TOPO-UI-37). \
  Enforced in: `frontend/src/lib/forkDiff.ts` (`canvasHasUnsavedEdits`, `POSITION_TOLERANCE`); `frontend/src/pages/TopologyEditorPage.tsx` (`hasUnsavedChanges`, `persistableCanvas`, `storedBeforeRestore`, `handleSave`, `handlePreviewVersion`, `handleExitPreview`, `handleRestoreConfirm`); `frontend/src/lib/canvasPersist.ts` (`persistableCanvasOf`) \
  Pinned by: `frontend/src/test/lib/forkDiff.test.ts` (`canvasHasUnsavedEdits: the plain editor's unsaved-changes guard (issue #1342)`, `a stored switch with no type reads the same before and after the load types it`, `a route edited on an untyped stored switch is still a routing change`); `frontend/src/test/pages/TopologyEditorPage.UnsavedChangesCanvas.test.tsx` (`a stored canvas the load rewrote (labels, node type, line status) and React Flow rendered is clean`, `React Flow's own view changes (select, measure, a drag that ends where it began) are not edits`, `a Save sends no React Flow view field on any node or line, and the saved canvas reads clean when opened again (issue #1655)`, `a node moved with the arrow keys is unsaved; moved back it is clean; moved and saved it is clean`, `a network element renamed on the canvas is unsaved; renamed back it is clean; renamed and saved it is clean`, `a line deleted and redrawn on the same ports with another layer is unsaved; redrawn with its old layer it is clean`, `Reserve on an untouched canvas with an untyped switch that carries routes does not ask; after a route edit it does`, `a Restore puts on screen the canvas a reload shows, and leaves the page clean, with no question on Reserve`); `frontend/src/test/lib/canvasLoadComparisons.test.ts` (`a stored canvas and its loaded form read as the same canvas (issue #1653)`); `frontend/src/test/hooks/useForkVersionPreview.test.tsx` (`diff against 'current' lists no routing change for a stored untyped switch and its loaded, typed twin`); `tests/e2e/test_l3_routing_playwright.py` (`test_reserve_on_an_untouched_canvas_with_an_untyped_switch_does_not_ask`); `frontend/src/test/pages/TopologyEditorPage.UnsavedChanges.test.tsx` (`a freshly loaded canvas is clean: Back goes to the list at once`, `a node added and removed again is clean`, `before its canvas has loaded the editor never asks (the empty store is not an edit)`, `is dirty after a node add (beforeunload asks) and clean again after Save`, `a removed node counts as an unsaved edit too`, `previewing a version of an unedited topology is not an edit`, `a Back clicked as the version lands goes to the list without asking`, `Exit from a preview of an unedited topology is not an edit either`, `edits made before a preview are still at stake while it shows`, `a Restore of an unedited topology is never an edit, from its answer until its canvas lands`, `a Restore made while a version preview shows is never an edit either`, `edits made before a Restore stay at stake until the restored canvas lands, and not after`, `a Save made while a Restore is in flight reads clean once it is stored: Back leaves without asking`, `a Save that answers before a Restore confirmed during it: Back leaves at once without asking`, `after a failed Restore the stored canvas is compared again: an edit then saved reads clean`)
- **TOPO-UI-25.** While the canvas is unsaved, the editor registers a `beforeunload`
  listener that cancels the event, so the browser asks before a reload, a tab close, or a
  navigation to another document; the listener is registered only while unsaved and
  removed when the canvas turns clean or the editor unmounts (issue #1342). \
  Enforced in: `frontend/src/hooks/useUnsavedChangesGuard.ts` (`useUnsavedChangesGuard`) \
  Pinned by: `frontend/src/test/hooks/useUnsavedChangesGuard.test.tsx` (`registers the listener only while dirty and removes it when clean or unmounted`, `a beforeunload while dirty is cancelled (the browser asks); while clean it is not`); `frontend/src/test/pages/TopologyEditorPage.UnsavedChanges.test.tsx` (`is dirty after a node add (beforeunload asks) and clean again after Save`); `tests/e2e/test_unsaved_changes_guard_playwright.py` (`test_closing_the_page_with_an_unsaved_edit_asks_and_after_save_does_not`)
- **TOPO-UI-26.** While the canvas is unsaved, an in-app navigation that changes the path
  or the query string (the toolbar's Back, a header or list link, browser back, a
  programmatic navigate, another topology in place) is held and a confirm opens, titled
  `Leave without saving?` and reading `This topology has changes that are not saved. If
  you leave, they are lost.`, with `Keep editing` and `Leave`. Keep editing, Escape, or the
  dialog's own cancel keeps the page with every edit and releases the hold, so the next try
  asks again; Leave goes where the user was going, once. A navigation still held when the
  canvas turns clean with no answer from the user (a Save that lands while the question is
  open, also during a version preview, or a navigation the render before the canvas turned
  clean held) goes where the user was going, once, and the question closes, or never opens
  when the render that holds it already reads clean, by decision (issue #1660); a navigation
  the user already answered is not answered again, so Keep editing and then a clean canvas
  stays. A clean canvas never asks, and a hash-only change never does. The hold is React
  Router's `useBlocker`, which needs the
  data router `createAppRouter` builds for `App.tsx`: one catch-all route whose element
  renders the JSX route table unchanged (`AppShell`); route objects, loaders, and actions are left to #1340 and
  #1344 (issue #1342). \
  Enforced in: `frontend/src/hooks/useUnsavedChangesGuard.ts` (`useUnsavedChangesGuard`, `NOTHING_HELD`); `frontend/src/lib/unsavedChanges.ts` (`answerHeldNavigation`, `leavesPage`, `UNSAVED_CHANGES_TITLE`, `UNSAVED_TOPOLOGY_TEXT`, `LEAVE_LABEL`, `STAY_LABEL`); `frontend/src/components/ui/UnsavedChangesDialog.tsx` (`UnsavedChangesDialog`); `frontend/src/App.tsx` (`AppShell`); `frontend/src/routes.tsx` (`createAppRouter`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.UnsavedChanges.test.tsx` (`a node add then %s asks; Keep editing keeps every edit`, `Leave goes once and drops the edits`, `a Save in flight, then a nav click: the question opens, and once the Save lands the user is where they clicked`, `a Save in flight that fails, then a nav click: the question stays open and Keep editing keeps the edit`, `a Save in flight, then a version preview and Back: once the Save lands the user is on the list`); `frontend/src/test/hooks/useUnsavedChangesGuard.test.tsx` (`dirty asks first for %s; Keep editing stays and is asked again next time`, `clean never asks: %s goes at once`, `clean never asks: browser back goes at once`, `Leave goes where the user was going, once, without asking again`, `browser back while dirty asks; Keep editing stays, Leave goes back`, `Escape on the question (the dialog's cancel event) stays and unblocks`, `a hash-only change stays on the page, so it never asks`, `useUnsavedChangesGuard: a held navigation when the page turns clean (issue #1660)`, `Keep editing, with the page turning clean before the router re-renders: it stays, answered once`, `leavesPage (issue #1342)`); `frontend/src/test/AppDataRouter.test.tsx` (`App's data router (issue #1342)`); `tests/e2e/test_unsaved_changes_guard_playwright.py` (`test_a_nav_link_asks_first_and_keep_editing_keeps_the_edit`, `test_a_nav_click_while_a_save_is_in_flight_goes_once_the_save_lands`)
- **TOPO-UI-27.** A navigation the editor performs itself after a success does not ask:
  after an AI commit it opens the new topology without asking unless edits other than the
  committed proposal are unsaved on this one, and then it asks. The page needs no check of
  its own for that: a proposal is no unsaved edit (TOPO-UI-24), so the guard's last
  render, made while the proposal was on the canvas, already judged the other edits alone,
  against the canvas from before the Restore while one is in flight (`unsavedBaseline`,
  issue #1659). Save and Save as Template navigate nowhere, and Reserve only through Clone
  topology, which opens the clone without asking once the clone holds the canvas
  (TOPO-UI-9); a proposal under review and placeholders are not in it. The editor has no
  Delete (issue #1342). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`hasUnsavedChanges`, `unsavedBaseline`); `frontend/src/lib/forkDiff.ts` (`canvasHasUnsavedEdits`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.UnsavedChanges.test.tsx` (`after an AI commit it opens the new topology without asking, though the proposal made the canvas dirty`, `after an AI commit it still asks when other edits are unsaved here`, `after an AI commit it still asks when a node was moved here`, `an AI commit while a Restore's canvas is held, with nothing else edited, opens the new topology without asking`)
- **TOPO-UI-28.** Signing out is never held behind the confirm, by decision (issue #1342):
  a session that ends (the 401 interceptor or a logout, #1316) turns `isAuthenticated`
  false, AuthGuard then renders its redirect instead of the page, which unmounts the editor
  and its hold before the redirect to `/login` runs, also while the confirm is open; and a
  signed-out editor has nothing unsaved, since signing out empties the canvas store
  (TOPO-UI-13). The edits are lost without a question. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`isAuthenticated`, `hasUnsavedChanges`); `frontend/src/components/guards.tsx` (`AuthGuard`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.UnsavedChanges.test.tsx` (`a session that ends under AuthGuard goes to /login without asking`, `signed out with the editor still mounted, nothing is at stake (the store was emptied)`); `frontend/src/test/hooks/useUnsavedChangesGuard.test.tsx` (`a redirect that unmounts the page (signed out under AuthGuard) is never held`, `the same redirect while the question is open is not trapped behind it`)
- **TOPO-UI-29.** Live edit never asks before leaving, by decision (issue #1342): the
  fork's draft autosaves after edits pause and is flushed when the editor unmounts
  (`useForkAutosave`), so an in-app navigation loses nothing; an archived fork is
  read-only. A tab closed within the autosave delay of an edit, or after a draft PUT
  failed, can still lose that edit, with no `beforeunload` question; so can a sign-out
  or a change of the signed-in account within that delay (TOPO-UIFORK-4). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`hasUnsavedChanges`, `isLiveEdit`); `frontend/src/hooks/useForkAutosave.ts` (`useForkAutosave`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.UnsavedChanges.test.tsx` (`never asks: the fork's draft autosaves, and leaving flushes the last edit`)

- **TOPO-UI-13.** The canvas shown and saved for `/topology/:id` is always topology
  `:id`'s canvas, or a loading or error state (issue #1315). The page remounts its
  editor for every distinct pair of id and `reservationId` query parameter, so no
  editor state (version preview, restore target, AI proposal, dialogs, readiness)
  outlives the canvas it belongs to. The canvas store is global, so each editor clears
  it in a layout effect when it mounts and again when it unmounts, and the store clears
  itself when the session signs out (`isAuthenticated` turns false; a token refresh
  clears nothing). A canvas is ready only once that editor's own load has landed; until
  then a "Loading canvas..." status covers the canvas, Save, Reserve, Save as Template,
  Clear canvas, History, and Use AI are disabled, Save and Reserve also refuse in their
  handlers, and a drop, a new connection, an AI proposal, dragging, selecting, and the
  Delete key are refused. A request token, bumped when the load starts and when the
  editor unmounts, guards the load's deferred writes (the hydrated canvas, the
  live-edit empty clear, and the readiness flip) and every later wholesale canvas
  replacement (parent version preview, exit, and restore, and the fork history's
  preview, diff, exit, and restore), so one that resolves after its editor unmounted is
  dropped. When the topology fetch fails outside live edit the editor renders "Topology
  not found" for a 404 or "Could not load this topology" otherwise, with a way back to
  the list, and no canvas or write action. A topology just created (no `canvas_data`)
  opens empty and saves empty. Reserve's own readiness check is not pinned separately:
  with drops refused nothing can put a device on a canvas that is not ready; nor are
  the History, Use AI, drag, and select gates. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`TopologyEditorPage`, `canvasReady`, `canvasLoadRequestRef`, `ownsCanvas`, `handleSave`, `onDrop`); `frontend/src/stores/topologyStore.ts` (`useAuthStore.subscribe`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.CanvasIdentity.test.tsx` (`TopologyEditorPage canvas identity (issue #1315)`, `B's hydration resolves after navigating to C: the late B canvas is dropped`, `B's hydration resolves after navigating to a new, empty topology: the canvas stays empty`, `B's hydration resolves after the editor unmounted: it never reaches the next editor`, `a new topology with no canvas opened after A: empty canvas, Save PUTs an empty canvas`, `unmount and remount the same id: not ready until this mount's load lands`, `logout clears the canvas; the next user opening a topology never sees the last one's`, `entering live edit after A: the canvas is empty while the fork loads, then shows the fork and enables Commit`, `A, then B pending, then back to A in place: Save stays disabled until A's own load lands`, `a version preview on A does not survive going to B in place: no exit control, B's canvas, Save PUTs B's nodes`, `a version preview of A that resolves after going to B never reaches B's canvas`, `a fork hydration that resolves after leaving live edit never reaches the next editor`, `the same topology switching between plain mode and live edit loads each source on its own`, `a device dropped while the canvas loads is refused, so the load never silently replaces an edit`); `frontend/src/test/pages/TopologyEditorPage.preview.test.tsx` (`a Restore whose hydration resolves after the editor unmounted writes nothing to the store`); `frontend/src/test/stores/topologyStore.test.ts` (`clearAuth after a signed-in session empties the canvas`, `a token refresh (setTokens while signed in) keeps the canvas`); `tests/e2e/test_topology_editor_canvas_identity_playwright.py` (`test_opening_b_after_a_never_saves_a_canvas_into_b`)

- **TOPO-UI-14.** While the canvas is editable, every palette card (device, dynamic
  template, network element) carries an "Add to canvas" button named
  `Add to canvas: <name>`; pressing it asks the editor to place that item. An unavailable
  device's button stays focusable but `aria-disabled`, is described by
  `Not available: <status>`, and sends nothing, and so is the button of a device the
  palette marks for the reservation's owner (TOPO-UI-3), described by
  `<owner_name> cannot see this device`; every add button is disabled until the
  canvas is ready; a read-only canvas (an archived fork, a fork history preview or diff)
  and a plain topology's version preview (Save is off there and Exit restores the canvas
  from before it, so an add would be lost) render no add button, and the footer hint stays
  `Drag devices onto canvas`. After a device is added its card leaves the list, and focus
  moves to the add button now at that card's position, else the last card's, else the
  search field; an add the editor refused arms no later focus move (issue #1323). \
  Enforced in: `frontend/src/components/equipment-browser/EquipmentBrowser.tsx` (`EquipmentBrowser`, `AddToCanvasButton`); `frontend/src/lib/canvasAdd.ts` (`addToCanvasLabel`); `frontend/src/pages/TopologyEditorPage.tsx` (`TopologyEditorPage`) \
  Pinned by: `frontend/src/test/components/EquipmentBrowser.test.tsx` (`offers one named add button per device, dynamic template, and network element row`, `renders no add button at all without onAddToCanvas (a read-only canvas)`, `an unavailable device's button stays focusable, says why, and sends nothing`, `marks exactly the devices outside the answer that are not on the reservation`, `addDisabled disables every add button`, `when the canvas refuses the add, the row stays and focus stays on its button`, `a refused add never moves focus later, when that device leaves the list some other way`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`an archived fork offers no Add to canvas and no Connect selected (issue #1323)`, `an editable fork offers both, a fork history preview withdraws them, and exiting brings them back (issue #1323)`); `frontend/src/test/pages/TopologyEditorPage.KeyboardBuilding.test.tsx` (`offers the add handler on an editable canvas, enabled once the canvas is ready`, `a version preview withdraws Add to canvas and Connect selected and refuses a drop; Exit preview brings all three back`, `before the canvas is ready the add buttons are disabled and Connect selected is aria-disabled and inert; both open up once it is`)
- **TOPO-UI-15.** An "Add to canvas" press places its item through the drop's own rules
  (TOPO-UI-4: one node per device, one placeholder per template and none in live edit,
  a new element every time), at a position computed without a pointer: a 160 by 110 box
  centred on the centre of the visible canvas, or, when an existing node's box comes
  within 24 px of it, the nearest free slot of a grid stepped by that size plus 24 px,
  searched in rings outwards (8 rings, then the centred spot). An existing node counts at
  its measured size, else its set size, else 160 by 110. A second add of a template that
  already has a placeholder toasts
  `This template already has a placeholder: change its instance count instead`; a re-drop
  of one stays silent. An add that placed its item then shows it (`revealAfterAdd`):
  until the user zooms or pans on purpose (a pane gesture, which reaches `onMoveEnd` with
  an event, or the Controls' zoom in or zoom out), every add fits the view to the whole
  drawing; after that the zoom is kept and the view pans to centre the new node only when
  its 160 by 110 box is not wholly inside the visible canvas. A move React Flow makes
  itself (no event) is not a choice, and the Controls' Fit View gives the choice back. A
  refused add moves nothing. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`placeCanvasItem`, `handleAddToCanvas`); `frontend/src/lib/canvasPlacement.ts` (`findFreeCanvasPosition`, `NOMINAL_NODE_SIZE`, `PLACEMENT_GAP`, `PLACEMENT_MAX_RINGS`); `frontend/src/lib/canvasReveal.ts` (`revealAfterAdd`) \
  Pinned by: `frontend/src/test/lib/canvasReveal.test.ts` (`fits the whole drawing while the user has not chosen a view, wherever the node landed`, `leaves a chosen view alone when the node is wholly inside it, edges included`, `reads the viewport's pan and zoom: a view panned to x 1000 at zoom 0.5 sees flow x 2000 to 3600`); `frontend/src/test/pages/TopologyEditorPage.KeyboardBuilding.test.tsx` (`fits the whole drawing after each add while the user has not zoomed or panned`, `a move React Flow makes itself (no event) is not a choice: the next add still fits`, `after the user zooms or pans, keeps that view when the node lands inside it`, `after the user zooms or pans, centres on a node that lands outside the view, at the user's zoom`, `the Controls' zoom buttons are a choice and their Fit View gives the choice back`, `an add the canvas refuses moves nothing`); `frontend/src/test/lib/canvasPlacement.test.ts` (`centres the first node on the centre of an empty canvas`, `puts the second node in the nearest free slot, directly above, never on the first`, `forty adds at one centre give forty distinct, non-overlapping boxes`, `keeps clear of a node the user dragged near the centre, by its measured size`, `a node inside the gap on any side of the centre slot takes it, at the nominal size when unmeasured`, `falls back to the centred spot when every slot within the searched rings is taken`); `frontend/src/test/pages/TopologyEditorPage.KeyboardBuilding.test.tsx` (`Add to canvas places a device centred on the canvas centre`, `repeated adds at one centre never stack: each lands on its own free slot`, `a device already on the canvas is not added twice, and the add says so by returning false`, `adds a network element with a fresh element id each time`, `a second add of a dynamic template is refused with a toast, unlike the silent re-drop`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`Add to canvas of a dynamic template in live edit is refused with the drop's toast (issue #1323)`); `tests/e2e/test_topology_keyboard_building_playwright.py` (`test_keyboard_only_add_two_devices_connect_and_save`)
- **TOPO-UI-16.** The toolbar's "Connect selected" (absent on a read-only canvas and
  during a version preview; in place, but held and described by the reason, while a Commit
  alone makes the canvas read-only, TOPO-UIFORK-18) is `aria-disabled` unless the canvas is
  ready, exactly two nodes are selected, and the pair passes the drag's own refusals
  (TOPO-UI-5): two devices of one topology type, or a device and a network element. Beside
  it a polite live region, which also describes the button, reads
  `Click a device, then Ctrl-click (Cmd-click on a Mac) a second device to connect them` (none selected),
  `Ctrl-click (Cmd-click on a Mac) a second device to connect them` (one), `<n> selected: select only two to connect`
  (three or more), the drag's refusal text for a refused pair, or
  `Connects <first> to <second>`. Pressing it opens what a handle drag between the two
  would open (the wiring dialog, the quick-connect popover when Quick connect is on, or
  the attach dialog), with the first selected node in canvas order as the source. The line
  joins the two nodes' facing sides: their centres (each node at its measured size, else
  its set size, else 160 by 110) are compared and the axis with the larger distance wins
  (`right` to `left` or `left` to `right` across, `bottom` to `top` or `top` to `bottom`
  down or up), a tie takes the vertical axis with a target at the same height counted
  below, and a network element end always takes its one handle, `element`. When a surface
  it opened goes away (confirmed, cancelled, or closed with Escape), focus returns to the
  button; a surface opened by a handle drag does not move focus to the button. \
  Enforced in: `frontend/src/lib/canvasConnect.ts` (`connectSelectedState`, `connectionRefusal`, `facingHandles`, `SIDE_HANDLE_IDS`, `NETWORK_ELEMENT_HANDLE_ID`); `frontend/src/lib/canvasPlacement.ts` (`nodeFootprint`); `frontend/src/pages/TopologyEditorPage.tsx` (`handleConnectSelected`, `handleConnect`, `returnFocusToConnectRef`) \
  Pinned by: `frontend/src/test/lib/canvasConnect.test.ts` (`with nothing selected, asks for two devices`, `with one selected, asks for one more`, `with three selected, says how many and asks for only two`, `with two connectable devices, returns the pair in canvas order and names it`, `with a device and a network element, returns the pair`, `target to the right: source right, target left`, `target to the left: source left, target right`, `target below: source bottom, target top`, `target above, as for the second of two adds at one centre: source top, target bottom`, `an equal distance on both axes takes the vertical axis`, `two equal centres take the vertical axis with the target counted below`, `compares centres, so a measured size moves the result`, `a network element end always takes its one handle, as source or target`); `frontend/src/test/lib/canvasConnectHandles.test.tsx` (`a device node declares one source handle per side, with or without a device`, `a network element node declares exactly one handle, the element id, of type target`); `frontend/src/test/pages/TopologyEditorPage.KeyboardBuilding.test.tsx` (`with nothing selected the button is aria-disabled, described by its note, and opens nothing`, `the note follows the selection: one, then three`, `with two devices selected, Enter on the button opens the wiring dialog for that pair`, `with Quick connect on, it opens the quick-connect popover instead`, `with a device and a network element selected, it opens the attach dialog`, `the drag path still refuses a mismatched pair with the same text as a toast`, `confirming the wiring dialog it opened hands focus back to the button`, `cancelling the wiring dialog it opened hands focus back to the button`, `cancelling the quick-connect popover it opened hands focus back to the button`, `closing the attach dialog it opened hands focus back to the button`, `a dialog opened by a handle drag leaves focus alone when it closes, even after a Connect selected round`, `a version preview withdraws Add to canvas and Connect selected and refuses a drop; Exit preview brings all three back`, `before the canvas is ready the add buttons are disabled and Connect selected is aria-disabled and inert; both open up once it is`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`an archived fork offers no Add to canvas and no Connect selected (issue #1323)`)
- **TOPO-UI-17.** Canvas nodes are reachable from the keyboard through React Flow 13's own
  node focus: Tab reaches each node, Enter or Space selects it alone, and the
  multi-selection key plus Enter adds it to the selection, or takes it out when it is
  already selected. The editor passes that key explicitly (`Meta` when the user agent
  contains `Mac`, an iPhone or iPad one included, `Control` otherwise, React Flow's own
  default rule) and replaces React Flow's node description with one that names it and says
  the key also takes a node out. A read-only canvas selects, moves, and deletes nothing,
  so its nodes are described by
  `This canvas is read-only: its nodes cannot be selected, moved, or removed.` instead,
  which names no key. Each rendered node carries an accessible name (`Device <name>`,
  `Network element <label>`, `Dynamic placeholder <template>`, or `Unknown device`),
  render-only and never stored, with an unchanged store node keeping the same rendered
  object. \
  Enforced in: `frontend/src/lib/canvasConnect.ts` (`multiSelectionKey`, `nodeKeyboardHelp`, `NODE_KEYBOARD_HELP_READ_ONLY`, `nodeAccessibleName`); `frontend/src/pages/TopologyEditorPage.tsx` (`MULTI_SELECTION_KEY`, `NODE_ARIA_LABEL_CONFIG`, `NODE_ARIA_LABEL_CONFIG_READ_ONLY`, `renderNodes`) \
  Pinned by: `frontend/src/test/lib/canvasConnect.test.ts` (`names every node type for the focusable wrapper`, `uses Meta on macOS and Control elsewhere, as React Flow does`, `describes selecting a second node with the key React Flow listens for`, `the read-only help promises no key that a read-only canvas ignores`); `frontend/src/test/pages/TopologyEditorPage.KeyboardBuilding.test.tsx` (`names every rendered node and keeps unchanged nodes as the same objects`, `passes the multi-selection key and node help that names it to React Flow`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`an archived fork offers no Add to canvas and no Connect selected (issue #1323)`, `an editable fork offers both, a fork history preview withdraws them, and exiting brings them back (issue #1323)`)
- **TOPO-UI-18.** A node focused from the keyboard shows a 2 px blue outline: React Flow's
  stylesheet removes the outline and paints a focus shadow only on its built-in node
  types, so an unlayered rule in the app stylesheet puts it back. No vitest test can see
  it (jsdom applies no stylesheet); the browser journey checks the computed outline. \
  Enforced in: `frontend/src/index.css` (`.react-flow__node:focus-visible`) \
  Pinned by: `tests/e2e/test_topology_keyboard_building_playwright.py` (`test_keyboard_only_add_two_devices_connect_and_save`)
- **TOPO-UI-19.** Every text a canvas line's labels render meets 4.5:1 against its white
  label background (WCAG 1.4.3), in every layer, status, diff, and proposal combination,
  on a single line and in a bundle. The strokes are unchanged and color only the lines;
  the text takes 700 or darker tones: the layer badge always its layer's own tone (gray,
  blue, green), never the status color, so the layer reads from the badge; the port pair
  neutral gray; a status label green or red; a bundle's count gray-900, or red when any
  member is invalid. Every such color is in one list, which the test checks whole and
  requires every rendered color to belong to (issue #1323). A line's port label naming
  both ports, `<port> - <port>`, holds each name in a `<bdi>` holding `containedText` of
  it and carrying `BREAK_ANYWHERE_CLASS` (CONVENTIONS, Toasts); the label is
  `whitespace-nowrap`, so it never wraps and the class has no effect there. A label naming
  one port shows it as it is (issue #1854). \
  Enforced in: `frontend/src/components/topology-editor/edges/edgeStatus.ts` (`resolveLayerEdgeLabel`, `resolveEdgeStroke`, `EDGE_LABEL_TEXT_COLORS`, `EDGE_STATUS_TEXT`, `EDGE_DIFF_TEXT`); `frontend/src/components/topology-editor/edges/layerStyles.ts` (`LAYER_STYLES`); `frontend/src/components/topology-editor/edges/LayerEdge.tsx` (`LayerEdge`); `frontend/src/components/topology-editor/edges/BundledEdge.tsx` (`BundledEdge`); `frontend/src/lib/operatorText.ts` (`containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/components/edgeLabelContrast.test.tsx` (`the contrast formula matches WCAG on known pairs`, `every registered label text color meets 4.5:1 on the label background`, `the status cases reach every status text color and no other`, `bundled line labels pass for every member layer and status, and each member pill keeps its layer color`, `a bundle with no invalid member shows its count in the neutral text color`); `frontend/src/test/components/LayerEdge.test.tsx` (`labels the cable with both port names, each contained in its <bdi>, even when one holds a stray U+2069, an open isolate, or a separator (issue #1854)`, `labels the cable with the one port name it has, as it is`)
- **TOPO-UI-20.** When the palette's device answer is empty and no search or filter was
  sent, the message depends on the viewer's role (issue #1334): any role other than
  `admin` and `superadmin`, or no account loaded, reads `No devices to show. You can see
  devices in the device groups you belong to. Ask an administrator to add you to a device
  group. If you already belong to one, it has no devices you can reserve here.`; an admin or superadmin reads `No devices with a Management driver yet. Add one
  under Administration, Add Device.`, Add Device a link to `/admin/add-device` (the
  palette lists `dut_only` devices only, TOPO-UI-3, so an admin may own other devices).
  Neither names the seed command. \
  Enforced in: `frontend/src/components/equipment-browser/EquipmentBrowser.tsx` (`EquipmentBrowser`, `emptyReason`); `frontend/src/components/devices/NoDevicesMessage.tsx` (`NoDevicesMessage`); `frontend/src/lib/deviceEmptyState.ts` (`NO_VISIBLE_DEVICES_TEXT`, `NO_DEVICES_ADMIN_LEAD`, `ADD_DEVICE_PATH`) \
  Pinned by: `frontend/src/test/components/EquipmentBrowser.test.tsx` (`with no filter and an empty answer, %s reads the copy for that role`, `shows the access explanation, not a filter message, when the answer is empty and no filter is set`); `frontend/src/test/lib/deviceEmptyState.test.ts` (`never names the seed command, and only the non-admin copy explains device groups`, `links admins to the Add Device page the Administration menu lists under the same label`)
- **TOPO-UI-21.** When the palette shows no device card for any other reason, it never
  shows the role message of TOPO-UI-20: a search or filter that matched nothing, or the
  "Show reserved resources" toggle hiding every device not on the canvas, reads `No devices
  match the current filters.`; an answer whose every device is already on the canvas
  reads `Every device in this list is already on the canvas.`, or `Every matching device is
  already on the canvas.` under a search or filter. While the devices load, or after the
  load failed, no empty message shows. Devices, templates (the template filter), and
  dynamic templates that could not be read each show `Could not load <what>.` with the
  reason and Retry where they would stand, and a failed refresh keeps what was read under
  `Could not refresh <what>.`; the filter's select says that its choices are loading or
  could not be loaded (issue #2399). \
  Enforced in: `frontend/src/components/equipment-browser/EquipmentBrowser.tsx` (`EquipmentBrowser`, `emptyReason`); `frontend/src/lib/deviceEmptyState.ts` (`NO_FILTER_MATCH_TEXT`, `ALL_ON_CANVAS_TEXT`, `ALL_MATCHING_ON_CANVAS_TEXT`); `frontend/src/components/ui/ReadFailure.tsx` (`ReadFailure`) \
  Pinned by: `frontend/src/test/components/EquipmentBrowser.test.tsx` (`says no devices match, for the same empty answer, once a search is typed`, `a %s whose filter matched nothing reads the no-match line, never the role copy`, `says every device is on the canvas when the canvas holds all of them, for any role`, `says every matching device is on the canvas when a search found only placed ones`, `says no devices match when the show-reserved toggle hides the rest`, `shows no empty state to a %s while the devices load`, `shows the failure, not an empty state, to a %s when the load fails`); `frontend/src/test/components/failedReadTable.test.tsx` (`%s: said with its reason, never as absent, and Retry brings it`, `holds a failure only for the filter it was a failure of`)
- **TOPO-UI-38.** The History panel, a plain topology's and a live edit's fork panel alike,
  opens inside the canvas area, the positioned box below the toolbar: it spans that box's
  height at its right edge and covers part of the canvas, but no toolbar control and none
  of the app header, at any window width. Before this rule the page gave the panel no
  positioned ancestor, so it covered the right side of the whole window; in a 1280 by 720
  window that included Save (issue #1908). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`canvasAreaRef`); `frontend/src/components/topology-editor/HistoryPanel.tsx` (`HistoryPanel`); `frontend/src/components/topology-editor/ForkHistoryPanel.tsx` (`ForkHistoryPanel`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.HistoryPanelPlacement.test.tsx` (`a plain topology's History panel is laid out against the canvas area, which holds no toolbar control`, `a live edit's fork History panel is laid out against the canvas area, which holds no toolbar control`); `tests/e2e/test_topology_version_restore_playwright.py` (`test_a_restore_stored_behind_a_lost_answer_goes_on_screen_and_the_next_save_names_it`)
- **TOPO-UI-39.** A device, network element, or line of an AI proposal under review is in
  no canvas and no device list the editor sends, on any path, until Modify makes it an
  ordinary item (issue #2228). `isProposal` on an item means it belongs to that proposal
  and to nothing else. One function decides, `splitProposalItems`: a node so marked goes,
  a line so marked goes, and so does every line with such a node at either end, one the
  user drew included. `persistableCanvasOf` builds what every path sends from it: the
  draft autosave, its flush before a history view and on leaving (TOPO-UIFORK-4), the fork
  save, and a plain Save. The devices a booking or a Commit names, the count on the Reserve
  button and in the live-edit bar, and the invalid lines that block both are read from that
  canvas, so they cannot disagree with it. So a proposal on its own is not an edit: it
  sends no draft and asks nothing on leaving; an edit made during the review is saved
  without it; Reject, which removes the same items, leaves none stored even while a draft
  is out. The Equipment panel still marks a proposed device as on the canvas, and a second
  copy of it is not placed. The one read that can name a proposed device is the path check
  of a line the user drew to it. \
  Enforced in: `frontend/src/lib/canvasNodes.ts` (`splitProposalItems`, `canvasDeviceIds`); `frontend/src/lib/canvasPersist.ts` (`persistableCanvasOf`); `frontend/src/pages/TopologyEditorPage.tsx` (`persistableCanvas`, `allDeviceIds`, `drawnDeviceIds`, `invalidEdges`); `frontend/src/stores/topologyStore.ts` (`rejectProposalNodes`) \
  Pinned by: `frontend/src/test/lib/canvasNodes.test.ts` (`splitProposalItems: THE rule for a proposal's items (issue #2228)`); `frontend/src/test/lib/canvasPersist.test.ts` (`leaves out the items of a proposal under review, with every line on them (issue #2228)`, `keeps an item whose proposal mark Modify cleared (issue #2228)`); `frontend/src/test/stores/topologyStore.test.ts` (`rejectProposalNodes takes a line a person drew to a proposed node off with it (issue #2228)`); `frontend/src/test/pages/TopologyEditorProposalNotSaved.test.tsx` (`an edit made during the review is saved without the proposal`, `a proposal on its own is not an edit: no draft past the delay, and none on leaving`, `leaving during a review sends the edit alone`, `a line drawn to a proposed device is not sent, and Reject takes it off with the device`, `Reject while a draft PUT is out leaves no proposed item stored`, `Modify makes the next draft hold the items, without the mark`, `a proposal is not an unsaved change, Save leaves it out and the review goes on, and Modify is a change`, `the Reserve count, the booking, and the check of its lines leave the proposal out; the palette does not`, `a second copy of a proposed device is not placed`); `tests/e2e/test_live_edit_proposal_not_saved_playwright.py` (`test_a_proposal_under_review_is_neither_in_the_draft_nor_in_a_commit`)
- **TOPO-UI-40.** No stored canvas opens with an item shown as proposed. A canvas stored
  before TOPO-UI-39 can hold items marked as a proposal's; the load settles them by the
  same function, before it asks inventory. By default it leaves them out with every line
  on them, and does not read their devices. A canvas of a reservation is the exception for
  one kind of item: its fork's draft, a version it previews, compares, or restores, and its
  as-built record. There a marked DEVICE that is in the reservation's device set is booked,
  so it opens as an ordinary device, the mark cleared, with every unmarked line on it; the
  next save stores it so. Left out, the next Commit would release its live wires, and an
  as-built record would lose it. A user who does not want it takes it off as any other
  device. A marked line is left out everywhere, also between two such devices, because
  cabling never wired one; a marked network element is left out too. \
  The device set is read from the reservation for that load, not taken from a cached copy,
  when the fork's canvas or a version to restore holds a marked device, and the canvas is
  not shown until it answers. If it cannot be read, or its answer holds no list of ids, the
  editor shows `Could not load this reservation's devices.` with the reason and Retry in
  place of the canvas, and a restore is not sent. A preview and a diff, which save nothing,
  use the set the page has. The plain editor has no reservation and leaves every marked
  item out. \
  Every comparison of stored and shown canvases settles them the same way (TOPO-UI-24,
  TOPO-UIFORK-8). Opening such a canvas therefore reads clean and sends nothing by itself,
  and the next save stores what is shown. When the load of a topology or a fork, a Restore,
  or a Reload left something out, a toast that stays until dismissed names it: `Left off the
  canvas, with every line on them: <name>, <name>.` for devices and elements (`which held
  nothing else` in place of `with every line on them` when no node is left), and `Lines left
  off the canvas: <name> to <name>.` for marked lines whose two ends stayed; then `They were
  marked as part of an AI proposal that was never accepted.` Each of the two lists names its
  first ten entries, then `, and <n> more`. It says `marked as` because a canvas saved
  over a version preview before issue #2228 carries the same mark on every item. Then,
  on a topology, `Add back any you want to keep, and save the topology before you
  reserve it, or before a reservation you already have of it starts. If you cannot save
  it, clone it, then save and reserve the clone.`: a booking is refused while the stored
  topology names a device it leaves out (`reservations.md`, RES-TOPO-2); a reservation
  that has not started gets its fork from the canvas stored when it starts, so a
  topology saved without a device the reservation holds starts it without that device's
  lines; a user may open a topology they may not save (TOPO-EDIT-1, TOPO-EDIT-4), and a
  clone copies the marks but is theirs to save. On a live fork, `Add back any you want
  to keep before the next Commit, which stores the canvas as shown.`; on an as-built
  record nothing more. A device kept because it is booked is not mentioned. One such
  toast stands at a time, that of the canvas opened last: a load that left nothing out
  takes the one before it down, and so does leaving the editor. A preview or a diff says
  nothing, and nor does a load that lands after its editor is gone. \
  A version shown by a preview is marked `isPreview`, never `isProposal`: it draws dashed
  and faded with no `PROPOSED` tag, its lines are not checked or bundled, and a save's
  filter, Modify, and Reject do not touch it. The mark is only ever on screen: every canvas
  the editor sends goes through `persistableCanvasOf`, which drops it, and the load drops a
  stored one, so its item opens as an ordinary one. While a version or a diff is on screen
  the proposal bar is hidden; Exit puts the canvas back as it was, the review and its bar
  included. A proposal that arrives while a version is on screen ends that view first and is
  placed on the live canvas (issue #2228). \
  Enforced in: `frontend/src/lib/canvasHydration.ts` (`hydrateAndLoadCanvas`); `frontend/src/lib/leftOutProposal.ts` (`leftOutProposalText`, `toastLeftOutProposal`, `dismissLeftOutProposal`, `LEFT_OUT_SHOWN`); `frontend/src/lib/canvasNodes.ts` (`splitProposalItems`, `holdsProposedDevice`); `frontend/src/api/reservations.ts` (`readReservationDeviceIds`); `frontend/src/lib/forkDiff.ts` (`diffForkCanvases`, `canvasHasUnsavedEdits`); `frontend/src/lib/canvasPersist.ts` (`previewCanvasOf`, `withoutPreviewMark`, `persistableCanvasOf`, `withoutViewState`); `frontend/src/pages/TopologyEditorPage.tsx` (`readHeldDeviceIds`, `heldReadFailure`, `isVersionOnScreen`, `endVersionViewRef`, `liveCanvas`); `frontend/src/hooks/useForkVersionPreview.ts` (`liveCanvas`, `heldDeviceIds`, `restoreVersion`) \
  Pinned by: `frontend/src/test/lib/canvasHydration.test.ts` (`leaves a stored proposal's items and every line on them out, and asks inventory for none of them (batch %s)`, `loads a marked device the reservation holds as an ordinary one, with the line drawn to it (issue #2228)`); `frontend/src/test/lib/canvasNodes.test.ts` (`a marked device the reservation holds stays, ordinary, with the unmarked lines on it; a marked line goes and is told apart`, `holdsProposedDevice asks only about devices, whatever the node's type`); `frontend/src/test/lib/leftOutProposal.test.ts` (`leftOutProposalText: what a load says it left out (issue #2228)`); `frontend/src/test/lib/forkDiff.test.ts` (`an AI proposal under review is not an edit, stored or on screen, until Modify makes its items ordinary (issue #2228)`, `a stored proposed device the reservation holds is the ordinary device on the other side (issue #2228)`); `frontend/src/test/lib/canvasPersist.test.ts` (`keeps a previewed version whole and drops its mark: no canvas sent carries isPreview (issue #2228)`, `drops a stored preview mark, so the item opens as an ordinary one (issue #2228)`); `frontend/src/test/hooks/useForkVersionPreview.test.tsx` (`exit puts the canvas on screen back, and a diff against 'current' reads the draft of it`, `a restored version that holds a proposal's items loads without them and says so (issue #2228)`, `a version with a proposed device the reservation holds`); `frontend/src/test/components/DeviceNode.test.tsx` (`draws %s as a ghost; only a proposal is tagged PROPOSED`); `frontend/src/test/components/NetworkElementNode.test.tsx` (`draws a previewed version's element as a ghost with no PROPOSED tag (issue #2228)`); `frontend/src/test/components/LayerEdge.test.tsx` (`draws a line marked %s as a ghost: dashed and faded (issue #2228)`); `frontend/src/test/pages/TopologyEditorProposalNotSaved.test.tsx` (`a stored draft with a proposed device the reservation does not hold opens without it, says so, and Commit books and stores none of it`, `a proposed device the reservation holds opens as an ordinary one with the line drawn to it, and a Commit changes nothing`, `the canvas waits for the reservation's device set, however late it answers, and the next draft holds the booked device`, `a cached reservation read before the device was booked does not decide`, `a device set that cannot be read opens nothing and saves nothing until Retry reads it`, `a proposed line between two devices the reservation holds is left out and named, and the devices stay`, `a Restore in live edit keeps a proposed device the reservation holds`, `an as-built record keeps a proposed device the reservation held, with the line drawn to it`, `a stored preview mark opens as an ordinary item`, `a Commit after a Restore from a preview stores no preview mark`, `an Overwrite pressed after a preview landed stores no preview mark`, `each open replaces the message instead of stacking another`, `the message goes when its editor is left, and when a canvas that left nothing out takes its place`, `an admin opening another user's reservation gets its device set, and the held device opens as an ordinary one`, `a version preview keeps a proposed device by the set the page has, and reads nothing for it`, `an as-built record with proposed items opens without them and says so, with nothing to do`, `a stored topology with proposed items opens without them, says so, reads clean, and Save stores it without them`, `a canvas a %s puts on screen is loaded the same way`, `a stored canvas with nothing proposed says nothing`, `a version preview opened and left during a review keeps the review, its bar, and the draft`, `a version preview opened and left during a review keeps the review and its bar`, `a diff with the current draft during a review compares the draft, not the proposal and not an empty canvas`, `a proposal that arrives over a preview opened since ends the preview and lands on the live canvas`); `frontend/src/test/api/reservations.test.tsx` (`readReservationDeviceIds reads again over a fresh cached copy and refreshes it`, `readReservationDeviceIds fails on an answer with no list of ids: %j`); `tests/e2e/test_live_edit_proposal_not_saved_playwright.py` (`test_a_booked_device_stored_as_proposed_keeps_its_wire_through_a_commit`)
- **TOPO-UI-41.** A stored version on screen is there to be read. No write and no booking
  of the plain editor acts on it (issues #2241 and #2242): while a version is previewed,
  Save, Save as Template, and Reserve Topology do nothing and say why. Each is
  `aria-disabled`, not `disabled`, so one that holds focus keeps it, with the reason as its
  title and accessible description: `Not available while you view vN. Exit the preview
  first, or restore vN.` The preview's own actions are Exit preview and Restore. Every
  canvas, device list, count, and dynamic request the page sends is read from one value,
  `persistableCanvas`, which during a preview is the canvas kept for Exit; so a request
  already out when the version lands, or a dialog already open, acts on the person's
  canvas too. An AI proposal cannot be accepted meanwhile, since its bar is hidden
  (TOPO-UI-40); one committed from a dialog opened before the version landed ends the
  preview first, so none of its items stays on the canvas kept for Exit. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`persistableCanvas`, `keptPersistableCanvas`, `heldByVersion`, `saveNaming`); `frontend/src/lib/versionOnScreen.ts` (`versionOnScreenText`); `frontend/src/hooks/useReadAfterAction.ts` (`HELD_CONTROL_CLASS`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorVersionViewWrites.test.tsx` (`Reserve, Save, and Save as Template say why, keep focus, and do nothing until Exit`, `a proposal committed while a version is on screen leaves none of it on the person's canvas`, `a proposal under review when the version lands: the count and an open booking dialog hold no proposed device`, `a refusal %s: the dialog stands over the person's canvas, and Overwrite stores that one`); `frontend/src/test/lib/versionOnScreen.test.ts` (`names the version and both ways on`); `tests/e2e/test_version_view_writes_playwright.py` (`test_reserve_during_a_preview_books_nothing_and_after_exit_the_persons_canvas`)
- **TOPO-UI-43.** Create in the form sends, as `topology_revision` (RES-TOPO-7), the
  revision its own read of the topology answered (TOPO-UI-9). When the booking is refused
  with 409 `topology_changed`, nothing was booked, and the page reads the topology again,
  the same read and the same comparison as before the first try. When nothing compared has
  changed, as after a rename, the same booking is sent once more, naming the revision read
  then, with no word to the person. When something has, the form closes and the question of
  TOPO-UI-9 is asked, with no toast; when the topology cannot be read, the toast of
  TOPO-UI-9 says so and the form stays. One press of Create sends at most two bookings: a
  second refusal of any kind is said in a toast, by the server's `message`, and the form
  stays, and the next press
  begins with a read. Every other refusal of the first booking is said and not tried again,
  `topology_gone` included. Cancel while the first booking is out sends no second one, and a
  refusal of it as changed says nothing. By decision (issue #2427): the server refuses any
  difference of the revision, and the page alone judges which ones matter to a booking. \
  Enforced in: `frontend/src/components/reservations/CreateReservationModal.tsx` (`book`, `readAndSend`); `frontend/src/hooks/useSavedTopologyCheck.ts` (`useSavedTopologyCheck`); `frontend/src/lib/errors.ts` (`topologyChangedDetail`) \
  Pinned by: `frontend/src/test/components/CreateReservationModal.test.tsx` (`asks again when the topology was changed since, and books once with the revision it reads then`, `sends no second booking when the check then answers null`, `books by itself a second time and never a third, and may be pressed again`, `a booking refused for %s is said and not sent again`, `asks and books nothing more when the dialog is gone before the first booking is refused`, `names no revision for a caller that has no check`); `frontend/src/test/pages/TopologyEditorReserveAsks.test.tsx` (`Create names the revision it read`, `a booking overtaken by %s is not made, and the editor asks`, `a write that changes nothing booked, a rename, is booked over on the second try, once`, `a topology written under every booking is tried twice, and the form stays`, `a topology that cannot be read after the refusal books nothing more and says so`, `Cancel while the booking is out books nothing more and asks nothing`); `tests/e2e/test_reserve_books_the_saved_canvas_playwright.py` (`test_a_topology_saved_while_the_booking_is_on_its_way_is_not_booked`, `test_a_topology_renamed_while_the_booking_is_on_its_way_is_booked_once`)

**Out of scope.** The AI generate and commit dialogs are `ai-features.md`; the reserve
modal is `reservations.md`.

### 8.18 Wiring dialog, quick connect, bundled lines, and element attachments

**What it does.** Drawing a line between two devices opens a two-column port picker
where a user connects specific ports, one or many lines at a time, each with its own
layer. Many lines between the same two devices draw as one thick line with a count.

**Surfaces.** `frontend/src/components/topology-editor/WiringDialog.tsx`,
`frontend/src/components/topology-editor/QuickConnectPopover.tsx`,
`frontend/src/components/topology-editor/wiring/`,
`frontend/src/components/topology-editor/edges/groupEdgesForRender.ts`,
`frontend/src/components/topology-editor/edges/BundledEdge.tsx`,
`frontend/src/components/topology-editor/ElementAttachDialog.tsx`.

**Rules.**

- **TOPO-WIRE-1.** Drawing a line between two devices opens the wiring dialog; the Quick
  connect toggle opens the one-pair popover instead, which links back to the dialog. The
  popover's field labels, `Source port (<device>)` and `Target port (<device>)`, hold each
  device's name in a `<bdi>` holding `containedText` of it and carrying
  `BREAK_ANYWHERE_CLASS`, and each port option's label, which takes text only, puts the
  port's name through `isolated` while its value stays the port's id and the line it adds
  carries the raw name (CONVENTIONS, Toasts; issue #1854). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`TopologyEditorPage`); `frontend/src/components/topology-editor/QuickConnectPopover.tsx` (`QuickConnectPopover`); `frontend/src/components/topology-editor/wiring/PortSelect.tsx` (`PortSelect`); `frontend/src/lib/operatorText.ts` (`containedText`, `isolated`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorWiring.test.tsx` (`drawing a line opens the full wiring dialog by default (primary post-draw surface)`, `toggling Quick connect opens the compact popover instead, with an escalation link back to the full dialog`); `frontend/src/test/components/QuickConnectPopover.test.tsx` (`holds each device name in its label's <bdi> and each port name isolated in its option, values and the edge raw`, `appends '(no cable)' to ports with no physical connection`, `a port already wired to the counterpart by an existing canvas edge is disabled with '(already connected)' (review item 8)`)
- **TOPO-WIRE-2.** Confirming N lines adds N edges in one store update, each carrying its
  port ids, port names, layer, and cabled flag; edges are never merged or deduplicated. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`handleWiringConfirm`, `handleConnectionConfirm`); `frontend/src/stores/topologyStore.ts` (`useTopologyStore`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorWiring.test.tsx` (`confirming N lines in the wiring dialog adds N edges to the store in a single commit`, `a second quick-connect line for an already-wired pair is not silently dropped (review item 5)`); `frontend/src/test/components/WiringDialog.test.tsx` (`confirm calls onConfirm once with every session line's port ids, names, and layer`)
- **TOPO-WIRE-3.** A port with any registered cable is selectable and tagged CABLED; a
  free port with none is selectable too and tagged `no cable`; each tag's row carries a
  title, which is also its accessible description: `Cabled: patched into the lab, so a
  line on this port can be wired` and `No cable: nothing is patched to this port, so a
  line on it cannot be wired`; a
  port already wired on the canvas, to any device, is unavailable. That is the port whose
  name a line holds, which is all that cabling reads and all that a line from a CSV import
  holds (TOPO-BULK-8), and the port whose id it holds: a port renamed since its line was
  drawn stays unavailable, and so is another port that has the old name now. A line that
  names no port, as an AI proposal's between two devices, uses none, and so do the lines of
  a proposal under review. A port used
  earlier in the session cannot take a second line. The wiring dialog's title
  (`Wire <device> to <device>`), its armed-port hint, its messages for a port used in
  the session, wired on the canvas, or gone from the list, and each row of its review
  strip hold each name in a `<bdi>` holding
  `containedText` of it and broken anywhere (`BREAK_ANYWHERE_CLASS`; CONVENTIONS, Toasts),
  so a name of 255 characters leaves the row's other name and its Remove button in view;
  a line's Delete line and Remove controls keep the raw names in their accessible names
  (issues #1854 and #2484). \
  Enforced in: `frontend/src/components/topology-editor/wiring/usePortAvailability.ts` (`usePortAvailability`); `frontend/src/components/topology-editor/wiring/portAvailability.ts` (`computeCabledNames`); `frontend/src/components/topology-editor/wiring/PortColumn.tsx` (`CABLED_PORT_TITLE`, `UNCABLED_PORT_TITLE`); `frontend/src/pages/TopologyEditorPage.tsx` (`existingWiredPortIds`); `frontend/src/components/topology-editor/WiringDialog.tsx` (`WiringDialog`); `frontend/src/components/topology-editor/wiring/portRule.tsx` (`wiredPortsOf`, `portVisuals`, `STATUS_WORDS`); `frontend/src/components/topology-editor/wiring/usePortPicker.tsx` (`usePortPicker`); `frontend/src/components/topology-editor/wiring/PortPicker.tsx` (`ReviewStrip`); `frontend/src/components/topology-editor/wiring/PortName.tsx` (`PortName`); `frontend/src/lib/operatorText.ts` (`containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/components/WiringDialog.test.tsx` (`each tag explains itself on hover and to a screen reader: the row's title is its accessible description`, `a cabled port is fully wireable (not blocked): the fabric shape lands portsCabled true`, `existing canvas-wired ports render WIRED and are unavailable, with a distinct tooltip and error (review item 8)`, `clicking a session-wired port a second time shows the session error and does not add another line`, `is contained in the title, the armed hint, and the line-in-session message`, `the line's controls keep the raw name as their accessible name`, `is contained in the already-connected message`, `is contained in the no-longer-available message`); `frontend/src/test/components/PortPicker.test.tsx` (`the review strip holds each port's name as the other sentences do, and its button keeps the raw names`); `tests/e2e/test_port_picker_playwright.py` (`test_a_long_port_name_leaves_the_remove_button_in_view`, `test_a_line_from_a_csv_import_uses_its_ports`); `frontend/src/test/pages/TopologyEditorWiring.test.tsx` (`a port wired to a THIRD device is canvas-wired too, regardless of who the other end is (review round 3 item 5)`, `uses both of its ports in the wiring dialog`, `uses both of its ports in quick connect`, `uses no port when it names none`); `frontend/src/test/components/portRule.test.tsx` (`a port is in use by its id after a rename, and by its name with no id`)
- **TOPO-WIRE-4.** While the ports or the connections of either device are not known (TOPO-WIRE-11), no
  port can be picked, `Connect 1:1 in order` and confirm are disabled, and the count of
  free ports reads `not known`. \
  Enforced in: `frontend/src/components/topology-editor/wiring/usePortAvailability.ts` (`usePortAvailability`); `frontend/src/components/topology-editor/wiring/usePortPicker.tsx` (`usePortPicker`); `frontend/src/components/topology-editor/wiring/PortPicker.tsx` (`PortPicker`); `frontend/src/components/topology-editor/QuickConnectPopover.tsx` (`QuickConnectPopover`); `frontend/src/components/topology-editor/ElementAttachDialog.tsx` (`ElementAttachDialog`) \
  Pinned by: `frontend/src/test/components/WiringDialog.test.tsx` (`while connections are loading, ports are inert, 1:1 is disabled, and confirm stays disabled`); `frontend/src/test/components/QuickConnectPopover.test.tsx` (`while connections are loading, neither side can be picked and Connect stays disabled`); `frontend/src/test/components/PortPickerReads.test.tsx` (`the $read of $id not answered yet: nothing can be picked, and nothing reads as empty`)
- **TOPO-WIRE-5.** Connect 1:1 in order pairs the free ports each column's filter leaves
  visible, top to bottom, skipping session-wired and canvas-wired ports, and says so when
  nothing can pair (`No free ports left to pair`). With one device on both sides it pairs
  the free ports that both columns show as neighbours, (1, 2), (3, 4), leaves an odd one,
  and needs two (`Need at least two free ports to pair`). Of two rows with one name it
  takes the first (TOPO-WIRE-9). \
  Enforced in: `frontend/src/components/topology-editor/wiring/portRule.tsx` (`pairsInOrder`); `frontend/src/components/topology-editor/wiring/usePortPicker.tsx` (`usePortPicker`); `frontend/src/components/topology-editor/wiring/filterPorts.ts` (`filterPorts`) \
  Pinned by: `frontend/src/test/components/WiringDialog.test.tsx` (`connect 1:1 in order pairs free ports top to bottom, skipping session-wired`, `connect 1:1 in order respects each column's active filter (review item 7)`, `connect 1:1 in order shows the blunt error when nothing can pair`, `existing canvas-wired ports are excluded from Connect 1:1 in order`); `frontend/src/test/components/PortPicker.test.tsx` (`Connect 1:1 in order joins neighbours, leaves an odd port, and then has none to join`, `Connect 1:1 in order never joins two rows with one name`, `Connect 1:1 in order joins only ports that both columns show`); `frontend/src/test/components/portRule.test.tsx` (`in order, %o: %j with %j`)
- **TOPO-WIRE-6.** Two or more edges between one unordered device pair render as one
  bundled line with a count; the store keeps every edge, and proposal, previewed, and
  diff-overlay edges are never bundled. \
  Enforced in: `frontend/src/components/topology-editor/edges/groupEdgesForRender.ts` (`groupEdgesForRender`, `isAnnotationEdge`) \
  Pinned by: `frontend/src/test/components/BundledEdge.test.tsx` (`two or more edges sharing an unordered device pair collapse into one bundledEdge`, `does not mutate or drop the underlying edges: grouping is render-only`, `keeps proposal edges and edges for other device pairs rendered individually`); `frontend/src/test/components/groupEdgesForRender.test.tsx` (`excludes a diff overlay edge from bundling even when it shares a pair with another diff edge`)
- **TOPO-WIRE-7.** A bundle is selected when any member is, turns red when any member is
  invalid, offers per-member delete except in read-only mode, and a remove on the bundle
  removes every member while a replace is not expanded. Each member line in the expanded
  list, `<port> to <port>`, holds each port's name in a `<bdi>` holding `containedText` of
  it and carrying `BREAK_ANYWHERE_CLASS` (CONVENTIONS, Toasts); the line is `truncate`, so
  it never wraps and the class has no effect there. The member's delete control keeps
  the raw names in its accessible name, `Remove <port> to <port>` (issue #1854). \
  Enforced in: `frontend/src/components/topology-editor/edges/groupEdgesForRender.ts` (`groupEdgesForRender`); `frontend/src/components/topology-editor/edges/BundledEdge.tsx` (`BundledEdge`); `frontend/src/pages/TopologyEditorPage.tsx` (`handleEdgesChange`); `frontend/src/lib/operatorText.ts` (`containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/components/BundledEdge.test.tsx` (`projects selected true onto the bundle when ANY member is selected, so React Flow's controlled reconciliation can see it (review item 1)`, `renders red the moment any member is invalid (uncabled port), never averaging it away (review item 4b)`, `hides the per-member delete control in read-only mode, closing the store-bypass (review round 3 item 3)`); `frontend/src/test/pages/TopologyEditorWiring.test.tsx` (`a remove change on a bundled edge id expands to every member id before reaching the store`, `a replace change targeting a bundle id is NOT expanded, so the synthetic bundle shape never gets written into a real edge slot (review round 3 item 11)`, `one changeset mixing select, remove, and replace on bundles expands select and remove, passes the bundle replace through, and strips a replaced edge's server reason`); `frontend/src/test/components/BundledEdge.test.tsx` (`a member's port names holding a stray U+2069, an open isolate, and a separator are each contained in a <bdi>, the line around them exact (issue #1854)`)
- **TOPO-WIRE-8.** The attach dialog lets a user pick several ports of the device, never a
  port already wired on the canvas, and adds one attachment edge per port with the device
  as source and the port in `source_port_name`; an element-first line is turned around
  when both ends exist. Its title, `Attach <device> to <element label>`, holds each name
  in a `<bdi>` holding `containedText` of it and broken anywhere (`BREAK_ANYWHERE_CLASS`;
  CONVENTIONS, Toasts) (issue #1854). \
  Enforced in: `frontend/src/components/topology-editor/ElementAttachDialog.tsx` (`ElementAttachDialog`); `frontend/src/pages/TopologyEditorPage.tsx` (`handleElementAttachConfirm`); `frontend/src/stores/topologyStore.ts` (`normalizeElementDirection`); `frontend/src/lib/operatorText.ts` (`containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/components/ElementAttachDialog.test.tsx` (`multi-select: clicking multiple ports selects all of them (not an arm-then-pair single selection)`, `a port already wired on the canvas (existingWiredPortIds) is unavailable`, `Confirm emits every selected port as one attach selection in a single onConfirm call`); `frontend/src/test/pages/TopologyEditorPage.ElementAttachAndDrop.test.tsx` (`confirm adds one attachment edge per selected port, device as source, and clears the pending state`); `frontend/src/test/stores/topologyStore.test.ts` (`addEnrichedEdge normalizes an element-first connection so the device becomes source`); `frontend/src/test/components/ElementAttachDialog.test.tsx` (`the title holds a device name and an element label with a stray U+2069, an open isolate, and a separator, each contained in its <bdi>`)
- **TOPO-WIRE-9.** Which ports take a line, which pairs may be joined, and the words for
  a refusal are the port picker's, the same for every dialog that picks a port: the
  wiring dialog, quick connect, the element attach dialog, the admin's multi-line dialog,
  and its single-pair form. A port is its device and its name, as cabling reads it
  (TOPO-CONN-3); inventory lets two ports of a device share a name (INV-PORT-9), and two
  such rows are one port. No line joins a port to itself (`Cannot connect a port to
  itself`), which only one device on both sides makes possible; two different ports of
  that device may be joined, and a port in use is in use in both columns. A canvas that
  holds a line from a port to itself is still stored and validated by cabling, which
  wires nothing for it; the page refuses to draw one. A drawn line is also refused a
  backbone port (TOPO-SHARE-16) and a port wired on the canvas (TOPO-WIRE-3); a cable is refused
  neither, since cabling takes a second cable on a port (TOPO-CONN-4). What cabling alone
  can judge, a cable that would join a shared chain (TOPO-SHARE-12) or cross device
  groups, comes back as that line's reason. A port that left the list between two steps of
  a gesture takes no line: `<port> is no longer available; pick a port again`. In quick
  connect the port picked on one side is disabled on the other and reads `(already
  picked)`. The hint names no side: `Drag from one port to another, or click one then the
  other`, and with a port picked `<port> selected. Click a port on the other side to
  connect`, whichever column it is in; the picked port's own row in the other column is
  not highlighted (issues #2479 and #2480). \
  Enforced in: `frontend/src/components/topology-editor/wiring/portRule.tsx` (`portKey`, `portVisuals`, `portRefusal`, `pairRefusal`, `takenPorts`, `wiredPortsOf`, `pairsInOrder`); `frontend/src/components/topology-editor/wiring/usePortPicker.tsx` (`usePortPicker`, `hintOf`); `frontend/src/components/topology-editor/wiring/PortPicker.tsx` (`PortPicker`); `frontend/src/components/topology-editor/wiring/PortSelect.tsx` (`PortSelect`); `frontend/src/components/topology-editor/QuickConnectPopover.tsx` (`QuickConnectPopover`); `frontend/src/components/topology-editor/ElementAttachDialog.tsx` (`ElementAttachDialog`); `frontend/src/pages/admin/ConnectionsPage.tsx` (`ConnectionsPage`) \
  Pinned by: `frontend/src/test/components/portRule.test.tsx` (`used $used, backbone $backbone, on the canvas $wired, cabled $cabled`, `a port wired on the canvas is in use under every row of its name`, `%o %s to %s`); `frontend/src/test/components/PortPicker.test.tsx` (`%s from a port to itself is refused in words, either way round`, `two rows with one name are one port, as cabling reads them`, `a port in use is in use in both columns, whichever column its line starts in`, `the picked port's own row in the other column is not shown as a place for the line`, `between a press and its release: no line, no armed port, and the reason`, `between the two clicks: the second says so and drops the first`, `the hint names the picked port and no side, whichever column it is in`); `frontend/src/test/components/QuickConnectPopover.test.tsx` (`the port picked on either side is not offered on the other, and is on its own`, `a picked port that %s before Connect is not connected`); `frontend/src/test/components/ElementAttachDialog.test.tsx` (`two rows of one name are one port: the second is not ticked beside the first`); `frontend/src/test/pages/ConnectionsPage.test.tsx` (`a port to itself is refused in the picker's words and never sent, while another port of the device is`); `frontend/src/test/lint/portPickers.test.ts` (`no file outside the picker has a rule or words of its own`); `tests/e2e/test_port_picker_playwright.py` (`test_one_device_on_both_sides_never_joins_a_port_to_itself`)
- **TOPO-WIRE-10.** Each message of the port picker about an action that was refused or
  only partly done, and the multi-line dialog's summary of a batch, is a `role="alert"`
  element while it is on screen, so it is read out when it appears, and focus stays where
  it is. The same words said again are a new element, so they are read out again. The
  hint and the count of free ports, which change with every click, are not announced
  (issue #2508). \
  Enforced in: `frontend/src/components/topology-editor/wiring/useAnnouncement.ts` (`useAnnouncement`); `frontend/src/components/topology-editor/wiring/Announcement.tsx` (`Announcement`); `frontend/src/components/topology-editor/wiring/PortPicker.tsx` (`PortPicker`); `frontend/src/components/admin/connections/MultiConnectDialog.tsx` (`MultiConnectDialog`) \
  Pinned by: `frontend/src/test/components/PortPicker.test.tsx` (`is an alert while it is on screen, and none is there once it is cleared`, `the same refusal again is a new alert, so it is read out again`, `stays the same alert while the dialog renders again for another reason`, `does not move the focus`, `the hint and the count of free ports are not announced`); `frontend/src/test/components/MultiConnectDialog.test.tsx` (`each refused or partly refused batch, and each failed request, is one new alert`, `each refusal of its own is an alert, gone when it is answered`); `tests/e2e/test_port_picker_playwright.py` (`test_a_refusal_from_the_keyboard_is_announced_and_keeps_the_focus`)
- **TOPO-WIRE-11.** The picker sends two reads for each device, its ports and its
  connections. A device's column (in quick connect, its list) shows ports only once both
  are answered; until then, a read that waits for the network included, it reads
  `Loading ports...`. A read that failed, or whose answer is not a list of ports or of
  connections, shows the load error with Retry in place of the ports, the ports' failure
  first; a later read that fails keeps the ports under the notice `Could not refresh this
  device's ports.` (or `connections.`). No count of ports stands beside a column whose
  ports are not known. An answer for a device that was changed meanwhile changes nothing
  on screen. \
  Enforced in: `frontend/src/components/topology-editor/wiring/usePortAvailability.ts` (`usePortAvailability`, `sideRead`, `useSideFailure`, `usePortSide`); `frontend/src/components/topology-editor/wiring/PortColumn.tsx` (`PortColumn`); `frontend/src/components/topology-editor/wiring/PortSelect.tsx` (`PortSelect`); `frontend/src/components/topology-editor/wiring/RefreshFailedNotice.tsx` (`RefreshFailedNotice`) \
  Pinned by: `frontend/src/test/components/PortPickerReads.test.tsx` (`the $read of $id $what: says so, offers nothing, and Retry brings the ports`, `the $read of $id not answered yet: nothing can be picked, and nothing reads as empty`, `with no network the reads wait: the ports are loading, never none`, `a later read of the $read of $id that fails keeps the ports, and says they may be old`, `an answer to the %s that comes after another device was picked changes nothing`)
- **TOPO-WIRE-12.** A drawn line ends at the middle of its port's row, and at the edge of
  the area, faded, while a filter or a scroll keeps that row off the screen. The ends are
  measured again whenever a row comes or goes, a column is scrolled, or the area changes
  size, so clearing a filter puts the end back on its port at once (issue #2481). \
  Enforced in: `frontend/src/components/topology-editor/wiring/useLineGeometry.ts` (`useLineGeometry`) \
  Pinned by: `frontend/src/test/components/PortPicker.test.tsx` (`an end of the %s column ends at its port again as soon as a cleared filter brings the row back`, `rows that come and go in one step are measured in a bounded number of rounds`, `an end the filter hides takes an edge`, `follows a scroll of either column`, `is measured again when the area changes size`); `tests/e2e/test_port_picker_playwright.py` (`test_a_cleared_filter_puts_the_line_back_on_its_port`)

**Out of scope.** The admin multi-connect dialog, which shares the port picker but
creates real cables, is section 8.19.

### 8.19 The admin cabling page

**What it does.** An admin records cables by staging lines between two devices' ports and
creating them in one batch, or one pair at a time.

**Surfaces.** `frontend/src/pages/admin/ConnectionsPage.tsx`,
`frontend/src/components/admin/connections/MultiConnectDialog.tsx`,
`frontend/src/components/admin/connections/bulkStaging.ts`,
`frontend/src/components/admin/connections/DeviceSearchPicker.tsx`,
`frontend/src/components/topology-editor/wiring/` (the port picker, shared with 8.18),
`frontend/src/components/devices/DeviceSearchResults.tsx`; routes
`POST /connections/bulk`, `POST /connections`, `DELETE /connections/{id}`.

**Rules.**

- **TOPO-ADMINUI-1.** The page creates through the multi-line dialog by default, with a
  toggle back to the single-pair form. In the multi-line dialog the armed-port hint, the
  messages for a port used in the session or gone from the list, each row of the review
  strip, and a selected line's `<port> to
  <port>` hold each port's name in a `<bdi>` holding `containedText` of it and broken
  anywhere (`BREAK_ANYWHERE_CLASS`; CONVENTIONS, Toasts); a line's control names keep the
  raw names (issue #1854). \
  Enforced in: `frontend/src/pages/admin/ConnectionsPage.tsx` (`ConnectionsPage`); `frontend/src/components/admin/connections/MultiConnectDialog.tsx` (`MultiConnectDialog`); `frontend/src/components/topology-editor/wiring/usePortPicker.tsx` (`usePortPicker`); `frontend/src/lib/operatorText.ts` (`containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/pages/ConnectionsPage.test.tsx` (`defaults to the multi-connection dialog`, `the Single toggle switches the create button back to the single-pair modal`); `frontend/src/test/components/MultiConnectDialog.test.tsx` (`is contained in the armed hint, the line-in-session message, and the selected line`, `is contained in the no-longer-available message`)
- **TOPO-ADMINUI-2.** A port that already has a cable is tagged but stays selectable, and
  a line duplicating an existing connection is flagged but can still be created. \
  Enforced in: `frontend/src/components/admin/connections/MultiConnectDialog.tsx` (`MultiConnectDialog`); `frontend/src/components/admin/connections/bulkStaging.ts` (`existingPairKeys`) \
  Pinned by: `frontend/src/test/components/MultiConnectDialog.test.tsx` (`an already-cabled port is flagged CABLED but stays fully selectable (warn, never block)`, `a pair duplicating an existing connection is flagged, and is still confirmable`)
- **TOPO-ADMINUI-3.** With the same device on both sides, Connect 1:1 in order pairs
  adjacent free ports, leaves an odd one unpaired, and needs at least two free ports (the picker's own rule,
  TOPO-WIRE-5). \
  Enforced in: `frontend/src/components/topology-editor/wiring/portRule.tsx` (`pairsInOrder`) \
  Pinned by: `frontend/src/test/components/MultiConnectDialog.test.tsx` (`Connect 1:1 in order pairs adjacent free ports when the same device is picked on both sides`, `Connect 1:1 in order leaves an odd free port unpaired on a same-device pick`, `Connect 1:1 in order requires at least two free ports on a same-device pick`)
- **TOPO-ADMINUI-4.** A batch over 200 lines is refused before sending. \
  Enforced in: `frontend/src/components/admin/connections/MultiConnectDialog.tsx` (`BULK_CONNECTION_LIMIT`) \
  Pinned by: `frontend/src/test/components/MultiConnectDialog.test.tsx` (`refuses to submit a batch past the server cap instead of letting the whole batch fail`)
- **TOPO-ADMINUI-5.** After a batch, created lines leave the staging list, rejected lines
  stay with the server's reason, and a line with no answer row stays staged. While the
  batch is out, its lines cannot be removed, no line is added, and neither device can be
  changed, so in the dialog that sent it the answer lands on the lines that were sent.
  Cancel stays enabled: an answer that arrives after it is told in a toast, a refused line
  with its ports and its reason, and leaves a dialog opened since as it is (issue #2574). \
  Enforced in: `frontend/src/components/admin/connections/bulkStaging.ts` (`applyBulkResult`); `frontend/src/components/topology-editor/wiring/usePortPicker.tsx` (`usePortPicker`); `frontend/src/components/topology-editor/wiring/PortPicker.tsx` (`ReviewStrip`); `frontend/src/components/admin/connections/DeviceSearchPicker.tsx` (`DeviceSearchPicker`) \
  Pinned by: `frontend/src/test/components/bulkStaging.test.ts` (`keeps only the rejected line, carrying the server reason`, `keeps a line whose index has NO row: an absent row is not evidence of creation`); `frontend/src/test/components/MultiConnectDialog.test.tsx` (`PARTIAL SUCCESS is never reported as success: rejected rows stay staged with their reason`); `frontend/src/test/components/PortPicker.test.tsx` (`while its batch is out the multi-connection dialog keeps its lines and its devices`, `the multi-connection dialog takes no port while its batch is out`, `a drag begun before the batch went out adds no line when it ends`)
- **TOPO-ADMINUI-6.** The page's device searches (the filter above the table, which
  searches from one character, and the single-pair form's Device A and Device B, and the
  multi-line dialog's two device pickers, which search from two) ask for the first 20
  devices whose name contains the trimmed text and send no request for a shorter text.
  Until the first search answers they show nothing. Under the input they show the
  matching devices, and when the server's `total` is larger than the rows on the page,
  `Matching devices not listed: <total minus rows>. Type more of the name to
  narrow the list.` While the search for new text is on its way they keep the previous
  search's rows and hide that line, whose count belongs to the previous text; a search
  that answered with no rows shows `No devices match`, and a failed search shows the
  shared load error (`Could not load matching devices.` with Retry), never nothing
  (issue #1590). \
  Enforced in: `frontend/src/components/devices/DeviceSearchResults.tsx` (`DeviceSearchResults`); `frontend/src/api/inventory.ts` (`useDeviceSearch`, `DEVICE_SEARCH_LIMIT`); `frontend/src/components/ui/MoreMatchesNotice.tsx` (`MoreMatchesNotice`); `frontend/src/components/admin/connections/DeviceSearchPicker.tsx` (`DeviceSearchPicker`); `frontend/src/pages/admin/ConnectionsPage.tsx` (`ConnectionsPage`) \
  Pinned by: `frontend/src/test/components/DeviceSearchResults.test.tsx` (`asks for one page of DEVICE_SEARCH_LIMIT and says how many more match`, `says nothing more when the page holds every match`, `a one-character search sends no request and shows nothing`, `a search still on its way shows nothing, never No devices match`, `searches for the trimmed text`, `while a new term is on its way, the previous rows stay and the notice is hidden`, `the device filter says how many more match`); `frontend/src/test/pages/pageLoadFailureFollowUp.test.tsx` (`a %s failure shows the load error with its reason, never the empty text`, `Retry after a failure loads the rows and clears the alert`, `only a successful empty answer shows the empty text, with no alert`)
- **TOPO-ADMINUI-7.** A connection delete shows its outcome and then what is stored
  (issue #1782). The route answers its 401, 403, 404, and 422 before it deletes, has no
  503 of its own, and deletes in one commit, so a refusal (a 4xx, a 503) shows the
  server's text (`Failed to delete connection` when it has none), and a delete with no
  usable answer says, in a toast that stays until dismissed, `No usable answer came
  back, so the connection may have been deleted. Check the list before trying again.`
  The list is read again whatever the outcome, without the message waiting for it. After
  a delete the server took, every row's Delete is held (`aria-disabled`, its click
  ignored) from that success until the list read after it (the one it started, or the
  next one when the page was left before the answer) has landed or failed, whenever the
  rows shown were stored before that success, the page left and opened again meanwhile
  included, so a deleted connection is never deleted again from the old list; before a
  success, and after that read, no read of the list holds it (`useReadAfterAction`,
  issue #1799). \
  Enforced in: `frontend/src/pages/admin/ConnectionsPage.tsx` (`handleDelete`, `DELETE_ANSWER_LOST_TEXT`); `frontend/src/api/connections.ts` (`useDeleteConnection`); `frontend/src/pages/admin/ConnectionsPage.tsx` (`listRead`) \
  Pinned by: `frontend/src/test/removal/removalPages.test.tsx` (`a removal the server takes shows no error and reads the list again`, `%s shows its text while the read it starts is held, then the list is read again`); `frontend/src/test/removal/removalPages.test.tsx` (`after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`); `frontend/src/test/hooks/useReadAfterAction.test.tsx` (`an unmount and remount while the read is out still holds the old rows, until the read lands`, `the page left while the action was out (no query active at the success): the old rows are held when shown again, until the next read lands`, `a key change before the read lands holds the new key until its data is newer; after the read lands a key change holds nothing`, `the read after a success fails: nothing is held, and a later read that lands replaces the rows, holding nothing`, `before any success, a read (a refetch, another component's invalidation) holds nothing`)
- **TOPO-ADMINUI-8.** The connections table and the shareable chains name each device from
  the admin's listing of every device: `Loading name` while it is out, `Unnamed device`
  for a blank name, and `Unknown device` when it failed or does not hold the device,
  never any part of the id, which in the table is the words' tooltip (issue #2152). \
  Enforced in: `frontend/src/pages/admin/ConnectionsPage.tsx` (`ConnectionsPage`); `frontend/src/lib/nameLabels.ts` (`listedDeviceLabel`) \
  Pinned by: `frontend/src/test/pages/adminPagesNameThings.test.tsx` (`shows words %s, the id only in their tooltip`, `shows the name the list holds`); `frontend/src/test/lib/nameLabels.test.ts` (`a device from an admin's whole listing`)
- **TOPO-ADMINUI-9.** A create that may have been stored is never called failed, in the
  multi-line dialog and in the single-pair form (issue #2574). With no usable answer (none
  within `WRITE_LIMIT_MS`, a 5xx but cabling's own 503, or a 200 that does not answer every
  line sent) the dialog and a toast that stays until dismissed say that the connections may
  have been created, and the connections of Device A are read again. Until they are read
  the create button is disabled; a read that fails, or has no answer within 15 s
  (`CABLES_READ_AGAIN_LIMIT_MS`), says so with Retry and keeps it disabled. Then the
  multi-line dialog says how many of its lines are stored: a line is stored when its two
  ports are joined, in either direction, by a connection the dialog did not know when the
  batch was sent, whoever made it, and is marked `stored now`; a line whose ports any
  connection joins is a duplicate; the reason of an earlier refusal goes. The form says that
  a connection between the two ports chosen is stored when the newest read of either device
  held one, and that none was there only of two ports it sent, in either order; of any other
  two ports it says nothing. What it read is gone when the dialog closes. A create that is
  stored after that read is not seen, so both say that it may still be running when they
  found none of it. Creating it a second time stays possible (TOPO-CONN-4). A 4xx, and
  cabling's own 503, keep the lines and may be sent again at once. A double click sends once. \
  Enforced in: `frontend/src/components/admin/connections/useBatchCreate.ts` (`useBatchCreate`); `frontend/src/components/admin/connections/CreateConnectionDialog.tsx` (`CreateConnectionDialog`); `frontend/src/components/admin/connections/useCablesReadAgain.ts` (`useCablesReadAgain`); `frontend/src/components/admin/connections/CablesUnreadNotice.tsx` (`CablesUnreadNotice`); `frontend/src/components/admin/connections/bulkStaging.ts` (`existingPairKeys`, `markStored`, `storedText`, `lateRefusalText`); `frontend/src/api/connections.ts` (`answersEachItem`, `useReadDeviceConnections`); `frontend/src/hooks/useOneSend.ts` (`useOneSend`) \
  Pinned by: `frontend/src/test/pages/ConnectionsPage.lostCreate.test.tsx` (`%s: says that it may have been created, reads again, and shows what is stored before a second press`, `%s: shows why, keeps the form, and may be sent again at once`, `a read after a lost answer that fails holds the button, says so, and Retry reads again`, `a double click before the page has drawn the first sends once`, `a late success, its dialog %s, is told in a toast and changes no dialog`, `another tab's send of the same batch, between the lost send and the read, shows as stored`, `a line that was a duplicate before the batch is said to be stored only when there is one cable more`, `a line whose earlier duplicate was deleted meanwhile is said to be stored`, `a line refused by an earlier send and stored by the lost one is not shown as refused`, `the single form says nothing of a pair whose device was not read`, `Retry reads again also after an answer of another shape`, `Retry reads again also while the read before it is still not answered`, `the single form speaks of a lost create only while the two ports it sent are chosen`, `a stored pair is still known after another create was lost`, `a stored pair is still known after a create from another device was lost`, `the same two ports chosen the other way round are the same pair (stored: %s)`, `a pair that was not sent, but that the read showed joined, is said to be stored`, `the newest read of a device counts`); `frontend/src/test/pages/ConnectionsPage.singleFormWalk.test.tsx` (`the form for one says what it read, and holds its button, after every step of the walk`); `tests/e2e/test_connections_bulk_playwright.py` (`test_a_batch_whose_answer_is_lost_is_read_again_before_a_second_press`)

**Out of scope.** Inventory's device and port pages.

### 8.20 Editing a live reservation's fork in the editor

**What it does.** The owner of a live reservation, or an admin whoever owns it (issue
#2164), opens its fork in the editor, edits the drawing (saved as a draft as they go),
and commits it to rewire the reservation. The
history panel lets them preview, compare, and restore earlier versions. An ended
reservation's fork opens read-only.

**Surfaces.** `frontend/src/pages/TopologyEditorPage.tsx` (live-edit mode),
`frontend/src/components/topology-editor/LiveEditBar.tsx`,
`frontend/src/components/topology-editor/ForkHistoryPanel.tsx`,
`frontend/src/hooks/useForkAutosave.ts`, `frontend/src/hooks/useForkVersionPreview.ts`,
`frontend/src/lib/forkDiff.ts`; the reservations fork routes and `GET /{id}`
(`reservations.md`, section 5).

**Rules.**

- **TOPO-UIFORK-1.** Live edit loads the fork's canvas, never the parent's, and Commit
  stays disabled, reading `Loading fork...`, until it has loaded. \
  Enforced in: `frontend/src/hooks/useLiveEditCommit.tsx` (`reservationToCommit`); `frontend/src/components/topology-editor/LiveEditBar.tsx` (`LiveEditBar`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`loads the reservation fork canvas, not the parent topology canvas`, `disables Commit and reads 'Loading fork...' until the fork hydrates; a click during that window issues no fork save or device PATCH`)
- **TOPO-UIFORK-2.** Commit is blocked while any line fails the editor's own checks
  (TOPO-UIFORK-10's server marks do not block); it adds newly drawn
  devices to the reservation before saving the fork (a failure there blocks the save),
  removes the devices the person took off the canvas (TOPO-UIFORK-17) only after the save
  succeeds, and never writes the parent
  topology. So the save releases a dropped device's wires and the change of the device set
  after it releases the device, in that order. A Commit that adds and drops no device sends
  the save alone. A Commit that would leave the reservation with no device is refused before
  anything is sent, since the device set after the save would be refused (issue #2240).
  When the change after the save is not accepted, the canvas is stored and its wires are
  released, and one message, which stays until dismissed or the next Commit, says so,
  names each dropped device (the first ten, then how many more), gives the reason (the
  refusal's own names where it has them, else the server's sentence), and says what to do.
  Where the answer does not tell that nothing changed (no answer, a 500, 502, or 504) it
  says the removal was not confirmed, not that the devices are still booked. It says to
  commit again only where a second try can succeed: with no answer, a status of 500 or
  more, 408, 429, and RES-PATCH-15's concurrent-edit 409. After a 403, whose sentence names
  no device, it says that one of the reservation's devices, which may be one the canvas does
  not draw, is no longer visible to the person or to the reservation's owner, and to ask an
  admin for access and commit again before leaving the page, or to ask the admin to make the
  change. An add refused for a line of the
  reservation's own wiring (RES-PATCH-8) says so, and that the last committed canvas has
  the line, and to commit without the new devices first. \
  Enforced in: `frontend/src/hooks/useLiveEditCommit.tsx` (`reservationToCommit`, `devicesTakenOff`, `addDevices`, `carryOut`, `removeDevices`); `frontend/src/lib/deviceSetAfterSave.ts` (`deviceSetAfterSaveText`, `toastDeviceSetAfterSave`, `NO_DEVICE_COMMIT_TEXT`, `COMMIT_WITHOUT_NEW_DEVICES_TEXT`) \
  Pinned by: `frontend/src/test/lib/deviceSetAfterSave.test.ts` (`deviceSetAfterSaveText`); `tests/e2e/test_live_edit_removal_playwright.py` (`test_a_device_the_topology_draws_leaves_the_reservation_in_one_commit`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`a device taken off whose removal is refused after the save (issue #2240)`, `a canvas with no device is refused before anything is sent (issue #2240)`, `an add refused for a line of the last committed canvas says to commit without it first (issue #2240)`, `disables the Commit button with the invalid-edge count when an edge has no physical path, and never calls the fork save`, `PATCH-adds a newly drawn device to the reservation BEFORE saving the fork (issue #701)`, `a failed device-set PATCH blocks the fork save entirely (issue #701)`, `PATCH-removes a device from the reservation only AFTER the fork save succeeds (issue #701)`, `a commit that changes no device calls the fork save alone: no device PATCH, never the parent topology PUT`); `frontend/src/test/pages/TopologyEditorCommitTable.test.tsx` (`a Commit whose every step is answered`, `a Commit that takes every step`)
- **TOPO-UIFORK-3.** A port-claim 409 opens the conflict dialog and keeps the drawing; a
  membership 409 names the devices; routing refusals toast their count, the parser's
  message, or the inventory outage; any other string detail is shown as sent. Each of
  those structured bodies is used only when every field the dialog or toast reads has
  its type: a string or absent port-claim `message`, string `reservation_id`,
  `device_id`, and `port` in every conflict, and in each conflict either none of
  `owner_name`, `start_time`, and `end_time` or a string `owner_name` with two times that
  name instants (issue #2068), string membership ids, well-formed
  `invalid_routes` entries, a string parser `message`. Any other body, an HTML page
  included, never opens the dialog: it toasts its `message` when that is a non-blank string,
  else the plain detail or `Failed to save the reservation fork`, and the editor and
  the drawing stay as they were (issue #1406). A blank parser message toasts
  `Routing intent malformed: no reason given`. The membership toast, `These devices are
  not part of the reservation: <names>`, names each refused device as the saved canvas
  draws it and one it does not hold as `Unknown device`, never by its id (issue #2152). \
  Enforced in: `frontend/src/hooks/useLiveEditCommit.tsx` (`saveCanvas`, `ON_REFUSAL`); `frontend/src/lib/forkSaveRefusal.ts` (`forkSaveRefusal`); `frontend/src/api/reservations.ts` (`forkConflictDetail`, `forkDeviceNotMemberDetail`, `forkL3IntentInvalidDetail`, `forkL3IntentMalformedDetail`); `frontend/src/lib/errors.ts` (`hasFields`, `isListOf`, `isInvalidRoute`); `frontend/src/components/topology-editor/ForkConflictDialog.tsx` (`ForkConflictDialog`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`a structured 409 port-claim conflict opens the conflict dialog and keeps the drawing`, `a fork_device_not_member 409 names the offending devices in plain words (issue #701)`, `an l3_intent_invalid 409 toasts the problem count`, `an l3_intent_malformed 422 toasts the parser's message`, `an l3_config_unavailable 503 toasts that inventory could not be reached`, `a plain 409 with a string detail toasts that string verbatim`, `a port-claim 409 whose fields are not in shape keeps the editor and its drawing (issue #1406)`, `an l3_intent_malformed 422 whose message is not usable text toasts fixed text (issue #1406)`); `frontend/src/test/api/reservationFork.test.tsx` (`forkConflictDetail checks every field the dialog renders (issue #1406)`, `forkConflictDetail checks the holder fields (issue #2068)`, `the other fork narrowers check what they hand on (issue #1406)`); `frontend/src/test/components/ForkConflictDialog.test.tsx` (`cuts a very long message to the shared detail bound`, `renders markup in the message as text, never as HTML`); `frontend/src/test/pages/TopologyEditorCommitTable.test.tsx` (`the save is refused with the devices added: no device is taken off, and the canvas is still owed`)
- **TOPO-UIFORK-4.** The draft is sent as a canvas PUT 2000 ms after the last edit, never
  for the canvas as loaded, and flushed when the editor is left for another page of HERD
  (closing the tab sends nothing); an archived fork never autosaves. It is sent only while the account that opened the editor is signed in: an
  edit not yet sent at a sign-out or a change of account is dropped (IAM-UI-19 in
  `identity-and-access.md`). During a preview or a diff it is still the person's own draft that is sent,
  never the canvas on screen (TOPO-UIFORK-14), and nothing is sent during
  a restore (TOPO-UIFORK-6) or after one no answer settled (TOPO-UIFORK-15). Opening live edit writes nothing: the path answer the editor stores on each
  line after the load (`pathValid` and `pathHopCount`, from the pathfind batch) is not an
  edit, so neither the debounce nor the flush on leaving sends a PUT for it, while every
  other field of a line's data still counts. A PUT sent for an edit carries the whole canvas,
  the path answers included, but nothing of an AI proposal under review, which on its own
  sends no PUT (TOPO-UI-39). It also names the saved version the canvas was edited from, as
  `draftOfVersion` beside the nodes (TOPO-UIFORK-17): the one the stored draft named when
  the page opened it, and after a Commit the version it saved. A draft that named none is a
  copy of the version a restore or a Commit stored, and that version is named, once the page
  has read it and found each device it draws in the draft. The name is 0 when there is no
  such version, and until then. Only a canvas that a request carried and the server took
  counts as stored (issue #2288): a draft that was answered, or the canvas a Commit sent,
  which `markClean` is given, never the canvas on screen when the answer comes. A canvas
  that differs from the last one answered as stored is owed, and is sent by the debounce,
  by a flush, and on leaving, also when a draft of it was answered before an older canvas
  was. TOPO-UIFORK-19 says when a canvas answered as stored is owed again. \
  Enforced in: `frontend/src/hooks/useForkAutosave.ts` (`useForkAutosave`, `recordStored`, `markClean`, `forgetBaseline`, `FORK_AUTOSAVE_DELAY_MS`); `frontend/src/lib/forkWriteOrder.ts` (`canvasSignature`, `EDGE_COMPUTED_FIELDS`) \
  Pinned by: `frontend/src/test/hooks/useForkAutosave.test.tsx` (`does not autosave the freshly loaded canvas (baseline is not an edit)`, `debounces rapid edits into a single PUT of the final canvas`, `flushes an unsaved draft on unmount (navigate-away)`, `stays inert when disabled (read-only fork)`, `landing after the load is not an edit: no PUT, no flush on unmount`, `an edit after it sends one PUT carrying the answer`, `a change to %s is still an edit`, `an edit undone before the delay sends nothing`, `leaves the current one unsaved: leaving sends it`, `leaves the current one unsaved: a flush sends it, and then leaving sends nothing`, `a draft of the edit stored before the save is sent again by the debounce`, `the canvas held now, named by the save, is sent neither by its waiting timer nor on leaving`, `an older draft answered last is not what is stored now: the current one is sent again`, `an older draft answered while the next edit's timer runs does not put that one off`); `frontend/src/test/api/answersBelongToTheirAccount.test.tsx` (`is not sent by %s`, `an unsent draft is sent, once, when the same account has new tokens by then`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`opening live edit sends no draft PUT past the autosave delay; the first edit sends exactly one`, `leaving live edit after the path answers landed, with no edit, sends no draft PUT`)
- **TOPO-UIFORK-18.** From the click of Commit until its last request is answered, taken
  or not (the device change, the fork save, the removal after it, and the reads between
  them), the canvas is read-only, as it is during a restore (issues #2288 and #2308). A
  Commit sends the canvas it was pressed with. An edit made meanwhile could be stored as a
  draft first, and the Commit, older than it, would then be refused (TOPO-ORDER-1). No edit
  can be made:
  no drag, deletion, line, drop, rename, edge layer, clearing, or route. A drag already
  under way stops where the click found it. A rename or a row of the Routing panel still
  open in its field ends before the hold begins, also when the click moved no focus, as it
  ends when its field is left, so the Commit sends what was typed; a name left empty keeps
  the stored one, and a row left without a destination or an interface keeps the stored
  route and says so. A click that opens a version's preview or a diff ends one in the same
  way, so the draft kept for Exit has it. While the canvas is read-only, for this or
  another reason, a rename still open writes nothing and keeps its text. React Flow's lock
  button is not offered, and the Routing panel stays with a new route typed in it and not
  added, disabled. The live-edit bar says `The canvas is
  read-only until this Commit has ended, so that no edit is lost.`; the edge layer
  buttons, Connect selected, and Use AI stay in place, do nothing, and say `Not available
  while the canvas is read-only for a Commit.` (`aria-disabled`, so they keep focus). An
  AI proposal that arrives meanwhile is not placed, and routes whose import loads while
  the canvas is read-only, for this or another reason, are not imported; each says so in a
  toast. A version can be previewed meanwhile, and Exit brings the read-only canvas back.
  The autosave goes on, unlike during a restore: an edit made just before the click is
  still owed if the Commit is refused or the page is left, and any draft sent meanwhile
  holds the canvas the Commit sends, under the same number, so the server takes both
  whichever comes first. A Commit pressed while the browser reports no network
  is not sent, then or later, and holds nothing; a toast that stays until dismissed, or
  until the next Commit starts, says `Nothing was committed, because the browser is
  offline. Your canvas is unchanged. Commit again once you are back online.` The hold has
  no bound of its own: when the browser loses the network during a Commit, a change not
  sent yet, or a read of the reservation, waits for it, and the canvas is held until then,
  with only the bar's sentence to say so; a change already sent, or the read of the saved
  version (TOPO-UIFORK-17), fails and ends the Commit. When the fork save gets no answer
  that says what became of it, the canvas is editable again and the page says that the
  Commit may still be stored (TOPO-UIFORK-19). A fork save that reaches the server's
  storage after a newer draft of the same page load, and a draft sent before the click that
  gets there after the fork save, are both refused and change nothing (TOPO-ORDER-1). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`canvasHold`, `isReadOnly`, `handleNodesChange`, `handleEdgesChange`, `takesEdits`, `heldControlText`, `proposalWhileHeldText`, `leaveOpenField`, `handleCommitPressed`); `frontend/src/hooks/useLiveEditCommit.tsx` (`useLiveEditCommit`, `setIsCommitting`, `reservationToCommit`); `frontend/src/lib/canvasViewChanges.ts` (`viewChangesOnly`); `frontend/src/components/topology-editor/LiveEditBar.tsx` (`COMMIT_HOLDS_CANVAS_TEXT`); `frontend/src/components/topology-editor/RoutingPanel.tsx` (`takesEdits`, `commitRow`, `IMPORT_REFUSED_TEXT`); `frontend/src/components/topology-editor/nodes/NetworkElementNode.tsx` (`isHeld`); `frontend/src/lib/deviceSetAfterSave.ts` (`OFFLINE_COMMIT_TEXT`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorVersionViewWrites.test.tsx` (`waiting on %s, %s: changes nothing, and leaving right after the answer loses nothing`, `waiting on %s, %s, and the page left before the answer: the stored canvas is the one last seen`, `a drag that goes on past the autosave's delay stores no draft for the Commit to replace`, `a drag let go during the Commit is not left as one under way`, `the page says the canvas is read-only and why, and takes edits again once the Commit has ended`, `a Commit that takes a device off holds the canvas until that has answered too`, `%s refused with %i gives the canvas back, and an edit from just before the click is still sent`, `the page left while %s waits, and it is refused then: an edit from just before the click is the stored draft`, `an edit from just before the click goes out as a draft of the Commit's own canvas while it waits`, `a version preview opened during the Commit and left %s its answer: no edit in between, and none lost`, `with no edit since, leaving after a Commit sends no draft`, `a route typed and not added stays, held, through the Commit, and an import that loads meanwhile changes nothing`, `a click on Commit that moves no focus sends the text of a field still open`, `a name still open when a click that moves no focus opens a version's %s is in the draft, back on Exit, and in the next Commit`, `a line selected or let go during the Commit is one afterwards`, `React Flow's lock button is not offered over a previewed version either`, `a Commit pressed offline sends nothing, says so, and holds nothing, then or once online again`, `the network lost after the device change was sent: the canvas is held until it is back, and the Commit then stores it`); `frontend/src/test/lib/canvasViewChanges.test.ts` (`%s changes nothing a save sends`, `a selection, a measured size, and the end of a drag are kept`); `frontend/src/test/components/NetworkElementNode.test.tsx` (`a rename left open when the canvas becomes read-only writes nothing until it takes edits again (issue #2288)`); `frontend/src/test/components/LiveEditBar.test.tsx` (`says the canvas is read-only for as long as a Commit is out, in a live region that stands before (issue #2288)`); `frontend/src/test/components/RoutingPanel.test.tsx` (`changes nothing and says so when the canvas takes no edit by the time it has loaded, the panel gone or not (issue #2288)`); `tests/e2e/test_live_edit_commit_holds_canvas_playwright.py` (`test_no_edit_can_be_made_while_a_commit_waits_on_its_device_change`, `test_a_drag_under_way_when_commit_is_pressed_stops_where_the_commit_found_it`, `test_a_rename_still_open_is_in_the_commit_when_the_click_moves_no_focus`, `test_a_commit_pressed_offline_is_not_sent_and_holds_nothing`); `frontend/src/test/pages/TopologyEditorCommitTable.test.tsx` (`goes on to its end when the page is left while the %s is out`)
- **TOPO-UIFORK-19.** Every draft PUT, Commit, and restore the page sends carries its
  `write_order` (TOPO-ORDER-1; issues #2425 and #2426). The session id is random, made once
  per page load and held in memory alone, so a reload, and a second tab, are sessions of
  their own; a browser that offers no `crypto.randomUUID` sends no order. The numbers count
  the canvases sent to one reservation's fork, not the requests: the number goes up when
  the canvas differs from the last one sent, by the comparison the autosave uses
  (`canvasSignature`), and at every restore, after which the next canvas sent is a new one
  whatever it holds. They go on when the editor is left and opened again. A draft the server
  refuses as older than one it has stored is dropped with no message, and the draft status
  does not turn to a failure for it unless the canvas on screen is not stored and nothing is
  left that would send it. A Commit whose fork save got no answer, a 5xx other than a 503,
  or a 503 whose detail is not an object with an `error` of its own may still be stored: a
  toast that stays until dismissed, or until the next Commit starts, says `No usable answer
  came back, so this Commit may still be stored. Your canvas is unchanged. Commit again to
  make sure it is stored.` A 503 that has such an `error` says that this attempt was not
  stored, a save past its time among them (RES-FORK-26), and its `message` is shown; the same holds for a restore,
  which then leaves the canvas editable.

  The draft status turns to `Draft saved` only when the canvas on screen is the one known to
  be stored and no draft sent after that one is on its way. When a write ends and that is
  not so, the status says that a draft is being saved, or that saving failed. So a draft
  refused after its edit was undone is no failure. An edit made while the status is
  `Draft up to date` or `Draft saved` leaves it so until its own draft goes out.

  An earlier canvas that is on screen again is the newest one too, so the page counts it as
  stored only when no newer write may be stored after it. Once a draft or a Commit ended as
  one that may be stored, an edit back to the stored draft is sent like any other edit. When
  a draft ends as stored, or as one that may be, after a newer write already did, its answer
  does not say which of the two is stored, so the canvas on screen is sent unless both are
  known to have stored it. It is sent as well when a Commit that may be stored ends while a
  draft is on its way, and on leaving the page while a draft sent after the stored canvas is
  on its way. A canvas whose own draft got no answer is not sent again by itself: the next
  edit, or leaving, sends it.

  What stays open. A save sent before a reload belongs to another session than what is drawn
  after it, so it can still replace a draft made since, for as long as its `apply_by` leaves
  it (20 seconds after reservations forwarded it). An editor opened again does not know of a
  write of its last visit that got no usable answer: it shows what is stored when it opens,
  with the status `Draft up to date`, and that write can still be stored after it within its
  time. The next canvas sent from the editor is the newer one and stays. A draft sent on
  leaving the page that the server refuses is not stored, and no page is left to say so. A
  Commit whose answer was lost while nothing newer was stored can still be stored, and
  wired, within that time. And the time is last read before the commit starts, so a commit
  that itself takes longer than reservations' margin of 3 seconds is stored after the page
  was told it failed. \
  Enforced in: `frontend/src/lib/forkWriteOrder.ts` (`nextForkWriteOrder`, `canvasSignature`, `isForkCanvasSuperseded`); `frontend/src/api/reservations.ts` (`putForkCanvas`, `saveReservationFork`, `restoreForkVersion`, `forkWriteMayBeStored`); `frontend/src/lib/storedForkCanvas.ts` (`StoredForkCanvas`, `isStored`, `settle`); `frontend/src/hooks/useForkAutosave.ts` (`owedDraft`, `showEnd`, `putDraft`, `storedIsUnknown`); `frontend/src/hooks/useLiveEditCommit.tsx` (`ON_REFUSAL`); `frontend/src/lib/forkSaveRefusal.ts` (`forkSaveRefusal`); `frontend/src/lib/deviceSetAfterSave.ts` (`COMMIT_MAY_BE_STORED_TEXT`) \
  Pinned by: `frontend/src/test/lib/forkWriteOrder.test.ts` (`gives the same canvas the same number, however often it is sent`, `does not count what is no edit: a selection, and the path answers the page stores on a line`, `counts the edge layer chosen for the next line, which a draft stores too`, `counts a line moved to another side of its device`, `raises it for every canvas that differs from the last one, an earlier one sent again included`, `raises it for every restore and for the canvas after one, also when that was sent before`, `counts for each reservation alone, under one session id`, `is another session after a reload`, `names no session in a browser that offers no random id, rather than one the server refuses`, `is that 409 and nothing else`); `frontend/src/test/hooks/useForkAutosave.test.tsx` (`is dropped with no failure, and the status is the one of the canvas held now`, `leaves the failure of a newer draft standing, and sends nothing again`, `an older draft answered last is sent again when its canvas is on screen: the newer one may be stored over it`, `and whose edit is undone afterwards is replaced by the canvas on screen`, `and whose edit was undone while it was out is replaced without another edit`, `and is still out when the page is left on an earlier canvas is followed by that one`, `is sent again by nothing but an edit or leaving, and one the server refused owes nothing`, `with no usable answer: the draft refused as older does not leave the status at saving`, `with no usable answer: the draft taken does not say that it is still stored`, `that was stored: the draft taken before it is sent again when it is on screen`, `that was stored: leaving sends nothing, since the draft out is the older one`, `of the draft's own canvas that was stored: nothing is sent again`, `with no usable answer and no draft out: the canvas is sent on leaving, not before`, `the older one refused as older: not saved while the newer one is out`, `the older one refused for good, then undone: not saved while the newer one is out`, `the older one taken: not saved while the newer one, on screen, is out`, `taken while a newer edit waits, which is then undone: saved, and nothing is sent`, `refused for good after its edit was undone: the stored canvas is on screen, so it is saved`, `refused as older while a newer edit waits: that one is still to be sent, so no failure`, `refused as older though it is the newest: a failure, not saving for good`, `and is answered after a newer one, a still older one before it: it is sent again`, `and was sent twice, the second one lost: the answer to the first one sends it again`, `and is taken after a newer edit was made and undone at once: the canvas on screen is sent`, `and is committed then, and stored: the failure no longer stands`); `frontend/src/test/pages/TopologyEditorVersionViewWrites.test.tsx` (`a Commit answered 503 and stored late does not replace the draft made since, and the page said it may be stored`, `a Commit answered 503 and stored late does not replace the earlier draft its edit was undone to`, `a Commit answered 503, its edit undone, and the page left at once: opened again it shows what stays stored`, `the note that a Commit may be stored goes when the next Commit starts`, `a draft still on its way at the click of Commit is refused after it, without a word (the Commit's answer arrives: %s)`, `a draft of the Commit's own canvas sent while the Commit is out carries its number, so the Commit is taken after it`, `the numbers go on when the editor is left and opened again, so a write from before is still the older one`, `a restore is newer than every canvas sent before it and older than every one after`, `a Commit that failed with %s says what may have become of it`, `a restore asked for again after a lost answer is the newer one, so the first cannot land after it`, `a restore the server gave up as too late stored nothing: the page says so and the canvas stays editable`); `tests/e2e/test_live_edit_newest_canvas_playwright.py` (`test_a_commit_stored_late_does_not_replace_the_draft_made_since`, `test_a_commit_stored_late_does_not_replace_the_canvas_its_edit_was_undone_to`, `test_an_older_draft_refused_does_not_say_saved_while_a_newer_one_is_out`, `test_a_draft_that_arrives_after_the_commit_does_not_replace_its_canvas`)
- **TOPO-UIFORK-5.** An archived fork, or a fork while a version is previewed or compared
  or a restore is under way (TOPO-UIFORK-6) or unsettled (TOPO-UIFORK-15), or a Commit is
  out (TOPO-UIFORK-18), renders read-only. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`TopologyEditorPage`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`renders read-only when the fork is archived (ended reservation as-built)`, `previewing a fork version shows the history banner and locks editing (issue #622)`)
- **TOPO-UIFORK-6.** Restore is shown only for an `ACTIVE` reservation and asks for
  confirmation; a draft restored and not yet saved shows a chip from the fork's restore
  marker. The confirmation closes at once and nothing waits on the restore, so a failure
  is shown and never passed on (`restoreVersion` never rejects, so it leaves no unhandled
  rejection). The restore takes the version's canvas from the query cache when the cache
  holds it (a preview or diff of that version loaded it), and otherwise fetches it by a
  request of its own that leaves the cache as it was, so a failed fetch is never read as the open view's own failed load
  (TOPO-UIFORK-7), and a restore confirmed while the view's own fetch of that version is
  still out does not share that fetch. A version fetch that fails shows its text through
  `errorDetail` (`Failed to restore version` when it has none), once, and sends no
  restore; a restore that fails is shown by `useRestoreForkVersion`'s `onError`, once:
  a 4xx shows its text (the same fallback when it has none), and so does a 503 that says
  it was not stored (TOPO-UIFORK-19); any other failure, any other 503 included, says, in a toast that stays until dismissed, `No usable answer came
  back, so the draft may have been replaced with the restored version. Reload the page
  before editing to see the stored draft.`, since the reservations service answers 503
  for a cabling 5xx or a lost cabling answer, either of which may follow a restore
  cabling made (`forkWriteMayBeStored`, issue #1782). The fork is read again after any
  failed restore, without the message waiting for it, so the panel's restored-draft chip
  shows what is stored. A failed restore puts nothing on screen: the canvas, any preview or
  diff, and the view stay as they were (a view whose own load fails still exits as
  TOPO-UIFORK-7 says) (issue #1765). From its confirm until the restored canvas is on
  screen, the inventory read included, or the restore has failed, the restore holds the
  editor (issue #2241): the canvas is read-only; the live-edit bar's Commit is disabled
  and reads `Restoring version...`, and under a preview or diff there is no bar at all; and
  no draft is sent, on leaving included. An edit not yet sent is sent first, and the
  restore goes out only once every draft sent has been answered, so none can replace the
  restored draft. The view on screen and the restore end in one render with the restored
  canvas, which is then the draft's baseline: loading it sends nothing. After a restore
  that was not sent, or was refused, the canvas is editable again, and an edit whose draft
  failed is sent again. The hold always ends, since each wait has a bound of
  `FORK_RESTORE_TIMEOUT_MS` (15 seconds): one over everything the restore waits for before
  it is sent (the version, the reservation's devices, the drafts), one over its answer, and
  the inventory read's own (TOPO-UI-1). When the first runs out, no restore is sent, then
  or later, and a toast that stays until dismissed says `vN was not restored, because the
  server did not answer in time. Your canvas is unchanged. You can try the restore again.`
  When the second runs out, the request is aborted and the restore has failed with no
  answer, as above. While the browser reports no network the restore is not sent either:
  once its waits end, the canvas is editable again and a toast that stays until dismissed
  says `vN was not restored, because the browser is offline. Your canvas is unchanged. You
  can try the restore again once you are back online.` One already asked for is never
  paused for the network and sent later. A Commit and a restore never overlap in one
  editor (issue #2289): from a Commit's click until its last request is answered, Restore
  does nothing and says why (`Not available while a Commit is under way. Restore once it
  has ended.`; `aria-disabled`, so it keeps focus), a confirmation already open says the
  same and cannot be confirmed, and `restoreVersion` sends nothing. While a restore holds
  the editor (this rule, or TOPO-UIFORK-15), Use AI and the edge layer buttons do nothing and say `Not available
  while the canvas is read-only for a restore.`, and a proposal generated before it is not
  placed, with a toast that says so, since its bar would be hidden. \
  Enforced in: `frontend/src/hooks/useForkAutosave.ts` (`flush`, `forgetBaseline`); `frontend/src/components/topology-editor/LiveEditBar.tsx` (`isRestoring`); `frontend/src/components/topology-editor/ForkHistoryPanel.tsx` (`ForkHistoryPanel`, `RESTORE_WAITS_FOR_COMMIT_TEXT`); `frontend/src/pages/TopologyEditorPage.tsx` (`isCommitting`, `canvasHoldRef`, `heldControlText`, `proposalWhileHeldText`); `frontend/src/hooks/useForkVersionPreview.ts` (`restoreVersion`, `restoreNotSentText`, `restoreOfflineText`); `frontend/src/api/reservations.ts` (`useRestoreForkVersion`, `restoreForkVersion`, `forkWriteMayBeStored`, `FORK_RESTORE_TIMEOUT_MS`, `FORK_RESTORE_ANSWER_LOST_TEXT`); `frontend/src/api/client.ts` (`withClientTimeout`, `rejectOnAbort`); `frontend/src/lib/removalOutcome.ts` (`REFUSES_WITH_4XX_ONLY`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorVersionViewWrites.test.tsx` (`from %s, with the inventory read held: no Commit, then the restored canvas is committed`, `leaving before the restored canvas lands sends nothing over the restored draft`, `an edit not yet sent is stored before the restore is asked for, never after it`, `a refused restore gives Commit back, and an edit whose draft failed is sent again`, `a restore whose version cannot be read gives the canvas and Commit back, and is never sent`, `a restore from the live draft hides the proposal bar until it ends`, `%s never answered: at the bound the restore is given up unsent, and the canvas and Commit come back`, `answers just inside each bound restore as before, and no bound fires later`, `while a restore %s Use AI says why it does nothing, and a proposal generated before is not placed`, `a restore while the browser is offline is not sent, and an edit no draft has carried stays the person's to send`, `while a Commit waits on %s, no restore can be asked for or confirmed, and its canvas is the stored one`, `a refused Commit gives Restore back`); `frontend/src/test/api/restoreTimeout.test.ts` (`a restore whose 401 waits on a token refresh fails at the bound, and is not sent again when the refresh answers`); `frontend/src/test/api/reservationFork.test.tsx` (`a restore already asked for is never paused for the network (issue #2241)`); `frontend/src/test/hooks/useForkVersionPreview.test.tsx` (`a read of the held devices that never answers ends at the bound, with no restore sent (issue #2241)`, `a restore while the browser is offline, %s, is never sent and says so (issue #2241)`, `sends no restore while a Commit is out, whoever asks (issue #2289)`, `a restore keeps the view and reads as restoring until its canvas lands, then ends both in one render (issue #2241)`); `frontend/src/test/hooks/useForkAutosave.test.tsx` (`flush settles only once every draft PUT is answered, a refused one included`, `while disabled, a draft that failed is sent neither by flush nor on leaving`, `enabled again with nothing restored, a draft that failed is sent again`, `after forgetBaseline the canvas shown when enabled again is the baseline, a late Commit's markClean aside`); `frontend/src/test/components/LiveEditBar.test.tsx` (`disables commit and reads 'Restoring version...' while a restore is under way (issue #2241)`); `tests/e2e/test_version_view_writes_playwright.py` (`test_a_restore_offers_no_commit_until_its_canvas_is_loaded`, `test_restore_waits_for_a_commit_that_is_out`); `frontend/src/test/components/ForkHistoryPanel.test.tsx` (`while a Commit is out Restore says why, keeps focus, and does nothing, its open confirmation included (issue #2289)`, `renders Restore only for an ACTIVE reservation`, `Restore opens a confirm dialog and only calls restoreVersion after confirming`, `shows a draft-restored chip derived from draft_restored_from_id, not a new version row`); `frontend/src/test/hooks/useForkVersionPreview.test.tsx` (`a version fetch %s shows the failure once, sends no restore, changes nothing, and fulfils`, `a restore %s shows the failure once, keeps the preview on screen, and fulfils`, `a restore %s reads the fork again, and the failure shows while that read is still held (issue #1782)`, `a restore of the version on preview uses the canvas the preview holds and fetches nothing`, `a version fetch that fails while another version is on preview shows one toast and keeps that preview`, `a restore clicked while the preview's fetch of that version is out sends its own fetch: its failure is one toast, and the preview still lands`)
- **TOPO-UIFORK-7.** Preview flushes the autosave, loads the version as a hydrated ghost
  canvas (marked `isPreview`, TOPO-UI-40), and exit restores the live canvas, an AI
  proposal under review and its bar included; closing the panel exits the preview, and a
  failed fetch exits with a toast. The panel's close button and the toolbar's History
  button close it through the same handler, so closing it either way ends a preview or a
  diff and leaves the live draft editable (issue #1908). \
  Enforced in: `frontend/src/hooks/useForkVersionPreview.ts` (`useForkVersionPreview`); `frontend/src/pages/TopologyEditorPage.tsx` (`closeForkHistory`) \
  Pinned by: `frontend/src/test/hooks/useForkVersionPreview.test.tsx` (`startPreview flushes the autosave before hijacking the canvas store`, `preview loads the fetched version's canvas, ghosted as a preview, hydrated first`, `exit restores the preserved live draft and resets to idle`, `a failed preview fetch exits back to idle and shows an error toast`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`closing the history panel while previewing also exits the preview (issue #622 review)`, `closing the history panel by $route while a $view is up ends it and unlocks the canvas (issue #1908)`)
- **TOPO-UIFORK-8.** The fork diff matches lines by source node, target node, and both
  port names (not the edge id) with multiset counting, and compares routes as raw text. In
  the diff lists a line's port names (`<layer>: <port> - <port>`, or the one name it has;
  `<layer>: unnamed ports`, with no isolate, when both are null or absent) and the device named in
  `Routing changed on <device>: +A routes, -B routes` each sit in a `<bdi>` holding
  `containedText` of it and broken anywhere (`BREAK_ANYWHERE_CLASS`; CONVENTIONS, Toasts)
  (issue #1854). \
  Enforced in: `frontend/src/lib/forkDiff.ts` (`edgeIdentityKey`, `diffForkCanvases`); `frontend/src/components/topology-editor/ForkHistoryPanel.tsx` (`ForkHistoryPanel`); `frontend/src/lib/operatorText.ts` (`containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/lib/forkDiff.test.ts` (`does not report churn for the same wire re-drawn under a new edge id`, `uses multiset semantics for same-key edges, not set membership (coordinator review)`, `differs when the port names differ`, `reports a change when the destination text differs, even if it would canonicalize to the same network`); `frontend/src/test/components/ForkHistoryPanel.test.tsx` (`renders the added/removed lists from a resolved diff result`, `renders the routing-changed line with the device's label and the added/removed counts`, `holds a port or device name with a stray U+2069, an open isolate, and a separator in its <bdi>, each line around it exact (issue #1854)`, `reads 'unnamed ports' for a line whose port names are both null or both absent, with no isolate (issue #1854)`)
- **TOPO-UIFORK-9.** A successful commit shows the version and the released, built, and
  unchanged counts, with the skipped attachment count only when above zero, and a
  `Routes released N, built M` line from `l3_routes_released` and `l3_routes_built`
  when either is above zero (a missing field reads as 0, issue #1321). When the
  save lists `constrained_edges_skipped` (TOPO-FORK-18), the toast names each such line
  as device name and port to device name and port ("any port" for an unconstrained
  side, whose port is null or empty) outside the expandable detail, and the toast stays
  until dismissed (issue #1007). The expandable released and built lists name each end
  the same way, `<device> <port> to <device> <port>` (issue #2140). Every device is
  named from one map (`forkSaveDeviceLabels`): each device of the saved canvas as the
  canvas draws it, and under it each device of the fork as it was stored before the
  save, so a line released with a device the save took off the canvas keeps its name;
  a saved label wins. A device the map does not hold reads `Unknown device` and one it
  labels with an empty name `Unnamed device` (`forkDeviceText`); a device's id is never
  shown. In a skipped line a device's name and a port's name each go through `isolated`
  (`containedText` of it between U+2068 and U+2069; the words and "any port" do not),
  and in the expandable detail each device's name and each port's name sit in a `<bdi>`
  holding `containedText` of it and broken anywhere (`BREAK_ANYWHERE_CLASS`;
  CONVENTIONS, Toasts), the words outside any `<bdi>` (issue #1854). \
  Enforced in: `frontend/src/components/topology-editor/ForkSaveResultToast.tsx` (`ForkSaveResultToast`, `DeltaRow`, `DeltaEnd`); `frontend/src/lib/forkSaveResult.ts` (`skippedEdgeText`, `forkDeviceText`, `forkSaveDeviceLabels`); `frontend/src/lib/canvasValues.ts` (`UNKNOWN_DEVICE_LABEL`, `UNNAMED_DEVICE_LABEL`); `frontend/src/hooks/useLiveEditCommit.tsx` (`toastSaved`); `frontend/src/lib/operatorText.ts` (`isolated`, `containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/components/ForkSaveResultToast.test.tsx` (`shows the version and released/built/unchanged counts`, `omits the element attachments clause when the count is undefined or zero`, `shows the element attachments clause when the count is greater than zero`, `names each line the save could not wire on its chosen ports (issue #1007)`, `pluralizes and falls back to 'Unknown device' and 'any port', never an id (issue #2140)`, `omits the not-wired block when the list is absent or empty`, `L3 routes only: a routing-only commit reports the routes it built and released`, `mixed: wires on every layer plus routes are all reported`, `all zero: only the connection line, no route line`, `an older response without the route fields reads as zero routes`, `names each end of a released and a built line by its device's name, each name in its own <bdi>`, `a device %s reads as words outside any <bdi>, never its id`, `names one end and words the other when the map holds only one`, `forkDeviceText answers a name, or words for a missing, empty, or non-own label`, `forkSaveDeviceLabels keeps a stored device the save took off, and a saved label wins`, `forkSaveDeviceLabels reads stored nodes by shape: no element, no node without a device id, a name only as text`, `forkSaveDeviceLabels with no stored canvas is the saved labels`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`the save toast names each device as the canvas draws it, one stored with no name included (issue #1784)`, `the save toast names a device the save took off the canvas by its stored name (issue #2140)`); `tests/e2e/test_fork_save_skipped_edge_playwright.py` (`test_fork_save_toast_names_a_line_on_unjoined_ports`); `frontend/src/test/components/ForkSaveResultToast.test.tsx` (`skippedEdgeText uses the label map and defaults to an empty one`, `skippedEdgeText holds a name with a stray U+2069, an open isolate, or a separator inside its isolate (issue #1854)`, `skippedEdgeText reads an empty port name as 'any port' and an empty label as 'Unnamed device', never an empty isolate (issues #1854, #2140)`, `holds a port name with a stray U+2069, an open isolate, or a separator in its <bdi>, the line around it exact (issue #1854)`)

- **TOPO-UIFORK-10.** The `invalid_edges` of the newest draft PUT, when the canvas on
  screen is still the one that PUT carried, mark each named line red with its reason in
  words (`no_port_path` reads `no cable path on the chosen ports`) and the reason on
  hover; a bundle with such a member goes red. The mark ranks above a reachable device
  pair, so a line on two cabled ports no cable joins is shown red before the save. It
  stays until a later PUT answers otherwise, a successful commit replaces the
  `no_port_path` marks with the save's `constrained_edges_skipped` (other reasons stay),
  and every canvas replacement (load, preview, diff, restore) clears it. A draft PUT or a
  Commit answered while a version or a diff is on screen marks none of its lines. The mark lives
  only on the copies React Flow renders, never in the store or the persisted canvas,
  and it does not block Commit: the live-edit bar states the count instead, since the
  save wires the other lines (issue #1066). \
  Enforced in: `frontend/src/lib/edgeProblems.ts` (`serverEdgeProblemsFrom`, `applySkippedConstrainedEdges`, `withServerEdgeProblems`, `stripServerEdgeProblem`); `frontend/src/hooks/useForkAutosave.ts` (`onDraftValidated`); `frontend/src/pages/TopologyEditorPage.tsx` (`loadCanvasAndClearRouteProblems`, `handleDraftValidated`, `serverOnlyInvalidEdgeCount`); `frontend/src/components/topology-editor/edges/edgeStatus.ts` (`resolveEdgeStroke`); `frontend/src/components/topology-editor/LiveEditBar.tsx` (`serverInvalidEdgeCount`) \
  Pinned by: `frontend/src/test/lib/edgeProblems.test.ts` (`maps each reported edge id to its reason`, `replaces every no_port_path verdict with the save's skipped list and keeps other reasons`, `overlays the reason on copies of the matched edges only, never mutating the input`); `frontend/src/test/hooks/useForkAutosave.test.tsx` (`drops an older PUT's answer that settles after a newer PUT was sent`, `drops an answer for a canvas that changed while the PUT was in flight`, `never calls back after unmount`); `frontend/src/test/pages/TopologyEditorForkServerEdges.test.tsx` (`paints a line the draft PUT reported, inside its bundle, without touching the store`, `stays red until the next PUT answer says otherwise`, `clears the verdicts when a fork-history preview replaces the canvas, and they do not return on exit`, `a fork save refreshes the no_port_path verdicts from its skipped list and keeps the others`, `a Commit answered while a version is on screen paints none of its lines (issue #2241)`); `frontend/src/test/pages/TopologyEditorWiring.test.tsx` (`a replace on a real edge strips the render-only server reason before the store sees it (issue #1066)`); `frontend/src/test/components/LayerEdge.test.tsx` (`renders red with the server's reason, above a reachable device pair`); `frontend/src/test/components/LiveEditBar.test.tsx` (`states server-reported lines without blocking commit`); `tests/e2e/test_fork_save_skipped_edge_playwright.py` (`test_fork_save_toast_names_a_line_on_unjoined_ports`)
- **TOPO-UIFORK-11.** Live edit reads its reservation by id (`GET /reservations/{id}`,
  owner only, RES-VIEW-1), never by scanning a page of the owner's list; for an admin or
  superadmin a 404 from it is followed by the admin lookup (`GET /reservations/?all=true`
  with the exact `id` filter, RES-LIST-16, RES-VIEW-4), so an admin edits another user's
  reservation here as its owner does (issue #2164), and a lookup with no row of that id
  is a failed read;
  that read
  supplies the header's purpose (`Editing reservation (<purpose>)`, or
  `As-built (read-only) (<purpose>)` for an archived fork, the purpose in a `<bdi>`
  holding `containedText` of it and carrying `BREAK_ANYWHERE_CLASS`, CONVENTIONS, Toasts,
  issue #1854; a reservation with no purpose, or one not read, adds no parenthesis), the
  `ACTIVE` status that shows Restore, and the current device set the pre-save add unions
  with the canvas (TOPO-UIFORK-2); the add's PATCH, sent by an admin on another user's
  reservation, adds only devices the owner can see (`reservations.md`, RES-PATCH-7), and
  the draft's autosave (`PUT /reservations/{id}/fork/canvas`) names only such devices
  too (RES-FORK-4). The palette marks the devices those two would refuse; a drop, an
  "Add to canvas" press, and Modify on an AI proposal place none that is marked
  (TOPO-UI-3, TOPO-UI-4, AI-UI-5, issue #2169). A refused draft therefore holds a device
  placed while the marks were not in hand, one a restored fork version brought back, or
  one taken from the owner's view since the marks were read; never one of an AI proposal
  still under review, which is in no draft (TOPO-UI-39). The debounce sends no second PUT for a draft the server refused with
  403 (an edit sends the next one; leaving the editor or opening a history view sends an
  unsaved draft once, as it does any); while the canvas it refused is on screen the live-edit bar reads
  `Draft not saved: <the server's sentence>. Remove the devices the owner cannot see from the canvas to save the draft.`
  with Commit left as it was, and once the canvas is back to the stored draft the draft
  status reads `Draft saved`. Commit stays disabled, reading
  `Loading reservation...`, until the read lands. A failed read keeps it disabled under a
  red line: the 404 a regular user who is not the owner gets reads
  `Only the reservation's owner or an admin can commit from this editor`, and any other failure says
  the reservation could not be loaded and to reload the page. A commit triggered anyway
  sends neither the device-set PATCH nor the fork save, so the union is never computed
  without the reservation's own set (issue #1319). A copy already read stays in force when
  a later background refetch fails: Commit stays enabled, and
  the server still refuses a save or PATCH for a reservation that has left `ACTIVE`
  (RES-FORK-6). The device set a PATCH names is read again right before it
  (TOPO-UIFORK-17), so a Commit that adds a device sends nothing while that read fails. \
  Enforced in: `frontend/src/api/reservations.ts` (`useReservation`, `fetchReservationAsAdmin`); `frontend/src/lib/reservationStatus.ts` (`reservationReadAs`, `NOT_OWNER_COMMIT_TEXT`); `frontend/src/pages/TopologyEditorPage.tsx` (`reservationStatus`, `ChipPurpose`); `frontend/src/hooks/useLiveEditCommit.tsx` (`reservationToCommit`, `NO_RESERVATION_TEXT`); `frontend/src/components/topology-editor/LiveEditBar.tsx` (`LiveEditReservationStatus`, `reservationStatus`, `autosaveRefusal`); `frontend/src/hooks/useForkAutosave.ts` (`refusal`, `DRAFT_REFUSED_FALLBACK`) \
  Pinned by: `frontend/src/test/hooks/useForkAutosave.test.tsx` (`holds the server's sentence for the refused canvas and sends no second PUT`, `drops the sentence once the canvas changes, and a return to the stored draft is saved`, `names no refusal for a failure that is not a 403`); `frontend/src/test/components/LiveEditBar.test.tsx` (`states a refused draft in the server's words with what to do, and leaves commit enabled`, `says nothing of a refusal when there is none`); `frontend/src/test/pages/TopologyEditorForkReservationLookup.test.tsx` (`a reservation past the owner's first 500 still drives the header, Restore, and the device-set union`, `a failed read keeps Commit closed and sends neither the PATCH nor the fork save`, `a reservation the caller may not read (404 for a regular user who is not the owner) fails closed and says only the owner or an admin can commit`, `an %s reads the reservation through the admin lookup, sees Restore, and commits the union`, `a regular user who is not the owner makes no lookup and cannot commit`, `an admin's lookup that finds no such reservation fails closed with the reload advice`, `a cached reservation stays loaded when a background refetch fails, and a Commit that adds sends nothing until the set can be read again`, `while the read is in flight Commit waits for it, then commits with the full set`); `frontend/src/test/components/LiveEditBar.test.tsx` (`disables commit and reads 'Loading reservation...' while the reservation is loading`, `a failed reservation read disables commit and says so`, `a read refused as not the owner's says only the owner or an admin can commit, with no reload advice`); `frontend/src/test/api/reservations.test.tsx` (`useReservation reads exactly the reservation named and never the list`, `useReservation is an error, not empty data, when the read is refused`, `a mutation that invalidates ['reservations'] refetches useReservation`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`holds a purpose with a stray U+2069, an open U+2067, and a separator in its <bdi>, the words around it in order`, `reads a plain purpose unchanged, the text the Playwright smoke test matches`, `adds no parenthesis for a reservation with no purpose`, `the as-built chip holds the purpose the same way, and adds nothing for no purpose`, `the as-built chip adds no parenthesis for a reservation with no purpose`)
- **TOPO-UIFORK-12.** A failed fork read in live edit, with none read by this mount of the page, renders
  no canvas, no live edit bar, and no `Editing reservation` chip, only the reason and a
  `Back to reservations` button that opens the Reservations page (issue #2067). A 404 on
  a reservation the editor has read as ended, `COMPLETED`, `CANCELLED`, or `FAILED`
  (RES-FORK-5: only an `ACTIVE` reservation creates its fork on a read), reads
  `This reservation has no as-built record: it ended before its topology was set up.`;
  a 404 on one it has read as not started, `PENDING` or `PENDING_PROVISION`, whose fork
  arrives when it activates, is the load error below with Retry and, above it,
  `This reservation has not started, so its topology is not set up yet. Retry once it is active.`;
  a 404 while the reservation read is still out waits for that read; any other failure,
  a 404 on an `ACTIVE` reservation or on one the editor could not read included, is the
  `LoadError` strip `Could not load this reservation's topology.` with the server's
  reason and Retry, and a Retry that succeeds loads the fork. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`TopologyEditorPage`); `frontend/src/lib/forkLoad.ts` (`forkLoadFailure`, `NO_AS_BUILT_RECORD_TEXT`, `NOT_STARTED_TEXT`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`says a %s reservation with no fork has no as-built record, and offers the way back`, `says a %s reservation has not started, never that it ended, and offers Retry`, `shows a load error with the server's reason and Retry for a 503, and loads the fork when Retry succeeds`, `calls a 404 on an ACTIVE reservation a load error, not a missing as-built record`, `calls a 404 a load error when the reservation itself cannot be read`); `frontend/src/test/lib/forkLoad.test.ts` (`is no-as-built for a 404 on a %s reservation`, `is not-started for a 404 on a %s reservation`, `is failed for a 404 on an ACTIVE reservation`, `waits on a 404 while the reservation read is out, and is failed once it failed`, `is failed for any other failure (%#)`)
- **TOPO-UIFORK-14.** While a version or a diff is on screen in live edit, the person's
  draft is the one kept for Exit (`keptDraft`), and it is the only canvas the page sends:
  the draft autosave, its flush before the next view and on leaving, and a Commit already
  out all carry it, and none carries the canvas on screen (issue #2241). Commit is not
  offered: the live-edit bar gives way to the preview bar, which says so. The same value,
  `persistableCanvas`, is the plain editor's (TOPO-UI-41). \
  Enforced in: `frontend/src/hooks/useForkVersionPreview.ts` (`keptDraft`); `frontend/src/pages/TopologyEditorPage.tsx` (`persistableCanvas`); `frontend/src/hooks/useLiveEditCommit.tsx` (`isCanvasReplaced`); `frontend/src/components/topology-editor/ForkVersionPreviewBar.tsx` (`ForkVersionPreviewBar`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorVersionViewWrites.test.tsx` (`an edit flushed into a preview is the only draft: %s sends no version`, `a Commit answered while a version is on screen: leaving sends no version`, `a draft refused by the network during a preview is still the person's to send on leaving`, `a draft that failed is still sent when the page is left from inside the preview`)
- **TOPO-UIFORK-15.** A restore that was sent and got no answer saying what became of it
  (none within its bound, a network error, or anything but a 2xx, a 4xx, or a 503 that says
  it was not stored, TOPO-UIFORK-19) may have replaced the stored draft. The canvas held
  here is older than the restored one, but sent now it would carry a higher number, and the
  server would take it (TOPO-ORDER-1). The page therefore sends
  neither: the canvas stays read-only, no draft is sent, on leaving included, and the
  live-edit bar disables Commit, shows no draft status, and says `vN may already be stored
  as the draft, so this canvas is read-only and cannot be committed. Reload the page to see
  the stored draft, or restore vN again.` It shows also while an AI proposal is under
  review, whose own bar is hidden then. No Commit pressed earlier can still be out, since a
  restore is not sent during one (TOPO-UIFORK-6). The state ends once a later restore
  lands; one that is refused leaves it. It ends too when the editor is left: opened again,
  with or without a reload, the editor reads the stored fork first and shows nothing
  editable until it has (TOPO-UIFORK-16). A restore the server stores only after that read
  is not seen by the page: nothing tells it that the draft changed (issue #2241). It is
  refused once a later canvas of this page load is stored (TOPO-ORDER-1). \
  Enforced in: `frontend/src/hooks/useForkVersionPreview.ts` (`unsettledRestore`); `frontend/src/pages/TopologyEditorPage.tsx` (`isHeldByRestore`); `frontend/src/hooks/useLiveEditCommit.tsx` (`isCanvasReplaced`); `frontend/src/components/topology-editor/LiveEditBar.tsx` (`restoreUnsettledText`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorVersionViewWrites.test.tsx` (`a restore %s, from %s: the restore ends, and no draft and no Commit carries the canvas from before it`, `after a restore with no answer, restoring again brings editing and Commit back on the restored canvas`, `a proposal under review does not hide why the canvas is held`); `frontend/src/test/components/LiveEditBar.test.tsx` (`disables commit and says why, with no word on the draft, after a restore no answer settled (issue #2241)`); `tests/e2e/test_version_view_writes_playwright.py` (`test_after_a_restore_whose_answer_is_lost_nothing_replaces_the_restored_draft`)
- **TOPO-UIFORK-16.** The live editor never lets a person edit, autosave, or Commit from a
  copy of the fork that this mount of the page did not read from the server (issue #2241).
  A draft PUT and a Commit do not say which stored draft they were made from, only which
  version (TOPO-UIFORK-20), so an edit of an older copy would replace the stored draft with no
  refusal. Each mount reads the fork under a query key of its own, so
  an answer cached by an earlier visit, or a read that visit left under way, is never
  used. Until the read has answered the canvas is empty, covered, and not editable, and
  Commit reads `Loading fork...`; when it fails, the page shows the load error of
  TOPO-UIFORK-12 and no canvas, whatever an earlier visit read. The read first waits for
  each write of the fork that an earlier visit in the same tab still has under way (a
  draft PUT, a Commit from its click to its last answer, a restore from its confirm to its
  end), since it could otherwise answer with the draft from before one; an attempt at the
  read fails when they have not settled within `FORK_RESTORE_TIMEOUT_MS` (15 seconds), and
  the app tries a failed read once more before it shows the error. Only writes of
  the account signed in when the editor opens are waited for. One still under way at a
  sign-out or a change of account counts for 15 seconds more at most, since an answer that
  arrives while its account is not signed in is dropped (IAM-UI-2 in
  `identity-and-access.md`); after that an editor opens without waiting for it. Another tab's or
  another person's writes are not waited for: of the drafts of two editors the last one stored
  stays (ADR 0006), and an editor opened then shows that one, whoever drew it; a Commit made
  from an older version is refused (TOPO-UIFORK-20). Only the writes of one page load have an
  order (TOPO-ORDER-1). A plain topology may open on a cached copy,
  since its Save names the revision that copy was read at and is refused when the
  topology was stored again since (TOPO-UI-37). \
  Enforced in: `frontend/src/api/reservations.ts` (`useReservationForkToEdit`, `trackForkWrite`, `putForkCanvas`, `releaseForkWrites`); `frontend/src/queryClient.ts` (`resetOnSignOut`); `frontend/src/pages/TopologyEditorPage.tsx` (`useReservationForkToEdit`, `trackForkWrite`); `frontend/src/hooks/useForkVersionPreview.ts` (`restoreVersion`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorVersionViewWrites.test.tsx` (`after a restore with no answer that %s`, `after an edit the autosave stored, %s, with no restore at all`, `while the read is out nothing is editable and the bar says it is loading`, `when the read fails the load error stands, no canvas does, and Retry opens the stored draft`, `%s still out from the visit before is answered before the fork is read`, `a write from the visit before that is never answered ends the wait at the bound, in the load error`, `the plain editor opened on a cached copy cannot store it over a newer topology`, `%s still out is not waited for by the editor opened next, and nothing follows its answer`, `%s still out is waited for by the same account's next editor`, `a write never answered holds the same account's next editor until 15 seconds after the sign-out, then it opens`, `the editor's wait for earlier writes goes on to its read by account: %s`); `tests/e2e/test_version_view_writes_playwright.py` (`test_the_live_editor_opened_again_keeps_the_edit_stored_before`, `test_after_a_restore_whose_answer_is_lost_nothing_replaces_the_restored_draft`)
- **TOPO-UIFORK-17.** A Commit changes the reservation's device set only by what the person
  did on the canvas (issue #2320). A device the canvas draws and the reservation does not
  hold is added. A booked device the canvas does not draw is taken off only when the
  person took it off the canvas, which is so for:
  - a device the fork's canvas held when this page opened it or last committed it, one of
    the version last restored onto it since, and one a Commit of this page added, also
    when no save followed;
  - a device a Commit of this page took off whose removal was refused or not confirmed:
    the next Commit takes it off;
  - a device the opened draft did not draw and the saved version it was edited from did,
    taken off in an earlier visit, when it was on the reservation as that version was saved
    (`device_added_at`, RES-VIEW-11, no later than the version's `created_at`). That version
    is the one the draft names (`draftOfVersion`, TOPO-UIFORK-4). It is read for this only
    when a booked device could be decided by it, and the reservation is read again before
    such a device is taken off.

  Every other booked device stays, and no request leaves it out and no message names it as
  taken off: a dynamic instance (TOPO-INST-4), a device added with Edit Resources, by its owner or an admin,
  one the topology stopped drawing before activation, one removed and added again since the
  draft's version, which that version still draws when the removal released no wire
  (TOPO-FVER-4), and one that only a version newer than the draft's own draws, since an
  editor opened before that version was committed stored its older canvas over the draft. It
  leaves by Edit Resources, and the page does not say that it stays. What cannot be told is
  not taken off: a device whose join time the answer does not give; any device the opened
  canvas did not draw when the fork had no stored canvas, or its draft names no version or
  one that is not listed; and, once the page has been left before a Commit, a device whose
  removal was not accepted after the save, and one the draft lacks and its version does not
  draw. So these devices stay booked with no message, and leave by Edit Resources:
  - One a restored version lacks, when the page is left before the Commit and before an edit
    that the page stores: a restored draft names no version, and an editor opened before the
    last Commit may have made the restore.
  - One deleted in live edit when the page is left before the Commit and its draft names
    version 0. That is so when Edit Resources had taken another device off the draft and no
    wire of it was released, so that the draft lacks a device its version draws, and when
    the version of a draft that named none could not be read, or not in time.
  - One deleted by a page of an older release and not committed: its draft names none.
  - One that only a version restored in an earlier visit draws, or that a Commit added whose
    save was refused, deleted in that visit, when the page is left before the next Commit: a
    restore does not change the name, and the draft's version does not draw it.

  When the draft's version is needed and cannot be read, nothing
  is sent, and the page says `Could not read the saved version your draft was edited from,
  so nothing was committed. Commit again to retry.` A PATCH names the whole set, so each one
  is made from the set as read right before it: a device added elsewhere while the editor is open stays.
  When that read fails before an add, or the read that comes before a device is taken off by
  its draft's version does, nothing is sent and the page says the reservation could not be
  loaded; when it fails after the save, the message is that of a removal not accepted
  (TOPO-UIFORK-2). A change made elsewhere between that read and the PATCH is not
  seen: the PATCH names no version of the set. \
  Enforced in: `frontend/src/hooks/useCanvasDevicesHeld.ts` (`useCanvasDevicesHeld`); `frontend/src/pages/TopologyEditorPage.tsx` (`handleDraftReplaced`); `frontend/src/hooks/useLiveEditCommit.tsx` (`devicesTakenOff`, `addDevices`, `removeDevices`); `frontend/src/hooks/useForkVersionPreview.ts` (`onDraftReplaced`); `frontend/src/api/reservations.ts` (`readReservationDeviceIds`, `readReservationAgain`); `frontend/src/lib/deviceSetAfterSave.ts` (`COMMITTED_CANVAS_UNREAD_TEXT`, `RESERVATION_UNREAD_COMMIT_TEXT`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorCommitDeviceSet.test.tsx` (`%s, which the canvas does not hold (issue #2320)`, `a device the person took off the canvas leaves the reservation (issue #2320)`, `a device the person did not take off stays (issue #2320)`, `a Commit that would leave no device is refused before anything is sent`); `tests/integration/test_device_set_patch_wiring.py` (`test_a_device_added_again_joined_after_the_version_that_draws_it`); `tests/integration/test_dynamic_resources.py` (`test_an_instance_a_commits_canvas_lacks_stays_booked_and_drawn`); `tests/e2e/test_live_edit_removal_playwright.py` (`test_a_booked_device_the_canvas_never_drew_stays_through_a_commit`); `tests/e2e/test_live_edit_older_canvas_playwright.py` (`test_an_instance_committed_in_another_tab_stays_when_an_older_canvas_is_committed`)
- **TOPO-UIFORK-20.** A Commit names the version its canvas was made from, and one that is
  refused because a newer version changed the wiring offers the way out (issue #2387).
  - Each draft PUT, Commit, and restore the page sends carries `made_from` (TOPO-ORDER-4). Its
    version is the fork read's `draft_from_version` when the page opened the fork, and goes up,
    never down, to each version a Commit of this page stored and each one restored here. Its
    `canvas_id` is made anew each time the editor opens. A browser with no `crypto.randomUUID`
    sends the version alone.
  - The 409 `fork_version_changed` shows no toast. A dialog titled `A newer version was
    committed` reads `vN of this reservation's wiring was committed after the canvas on this
    screen was made, so this Commit stored nothing. Reload puts vN on the canvas and drops the
    changes on this screen. Overwrite commits this canvas in place of vN.`, with `Keep editing`,
    `Reload`, and `Overwrite`. Under `Overwrite releases:` it shows the two lists of the refusal
    and the devices: `Line <device> <port> to <device> <port>` (`any port` for one nobody
    chose), `Route to <destination> on <device>`, and `Device <device>, from the reservation` for each device
    the Commit takes off (TOPO-UIFORK-17); or it reads `Overwrite releases no line, route, or
    device.` A device reads as the canvas draws it, else by the batch read of TOPO-UIFORK-13.
    The list scrolls in place and takes the focus, so the arrow keys scroll it. Devices the
    Commit had added before its save are named after `Added to the reservation before this
    Commit was refused. Your next Commit from this editor takes off each one the canvas does not
    draw then:`. One the reservation already held when the Commit read it again, right before it
    added them, is not named: somebody else booked it. A body that is not in shape is a toast
    with its message. A version's preview or a diff opened while the Commit was out ends as the
    dialog opens, and the History panel is read again.
  - Overwrite sends the same canvas once more, naming the version the dialog shows, and then
    takes off the devices it listed and no other. When a still newer version refuses it, the
    dialog shows that one and its list. Any other end closes the dialog and is told as for any
    Commit. Only a stored Overwrite counts that version as seen, so after another end the next
    Commit asks again.
  - Reload restores that version onto the draft (TOPO-UIFORK-6), whose holds, time limits, and
    messages apply, so the canvas draws every instance (TOPO-INST-2), the restored-draft chip
    shows, and the version the next Commit stores carries the restore marker. The toast is `vN
    is on the canvas. The changes that were on this screen were dropped.` The next Commit takes
    off no device only because an earlier canvas of this page drew it; one this page added with
    a refused Commit, or owes the reservation from an earlier one, it does. A Reload that
    changed nothing keeps the dialog, and one with no usable answer closes it over the read-only
    canvas of TOPO-UIFORK-15.
  - Keep editing, the cross, and Escape close the dialog and send nothing. While Overwrite or
    Reload is out its three buttons are disabled, and the cross and Escape do nothing. Overwrite
    pressed while the browser reports no network sends nothing and keeps the dialog.
  - It is another refusal than TOPO-INST-7's, which is a toast with its own sentence and comes
    after it. \
  Enforced in: `frontend/src/lib/forkCanvasOrigin.ts` (`forkCanvasOpened`, `forkVersionSeen`, `forkCanvasOrigin`); `frontend/src/api/reservations.ts` (`putForkCanvas`, `saveReservationFork`, `restoreForkVersion`, `forkVersionChangedDetail`); `frontend/src/lib/forkSaveRefusal.ts` (`forkSaveRefusal`); `frontend/src/hooks/useLiveEditCommit.tsx` (`useLiveEditCommit`, `storeCanvas`, `ON_REFUSAL`, `recordSaved`); `frontend/src/hooks/useForkVersionPreview.ts` (`runRestore`, `restoreVersion`); `frontend/src/hooks/useCanvasDevicesHeld.ts` (`useCanvasDevicesHeld`); `frontend/src/pages/TopologyEditorPage.tsx` (`handleVersionReload`); `frontend/src/components/topology-editor/ForkVersionChangedDialog.tsx` (`ForkVersionChangedDialog`); `frontend/src/lib/forkVersionConflict.ts` (`NEWER_VERSION_TITLE`, `newerVersionText`, `OVERWRITE_RELEASES_LABEL`, `OVERWRITE_RELEASES_NOTHING_TEXT`, `ALREADY_ADDED_LABEL`, `reloadedText`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorForkNewerVersion.test.tsx` (`is refused, keeps the drawing, says so in a dialog and in no toast`, `lists each line, route, and device Overwrite would release, by name`, `names a port nobody chose as any port, and a device only the newer version draws`, `lists %s when that is all Overwrite would release`, `says so when Overwrite would release nothing`, `%s sends nothing, and the next Commit asks again`, `the newer version is in the History panel once the Commit was refused`, `sends the same canvas naming the version it was shown, and the next Commit names its own`, `is refused again for a still newer version, and then shows that one's list`, `takes off the devices it listed, after the save, and no other`, `that ends with %s closes the dialog, says why, and the next Commit asks again`, `sends nothing while the browser is offline, and the dialog stays`, `holds the dialog while it is out`, `is waited for by the editor opened again while it is out`, `puts the newer version on the canvas and the next Commit of it is taken and releases nothing`, `makes an edit after it a draft of the newer version`, `draws an instance the newer version lacks`, `drops what the person took off: a device the newer version does not draw stays booked`, `leaves a device on that an earlier visit's draft had taken off, when the newer version does not draw it`, `lets the person take a device of the newer version off afterwards`, `keeps what an earlier Commit still owes: a device it could not take off`, `does not take off a device that a stored Commit had added`, `names the devices the refused Commit had added, and the next Commit takes them off again`, `leaves a device somebody else booked meanwhile on the reservation, and the dialog does not claim it%s`, `after an add with no answer, the next Commit knows a device %s`, `that fails keeps the dialog and the drawing`, `with no usable answer closes the dialog over a canvas that cannot be sent`, `edit, Commit, edit, Commit: each names the version the one before it stored`, `a Commit whose answer was lost does not refuse the next one`, `a draft of an earlier visit names the version it was made from, and its canvas is a new one`, `a restored version is committed over the newest one the page holds`, `the draft another editor left is committed as made from its own version, and is refused`, `a refusal that arrives over a version's preview ends it: the person decides on their own canvas`, `a fork answered without the version it was made from is committed as made from the first`); `frontend/src/test/lib/forkCanvasOrigin.test.ts` (`is nothing for a fork no editor opened, and seeing a version does not open it`, `goes up with each version the person has in view, and never down`, `names the version the person chose to replace for that one Commit alone`, `gives a canvas that is opened again an id of its own, and may name an older version`, `is kept for each fork on its own`, `names the version alone in a browser that makes no random id`); `frontend/src/test/lib/forkSaveRefusal.test.ts` (`a newer version that is not in shape is told by its message: %j`); `tests/e2e/test_live_edit_newer_version_playwright.py` (`test_reload_takes_the_newer_version_and_releases_nothing`, `test_overwrite_releases_what_it_listed_and_the_first_is_told_in_its_turn`, `test_keep_editing_and_a_reload_of_the_page_do_not_get_around_the_question`, `test_a_lone_editor_is_never_asked`)
- **TOPO-INST-4.** In live edit no Commit takes a dynamic instance off the reservation, since
  that destroys the machine; only Edit Resources does (issue #2652).
  - Delete leaves the node of an instance the reservation booked and holds where it is, with the lines only
    it would have taken, and takes the rest of the selection. The toast reads `<name> stays on
    the canvas: this reservation made it, and only Edit Resources on the reservation gives it
    up.`, or for several `<n> dynamic instances stay on the canvas: this reservation made them,
    and only Edit Resources on the reservation gives them up.` The editor has no cut.
  - Clear canvas leaves them too, and its question says how many stay.
  - Whatever became of its node, the judge of TOPO-UIFORK-17 never answers an instance. For a
    reservation that booked any, it reads the devices it would take off from inventory and
    takes off only those named there as another kind of device, and none that a canvas of
    this page drew as an instance. One that inventory leaves out stays booked. When that read
    fails nothing is sent, and the page says `Could not read the devices you took off
    the canvas, so nothing was committed. Commit again to retry.`
  - After a restore the page shows the draft as it was stored, with the instances the version
    lacks (TOPO-INST-2), or the version when the draft cannot be read back.
  - The reservations service cannot tell a Commit's device change from that of Edit Resources,
    whose request has the same form, so it refuses neither (section 13). Cabling refuses the
    save that comes before it (TOPO-INST-7). \
  Enforced in: `frontend/src/hooks/useCanvasDevicesHeld.ts` (`useCanvasDevicesHeld`); `frontend/src/hooks/useLiveEditCommit.tsx` (`devicesTakenOff`); `frontend/src/pages/TopologyEditorPage.tsx` (`staysOnCanvas`, `handleBeforeDelete`); `frontend/src/lib/instances.ts` (`withoutStaying`, `instancesStayText`, `clearCanvasText`); `frontend/src/lib/canvasNodes.ts` (`isInstanceDevice`, `isInstanceNode`); `frontend/src/hooks/useForkVersionPreview.ts` (`readRestoredDraft`); `frontend/src/lib/deviceSetAfterSave.ts` (`DEVICES_UNREAD_COMMIT_TEXT`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorInstances.test.tsx` (`leaves an instance where it is and says why, and a Commit takes nothing off`, `takes the physical devices of a selection and leaves its instances`, `Clear canvas leaves the instances, says so, and a Commit takes off the physical devices alone`, `after a restored version without them, which comes back on screen with them`, `after a restored version without them, when the draft cannot be read back`, `with a draft from an earlier visit without one the last version draws`, `when inventory %s as the page opened, and leaves it out of the Commit's read`, `sends nothing when inventory cannot be read, and the next Commit carries it out`, `a reservation that booked no instance asks inventory nothing more when a device leaves`); `frontend/src/test/lib/instances.test.ts` (`keeps the node that stays and the lines only it would have taken`); `tests/integration/test_dynamic_resources.py` (`test_an_instance_a_commits_canvas_lacks_stays_booked_and_drawn`); `tests/e2e/test_reservation_instances_playwright.py` (`test_two_booked_instances_are_in_the_running_topology_and_stay_booked`)
- **TOPO-INST-6.** The editor draws no line to an instance, and says why by its name (issue
  #2673): `<name> has no network port HERD can connect.`, or `Unnamed device` for a name that
  is empty or only white space. With two instances it names the source, which Connect selected
  takes as the first in canvas order. A placeholder at the other end keeps its own sentence
  (DYN-UI-12).
  - Its node reads `No ports` and shows no connection point, so no line starts on it.
  - A drag that ends on its box, or that React Flow takes to one of its hidden points, toasts
    the sentence once, as it ends. So does a click on an instance after a click on another
    node's connection point, when no other node was clicked and no line was dragged between.
  - A read-only canvas listens for no click on a node, because React Flow would then give its
    nodes, and the fields in them, the pointer (TOPO-UIFORK-18).
  - Connect selected is off, and the live region that describes it reads the sentence, which
    is how the keyboard and a screen reader meet it (TOPO-UI-16).
  - None of them opens a dialog or adds a line. An AI proposal names no instance: it picks
    from templates of type `device` only (AI-GEN-3).
  - A line a canvas stored through the API holds is still drawn. \
  Enforced in: `frontend/src/components/topology-editor/nodes/DeviceNode.tsx` (`KnownDeviceNode`); `frontend/src/lib/canvasConnect.ts` (`connectionRefusal`, `noPortRefusal`); `frontend/src/hooks/useLineRefusals.ts` (`useLineRefusals`) \
  Pinned by: `frontend/src/test/components/DeviceNode.test.tsx` (`a device whose connection type is %s: a line starts on it is %s`); `frontend/src/test/lib/instances.test.ts` (`is refused by its name, to and from %s`, `names the first of two`, `leaves a placeholder its own sentence, both ways round`, `with a name that is %s never shows an id`, `is not offered by Connect selected, which names the first of two in canvas order`); `frontend/src/test/hooks/useLineRefusals.test.ts` (`from %s, near a handle it does not offer`, `anywhere on its box`, `with a finger, where the finger was lifted`, `say the sentence on an instance, and only for the first click on one`, `say nothing on an instance after %s in between`); `frontend/src/test/pages/TopologyEditorInstances.test.tsx` (`Connect selected with %s is off, described by the sentence, and draws nothing`, `a drag that ends on one, or two clicks, says the sentence and draws nothing`, `is listened for while the canvas takes edits, and not on a read-only one`, `opens no dialog even when React Flow hands the page such a line`, `that the stored canvas holds is still drawn`); `tests/e2e/test_reservation_instances_playwright.py` (`test_two_booked_instances_are_in_the_running_topology_and_stay_booked`, `test_every_way_to_draw_a_line_to_an_instance_ends_with_its_name_and_no_line`)
- **TOPO-UIFORK-13.** The port conflict dialog lists one row per conflict: `port <port>`,
  then `on <device>`, the device named through the batch device read the dialog sends
  while it is open, with no listing, so every device is named only as the viewer may
  see it (`useDeviceNames` and `reservationDeviceLabel`, RES-VIEW-5: its name; `Loading
  name` while the read is out; `Unnamed device` for a name that is empty or only white
  space; once the read answered without it, `Hidden device` for a
  non-admin and `Unknown device` for an admin; `Unknown device` after a failure; never any
  part of its id, issue #2141), then the holder: for
  a conflict the server named (RES-FORK-24), `held by <purpose> (<owner>) (<start> to
  <end>)`, or `held by <purpose>` or `held by a reservation of <owner>` before the times
  when the other is blank (`reservationLabel`, TOPO-SHARE-15; issue #2153), with the
  times in the viewer's locale, and for an admin the reservation's first
  8 characters before them; for one it did not, `held by reservation <first 8>`
  for an admin and `held by a reservation you cannot see` for anyone else; a conflict
  whose `purpose` and `owner_name` are both empty or only blank counts as one the server
  did not name. The port and the device are each in a `<bdi>` holding `containedText`,
  and the holder in one holding `reservationLabel`'s text, whose names are each
  `isolated`, all with `BREAK_ANYWHERE_CLASS` (issue #2068). \
  Enforced in: `frontend/src/components/topology-editor/ForkConflictDialog.tsx` (`ForkConflictDialog`, `HolderText`, `HIDDEN_HOLDER_TEXT`); `frontend/src/lib/deviceLabels.ts` (`reservationDeviceLabel`); `frontend/src/hooks/useDeviceNames.ts` (`useDeviceNames`) \
  Pinned by: `frontend/src/test/components/ForkConflictDialog.test.tsx` (`renders the backend message and every blocking reservation, device, and port`, `names the device and the owner with the window for a regular user, and says a hidden holder and device are not visible`, `names the owner and window with the short id for an admin, and says Unknown device for a device nothing names`, `says Loading name while the batch read is out and Unknown device after it failed, never the id, for a regular user too`, `renders an owner name or a device name holding markup as text`, `treats an owner name of %j with no purpose as not named`, `names the holder by %j`, `asks nothing while the dialog is closed`); `tests/e2e/test_tier2_playwright.py` (`test_two_session_port_conflict`)

**Out of scope.** Who may open the fork, and the Edit topology entry point, are
`reservations.md` (RES-FORK-4, RES-FORK-19). The Wiring tab is
`provisioning-and-wiring.md`.

### 8.21 The routing panel

**What it does.** Selecting one Layer 3 switch on the canvas opens a table of its
routes, which a user edits, imports from the switch's configuration, and sees validation
problems against.

**Surfaces.** `frontend/src/components/topology-editor/RoutingPanel.tsx`,
`frontend/src/lib/l3.ts`, `frontend/src/lib/canvasNodes.ts`,
`frontend/src/components/topology-editor/nodes/DeviceNode.tsx`.

**Rules.**

- **TOPO-UIL3-1.** The panel opens only when exactly one Layer 3 switch node is selected. \
  Enforced in: `frontend/src/lib/l3.ts` (`selectRoutingPanelNode`, `isLayer3Switch`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.L3Routing.test.tsx` (`opens the Routing panel only for a single-selected Layer 3 Switch node, and shows the per-row reason line (E3/E5)`)
- **TOPO-UIL3-2.** Row edits commit on blur or Enter, trimmed, with a blank optional field
  stored as null, at most 64 characters; an empty required field is not written; removing
  the last row removes `data.l3` entirely. \
  Enforced in: `frontend/src/components/topology-editor/RoutingPanel.tsx` (`RoutingPanel`); `frontend/src/stores/topologyStore.ts` (`setNodeL3Routes`) \
  Pinned by: `frontend/src/test/components/RoutingPanel.test.tsx` (`does not commit to the store until blur`, `commits on Enter`, `blanking next hop and committing stores null, not an empty string`, `clearing destination then blurring does not write an empty string to the store, and shows an inline error`, `refuses a 65th character`, `removing the only row writes an empty list, which the store turns into no intent`)
- **TOPO-UIL3-3.** Import fetches the switch's config version only when clicked, replaces
  an existing table only after confirmation, and changes nothing for an empty or missing
  route list or a failed fetch. Import is disabled until the switch is known to have a
  config version, and its title says which holds: the list of versions is out, could not
  be read (with the reason and Retry under the button), or is empty (issue #2399). \
  Enforced in: `frontend/src/components/topology-editor/RoutingPanel.tsx` (`RoutingPanel`); `frontend/src/components/ui/ReadFailure.tsx` (`ReadFailure`) \
  Pinned by: `frontend/src/test/components/RoutingPanel.test.tsx` (`fetches the config version lazily: no detail query until Import is clicked`, `asks for confirmation and REPLACES the table when rows already exist`, `an empty routes list toasts and changes nothing (review fix F3)`, `an errored fetch toasts the error and changes nothing (review fix F3)`); `frontend/src/test/components/failedReadTable.test.tsx` (`%s: said with its reason, never as absent, and Retry brings it`, `is disabled with the true reason when the list %s`)
- **TOPO-UIL3-4.** Problems attach to the row with the same field values, not the
  original index; a duplicate shows amber and never counts as blocking. \
  Enforced in: `frontend/src/lib/l3.ts` (`matchRouteProblems`, `isBlockingRouteProblem`) \
  Pinned by: `frontend/src/test/components/RoutingPanel.test.tsx` (`matches a per-row reason to the row with the same field values, not by original position`, `renders l3_duplicate_route as an amber informational line, not red`); `frontend/src/test/lib/l3.test.ts` (`ignores the informational duplicate reason`)
- **TOPO-UIL3-5.** A malformed `data.l3` shows a repair line with Remove all instead of
  throwing, and `{routes: []}` counts as no intent. \
  Enforced in: `frontend/src/lib/canvasNodes.ts` (`l3RoutesOf`, `l3IsMalformed`) \
  Pinned by: `frontend/src/test/components/RoutingPanel.test.tsx` (`shows a repair line and Remove all for {} rather than throwing`, `Remove all clears the malformed data.l3 entirely`, `{routes: []} counts as no intent, not malformed (the documented case)`)
- **TOPO-UIL3-6.** A device node shows a route count badge, red when the last validation
  found a problem on it. \
  Enforced in: `frontend/src/components/topology-editor/nodes/DeviceNode.tsx` (`DeviceNode`) \
  Pinned by: `frontend/src/test/components/DeviceNode.test.tsx` (`shows a singular-count, non-red badge for one route with no validation problem`, `shows the red variant when l3ValidationInvalid is set`)

**Out of scope.** Switch configuration versions are `device-configuration.md`.

### 8.22 Canvas shape

**What it does.** Every canvas cabling stores (a topology's, a template's, a fork's
draft, and the versions of each) has the shape its readers expect. A canvas stored
before this check that does not have the shape is answered by the routes that need it
with a fixed answer, the export leaves it out, and its owner can replace it or delete
it.

**Surfaces.** `services/cabling/app/services/canvas_shape.py` (the one check); the
request schemas that carry a canvas; the topology import; every canvas read in
sections 8.4 to 8.14.

**Rules.**

- **TOPO-SHAPE-1.** A canvas is an object or null; its `nodes` and `edges` are lists,
  and each item of either is an object. On a node, `id`, `data.device.name`,
  `data.device.id`, `data.device.template_name`, `data.device.role`,
  `data.device.status`, `data.device.topology_type`, `data.device.template_icon`,
  `data.device.connection_type`, `data.label`, `data.topologyType`, `data.element.id`,
  `data.element.label`, and `data.element.element_type` are strings and `data`,
  `data.device`, and `data.element` are objects (every one a field the editor renders
  or indexes by; the editor, the seed data, the AI commit, templates, and the CSV
  import write each as a string or null); on an edge, `id`, `source`,
  `target`, `data.layer`, `data.source_port_name`, `data.target_port_name`,
  `data.sourcePort`, and `data.targetPort` are strings and `data` is an object; an
  edge's `id` holds no NUL character (`holds a NUL character, which no database
  column takes`), judged right after its type. On the write side only (a body, an
  import record, and the parent canvas a fork create copies), an edge's `id`, which a
  fork writes into each of its wiring rows (`fork_connections.edge_key`, 255
  characters), is also at most `MAX_EDGE_ID_LENGTH` (255) characters (`is longer than
  255 characters`), judged after its type and before the NUL; a stored canvas read by
  any other route is judged without that bound (`stored_shape_problem`), so one with a
  longer edge id is read, and replaced in the editor, as any other. No
  other canvas string is copied into a column: a wiring row's ports come from the
  physical connections, and an L3 route's fields are bounded by TOPO-L3-1. A null
  or absent part passes, a part under a null or absent parent is not judged, and a
  wrong type is refused even when it is empty, zero, or false. Every other key passes
  as it is; `data.l3` keeps its own parser (TOPO-L3-1). The first problem is named:
  nodes before edges, items in order, a node's or edge's parts in the order above, and
  only then the walk of TOPO-SHAPE-2 and TOPO-SHAPE-3. \
  Enforced in: `services/cabling/app/services/canvas_shape.py` (`canvas_problem`, `stored_shape_problem`, `_judge_items`, `_node_structure`, `_edge_structure`, `_written_edge_structure`); `services/cabling/app/services/fork_service.py` (`create_fork`) \
  Pinned by: `services/cabling/tests/test_canvas_shape.py` (`test_each_json_type_in_each_position`, `test_an_edge_id_is_bounded_by_its_column`, `test_an_edge_id_holding_a_nul_is_refused`, `test_the_edge_id_is_judged_before_the_edge_ends`, `test_a_stored_edge_id_past_its_column_stays_readable`, `test_the_canvas_itself_must_be_an_object`, `test_an_empty_canvas_has_the_shape`, `test_a_missing_parent_leaves_its_children_unjudged`, `test_a_list_item_must_be_an_object_whatever_it_is`, `test_the_first_problem_in_canvas_order_is_named`)
- **TOPO-SHAPE-2.** No object or list in a canvas is nested deeper than
  `MAX_CANVAS_DEPTH`, 64 levels, the canvas itself being level 1, a node or edge level
  3. The check walks with a stack, so a canvas nested past the interpreter's recursion
  limit is judged, not raised on. By decision (the constant's comment in
  `canvas_shape.py`): what HERD writes nests about seven levels, and 64 stays far below
  any reader's nesting limit. \
  Enforced in: `services/cabling/app/services/canvas_shape.py` (`MAX_CANVAS_DEPTH`, `_drain`) \
  Pinned by: `services/cabling/tests/test_canvas_shape.py` (`test_the_bound_is_what_the_docstring_says`, `test_a_node_at_the_bound_passes_and_one_past_it_is_refused`, `test_lists_count_as_levels_like_objects`, `test_another_top_level_key_is_judged_and_never_named`, `test_a_canvas_past_the_recursion_limit_is_judged_not_raised_on`)
- **TOPO-SHAPE-3.** No number in a canvas is `NaN` or infinite (a literal such as `1e400`
  reads as infinity), and no string or key holds a lone surrogate. A problem of
  TOPO-SHAPE-2 or TOPO-SHAPE-3 is named by the node or edge that holds it
  (`nodes.<i>`, `edges.<i>`), or by the canvas for any other top-level key, whose name
  is never in the path. No message holds a key or a value from the canvas. \
  Enforced in: `services/cabling/app/services/canvas_shape.py` (`_judge_items`, `_drain`, `canvas_problem`, `CanvasProblem`) \
  Pinned by: `services/cabling/tests/test_canvas_shape.py` (`test_a_number_that_is_not_finite_is_refused`, `test_finite_numbers_of_every_kind_pass`, `test_a_lone_surrogate_is_refused`, `test_a_character_outside_the_bmp_is_not_a_lone_surrogate`, `test_no_message_holds_a_submitted_value`)
- **TOPO-SHAPE-4.** Every canvas HERD itself writes has the shape: the editor's
  (`persistableCanvas`), the seed data's, the AI commit's, a CSV import's, and every
  canvas the cabling suite stores. The seed and AI commit builders themselves
  (`seedtools.topologies.build_canvas`, ai-orchestrator's `committer._build_canvas_data`)
  are called and their output judged with cabling's check, loaded by path; the editor's
  canvas is judged as a copy. \
  Enforced in: `services/cabling/app/services/canvas_shape.py` (`canvas_problem`) \
  Pinned by: `tests/unit/test_seed_canvas_shape.py` (`test_every_kind_of_seed_node_and_edge_has_the_shape`, `test_the_check_loaded_here_refuses_what_it_refuses_in_cabling`); `services/ai-orchestrator/tests/test_committer_canvas_shape.py` (`test_every_kind_of_commit_node_and_edge_has_the_shape`, `test_the_check_loaded_here_refuses_what_it_refuses_in_cabling`); `services/cabling/tests/test_canvas_shape.py` (`test_the_editor_canvas_passes`, `test_the_seed_and_ai_commit_canvases_pass`, `test_a_csv_import_record_passes`); `services/cabling/tests/test_canvas_shape_routes.py` (`test_a_good_canvas_is_still_stored_by_every_body_route`)
- **TOPO-SHAPE-5.** A topology PUT, a template create or update, and a fork canvas PUT
  or save whose `canvas_data` does not have the shape answer 422 with the one item
  `{"type": "canvas_shape", "loc": ["body", "canvas_data"], "msg": "canvas_data.<path>:
  <message>"}` and store nothing. The import holds each record's canvas to the same
  check (TOPO-BULK-21), rejecting the row with `canvas.<path>: <message>`. Name
  resolution then changes only `data.device.id`, to the id inventory answered, so the
  import requires every id in inventory's answer to be a UUID string or null (a null
  leaves its name unresolved, as an absent one is) and answers
  any other answer with the 503 of TOPO-BULK-9 before any row runs; every other canvas
  write builds its canvas from a stored one that TOPO-SHAPE-6 or TOPO-SHAPE-8 has
  already judged. The body check runs where the request body is validated, on the
  event loop: on one core it judges a canvas at the routes' body bound in about 30 ms
  to about 280 ms, more the smaller and more numerous its items and the more nested
  containers they hold. \
  Enforced in: `services/cabling/app/services/canvas_shape.py` (`CanvasData`, `_check_canvas_data`); `services/cabling/app/schemas/topology.py` (`TopologyUpdate`); `services/cabling/app/schemas/template.py` (`TemplateCreate`, `TemplateUpdate`); `services/cabling/app/schemas/fork.py` (`ForkCanvasUpdate`, `ForkSaveRequest`); `services/cabling/app/services/bulk_service.py` (`_import_topology_rows`, `import_topologies`) \
  Pinned by: `services/cabling/tests/test_canvas_shape_routes.py` (`test_a_topology_put_refuses_a_bad_canvas_and_stores_nothing`, `test_a_template_create_and_update_refuse_a_bad_canvas`, `test_a_fork_canvas_put_and_save_refuse_a_bad_canvas`, `test_a_resolved_device_id_that_is_not_a_uuid_refuses_the_import`); `services/cabling/tests/test_peer_answers_that_cannot_be_used.py` (`test_a_null_id_leaves_its_name_unresolved`); `tests/integration/test_bulk_import_export.py` (`test_a_canvas_without_the_shape_is_a_422_and_the_topology_exports_as_stored`)
- **TOPO-SHAPE-6.** A stored topology, topology version, or template canvas that does
  not have the shape answers 409 `Stored canvas cannot be read; save a new canvas to
  replace it, or delete it` on every route that reads it: the topology GET, clone, both
  validate routes, from-topology, the version GET, diff, and restore, the template GET
  and instantiate, and a topology or template PUT that carries no canvas (its answer
  would carry the stored one). Nothing is written. The topology GET's and the topology
  PUT's 409 also carry the row's revision beside `detail`, `{"detail": "Stored canvas
  cannot be read; ...", "current_revision": <the stored revision>}`, since that GET
  answers the 409 instead of the topology and the owner's repairing save names the
  revision (TOPO-EDIT-7, issue #1813); every other route's 409 is `detail` alone. The
  lists, the version list, delete, and a PUT that carries a canvas work as for any row,
  after their own 404 and 403, so the owner replaces it or deletes it. By decision (the module docstring of
  `canvas_shape.py`), as stored data no reader can render is answered elsewhere
  (OPS-SECRET-19 in `operations-and-observability.md`), and so the editor never opens a
  drawing it could not load as an empty one. No stored row is rewritten. Every read of
  a stored canvas here and in TOPO-SHAPE-8 judges it through `stored_canvas_problem`,
  which starts on the event loop and charges each value before it touches it: one for
  each entry of the canvas itself, each list item, and each container with one for
  each of its entries, and, for each key or string it searches character by character
  (one that is not ASCII, searched for a lone surrogate; an edge id, searched for a
  NUL), one more for every
  `TEXT_CHARS_PER_VALUE` (16) characters; beyond that, each node or edge costs a fixed
  number of lookups of its named parts. A canvas that costs at most
  `INLINE_CHECK_VALUES` (20,000) is judged there, in about 1 ms to about 10 ms on one
  core at that budget; once the charges pass it, the check stops and the canvas is
  judged whole on a worker thread: at most `STORED_CHECK_THREADS` (2) such checks run
  at once in the process, on slots of their own (`stored_check_limiter`, through
  `herd_common.bulk_work.run_limited_work`), never the import's and the export's
  (TOPO-BULK-23), so a read never waits behind an import or an export. The request
  keeps its database session, and any row lock it holds (a fork canvas PUT holds its
  fork row's), while its check waits for a slot and runs; a cancelled request's check
  runs on and keeps its slot until its thread ends. That wait is bounded: only these
  checks take the slots; a request reaches its check after the query that loaded the
  canvas, so each one waiting holds one of the process's pooled connections, and at
  most `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` (15 by default) requests wait for or run a
  check at once, beside at most `STORED_CHECK_THREADS` checks still running for
  requests already cancelled; and each check is one walk of one canvas, which on one
  core took about 1.5 s at most for a 10 MiB canvas (the most an import file holds) of
  the costliest shape measured, garbage collection included. An editor canvas of more
  than about 250 devices with two links each is judged on a worker thread. \
  Enforced in: `services/cabling/app/services/canvas_shape.py` (`require_readable_canvas`, `stored_canvas_problem`, `INLINE_CHECK_VALUES`, `TEXT_CHARS_PER_VALUE`, `STORED_CHECK_THREADS`, `stored_check_limiter`, `STORED_CANVAS_UNREADABLE_DETAIL`); `services/common/herd_common/bulk_work.py` (`run_limited_work`); `services/cabling/app/routes/topologies.py` (`get_topology`, `update_topology`, `_unreadable_topology_answer`, `clone_topology`, `validate_topology`, `validate_topology_internal`); `services/cabling/app/routes/versions.py` (`get_version`, `diff_versions`, `restore_version`); `services/cabling/app/routes/templates.py` (`get_template`, `update_template`, `create_template_from_topology`, `instantiate_template`) \
  Pinned by: `services/cabling/tests/test_canvas_shape_routes.py` (`test_every_reader_of_a_bad_topology_answers_409`, `test_a_diff_or_restore_of_a_bad_version_answers_409`, `test_the_owner_repairs_a_bad_topology_with_a_put_or_deletes_it`, `test_the_unreadable_409_names_the_revision_a_repairing_save_must_name`, `test_the_topology_list_still_lists_a_bad_row`, `test_a_bad_template_answers_409_and_its_owner_can_replace_it`, `test_a_stored_canvas_past_the_inline_budget_is_judged_on_a_worker_thread`); `services/cabling/tests/test_canvas_shape.py` (`test_a_stored_canvas_within_the_budget_is_judged_on_the_loop`, `test_a_stored_canvas_past_the_budget_is_judged_on_a_worker_thread`, `test_a_wide_top_level_is_judged_on_a_worker_thread`, `test_a_long_string_is_charged_by_its_length`, `test_at_most_two_checks_run_at_once_on_their_own_slots`, `test_a_check_never_waits_behind_bulk_work`, `test_a_check_cancelled_while_it_waits_takes_no_slot_and_runs_nothing`, `test_a_cancelled_check_keeps_its_slot_until_its_thread_ends`, `test_a_check_raising_on_its_thread_gives_its_slot_back`); `services/common/tests/test_bulk_work.py` (`test_limited_work_takes_the_callers_limiters_never_the_bulk_ones`)
- **TOPO-SHAPE-7.** Each stored canvas found without the shape is logged once per
  read, at warning: `stored_canvas_unreadable kind=<kind> id=<row id>
  problem=canvas_data.<path>: <message>`, and nothing of the canvas. \
  Enforced in: `services/cabling/app/services/canvas_shape.py` (`stored_canvas_readable`) \
  Pinned by: `services/cabling/tests/test_canvas_shape.py` (`test_require_readable_canvas_returns_a_good_canvas_and_refuses_a_bad_one`, `test_readable_canvas_or_none_gives_none_for_a_bad_canvas`); `services/cabling/tests/test_canvas_shape_routes.py` (`test_a_skipped_topology_is_logged_by_id_and_problem_only`)
- **TOPO-SHAPE-8.** On a fork: the fork read answers a draft without the shape with
  the canvas of the fork's latest saved version in its place, when that one has the
  shape, and otherwise as `canvas_data` null, never with a 409, and with its wiring,
  versions, and routes as stored, since execution reads the wiring there. The latest
  version is the one the fork's connection and L3 route rows were reconciled to, so an
  editor that opens the fork and saves what it read changes no row; an older version
  is never answered, since saving it would. When the read answered null, a fork save
  or canvas PUT whose canvas has no nodes (none, null, or an empty list), while the
  stored draft is still without the shape and the fork holds at least one connection
  or L3 route row, answers 409 `The stored draft cannot be read and this fork holds
  wiring; restore a saved version, or rebuild the canvas, before saving a canvas with
  no nodes` and writes nothing; a canvas with nodes saves as any other. By decision,
  as TOPO-SHAPE-6: an editor never opens a drawing it could not load as an empty one
  whose save would release the reservation's cables. When the read answers the latest
  saved canvas in the draft's place, the editor showed the real drawing, so a canvas
  with no nodes saves as it would over any draft, a save releasing the wiring as any
  deliberate empty save does. The fork version read and the
  version restore answer the 409 of TOPO-SHAPE-6 for a version without the shape; fork
  create answers it for a parent canvas without the shape, judged as written (an edge
  id over 255 characters included, TOPO-SHAPE-1), and writes nothing; and a prune reads a saved canvas without
  the shape as none (the lines are then those of the version's stored link paths, or
  unknown when it stored none, TOPO-PRUNE-1, and the appended version's canvas is null)
  and leaves a draft without the shape as it is. \
  Enforced in: `services/cabling/app/routes/forks.py` (`get_fork_internal`, `_answered_draft`, `_saved_canvas_in_its_place`, `_latest_fork_version`, `_refuse_empty_canvas_over_unreadable_draft`, `EMPTY_CANVAS_OVER_UNREADABLE_DRAFT_DETAIL`, `update_fork_canvas_internal`, `save_fork_internal`, `get_fork_version_internal`, `restore_fork_version_internal`); `services/cabling/app/services/fork_service.py` (`create_fork`); `services/cabling/app/services/fork_save_service.py` (`prune_fork_devices`); `services/cabling/app/services/canvas_shape.py` (`readable_canvas_or_none`) \
  Pinned by: `services/cabling/tests/test_canvas_shape_routes.py` (`test_the_fork_read_answers_its_wiring_over_a_bad_draft`, `test_a_fork_read_over_a_bad_draft_answers_the_latest_saved_canvas`, `test_an_empty_canvas_over_a_bad_draft_is_refused_while_the_fork_holds_wiring`, `test_an_empty_canvas_saves_when_the_draft_is_readable_or_nothing_is_wired`, `test_an_empty_canvas_over_a_bad_draft_saves_when_the_read_answers_the_saved_canvas`, `test_a_bad_fork_version_answers_409_on_read_and_restore`, `test_a_fork_is_not_created_from_a_bad_parent`, `test_a_stored_long_edge_id_is_read_and_refused_only_where_it_is_written`, `test_a_fork_draft_with_a_long_edge_id_is_read_and_its_save_refused`, `test_an_empty_canvas_saves_over_a_readable_draft_with_a_long_edge_id`, `test_a_fork_with_no_draft_answers_a_null_canvas_not_a_saved_one`, `test_a_prune_over_a_bad_draft_and_saved_canvas_still_releases`)
- **TOPO-SHAPE-9.** Every request string cabling writes to a name or description column
  refuses a NUL character, which no database column takes, with one 422 item
  `{"type": "text_holds_nul", "loc": ["body", "<field>"], "msg": "Value holds a NUL
  character, which no database column takes"}` and writes nothing: the `name` of a
  topology create, PUT, and clone, of a template create, update, and from-topology, and
  of a template instantiate, and the `description` of a topology PUT, a version restore,
  and a template create, update, and from-topology. The topology import holds a record's
  name to the same rules, as a rejected row (TOPO-BULK-10). Since issue #1764 the same
  item answers a NUL in a connection's `port_a`, `port_b`, `connection_type`, and
  `notes` (single and bulk create, where `loc` is `["body", "items", <i>, "<field>"]`),
  in a fork's `created_by` on create and on save, and, at `["query", "<name>"]`, in the
  topology list's `search` and the internal by-port read's `port_name`, which are
  compared with text columns; before it each answered 500 on PostgreSQL (SQLSTATE
  22021). The refusal is herd_common's (`column_text`). \
  Enforced in: `services/cabling/app/schemas/_types.py` (`NAME_MAX_LENGTH`); `services/cabling/app/schemas/topology.py` (`TopologyCreate`, `TopologyClone`, `TopologyUpdate`, `TopologyRestoreRequest`); `services/cabling/app/schemas/template.py` (`TemplateCreate`, `TemplateFromTopologyRequest`, `TemplateUpdate`, `InstantiateRequest`); `services/cabling/app/schemas/connection.py` (`ConnectionCreate`); `services/cabling/app/schemas/fork.py` (`ForkCreate`, `ForkSaveRequest`); `services/cabling/app/routes/topologies.py` (`list_topologies`); `services/cabling/app/routes/connections.py` (`list_connections_by_port_internal`); `services/common/herd_common/column_text.py` (`ColumnText`, `refuse_nul`, `NUL_TEXT_TYPE`, `NUL_TEXT_MESSAGE`) \
  Pinned by: `services/cabling/tests/test_canvas_shape_routes.py` (`test_every_name_and_description_holding_a_nul_is_a_422`); `services/cabling/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_a_connection_with_a_nul_is_a_422_and_stores_nothing`, `test_a_fork_whose_author_holds_a_nul_is_a_422_and_stores_nothing`, `test_a_filter_holding_a_nul_is_a_422_naming_it`)
- **TOPO-SHAPE-10.** The kind of a node, an element, a line, and a topology is not
  refused for its value: a node's and an edge's `type`, which no rule judges, may be any
  JSON value (a string, a number, a boolean, null, an object, or a list), and
  `data.element.element_type`, `data.layer`, `data.topologyType`, and
  `data.device.topology_type`, which TOPO-SHAPE-1 judges only as strings, may be any
  string; each is stored and answered as sent, a value the editor does not list and a
  name every JavaScript object inherits included. By decision (issue #1784): an older
  canvas, one written through the API, or a shared topology template may carry such a
  value, and the editor draws a node or line of any `type` and any string in the other
  four (TOPO-UI-35), so refusing one on write would refuse the next save of every such
  canvas and make no canvas any easier to read. \
  Enforced in: `services/cabling/app/services/canvas_shape.py` (`canvas_problem`, `stored_shape_problem`) \
  Pinned by: `services/cabling/tests/test_canvas_shape.py` (`test_any_string_passes_as_a_kind`, `test_any_json_value_passes_as_a_node_or_edge_type`); `services/cabling/tests/test_canvas_shape_routes.py` (`test_kinds_the_editor_does_not_list_are_stored_as_sent`)
- **TOPO-SHAPE-11.** A fork create and a fork save whose `created_by` is longer than 150
  characters answer 422 with one item `{"type": "string_too_long", "loc": ["body",
  "created_by"], "msg": "String should have at most 150 characters"}` and write
  nothing: the author is written to `fork_connections.created_by` and
  `fork_l3_routes.created_by`, both `varchar(150)`, which PostgreSQL holds to their
  width (SQLSTATE 22001). A value of exactly 150 characters is taken. The routes take
  the internal token and reservations sends a user id, so no user request reached
  this before issue #1803; it is bounded so that no request string cabling writes is
  longer than its column. `test_request_text_nul.py` checks that for every string leaf
  the request-text walk reads, and that every `String(n)` column of cabling's models is
  written by such a leaf or exempt with its reason. The walk does not enter a canvas
  (a `canvas` leaf), so what a fork writes from one is held by the canvas's own checks,
  which that file's exemptions name: an edge id, written to `fork_connections.edge_key`,
  by `canvas_shape` (TOPO-SHAPE-1, at most 255 characters on every canvas a request sends and
  on the parent canvas a fork copies), and a route's four fields, written to
  `fork_l3_routes`, by `l3_intent`'s parser (TOPO-L3-1, each at most 64 characters, a
  destination with no zone id). A fork wiring row's ports come from the physical
  connections a resolved path crosses, which TOPO-CONN-2 holds to 255. \
  Enforced in: `services/cabling/app/schemas/fork.py` (`ForkCreate`, `ForkSaveRequest`); `services/cabling/app/models/fork.py` (`CREATED_BY_MAX_LENGTH`); `services/common/herd_common/column_text.py` (`column_text`, `written_to`, `classification_problems`, `column_coverage_problems`); `services/cabling/tests/test_request_text_nul.py` (`COLUMN_EXEMPTIONS`) \
  Pinned by: `services/cabling/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_every_string_column_is_written_by_a_classified_leaf_or_exempt`, `test_a_fork_whose_author_is_one_past_its_column_is_a_422_and_stores_nothing`, `test_a_fork_whose_author_is_at_its_column_length_is_created_and_saved`); `services/cabling/tests/test_fork_author_bound_live_pg.py` (`test_a_fork_author_one_past_its_columns_is_a_422_with_no_statement`, `test_postgres_takes_an_author_at_the_column_length_and_refuses_one_more`)

**Out of scope.** The editor's own handling of a canvas it loads is sections 8.17 and
8.20.

### 8.23 Shared links and path choice

**What it does.** A recorded trunk between two Layer 2 switches can be marked shared, so
any number of live reservations wire across it at once; HERD then never claims its ends
and execution reads them as backbone ports it must not configure. When a fork is saved or
activated, path choice goes around the ports other live reservations hold, keeps a link
that is already wired on the path it was wired on, keeps two device pairs off one Layer 1
cable (and says so when that leaves a link with no path), and picks among equal paths by
port name. ADR 0019 phase 1
(`docs/design/0019-lab-backbone-awareness.md`) records the design; its rule names
(BB-SHARE, BB-PATH, BB-PROT) are given beside each rule.

**Surfaces.** Routes `PATCH /connections/{id}`, `GET /connections/{id}/sharing-chain`,
the `sharing` field of `POST /connections`, the checks of `POST /connections`,
`POST /connections/bulk`, and `DELETE /connections/{id}` that keep a chain whole,
`GET /internal/protected-ports`; the fork save and create (section 8.12); validation
(TOPO-VAL-15). The admin Connections page (`/admin/connections`) shows and changes a
cable's sharing; the wiring dialog, the quick connect, and the element attach dialog of
the topology editor show the backbone ports.

A patch panel only joins two cables, and the switches on either side neither know nor
care that it is there, so a trunk that runs through a panel may be recorded as one
connection from switch port to switch port, with the panel and its port numbers in the
connection's notes (up to 2,000 characters); that cable is a chain of one, shareable as
any other (TOPO-SHARE-3).

**Rules.**

- **TOPO-SHARE-1.** A connection's `sharing` is `exclusive` or `shared`. A create that
  names no value, and every row written before migration 0016, is `exclusive` (BB-SHARE-3).
  Every connection answer carries the field. \
  Enforced in: `services/cabling/app/models/connection.py` (`Connection`); `services/cabling/app/schemas/connection.py` (`ConnectionCreate`, `ConnectionResponse`); `services/cabling/migrations/versions/0016_connection_sharing.py` (`upgrade`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_create_without_sharing_is_exclusive_and_calls_nothing`, `test_existing_rows_read_exclusive`)
- **TOPO-SHARE-2.** The chain of a connection is found by a walk: it starts with the
  connection, and at every device inventory reports with no driver (no
  `connection_type`) it takes in every other cable at that device and goes on; a device
  with a driver, or one inventory does not know, ends the walk. A change of sharing acts
  on every cable of the chain together. A walk past 100 cables is refused with 422
  `{"error": "sharing_chain_too_long", "message"}`, in both directions. HERD records no
  pairing between the ports of a patch panel, so the walk takes in every cable at a
  panel, and this phase keeps it so (it refuses rather than shares wrongly): a server
  cabled anywhere on a panel makes every trunk through that panel unshareable
  (TOPO-SHARE-3), and two trunks through one panel that carries only trunks are one
  chain, shared and made exclusive together. \
  Enforced in: `services/cabling/app/services/link_sharing.py` (`walk_chain`, `SHARING_CHAIN_MAX_CABLES`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_chain_through_a_patch_panel_is_shared_together`, `test_chain_over_the_cable_cap_refuses_422`, `test_chain_at_the_cable_cap_is_accepted`)
- **TOPO-SHARE-3.** A chain may become `shared` only when every end of the walk is a
  `Layer 2 Switch` and the ends hold at least two switches (BB-SHARE-2). Otherwise it is
  refused with 422 and nothing is written: `sharing_layer1_channel` (`A Layer 1 channel
  cannot be shared`) when an end is a Layer 1 switch, else `sharing_not_switch_to_switch`
  with the offending end devices (a server or a Layer 3 switch, a device inventory does
  not know, or the one switch of a loop), each as `{"error", "message", "device_ids"}`
  with the ids sorted. \
  Enforced in: `services/cabling/app/services/link_sharing.py` (`shareability_refusal`, `apply_sharing`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_server_on_the_panel_refuses_422_and_writes_nothing`, `test_layer1_channel_refuses_422`, `test_layer3_switch_end_refuses_422`, `test_device_unknown_to_inventory_refuses_422`, `test_one_switch_looped_through_a_panel_refuses_422`)
- **TOPO-SHARE-4.** Before a chain becomes `shared`, cabling asks execution
  (`POST /internal/wiring/unreleased-ports`, 40 ports a request) for every port of the
  chain; any row that is not released refuses the change with 409
  `{"error": "sharing_ports_wired", "message", "held": [...]}`, the rows sorted by device,
  port, layer, and reservation. No answer, a status other than 200, or a body that does
  not match the contract (an entry naming a port not asked, a layer other than `L1`,
  `L2`, `L3`, an id that is not a UUID) is 503 `Could not check the wiring of the
  chain's ports; nothing was changed. Retry the request.` (fail closed). Inventory unable
  to answer the walk is 503 `Could not read the chain's devices from inventory; nothing
  was changed. Retry the request.` The read runs before the keys and is not atomic with
  the change: a wiring row execution writes after its answer is not seen (the live
  reservations that could cause one are checked under the keys, TOPO-SHARE-11). \
  Enforced in: `services/cabling/app/services/link_sharing.py` (`fetch_unreleased_ports`, `_unreleased_ports_chunk`, `apply_sharing`); `services/cabling/app/services/device_types.py` (`fetch_device_types`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_unreleased_wiring_row_refuses_409_with_the_rows`, `test_execution_without_a_usable_answer_is_503`, `test_inventory_unavailable_is_503_and_writes_nothing`)
- **TOPO-SHARE-5.** A chain becomes `exclusive` only while at most one active fork has a
  wire whose two ends are the two ends of one of its cables; otherwise the change is
  refused with 409 `{"error": "shared_link_in_use", "message", "reservation_ids"}`,
  the ids sorted (BB-SHARE-4). Archived forks do not count. \
  Enforced in: `services/cabling/app/services/link_sharing.py` (`reservations_using`, `apply_sharing`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_exclusive_refused_409_while_two_active_forks_use_it`, `test_exclusive_allowed_with_one_active_fork_and_changes_the_chain`); `services/cabling/tests/test_backbone_races_live_pg.py` (`test_a_save_and_a_change_to_exclusive_cannot_both_pass`)
- **TOPO-SHARE-6.** A change of sharing takes the `forkport` key of every end of every
  chain cable, distinct and sorted, the keys a fork save takes for the wires it builds,
  then the one sharing-writes key every connection create and delete takes
  (`SHARING_WRITES_KEY`), after its inventory and execution calls and before it reads the
  chain again, counts forks, and looks for claims (BB-PATH-6). The read under the keys
  starts with the start cable itself, by its id. A chain that reads differently under the
  keys (the start cable gone or holding another value, or other cables) is refused with
  409 `{"error": "sharing_chain_changed", "message"}`. \
  Enforced in: `services/cabling/app/services/link_sharing.py` (`apply_sharing`, `walk_chain_cached`, `lock_sharing_writes`, `SHARING_WRITES_KEY`); `services/cabling/app/services/fork_save_service.py` (`lock_port_keys`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_chain_that_changes_under_the_lock_refuses_409`); `services/cabling/tests/test_backbone_races_live_pg.py` (`test_a_save_and_a_change_to_exclusive_cannot_both_pass`, `test_a_change_to_shared_and_a_delete_in_its_chain_cannot_both_pass`, `test_a_change_to_shared_and_a_new_cable_at_its_panel_cannot_both_pass`, `test_a_sharing_change_after_the_delete_of_a_lone_trunk_is_409`)
- **TOPO-SHARE-7.** `PATCH /connections/{id}` takes exactly `{"sharing",
  "connection_ids"}` (anything else, or 0 or more than 100 ids, is 422), is admin only,
  answers 200 with the connection as it now is, and an unknown id is 404 `Connection not
  found`. `connection_ids` names the chain the caller confirmed (the ids
  `GET .../sharing-chain` answers, in any order); when the walk finds other cables the
  change is refused with 409 `{"error": "sharing_chain_differs", "message",
  "connection_ids"}`, the chain's ids sorted, after the 422 for a chain too long and
  before any other check. A changed cable gets the caller's username in `modified_by` and
  a new `updated_at`; a chain already at the value is answered with no write and no call
  to execution. \
  Enforced in: `services/cabling/app/routes/connections.py` (`update_connection_endpoint`); `services/cabling/app/schemas/connection.py` (`ConnectionUpdate`); `services/cabling/app/services/link_sharing.py` (`apply_sharing`, `CHAIN_DIFFERS_MESSAGE`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_switch_to_switch_cable_is_shared`, `test_patch_unknown_connection_is_404`, `test_patch_bad_body_is_422`, `test_patch_is_admin_only`, `test_already_shared_chain_is_a_no_op_with_no_execution_call`, `test_patch_naming_another_chain_refuses_409_and_writes_nothing`)
- **TOPO-SHARE-8.** A single create with `sharing` `shared` runs the change on the new
  cable's chain, and the cable joins the session only after every check passed under the
  keys, so no row of it exists while inventory and execution answer; a refusal writes no
  row. The new cable keeps a null `modified_by`. A bulk row with `shared` is rejected in
  its report with `A shared connection cannot be created in bulk; create it on its own`,
  and the other rows are created. \
  Enforced in: `services/cabling/app/services/connection_service.py` (`create_connection`, `create_connections_bulk`, `BULK_SHARED_REFUSAL`); `services/cabling/app/services/link_sharing.py` (`apply_sharing`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_create_shared_checks_and_shares_the_chain`, `test_create_shared_refused_writes_no_row`, `test_create_shared_with_wired_port_refused_409_writes_no_row`, `test_bulk_rejects_a_shared_row_and_creates_the_others`, `test_shared_create_is_not_written_while_execution_is_asked`)
- **TOPO-SHARE-9.** `GET /connections/{id}/sharing-chain` is admin only and answers the
  chain's cable ids and end device ids, each sorted, with `shareable` and the 422 body a
  change to `shared` would get as `refusal` (null when shareable). It does not call
  execution, so `shareable` true does not promise the change passes TOPO-SHARE-4. Unknown
  id 404; inventory unable to answer 503. \
  Enforced in: `services/cabling/app/routes/connections.py` (`get_sharing_chain_endpoint`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_sharing_chain_read_names_the_chain_and_the_verdict`, `test_sharing_chain_read_unknown_404_and_inventory_down_503`, `test_patch_is_admin_only`)
- **TOPO-SHARE-10.** `GET /internal/protected-ports` takes 1 to 100 `device_id`
  parameters (none or more is 422) and answers one entry per distinct id in the order
  first asked, each with the device's ports that are an end of a `shared` connection,
  distinct and sorted by name, empty when none (BB-PROT-1, phase 1). Wrong token 403,
  missing token 422. \
  Enforced in: `services/cabling/app/routes/protected_ports.py` (`get_protected_ports_internal`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_protected_ports_one_entry_per_id_in_asked_order_ports_sorted`, `test_protected_ports_loopback_names_both_ports`, `test_protected_ports_takes_1_to_100_ids`, `test_protected_ports_token`)
- **TOPO-SHARE-11.** Under the keys of TOPO-SHARE-6, a change to `shared` is refused with
  409 `{"error": "sharing_ports_claimed", "message", "reservation_ids"}`, the ids sorted,
  while an ACTIVE fork has a wire with an end on a port of a cable the change makes
  shared (a hop or a claim of a live reservation; archived forks do not count). A fork
  save takes the same `forkport` keys for every wire it builds, so no live reservation
  can start to wire such a port between this check and the commit; the window left is
  the one TOPO-SHARE-4 names. \
  Enforced in: `services/cabling/app/services/link_sharing.py` (`apply_sharing`, `reservations_claiming`, `PORTS_CLAIMED_MESSAGE`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_share_refused_409_while_an_active_fork_wires_a_port_of_the_chain`)
- **TOPO-SHARE-12.** No create leaves a chain half shared. A new `exclusive` cable with an
  end on a device inventory reports with no driver that already has a `shared` cable
  would join that chain, and is refused: a single create with 409 `{"error":
  "sharing_chain_joined", "message"}`, a bulk row rejected in its report with that
  message while the other rows are created. Inventory is asked only for the ends that
  carry a `shared` cable, once for a whole bulk, and a create with no `shared` cable at
  either end asks nothing; inventory unable to answer is 503 `Could not read the chain's
  devices from inventory; nothing was changed. Retry the request.`, for a bulk with
  nothing created. The create then takes the sharing-writes key and reads the `shared`
  cables at its ends again; when they changed, it is refused with 409
  `sharing_chain_changed` (a bulk row with that message). \
  Enforced in: `services/cabling/app/services/link_sharing.py` (`check_new_exclusive_cables`, `shared_cables_at`, `JOINS_SHARED_CHAIN_MESSAGE`); `services/cabling/app/services/connection_service.py` (`create_connection`, `create_connections_bulk`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_an_exclusive_cable_at_a_shared_panel_is_refused_409`, `test_bulk_rejects_a_row_that_joins_a_shared_chain`, `test_bulk_with_inventory_down_at_a_shared_end_is_503_and_creates_nothing`, `test_a_create_whose_chain_changes_under_the_key_is_refused_409`, `test_create_without_sharing_is_exclusive_and_calls_nothing`); `services/cabling/tests/test_backbone_races_live_pg.py` (`test_a_change_to_shared_and_a_new_cable_at_its_panel_cannot_both_pass`)
- **TOPO-SHARE-13.** No delete leaves a chain half shared. The delete of a `shared` cable
  with an end on a device inventory reports with no driver (its chain holds more than one
  cable) is refused with 409 `{"error": "shared_chain_delete", "message"}`; the chain is
  made `exclusive` first. An `exclusive` cable deletes with no inventory call; a shared
  cable deletes once inventory reports neither end with no driver (a lone trunk between
  two switches, or a cable at a device inventory no longer answers), and inventory unable to answer is 503 with the wording of
  TOPO-SHARE-12. The delete then takes the sharing-writes key and reads the cable again:
  gone is 404 `Connection not found`, and a sharing that changed meanwhile is 409
  `sharing_chain_changed`. \
  Enforced in: `services/cabling/app/services/link_sharing.py` (`check_delete`, `SHARED_CHAIN_DELETE_MESSAGE`); `services/cabling/app/services/connection_service.py` (`delete_connection`) \
  Pinned by: `services/cabling/tests/test_link_sharing.py` (`test_delete_of_a_shared_cable_in_a_longer_chain_is_refused_409`, `test_delete_of_a_lone_shared_trunk_and_of_an_exclusive_cable`, `test_delete_of_a_shared_cable_with_inventory_down_is_503`, `test_a_delete_whose_cable_changes_under_the_key_is_refused`, `test_a_device_inventory_does_not_know_ends_the_chain_and_its_cable_deletes`); `services/cabling/tests/test_backbone_races_live_pg.py` (`test_a_change_to_shared_and_a_delete_in_its_chain_cannot_both_pass`)
- **TOPO-SHARE-14.** The Connections page shows each connection's sharing in a Sharing
  column (`Shared` or `Exclusive`) and a row action, `Share` for an exclusive cable and
  `Make exclusive` for a shared one, that opens one confirmation for the cable's whole
  chain (BB-SHARE-3). The confirmation reads the chain (TOPO-SHARE-9) and every cable
  of it by id, lists each cable by its device names and port names (a chain of more
  than one cable in walking order from the first end device, a chain of one cable as
  the cable's own A to B, as its row shows it), says what the change means (to share:
  `Any number of reservations may use this chain at once. HERD stops changing the
  VLANs of its ports.`; to make exclusive: `Only one reservation at a time may use this
  chain again. Its ports stop showing as backbone in the wiring dialog.`), and sends
  the PATCH with the chain's `connection_ids` as it read them. It shows the list and
  enables the confirm only once the chain and every cable of it are read and none is
  being read again (a refused change reads them again); until then it says `Reading
  the chain...`. For a Share, a chain the read calls not shareable is explained in
  words with no confirm button; a Make exclusive on such a chain keeps its confirm.
  The `Shareable chains` toggle reads the chain of each connection on the page, once
  per chain, and lists each chain that may be shared (`Can be shared`, with `Share`)
  or already is (`Shared`, with `Make exclusive`), named by its cables. It counts the
  connections of the page it could not check (a row whose chain could not be read,
  and every row of a chain with a cable that could not be read), with Retry. The scan
  starts again when a row of the page changes its sharing or its change time (the
  list is read again after every change), and stops at its next read when the page
  changes or the list is closed. It does not ask execution, so a listed chain can
  still be refused when it is shared. \
  Enforced in: `frontend/src/pages/admin/ConnectionsPage.tsx` (`ConnectionsPage`); `frontend/src/components/admin/connections/SharingDialog.tsx` (`SharingDialog`); `frontend/src/components/admin/connections/ShareableChainsPanel.tsx` (`ShareableChainsPanel`); `frontend/src/api/connections.ts` (`useSharingChain`, `useConnectionsByIds`, `useUpdateConnectionSharing`, `scanSharingChains`, `useSharingScan`); `frontend/src/lib/connectionSharing.ts` (`orderChain`, `SHARE_MEANING`, `EXCLUSIVE_MEANING`) \
  Pinned by: `frontend/src/test/pages/ConnectionsPageSharing.test.tsx` (`shows each cable's sharing and the action that changes it`, `names the whole chain, says what sharing means, and sends the ids it showed`, `says what exclusive means and sends exclusive with the chain's ids`, `says why in names and offers no confirm (server on the chain)`, `lists each shareable chain once, by its cables, and skips the others`, `says when no connection of the page lies on a shareable chain`, `counts the connections it could not check and offers Retry`, `a share from the chain list turns its entry Shared, with Make exclusive`, `shows no list and no Confirm until every cable of the chain is read`, `a cable that cannot be read shows Retry and no Confirm`, `while %s is read again after a refusal, shows no list and no Confirm`, `counts every connection of the page on a chain with a cable it could not read`, `stops reading once its signal is aborted`); `frontend/src/test/lib/connectionSharing.test.ts` (`walks from the first end device, turning each cable to face the walk`, `shows a chain of one cable as the cable's own A to B, whichever end comes first`, `puts a branch the walk does not reach after it, and lists every cable once`)
- **TOPO-SHARE-15.** Every refusal of a sharing change, and of a delete or a create that
  would leave a chain half shared, is shown in a sentence that names devices by name,
  ports by name, and reservations by purpose and owner, either one alone when the
  other is blank (read through the admin reservation list, which is asked only for the
  reservations the sentence shows), never an HTTP status, and an id only as its first
  8 characters when no reservation with it could be read or both are blank: the 422
  refusals name the chain's end devices (`too_long` says the chain's sharing cannot be
  changed, for either direction); `sharing_ports_wired` names each held device, port,
  layer, and reservation, at most 5 rows and then a count; `sharing_ports_claimed` and
  `shared_link_in_use` list the reservations, at most 5 and then a count; `sharing_chain_differs` and `sharing_chain_changed` say the chain
  changed and show it read again; a 503 shows the server's sentence or a fixed one; a
  404 says the connection is gone; a failure that may have taken effect (no answer, a
  500, 502, or 504) says the change may have been made. A delete refused with
  `shared_chain_delete` says to make the chain exclusive first; a create refused with
  `sharing_chain_joined` says the same of the chain it would join. A refusal of a
  sharing change that arrives after its confirmation was closed is shown in a toast
  with the same sentence, and a success then closes no confirmation opened since. \
  Enforced in: `frontend/src/lib/connectionSharing.ts` (`readSharingRefusal`, `sharingRefusalText`, `sharingChangeErrorText`, `deleteConnectionRefusalText`, `createConnectionErrorText`, `reservationLabel`, `listText`, `refusalReservationIds`); `frontend/src/api/reservations.ts` (`useAdminReservationsByIds`, `readAdminReservationsByIds`); `frontend/src/components/admin/connections/SharingDialog.tsx` (`SharingDialog`) \
  Pinned by: `frontend/src/test/pages/ConnectionsPageSharing.test.tsx` (`422 for a chain that may not be shared, by device name`, `409 for unreleased wiring names the device, port, layer, and reservation`, `409 for active reservations that wire it lists them, by a short id when one cannot be read`, `names the reservations when more than one uses the shared chain`, `409 for a chain that changed since it was shown reads it again`, `409 for a chain that changed under the lock reads the same`, `503 shows the server's sentence, or says HERD could not check`, `looks up only the reservations it shows, each by its own id`, `a refusal that comes after the dialog was closed is told in a toast`, `is told in a toast and leaves a dialog opened since open`, `503 with no sentence, the gateway's own, says the change may have been made`, `404 says the connection is gone`, `a 500 says the change may have been made`, `no answer at all says the change may have been made`, `a chain read HERD cannot answer shows the sentence and Retry, no confirm`, `names a Layer 1 switch end`, `says a chain past 100 cables is too long`, `a shared cable of a longer chain is refused in words`, `a delete whose cable's sharing changed meanwhile is refused in words`, `names the create refusal for a cable that would join a shared chain`); `frontend/src/test/lib/connectionSharing.test.ts` (`reads each refusal and nothing else`, `joins one, two, and several, and counts past five`, `names a reservation by purpose and owner, and a missing one by a short id`, `names only the reservations of the rows or ids the sentence shows`)
- **TOPO-SHARE-16.** In the topology editor's wiring dialog, quick connect, and element
  attach dialog, a port at an end of a `shared` connection is shown as `backbone` and
  cannot be chosen there as an end of a drawn link (BB-PROT-6): in the wiring dialog
  and the element attach dialog its row is disabled and says why in its title; in the
  wiring dialog a click also says why in words and a drag or a 1:1 pairing passes it
  by; in the element attach dialog a click does nothing; in quick connect its option
  is disabled and reads `(backbone)`. The client reads this from the
  connections list of the device (`GET /connections?device_id=`), which every role gets
  for a device it can see, with each connection's `sharing`; no other route is asked.
  Only these dialogs refuse such a port: a line drawn before its port was shared stays
  on the canvas and saves, a port shared while a dialog is open is tagged only once the
  device's connections are read again, and the fork save does not refuse a line that
  ends on one (a `shared` end is not a claim). Execution keeps the backbone itself
  safe: such a port never joins a reservation's VLAN and a cross-connect on it is not
  driven (WIRE-PROT-3, WIRE-PROT-4 in `provisioning-and-wiring.md`). \
  Enforced in: `frontend/src/components/topology-editor/wiring/portAvailability.ts` (`computeBackboneNames`); `frontend/src/components/topology-editor/wiring/usePortAvailability.ts` (`usePortAvailability`); `frontend/src/components/topology-editor/wiring/portRule.tsx` (`portVisuals`, `STATUS_WORDS`); `frontend/src/components/topology-editor/wiring/usePortPicker.tsx` (`usePortPicker`); `frontend/src/components/topology-editor/QuickConnectPopover.tsx` (`QuickConnectPopover`); `frontend/src/components/topology-editor/ElementAttachDialog.tsx` (`ElementAttachDialog`) \
  Pinned by: `frontend/src/test/components/WiringBackbone.test.tsx` (`names only the ports of this device that end a shared connection, both ends of a loopback`, `the wiring dialog tags a shared port backbone and never pairs it, by click, drag, or 1:1`, `the quick connect lists a shared port as backbone, disabled, and never connects it`, `the element attach dialog tags a shared port backbone and never selects it`)
- **TOPO-PCHOICE-1.** Fork save and activation choose each link's path among the
  shortest paths the cabling graph allows (the port constraints of TOPO-FORK-17 applied,
  never through either end) with a fixed order: at each step from the source the cable
  with the smallest (port it leaves on, port it enters on, text of the next device id)
  (BB-PATH-4). Validation, which resolves with no fork, uses the same order and nothing
  else of this section, so it stays blind to claims. \
  Enforced in: `services/cabling/app/services/pathfind_service.py` (`choose_path`); `services/cabling/app/services/fork_save_service.py` (`resolve_canvas_wiring`) \
  Pinned by: `services/cabling/tests/test_path_choice.py` (`test_choose_path_picks_the_smallest_port_names_whatever_the_row_order`, `test_choose_path_ties_on_ports_fall_to_the_device_id_text`, `test_choose_path_is_shortest_and_honors_ports_and_exclusions`, `test_choose_path_never_passes_through_an_end`, `test_save_chooses_the_smaller_port_name_whatever_the_insert_order`, `test_validation_stays_blind_to_claims`)
- **TOPO-PCHOICE-2.** Path choice skips a cable with an end another active fork has a
  wire on, unless that end is an end of a `shared` connection, and takes the shortest
  path left; when none is left it takes the path it would have taken with nothing held,
  and the claim check refuses it with today's 409 (BB-PATH-1). \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`load_fork_path_context`, `choose`) \
  Pinned by: `services/cabling/tests/test_path_choice.py` (`test_save_goes_around_a_trunk_another_fork_holds`, `test_an_archived_forks_wires_are_not_avoided`, `test_a_shared_trunk_an_active_fork_uses_is_not_avoided`, `test_a_new_link_reuses_its_own_forks_trunk`, `test_save_with_every_path_held_is_todays_409`, `test_activation_goes_around_a_held_trunk`)
- **TOPO-PCHOICE-3.** A link is its two devices and its chosen ports, either way round,
  never its edge id (BB-PATH-2). Each save, activation, and device prune stores on the
  version it writes (`fork_versions.link_paths`, migration 0017) the path of each link of
  its canvas, the cables from the link's first end to its second; a prune keeps the
  links with both ends and every wire left. A later save keeps a link on its stored path
  while every cable on it still exists and is still one of the fork's wires, so a
  redrawn edge, an edge with no id, a link that rides wires recorded under another
  edge, and links whose wires leave two paths between them all keep their path; a link
  whose path is gone, or with other chosen ports, is chosen again. A fork whose latest
  version stores no paths (written before 0017) has its links kept on its first save by
  its wires: the cheapest path over the fork's wires whose cable still exists, where a
  wire recorded under one of the link's edges of the last saved canvas, or under none,
  costs 1, one recorded under an edge id the last saved canvas does not name costs
  1,000, and one recorded under another link's edge id 1,000,000; that save stores the
  paths. Path choice, the prune, the fork read, and the device-set validation read the
  stored paths of the latest version alone (the last three through TOPO-FORK-27); the
  version read, a version restore, and the canvas PUT leave them unloaded. Kept links are placed
  before any new link is chosen. A stored path is read in time linear in its cables; the
  fallback builds one adjacency and stops each search at the link's source, in a worker
  thread. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`ForkPathContext`, `recorded_path`, `legacy_kept_paths`, `_link_paths_after_prune`, `resolve_canvas_wiring`, `save_fork`); `services/cabling/app/services/canvas_lines.py` (`link_identity`, `link_paths_to_json`, `link_paths_from_json`); `services/cabling/app/services/fork_service.py` (`create_fork`); `services/cabling/migrations/versions/0017_fork_version_link_paths.py` (`upgrade`); `services/cabling/app/routes/forks.py` (`_WITHOUT_LINK_PATHS`) \
  Pinned by: `services/cabling/tests/test_path_choice.py` (`test_fork_reads_leave_the_stored_link_paths_unloaded`, `test_resave_keeps_the_present_trunk_when_a_better_named_one_appears`, `test_a_link_whose_cable_is_gone_is_chosen_again`, `test_a_link_with_other_ports_is_a_new_link`, `test_a_new_link_goes_around_a_kept_layer1_cable`, `test_a_redrawn_edge_keeps_its_trunk_on_every_later_save`, `test_an_edge_with_no_id_keeps_its_trunk`, `test_a_link_riding_another_links_hops_keeps_them`, `test_first_save_after_the_upgrade_keeps_every_link`, `test_first_save_after_the_upgrade_keeps_a_line_beside_a_redrawn_one`, `test_first_save_after_the_upgrade_keeps_a_link_on_its_chosen_port`, `test_activation_goes_around_a_held_trunk`, `test_a_link_on_a_detour_keeps_it_when_another_link_takes_the_free_trunk`, `test_prune_keeps_the_paths_of_the_links_left`, `test_resaving_an_unchanged_canvas_never_changes_a_hop`, `test_resaving_a_fork_wired_before_the_upgrade_never_changes_a_hop`, `test_a_1000_link_fork_keeps_its_links_in_linear_time`, `test_a_1000_link_fork_chooses_and_falls_back_off_the_event_loop`, `test_reading_the_stored_paths_takes_linear_time`, `test_a_fork_of_four_times_the_links_takes_four_times_the_steps`)
- **TOPO-PCHOICE-4.** Within one fork a new link does not take a cable that a link
  between another device pair already uses when either end of that cable is a `Layer 1
  Switch` (BB-PATH-3); links are placed in canvas order, kept links first, so the first
  link over a channel keeps it. Inventory is asked only once a chosen path shares a
  cable with another pair, and then for every device of the cabling graph whose type is
  not yet known, in one round (batches of 500 ids), so a canvas where no two pairs meet
  makes no inventory call and one where they meet makes one round of calls each time
  path choice runs, however many links it has; inventory unable to answer is 503 `Could not read device
  types from inventory to choose the wiring paths; nothing was changed. Retry the
  request.`, which a save answers as the `message` of `{"error": "device_types_unavailable",
  "message"}`, since the editor reads a 503 in words as a Commit that may still be stored
  (TOPO-UIFORK-19). Two links between Layer 2 switches still share a trunk, and two edges of one
  pair with no ports chosen are still one wire. A link left with no path that has one
  when this rule is set aside is unwireable, and is never listed in
  `constrained_edges_skipped`: a save with one is refused with 409 `{"error":
  "fork_links_unwireable", "message", "invalid_edges"}` before any lock is taken or
  anything is built, each entry in validation's form with reason `layer1_path_taken`
  (TOPO-VAL-15); an activation, which RES-FORK-2 makes final, builds the other links and
  logs one warning `fork_links_unwireable` with the fork id, the reservation id, and the
  edge ids. Links already wired before this rule existed that share such a cable keep
  their paths (TOPO-PCHOICE-3), so such a reservation keeps working and saves. \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`choose`, `resolve_canvas_wiring`, `UnwireableEdge`, `LINKS_UNWIREABLE_MESSAGE`); `services/cabling/app/routes/forks.py` (`save_fork_internal`, `SAVE_DEVICE_TYPES_UNAVAILABLE_DETAIL`); `services/cabling/app/services/fork_service.py` (`create_fork`) \
  Pinned by: `services/cabling/tests/test_path_choice.py` (`test_two_pairs_never_share_a_layer1_cable`, `test_two_pairs_may_share_a_trunk_between_layer2_switches`, `test_same_pair_without_ports_is_still_one_wire_and_asks_nothing`, `test_inventory_unavailable_when_pairs_meet_is_503`, `test_a_thousand_links_over_two_switches_ask_inventory_once`, `test_a_new_link_goes_around_a_kept_layer1_cable`, `test_an_unwireable_edge_with_chosen_ports_is_not_called_unconstrained_skip`, `test_activation_builds_the_other_links_and_logs_one_warning`, `test_a_live_fork_whose_links_already_share_a_channel_keeps_working`); `services/cabling/tests/test_forks.py` (`test_save_fork_dedups_shared_hop`)
- **TOPO-PCHOICE-5.** The claim lock and check run after path choice. When the claim
  check refuses a port path choice did not see held, or the fork's own wires differ from
  those path choice read, the transaction is rolled back and the save or activation
  starts again from path choice (the save's routing check again, before the fork row
  lock), at most 3 attempts; the third failure answers its 409: the conflict list, or
  `{"error": "fork_wiring_changed", "message"}`. A refusal on a port that was already
  held at path choice is answered at once (BB-PATH-5). \
  Enforced in: `services/cabling/app/services/fork_save_service.py` (`check_claims_after_choice`, `save_fork`, `RestartPathChoice`, `PATH_CHOICE_ATTEMPTS`); `services/cabling/app/routes/forks.py` (`save_fork_internal`); `services/cabling/app/services/fork_service.py` (`create_fork`) \
  Pinned by: `services/cabling/tests/test_path_choice.py` (`test_port_taken_after_path_choice_restarts_and_goes_around`, `test_activation_restarts_when_a_port_is_taken_after_path_choice`, `test_three_lost_races_refuse_409_with_the_conflicts`, `test_own_wiring_changed_after_path_choice_restarts`, `test_own_wiring_changing_three_times_refuses_409`, `test_a_port_held_at_choice_time_is_refused_at_once`); `services/cabling/tests/test_backbone_races_live_pg.py` (`test_two_forks_and_the_last_free_channel`)

**Out of scope.** What execution does with a protected port (BB-PROT-2 to BB-PROT-5) is
the execution service's. Domains, VLAN blocks, and attachments
are ADR 0019 phase 2. A device's template, and whether it has a driver, belong to
inventory, which does not tell cabling when they change; section 13 says what that
leaves.

## 9. Errors

FastAPI validation errors (422) carry `detail` as a list of `{loc, msg, type}`; every
other error carries `detail` as a string or the object shown.

| Status | Error key or detail | When | Rule |
|---|---|---|---|
| 401 | `Not authenticated`, `Could not validate credentials`, or `Invalid subject in token` | a user route with no, a bad, or a subject-less bearer token | TOPO-CONN-1 |
| 403 | `Admin or superadmin role required` | create, bulk create, or delete a connection as a non-admin | TOPO-CONN-1, TOPO-CONN-10 |
| 403 | `Invalid internal token` | any internal route with a wrong token, or with no token configured | TOPO-FORK-1, TOPO-CONNINT-1, TOPO-FABRIC-1, TOPO-VAL-12 |
| 403 | `Not authorized to update this topology` | PUT by a non-creator non-admin | TOPO-EDIT-1 |
| 403 | `Not authorized to delete this topology` | DELETE by a non-creator non-admin | TOPO-DEL-1 |
| 403 | `Not authorized to validate this topology` | user validate by a non-creator non-admin | TOPO-VAL-9 |
| 403 | `Not authorized to modify this topology` | version restore by a non-creator non-admin | TOPO-VER-4 |
| 403 | `Not authorized to modify this template` or `Not authorized to delete this template` | template update or delete by a non-creator non-admin | TOPO-TMPL-4 |
| 404 | `Connection not found` | read or delete an unknown connection; a non-admin's read of a connection with no visible end | TOPO-CONN-9, TOPO-CONN-10 |
| 404 | `Device not found` | a non-admin's pathfind naming a hidden or unknown device | TOPO-PATH-8 |
| 404 | `Topology not found` | any topology, version, validate, clone, or from-topology route on an unknown topology | TOPO-CRUD-2, TOPO-EDIT-1, TOPO-DEL-1, TOPO-VER-1, TOPO-VAL-9, TOPO-CLONE-1, TOPO-TMPL-5 |
| 404 | `Version not found` | a topology version of another topology, or a fork version of another fork | TOPO-VER-2, TOPO-FORK-10 |
| 404 | `Template not found` | any template route on an unknown template | TOPO-TMPL-1, TOPO-TMPL-4, TOPO-TMPL-8 |
| 404 | `Fork not found` | any fork route but create, archive, listing, by-device, and batch, on a reservation with no fork | TOPO-FORK-9 |
| 409 | `{message, reservations: [...]}` with message `Topology is in use by an active reservation owned by another user; editing its wiring is blocked` | topology PUT blocked by another user's live reservation | TOPO-EDIT-4 |
| 409 | `{"error": "topology_changed", "message", "current_revision"}` | topology PUT naming a revision the topology no longer holds | TOPO-EDIT-7 |
| 409 | `{message, reservations: [...]}` with message `Topology has active reservations; restore blocked` | topology version restore while any live reservation references it | TOPO-VER-5 |
| 409 | `{"error": "topology_in_use", "reservation_ids": [...]}` | delete while a live reservation references the topology | TOPO-DEL-2 |
| 409 | `Template name '<name>' already exists` | template create, update, or from-topology with a taken name | TOPO-TMPL-2, TOPO-TMPL-4, TOPO-TMPL-7 |
| 409 | `Fork is archived and cannot be edited` | canvas PUT, save, restore, or prune on an archived fork | TOPO-FSTATE-3, TOPO-FSTATE-4 |
| 409 | `{"error": "fork_device_not_member", "device_ids": [...]}` | fork create or save naming a device outside the reservation | TOPO-FORK-3, TOPO-FORK-13 |
| 409 | `This canvas does not show every dynamic instance of the reservation, so nothing was saved. Reload the page, then commit again.` | a fork save whose canvas lacks an instance the reservation holds | TOPO-INST-7 |
| 409 | `{message, conflicts: [{reservation_id, device_id, port}]}` | fork create or save claiming a port another active fork holds | TOPO-CLAIM-1 |
| 409 | `{"error": "l3_intent_invalid", "invalid_routes": [...]}` | fork save whose changed routing intent fails validation | TOPO-FORK-21 |
| 409 | `{"error": "fork_wiring_changed", "message"}` | a fork save whose own wiring changed under it on three attempts | TOPO-PCHOICE-5 |
| 409 | `{"error": "sharing_ports_wired", "message", "held": [...]}` | a change to `shared` while execution holds a wiring row on a port of the chain | TOPO-SHARE-4 |
| 409 | `{"error": "shared_link_in_use", "message", "reservation_ids": [...]}` | a change to `exclusive` while two or more active forks use the chain | TOPO-SHARE-5 |
| 409 | `{"error": "sharing_chain_changed", "message"}` | a sharing change whose chain read differently under the keys; a create or delete whose cable's chain changed before the sharing-writes key | TOPO-SHARE-6, TOPO-SHARE-12, TOPO-SHARE-13 |
| 409 | `{"error": "sharing_chain_differs", "message", "connection_ids": [...]}` | a sharing PATCH naming a chain other than the connection's | TOPO-SHARE-7 |
| 409 | `{"error": "sharing_ports_claimed", "message", "reservation_ids": [...]}` | a change to `shared` while an active fork wires a port it shares | TOPO-SHARE-11 |
| 409 | `{"error": "sharing_chain_joined", "message"}` | an `exclusive` create at a driverless device that has a `shared` cable | TOPO-SHARE-12 |
| 409 | `{"error": "shared_chain_delete", "message"}` | the delete of a `shared` cable whose chain holds more than one cable | TOPO-SHARE-13 |
| 409 | `{"error": "fork_links_unwireable", "message", "invalid_edges": [...]}` | a fork save with an edge every path of which needs a Layer 1 cable a link between another device pair uses | TOPO-PCHOICE-4 |
| 409 | `Stored canvas cannot be read; save a new canvas to replace it, or delete it` (the topology GET and PUT add `current_revision` beside `detail`) | a route that reads a stored canvas without the shape | TOPO-SHAPE-6, TOPO-SHAPE-8 |
| 409 | `The stored draft cannot be read and this fork holds wiring; restore a saved version, or rebuild the canvas, before saving a canvas with no nodes` | a fork save or canvas PUT of a canvas with no nodes over such a draft | TOPO-SHAPE-8 |
| 422 | `Cannot connect a port to itself` | a connection from a port to itself; per row in bulk | TOPO-CONN-3 |
| 422 | `Device A does not exist`, `Device B does not exist` | inventory answers 404 for a device being cabled; per row in bulk | TOPO-BOUND-2 |
| 422 | `Devices belong to different device groups and share none; cross-group cabling is disabled.` | cabling across disjoint device groups; per row in bulk | TOPO-BOUND-1 |
| 422 | `missing assignment for role '<role>'` | instantiate without a device for a role | TOPO-TMPL-8 |
| 422 | `Invalid JSON: <error>`, `JSON import must be a list of topologies or an object with an 'items' list`, `'items' must be a list` | an unparseable or misshapen JSON import | TOPO-BULK-7 |
| 422 | `Invalid JSON: the document is nested too deeply or holds a number too long to read` | a JSON import nested past the parser's depth bound or holding an integer longer than 4,300 digits | TOPO-BULK-7 |
| 422 | `Import file must be UTF-8 encoded; re-save it as UTF-8 and retry`, `Import file holds a lone surrogate escape, which is not valid text; fix it and retry` | an import file that is not UTF-8, or a JSON import holding a lone surrogate | TOPO-BULK-19 |
| 422 | `Invalid CSV: the row that begins on line <n> could not be read: <why>. Nothing was imported; fix the file and retry` | a CSV import that is not well formed | TOPO-BULK-22 |
| 422 | `Invalid CSV: line <n> could not be read; fix it and retry` | a CSV import the csv module refuses for another reason | TOPO-BULK-22 |
| 422 | `{"error": "l3_intent_malformed", "node_id", "message"}` | fork save with malformed routing intent | TOPO-FORK-14 |
| 422 | `{"error": "sharing_layer1_channel" or "sharing_not_switch_to_switch", "message", "device_ids"}`, `{"error": "sharing_chain_too_long", "message"}` | a change to `shared` of a chain that is not a trunk between Layer 2 switches, or a walk past 100 cables | TOPO-SHARE-2, TOPO-SHARE-3 |
| 422 | validation list, one item of type `canvas_shape` | a canvas body without the shape | TOPO-SHAPE-5 |
| 422 | validation list, one item of type `text_holds_nul` | a name or description holding a NUL character | TOPO-SHAPE-9 |
| 422 | validation list, one item of type `string_too_long` | a fork create or save whose `created_by` is past 150 characters | TOPO-SHAPE-11 |
| 422 | validation list | a schema bound: name lengths, bulk item count, pair count, unknown sort or owner value, missing `member_device_ids`, missing internal token header, devices batch size | TOPO-CONN-2, TOPO-CONN-12, TOPO-PATH-7, TOPO-LIST-4, TOPO-CRUD-1, TOPO-FORK-3, TOPO-FORK-13, TOPO-DEVB-1 |
| 428 | `{"error": "revision_required", "message"}` | topology PUT sending a canvas and naming no revision over a stored canvas | TOPO-EDIT-7 |
| 500 | `internal: missing Authorization header while resolving device visibility` | a non-admin request reaching a visibility-filtered route with no header (only a test harness does this) | TOPO-VIS-1 |
| 503 | the route's own visibility wording, for example `Could not verify device visibility; connections were not returned. Retry the request.` | a non-admin's visibility lookup failed | TOPO-CONN-7, TOPO-CONN-9, TOPO-FORK-25, TOPO-PATH-11, TOPO-VAL-11, TOPO-BULK-11, TOPO-BULK-26 |
| 503 | `Could not verify device-group membership for one or more devices in this batch; no connections were created. Retry the request.` | bulk create with an unverifiable device | TOPO-BOUND-4 |
| 503 | `Could not verify device-group membership; the connection was not created. Retry the request.` | single create, a device's groups in a body that cannot be used | TOPO-BOUND-3 |
| 503 | `Could not verify topology is not in use` | delete guard could not read reservations | TOPO-DEL-3 |
| 503 | `Could not read the chain's devices from inventory; nothing was changed. Retry the request.`, `Could not check the wiring of the chain's ports; nothing was changed. Retry the request.` | a sharing change or chain read with inventory or execution unable to answer; a create with a `shared` cable at an end, or the delete of a `shared` cable, with inventory unable to answer | TOPO-SHARE-4, TOPO-SHARE-9, TOPO-SHARE-12, TOPO-SHARE-13 |
| 409 | `{"error": "fork_canvas_superseded", "message"}` | a fork save, canvas PUT, or version restore older than the newest canvas the fork has stored from the same page session | TOPO-ORDER-1 |
| 409 | `{"error": "fork_write_expired", "message"}` | one of these past the `apply_by` it carries | TOPO-ORDER-2 |
| 409 | `Other dry runs are still running, so this one was not started and nothing was stored. Send it again in a minute.` | an import dry run whose turn did not come within 60 seconds | TOPO-BULK-27 |
| 409 | `{"error": "fork_version_changed", "message", "current_version", "current_version_id", "released_lines", "released_routes"}` | a fork save that names an older version than the newest, which changed the wiring | TOPO-ORDER-4 |
| 409 | `{"error": "fork_device_set_changed", "message", "number"}` | a fork save, create, prune, or told number lower than the highest cabling was told for the reservation | TOPO-ORDER-3 |
| 503 | `Could not read device types from inventory to choose the wiring paths; nothing was changed. Retry the request.`, for a save as the `message` of `{"error": "device_types_unavailable", "message"}` | a fork save or activation whose links of two device pairs meet on one cable, with inventory unable to answer | TOPO-PCHOICE-4 |
| 503 | `Could not read device types from inventory to check the wiring paths. Retry the request.` | a validation or import whose edges of two device pairs meet on one cable, with inventory unable to answer | TOPO-VAL-15 |
| 503 | `{"error": "l3_config_unavailable"}` | the routing pass could not read inventory in time | TOPO-L3-11, TOPO-BULK-13 |
| 503 | `Could not resolve device names; the import was not processed. Retry the request.` | import name resolution failed | TOPO-BULK-9 |
| 503 | `Could not read device names from inventory; nothing was exported. Retry the request.` | a topology export with inventory unable to answer | TOPO-BULK-26 |

Import reports a refused row inside a 200 report, never as an error status, except the
503s above.

## 10. Interactions with other services

Calls into this area are in section 7. Cabling publishes no event.

| Direction | Peer | Call | Purpose | On failure |
|---|---|---|---|---|
| Out | inventory | `GET /device-groups/device/{id}` (caller's JWT, 5 s) | device-group boundary and device existence on cabling | Single create: fail open, the connection is created, but a body that cannot be used is 503, nothing created (TOPO-BOUND-3); a 404 refuses with 422. Bulk: fail closed, 503, nothing created (TOPO-BOUND-4) |
| Out | inventory | `GET /device-groups/visible-devices?user_id` (caller's JWT, 5 s) | non-admin visibility for the connection list, pathfind, validate, import, and the names in an export | Fail closed: 503, nothing returned (TOPO-VIS-1) |
| Out | inventory | `POST /devices/resolve-by-name` (internal token, 10 s) | import name resolution | Fail closed: 503 for the whole import (TOPO-BULK-9) |
| Out | inventory | `POST /internal/devices/batch` (internal token, 4 s per call) | device type for the routing pass | Fail closed: 503 `l3_config_unavailable` (TOPO-L3-11) |
| Out | inventory | `GET /devices/{id}/config-versions/latest/internal` (internal token, 4 s per call) | latest switch config for the routing pass | A 404 means unconfigured; anything else fails closed with 503 (TOPO-L3-7, TOPO-L3-11) |
| Out | inventory | `POST /internal/devices/batch` (internal token, 500 ids a call, 4 s in all) | the names and connection types of the devices at the ends of the cables `GET /connections` answers | Fail open: the names are null, the cables are answered (TOPO-CONN-15) |
| Out | inventory | `POST /internal/devices/batch` (internal token, 4 s per call, 500 ids a call) | device types for the sharing chain and for path choice where two pairs meet | Fail closed: 503 (TOPO-SHARE-4, TOPO-PCHOICE-4) |
| Out | inventory | `POST /internal/devices/batch` (internal token, 4 s per call, 500 ids a call, 20 s in all) | the names a topology export writes | Fail closed: 503, no file (TOPO-BULK-26) |
| Out | execution | `POST /internal/wiring/unreleased-ports` (internal token, 4 s per call, 40 ports a call) | wiring rows not released on a chain about to be shared (ADR 0019 contract) | Fail closed: 503, nothing changed (TOPO-SHARE-4) |
| Out | reservations | `GET /internal/by-topology/{topology_id}` (internal token, 5 s) | edit lock on PUT, version restore, and import | Fail open: treated as no reservation (TOPO-EDIT-6) |
| Out | reservations | `POST /internal/names` (internal token, 2 s in all) | the purpose and owner of the reservations that block a restore or a save | Fail open: the refusal names no other user's (TOPO-VER-5, TOPO-EDIT-4) |
| Out | reservations | `GET /internal/by-topology/{topology_id}` (internal token, 5 s) | delete guard | Fail closed: 503, nothing deleted (TOPO-DEL-3) |

- **TOPO-CALL-1.** When one of these calls fails, the answer and every log line carry
  the exception's class name and fixed wording only, and no value from the answer: the visibility, device-group, edit lock, delete
  guard, name resolution, and routing-pass lookups, and an import row that raised. The
  edit lock and the device-group lookup add a traceback for any fault that is neither a
  transport error (`httpx.HTTPError`) nor a body they cannot use. Every one of them reads
  the body through `herd_common.upstream_body.read_json_body` (issues #1577, #2256), and a
  body one cannot use (not JSON, nested too deep, or not of the documented shape: the
  visibility answer an object whose `device_ids` is a list of UUID strings, the device
  batch a list of objects each with a UUID `id`, the config an object or null whose
  `config` is an object or null and whose `id` is a UUID or absent, the device groups a
  list of objects each with a UUID `id`, the name resolution an object whose `resolved`
  is an object of UUID strings and nulls, the edit lock's reservations a list of
  objects, the delete guard's what TOPO-DEL-3 names) fails closed, except that the edit
  lock finds no reservation (TOPO-EDIT-6). For the device-group lookup that is the 503 of
  both creates (TOPO-BOUND-3, TOPO-BOUND-4). The log line holds the fixed reason, or for
  the delete guard the class name; the routing-pass lookups write none, and carry the
  reason in the exception behind their 503. Three readings are lenient by decision: a visibility object with
  no `device_ids` key reads as an empty set (a `device_ids` of null cannot be used), a
  null id in the name resolution leaves its name unresolved (TOPO-SHAPE-5), and the config
  fetch reads an `id` that JSON makes false (null, `0`, `0.0`, `""`,
  `false`, `[]`, or `{}`) as absent, so that config has no version id. \
  Enforced in: `services/cabling/app/services/visible_devices.py` (`fetch_visible_device_ids`); `services/cabling/app/services/device_group_guard.py` (`fetch_device_group_ids`); `services/cabling/app/services/connection_service.py` (`_resolve_group_cache_for_batch`); `services/cabling/app/services/reservation_guard.py` (`find_blocking_reservations`, `find_blocking_reservations_strict`); `services/cabling/app/services/bulk_service.py` (`import_topologies`, `_import_topology_rows`); `services/cabling/app/services/l3_validation.py` (`L3InventoryContext`) \
  Pinned by: `services/cabling/tests/test_failure_wording.py` (`test_the_import_503_names_nothing_of_the_failure`, `test_an_unexpected_row_failure_is_reported_by_class_only`, `test_the_visibility_lookup_logs_and_raises_the_class_only`, `test_the_edit_lock_lookup_logs_the_class_only`, `test_the_delete_guard_logs_the_class_only`, `test_the_delete_guard_logs_an_unreadable_body_by_class_only`, `test_the_device_group_lookup_logs_the_class_only`, `test_the_bulk_device_group_lookup_logs_the_class_only`, `test_the_routing_pass_failure_carries_the_class_only`, `test_a_fault_that_is_not_the_calls_own_logs_its_traceback`, `test_the_delete_guard_answers_a_body_nested_too_deep_with_its_503`, `test_a_visibility_body_that_cannot_be_used_fails_closed`, `test_a_visibility_body_of_uuid_strings_is_read`, `test_a_visibility_object_with_no_device_ids_reads_as_none_visible`, `test_a_config_id_that_json_makes_false_reads_as_absent`, `test_a_routing_pass_body_that_cannot_be_used_fails_closed`, `test_a_routing_pass_body_of_the_documented_shape_is_read`); `services/cabling/tests/test_peer_answers_that_cannot_be_used.py` (`test_a_group_list_that_cannot_be_used_is_not_known`, `test_a_reservation_list_that_cannot_be_used_blocks_nothing`, `test_a_name_answer_that_cannot_be_used_is_raised_with_its_reason`)

## 11. Configuration

Cabling-service environment variables; [ENV_VARS.md](../ENV_VARS.md) has the full list.

| Setting | Default | Effect |
|---|---|---|
| `ENFORCE_DEVICE_GROUP_BOUNDARIES` | `true` | Turns the device-group boundary and the existence check on cabling on or off (TOPO-BOUND-6) |
| `INTERNAL_API_TOKEN` | empty | Shared service token. Empty makes every internal route refuse with 403 and every outbound internal call send an empty token |
| `INVENTORY_SERVICE_URL` | `http://inventory:8000` | Inventory base URL for every inventory call in section 10 |
| `RESERVATIONS_SERVICE_URL` | `http://reservations:8000` | Reservations base URL for the edit lock and the delete guard |
| `EXECUTION_SERVICE_URL` | `http://execution:8000` | Execution base URL for the unreleased-ports read of a sharing change (TOPO-SHARE-4) |
| `SECRET_KEY`, `ALGORITHM` | required, `HS256` | JWT verification |
| `CORS_ORIGINS` | empty | Allowed browser origins |
| `DB_SCHEMA` | `cabling` | Postgres schema |
| `LOG_LEVEL` | `INFO` | Log level |

Fixed in code, not configurable: 5 version-allocation attempts; 3 path-choice attempts
per save or activation; 100 cables per sharing chain; 40 ports per unreleased-ports
request; 4 s per execution call; 256 enumerated paths per
query; 2000 pairs per pathfind batch; 200 items per bulk connection request; 500
reservation ids per devices batch; 10 connection ids in the by-device sample; active fork
listing `limit` up to 1000 (default 200); 5 s for inventory group and visibility calls and
for the reservations lookup; 10 s for name resolution; 4 s per call and 20 s in all for the names of an export; 4 s per routing-pass inventory call,
12 s for the whole pass, 500 devices per type batch, 8 concurrent config reads; 64
characters per route field; 64 levels of nesting per canvas (TOPO-SHAPE-2); editor draft
autosave after 2000 ms.

## 12. Test coverage map

| Level | Where | Notes |
|---|---|---|
| Unit | `services/cabling/tests/` (in-memory SQLite, direct handler calls in `test_route_handlers_direct.py`); `services/common/tests/test_l3_validation.py`; `frontend/src/test/lib/`, `frontend/src/test/components/`, `frontend/src/test/stores/topologyStore.test.ts`, `frontend/src/test/hooks/` | Advisory locks and `FOR UPDATE` are no-ops on SQLite, so concurrency is proven only by the live-Postgres suites |
| Functional (through the service API) | `services/cabling/tests/test_topologies.py`, `test_connections.py`, `test_connections_bulk.py`, `test_pathfind.py`, `test_bulk.py`, `test_bulk_export_names.py`, `test_bulk_malformed_csv.py`, `test_forks.py`, `test_fork_lines.py`, `test_fork_validate.py`, `test_fork_versions.py`, `test_fork_write_order.py`, `test_fork_l3_routes.py`, `test_topology_list_controls.py`, `test_list_order_tiebreak.py`, `test_visibility_oracle.py`, `test_canvas_shape_routes.py`, `test_failure_wording.py` (httpx against the app); the live-Postgres suites `test_fork_restore_save_race_live_pg.py`, `test_fork_port_claim_race_live_pg.py`, `test_fork_write_order_live_pg.py`, `test_fork_lines_live_pg.py`, `test_l3_route_key_width_live_pg.py`, `test_topology_list_order_live_pg.py` | The live suites run in the `make master` and `make everything` gates |
| Integration (running stack) | `tests/integration/test_pathfinding.py`, `test_cabling_group_boundary.py`, `test_connection_device_existence.py`, `test_connection_list_paging.py`, `test_bulk_import_export.py`, `test_topology_validate_gate.py`, `test_topology_delete_guard.py`, `test_topology_list_controls.py`, `test_reservation_fork_flow.py`, `test_fork_save_port_resolution.py`, `test_live_edit_topology.py`, `test_l3_intent_validate_and_fork.py`, `test_template_identity.py`, `test_device_group_visibility.py`, `test_topology_save_precondition.py`, `test_topology_save_stores_what_was_sent.py` | Required job on pull requests; nightly |
| Stress and load | `tests/load/locustfile.py` (`InventoryBrowser` topology list with search and sort, `BulkExporter` export, `RoutedTopologyValidator` create, PUT, validate, delete, `BulkConnectionAdmin` bulk create and delete) | No load test covers pathfind batch, fork save, import, or the delete guard; the order and the time limit of a fork write (TOPO-ORDER-1, TOPO-ORDER-2) add no request and two short statements on rows only that fork uses; a Save whose answer was lost adds one topology GET (TOPO-UI-42) |
| Browser end-to-end | `tests/e2e/test_topology_editor.py`, `test_topologies_list_playwright.py`, `test_topology_clone.py`, `test_topology_delete_in_use_playwright.py`, `test_topology_validator.py`, `test_wiring_dialog_playwright.py`, `test_network_elements_playwright.py`, `test_l3_routing_playwright.py`, `test_fork_live_edit.py`, `test_live_edit_reservation_topology.py`, `test_topology_templates_ui.py`, `test_unsaved_changes_guard_playwright.py`, `test_bulk_import_export.py`, `test_connections_playwright.py`, `test_connections_bulk_playwright.py`, `test_topology_keyboard_building_playwright.py`, `test_topology_version_restore_playwright.py`, `test_reserve_books_the_saved_canvas_playwright.py`, `test_live_edit_newest_canvas_playwright.py`, `test_topology_lost_save_playwright.py` | Nightly and in the `make master` and `make everything` gates, not per pull request |

Not run for this document: nothing was checked against a running stack. The
live-Postgres, integration, load, and browser suites were read, not run. The unit suite of
`tests/unit/` was run. Four behaviors were confirmed by a throwaway probe against the
cabling app on SQLite (not committed): TOPO-TMPL-3 (an empty and a 300-character template
name are accepted; Postgres enforces 255 at the column), TOPO-TMPL-6, TOPO-TMPL-7, and
TOPO-BULK-4.

## 13. Known limits and gaps

### Open defects

- Issue #2692: live edit opens on the last draft stored, whoever drew it, and does not say how
  it differs from the version that is wired. So a Commit of it releases a line its drawer had
  taken off, and the person who commits reads that afterwards (TOPO-ORDER-4, TOPO-UIFORK-20).
- Issue #2693: a Commit whose save is refused leaves the devices it had just added on the
  reservation, also after the person gives the drawing up and leaves the editor
  (TOPO-UIFORK-20).
- Issue #2644: a committing import that stops with 503 `l3_config_unavailable` leaves the
  topologies before that row stored, and the import dialog shows `Failed to import
  topologies`, as though nothing had been stored (TOPO-BULK-13).

### Limits by decision

- The server does not refuse a device change that leaves a live instance out: Edit Resources
  gives one up with the same request a Commit sends, a PATCH of `device_ids`, and only a new
  field in it could tell the two apart. What keeps a Commit from it is the editor
  (TOPO-INST-4), and that the save before it is refused when its canvas lacks an instance
  (TOPO-INST-7). A caller of the API that leaves one out destroys it, as before.
- A reservation whose fork cabling refuses (`reservations.md` RES-FORK-2) has no canvas, so its
  instances are drawn once the refusal clears.
- A line between two instances does nothing and the editor draws none (TOPO-INST-6); what one
  should do is issue #2653.
- A topology PUT stores `data.device.name` and the other display fields as sent, and a
  save that differs from the stored canvas only in them appends no version
  (TOPO-STRIP-4). The JSON and CSV exports write the stored name of a device that was
  deleted, that the caller may not see, or whose stored id is not a UUID (TOPO-BULK-26), so
  such a save can change the name an export shows for it with no version recording it. The
  wiring reads device ids, which every save compares. Recorded in the docstring of
  `canvas_save_projection` and in issue #1658.
- An import compares device ids as they are spelled, so when a canvas stores a device's
  UUID other than as inventory writes it (in upper case, in braces, with `urn:uuid:`, or
  without its dashes), the topology's own unchanged export, when it names the device, is a
  changed canvas to an import (so TOPO-BULK-17 applies), and the first one that is not
  rejected stores the id in inventory's spelling, of the same device, with one version.
- Duplicate, reverse-duplicate, and second-cable-on-a-port connections are accepted, and
  ports are not checked against inventory (TOPO-CONN-4). Recorded in the docstring of
  `create_connections_bulk`, the "warn, never block" comment in `MultiConnectDialog.tsx`,
  and the comment on `BulkConnectionAdmin` in `tests/load/locustfile.py`.
- Single create fails open on an unverifiable device group while bulk create fails
  closed (TOPO-BOUND-3, TOPO-BOUND-4). Recorded in the docstrings of
  `_enforce_device_group_boundary` and `_resolve_group_cache_for_batch` (issue #392).
- The device-group boundary is checked at create only; existing connections are never
  re-validated. Recorded in the comment on `enforce_device_group_boundaries` in
  `services/cabling/app/config.py` and in [ENV_VARS.md](../ENV_VARS.md).
- Every role reads every topology, canvas included (TOPO-LIST-1, TOPO-CRUD-2); export
  and clone follow from that. Recorded in [ROLES.md](../ROLES.md), Get a topology
  (issue #763).
- The edit lock fails open while the delete guard fails closed on the same reservations
  answer (TOPO-EDIT-6, TOPO-DEL-3). Recorded in `reservation_guard.py` and
  [ROLES.md](../ROLES.md), Delete a topology.
- A reservation created between the delete guard's check and the delete's commit can
  still reference a deleted topology. Recorded as a known limit in `reservation_guard.py`
  and [ROLES.md](../ROLES.md).
- The sharing chain is everything a walk reaches through driverless devices (TOPO-SHARE-2),
  because HERD records no pairing between a patch panel's ports: on a panel that also
  carries a server, no trunk is shareable, and trunks that share a panel change
  together. Recorded in ADR 0019 (risks) and the module docstring of `link_sharing.py`.
- Inventory owns templates and drivers and does not tell cabling when a device's driver
  changes, so the stored `sharing` of a cable is never judged again. A panel that gains
  a Layer 2 driver splits its chain into cables that are each still a switch-to-switch
  link. A switch that loses its driver widens its chain to every cable at it, which then
  can only be made exclusive. The worst case is a panel that gains a Layer 1 driver: its
  cables stay `shared`, so their ends are never claimed and are listed as protected, and
  two reservations may plan through the same channel; once execution refuses to
  cross-connect a protected port (BB-PROT-3), links through it fail to wire rather than
  cross. Making the chain exclusive, which needs no shareable chain, restores it.
  Recorded in ADR 0019 (risks).
- BB-PATH-3 places links one at a time in canvas order, so a link can be left with no
  path when another order would have given every link one (TOPO-PCHOICE-4,
  TOPO-VAL-15). Recorded in ADR 0019 (risks).
- The first save of a fork whose versions store no link paths keeps each link by its
  wires (TOPO-PCHOICE-3), and can move a link when another path over the fork's wires
  costs no more than its own (a tie goes to the smaller port names). That needs a second
  route between the link's ends whose wires carry no edge id (rows from before migration
  0008, or a line drawn with no id), or, for a link whose own wires carry an edge id the
  last saved canvas no longer names, a route whose wires carry such an id too (both
  lines deleted and drawn again before the upgrade). A redrawn line beside a line under
  its present id keeps its path, either way round. From then on its path is stored.
  Recorded in the docstring of `legacy_kept_paths`.
- Topology version restore is blocked for every caller, owner and admin included, while
  any live reservation references the topology, unlike the PUT lock (TOPO-VER-5).
  Recorded in [USER_GUIDE.md](../USER_GUIDE.md) and [TOPOLOGY_EDITOR.md](../TOPOLOGY_EDITOR.md).
- Every fork hop is recorded at layer `L1`; the drawn layer is a canvas annotation only
  (TOPO-FORK-16). Recorded in ADR 0009 (option C), issue #531, and the module docstring
  of `fork_save_service.py`.
- Fork create never judges routing intent (TOPO-FORK-6), and a wiring-only save with
  unchanged intent does not re-check that each switch is still attached (TOPO-FORK-21).
  Recorded in ADR 0014's phase 1 review-fixes amendment and the docstrings of
  `fork_service.py` and `l3_intent_changed`.
- Between two page sessions the fork's draft is last-writer-wins (TOPO-ORDER-1): each of two
  editors sees the other's draft only when it is opened again, and its own may be replaced
  meanwhile. Recorded in ADR 0006, [ARCHITECTURE.md](../ARCHITECTURE.md) and the
  docstring of `update_fork_canvas_internal` (issue #626).
- A fork save that names no version is stored whatever was committed since its canvas was read,
  and can release it (TOPO-ORDER-4). Recorded in ADR 0006's amendment of 2027-01-02 (issue
  #2387). The editor always names one; the seed of the manual (`seedtools/manual.py`), which
  saves the fork of a reservation it made, names none.
- A person who takes a device off with Edit Resources and adds it again, while the editor is
  open on a line to it, is asked at the next Commit (TOPO-ORDER-4): the newest version no longer
  draws that line, and the Commit would wire it again.
- A wired line whose cable was deleted from the registry is released by the next save, also
  when the canvas still draws it, and a refusal for a newer version does not list it then
  (TOPO-ORDER-4).
- Deleting a cable that live fork wiring references is not refused (TOPO-CONN-11).
  Recorded in ADR 0007 (Decision 5): a graph change under a live reservation is an
  accepted failure mode, and the recovery is a re-save.
- A line the fork draft already holds when the editor opens is marked by the server only
  after the first draft PUT, which needs an edit; opening the editor sends no PUT
  (TOPO-UIFORK-4, TOPO-UIFORK-10). Recorded in the comment on `serverEdgeProblems` in
  `TopologyEditorPage.tsx` (issue #1066).
- The editor's unsaved-changes guard leaves some changes Save would store without a
  question (TOPO-UI-24): a redrawn line's handles and port ids, and a move under 0.001
  flow units. A stored canvas that already holds a dynamic placeholder (from an import or
  a raw API write; the editor never saves one) reads as unsaved as soon as it opens,
  because a save would drop the placeholder. Live edit never asks, so a tab closed within
  the autosave delay can lose the last edit (TOPO-UI-29), and signing out drops unsaved
  edits without one (TOPO-UI-28). Recorded in issue #1342, the docstring of
  `canvasHasUnsavedEdits` in `frontend/src/lib/forkDiff.ts`, and the comment above
  `hasUnsavedChanges` in `TopologyEditorPage.tsx`.
- Three cases of a plain version Restore are left as they were by issue #1659, which
  lists them in its comments (TOPO-UI-11). An edit made on the canvas after the Restore
  dialog is closed, while the restore is still in flight, is replaced with no question
  when the restored canvas lands, and the `Restored vN` toast is the only signal. A Save
  and a Restore in flight together are ordered by the save precondition since issue
  #1813: a Save cabling handles after the restore names the revision from before it and
  is refused (TOPO-UI-37), and a Save it handles first is taken and the restore then
  replaces it; that Save's answer, arriving after the restored canvas landed, leaves the
  restore's revision as the one the next Save names and the restored topology in the
  cache, and a refusal arriving then opens no dialog (TOPO-UI-37). A Save answered while
  a restore's answer is in but its canvas has not landed yet (the inventory batch is
  still out) counts as answered before the landing: its answer replaces the restored
  topology in the cache until the topologies the Save reads again land. The Save's
  `adoptsAnswer` is asked twice, by `useUpdateTopology` before its cache write and by the
  editor once the Save resolves. A landing that falls between the two makes the editor
  leave the answer alone and keep the landing's revision; when that landing wrote the
  cache before the hook did, the Save's answer stays in the cache until the topologies
  the Save reads again land. A restore answer that carries
  no canvas (cabling answers one in practice) keeps the canvas on screen, and the
  unsaved-changes guard then compares the canvas a Save would send (during a preview, the
  canvas kept for Exit; TOPO-UI-24) with a null stored canvas, so the page reads unsaved
  whenever that canvas holds a node or a line.
- The save precondition is a breaking change for a `PUT /topologies/{id}` caller outside
  this repository: one that sends a canvas with no `expected_revision` onto a topology
  that already has a canvas is refused with 428 (TOPO-EDIT-7), by decision (issue
  #1813). A rename naming no revision, a version restore, and an import take no
  precondition and are last-writer-wins on the name, the restored version, and the
  imported canvas; each moves the revision, so an editor's next Save is refused rather
  than replacing them (TOPO-EDIT-8). The editor reads the revision once per load: a
  refetch on window focus that shows another tab's save changes what the unsaved-changes
  guard compares with (the page then reads unsaved) but not the canvas on screen, and the
  next Save opens the `Topology changed` dialog (TOPO-UI-37). The version list's
  `Restore` after a lost answer compares the stored canvas with the version's as JSON
  values, so a topology whose stored canvas already equalled the version's reads as
  restored either way (TOPO-UI-11). That comparison is one read: it can land before
  cabling commits a restore it is still working on, or after another writer replaced
  the restored canvas, so a restore read as not stored may still be applied. The toast
  says only what the read showed, and the dialog offers Restore again, which then
  appends a second version; nothing is lost, since the next Save names the revision the
  screen was read at and is refused if the restore was stored (TOPO-UI-37). A Save after a
  lost answer is judged by one read as well (TOPO-UI-42): one that cabling stores after
  that read, or that another person's save replaced before it, reads as not stored, and the
  next Save opens the `Topology changed` dialog.
- CSV import and export do not carry nodes with no edge, positions, or network elements;
  JSON is the lossless format (TOPO-BULK-3). An unchanged CSV costs a topology none of
  them, and one that changes a line replaces the whole canvas (TOPO-BULK-16). Recorded in [BULK_IMPORT_EXPORT.md](../BULK_IMPORT_EXPORT.md).
- A canvas node with a label but no `data.device` object is not a topology-template role
  (the malformed shape behind #989): the shared predicates classify it as neither device nor
  element. Decision to review (#989).

### Rules with no test

- TOPO-CONN-11: deleting a connection that a live fork's wiring uses.
- TOPO-TMPL-9: instantiate not checking assigned device ids.
