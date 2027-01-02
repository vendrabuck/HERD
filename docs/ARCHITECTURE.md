# Architecture

Public-facing architecture overview for contributors. For installation, see [FRESH_SETUP.md](../FRESH_SETUP.md). For admin flows, see [ADMIN_HANDBOOK.md](ADMIN_HANDBOOK.md).

HERD is a collection of FastAPI services behind Traefik, fronting a React SPA. Services are independent: each has its own Postgres schema, its own migrations, and communicates with peers over HTTP (+ NATS for events).

## Services at a glance

The React (Vite) frontend calls Traefik, which terminates TLS and routes each
`/api/<service>` prefix to one FastAPI service. The services share two backing stores:
PostgreSQL 16 (a schema per service, no cross-schema joins) and NATS JetStream for events.

| Service | Gateway prefix | Responsibility |
|---|---|---|
| config | `/api/config` | The first-startup settings API behind the `/config` page; writes the shared `config.json`, no DB |
| auth | `/api/auth` | JWT auth (local, LDAP/AD, or OpenID Connect single sign-on), RBAC, user/group mgmt |
| inventory | `/api/inventory` | Templates, devices, ports, drivers, device groups, hypervisor registry, config versions (outbox producer) |
| reservations | `/api/reservations` | Time-window reservations, conflict detection, auto-expire, activity through HERD (NATS consumer and outbox producer) |
| cabling | `/api/cabling` | Connections (exclusive or shared), topology persistence, pathfinding, reservation forks |
| acl | `/api/acl` | Resource-level grants (device, topology, reservation, secret) |
| execution | `/api/execution` | Driver execution subprocess, NATS consumer and outbox producer (DLQ) |
| ai-orchestrator | `/api/ai` | LLM topology generation, reservation assistant, recipe drafting, device plans (feature-gated; Anthropic or OpenAI-compatible provider) |
| user-profile | `/api/user-profile` | Per-user preferences (saved filters, page sizes, extras) |
| notifications | `/api/notifications` | NATS consumer + in-app notifications + prefs proxy |
| integration | `/api/v1` | Versioned `/api/v1` reservation facade + outbound webhooks (NATS consumer) |
| secrets | `/api/secrets` | Encrypted-at-rest credential store (envelope encryption under the env-supplied `SECRETS_KEK`, ACL-gated) |

The gateway prefixes are the Traefik `PathPrefix` rules in `docker-compose.yml`; every other path goes to the frontend. The gateway cuts the prefix off, and a service answers a route at that route's own path: `/api/inventory/devices` is a route, `/api/inventory/devices/` is a 404. The reservations collection, the root of its service, answers at `/api/reservations` and `/api/reservations/`.

Each service has its own Docker container. The eleven services other than config each own a Postgres schema, an Alembic migration chain, and an `app/config.py` settings module; config has none of the three.

One more container is not a service: the `restarter` (`infra/restarter/`), a standard-library HTTP server that holds the Docker socket so the gateway-routed config service does not. Its only caller is the config service's Save and Restart, over `herd-ctl`, an internal network only the two of them join; it restarts the services that read `config.json` in its own compose project ([ADR 0017](design/0017-config-restart-without-the-docker-socket.md)).

A second one is the `socket-proxy` (`wollomatic/socket-proxy`, issue #1424): Traefik discovers its routes from container labels through it rather than through a mounted Docker socket. It holds the socket and forwards only GET requests for ping, the daemon version, the container list, one container's inspect, and the event stream, refusing every other request, so the gateway, which parses every outside request, can read container labels but cannot create, start, stop, or exec into a container or read a container's files. Only Traefik and the proxy join its network, `herd-sock`, which is internal ([ADR 0017](design/0017-config-restart-without-the-docker-socket.md), addendum).

## Cross-cutting technology

- **Python 3.12** with async FastAPI + SQLAlchemy 2.x + asyncpg. Unit tests use SQLite in-memory via aiosqlite.
- **TypeScript + React 19** for the frontend; React Flow for the topology canvas; Zustand + TanStack Query for state.
- **uv workspace** manages Python deps; `herd-common` is the shared package with auth factory, logging, retry, and config-loader utilities, plus single copies of shared rules: `public_address` (the public-address predicate behind webhook destinations and the assistant's web documentation fetch), `config_redaction` (masking a driver call's stored keyword arguments, and the stored configurations and run rows the assistant relays to the model provider), `rehearsal` (the rolled-back session every bulk import dry run runs on), and `upstream_body` (the reader of another service's JSON answer, which refuses a body the caller cannot use).
- **Alembic** for migrations. Unit tests use `Base.metadata.create_all` and don't run migrations; integration/prod do.
- **Traefik v3** for TLS termination and path-prefix routing. File provider dynamic config; the Docker provider reads container labels through the GET-only socket proxy.
- **Docker Compose** is the target; each service has a Dockerfile.

The stack at a glance:

| Layer | Technology |
|---|---|
| Backend services | Python 3.12, FastAPI, SQLAlchemy 2.x (async), Alembic |
| Package manager | `uv` with workspace support |
| Database | PostgreSQL 16 (schema-per-service) |
| Async events | NATS JetStream |
| Gateway and TLS | Traefik v3; a self-signed certificate `make certs` generates per checkout, or one the operator supplies ([FRESH_SETUP.md](../FRESH_SETUP.md), step 3) |
| Object storage | Local filesystem (default) or MinIO (S3-compatible, optional) for driver packages |
| Frontend | React 19, TypeScript, Vite |
| Topology editor | React Flow (`@xyflow/react`) |
| State management | Zustand, TanStack Query |
| UI | Tailwind CSS 4, with the project's own components under `frontend/src/components/ui/` |
| Auth | The auth service's own JWTs (bcrypt, PyJWT) |

## Auth and RBAC

Three roles (`user`, `admin`, `superadmin`) encoded in a JWT signed with a shared `AUTH_SECRET_KEY`. Every service verifies tokens locally via `herd_common.auth.make_auth_dependencies`. No central gateway: each service enforces its own RBAC.

Credential verification is pluggable via `AUTH_METHOD` (see [ENV_VARS.md](ENV_VARS.md#auth)):

- `local` (default): bcrypt-hashed passwords in the `auth.users` table. `/register` is open.
- `ldap`: the auth service binds against a configured LDAP / Active Directory server on every login. Accounts are provisioned just-in-time (`auth_source='ldap'`, no local hash) on first successful bind; `/register` returns 409. HERD role assignment still happens inside HERD (roles never sync). Directory group sync (ADR 0011, `docs/design/0011-ldap-group-sync.md`) is fully delivered, all 6 phases: admin-managed group mappings, an on-demand fail-closed reconcile (`POST /api/auth/admin/ldap-sync/run`), an opt-in deactivation/reactivation sweep guarded by a circuit breaker, a background interval loop (`LDAP_GROUP_SYNC_ENABLED`, `LDAP_SYNC_INTERVAL_SECONDS`) that runs the same reconcile on a schedule and prunes old `ldap_sync_runs` rows (`LDAP_SYNC_RUNS_RETENTION_DAYS`), and the admin UI (`/admin/ldap-sync`) for mapping CRUD, sync-now, and run history.
- `oidc`: the login page sends the browser to an external OpenID Connect provider (authorization-code flow with PKCE, ADR 0016, `docs/design/0016-oidc-single-sign-on.md`); auth verifies the ID token and provisions the account just-in-time on the first sign-in (`auth_source='oidc'`, no local hash), keyed by the provider's issuer and subject, never by email. `/register` returns 409 and `POST /login` admits only the opt-in break-glass local superadmin. Roles and groups stay inside HERD. The config page offers the mode and its `OIDC_*` settings and refuses a configuration auth would refuse.

See [ROLES.md](ROLES.md) for the endpoint-level matrix and [USER_GUIDE.md](USER_GUIDE.md) for the user-facing view.

## Inter-service communication

Two auth modes, picked per call site based on whether per-user RBAC needs to apply downstream:

- **Forwarded user JWT** (`Authorization: Bearer {token}`): the downstream re-decodes and enforces RBAC / visibility. Example: inventory forwards the caller JWT to auth to resolve group memberships.
- **Internal token** (`X-Internal-Token: {INTERNAL_API_TOKEN}`): shared secret, used for service-to-service calls with no user in the flow or for follow-up writes where the originating service already authenticated the user. Example: reservations flips device status in inventory via `POST /devices/status/batch`, one all-or-nothing call per transition.

Most endpoints that accept the internal token carry `internal` in their path (`/internal/...`, `.../internal`, `/internal-download`), so the mode is obvious at the call site. Six do not: inventory's `POST /devices/status/batch`, `POST /devices/{id}/status`, `GET /devices/health-config`, and `POST /devices/resolve-by-name`, and execution's `POST /device-check` and `GET /drivers/{id}/config-schema` (inventory's own route of that last name takes a user JWT). Every internal route is listed in [ROLES.md](ROLES.md#api-reference-by-role).

In the services converted so far (acl, notifications, integration, and secrets; issue #1346, the others follow in later changes), every call to a sibling goes through `herd_common.internal_client.call_service`, which sets the auth header of the chosen mode per call and sends on one pooled HTTP client per service process, opened by the service's lifespan and closed on shutdown, so consecutive calls to the same sibling reuse a connection; the pool holds at most 100 connections and carries no cookie or default header from one call to the next. Reservations, cabling, inventory, ai-orchestrator, and execution use `call_service` at some sites and still build an HTTP client per call at others, and in them `call_service` also opens a client per call. Each call in a converted service keeps its own timeout: the calls that waited 10 seconds take it from a `<UPSTREAM>_TIMEOUT_SECONDS` setting ([ENV_VARS.md](ENV_VARS.md#service-to-service-timeouts)), and the 5-second calls keep a named constant beside the call. Calls to destinations outside HERD (webhook subscribers, the chat and outbound notification webhooks, the OIDC provider, the AI provider) use clients of their own and never share that pool.

### Failure-handling policy

Three patterns are in active use:

1. **Strict (raise 503):** user-facing reads that feed the UI. Current sites: inventory's `auth_groups.fetch_user_group_ids` and `auth_groups.fetch_user_group_names`, execution's `fetch_device` and `fetch_template`, cabling's bulk-import device-name resolution (`resolve_device_names`), reservations' calendar visibility read (`_fetch_visible_device_ids_strict`, issue #1000), execution's non-admin visibility read for run lists, run transcripts, and device health (`device_visibility.resolve_caller_visibility`), ai-orchestrator's inventory reads (`InventoryUnavailableError`, mapped to 503 by generation and the assistant, issue #1035), acl's reads of a user's groups from auth (`auth_client.fetch_user_groups` and `fetch_user_groups_internal`, issue #2254: when auth does not answer, or answers a 200 whose body cannot be used, a permission route answers 503, never a "not allowed" that nobody established; a 401 on the first read and a 404 on the second are auth's answer that the account is refused, so no groups; inventory's apply scheduler keeps its job on that 503 and asks again, and every other caller in HERD reads it as no grant), and notifications' user-profile preferences read/write all raise `HTTPException(503)` on non-200/connection errors, the cross-service convention for an unreachable dependency (matching the 503 reservations raises for an unreachable inventory). Endpoints that want fail-open layer their own try/except over these.
2. **Fail-open (return None, callers treat as "don't restrict"):** visibility filters where blocking on an outage is worse than allowing through. Sites: `reservations._fetch_visible_device_ids` (the visibility pre-check of a create and of the devices a PATCH adds only, where inventory's own batch device read already refuses an invisible device; the calendar no longer uses it, see Strict above) and `reservations.expiration` (which resolves exclusive device IDs via the best-effort `_fetch_devices_best_effort` and filters inline).
3. **Best-effort (log + swallow):** side-effect writes where the local state already moved forward. Sites: `reservations._update_device_statuses` (default), also called by `reservations.expiration`.

A fourth opt-in **retry+raise** mode uses `herd_common.retry.retry_with_backoff`. In reservations it wraps the write that sets a hold's devices `RESERVED` (`reserve_devices`: a create, a scheduled activation, and the devices an edit adds), so a create that cannot reserve lands in `FAILED` instead of silently drifting. Each attempt is one all-or-nothing inventory batch that reads anew who has the devices, so a failure never leaves part of it applied (#1351) and a retry never reserves for a hold that has ended (RES-HOLD-14). A release is tried once; the expiration sweep repeats it (RES-HOLD-13).

The lists above name the main sites of each pattern, not every call. What one call does when the other service does not answer is in the area's specification, section 10, "Interactions with other services" ([specs/README.md](specs/README.md)). Guards on a delete, or on any other write that would strand something, fail closed with 503. Two of cabling's guards fail open by decision: the edit lock on a reserved topology (`find_blocking_reservations`, asked by a canvas save, an import update, and a version restore), and the device-group boundary check of a single connection create when inventory cannot be reached or answers an error (an answer that cannot be used is 503, and a bulk create refuses the whole batch in every such case; TOPO-BOUND-3, TOPO-BOUND-4). Most reads that only decorate an answer fail open too: a device or reservation name that cannot be read is left out, and a driver's published config schema that cannot be read is replaced by HERD's built-in one. The user group names on a device's groups are the exception: they are a strict read (item 1).

## Event-driven flows (NATS JetStream)

The `HERD_RESERVATIONS`, `HERD_HEALTH`, `HERD_EXECUTION`, and `HERD_INVENTORY` source streams carry live work, plus a dedicated `HERD_DLQ` stream that retains dead-lettered messages (see below).

**`HERD_RESERVATIONS`** carries `herd.reservations.*` subjects. The reservations service publishes `reservation.created`, `reservation.updated`, `reservation.cancelled`, `reservation.completed`, `reservation.failed`, `reservation.expiring_soon`, `reservation.provision_requested`, `reservation.wiring_changed`, `reservation.wiring_refused`, and `reservation.wiring_unblocked`. Three services consume them with independent durable consumers.

Hardening: execution's consumer does not treat an event's claim about a reservation as authoritative on its own. Before running any handler for `reservation.created`, `reservation.updated`, `reservation.cancelled`, `reservation.completed`, `reservation.failed`, `reservation.wiring_changed`, or `reservation.provision_requested`, `process_reservation_message` corroborates the event against reservations' own record of the row (`GET /internal/{id}`, X-Internal-Token) via `_verify_reservation_event`: a terminal event needs any terminal status (COMPLETED, CANCELLED, or FAILED, not only the exact matching one, since a cancelled event for a row now reported COMPLETED still names a reservation that has genuinely ended); `reservation.created` needs PENDING_PROVISION or ACTIVE; `reservation.updated` needs any NON-terminal status (PENDING, PENDING_PROVISION, or ACTIVE), since the device-set PATCH stages it at function level, not only from its ACTIVE-only prune-marker branch, and `update_reservation` itself accepts either ACTIVE or PENDING; and `reservation.wiring_changed` needs ACTIVE specifically, since every `stage_wiring_changed` call site gates on it (cabling only has a fork to read once a reservation is ACTIVE); and `reservation.provision_requested` needs PENDING_PROVISION, the only status reservations stages it under, so a late redelivery behind a cancel or a timeout cannot create an instance for an ended reservation (issue #937). A mismatch or a 404 acks the message without running the handler and logs one warning (`nats_event_unverified`) carrying the event, reservation_id, and reported status, never the full payload; any other answer (a 401 or 403 while the services hold different `INTERNAL_API_TOKEN` values during a rotation, a 409, a 422, a 5xx) or a transport error raises `TransientUpstreamError` so the message NAKs and retries (and is dead-lettered after the backoff schedule if the answer persists) instead of proceeding on, or dropping the event over, an unanswerable check (issue #1215). Without this check, anyone able to publish to the broker could drive a live reservation's teardown or provisioning by naming it in a forged message; see Deployment below for why the broker itself also needs to stay off any interface other than loopback.

- **execution** (`execution-consumer`) triggers driver actions:
  - `reservation.created`: no longer drives any driver action (ADR 0009 phase 7 retired the L1/L2/L3 device-set resolvers); execution consumes it only to flip the reservation's devices to the `in_use` health-poll tier (issue #24). Initial wiring is fork-driven instead: on activation, reservations stages a `reservation.wiring_changed` for the fork's initial version, and the same layered reconcile a fork save drives (L1 cross-connects, L2 VLAN membership, L3 route adjacency) provisions it.
  - `reservation.cancelled / completed`: ledger-driven teardown (ADR 0009 phase 6): disconnect every ACTIVE `l1_connection_assignments` pair, remove every ACTIVE `l2_port_assignments` membership (releasing its VLAN allocation once the last membership leaves, and then any allocation of the reservation left with no member that no FAILED membership holds, issue #1497; the retry channels run the same check after each pass on a frozen reservation, and an allocation a FAILED row no pass drives still names stays allocated, see the wiring specification's section 13), and remove every cleanly-removable `route_assignments` pin, each released only after the driver ran. A build that FAILED with a retryable reason (a driver call that timed out may still have landed) is parked intended RELEASED and removed the same way (L3 since issue #1001, L1 and L2 since #1501), so a switch whose build failed also gets a disconnect or a VLAN remove; a row another retry pass is driving at that moment is left to that pass. Any dynamic instances the reservation booked are torn down from the `dynamic_instances` ledger the same way (see Dynamic resources below).
  - `reservation.updated`: no longer touches L1/L2/L3 wiring (ADR 0009 phase 7); an added device is conflict-checked and, on an `ACTIVE` reservation, flipped to `RESERVED` (a `PENDING` row holds nothing, so its PATCH writes no inventory status; issue #897) but wires nothing until a fork save draws its connections, and a removed device's wiring is released by the reservations PATCH handler itself: it calls cabling's internal prune-devices operation, which releases the device's rows from the fork's saved intended set (fork_connections; the draft canvas is only scrubbed of the removed device, never treated as wiring intent, so unsaved draft edits are neither built nor released), bumps the fork version, and frees the port claims, and reservations stages the released delta so the release rides the normal wiring_changed apply (the sweep's delta-less heal covers a missed staging). The PATCH also records the removed ids in a pending-prune marker in the same transaction as the edit, and the expiration sweep retries a failed prune each tick until it converges (or drops the marker once the reservation is terminal, where ledger teardown owns the release); a device added again before that is taken out of the marker and keeps its wires, and no prune sent earlier can still take them (RES-FORK-27). The device set has a number, which goes up with every change of it: the last step of the PATCH before its commit tells cabling the new one, and a PATCH that cabling does not take answers 503 and changes nothing (RES-FORK-27, RES-FORK-28). The event still drives dynamic instances behind removed devices tearing down and the issue #24 health-poll tier bookkeeping.
  - `reservation.failed`: best-effort teardown of whatever provisioning landed before the failure (issue #244), read from the ledgers rather than `action_succeeded_for_reservation` (ADR 0009 phase 6): L1 disconnect_ports for ACTIVE `l1_connection_assignments` pairs and for FAILED builds with a retryable reason (issue #1501), L2 remove_from_vlan for ACTIVE `l2_port_assignments` memberships and for such FAILED joins (the VLAN allocation is then released, and delete_vlan runs on each switch where HERD's create_vlan created the VLAN, never on one where it was already there, WIRE-VLAN-11), L3 remove_route for cleanly-removable `route_assignments` pins, each released only after the driver ran; dynamic instances tear down from the ledger, same as cancelled/completed. A reservation that failed before any provisioning tears down nothing.
  - `reservation.provision_requested`: a separate branch, entirely apart from the L1/L2/L3 flows above, that materializes a dynamic-carrying reservation's requested instances; see Dynamic resources below.
  - `reservation.wiring_changed`: connection-driven L1 reconcile (ADR 0007, issue #345 P3b). Staged by reservations when a fork save or a device removal changes the intended wiring, it names the fork's new version, and execution reads the fork's full intended set from cabling and re-wires the hardware connection-by-connection: disconnect the switch port pairs it no longer holds, then connect the new ones, applying each recorded hop verbatim (no re-pathfinding at apply time). The event also carries the cables the save released and built, which execution does not read (issue #2283): a save that moves one end of a line keeps the cable at the other end, so neither list holds the pair. The applied state is now connection-addressable in an `l1_connection_assignments` ledger (per switch port pair, status `ACTIVE`/`RELEASED`/`FAILED` with `attempts` and `last_error`) and a per-reservation `reservation_wiring_state` row (`last_applied_fork_version` for ordering plus idempotency, and a `frozen` flag set on teardown so a late `wiring_changed` is a safe no-op). Ordering is enforced consumer-side: a stale or duplicate version is a no-op, and any newer one, a sweeper heal included, reconciles convergently. A hardware apply failure never rolls back the durable save; it lands a `FAILED` row that a background auto-retry channel reattempts with backoff (the `WIRING_RETRY_*` knobs), and a hardware-retryable row can also be retried manually; since issue #491 both channels first revalidate a build-direction row against cabling's current intended set and settle a stale build (its wiring re-saved away) without driving hardware, failing closed when the intended set cannot be read. L2 VLAN membership is now connection-driven too (ADR 0009 phase 4, issue #416): the same `wiring_changed` apply, after the L1 pass, derives each reservation's intended per-port memberships from the recorded hops (a hop terminating on a Layer 2 Switch joins that switch port to the reservation's VLAN; an inter-switch trunk contributes none, and neither does a protected port, an end of a connection cabling marks shared, ADR 0019) and reconciles them against an `l2_port_assignments` membership ledger (split from the per-fabric `vlan_assignments` VLAN-number allocation), with the same result gating, direction-aware retry, and freeze semantics as L1. L3 route adjacency is connection-driven the same way (ADR 0009 phase 5): the same apply, after the L2 pass, derives switch adjacency from the fork's L3 rows and reconciles it against `route_assignments`, releasing adjacency-aware (a switch still serving another intended L3 edge keeps its routes). Since ADR 0014 phase 3 (issue #34), the route CONTENT a switch provisions is its fork's Layer 3 routing intent when present (`fork_l3_routes`, resolved from the topology's `data.l3` per switch), else the switch's latest inventory config version as before; an intent-driven switch is also the one exception to "pinned, never re-derived" (Decision 3): a fork save that changes its intent drives the delta (removes then adds, one login/logout) and advances the pin, gated by a drive-time re-validation of any stale or unstamped route and, since issue #755, a capability-gated refusal (`l3_vrf_unsupported`, no driver call) of any route naming a `virtual_router` when the switch's driver package does not declare `supports_vrf`; a declaring driver receives the VRF on every route call; an inter-switch trunk hop that the option-C derivation would otherwise skip still counts when either end carries intent (addendum X-B). Since ADR 0009 phase 7, this same reconcile also drives initial provisioning: on activation, reservations stages a `reservation.wiring_changed` for the fork's initial version instead of running the retired device-set resolvers, so an added device wires nothing until a fork save draws its connections and a removed device's wiring releases via a staged heal.
  - Idempotent on redelivery: each mutating driver action records a stable `dedupe_key` on its `execution_runs` row, and the consumer skips any action whose `SUCCESS` run already carries that key. The key is the producer-stamped payload `event_id` (the outbox row id, issue #21), which survives a relay republish under a new stream sequence, falling back to the source message's NATS `stream:sequence` for events published before the outbox existed. A NAK retry re-runs only the action that failed, never the ones that already applied (`login`/`logout` are not deduped).
  - One wiring pass per reservation at a time: each pass takes a Postgres advisory lock keyed on the reservation id, on a connection of its own outside the pool, and stops before its next layer when that connection is lost (WIRE-LAG-4). Beside the consumer, a sweep in the wiring retry loop compares each live reservation's `last_applied_fork_version` with cabling's newest fork version and runs the same reconcile for one whose event was lost or dead-lettered (`wiring_lag_sweep.py`, issue #2107).
- **notifications** (`notifications-consumer`) turns the same events into per-user in-app notifications, gated by the user's `extras.notifications` preferences in user-profile. `reservation.provision_requested` is not one of the events it (or the integration webhooks consumer below) reacts to; it exists solely to trigger the execution-side create flow.
- **integration** (`integration-webhooks-consumer`) fans the six lifecycle events a webhook can subscribe to (`reservation.created`, `.updated`, `.cancelled`, `.completed`, `.failed`, and `.expiring_soon`) out to admin-registered outbound webhooks as HMAC-signed POSTs, with a delivery ledger and dead-letter record (issue #33); see the integration-service section below. The wiring and provisioning events have no webhook event type.

**`HERD_HEALTH`** carries `herd.health.status_changed`. The execution service's health-poll scheduler publishes a `device.health_transition` event when a polled device's `consecutive_failures` reaches the configured threshold (bad_news), or when a poll succeeds after a failure that was reported so (recovery). Two services consume this stream, each with its own durable consumer: notifications (`notifications-health-consumer`) fans the event out as in-app notifications to all admins plus any users with an active reservation on the device, and, since issue #831 (PR #888), integration (`integration-webhooks-health-consumer`) fans it out to every registered outbound webhook subscribed to `device.health_transition`, the same delivery path its reservations consumer uses.

**`HERD_EXECUTION`** carries `herd.execution.activity` (issue #1944). Execution owns the stream and stages one `device.activity` event in its outbox, in the run row's transaction, for every run a person or an API token started, every scheduled apply that fired, and every admin retry; a health poll, a device check, a wiring reconcile run, and a dynamic-instance recipe step stage none. The payload carries only the device, the run's reservation or null, the kind, and the run's `created_at` (`herd_common.activity`). Reservations consumes it with its first durable consumer, `reservations-execution-activity` (DLQ subject `herd.execution.dlq.reservations`), on the shared runtime and its own connection, and writes it into the activity ledger (`device_activity_hours`, one row per reservation, device, and UTC hour, with no counter, so a redelivery changes nothing). The attribution reads only the reservations schema. `GET /api/reservations/{id}/activity` answers reserved and active device-hours for one reservation to its owner or an admin; the figure counts activity through HERD only and starts when the ledger did (there is no backfill). The same stream and durable carry `herd.execution.provision_progress` (issue #2584): what execution's reservation consumer is working on, which reservations records on the bookings that wait for dynamic instances (`herd_common.provision_progress`).

**`HERD_INVENTORY`** carries `herd.inventory.activity` (issue #1945). Inventory owns the stream, declares it at startup, and is an outbox producer since this issue: every config version that commits, a create or a restore (the assistant's proposed change included, since it posts to the create route), stages one `device.activity` event in inventory's outbox, in the version row's transaction, with `reservation_id` null, kind `config_version`, and the version's `created_at`. A number collision rolls the attempt and its staged event back together, so a committed version has exactly one event and a refused write none. Reservations consumes it with a second durable, `reservations-inventory-activity` (DLQ subject `herd.inventory.dlq.reservations`), on the same handler and connection as the execution durable, and attributes it by device and time to the reservation holding the device. A fork save needs no event: reservations relays every save to cabling and already reads the answer's `released` and `built` delta, so it records the saved reservation's own devices in its ledger itself, in a transaction of its own after the wiring staging, and a failure there is logged and never turns the save into an error.

All consumers use `ConsumerConfig(max_deliver=5, ack_wait=NATS_ACK_WAIT_SECONDS)`, 30 seconds unless a deployment sets the knob (issue #944; the in-progress heartbeat runs at half of it; see [ENV_VARS.md](ENV_VARS.md#nats)) (issue #895: no `backoff` list, since JetStream silently used one to replace the server-side `ack_wait` with `backoff[0]`, measured 1s against nats-server 2.10.29, and it only ever timed ack-timeout redeliveries, never a NAK). A transient-error NAK instead passes an explicit `delay=` drawn from each service's `NATS_NAK_BACKOFF_SECONDS` schedule (`1,5,15,60,120` in production; see [ENV_VARS.md](ENV_VARS.md#nats)), and every consumer's durable is created OR UPDATED to match its `ConsumerConfig` (`herd_common.jetstream.ensure_consumer`) before subscribing, so a durable provisioned under the old config is upgraded rather than silently keeping its stale `backoff` forever on a persistent NATS volume (`make prod`). Every fetched batch in all four consumers (execution, notifications, integration, reservations) runs through the shared `herd_common.jetstream.process_batch_with_heartbeat`, which sends `in_progress` for the running message and any queued behind it, so a handler that outlasts `ack_wait` (a slow webhook receiver, a long driver call) is not redelivered while it runs. All consumers publish poison messages (JSON decode errors, and since issue #1074 a body that is JSON but not an object, both judged by the one shared decoder `herd_common.jetstream.decode_event_object`) and exhausted deliveries to service-scoped DLQ subjects: `herd.reservations.dlq.execution` (execution), `herd.reservations.dlq.notifications` (notifications, reservations stream), `herd.reservations.dlq.integration` (integration webhooks, reservations stream), `herd.health.dlq.notifications` (notifications, health stream), `herd.health.dlq.integration` (integration webhooks, health stream), `herd.execution.dlq.reservations` (reservations' activity consumer, execution stream), and `herd.inventory.dlq.reservations` (reservations' activity consumer, inventory stream). See [OPERATIONS.md](OPERATIONS.md#inspecting-the-nats-dlq) for inspection.

Every service that talks to NATS (reservations, execution, inventory, notifications, integration) connects through `herd_common.jetstream.connect_nats` (issue #1083): the first connect is bounded (five retries two seconds apart) and then raises, so a service whose broker is down at startup logs a warning and finishes starting. Execution, and the outbox relays of reservations and inventory, then run without NATS until they are restarted; notifications, integration, and reservations' activity consumer (on a connection of its own) run their consumers on the shared durable-consumer runtime (`herd_common.jetstream.run_durable_consumer`, issue #1350), which retries a failed connect or consumer setup in the background (1 second, doubling up to 60 seconds) and starts the consumers once it succeeds, with no restart. Once a connection is established, its reconnect cap is lifted, so it survives a broker restart without limit. A bare `nats.connect(..., max_reconnect_attempts=-1)` would retry the first connect forever and block startup.

### Transactional outbox (durable event delivery, issue #21)

The lifecycle and health events above were once published to JetStream after the database transaction committed. That is a dual-write: if the process died or NATS was unreachable in the window after the commit, the event was lost with no record that one was owed, so a reservation could reach `ACTIVE` (or a device could change health state) while the provisioning or notification event never fired. The transactional outbox closes that gap.

Each producing service (reservations, execution, and since issue #1945 inventory) owns its own `outbox` table (reservations migration `0010`, execution migration `0010`, inventory migration `0026`); schema-per-service is preserved, there is no shared outbox table. The event row is staged in the same transaction as the state change it describes via `enqueue_event` (`herd_common.outbox`), so the event exists if and only if that transition committed. A background relay (`run_outbox_relay`) then drains it: it claims unpublished rows with `FOR UPDATE SKIP LOCKED` so multiple relay instances never double-publish, publishes each to JetStream with a `Nats-Msg-Id` header set to the outbox row id for publisher-side dedup within the stream's dedup window, marks the row published, and periodically prunes published rows past the retention window. A publish failure leaves the row unpublished and backs the relay off exponentially, so a NATS outage delays delivery instead of dropping it; the relay drains the backlog on the first healthy tick after the outage, which is what makes restart-recovery work.

Since issue #682, the same `enqueue_event` call also issues `SELECT pg_notify()` on the committing session (on Postgres only), and the relay runs a supervised LISTEN task that wakes it the moment that notification arrives, so a write is drained in low single-digit milliseconds instead of waiting out the tick. The tick (`OUTBOX_RELAY_TICK_SECONDS`) stays the fallback cadence exactly as before for a missed or not-yet-reconnected notification, and outage backoff is unchanged; `OUTBOX_WAKE_ON_WRITE=false` disables the notify/listen path entirely and falls back to tick-only polling.

Consumers stay idempotent on a stable key resolved by `event_dedupe_key`: the producer stamps an `event_id` into each payload, and consumers key their existing dedupe ledgers on it (execution's `execution_runs` dedupe index, notifications' `(user_id, dedupe_key)` rows and `outbound_deliveries` ledger). Because `event_id` is stable, a relay republish under a new stream sequence is still recognized as a duplicate; the key falls back to `<stream>:<sequence>` for events published before the outbox existed, so a rolling deploy stays correct.

A third consumer on `HERD_RESERVATIONS` lives in the `integration` service (durable `integration-webhooks-consumer`, DLQ subject `herd.reservations.dlq.integration`): it fans each lifecycle event out to every active webhook subscribed to it (see below). Since issue #831 (PR #888), integration runs a second, independent durable consumer, `integration-webhooks-health-consumer`, on `HERD_HEALTH` (DLQ subject `herd.health.dlq.integration`), fanning `device.health_transition` events out to webhooks the same way.

## Integration service: external API and webhooks (issue #33)

The `integration` service is the stable external surface for automation, decoupled from the internal UI endpoints. It has two halves.

**Versioned `/api/v1` reservation facade.** Traefik routes `/api/v1` to the integration service (stripping the prefix). The facade is a thin, synchronous hop that forwards the caller's bearer JWT to the reservations service, so RBAC, device-group visibility, and ACL grants are enforced downstream as the real user; the facade only validates that a JWT is present, freezes the v1 request/response contract (`app/schemas/reservation.py`, decoupled from reservations' internal schemas), and propagates upstream status codes (a slow or unreachable upstream surfaces as `503`). Endpoints: `POST /reservations` (reserve), `GET /reservations`, `GET /reservations/{id}`, `DELETE /reservations/{id}` (cancel), `PUT /reservations/{id}/release`, and the read-only `GET /reservations/{id}/wiring-status`, which relays the reservation's layered per-connection wiring status verbatim rather than freezing it into a v1 model (the manual wiring retry is not exposed through the facade).

**Machine-token exchange.** Long-lived API tokens are minted by an admin in the auth service (`POST /api/auth/tokens`, role-capped at the principal's own role) and stored only as a hash. A machine exchanges its raw token at the public `POST /api/auth/tokens/exchange` for a short-lived access JWT (`auth_source=api_token`, no refresh token), then sends that JWT to `/api/v1`. Revocation is `DELETE /api/auth/tokens/{id}`.

**Outbound webhook consumer and delivery.** Admins register subscriptions (`POST /api/v1/webhooks`: target URL, subscribed event types, shared HMAC secret). The signing key is stored in the secrets service and the subscription row keeps only its id (issue #1106); since issue #1650 it is a secret the integration service manages, created and removed through `POST /internal/secrets` and `DELETE /internal/secrets/{id}` with the internal token, and refused by the secrets service's admin reveal, replace, and delete and by inventory as a hypervisor credential. Each delivery reads it over `GET /internal/secrets/{id}/value`, and a key that cannot be read sends nothing. The two durable consumers above (`integration-webhooks-consumer` on `HERD_RESERVATIONS`, `integration-webhooks-health-consumer` on `HERD_HEALTH`) both dispatch to the same handler, which loads every active subscription matching an event and POSTs a signed copy to each concurrently. Each delivery is signed `X-HERD-Signature: sha256=<hex>` (HMAC-SHA256 over the raw body bytes, keyed by the subscription's signing key; `herd_common.webhooks.sign_body`), retried with backoff, and recorded in a `webhook_deliveries` ledger that doubles as the at-least-once dedup record (unique on `(subscription_id, event_id)`) and the dead-letter record (`status="dead"` on retry exhaustion). A failing receiver lands a `dead` ledger row and never NAKs the NATS message, so one bad target cannot re-fan-out to the others or stall the stream. A destination's host must resolve to public addresses only (`herd_common.public_address.is_public_address`, judged in `app/services/destination.py`), at registration (422) and again before each delivery (a `failed` row, no POST), unless `WEBHOOK_ALLOWED_HOSTS` names it; redirects are not followed, and the ledger's `last_error` carries only the answer's status or the error's class name. See [EXTERNAL_API.md](EXTERNAL_API.md).

## Secrets service: encrypted-at-rest credential store (issue #39)

The `secrets` service holds named secrets whose payloads are envelope-encrypted:
values are AES-GCM-encrypted by a data-encryption key (DEK), and each DEK is
stored only wrapped by the key-encryption key supplied via `SECRETS_KEK`
(base64, 32 bytes). A database dump alone never yields plaintext. GCM associated
data binds every ciphertext to its (secret id, key version) pair and every
wrapped DEK to its version, so moving ciphertext between rows fails the auth tag
instead of decrypting. The service refuses to boot on missing, malformed, or
mismatched key material.

Authorization rides the ACL service's `secret` resource type: admins manage
secrets; a group `manage` grant reveals plaintext (`GET /secrets/{id}/value`),
a `view` grant sees metadata only. `GET /internal/secrets/{id}/value` (and
`/internal/secrets/by-name/{name}/value`) is the `X-Internal-Token` surface
that automated provisioning consumes: inventory calls it when a hypervisor is
registered, and again when an update changes its secret, endpoint, or type, to
confirm the referenced secret exists, and execution's recipe
runner calls it on every dynamic-instance create or teardown to resolve the
hypervisor's credential (see Dynamic resources below). Since issue #1106 the
integration service keeps each webhook signing key here; since issue #1650 it
stores and removes the key through the internal create and delete routes as a
secret it manages (`managed_by`), which the admin reveal, update, and delete
refuse, and reads it through the internal route before every delivery.
`POST /keys/rotate` introduces a new DEK version and re-encrypts every secret;
KEK rotation is `SECRETS_KEK_PREVIOUS` plus a restart, which re-wraps stored
DEKs without touching secret rows. The key table is the source of truth and each
replica's keyring a cache (issue #1085): a replica loads a key version it has not
seen on first use, every write encrypts under the newest unretired version in the
table, and a rotation holds a transaction-scoped advisory lock
(`herd-secrets-dek-rotation`), so a DEK rotation binds every replica without a
restart. A rotation that loses a race anyway answers 409 and changes nothing; a key
version a replica cannot load or unwrap answers a fixed 503. Deleting a secret is refused with 409
`{"error": "secret_in_use", ...}` (issue #456) while any hypervisor references it,
by consulting inventory's internal `GET /hypervisors/by-secret/{id}/internal`
reverse lookup; it fails closed with 503 when inventory is unreachable or answers
with anything but a JSON list of hypervisor objects (issue #1084), and there is
no force flag. Plaintext appears only in value responses,
never in metadata, logs, or events. See
[docs/design/0003-encrypted-credential-store.md](design/0003-encrypted-credential-store.md).

## Reservation state machine

Transitions (from state, to state, trigger):

| From | To | Trigger |
|---|---|---|
| (none) | PENDING | a booking whose start is more than the start grace ahead |
| (none) | PENDING_PROVISION | a start-now booking with at least one exclusive device or dynamic request |
| (none) | ACTIVE | a start-now booking with neither, which has nothing to hold or provision |
| PENDING | PENDING_PROVISION | expiration task claims a scheduled reservation at start_time |
| PENDING | CANCELLED | the owner or an admin cancels before activation |
| PENDING | FAILED | the sweep finds the whole window elapsed before activation (issue #898); no inventory or fork call, since a PENDING row holds nothing |
| PENDING_PROVISION | ACTIVE | inventory status flip succeeds (physical-only reservations), or the execution service's provision-result callback reports success and no other reservation holds a reported exclusive device (dynamic-carrying reservations) |
| PENDING_PROVISION | FAILED | provisioning retries exhausted (physical-only reservations), or the provision-result callback reports failure or an instance device another reservation holds, or the provisioning timeout backstop hears nothing more of the instances, or the reservation's end time passes first (dynamic-carrying reservations) |
| PENDING_PROVISION | PENDING | scheduled-path flip failure retries next tick (the revert is a compare-and-swap and also releases the row's exclusive devices, holder-aware, because a same-tick predecessor's release skipped them while this row held them; issue #898), or the restart backstop reclaims a physical-only reservation stranded past `PROVISION_TIMEOUT_SECONDS` (issue #318; the winning revert also releases the row's exclusive devices, holder-aware, issue #993) |
| PENDING_PROVISION | CANCELLED | the owner or an admin cancels while provisioning is in flight |
| ACTIVE | COMPLETED | end_time passes (expiration task), or the owner or an admin releases early (`PUT /{id}/release`) |
| ACTIVE | CANCELLED | the owner or an admin cancels an active hold |

- `PENDING` is the state for scheduled-future reservations. A booking whose `start_time` is more than `RESERVATION_START_GRACE_SECONDS` ahead is created `PENDING` with no provisioning (its row still holds the window for conflict detection); within the grace, a "start now" booking is provisioned immediately, or created `ACTIVE` when it has no exclusive device and no dynamic request. The expiration task provisions a `PENDING` reservation at `start_time`: it claims the row to `PENDING_PROVISION`, flips inventory, enqueues `reservation.created` to the outbox in the same transaction, and creates the fork, the same work the immediate path does. A flip failure at activation reverts the claim to `PENDING` so a later tick retries (it does not `FAIL` the booking).
- `PENDING_PROVISION` is the transient provisioning state, entered either at create (immediate booking) or when the expiration task claims a scheduled `PENDING` reservation. For a physical-only reservation, the inventory status flip retries; success to `ACTIVE`, exhausted retries to `FAILED` (immediate path) or revert to `PENDING` (scheduled path). A reservation carrying any `dynamic_requests` (ADR 0004, issue #32) always books through `PENDING_PROVISION`, even with no exclusive devices to flip, and stays there until the execution service's `POST /internal/{reservation_id}/provision-result` callback (`X-Internal-Token`, idempotent per reservation) resolves it: success attaches the materialized device ids and activates exactly like the physical path (staging `reservation.created` for health-poll tiering and the fork, whose activation-staged `reservation.wiring_changed` provisions the initial wiring, once the dynamic devices exist); failure lands `FAILED` and releases any exclusive physical devices back to `AVAILABLE`. A duplicate or late callback is a no-op. Because a lost callback would otherwise strand the reservation, the expiration task's cycle also fails any `PENDING_PROVISION` reservation with dynamic requests once it has heard nothing for `PROVISION_TIMEOUT_SECONDS` (default 900s; `0` disables the backstop) of execution's work on its instances or on the events ahead of them (issue #2584, `docs/specs/reservations.md` section 8.20), and one whose own end time has passed. A separate branch of the same cycle covers physical-only rows (issue #318): a physical-only reservation resolves its `PENDING_PROVISION` state inline (the immediate create path, or the scheduled claim's activation), never via a callback, so a process restart in the inventory-flip window would otherwise strand it. That branch reverts a physical-only `PENDING_PROVISION` row stranded past the same `PROVISION_TIMEOUT_SECONDS` back to `PENDING` (a compare-and-swap, so a late in-process activation stays the winner), and releases the row's exclusive devices through the holder-aware release filter (issue #993: a `PENDING` row holds nothing, and a later cancel or elapsed-window failure writes no inventory status), and a later cycle re-runs the flip and activation; nothing is torn down because `reservation.created` commits atomically with the `ACTIVE` transition, so a stranded row never emitted it. The `NOT EXISTS`/`EXISTS` dynamic-request pair partitions `PENDING_PROVISION` so the two backstops never both touch one row. See Dynamic resources below.
- `FAILED` rows persist for audit but hold no devices.
- `COMPLETED`, `CANCELLED`, and `FAILED` are terminal: no transition leaves them.
- Inventory status follows holds (issue #897): an exclusive device is `RESERVED` if and only if a reservation in `PENDING_PROVISION` or `ACTIVE` holds it. The one exception is a status an admin sets on a held device: the release leaves it (issue #2531). A `PENDING` reservation holds nothing, so cancelling it, or PATCH-adding or removing its devices, writes no inventory status.
- Compare-and-swap transitions (issue #899): every status transition but one is a conditional `UPDATE ... WHERE id = :id AND status IN (:expected)` (`_claim_status_transition`; `_claim_provision_transition` is the `PENDING_PROVISION` wrapper), and only the writer that sees rowcount 1 stages the event, flips inventory, or calls cabling. The one exception is the sweep's claim of due `PENDING` rows, which relies on the row lock of `SELECT ... FOR UPDATE SKIP LOCKED` instead (RES-STATUS-3). The compare-and-swap covers the create path's `ACTIVE`/`FAILED` write, scheduled activation, cancel (expected: the exact status being left), release and the sweep's auto-complete (expected: `ACTIVE`), so a cancel that lands during the create path's inventory flip stays `CANCELLED`, stages no `reservation.created`, and the loser releases the devices it tried to reserve, unless every attempt is known not to have applied: refused with a 4xx, or never sent because the connection failed (RES-HOLD-11). `test_reservation_status_cas_live_pg.py` proves the races on Postgres. A transition into `COMPLETED`, `CANCELLED`, or `FAILED` writes `ended_at`, the reservation's real end, in the same UPDATE (issue #1938), and the utilization report counts a reservation up to it.
- Sweep ordering (issue #898): within one expiration tick, completed rows' devices are released BEFORE claimed rows are activated, and every release (cancel, release, provision failure, timeout, auto-complete) leaves a device a `PENDING_PROVISION` or `ACTIVE` reservation still holds `RESERVED` (`release_owed_devices`, log action `release_skipped_device_held`), because back-to-back bookings (`R2.start == R1.end`) are legal. A reservation's fork is archived, and an edit's wires are pruned, before the devices are released (issue #2282, RES-HOLD-16).
- A device's status in inventory is a copy of who has it, which reservations owns, with one writer and one repairer there. The writer (`write_device_statuses`, RES-HOLD-14, issue #2533) reads who has the devices and numbers the write, and inventory changes nothing for a write that comes after one with a higher number, so a write applied late undoes nothing. The repairer is the first step of every expiration tick: it repeats every release inventory has not confirmed (issue #2384, RES-HOLD-12: the transaction that ends a hold writes one row for each device into `owed_releases`, and the path that ended it tries the release once after its commit), and it asks inventory for the status of every held device and sets one shown `AVAILABLE` `RESERVED` (issue #2532, RES-HOLD-15).
- `_check_conflicts` treats `PENDING`, `PENDING_PROVISION`, and `ACTIVE` as conflicting; two concurrent creates for the same exclusive device race safely.
- On reaching `ACTIVE`, if the reservation has a topology or holds dynamic instances, which its fork draws (TOPO-INST-1), the reservations service calls cabling's `POST /internal/forks` (guarded by `X-Internal-Token`) to create an editable per-reservation fork of the parent topology, pinned to the version the booking was judged by when it named one and started at once, else to the parent's current version (issue #25, partial; RES-TOPO-9). The fork is owned by the cabling service in five tables: `reservation_fork` (fork identity and canvas, keyed by a bare `reservation_id` UUID, no cross-schema FK), `fork_connections` (the wiring snapshot for the lease, separate from the physical `connections` table), `fork_l3_routes` (its Layer 3 routing intent), `fork_versions` (immutable saves numbered sequentially per fork), and `fork_canvas_marks` (the highest canvas number the fork has stored from each of the page sessions that wrote last, TOPO-ORDER-1). A sixth table, `fork_device_sets`, keyed by the reservation and not the fork, keeps the highest number of the reservation's device set cabling was told, also before there is a fork (TOPO-ORDER-3). The endpoint is idempotent on `reservation_id`, so a retried activation returns the existing fork rather than creating a duplicate. This is best-effort: a fork-create failure is logged and does not strand the activated reservation. A refusal by cabling (a 409 or 422) is also stored on the reservation as `wiring_refusal`, which its owner and admins read, and its owner is notified once; the sweep keeps asking only for a port another reservation holds (it asks once more for any other refusal after a restart), and tells the owner when the wiring is unblocked (RES-FORK-21 to RES-FORK-25). Cabling also owns the internal fork surface (ADR 0006 P3a, delivered): read the fork (`GET /internal/forks/{reservation_id}`), edit it loosely with no reconcile (`PUT .../canvas`), save it with set-arithmetic reconcile and cross-reservation port-claim 409s (`POST .../save`), and freeze it to an idempotent as-built `ARCHIVED` state (`POST .../archive`). A version preview/diff/restore addendum (issue #622, ADR 0006 addendum) adds `GET /internal/forks/{reservation_id}/versions/{version_id}` (a single fork version's canvas snapshot) and `POST .../versions/{version_id}/restore` (restore-to-draft: copies that version's canvas onto the fork's draft `canvas_data` and names the version in `draft_restored_from_id`, without appending a version or reconciling; the next save is what appends the version carrying `restored_from_id`). Restore and save both mutate the fork row, so both now load it under `SELECT ... FOR UPDATE` (issue #626, ADR 0006 follow-up; `_load_fork(..., for_update=True)`, held from the load through the writer's own final commit or rollback), closing a race where a restore committing between a save's read and its commit could have its marker silently overwritten by the save's stale copy; canvas overwrites stay last-writer-wins by design between two editing sessions, while within one page load the newest canvas stays, whatever order its writes arrive in (`docs/specs/topology.md`, TOPO-ORDER-1). The reservations service now drives that surface for users through `GET /reservations/{id}/fork` (any status; lazy-creates the fork on first read of an ACTIVE reservation), `PUT .../fork/canvas`, `POST .../fork/save`, `GET .../fork/versions/{version_id}`, and `POST .../fork/versions/{version_id}/restore` (all owner-or-admin; `PUT canvas`, `POST save`, and `POST restore` are ACTIVE-only, while the two plain GETs allow any status, since previewing or diffing a past version after the reservation ends is the point), and archives the fork from every teardown path with a standing reconciler in the expiration sweep archiving forks of already-ended reservations. The frontend's live-edit mode edits the fork, not the parent, so live edits no longer mutate the shared parent topology or append parent `TopologyVersion` rows; after the reservation ends the fork renders read-only as the immutable as-built record. Editing is available only while the reservation is `ACTIVE`; a `PENDING` reservation has no fork yet and offers no topology editing. L1 provisioning is now connection-driven: a fork save stages `reservation.wiring_changed`, and execution brings the reservation's L1 cross-connects in line with the fork's full intended set, against its `l1_connection_assignments` ledger, exposing per-connection status and a manual retry through the reservation detail's Wiring tab (ADR 0007, issue #345 P3b, delivered for L1). The device-set PATCH no longer drives wiring (ADR 0009 phase 7): it still drives dynamic-instance add/remove and the issue #24 health-poll tier flips, but an added device wires nothing until a fork save draws its connections, and removing a device releases its wiring from the fork's saved intended set via cabling's internal prune-devices operation, staging the released delta (a durable pending-prune marker written with the edit plus an expiration-sweep reconciler retry a failed release until it converges), so its wiring and port claims release without a manual save and an unsaved draft is never built or released as a side effect. L2 VLAN membership is fork-driven after any save (ADR 0009 phase 4, issue #416): a fork edit that moves a DUT to a different switch port moves its VLAN membership, reconciled against the `l2_port_assignments` ledger. L3 route provisioning is fork-driven the same way (ADR 0009 phase 5), and initial L1/L2/L3 provisioning is now fork-driven too (ADR 0009 phase 7): activation stages a `reservation.wiring_changed` for the fork's initial version instead of running the retired device-set resolvers.

## Topology separation

Physical and cloud devices are kept apart: no line may join one to the other, and the devices booked into one reservation must all share one topology type. The rule covers the booked physical device set. A reservation may also carry dynamic requests (ADR 0004), and each materialized instance is a CLOUD device, so a reservation can hold physical devices plus dynamic instance devices; that mix is intended (see [USER_GUIDE.md](USER_GUIDE.md) and issue #291), and a dynamic-only booking is CLOUD. Three places enforce it:

1. **Reservations service (authority)**: `reservation_service` refuses a booking whose devices do not all share one topology type (422), and judges a device-set edit by the booked set only, leaving out the instance devices the reservation already holds (400, issue #1030).
2. **Topology editor**: a line between a physical and a cloud device is refused with a toast. Placing both kinds on one canvas is not refused, and cabling stores a canvas without judging the mix, so the booking is where an unconnected mix is caught.
3. **AI generation**: a proposal whose devices resolve to both types is sent back to the model for repair, and after the last repair refused with 422 `topology_mixed_types` (issue #1038).

The database does not enforce it: `topology_type` is an enum column on `inventory.devices` and on `reservations.reservations`, and no constraint compares the two.

## Topology connectivity validation

HERD has no notion of "region" or "location"; the physical cabling graph (the
`Connection` rows owned by the cabling service) is the only authority on whether
two devices can talk. Every edge a user draws in the topology editor is a claim
that a path exists between its endpoints. The same validation runs in two places:

1. **Editor (UX)**: `usePathfindPairs` resolves every edge on canvas load and on
   change. `LayerEdge` renders any edge with `pathValid === false` or
   `portsCabled === false` in red regardless of layer; reachable edges go green.
   The Reserve button is disabled when any edge is invalid.
2. **Reservations service (authority)**: when a reservation references a
   topology, `reservation_service` calls
   `POST /cabling/topologies/{id}/validate/internal` before checking device
   availability. Any unreachable edge produces a 422. Bypassing the UI is
   therefore not sufficient to create a reservation against a disconnected
   topology.
   A booking that names the topology's revision, as the editor's does, is also
   refused with a 409 when the topology has been written since (issue #2427).

The validator is exposed via two topology endpoints sharing one implementation, and a
third that judges a reservation's fork:

- `POST /cabling/topologies/{id}/validate` is the user-facing endpoint used by
  the topology editor. JWT-authenticated; restricted to the topology creator
  or admins (validation reveals which device pairs lack physical paths, so it
  carries the same RBAC as topology edit).
- `POST /cabling/topologies/{id}/validate/internal` is the service-to-service
  endpoint used by reservations during create, and for a device-set PATCH of a
  reservation that has no fork yet. Guarded by `X-Internal-Token`,
  no JWT. The booking user does not necessarily own the topology being
  reserved, so JWT-forward against the public endpoint would 403.
- `POST /cabling/internal/forks/{reservation_id}/validate`, guarded the same way,
  is what reservations asks for a device-set PATCH of an `ACTIVE` reservation:
  whether it has a fork, and whether the lines the fork wires between the devices
  of the new set still have a cable path (issue #2240).

The two topology endpoints rebuild the adjacency graph per request via
`build_adjacency_graph`, then resolve every non-proposal, non-missing-device
edge's shortest paths in a single `find_all_shortest_paths_batch_async` call
rather than one BFS per edge (issue #313). When the
caller passes the topology's device set, the rebuild loads only the edges in
that connected component (iterative frontier expansion, so off-canvas
intermediates that realize a topology edge are still pulled in) rather than
scanning the whole connections table; passing no device set falls back to a
full load. Path enumeration is capped at `MAX_ENUMERATED_PATHS` (256). Serving
fresh state on every request avoids any cross-process cache-coherence problem
if cabling is ever scaled horizontally. To express overlay links between physically
isolated fabrics (e.g., MPLS between sites), users add a virtual device and
cable to it, which lets the same validator stay strict about physical
reachability.

Since ADR 0014 phase 1 (issue #34), both validate endpoints also run an L3
routing-intent pass (`validate_canvas_l3`) alongside the edge pass: a Layer 3
Switch device node may carry `data.l3.routes` in `canvas_data`, and the pass
judges each against inventory's live device type and config content, fetched
in batches over the internal token (`POST /internal/devices/batch`, added for
this pass) and per-switch config-version reads bounded by a 12s overall
deadline (4s per call). It surfaces up to fourteen `invalid_routes` reasons
(four switch-level checks: malformed shape, not a router, unconfigured,
unattached; and ten per-route checks: destination/next-hop IP shape, interface
identity, interface-level wiring, virtual-router membership, and a duplicate
route detector) and fails closed with a
503 `l3_config_unavailable` on an inventory outage rather than silently
passing. A non-admin caller's canvas is filtered to their visible devices
first (issue #763), so a hidden switch or DUT reports the same
`missing_device` reason an unknown id gets rather than leaking its existence.
A fork save that changes the parsed L3 intent reconciles it into a new
`fork_l3_routes` table (cabling migration 0011, the L3 analogue of
`fork_connections`) under the same fork row lock as the wiring reconcile;
activation writes intent tolerantly without gating. Only saves refuse (409
`l3_intent_invalid`, 422 `l3_intent_malformed`). The per-line layer on a canvas
edge stays a canvas annotation only (see above); L3 routing intent is a
separate, device-scoped construct. Editor surfacing of this intent (the
topology editor's Routing panel) and execution-side consumption of it (this
file's `reservation.wiring_changed` paragraph above) are phases 2 and 3 of
ADR 0014, both shipped. See [docs/design/0014-first-class-layer-3-routing.md](design/0014-first-class-layer-3-routing.md).

### Device node persistence (hardening)

A device node's `data.device` in `canvas_data` is reduced to a fixed allowlist
(`DEVICE_NODE_ALLOWED_KEYS` in `services/cabling/app/services/canvas_nodes.py`:
`id`, `name`, `topology_type`, `connection_type`, `status`, `template_name`,
`template_icon`, plus `role`, the topology-template placeholder key) before it is
stored, on every cabling write boundary: topology create/update/clone/import,
every fork write (create, canvas PUT, save, restore), template create/update/
instantiate, and topology-version restore. `field_data` (which can carry
clear-text device credentials such as passwords) and every other key an
inventory `Device` record carries is never persisted into a canvas, regardless
of what a caller submits. The frontend narrows the same way before a save is
ever sent (`persistableDevice`/`persistableCanvasNodes` in
`frontend/src/lib/canvasNodes.ts`); cabling's own strip is the enforcing layer,
not a courtesy to a well-behaved client. Existing rows were scrubbed once by
cabling migration 0013.

## Device visibility

- **Admins** see every device.
- **Non-admin users** see only devices in device groups where their user groups have a permission, plus the instance devices (devices carrying a `request_id`) that their own `PENDING_PROVISION` or `ACTIVE` reservations hold (issue #1030). That grant runs inside the one non-admin visibility path, `_resolve_visible_device_ids`, which asks reservations' internal `GET /internal/held-devices` only when an instance device exists outside the caller's group visibility; an unanswerable lookup grants nothing and logs `instance_device_grant_unavailable`. Physical devices never gain visibility this way.
- **Dynamic templates** are gated the same way through their hypervisor (issue #1053): a non-admin sees and books a dynamic template only when its hypervisor's `device_group_id` names a device group their user groups have a permission on. A null `device_group_id` means admins only. `GET /templates/{id}` answers a hidden dynamic template with the same 404 as an unknown id, `GET /templates` drops hidden ones from the page and the total in SQL, and the group lookup fails closed with 503.
- `GET /inventory/devices` filters by visibility inside the DB query (not post-filter) so counts and pagination stay accurate. For a non-admin it also keeps devices under test only, so it leaves out a visible switch and a visible instance device, which the reads by id answer.
- **Execution** owns no device-group data, so its non-admin device-scoped reads (a reservation owner's run list and run transcripts, and `GET /device-health/{id}`) ask inventory's `GET /device-groups/visible-devices` with the caller's own JWT, once per request, through one helper (`services/execution/app/services/device_visibility.py`). The run list filters in SQL, a hidden run's transcript answers as an unknown run, a hidden device's health answers as an unpolled device, and an unanswerable lookup is 503 with nothing returned. Admins are unfiltered.

## Driver execution

The execution service runs admin-uploaded driver code in a separate subprocess with a
wall-clock timeout and POSIX resource limits, but without OS-level isolation (see the
security note below):

- Package format: `.zip` or `.tar.gz` (<=10 MB; at most 10,000 entries and 100 MiB uncompressed, checked before extraction; a `.tar.gz` is opened through `herd_common.bounded_tar`, which refuses a pax or GNU long-name header over 1 MiB at its header block, before it is read into memory, at upload by inventory with 422 and at load by execution, and both walk it under the same fixed ceilings on entries, decompressed stream bytes with headers counted, extended and global header bytes, a pax global `size` record, and sparse members (`DRIVER_PACKAGE_CEILINGS`); the upload also refuses a `driver_metadata.json` over 1 MiB with 422) containing a `driver.py` with a plain top-level `class Driver` statement. The load checks the class and its required methods by parsing `driver.py` (`driver_structure.py`, shared with the recipe validator), never by importing it; package code runs only in the sandbox. Every way the parse can fail, the parser's own `RecursionError` or `MemoryError` included, is a permanent load failure, and a failed load leaves no extraction directory behind.
- Required methods per connection type (from `driver_loader.REQUIRED_METHODS`):
  - `Management`: login, logout, configure, backup, status
  - `Layer 1 Switch`: login, logout, connect_ports, disconnect_ports, status
  - `Layer 2 Switch`: login, logout, create_vlan, add_to_vlan, remove_from_vlan, delete_vlan, status
  - `Layer 3 Switch`: login, logout, configure_route, remove_route, status
  - `Hypervisor`: login, logout, create_instance, destroy_instance, status. This is a dynamic-resources recipe (ADR 0004, issue #32), not a physical-device driver; see Dynamic resources below.
- Runtime: device context is passed via a temp JSON file. Non-secret context values are also exposed as `HERD_`-prefixed env vars for observability; password-typed fields are stripped from the env and reach the driver only through the temp file. Method kwargs go via a second temp JSON file (only its path is on argv), and the run row stores them masked through `herd_common.config_redaction.redact_config` (credential-named keys and the text after credential keywords in command strings); a retry of a masked run reads the configuration back from the config version the run records. Timeout defaults to 30s (10s for `status`); a `Hypervisor` recipe's actions instead run under `RECIPE_TIMEOUT_SECONDS` (default 300s), since a hypervisor create or destroy can take minutes.
- Resource limits: the child gets POSIX `setrlimit` caps for address space (256 MB), CPU time (60s), and open files (256), each configurable (0 disables a limit). A process cap exists too but is off by default, because the kernel counts it per user across the whole host; the bound in force is the execution container's `pids_limit` (`EXECUTION_PIDS_LIMIT`, 1024). A driver killed by a limit is recorded as failed with the signal.
- Dependencies: a package `requirements.txt` is installed at runtime only when `ALLOW_DRIVER_PIP_INSTALL` is set; otherwise drivers vendor deps into `_deps/`. Off by default because a runtime `pip install` pulls network code as the service user.
- Driver cache: local disk at `/data/driver-cache/`, one `DriverCache` row per driver recording the package SHA256 and its extracted directory, `<driver id>-<random hex>` (a directory per load, issue #1097; the row is written insert-or-nothing, so two concurrent first loads both succeed and the loser adopts the winner's directory). A changed SHA256 removes the old directory and re-extracts.

Security note: this is process separation with resource caps, not a security sandbox. There is no namespace, seccomp, filesystem, or network isolation, and the child runs as the execution service's own user, so a driver can reach the network and read files that user can read. Driver upload is admin-only for this reason; driver packages are trusted code. The resource limits are POSIX-only.

See [DRIVERS.md](DRIVERS.md) for the developer-facing contract and packaging guide.

## Dynamic resources: hypervisor-backed templates (ADR 0004, issue #32)

A `dynamic` template type materializes an instance per reservation from a registered
hypervisor, instead of referencing a pre-existing device row.

**Hypervisor registry (inventory).** Admins register hypervisors at `POST /hypervisors`
(name, endpoint, a free-string `hypervisor_type` such as `proxmox`/`vsphere`/`libvirt`,
a `secret_id` referencing the secrets service, validated at registration and again only
when a later `PUT` actually changes `secret_id`, `endpoint`, or `hypervisor_type`, an
`enabled` flag, and
a nullable `device_group_id`, `ON DELETE SET NULL`, naming who may see and book the
hypervisor's templates; see Device visibility above); `GET
/hypervisors/{id}/internal` (`X-Internal-Token`) is the execution-side read. Deleting a
hypervisor is blocked (409) while any template still references it, or while execution's
ledger holds a live instance on it. The same ledger check guards a change of a dynamic
template's driver or hypervisor and the template's delete: inventory asks execution's
`GET /internal/dynamic-instances/live-count` and answers 503, changing nothing, when
execution cannot say (issues #2004 and #2005). A dynamic template
(`template_type="dynamic"`) requires both `driver_id` (a `Hypervisor`-connection-type
recipe package) and `hypervisor_id`; its field sections describe instance parameters
(image, cpu, memory) exactly like a device template's fields. `POST /devices` continues
to reject any non-`"device"` template; dynamic instances enter inventory only through
the internal path below.

**Booking.** `ReservationCreate.dynamic_requests` lists the dynamic templates to
materialize (one entry per instance requested, no dedup, capped at 50 per reservation).
Reservations reads each template with the caller's JWT, so a template hidden from the
caller is refused as not found, and then reads each distinct hypervisor once through
inventory's internal route: a disabled hypervisor is a 422 naming it and its templates, a
hypervisor that no longer exists is a 422, and a read that cannot be answered fails closed
with 503 (issue #1033).
A reservation carrying any dynamic request always books through `PENDING_PROVISION` and
never straight to `ACTIVE` (see Reservation state machine above), whether created
immediately or claimed by the expiration task's scheduled path; once any exclusive
physical devices have flipped to `RESERVED`, reservations stages a
`herd.reservations.provision_requested` outbox event.

**Provisioning (execution).** The execution consumer's `reservation.provision_requested`
handler, a branch entirely separate from the L1/L2/L3 flows, processes each requested
instance: fetch the template, its hypervisor, and the hypervisor's secret value; load
the recipe package; run `login`, `create_instance`, `logout` in the sandbox under
`RECIPE_TIMEOUT_SECONDS`. On a successful `create_instance`, `POST /devices/internal`
materializes the instance as a real inventory device (status `RESERVED`, joined to the
"No Pool" device group like every device, `field_data` merged from the request
parameters and the recipe's result), and the outcome is recorded in execution's
`dynamic_instances` ledger (id, reservation_id, template_id, hypervisor_id, device_id,
instance_ref, status `CREATING`/`ACTIVE`/`DESTROYED`, error, timestamps): the direct peer
of the L2 `VlanAssignment` and L3 `RouteAssignment` applied-state ledgers. A recipe must
derive its hypervisor-side resource name deterministically from the request's
`HERD_request_id` context key, so a NATS redelivery of the same create converges on the
same instance rather than leaking a duplicate (see [DRIVERS.md](DRIVERS.md) for the full
context contract). Once every requested instance for the reservation reaches `ACTIVE`,
execution posts the result to reservations; the ledger row insert happens before any
hypervisor action runs, so a NAK mid-create leaves a row an idempotent retry can resume
against. After that `CREATING` row is committed and before any recipe call, each request
re-reads the reservation's status (issue #1028: a teardown on another replica lists only
the rows that exist when it runs, so a terminal status seen here creates nothing and logs
`dynamic_instance_create_skipped_reservation_ended`) and refuses a disabled hypervisor
(`dynamic_instance_hypervisor_disabled`, issue #1033); both leave the row `CREATING` and
abandon the event. The create also reads its template and hypervisor again after that
commit, under a shared lock in inventory (`GET /templates/{id}/recipe-hold/{hypervisor_id}/internal`),
so an admin change of either is seen before any recipe call. A recipe `login` is judged by its result through
`recipe_session_succeeded` in `recipe_result.py` (a present, falsy `success` fails; a
missing key stays success, the physical drivers' rule), so a login reporting failure is a
failed create and no `create_instance` runs (issue #1027).

**Activation callback and timeout backstop (reservations).** This closes a gap the
design explicitly called out: before this feature, execution had no way to report a
provisioning outcome back to reservations. `POST
/internal/{reservation_id}/provision-result` fills it; see Reservation state machine
above for the transition semantics. Execution handles one event at a time, so a request can
wait long behind others: its consumer stages a sign of work in the outbox for each instance
it makes and every 15 seconds of work (`services/execution/app/services/work_signs.py`), and
the backstop measures the silence between them, not the time since the booking (issue #2584).

**Teardown.** `reservation.completed`, `.cancelled`, and `.failed` drive execution to
tear down every `CREATING`/`ACTIVE` ledger row for that reservation (`reservation.updated`
tears down only the rows behind removed devices): `login`, `destroy_instance`, `logout`,
then delete the materialized device (`DELETE /devices/{id}/internal`, where a 404 counts
as already gone), then mark the row `DESTROYED`. Mirroring the L3 applied-state
discipline (issue #244): a driver-result failure from `destroy_instance` leaves the row
`ACTIVE` as an accurate "instance may still exist" record rather than raising, while a
transient upstream error NAKs the message for redelivery (a driver package download that
fails is transient too and NAKs with the row unchanged; only a broken package,
`DriverPackageError`, ends a teardown without a destroy, issue #1029). A recipe `login`
that reports failure runs no `destroy_instance` and leaves the row live, and a device
delete refused after a successful destroy logs `dynamic_instance_device_delete_failed` and
leaves the row live so a re-published terminal event can retry (issue #1027);
`destroy_instance` must
therefore be idempotent, since a redelivered teardown (or one that finds the instance
already gone) must still return success. A row with no `instance_ref` is NOT proof that
nothing exists hypervisor-side (a create can fail, time out, or lose its process after
touching the hypervisor), so it gets the keyed destroy, `destroy_instance(instance_ref=None)`
with `HERD_request_id` in the context, and is marked `DESTROYED` only when that succeeds;
a failed keyed destroy leaves the row `CREATING` and logs
`dynamic_instance_keyed_destroy_failed` (issue #937). The `DESTROYED` write is a
compare-and-swap on the `instance_ref` and `device_id` teardown read, so a create that
lands on another replica mid-teardown is re-read and torn down rather than overwritten. A
`create_instance` that reports success without an `instance_ref` is a recipe defect and
dead-letters on its first delivery.

See [docs/design/0004-dynamic-resources.md](design/0004-dynamic-resources.md) for the
accepted design and [DRIVERS.md](DRIVERS.md) for the Hypervisor driver contract.

## AI orchestrator

Calls a configurable LLM provider via tool-use with a strict JSON schema. The provider is selected by `AI_PROVIDER`: `anthropic` (AsyncAnthropic SDK) or `openai_compat` (AsyncOpenAI SDK against any compatible chat-completions endpoint, including vLLM, Ollama, LM Studio, OpenAI, and Azure OpenAI). The orchestrator code sits above an `LLMProvider` Protocol with neutral `Message`, `ContentBlock`, `ToolSchema`, and `ProviderResponse` types; SDK-specific translation is isolated to one file per provider under `services/ai-orchestrator/app/services/providers/`. Four main user-facing surfaces (the fourth has no page yet), and two smaller ones after them:

**Topology generation** (`/api/ai/generate` to `/api/ai/commit`):

1. `/api/ai/generate` (multipart POST with `prompt` + optional `files[]`) proposes roles over template names, validates the proposal against inventory, then resolves each role to a concrete device the cabling graph can actually connect (`app/services/resolver.py`, a deterministic backtracking search checked through cabling's `POST /pathfind/batch`), returning a validated proposal with resolved device UUIDs. A resolved set that mixes `PHYSICAL` and `CLOUD` devices is a repairable mistake, and after the last repair a 422 `topology_mixed_types` (issue #1038). The inventory reads run only after the provider and quota gates, and an inventory failure answers 503 rather than 500 (issue #1035).
2. User reviews as ghost nodes, accepts or rejects.
3. `/api/ai/commit` creates the topology, saves canvas, re-validates the saved canvas is wireable against cabling before creating the reservation, then creates the reservation and optionally calls `/execute` per device with allowlisted configs.

Per-device `config` is validated against a registry (`Management`, `Layer 2 Switch`, and `Layer 3 Switch` connection types today, each with its own key set; Layer 1 switches have no schema, so `config` on those devices is rejected) before any upstream write. The LLM's tool schema is locked down to the union of allowed keys across those schemas so the model can't emit others at generation time. The tool is built per request: `template_name` carries a JSON Schema enum of the caller's visible templates, so an enum-honoring provider cannot name a template outside the live inventory. The orchestrator still validates the proposal and, on a repairable failure (unknown template, over-count, duplicate role, dangling edge role, a self-loop edge, a duplicate device-to-device edge, or a proposal the cabling graph cannot wire), re-prompts the model with corrective feedback, up to `AI_GENERATE_MAX_REPAIRS` times (default 2), before failing: a schema or inventory-validation failure returns 502, an unwireable proposal returns a structured 422 `topology_unconnectable`, and a cabling outage during the feasibility check returns 503. The commit-time wireability check can likewise fail with a structured 422 `topology_unwireable` or a 503. See [AI_GENERATE.md](AI_GENERATE.md) for the full flow.

**Reservation assistant** (`/api/ai/reservations/{id}/assistant`):

A multi-turn chat. The orchestrator renders a thin seed (reservation metadata, its topology's name included, + flat device list) once per conversation and persists it as the position-0 user message; subsequent turns append messages and the route enforces (user_id, reservation_id) ownership on every request. The model then calls into a `ToolDispatcher` exposing seven curated read-only reservation tools (`get_device`, `get_device_ports`, `get_device_current_config`, `get_device_config_schema`, `list_device_config_history`, `find_path`, `list_executions_for_reservation`), plus two read-only documentation tools, `search_docs` and `read_doc` (ADR 0015, issue #31), advertised only when at least one documentation source is enabled (the built-in `herd-manual` source is on by default); when `AI_WRITE_TOOLS_ENABLED=true`, the dispatcher additionally exposes `propose_config_change` and `schedule_config_apply` (dry-run by default, user confirms via the UI before any real apply). Each tool resolves to an existing HERD endpoint via the caller's forwarded JWT, so existing RBAC applies. Every device argument (the `DEVICE_ID_ARGUMENTS` table) must name one of the reservation's own devices: the dispatcher reads the device list from reservations once per turn and refuses anything else before any upstream call, failing closed when the list cannot be read (issue #1054). The dispatcher captures the reservation id at construction time and injects it server-side into the executions tool, so the model cannot peek across reservations. Password-typed `field_data` keys are stripped via a per-template cache before any device or port payload reaches the model. Per-turn loop bounds: 8 iterations, 90s overall, 20s per model call, 8000-char cap per tool result. Per-conversation bounds: 40 messages and 60k input-token budget (chars/4 estimate); when either is exceeded the repository evicts the oldest user+assistant pair with the seed pinned. Conversations idle past `ASSISTANT_CONVERSATION_TTL_HOURS` (default 24) are removed by an hourly background sweeper, except that while purpose classification and its transcript signal are both enabled, a conversation whose reservation is not terminal, or is terminal with classification still pending, is kept for the end-of-reservation classifier (issue #1039; the check reads reservations' internal status and fails closed by keeping the conversation). A streaming twin, `POST /api/ai/reservations/{id}/assistant/stream`, runs the same loop and persistence but returns a `text/event-stream` of `status`/`token`/`done` events so the answer renders as it is produced; see [AI_ASSISTANT.md](AI_ASSISTANT.md).

**Recipe authoring** (`/api/ai/recipes/draft`, then admin review, then the existing `POST /api/inventory/drivers` upload):

Admin-only and dark by default behind `AI_RECIPE_AUTHORING_ENABLED` (403 at the route boundary when off). The orchestrator forces a single structured `draft_recipe` tool call, injects the owned metadata fields (`connection_type`, `supports_dry_run`, provenance) the model is never trusted with, and validates the assembled package through the execution service's internal `POST /internal/validate-package` (X-Internal-Token; the orchestrator's other internal-token calls are the purpose classification signal reads and the transcript-retention lookup, issue #1039), feeding a red report back to the model for up to `AI_RECIPE_MAX_ATTEMPTS` total attempts. Drafts persist in a `recipe_drafts` table; the drivers-page panel reviews the code, report, and dry-run transcripts, and approval submits the archive through inventory's existing admin upload endpoint under the admin's own JWT. The orchestrator cannot upload a driver. See [AI_RECIPES.md](AI_RECIPES.md) and ADR 0005.

**Device plans** (`/api/ai/admin/plans`): admin-only and off by default behind `AI_ADMIN_ASSISTANT_ENABLED`; its page is Administration, Create with AI (`/admin/create-with-ai`), which drafts from a description or from a table. One structured `draft_devices` call turns an administrator's description into up to 50 rows, or one `map_columns` call says which column of a pasted table or CSV file is which field and HERD copies up to 500 rows itself; inventory's own dry run rehearses them, and the plan is stored with a fingerprint. Confirming that plan marks it, then sends one create-only device import with the administrator's own token and the passwords typed for it; the result of each row is stored beside it. One `propose_template` call proposes the structure of a new device template, which is answered and neither stored nor sent anywhere. The whole template, as the administrator gives it with an answer for each field whether it holds a secret, is a plan of its own: inventory rehearses it, the confirm sends one create-only template import, and HERD reads the template back and compares it. Devices from a description or a table can be planned on such a template before it exists: inventory rehearses both together, and one confirm creates the template and then, when it reads back as it was reviewed, the devices. No page asks for any of this yet ([ADR 0020](design/0020-an-assistant-for-administrators.md), sections 8.15, 8.17, 8.18, 8.20, and 8.21 of the [AI features specification](specs/ai-features.md)).

**Purpose classification** (`/api/ai/classify-purpose/preview` for the booking form, `POST /internal/classify-purpose` for reservations): off by default behind `AI_PURPOSE_CLASSIFICATION_ENABLED`. After a reservation ends, a background loop in reservations asks the orchestrator to suggest a lab purpose category from the reservation's signals; the suggestion waits on the admin Purpose Review page and never sets the category by itself. See [AI_PURPOSE_CLASSIFICATION.md](AI_PURPOSE_CLASSIFICATION.md) and [ADR 0013](design/0013-lab-purpose-classification.md).

**Template identity** (`/api/ai/templates/suggest-identity`): admin-only; one model call that suggests a template's vendor, model, and part number for the template editor.

Persistence lives in the `ai_orchestrator` Postgres schema: `assistant_conversations` and `assistant_messages` tables, an `ai_usage` table (per-user daily AI token accounting for the optional `AI_DAILY_TOKEN_QUOTA`, booking the provider-reported tokens of failed calls too, issue #1034), the `recipe_drafts` table, and the `device_plans` table, managed by Alembic at `services/ai-orchestrator/migrations/`. The assistant was the first DB-backed feature in the orchestrator; before it the service ran fully stateless.

Feature-gated on `ai_is_configured()`: `/api/ai/generate`, `/api/ai/templates/suggest-identity`, `/api/ai/reservations/{id}/assistant`, `/api/ai/reservations/{id}/assistant/stream`, the two recipe drafting routes, the device plan draft and refine routes, the draft from a table that brings no mapping, the template proposal route, and the two classification routes all return 503 when the active provider is unconfigured; `/api/ai/commit`, which calls no model, does not. Anthropic is configured when either `AI_API_KEY` or `AI_BASE_URL` is set, so it works against the hosted API with a key or a local Anthropic-compatible endpoint (e.g. a vLLM serving `/v1/messages`) with no key; openai_compat needs `AI_BASE_URL`. The unauthenticated `GET /api/ai/status` endpoint returns `{enabled, provider, model, recipe_authoring, admin_assistant, degraded, reason, purpose_classification, generation_window}` (the last the bounds a booking window is judged by) so the frontend can hide the **Use AI** button, the **AI Assistant** tab, the **Draft with AI** panel, and the **Create with AI** menu entry when the corresponding features are off. For an on-prem endpoint behind a self-signed certificate, set `AI_CA_CERT` to the in-container path of a mounted CA bundle so verification stays on and fails closed; the orchestrator builds an `ssl.SSLContext` from the bundle and hands it to the SDK. `AI_TLS_VERIFY=false` is also supported but disables verification process-wide and should be avoided when a CA bundle is available.

See [AI_GENERATE.md](AI_GENERATE.md) and [AI_ASSISTANT.md](AI_ASSISTANT.md) for the user-facing flows.

## Per-user preferences and notifications

The **user-profile** service stores a single `user_preferences` row per caller (PK = JWT `sub`) with three JSONB fields: `saved_filters`, `page_sizes`, and a forward-compatible `extras` blob. Endpoints: `GET` (auto-creates), `PUT` (replace), `PATCH` (shallow merge; named fields of a page's filters and named notification switches change alone), `DELETE` (reset). A service-to-service `GET /preferences/internal?user_id=...` endpoint, guarded by `INTERNAL_API_TOKEN`, lets peers (currently only notifications) read a user's prefs without a caller JWT.

The **notifications** service consumes two NATS streams with distinct durable consumers: `herd.reservations.*` (`notifications-consumer`) for reservation lifecycle events, and `herd.health.*` (`notifications-health-consumer`) for device health transitions. Both streams write per-user rows into the same `notifications.notifications` table; the consumer pair is split so a stuck health-event subscription cannot stall reservation events and vice versa. Delivery is gated by the user's `extras.notifications` preferences: a pluggable `Dispatcher` protocol wraps each channel, and four peer dispatchers ship today, `InAppDispatcher` (the `notifications` table) plus `EmailDispatcher` (SMTP), `ChatDispatcher` (Slack-style incoming webhook), and `WebhookDispatcher` (HMAC-signed POST). Outbound channels (email, chat, webhook) default off per user; the in-app channel is on by default. Outbound sends are deduped on the stable event key (the producer-stamped payload `event_id`, issue #21, falling back to the source NATS stream and sequence for pre-outbox events) via an `outbound_deliveries` ledger so a redelivery or relay republish never resends, and a failure on one channel is isolated so it does not block the others or in-app. Email and chat resolve the recipient's address or username from auth's `/internal/users/{id}/contact` endpoint. The `PreferencesClient` caches reads in-process for 30s by default (`PREFERENCES_CACHE_TTL_SECONDS`) and fails open on user-profile outages so notifications still fire; a failed read, here and in the admin-list and contact lookups, is used for that event only and never cached (issue #1075). For `device.health_transition` events the recipient resolver fans out to a deduped union of all admins (fetched from auth's `/internal/admins`, cached for `HEALTH_NOTIFY_ADMIN_CACHE_TTL_SECONDS`) and any users with an active reservation on the device (fetched per event from reservations' `/internal/active-users`, uncached). A `reservation.expiring_soon` reminder is published by the reservations expiration task within a configurable lead window of a reservation's `end_time` (`EXPIRY_REMINDER_LEAD_SECONDS`), deduped per reservation, and consumed through the existing reservations consumer. A `reservation.wiring_refused` event is staged by reservations when cabling refuses an ACTIVE reservation's fork for a new reason, and tells the owner once that its wiring was not set up; `reservation.wiring_unblocked` tells the owner once when a later create succeeds, under the same preference. Integration's webhooks cannot subscribe to either. REST API at `/api/notifications/notifications` exposes list/unread-count/mark-read/read-all/delete and a GET/PUT `/preferences` proxy that forwards the caller's JWT to user-profile, which merges the switches a `PUT` names into the row it has locked. Frontend surfaces a bell icon with unread badge in the header (30s polling) and a Notifications section on the new `/settings` page.

## Frontend

- **State**: Zustand stores (`authStore`, `topologyStore`, `configStore`, `preferencesStore`). TanStack Query for server state.
- **Forms**: mostly uncontrolled inputs with submit handlers; React Hook Form is not used.
- **Modals**: native `<dialog>` with two primitives (`Modal`, `ConfirmDialog`). Both keep the dialog in step with their `open` prop through one hook, `useModalDialog`, which turns every way of closing (Escape, the platform's close request, a native close) into one close request to the owner.
- **Canvas**: React Flow (`@xyflow/react`) with custom nodes (`DeviceNode`, `NetworkElementNode`, `DynamicPlaceholderNode`) and lines (`LayerEdge`, and `BundledEdge` for several lines between one pair of devices).
- **Query keys**: factory pattern in `src/api/*.ts` (e.g. `deviceKeys.lists()` / `.detail(id)`). Mutations use `setQueryData` on detail caches and invalidate list subtrees.

## Testing strategy

- Unit tests: per-service pytest suites against SQLite in-memory, with live Postgres suites (`*_live_pg.py`) for races and behavior SQLite cannot show. Target 85%+ coverage.
- Integration tests: cross-service via httpx against a running stack. Self-seeding fixtures.
- Contract and load tests: OpenAPI snapshots of every service, and locust runs, against a running stack.
- Frontend tests: vitest + testing-library + MSW.
- E2E: Docker Selenium + Chrome for the existing suite, plus Playwright's Python sync API for new tests (issue #388), against the full running stack.
- Manual: docs/MANUAL_TESTING.md covers cases deliberately excluded from automation (real hardware, nondeterministic model output, wall-clock timing, browser matrix), with the exclusion reason per case.
- CI: seven-job GitHub Action, runs on push/PR to main: backend, frontend, and integration, the three required checks; backend-guards, backend-execution, and backend-rest, the three shards that run the backend suites and that backend waits for; and an advisory nos-dialect job.

## Deployment

Docker Compose for local dev and small prod deployments. Traefik is the only TLS-terminating component; backend services speak plain HTTP on the Docker network. PostgreSQL and NATS are single-node in the default compose; cluster them manually for HA. NATS carries no broker authentication, so its host port bindings (4222, 8222) and Postgres's (`POSTGRES_PORT`, default 5433) are loopback-only in `docker-compose.yml`, matching the Traefik dashboard's loopback bind (issue #708); reach either from a remote host through an SSH port-forward or `docker compose exec`, never by widening the compose binding.

Browser security headers are the gateway's job too (issue #1332): a Traefik headers middleware attached to the HTTPS entry point sends `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: same-origin` on every router, and the frontend router alone adds an enforcing `Content-Security-Policy` (`script-src 'self'`, `frame-ancestors 'none'`). The API routers carry no policy because each service's Swagger page loads its script from a CDN; there is no HSTS while the certificate is self-signed. Both middlewares are in `infra/traefik/dynamic.yml`; the policy's sources and their reasons are in [OPERATIONS.md](OPERATIONS.md#browser-security-headers).

Container health: `docker compose ps` shows per-service `(healthy)` state. Each backend has `GET /health`, a fixed 200 that answers once the service has finished starting. It is a liveness answer: it reads nothing, so a database that goes away later does not turn it red.

## Known patterns and gotchas

- **Schema-per-service, no cross-schema foreign keys**: every service owns its schema; references to other services' resources are by UUID only and validated at service boundaries.
- **Generic SQLAlchemy types** (`Uuid`, `JSON`) are used in models so unit tests can run against SQLite; migrations add Postgres-specific variants (`JSONB`, GIN indexes) on top for prod.
- **Dialect branching** for advisory locks, JSONB containment, and enum-value migrations: `db.bind.dialect.name` gates Postgres-only code so SQLite test paths work.
- **Device delete guard (issues #391, #900, #940)**: inventory's admin `DELETE /devices/{id}` is refused while any live reservation's wiring depends on the device, as a booked member (reservations' `/internal/by-device/{id}`) or only as a transit hop on a saved fork (cabling's `GET /internal/forks/by-device/{id}`, non-archived forks only). One helper, `assert_device_deletable` in `services/inventory/app/services/device_delete_guard.py`, asks both and answers `409 {"error": "device_in_use", "reservation_ids": [union], "transit_reservation_ids": [transit-only], "transit_reservations": [their id, purpose, and owner_name]}` (issue #2153; the names come from reservations' `POST /internal/names`, and a failed read leaves the ids); either upstream unreachable or erroring fails closed with 503. Known limit: a fork is archived when its reservation goes terminal, while execution's hardware teardown runs asynchronously afterwards, so a delete in the short window after a cancel can still precede the release. Issue #940 closes the plain-cable half: the same cabling response also carries `connection_count` (true total of `Connection` rows naming the device on either end, a loopback counting once) and `connection_ids` (sorted sample, capped at 10), so the guard still makes one cabling call. After the `device_in_use` decision (which wins when both apply), a cabled device is refused with `409 {"error": "device_cabled", "connection_count": N, "connection_ids": [...]}`; the admin removes the cables first, there is no cascade and no force flag. A cabling build that lacks the new keys reads as the same fail-closed 503, never as "not cabled". The route path still says `forks` for historical reasons.
- **Port delete and rename guard (issue #1023)**: cabling stores a connection's ports by name, so inventory's `delete_port`, and `update_port` when the name changes, call `assert_port_uncabled` in `services/inventory/app/services/port_cabling_guard.py`, which asks cabling's internal `GET /connections/internal/by-port?device_id&port_name` about the current name and refuses with `409 {"error": "port_cabled", "connection_count", "connection_ids"}`. An unreachable cabling service, a non-200, or a body missing either key is a fail-closed 503 `Could not verify port is not cabled`. There is no cascade and no force flag, and live forks' `fork_connections` rows are not counted.
- **Shared links and protected ports (ADR 0019 phase 1)**: cabling owns which connections are `shared`, and two service-to-service calls carry it. Execution reads the ends of shared connections from cabling's `GET /internal/protected-ports` before a wiring pass or a manual port action and fails closed: with no usable answer (a 404 included) a wiring pass is deferred with nothing driven, and a manual port action answers 503; the terminal teardown never reads it. Cabling calls execution's `POST /internal/wiring/unreleased-ports` before it makes a chain of connections shared, and refuses with 503 when execution does not answer. Cabling is therefore a client of execution (`EXECUTION_SERVICE_URL`) as well as its server; deploy cabling's route before or with the execution that reads it.
- **Internal secret rotation** (`INTERNAL_API_TOKEN`): changing requires restarting every service; mid-flight service-to-service calls will 403 until all sides have the new value.

## Trade-offs accepted

HERD is built as 12 independent services rather than a modular monolith. This section documents the trade-offs accepted by that choice so future contributors and adopters understand the design rationale; engineering choices are stronger when the costs are explicit.

### Why microservices

- **Distinct scaling and security boundaries.** The `ai-orchestrator` is LLM-I/O-bound with cost considerations distinct from the rest of the system. The `execution` service runs admin-uploaded driver code that handles device credentials and is the most defensible candidate to keep on its own deployment boundary, so that if real OS-level isolation (namespaces, seccomp, a dedicated low-privilege user) is added later, it lands in one place. Splitting these out by default avoids needing to refactor under pressure later.
- **Independent deployment.** A future operator can deploy `notifications` or `user-profile` separately, scale them, restart them, or run them in different environments without touching the auth or inventory critical path.
- **Schema isolation as a coupling guard.** Each service owns its Postgres schema. There are no cross-schema foreign keys, only UUID references validated at service boundaries. This prevents a feature in service A from accidentally taking a hard dependency on the internal table layout of service B.
- **Demonstrating distributed-system patterns end-to-end.** JWT forwarding for inter-service RBAC, NATS JetStream for async events, durable consumers with service-scoped DLQ subjects, and per-service Alembic migration chains are all in active use.

### What that costs

- **Cross-service queries are HTTP, not SQL.** The reservations service's reporting `by_group` rollup batches its auth lookup into one `POST /groups/users/groups` call carrying every distinct user id (`reporting_service.fetch_user_groups_map`, issues #140/#131) rather than issuing it per-user, but a modular monolith would JOIN a single `auth.users` table in-process with no network hop at all. The cross-service cost here is one auth round trip per report plus building the per-user group index in memory from that response, versus a query planner doing the join.
- **Eleven Alembic migration trees, twelve service Dockerfiles, eleven service configurations.** The eleven DB-backed services each own a migration tree and an `app/config.py`; `config` ships a Dockerfile but has no database or Alembic tree, and `common` is a shared library with neither a Dockerfile nor a config. The restarter's Dockerfile under `infra/restarter/` is a thirteenth image with no settings. Cross-cutting changes (a new common field, a logging format change, a dependency bump) touch multiple services. Integration tests are the only end-to-end validation path for cross-service flows.
- **Operational surface.** A first-time deployer brings up a Postgres with 11 schemas, NATS with the `HERD_RESERVATIONS`, `HERD_HEALTH`, `HERD_EXECUTION`, `HERD_INVENTORY`, and `HERD_DLQ` streams plus one DLQ subject per durable consumer, and 12 service containers plus the restarter behind Traefik. The `config` service mitigates this by handling first-start setup through the UI, but the surface itself is real.
- **For a single-deployer adoption, a modular monolith would have lower operational overhead.** That is a fair criticism and acknowledged here.

### When the microservice trade-off pays off

- The AI orchestrator and execution service win regardless. Their boundaries are not architecture-relative.
- Multi-team adoption (lab ops, automation, AI/ML) where separate teams own and scale separate services.
- Long-term feature growth where schema isolation prevents cross-feature coupling at the data layer from becoming load-bearing.

### What we would split out first if reconsolidating

If a single-deployer adoption ever made consolidation worthwhile, the two services to keep separate are:

1. `ai-orchestrator`: distinct dependency surface (Anthropic and OpenAI SDKs, pdfplumber, jsonschema), distinct rate-limit and cost profile, often the candidate for feature-gating in adopter environments. The provider abstraction lets the same service target either Anthropic SaaS or self-hosted inference without code changes.
2. `execution`: driver-code execution handles device credentials and is the natural home for stronger isolation if it is added, so it belongs on its own deployment boundary.

The other ten services are candidates to merge into a single FastAPI app with module boundaries preserved (separate routers, separate Pydantic models, separate test suites, single shared database with table prefixes). That refactor would not change the user-facing functionality; it is a deployment-shape change only, and it is not on the active roadmap. Of those ten, `acl` and `user-profile` stay separate services by decision (issue #1353, 2026-11-28: folding them into `auth` was considered and dropped).

## Deeper references

- [OPERATIONS.md](OPERATIONS.md) for running the stack, env vars, and ops-level concerns.
- [ROLES.md](ROLES.md) for the endpoint-level permission matrix.
- [AI_GENERATE.md](AI_GENERATE.md) and [AI_ASSISTANT.md](AI_ASSISTANT.md) for the two AI surfaces.
- [DRIVERS.md](DRIVERS.md) for the driver execution model.
- [TOPOLOGY_EDITOR.md](TOPOLOGY_EDITOR.md) for the canvas and connectivity validation.
- [BULK_IMPORT_EXPORT.md](BULK_IMPORT_EXPORT.md) for the CSV/JSON file schemas and cross-instance reference resolution.
- [specs/README.md](specs/README.md) for the as-built specification of each area, rule by rule.
- [design/0004-dynamic-resources.md](design/0004-dynamic-resources.md) for the hypervisor-backed dynamic-resources design (issue #32).
