# HERD Features

This document tracks what HERD currently supports; what is planned is in
[PLANNED_FEATURES.md](PLANNED_FEATURES.md).
For the big-picture story of why HERD exists, see [README.md](README.md). For
architectural detail, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). For the
exact rules each feature follows, with the code that enforces each rule and the test
that pins it, see the as-built specifications in [docs/specs/](docs/specs/README.md),
one per area; all ten areas are written.

**Status legend:**

- **Shipped**: implemented and on the main branch.

---

## Identity and access

- **Local authentication** (Shipped): email and password sign-in with bcrypt-hashed
  passwords and JWT issuance with refresh-token rotation.
- **Sign-in attempt limit** (Shipped): auth counts password attempts per source address
  and answers 429 with `Retry-After` once a source has used its allowance
  (`AUTH_LOGIN_MAX_ATTEMPTS` over `AUTH_LOGIN_WINDOW_SECONDS`, 60 over 60 seconds by
  default; IAM-LOGIN-7 in
  [docs/specs/identity-and-access.md](docs/specs/identity-and-access.md)).
- **LDAP / Active Directory authentication** (Shipped): pluggable via `AUTH_METHOD=ldap`.
  Users JIT-provision on first successful bind. The seeded superadmin account stays
  a local account, and a local account cannot log in while `AUTH_METHOD=ldap`; see
  the LDAP section of [docs/ADMIN_HANDBOOK.md](docs/ADMIN_HANDBOOK.md) for how role
  changes work in LDAP mode.
- **OpenID Connect single sign-on** (Shipped): `AUTH_METHOD=oidc` sends people to an
  external identity provider (authorization-code flow with PKCE) and creates their
  HERD account on the first sign-in, keyed by the provider's issuer and subject; HERD
  stays the authority for roles and groups. Chosen and configured on the config page
  (the `oidc` method and the OIDC group, which refuses a configuration auth would
  refuse), with an opt-in break-glass password login for a local superadmin and
  superadmin API routes that repair a changed issuer or subject (ADR 0016,
  `docs/design/0016-oidc-single-sign-on.md`, issue #37; the OIDC section of
  [docs/ADMIN_HANDBOOK.md](docs/ADMIN_HANDBOOK.md)).
- **Directory group sync** (Shipped): admin-managed mappings from directory
  groups to HERD groups, an on-demand or interval-scheduled fail-closed
  reconcile of membership (with pre-provisioning of new users), and an opt-in
  deactivation/reactivation sweep for users removed or disabled upstream,
  guarded by a circuit breaker (ADR 0011, `docs/design/0011-ldap-group-sync.md`,
  issue #38, all six phases delivered). Managed from the admin UI
  (`/admin/ldap-sync`): mapping CRUD, a sync-now button, and run history; the
  interval loop prunes run history past `LDAP_SYNC_RUNS_RETENTION_DAYS` (default 90).
- **Three-role RBAC** (Shipped): user, admin, superadmin. See
  [docs/ROLES.md](docs/ROLES.md).
- **User profile** (Shipped): every account has a display name, plus an optional
  contact email (where email notifications go instead of the sign-in email) and an
  optional phone number (stored and shown only). Each user edits their own on
  Settings; admins and the superadmin edit any account's from Admin > Users
  (issue #1252; IAM-PROFILE rules in
  [docs/specs/identity-and-access.md](docs/specs/identity-and-access.md)).
- **User groups** (Shipped): organize users into teams with bulk member management.
- **Resource-level ACL grants** (Shipped): group-based view and manage grants on
  devices, topologies, reservations, and secrets, via the acl service's API and
  an admin-only Grants page (`/admin/grants`) to list, filter, create, and
  delete grants (issue #397).
- **API tokens page** (Shipped): an admin-only page (`/admin/api-tokens`,
  Administration, API Tokens) over the auth service's token routes: it lists every
  token with its principal, role, status (Active, Expired, or Revoked), expiry, and
  last use; creates one for any account the admin does not outrank, offering only the
  roles the server would accept; shows the raw token once, with a copy action, and
  keeps it nowhere after the dialog closes; and revokes a token behind a confirm
  (issue #1330; IAM-APITOK-12 to IAM-APITOK-14 in
  [docs/specs/identity-and-access.md](docs/specs/identity-and-access.md)).
- **Webhooks page** (Shipped): an admin-only page (`/admin/webhooks`,
  Administration, Webhooks) over the integration service's webhook routes: it lists
  every subscription with its target URL (shown as text, never followed), description,
  events, and Active or Paused state; registers one, refusing in the form exactly what
  the server's schema refuses; shows the generated signing key once, with a copy
  action, and keeps it nowhere after the dialog closes; pauses (behind a confirm) and
  resumes; deletes behind a confirm; and shows each subscription's newest 100 delivery
  ledger rows with their status, attempts, and last error (issue #1330; INTEG-UI-6 to
  INTEG-UI-9 in [docs/specs/integration.md](docs/specs/integration.md)).
- **Secrets page** (Shipped): an admin-only page (`/admin/secrets`, Administration,
  Secrets) over the secrets service's admin routes: it lists every secret no service
  manages with its name, type, description, key version, and last update; creates one,
  its value typed as key and value entries (masked, or multi-line for a key file or
  certificate) and refused in the form where the service refuses it, or where a browser
  field cannot hold the text as typed; edits its type and description and, when asked,
  replaces its whole value, sending only what changed; deletes behind a
  confirm, naming the hypervisors that still use a secret it cannot delete; and rotates
  the encryption key behind a confirm. A value is never shown or read back, and is held
  only in the open dialog (issue #1330; OPS-SECRET-25 to OPS-SECRET-29 in
  [docs/specs/operations-and-observability.md](docs/specs/operations-and-observability.md)).
- **Encrypted-at-rest credential store** (Shipped): a dedicated secrets service
  holding named secrets whose payloads are AES-GCM envelope-encrypted (an
  environment-supplied key-encryption key wraps per-version data-encryption
  keys), with ACL-gated reveal, an internal-token retrieval surface for
  automated provisioning, and online key rotation that binds every secrets replica
  without a restart. Deleting a secret is
  refused with 409 while any hypervisor still references it (fail-closed when
  inventory is unreachable, no force flag). A secret a service manages (a webhook
  signing key) is listed with its `managed_by`, but its reveal, update, and delete
  answer 409, an admin included (issue #1650). See
  [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
- **Device group visibility** (Shipped): non-admin users only see devices in their
  assigned groups, plus the instance devices of their own `PENDING_PROVISION` or
  `ACTIVE` reservations (issue #1030). A dynamic template is visible and bookable
  only through its hypervisor's device group, admins only when none is set (issue
  #1053).

## Inventory

- **Device and port templates** (Shipped): user-defined templates with typed custom
  fields (string, number, boolean, dropdown, password) and per-field defaults.
- **Driver packages** (Shipped): standalone driver entities classified by connection
  type (Management, Layer 1/2/3 Switch, and Hypervisor for dynamic resources). The
  four physical-device contracts are live: the execution service loads a
  user-authored Python package and invokes it at reservation lifecycle events, and
  the Hypervisor contract runs the dynamic-resource create and teardown flow (see
  [docs/DRIVERS.md](docs/DRIVERS.md#connection-types-and-their-driver-contracts)).
  A package declares capabilities in `driver_metadata.json` (for example
  `supports_dry_run` and `supports_vrf`) and either vendors its dependencies in
  `_deps/` or ships a `requirements.txt`, which is installed only when the operator
  sets `ALLOW_DRIVER_PIP_INSTALL=true`. Stored on local filesystem by default;
  MinIO/S3-compatible storage supported when configured.
- **Inventory page filters** (Shipped, issue #842): Status, Template (labelled with
  vendor and model), and Topology filters beside the name search, each with an All
  option, composing with the search and pagination, saved per user and restored on the
  next visit, with a Clear filters control and a filtered-empty state.
- **Device delete guards** (Shipped, issues #900 and #940): an admin cannot delete a
  device while a live reservation's wiring depends on it, either as a booked member or
  as a transit hop on a non-archived fork (409 `device_in_use`, with
  `reservation_ids`, `transit_reservation_ids`, and `transit_reservations`), or while any cable still names it
  (409 `device_cabled`, with `connection_count` and `connection_ids`). An unreachable
  upstream refuses with 503, and there is no force flag.
- **Port delete and rename guard** (Shipped, issue #1023): a cable records its ports by
  name, so deleting or renaming a port that any cable names is refused with 409
  `port_cabled` (with `connection_count` and `connection_ids`); an unreachable cabling
  service refuses with 503. Editing only a port's field data is never refused.
- **Exclusive vs non-exclusive flag** (Shipped): exclusive devices get conflict
  detection; shared infrastructure (such as switches) can take concurrent
  reservations.
- **Bulk import and export** (Shipped): CSV and JSON import-export for devices,
  templates, and topologies, with a dry-run preview, per-row error reporting, and
  cross-instance reference resolution by name. Every CSV writer neutralizes
  spreadsheet formulas (a text cell starting with `=`, `+`, `-`, `@`, a tab, or a
  carriage return gets a leading quote) and the importers undo exactly that, so an
  exported value round-trips (issue #910). Targets migration between HERD
  instances and bulk onboarding of existing inventory. A dry run, for devices,
  templates, and topologies alike, is a full rehearsal through the same checks as the
  committing import, rolled back at the end, so its report matches the commit row for
  row (issues #1017, #1064). Dry runs take turns: those of devices, of templates, and of
  both together run one at a time, and so do those of topologies among themselves, so two
  people who preview the same names each get the report they would get alone. One that has
  waited 60 seconds for its turn is refused with HTTP 409 (issue #2600). The device export
  leaves out dynamic-instance devices, which belong to one booking (issue #1068). A device
  or template import through the API can be told to create only (`create_only=true`): a row whose name a stored device or template
  has is then rejected, and what is stored keeps every value (issues #2591, #2609).
  Templates and the devices that use them can be rehearsed together through the API before
  either is stored (issue #2610).
  Reservations, ACL grants, and users are out of scope.

## Topology

- **Cable records** (Shipped): an admin records which device ports are cabled together on
  the Connections page (`/admin/connections`), by drawing lines between two devices'
  ports and creating up to 200 at once, or one pair at a time. Pathfinding, validation,
  and wiring all run on these records. While `ENFORCE_DEVICE_GROUP_BOUNDARIES` is on
  (the default), two devices that are both in device groups and share none cannot be
  cabled together. The device page and the Inventory list show what each port is cabled
  to; for a device under test they can see, a regular user reads the name of the device
  at the far end of its cable, also when they cannot open that device (issue #2154).
- **Topologies list** (Shipped): search by name, an All or Mine owner filter, sorting by
  name, owner, created, and updated, and clone, delete, and bulk delete. The search, the
  filter, and the sort are saved per user.
- **Drag-and-drop topology editor** (Shipped): floating equipment palette with search,
  template, and topology-type filters, plus a dynamic-templates section whose entries
  drop onto the canvas as count-carrying placeholder nodes that prefill a
  reservation's dynamic requests (issue #472). Drawing a line between two device nodes
  opens a multi-port wiring dialog (issue #517): source ports in a left column, target
  ports in a right column, drag or click-to-connect, per-line L1/L2/L3 tagging, and a
  "Connect 1:1 in order" fast path for wiring two same-size switches at once; a
  toolbar "Quick connect" toggle swaps in a compact single-pair popover for the common
  one-connection case, with an escalation link back to the full dialog. Multiple
  connections between the same device pair collapse into one bundled edge on the
  canvas with a count badge and a per-connection delete. Provisioning now honors each
  line's own ports, so N connections between the same device pair provision as N
  distinct wires (issue #531). The per-line layer is a canvas annotation only, by
  decision (ADR 0009 option C): provisioning derives L2 VLAN membership and L3 route
  adjacency from the resolved path hops, not from the layer recorded on the line.
  Building needs no pointer (issue #1323): each palette card has an "Add to canvas"
  button that places it at the canvas centre (or the nearest free spot), nodes are
  selected from the keyboard (Enter, then Control or Command plus Enter for a second),
  and a toolbar "Connect selected" opens the wiring dialog for the two selected nodes.
  Line labels meet the WCAG 4.5:1 text contrast, and the layer badge keeps its layer
  color.
- **Physical and cloud topology separation** (Shipped): the topology editor refuses a
  line between a physical and a cloud device, and a booking whose devices mix the two is
  refused. Dynamic instances are the intended exception: a physical booking may carry
  them (see Dynamic resources below).
- **Topology versioning and history** (Shipped): every save that changes the canvas creates a
  version with preview, diff, and restore. Restore is refused while a pending,
  provisioning, or active reservation references the topology.
- **Unsaved-changes prompts and the save precondition** (Shipped, issues #1342 and
  #1813): the topology editor and the device template editor ask `Leave without saving?`
  before an in-app navigation throws unsaved work away, and the browser asks before a
  reload or a tab close. A topology Save names the revision its canvas was read at; when
  the topology was saved since, nothing is stored and the editor offers Reload,
  Overwrite, or Keep editing.
- **Topology cloning and reusable templates** (Shipped): clone an existing topology
  as a starting point; promote a topology to a reusable template.
- **Editable reservation topologies (fork, reconcile-on-save, as-built)** (Shipped):
  each reservation gets an editable fork of its parent topology, created on
  activation. While the reservation is ACTIVE the owner (or an admin) edits the fork
  in the topology editor's live-edit mode: edits autosave as loose drafts, and
  committing runs a set-arithmetic reconcile (release-before-build) that appends a
  fork version and leaves the parent topology's history untouched. A commit chooses
  each link's path around the ports other active reservations hold, and is refused
  with a conflict that names the blocking reservation only when every path is held. A
  reservation whose activation cabling refused because a port was held stays ACTIVE with no
  wiring: its owner sees why and is told once, and for a held port the sweep keeps asking until the port
  is free (**Edit topology** is disabled until the wiring is set up). When the reservation ends the
  fork is frozen to an immutable as-built record, viewable read-only. Two behavior
  changes from the previous design: live edits no longer mutate the shared parent
  topology or append parent versions, and PENDING reservations no longer offer
  topology editing (the fork exists only from activation). The fork is the wiring
  source of truth for every layer: a commit reconciles the hardware
  connection-by-connection across L1 switch cross-connects, L2 VLAN memberships, and
  L3 route pins, recording each outcome in a per-layer wiring ledger
  (`l1_connection_assignments`, `l2_port_assignments`, `route_assignments`), and the
  reservation detail's Wiring tab groups the rows by layer with each row's status
  (ACTIVE / RELEASED / FAILED, attempts, last error) and a manual retry for the
  hardware-retryable failures on top of the background auto-retry, both
  direction-aware (a failed release retries as a release). Once a reservation has
  ended, a failed row that HERD drives no more can be settled by hand: an admin checks
  the switch and settles the row through the API (issues #2177 and #2191). See ADR 0006, ADR 0007,
  and ADR 0009 (issues #345 and #416, delivered).
- **Fork version preview, diff, and restore** (Shipped): the live-edit history
  panel's per-version list (newest first) offers Preview, a client-side Diff, and
  Restore. Preview renders a version's canvas read-only on top of the live draft,
  banner and Exit visible, with editing, the wiring dialog, and Commit all locked
  until you exit. Diff compares any version against another version or the
  current draft, listing added and removed devices and wires in the panel and
  color-highlighting added/removed edges on the canvas. Restore copies a past
  version's canvas onto the fork's draft; nothing is wired until you run
  Commit to reservation, and that commit is what appends the version carrying
  the "restored" marker (a restore alone appends no version, only a "Draft
  restored from version N (unsaved)" indicator that clears on the next
  commit). See the ADR 0006 addendum (issue #622).
- **Network element objects** (Shipped): a canvas node kind, `networkElementNode`,
  models non-device infrastructure a topology needs to reference but not
  provision: a shared VLAN segment, a management subnet, an external cloud, or a
  patch-panel trunk (four fixed types). Many device ports can attach to one
  element with a many-to-one edge, avoiding both a fake device with no driver and
  a combinatorial device-to-device mesh. Attachments are ordinary edges (device
  always the source, element the target, normalized regardless of which side you
  drew from); multiple attachments to one element bundle into one edge on the
  canvas with a count badge, the same rendering the wiring dialog already uses.
  Two device ports attached to the same element validate as reachable by
  definition, with no BFS against the element itself; an element-to-element edge
  and an element edge with no device port are refused as invalid edges
  (`element_to_element`, `element_edge_no_port`). Unlike a dynamic
  placeholder, an element node and its attachment edges are saved with the
  topology and ride into reservation forks and version snapshots for free
  (canvas-native, topology-local storage; no new database table). No
  provisioning of any kind in v1: an attachment records no driver call, no VLAN,
  no route, and no ledger row, and a fork save reports the count of attachment
  edges it skipped for exactly this reason (`element_attachments_skipped`). JSON
  bulk export/import round-trips element nodes byte-for-byte; CSV export does
  not carry them, a documented limitation of that lossy format. See ADR 0012
  (issue #22).
- **Shortest-path cable routing** (Shipped): on-demand BFS (minimum-hop) pathfinding through
  Layer 1 switch infrastructure, with visual feedback on the canvas (green stroke
  and hop-count badge when a path exists, red stroke when not).
- **Shared links and backbone ports** (Shipped, ADR 0019 phase 1): an admin can mark a
  recorded trunk between two Layer 2 switches as shared, so any number of active
  reservations may use it; the Connections page shows each cable's sharing, lists the
  chains that can be shared, and shares a chain, or makes it exclusive again, on one
  confirmation that names every cable of it. A chain is every cable reached through
  devices with no driver, such as patch panels, and is changed together. A chain
  that ends at a server, a Layer 3 switch, or a Layer 1 switch is refused, and so is
  sharing while execution holds wiring on one of its ports or an active reservation
  wires one, and making it exclusive while more than one active reservation uses it. The ends of a shared connection are
  backbone ports: the editor's wiring dialog, quick connect, and element attach dialog
  show them as backbone and do not take them as the end of a drawn link, and
  execution never puts one in a reservation's VLAN or drives a cross-connect or a
  manual port action on one. Fork save and activation also choose among equal paths
  by port name, keep links of different device pairs off one cable with a Layer 1
  switch end, and keep a wired link on the path it was wired on. Not yet built: the
  rest of [ADR 0019](docs/design/0019-lab-backbone-awareness.md) (phases 2 to 6, in
  [PLANNED_FEATURES.md](PLANNED_FEATURES.md)).
- **Port cable validation** (Shipped): the editor warns about uncabled ports before
  connections are created.
- **Layer 3 routing intent** (Shipped, ADR 0014, issue #34): a Layer 3 Switch device
  node's canvas data may carry `data.l3.routes` (destination, optional next hop,
  interface, optional virtual router). Selecting a single such node opens a Routing
  panel: a route table, an Add route control, a per-row Remove, and an Import from
  device config action that copies the switch's latest config-version routes
  (replacing the table after a confirm dialog if it already has rows). A route-count
  badge on the canvas node ("2 routes") shows intent without opening the panel,
  turning red when the most recent validation found a problem. Both fork write paths
  (save and activation) resolve intent into a `fork_l3_routes` table;
  `/topologies/{id}/validate` and `/validate/internal` run a routing-intent pass with
  fourteen refusal reasons (including a two-level wiring check: the switch itself must
  be wired, and a physical interface's mapped port must carry a resolved hop), fail-closed
  on an inventory outage; a non-admin caller's canvas is redacted to their visible devices
  first, so a hidden device reports the same reason an unknown one does. Execution drives
  the intent-derived route set in precedence over the config-version fallback (see the
  Reservations section below), passing a route's `virtual_router` only to a driver whose
  package declares `supports_vrf`; a switch with a VRF route on a driver that does not
  declare it is refused with `l3_vrf_unsupported` and no driver call. Pathfinding refuses a
  non-admin caller's hidden endpoint and redacts a hidden transit hop. See
  [docs/TOPOLOGY_EDITOR.md](docs/TOPOLOGY_EDITOR.md#layer-3-routing-intent-adr-0014-issue-34).

## Reservations

- **Conflict detection** (Shipped): time-window conflict checks for exclusive devices.
- **Availability over a window** (Shipped, issue #1939): before a booking or an edit is
  saved, the create, Edit devices, end-time, and AI commit dialogs show each device
  another booking holds in the window and when it is free again, never who holds it;
  a create or edit refused for its window names the devices and their free times.
- **Activity through HERD and the long-running declaration** (Shipped, issues #1943,
  #1944, and #1946): a reservation's Details tab shows its owner and admins its
  reserved device-hours against those in which an action through HERD touched one of
  its devices (`<A> of <R> device-hours had activity through HERD`; the reservations
  list's Activity column shows `<A> of <R> h`); sessions opened directly on a device are
  not seen, and
  HERD's own health polls, device checks, wiring runs, and recipe steps never count. The
  holder of a `PENDING` or `ACTIVE` reservation can declare a long-running test, with an
  optional note, and clear it again; the declaration changes neither the window nor the
  expiry.
- **Automatic expiration** (Shipped): pending reservations activate and active
  reservations complete on schedule.
- **Reservations list search and filters** (Shipped, issue #959): a search over the
  purpose text or the first 8 or more characters of a reservation's id, and Status, Category, and Period
  (upcoming, current, past) filters, saved per user. Admins can switch the list from
  their own reservations to everyone's.
- **Reservations list sorting** (Shipped, issues #844 and #902): the Owner, Status,
  Period (start time), and Purpose headings sort the Reservations list server-side
  (ascending, then descending, then back to the default newest-first order), and the
  choice is saved per user. Status sorts alphabetically by status name.
- **Cancel before activation** (Shipped, issue #841): Cancel is offered on PENDING,
  PENDING_PROVISION, and ACTIVE reservations, matching the backend rule; Release stays
  ACTIVE-only. The reservation status writes behind it are compare-and-swap, so a
  cancel racing an activation leaves exactly one winner (issues #897 to #899).
- **Bulk cancel and release** (Shipped, issue #843): the Reservations list has a
  checkbox per row and a select-all for the current page. Cancel selected and
  Release selected fan out over the per-id endpoints behind one confirmation that
  counts what will run and what will be skipped (finished, not active, not yours
  for a regular user). Eligibility is per row and uses one rule shared with the
  single-row buttons and the detail modal, matching the backend: the owner, or an
  admin or superadmin on any user's reservation, may cancel and release (issue
  #2164). A partial failure keeps the failed rows selected and reports the counts.
- **Automatic infrastructure provisioning** (Shipped): the reservation's topology
  fork drives the connected infrastructure through drivers, initial provisioning
  included (activation stages the fork's wiring for the same connection-driven
  reconcile that later commits use): Layer 1 port cross-connects, Layer 2 VLAN
  definition and membership (fabric-aware, conflict-free VLAN ids, defined on
  the switches on first use and, when the last membership releases, deleted only from
  the switches where HERD created them, issue #1769), and Layer 3
  static routes, pinned at provision time so teardown removes what was applied,
  including the routes a partly failed route change may have left installed (issue
  #1001): the reservation's fork routing intent when the topology expresses it
  (ADR 0014, issue #34) takes precedence, falling back to the switch's latest config
  version only when it does not. A port at an end of a shared connection is never
  joined to a reservation's VLAN, and a cross-connect that names one is recorded
  failed and not driven. Deprovisioning on cancel or completion releases from
  the per-layer wiring ledgers (ADR 0009).
- **Live editing** (Shipped): the owner or an admin can modify the device list, the end
  time, and the purpose of a pending or active reservation. When an admin edits a regular
  user's reservation, each device that user cannot see is marked and cannot be added
  (issue #2169). An edit commits only if the reservation's status
  did not change while it ran (409 otherwise, issue #994), a new end time is held to
  the same maximum duration as a new booking (issue #995), and a device added to a
  pending reservation only has to be free in that reservation's window (issue #999). A device added to the device list wires
  nothing by itself: its connections are built when a topology commit draws them
  (ADR 0009 Decision 6); removing a device releases its wiring via the fork prune.
- **Names kept for deleted devices** (Shipped, issue #2150): an ended reservation keeps
  the name each of its devices had when it joined, so the reservation dialog, an admin's
  calendar, and the utilization report still name a device that was deleted since,
  dynamic instances included. Only the reservation's owner and admins read a kept name.
- **Calendar view** (Shipped): Gantt-style timeline with day, week, and month views,
  status filters, and click-to-view details. A non-admin sees only reservations on
  devices they can see, and the calendar refuses with 503 rather than show unfiltered
  rows when that visibility cannot be checked (issue #1000).
- **Lab purpose classification** (Shipped, all three phases): an optional purpose
  category alongside the existing free-text purpose field, drawn from a
  configurable taxonomy (`PURPOSE_CATEGORIES`, default qa_regression,
  support_case_replication, feature_development, customer_demo_poc, training,
  performance_benchmark, other). The create-reservation modal defaults the
  select to Unclassified and never blocks submission; the reservation owner or
  an admin can set or clear it afterward from the detail modal, in any status
  including terminal ones, so retroactive classification of past reservations
  is possible. Reporting breaks utilization down by category, by user and
  category, and by device and category, with an explicit unclassified bucket.
  Phase 2 adds AI suggestion on top: the create modal calls the AI orchestrator
  for a live preview once enough purpose text or a topology is present, and
  prefills the still-untouched category select with the top result and its
  percentage; a background loop of its own in the reservations service
  (`PURPOSE_CLASSIFY_INTERVAL_SECONDS`, 60 by default)
  classifies every reservation again at completion, cancellation, or failure,
  storing the result as a suggestion rather than writing it directly. A
  category an owner sets by hand is confirmed as is; an AI suggestion waits on
  the admin-only Purpose Review page (`/admin/purpose-review`), grouped by top
  suggested category, until an admin accepts (the top category or a chosen
  override), dismisses, or overrules an owner's pick; a **Classify history**
  action backfills suggestions for terminal reservations that predate the
  feature; a finished reservation with no suggestion can also be classified
  on demand from an admin-only **Classify now** button in its detail modal.
  Suggested-but-unconfirmed rows report in their own
  `by_purpose_suggested` bucket, shown as a distinct hatched bar in the
  reporting page's chart, never mixed into the confirmed totals; the
  `unclassified` bucket now means genuinely untouched, not merely unconfirmed.
  Both AI features are dark by default behind `AI_PURPOSE_CLASSIFICATION_ENABLED`
  and require the AI provider to be configured. Phase 3 folds transit gear
  into the device breakdowns: `by_device` and `by_device_purpose` now count a
  reservation's fork-connected switches and routers, not just its reserved
  devices, inheriting the reservation's category and reported additively
  alongside a `transit_reservations`/transit-hours pair, with a fail-closed
  `include_transit` toggle to fall back to reserved-devices-only; see
  [docs/design/0013-lab-purpose-classification.md](docs/design/0013-lab-purpose-classification.md)
  (issue #646). The suggestions read the signals HERD already holds: the free-text
  purpose, device names and templates, wiring shape, and, at reservation end, config-apply
  job names and counts, fork version count, duration, and the reservation assistant's
  transcripts unless `AI_PURPOSE_INCLUDE_TRANSCRIPTS` is false. The category rides every `reservation.*`
  lifecycle event and the `/api/v1` facade.

## Dynamic resources

- **Hypervisor-backed dynamic templates** (Shipped): a `dynamic` template type
  materializes an instance from a registered hypervisor when a reservation needs it,
  rather than referencing a pre-existing device row. Admins register hypervisors
  from an admin Hypervisors page (list, register, edit, delete) with an endpoint, a
  free-string hypervisor type, and a secrets-service credential reference validated
  at registration (a secret a service manages is refused, issue #1650), plus the device group whose user groups may see and book the
  hypervisor's templates (none means admins only, issue #1053) and an Enabled flag
  that, while off, refuses new bookings of its templates and creates no new instances
  on it (issue #1033), and pair a dynamic template with both a hypervisor and a recipe
  driver package from the template editor, which offers a Dynamic type option
  alongside Device and Port and enforces the Hypervisor-driver requirement
  client-side (issue #398). Booking is both reservation-first (the Create
  Reservation modal's dynamic instances block) and canvas-first (Equipment Browser
  dynamic templates drop as placeholder nodes whose counts prefill Reserve
  Topology, issue #472), and a booked reservation's dynamic requests render in the
  detail modal's Details tab (issue #473). The recipe driver is an ordinary driver
  package with a new `Hypervisor` connection type
  (`login`, `logout`, `create_instance`, `destroy_instance`, `status`) that reuses the
  existing sandbox, cache, and metadata machinery. Booking a dynamic template lists it
  under `dynamic_requests` on the reservation; a reservation carrying any dynamic
  request always books through `PENDING_PROVISION` and activates only once the
  execution service reports every requested instance materialized, so `ACTIVE` keeps
  meaning "usable". Execution runs the recipe's `login`/`create_instance`/`logout` in
  the sandbox, materializes a successful create as a real inventory device that the
  reservation holds (a regular user's device list and the editor's palette leave it out,
  since they show devices under test only), and records
  the outcome in an instance ledger; a recipe must derive its hypervisor-side resource
  name deterministically from the per-instance request id so a NATS redelivery
  converges on the same instance instead of duplicating it. Completion, cancellation,
  or failure tears the instance down from that ledger, mirroring the applied-state
  discipline used for L2/L3 teardown. A configurable timeout (default 900s) fails a
  reservation stuck in `PENDING_PROVISION` if the completion callback is ever lost, so
  provisioning can never strand a booking. See
  [docs/design/0004-dynamic-resources.md](docs/design/0004-dynamic-resources.md) and
  [docs/DRIVERS.md](docs/DRIVERS.md). (Issue #32.)

## AI features

- **LLM-driven topology generation** (Shipped): natural-language prompts plus
  optional PDFs, tarballs, or text files generate topology proposals as ghost
  nodes for human review. The model proposes roles and templates only; a
  cabling-aware resolver assigns each role to a concrete device the live
  cabling graph can actually connect (a deterministic backtracking search over
  candidate devices, feasibility checked through cabling's batch pathfinder),
  re-prompting the model with the unwireable template pairs before failing
  with a structured 422 `topology_unconnectable` (issue #828). The generate dialog
  takes the window you will book, and the model and the resolver see only devices free
  for that whole window (issue #1948). Committing an
  accepted proposal creates the topology and then books the reservation, with
  optional per-device config push. The structured model calls end within time
  limits HERD sets (`AI_STRUCTURED_CALL_TIMEOUT_S` and `AI_STRUCTURED_DEADLINE_S`;
  a generation that runs out answers 504, issue #2034), and the commit's pushes end
  within `AI_COMMIT_CONFIG_DEADLINE_S`: a push that got no answer is reported
  `unknown` (the device may have been configured), and a device the limit left
  unattempted is `skipped` (issue #2042). The commit is not transactional across
  services: when a step after the topology create fails, the committer deletes
  the topology it created (see the rollback section of
  [docs/AI_GENERATE.md](docs/AI_GENERATE.md)); committing also re-validates the saved
  canvas against cabling before the reservation is created, failing with a
  structured 422 `topology_unwireable` (or a 503 on a cabling outage) rather
  than only surfacing an unwired edge later (issue #827). Feature-gated by the
  presence of an AI provider configuration. The model can also propose shared
  network elements (VLAN segment, subnet, external cloud, patch trunk) and
  attach devices to them, with the committer choosing the actual device port
  on commit (issue #632).
- **Proposals under review are never saved** (Shipped, issue #2228): until **Modify**
  makes them ordinary, an AI proposal's devices and lines stay out of Save, live edit's
  autosaved draft, and a booking made from the editor.
- **Template identity suggestion** (Shipped): on the template editor an admin can ask the
  AI for a device template's likely vendor, model, and part number (**Suggest with AI**);
  nothing is stored until the template is saved.
- **Daily token quota** (Shipped): `AI_DAILY_TOKEN_QUOTA` caps the AI tokens each user may
  spend in a UTC day (0, the default, sets no cap and records no usage). A user at the cap
  gets 429 before the model is called; `GET /api/ai/quota` answers a user's own standing
  and `GET /api/ai/usage` lists everyone's daily use for admins. No page shows either yet.
- **AI generation evaluation harness** (Shipped, issue #826): an opt-in, scored
  measurement (`make ai-eval`, skipped unless `HERD_AI_EVAL=1`) of how often a generated
  proposal resolves to a wireable set of devices on a seeded stack with a configured
  provider. The same target also counts how many of the secrets that a description names a
  model proposes as plain text in a device template (issue #2622). It is in no gate and no
  CI job.
- **Reservation assistant** (Shipped): a multi-turn tool-use loop lets the
  reservation owner ask read-only questions about a running reservation
  (device state, config history, paths, recent executions), with every device
  argument held to the reservation's own devices (issue #1054), and, when
  `AI_WRITE_TOOLS_ENABLED=true`, propose and schedule config changes through
  the existing apply pipeline. Every AI-initiated apply defaults to a
  dry-run that captures the commands the driver would emit; the frontend
  shows the transcript in a confirmation modal so the user reviews and
  confirms before any real apply runs. ACL widening lets reservation owners
  write config versions and schedule and confirm applies on their own reserved
  devices for the duration of the window; an immediate apply still needs an explicit
  `manage` grant (issue #1092). Drivers
  must opt into dry-run via a `driver_metadata.json` declaring
  `supports_dry_run: true`; the inventory schedule endpoint and the execution
  sandbox refuse dry-runs against drivers that did not opt in, and the AI
  schedule tool, which always requests a dry run, relays inventory's refusal.
- **Assistant documentation lookup** (Shipped): the reservation assistant can
  search and read reference material instead of answering HERD and vendor
  questions from training data. The published HERD manual ships in the image as
  a built-in source; an operator can mount further corpora, and can optionally
  allow a bounded set of https documentation URLs. The tools are read-only,
  every result is framed as untrusted text, and a source that is not enabled is
  refused at the dispatch boundary. See
  [docs/design/0015-assistant-docs-lookup.md](docs/design/0015-assistant-docs-lookup.md).
- **AI-assisted recipe authoring** (Shipped): an admin describes a dynamic-resource
  recipe in natural language and the AI drafts the driver package, which is
  validated in the execution sandbox (AST structural checks, a stricter
  generated-recipe policy, and a simulated dry-run of the full lifecycle) with
  a bounded auto-repair loop before the admin ever sees it. A review panel on
  the drivers page shows the code, the validation report, and the dry-run
  transcripts; nothing runs against real infrastructure and nothing is
  uploaded until the admin explicitly approves. Dark by default behind
  `AI_RECIPE_AUTHORING_ENABLED`. See [docs/AI_RECIPES.md](docs/AI_RECIPES.md).
- **Devices from a description** (Shipped): on Administration, Create with AI, an admin
  picks an existing device template and describes or pastes up to 50 devices. The AI
  fills in the rows, the inventory rehearses them, and the plan shows every value, with
  a mark on each one not found in the text as a word of its own and the reason for each
  row left out. The admin refines it or types the passwords the template asks for and
  confirms the whole plan once; each row then says created, refused and why, not known,
  or not tried, and the rows not created can be planned again. It never changes an
  existing device, and a typed password reaches neither the model nor the stored plan.
  Off by default behind `AI_ADMIN_ASSISTANT_ENABLED`. The manual's page is
  [Create with AI](https://vendrabuck.github.io/HERD/manual/admin-create-with-ai.html); the design is
  [docs/design/0020-an-assistant-for-administrators.md](docs/design/0020-an-assistant-for-administrators.md).
- **Devices from a table** (Shipped): on the same page an admin pastes a table or chooses a
  CSV file of up to 500 devices of an existing template. HERD shows the columns it read and
  what the AI would be told of each, which is never a cell; the admin says which line holds the
  headers and can hold columns back. The AI, or the admin without any AI, says which column is
  which field, and HERD copies the values of the columns from the table itself. The plan counts what asks
  for a look, and each count filters the list; the rest is as above. Scripts use
  `POST /api/ai/admin/plans/table`. Off by default behind `AI_ADMIN_ASSISTANT_ENABLED`. The manual's
  part is [Give a table](https://vendrabuck.github.io/HERD/manual/admin-create-with-ai.html#table); see also
  section 8.17 of [the AI features specification](docs/specs/ai-features.md).
- **Template proposals, through the API** (Shipped): `POST /api/ai/admin/plans/template/proposal`
  proposes the structure of a new device template from an admin's description: its name,
  vendor, model, and part number, and its sections and fields. The AI picks no driver,
  default value, or group, and it cannot say that a field is not a secret. Nothing is stored
  and the inventory is asked nothing. On Create with AI the proposal fills a form that the
  admin corrects and answers for. Off by
  default behind `AI_ADMIN_ASSISTANT_ENABLED`. See section 8.18 of
  [the AI features specification](docs/specs/ai-features.md).
- **New device templates by plan** (Shipped): on Create with AI, or through
  `POST /api/ai/admin/plans/template`, an admin gives a whole device template, with the driver, the defaults, and an answer
  for each field whether it holds a password or another secret. Without that answer there is no
  plan, and a secret cannot have a default. The inventory checks the template, the admin confirms
  the plan, and HERD creates the template with the admin's own rights, reads it back, and says
  what became of it. No AI is asked. Devices from a description or a table can be added to the
  plan before the template exists, and one confirm then creates both, the template first
  (issue #2622). Off by default behind `AI_ADMIN_ASSISTANT_ENABLED`. See sections 8.15,
  8.20, and 8.21 of [the AI features specification](docs/specs/ai-features.md).
- **Pluggable LLM provider** (Shipped): decouple the AI features from a single
  proprietary provider. Set `AI_PROVIDER=openai_compat` and `AI_BASE_URL` to
  point HERD at any OpenAI-compatible chat-completions endpoint (vLLM, Ollama,
  LM Studio, OpenAI, Azure OpenAI, or an internal gateway); set
  `AI_PROVIDER=anthropic` to keep the Anthropic SDK path. Unlocks fully local
  deployments on self-hosted inference. See
  [docs/ENV_VARS.md](docs/ENV_VARS.md) for the full env-var reference and
  vLLM tool-call parser flags.

## Device configuration

- **Per-device config versioning** (Shipped): list, detail, unified diff, and
  restore of device configuration snapshots.
- **Scheduled config apply** (Shipped): schedule a config push to fire at a set
  time. A job may name a reservation; that reservation must already be active, hold
  the device, and, for a non-admin, be the caller's (issue #1104), and the job is
  skipped if the reservation is no longer active when it fires. When the services that
  decide this do not answer at the due time, the job waits and is tried again for
  `APPLY_JOB_CHECK_RETRY_SECONDS` (600 by default) before it is skipped (issue #2254). The job's creator
  or an admin can cancel it while pending. Optional
  dry-run mode runs the driver in simulation, captures the commands it would
  have emitted, and returns them via `GET /api/execution/runs/{id}/commands`
  for review before promotion to a real apply. A scheduled apply's run carries the
  job's reservation, so the reservation owner can read that transcript. A failed or
  timed-out run retried later repeats its mode, so a retried dry run stays a dry run.
- **Per-command execution transcripts** (Shipped): drivers can opt into a
  per-command transcript via the in-process `record_command` helper. Rows
  persist to `execution_command_log` with sequence, command bytes, response,
  duration, and exit status (real or simulated). The transcript backs the AI
  apply-confirmation modal and provides a queryable audit trail for any
  driver execution.
- **Health monitoring** (Shipped): on-demand device health checks via driver-defined
  `login`, `status`, `logout` are shipped, as is periodic scheduled polling.
  Admins set `poll_interval_seconds` per device or per template; the execution
  service polls each opted-in device on its cadence and stores the snapshot
  (HEALTHY, DEGRADED, UNREACHABLE, UNKNOWN). The device detail page shows a
  colored health badge with the last-poll timestamp. Failures past a threshold
  back off exponentially so unreachable devices do not flood the audit log.
  When a device crosses the failure threshold or recovers, an in-app
  notification fans out to all admins and to any users with an active
  reservation on that device. The emit-on-Nth-failure rule provides natural
  flap dedupe: a device that never accumulates threshold consecutive failures
  generates no notifications. Fleet-scale bounds cap how many due rows one
  scheduler tick claims and how many polls run concurrently, and each device
  carries a persisted poll tier (idle or in-use) flipped by the reservation
  lifecycle events the service already consumes, with optional per-tier
  interval overrides. A poller-only run mode (`EXECUTION_POLLER_ONLY=true`) lets the
  background polling work scale as its own replica fleet, separate from the API
  replicas. A concurrency setting above the asyncio thread-pool cap logs a startup
  warning.
- **Driver-published configuration schemas** (Shipped, issue #23): a driver may declare
  an optional `config_schema()` classmethod returning a JSON Schema. The execution
  service extracts it in the sandbox without instantiating the driver, caches it with
  the driver (valid for one SHA-256), and validates a `configure` call against it first,
  falling back to the central registry only when the driver publishes none or an
  unusable one. Inventory serves it at `GET /api/inventory/drivers/{id}/config-schema`,
  and the reservation assistant's `get_device_config_schema` tool reads it too. The
  checked-in `drivers/frr_mgmt` driver is the worked example: it accepts raw
  `{commands, command}` vtysh lines that the registry's vocabulary does not describe.

## Operations and observability

- **Reporting and analytics** (Shipped): admin-only utilization dashboards by user,
  device, topology type, day, and group, with CSV export. Includes a fleet
  utilization section: a per-device utilization rate against the full window, an
  idle-device view (devices with zero bookings in the window), and fleet-wide
  summary numbers, counting active plus completed reservations by default. A
  Purpose section breaks device-hours down by lab purpose category, by user and
  category, and by device and category (three additional CSV sections). Like the
  per-user and per-device sections it counts COMPLETED reservations by default,
  so a live reservation's category appears once the reservation ends; only the
  fleet section also counts ACTIVE by default. A separate `by_purpose_suggested`
  bucket (its own CSV section) reports reservations that carry an AI suggestion
  but no confirmed category yet, keyed by the suggestion's top category and
  drawn as a hatched bar distinct from the confirmed and unclassified bars, so
  a suggestion never inflates the confirmed totals. An Activity through HERD section
  sets reserved device-hours against active ones (issue #1946), a reservation released
  or cancelled early counts only to its real end (issue #1938), and the Execution runs
  card leaves out HERD's own health polls and device checks (issue #1937).
- **Notifications and dispatch channels** (Shipped): durable NATS consumers turn
  reservation lifecycle and device-health events into per-user notifications. The
  in-app bell ships alongside opt-in email, chat (Slack-style), and outbound-webhook
  channels as peer dispatchers, with the webhook HMAC-signed. Outbound sends are
  deduped on NATS redelivery and a failure on one channel does not block the others
  or in-app. An upcoming-expiry reminder fires once within a configurable lead window
  of a reservation's end time, the owner of a reservation that fails is told
  (issue #1077), and so is the owner of an active reservation whose wiring HERD
  could not set up, once per refusal, and again when HERD starts setting that wiring up
  after all (issue #2135). Per-channel and per-event opt-outs live in user
  preferences; outbound channels default off. Bidirectional chat (slash commands,
  replies) and per-user channel credentials remain out of scope.
- **Durable event delivery** (Shipped): reservation lifecycle and device-health
  events are staged in a per-service transactional outbox in the same database
  transaction as the state change, then drained to NATS by a background relay that
  retries across a messaging outage and prunes old rows (it claims each row with
  `FOR UPDATE SKIP LOCKED`, so two relay replicas never claim the same row at once),
  so an outage delays delivery
  instead of silently dropping a provisioning or notification event. Consumers dedupe
  on a stable per-event id, so a relay republish is recognized as a duplicate rather
  than reprocessed. (Issue #21.) The underlying JetStream store itself is durable
  under a production deployment (a mounted volume with a configurable retention cap)
  and deliberately ephemeral under local dev, for clean-start test isolation.
  (Issue #620.)
- **Structured JSON logging** (Shipped): every backend service except config emits
  JSON logs with request middleware and business-event logging; per-service log level
  configurable (`LOG_LEVEL`, default INFO). The middleware writes one access line per
  request with its method, path, status code, and duration, never a header or a body
  (OPS-LOG-7); business events include sign-ins, device creates, updates, and
  deletes, user group and membership changes, and reservation lifecycle steps. The
  config service logs plain text through the Python standard library
  with no handler of its own, so only its WARNING and higher lines reach the container
  log.
- **Request limits and browser security headers** (Shipped): every service refuses a
  request body over `MAX_REQUEST_BODY_BYTES` (256 KiB by default, with room added on the
  routes that take a canvas, a configuration, or a file) with 413 before parsing it, and
  the gateway sends the headers [SECURITY.md](SECURITY.md) lists, a
  Content-Security-Policy on the web app's pages among them.
- **Paginated lists** (Shipped): the main list endpoints return one page of rows with the
  total count. Most take a `limit` from 1 to 500, default 50; the notifications list
  and the purpose review queue cap it at 200, and cabling's internal active-fork list
  takes up to 1,000, default 200. The frontend's pagination bar is hidden when a list is empty,
  and when every row fits on one page of a table that offers no rows-per-page
  selector.
- **Version and build visibility** (Shipped): the login page and the app header show
  the running version, and an admin-only About page lists the version, build, and
  build date of the frontend and of every backend service, read live from each
  service's `GET /version`. A service that does not answer shows as unreachable in its
  own row, and a service whose version or build differs from the frontend's is flagged,
  which is how a partly rebuilt stack becomes visible. The build string is derived from
  the release tags (`git describe`), so it needs no counter to maintain. (Issue #846.)
- **In-app help link** (Shipped, issue #960): the `?` icon in the header, beside the
  notification bell, opens the published user manual at
  <https://vendrabuck.github.io/HERD/manual/> in a new tab. Every manual page has a
  search box in its header that searches the whole manual from a prebuilt index
  (issue #1298).
- **Config service** (Shipped): zero-database web UI for configuring HERD on first
  start. Values saved through the UI take precedence over `.env`; an auto-bootstrapped
  config file stays subordinate, so pure-`.env` setups behave unchanged.
- **Schema upgrade at start** (Shipped, issue #1349): each database service brings its
  schema to its release's Alembic head when it starts, before it answers any request,
  and refuses a schema a newer release migrated, so an upgrade is `git pull` then
  `make prod`; `DB_MIGRATE_ON_START=false` turns this off. See
  [docs/OPERATIONS.md](docs/OPERATIONS.md#upgrade-path).
- **First start and extra stacks** (Shipped): `make init` (issue #1310)
  creates `.env` and generates the values a first start needs, and every host port a
  stack publishes is a setting, so `make stack-up` runs an isolated second stack on
  ports of its own.

## Integration

- **External integration API and webhooks** (Shipped): a stable, versioned
  `/api/v1` surface owned by the `integration` service for CI/CD pipelines and
  test automation to reserve and release devices, decoupled from the internal UI
  endpoints. Automation authenticates with admin-minted API tokens (a token's
  role can never exceed its principal's) exchanged for short-lived access JWTs,
  and the facade forwards the caller's identity so RBAC, device-group visibility,
  and ACL grants apply exactly as for interactive users. Admins register outbound
  webhooks for reservation lifecycle events (`reservation.created`, `.updated`,
  `.cancelled`, `.completed`, `.failed`, `.expiring_soon`) and, since issue #831,
  `device.health_transition`; each delivery is
  HMAC-SHA256 signed via `X-HERD-Signature`, at-least-once with retry and backoff,
  idempotent on the payload `event_id`, dead-lettered on exhaustion, and recorded
  in an inspectable delivery ledger. An admin can pause and resume a subscription
  without losing its ledger; a paused subscription receives no event handled after
  the pause, and a resume replays nothing (issue #1078). Each subscription's
  signing key is kept encrypted in the secrets service, never in the integration
  schema (issue #1106), as a secret the integration service manages: no admin route
  reveals, replaces, or deletes it, and it is never offered as a hypervisor
  credential (issue #1650). See
  [docs/EXTERNAL_API.md](docs/EXTERNAL_API.md) and
  [docs/api/v1-openapi.json](docs/api/v1-openapi.json). (Issue #33.)

## Roadmap

Work that has not shipped (multi-tenancy, audit logging, federated labs, mobile views,
and the rest) is listed only in [PLANNED_FEATURES.md](PLANNED_FEATURES.md), as Now, Next,
and Later. A capability moves from there to this file when it ships.

---

To suggest a new feature, open an issue.
