# HERD Improvement Directions

This document lists how HERD gets faster, more reliable, and easier to change. It is
deliberately separate from [PLANNED_FEATURES.md](../PLANNED_FEATURES.md) (new
capabilities) and [FEATURES.md](../FEATURES.md) (what ships today): this file is about the
quality of what already exists, the non-functional work, and the refactors worth doing
before the codebase grows further. Nothing here is a new feature.

Each item names a file, an open issue that holds the full description, or both. Bugs are
not listed here; they are in the issue queue under the `bug` label. Items are ordered within each section by impact.

Last substantive review: 2026-07-02 (four read-only audit passes: security, integration
correctness, performance, source-vs-symptom). Each item was checked against the code and
the issue queue on 2026-12-23.

## Performance and scalability

- **Canvases read and thrown away by list routes
  ([#2198](https://github.com/vendrabuck/HERD/issues/2198)).** The topology, version, and
  topology template lists select whole rows, `canvas_data` included, and leave the canvas
  out of the answer (`services/cabling/app/routes/topologies.py`, `list_topologies`), so a
  page costs what its canvases weigh and not what it returns.
- **The utilization report's activity pass
  ([#2015](https://github.com/vendrabuck/HERD/issues/2015)).** It does a second round of
  work per reservation (`services/reservations/app/services/reporting_service.py`,
  `_add_activity`). The report's window is capped by `UTILIZATION_MAX_SPAN_DAYS` (366 by
  default).
- **One round trip per device lock
  ([#1966](https://github.com/vendrabuck/HERD/issues/1966)).** The booking gate takes its
  device locks one statement at a time
  (`services/reservations/app/services/reservation_service.py`, `_acquire_device_locks`).
- **Requests per keystroke in device searches
  ([#1994](https://github.com/vendrabuck/HERD/issues/1994),
  [#1995](https://github.com/vendrabuck/HERD/issues/1995)).** Edit devices and the device
  typeaheads search on every keystroke, where the list pages wait 300 ms, and Edit devices
  can send a burst of availability checks
  (`frontend/src/components/reservations/EditDevicesModal.tsx`).

## Reliability and operations

- **Request ids, metrics, and readiness
  ([#1343](https://github.com/vendrabuck/HERD/issues/1343)).** No request id crosses the
  services, no service exposes metrics, and `/health` proves only that a service answers.
- **No bound on a lock wait or a statement
  ([#1967](https://github.com/vendrabuck/HERD/issues/1967)).** The shared engine
  (`services/common/herd_common/database.py`) sets no lock or statement timeout, so a
  booking can wait on another writer without end.
- **Numeric settings with no upper bound
  ([#1763](https://github.com/vendrabuck/HERD/issues/1763)).** Most durations accept any
  size, so a value in the wrong unit loads without a word.

## Structural and refactor directions

These are not bugs; they are shape improvements that reduce the cost of the next change.

- **Split execution's consumer
  ([#1341](https://github.com/vendrabuck/HERD/issues/1341)).**
  `services/execution/app/services/nats_consumer.py` is over 7,400 lines. The reads of
  other services have moved to `services/execution/app/services/wiring/upstream.py`; the
  Layer 1, 2, and 3 wiring, the dynamic instances, and the event dispatch are still in the
  one file.
- **Extract the per-switch driver-execution loop.** The three layered reconcile appliers in
  that file (`_apply_wiring_pairs` for L1, `_apply_l2_memberships`, `_apply_l3_adjacency`)
  share a near-identical per-switch skeleton: load the driver, one login, a guarded
  per-item action loop with ExecutionRun bookkeeping and result-gated ledger writes, one
  logout. A shared helper that takes a per-connection-type plan would leave one skeleton
  and three small planners.
- **One pooled internal HTTP client everywhere
  ([#1346](https://github.com/vendrabuck/HERD/issues/1346)).** acl, notifications,
  integration, and secrets share the pooled client of
  `services/common/herd_common/internal_client.py`; the other services still open a client
  per call.
- **One consumer runtime ([#1350](https://github.com/vendrabuck/HERD/issues/1350)).** The
  shared pieces are in `services/common/herd_common/jetstream.py`
  (`run_durable_consumer`); execution still runs a loop of its own.
- **Consolidate the config-schema resolution path.** Driver-published schema or registry
  fallback is resolved in inventory (`services/inventory/app/routers/device_configs.py`,
  `_validate_config_for_device`), in execution before a
  `configure` call, and by the AI assistant's schema tool. A single `herd_common` resolver
  would keep the three from diverging.
- **Standard static gates ([#1304](https://github.com/vendrabuck/HERD/issues/1304)).** ruff
  runs three rule sets (`E`, `F`, `I`), no Python type checker runs, and nothing enforces a
  coverage floor.

## How to use this document

When starting non-feature work, check here first: if it is listed, the grounding and the
fix direction are already scoped. When a review or audit surfaces something new, add it
here with a file reference and (if filed) an issue link, ordered by impact within its
section. Prune items when their issue closes.
