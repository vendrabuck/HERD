# Operations and observability specification

| | |
|---|---|
| Area prefix | `OPS` (used in rule identifiers, for example `OPS-OUTBOX-1`) |
| Last full review | 2026-10-08 |
| Owning services | common (`services/common/herd_common/`: logging, settings sources, schema lifecycle, outbox, JetStream helpers, version, the request-validation handler), config (`services/config/`) and its restarter (`infra/restarter/`), secrets (`services/secrets/`), user-profile (`services/user-profile/`), execution (the device health scheduler and its read routes), reservations (the utilization report routes); the About, Config, and Reporting pages in `frontend/` |
| Other services involved | every backend service (each serves `/health` and `/version`, logs through the shared formatter, and resolves settings through the shared sources), inventory (the poll registry route, the secret reference lookup), auth (user groups for the report), cabling (transit devices for the report), acl (secret grants), notifications and integration (consumers of health events), NATS JetStream, Postgres, Docker (reached only by the restarter, for the config service's restart) |
| Design records | [ADR 0003](../design/0003-encrypted-credential-store.md), [ADR 0013](../design/0013-lab-purpose-classification.md), [ADR 0017](../design/0017-config-restart-without-the-docker-socket.md) |
| Related guides | [OPERATIONS.md](../OPERATIONS.md), [TROUBLESHOOTING.md](../TROUBLESHOOTING.md), [ENV_VARS.md](../ENV_VARS.md), [LOAD_TESTING.md](../LOAD_TESTING.md), [ADMIN_HANDBOOK.md](../ADMIN_HANDBOOK.md), [ARCHITECTURE.md](../ARCHITECTURE.md), [ROLES.md](../ROLES.md), [FRESH_SETUP.md](../../FRESH_SETUP.md) |

Paths in the route tables are each service's own paths. Through the gateway they are
prefixed with `/api/<service>`, except ai-orchestrator (`/api/ai`) and integration
(`/api/v1`).

This document specifies the machinery every area shares and the operator-facing
surfaces. What a consumer does with an event lives in the consumer's area: the
execution consumer (heartbeat use, NAK schedule use, dead-letter subjects, the
corroboration gate) is `provisioning-and-wiring.md` (WIRE-CONSUME-1 to WIRE-CONSUME-15,
WIRE-GATE-1 to WIRE-GATE-5); the reservations producer and what it stages is
`reservations.md` (RES-EVENT-1 to RES-EVENT-4); notifications and webhook delivery are
`integration.md`. Inventory's poll interval, its floor, and the registry route it serves
to the scheduler are `inventory.md` (INV-POLL-1 to INV-POLL-4, INV-INT-1). Each
consumer's dead-letter queue and the `HERD_DLQ` stream are WIRE-CONSUME-13. The AI
provider status route is `ai-features.md`. The driver sandbox, driver runs, and the
`/runs` routes are `device-configuration.md`.

## 1. Purpose

An operator running HERD needs to know which build each service is on, whether each
one is alive, what it logged, and whether its events reached the bus; they need to set
configuration once and have every service pick it up; they need upgrades that do not
corrupt a schema; and they need a credential store, device health polling, and usage
reports. This area provides that shared machinery: liveness and version routes, JSON
logs with key-name redaction, the settings precedence and the first-run config service,
the schema bootstrap and drift warnings, the transactional outbox and the JetStream
helpers, the health scheduler, the encrypted secret store, per-user preferences, and the
utilization report. It does not alert by itself (notifications does, `integration.md`),
ship metrics, or run a monitoring stack.

## 2. Actors and permissions

The endpoint matrix is in [ROLES.md](../ROLES.md). How a token is verified is
`identity-and-access.md`; every route here reads the role from the JWT claim. Rules
beyond role (secret grants, own-row preferences) are numbered in section 8.

| Actor | May | May not |
|---|---|---|
| Unauthenticated caller | Read `/health` and `/version` on every service; read the config service's status and field schema; log in to the config service with its password | Anything else |
| Config operator (config-page password, not a HERD account) | Read the merged settings (secret values masked), change the config password, save settings and restart this compose project's services that read `config.json` once the password is rotated (OPS-CONFIG-9) | Save or restart before rotating a generated password; restart services of another compose project or outside the restart set, or pass anything to the restart (OPS-CONFIG-13, OPS-CONFIG-14) |
| User | Read the health snapshot of a device they can see (OPS-HEALTH-1); read, replace, merge, and reset their own preferences; list and read the secrets they hold a `view` or `manage` grant on, and reveal those they hold `manage` on | List all health snapshots; read reports; create, edit, delete, or rotate secrets; read another user's preferences |
| Admin | Everything a user may; list health snapshots; read the utilization report and its CSV; create, list, read, reveal, edit, and delete every secret no service manages, and list and read the ones a service manages; rotate the data-encryption key; open the About page | Delete a secret a hypervisor references (OPS-SECRET-13); reveal, edit, or delete a secret a service manages (OPS-SECRET-21) |
| Superadmin | Same as admin | Same as admin |
| Another service (internal token) | Read a secret's plaintext by id or name; create a secret it manages and delete one it manages (OPS-SECRET-22, OPS-SECRET-23); read a user's preferences; run an on-demand device check (section 7) | Anything through the user-facing routes |

## 3. Concepts and data

| Concept | Meaning | Owner | Stored in |
|---|---|---|---|
| Build identifier | `HERD_BUILD` (`git describe --tags --always --dirty`, else `dev`) and `HERD_BUILD_DATE` (HEAD commit date, UTC), stamped into every image at build time | the Makefile, each image | image environment |
| Service version | The installed distribution version from the service's `pyproject.toml` (`frontend/package.json` for the frontend) | each service | package metadata |
| Log line | One JSON object per record: `timestamp`, `level`, `service`, `logger`, `message`, optional `exception`, plus every extra | `herd_common.logging` | stdout |
| Config file | `config.json` written by the config service and read by every other service as a settings source | config | the `herd-config` volume (`/data/herd-config` in config, `/etc/herd` read-only elsewhere) |
| Bootstrap marker | `config.bootstrapped` beside `config.json`: present means the file is a copy of the environment and ranks below it | config | the `herd-config` volume |
| Config auth file | The bcrypt hash of the config-page password and whether it was rotated | config | `config_auth.json` on the `herd-config` volume |
| Alembic stamp | The `alembic_version` row in a service schema; its presence decides whether boot may create tables | each service with a database | each schema |
| Outbox row | An event staged in the producer's transaction: `id` (also the payload `event_id`), `subject`, `payload`, `created_at`, `published_at`, `attempts` | reservations, execution, inventory | each producer's `outbox` table (`OutboxMixin`) |
| Stream | A JetStream stream: `HERD_RESERVATIONS` (owner reservations), `HERD_HEALTH` (owner execution), `HERD_EXECUTION` (owner execution), `HERD_INVENTORY` (owner inventory), `HERD_DLQ` (owner execution) | NATS | the NATS store (`nats-data` volume under `make prod`) |
| Health status row | One per polled device: `last_status`, `last_polled_at`, `last_run_id`, `consecutive_failures`, `next_poll_at`, `poll_tier`. `device_id` is a bare inventory id | execution | `device_health_status` (`DeviceHealthStatus` in `services/execution/app/models/device_health_status.py`) |
| Poll registry | The device id to resolved interval map read from inventory, cached in the execution process | execution (cache), inventory (source) | process memory |
| Secret | A named credential: metadata plus a JSON object of string values encrypted with AES-GCM under a data-encryption key, the secret id and key version bound as associated data | secrets | `secrets` (`Secret` in `services/secrets/app/models/secret.py`) |
| Key version | A data-encryption key wrapped under the environment key-encryption key (`SECRETS_KEK`); `retired_at` marks a superseded one | secrets | `key_versions` (`KeyVersion`) |
| Preferences | Per-user `saved_filters`, `page_sizes`, and `extras` objects | user-profile | `user_preferences` (`UserPreferences`), keyed by the bare user id |
| Utilization report | Reservation hours over a window, bucketed by user, device, topology type, day, group, purpose, and fleet | reservations (computed, not stored) | none |

## 4. State model

This section covers the two lifecycles this area owns. Reservation statuses are
`reservations.md`'s.

**Statuses.**

Outbox row:

- unpublished: `published_at` is null; the relay will try it.
- published: JetStream acknowledged the publish; `published_at` is set. The row is
  deleted once older than the retention window.

Health status row (`last_status`):

- `UNKNOWN`: seeded, not yet polled.
- `HEALTHY`: the last poll's `login` and `status` succeeded, and `status` did not answer
  that the device is unreachable.
- `DEGRADED`: `login` succeeded and `status` did not, or `status` answered that the
  device is unreachable (OPS-POLL-7).
- `UNREACHABLE`: the device or template could not be read, or `login` failed.
- (no row): the device was never tracked, or it no longer exists and a tick removed its
  row (OPS-POLL-15).

**Transitions.**

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | outbox unpublished | the producer's own transaction (`enqueue_event`) | none; commits with the state change | the event itself | OPS-OUTBOX-1 |
| outbox unpublished | outbox published | `run_outbox_relay` (`_publish_pending`) | row unclaimed (`FOR UPDATE SKIP LOCKED`); JetStream acknowledged | nothing | OPS-OUTBOX-4, OPS-OUTBOX-5 |
| outbox published | (deleted) | `run_outbox_relay` (`prune_published`) | `published_at` older than the retention window | nothing | OPS-OUTBOX-8 |
| (none) | health `UNKNOWN` | scheduler registry refresh (`_seed_missing_status_rows`) or a tier transition (`apply_tier_transition`) | no row for the device | nothing | OPS-POLL-3, OPS-TIER-3 |
| any health status | `HEALTHY`, `DEGRADED`, or `UNREACHABLE` | `fire_poll` | the scheduler won the row's claim | `herd.health.status_changed` when the failure count reaches the threshold, or when a reported failure ends | OPS-POLL-7, OPS-POLL-8, OPS-POLL-11 |
| any health status | (deleted) | `run_tick` (`_remove_rows_of_absent_devices`) | inventory says the device does not exist, and `next_poll_at` is still the value the tick wrote when it took the row | nothing | OPS-POLL-15 |

**Concurrency.** Outbox rows are claimed one at a time with `FOR UPDATE SKIP LOCKED`, so
several relay instances never publish the same row (OPS-OUTBOX-4). A health row is
claimed by a conditional `UPDATE` that pushes `next_poll_at` five minutes ahead only
while it is still due, so concurrent schedulers and replicas poll disjoint rows
(OPS-POLL-5). The removal of a deleted device's row is one statement guarded on that same
`next_poll_at` value, so it never acts on a row another writer rescheduled since
(OPS-POLL-15). A row whose due time a tick gives back is guarded so that a peer's poll
and a peer's claim stand (OPS-POLL-4). The registry refresh makes
far-off rows of devices outside the registry due, pulls closer the rows of listed
devices that are further away than their interval allows, and makes due those of listed
devices never polled, under `FOR UPDATE SKIP LOCKED`, so it never waits for a tier write's
row locks (OPS-POLL-16, OPS-POLL-17). Tier writes are absolute updates
and are idempotent on redelivery (OPS-TIER-4).

**Rules.** The state rules are in sections 8.8 and 8.10.

## 5. API surface

| Method | Path | Who may call | Success | Rules |
|---|---|---|---|---|
| GET | `/health` (every service) | anyone | 200 | OPS-LIVE-1, OPS-LIVE-2 |
| GET | `/version` (every service) | anyone | 200 | OPS-VER-1 to OPS-VER-6 |
| GET | `/docs`, `/redoc`, `/openapi.json` (every service) | anyone | 200 | OPS-DOCS-1 to OPS-DOCS-3 |
| any | a path no route is defined at (every service) | anyone | 404 | OPS-PATH-1 |
| GET | `/device-health/{device_id}` (execution) | any signed-in user (non-admins: devices they can see) | 200 | OPS-HEALTH-1, OPS-HEALTH-2 |
| GET | `/device-health` (execution) | admin | 200 | OPS-HEALTH-3, OPS-HEALTH-4 |
| GET | `/status` (config) | anyone | 200 | OPS-CONFIG-4 |
| POST | `/login` (config) | anyone with the config password, within the attempt limits | 200 | OPS-CONFIG-6, OPS-CONFIG-7, OPS-CONFIG-22 |
| POST | `/change-password` (config) | config session | 200 | OPS-CONFIG-8, OPS-CONFIG-40 |
| GET | `/schema` (config) | anyone | 200 | OPS-CONFIG-10 |
| GET | `/settings` (config) | config session | 200, or 409 | OPS-CONFIG-10, OPS-CONFIG-35, OPS-CONFIG-36, OPS-CONFIG-37, OPS-CONFIG-38 |
| PUT | `/settings` (config) | config session, password rotated | 200 | OPS-CONFIG-9, OPS-CONFIG-11, OPS-CONFIG-12, OPS-CONFIG-23, OPS-CONFIG-31, OPS-CONFIG-35, OPS-CONFIG-36, OPS-CONFIG-37, OPS-CONFIG-38 |
| POST | `/apply` (config) | config session, password rotated | 200 | OPS-CONFIG-9, OPS-CONFIG-13 to OPS-CONFIG-16, OPS-CONFIG-24, OPS-CONFIG-32 |
| GET | `/apply/last` (config) | config session | 200 | OPS-CONFIG-32 |
| POST | `/secrets` (secrets) | admin | 201 | OPS-SECRET-1, OPS-SECRET-2, OPS-SECRET-32 |
| GET | `/secrets` (secrets) | any signed-in user | 200 | OPS-SECRET-5, OPS-SECRET-20, OPS-SECRET-32 |
| GET | `/secrets/{secret_id}` (secrets) | admin, or a `view` or `manage` grant | 200 | OPS-SECRET-6, OPS-SECRET-20, OPS-SECRET-32 |
| GET | `/secrets/{secret_id}/value` (secrets) | admin, or a `manage` grant | 200 | OPS-SECRET-7, OPS-SECRET-8, OPS-SECRET-19, OPS-SECRET-21, OPS-SECRET-32 |
| PUT | `/secrets/{secret_id}` (secrets) | admin | 200 | OPS-SECRET-11, OPS-SECRET-21, OPS-SECRET-32 |
| DELETE | `/secrets/{secret_id}` (secrets) | admin | 204 | OPS-SECRET-12 to OPS-SECRET-14, OPS-SECRET-21, OPS-SECRET-32 |
| POST | `/keys/rotate` (secrets) | admin | 200 | OPS-SECRET-17, OPS-SECRET-18, OPS-SECRET-32 |
| GET | `/preferences` (user-profile) | any signed-in user, own row | 200 | OPS-PREF-1, OPS-PREF-10, OPS-PREF-11 |
| PUT | `/preferences` (user-profile) | any signed-in user, own row | 200 | OPS-PREF-2, OPS-PREF-4, OPS-PREF-9, OPS-PREF-10, OPS-PREF-11 |
| PATCH | `/preferences` (user-profile) | any signed-in user, own row | 200 | OPS-PREF-3, OPS-PREF-4, OPS-PREF-5, OPS-PREF-9, OPS-PREF-10, OPS-PREF-11, OPS-PREF-14, OPS-PREF-17 |
| DELETE | `/preferences` (user-profile) | any signed-in user, own row | 200 | OPS-PREF-6, OPS-PREF-10, OPS-PREF-11 |
| GET | `/reports/utilization` (reservations) | admin | 200 | OPS-REPORT-1 to OPS-REPORT-12, OPS-REPORT-28 |
| GET | `/reports/utilization.csv` (reservations) | admin | 200 | OPS-REPORT-1, OPS-REPORT-13 to OPS-REPORT-15 |

## 6. Events

| Subject | Producer | Staged when | Consumers | Payload keys | Rules |
|---|---|---|---|---|---|
| `herd.health.status_changed` | execution health scheduler, through its outbox | a poll moves `consecutive_failures` from below the threshold to at or above it (`bad_news`), or a poll succeeds after a failure whose `bad_news` was staged (`recovery`), while `HEALTH_POLL_NOTIFY_ENABLED` is on | notifications and integration (`integration.md`) | `event` (`device.health_transition`), `device_id`, `device_name`, `old_status`, `new_status`, `transition_kind`, `consecutive_failures`, `last_run_id`, `timestamp`, `event_id` | OPS-POLL-11, OPS-POLL-12, OPS-OUTBOX-2 |

Every outbox-published event, on any subject, carries the `Nats-Msg-Id` header and the
payload `event_id` (OPS-OUTBOX-2, OPS-OUTBOX-5).

### Events consumed

| Subject | Published by | Consumer | What this area does | Rules |
|---|---|---|---|---|
| `herd.reservations.created` | reservations | execution | moves the reservation's devices to the `in_use` poll tier | OPS-TIER-1, OPS-TIER-2 |
| `herd.reservations.updated` | reservations | execution | moves `device_ids` to `in_use` and `removed_device_ids` to `idle` | OPS-TIER-1 |
| `herd.reservations.completed`, `cancelled`, `failed` | reservations | execution | moves the reservation's devices to `idle` | OPS-TIER-1 |

The tier update runs only for events the corroboration gate accepted, and its failure
never fails the message (`provisioning-and-wiring.md`, WIRE-GATE-1, WIRE-DISPATCH-5).

## 7. Internal API

| Method | Path | Auth | Caller | Answers | Rules |
|---|---|---|---|---|---|
| GET | `/internal/secrets/{secret_id}/value` (secrets) | `X-Internal-Token` | execution (hypervisor credentials, `dynamic-resources.md`), inventory (hypervisor registration, `inventory.md`), integration (webhook signing keys, `integration.md`) | `{id, name, data, managed_by}` | OPS-SECRET-9, OPS-SECRET-10, OPS-SECRET-19, OPS-SECRET-24, OPS-SECRET-32 |
| GET | `/internal/secrets/by-name/{name}/value` (secrets) | `X-Internal-Token` | none in the services today | `{id, name, data, managed_by}` | OPS-SECRET-9, OPS-SECRET-10, OPS-SECRET-19, OPS-SECRET-24, OPS-SECRET-32 |
| POST | `/internal/secrets` (secrets) | `X-Internal-Token` | integration (webhook signing keys, `integration.md`) | 201, metadata with `managed_by` | OPS-SECRET-22, OPS-SECRET-24, OPS-SECRET-32 |
| DELETE | `/internal/secrets/{secret_id}?managed_by` (secrets) | `X-Internal-Token` | integration (webhook signing keys) | 204 | OPS-SECRET-23, OPS-SECRET-24, OPS-SECRET-13, OPS-SECRET-14, OPS-SECRET-32 |
| GET | `/preferences/internal?user_id` (user-profile) | `X-Internal-Token` | notifications (channel and event opt-outs) | the user's preferences, created empty if missing | OPS-PREF-7, OPS-PREF-10 |
| POST | `/device-check` (execution) | `X-Internal-Token` | none in the services today | `{run_id, device_id, status, output, error}` | OPS-HEALTH-6 to OPS-HEALTH-10 |
| POST | `/restart` (restarter) | none; reachable only on the internal `herd-ctl` network | config (`POST /apply`) | `{restarted, errors}`, or 409 | OPS-CONFIG-13, OPS-CONFIG-25 to OPS-CONFIG-28 |
| GET | `/health` (restarter) | none; reachable only on `herd-ctl` | the compose healthcheck | `{status, service}` | OPS-CONFIG-25 |

This area calls inventory's `GET /devices/health-config` (`inventory.md`, INV-POLL-3) and
`GET /hypervisors/by-secret/{id}/internal` (`inventory.md`); their answers are specified
there.

## 8. Features

### 8.1 Liveness, version, and API page routes

**What it does.** Every service answers two unauthenticated questions: is the process
up, and which version and build is it running. Every service also serves its OpenAPI
description and two pages that show it, Swagger UI at `/docs` and ReDoc at `/redoc`, and
answers each of its routes at that route's own path only.

**Surfaces.** `GET /health` and `GET /version` on all twelve services (section 5); the
shared helper `services/common/herd_common/version.py` and the config service's own copy
`services/config/app/version.py`. `GET /docs`, `GET /redoc`, and `GET /openapi.json` on
all twelve; the shared helper `services/common/herd_common/api_pages.py` and the config
service's own copy `services/config/app/api_pages.py`. Which paths a service answers:
`services/common/herd_common/exact_paths.py` and the config service's own copy
`services/config/app/exact_paths.py`.

**Rules.**

- **OPS-LIVE-1.** `GET /health` answers 200 `{"status": "ok", "service": "<name>"}` with
  no authentication and checks nothing else: no database, broker, or peer is consulted,
  so it reports only that the process serves HTTP, also while a consumer start is being
  retried in the background (OPS-NATS-16). \
  Enforced in: `services/auth/app/main.py` (`health`); `services/reservations/app/main.py` (`health`); `services/execution/app/main.py` (`health`); `services/config/app/main.py` (`health`); `services/integration/app/main.py` (`health`); `services/notifications/app/main.py` (`health`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_health_endpoint`); `services/reservations/tests/test_reservations.py` (`test_health_endpoint`); `services/execution/tests/test_executions.py` (`test_health`); `services/config/tests/test_config.py` (`test_health`); `services/integration/tests/test_nats_connect_real_client.py` (`test_a_broker_that_comes_up_late_starts_the_consumers_without_a_restart`); `services/notifications/tests/test_nats_connect_real_client.py` (`test_a_broker_that_comes_up_late_starts_the_consumers_without_a_restart`)
- **OPS-LIVE-2.** An execution replica started with `EXECUTION_POLLER_ONLY=true` mounts
  no API router but still answers `/health` and `/version`. \
  Enforced in: `services/execution/app/main.py` (`mount_api_routers`, `health`, `add_version_route`) \
  Pinned by: `services/execution/tests/test_version.py` (`test_version_route_not_part_of_mount_api_routers`); `services/execution/tests/test_health_scheduler_scale.py` (`test_mount_api_routers_poller_only_mounts_nothing`)
- **OPS-VER-1.** `GET /version` answers exactly four keys, `service`, `version`,
  `build`, and `build_date`, with no authentication. \
  Enforced in: `services/common/herd_common/version.py` (`add_version_route`, `version_payload`, `VersionResponse`) \
  Pinned by: `services/common/tests/test_version.py` (`test_route_returns_exactly_four_keys`, `test_version_payload_shape`)
- **OPS-VER-2.** `version` is the service's installed distribution version, and the
  service's OpenAPI `info.version` is the same value; an unresolvable distribution
  reports `0+unknown` instead of failing the boot. \
  Enforced in: `services/common/herd_common/version.py` (`service_version`) \
  Pinned by: `services/common/tests/test_version.py` (`test_service_version_resolves_real_distribution`, `test_service_version_unknown_distribution_falls_back`); `services/auth/tests/test_version.py` (`test_openapi_info_version_matches_distribution`)
- **OPS-VER-3.** `build` is `HERD_BUILD` and `build_date` is `HERD_BUILD_DATE`, both
  read from the environment on every call; unset or empty reports `dev` and null. \
  Enforced in: `services/common/herd_common/version.py` (`build_info`) \
  Pinned by: `services/common/tests/test_version.py` (`test_build_info_unset`, `test_build_info_set`, `test_build_info_empty_string_counts_as_unset`); `services/acl/tests/test_version.py` (`test_version_build_unset_is_dev`, `test_version_build_set`)
- **OPS-VER-4.** The integration service keeps its FastAPI version at `1.0.0`, the
  published `/api/v1` contract version, and leaves `/version` out of its OpenAPI
  document while still answering it. By decision; issue #846. \
  Enforced in: `services/integration/app/main.py` (`add_version_route`) \
  Pinned by: `services/integration/tests/test_version.py` (`test_version_absent_from_openapi_paths`, `test_facade_contract_version_untouched`, `test_version_answers_200`)
- **OPS-VER-5.** The config service answers the same four keys from a standard-library
  copy of the helper, and nothing under its `app/` imports `herd_common`, because its
  image does not contain that package. By decision; issue #846. \
  Enforced in: `services/config/app/version.py` (`add_version_route`, `service_version`, `VersionResponse`, `DISTRIBUTION`) \
  Pinned by: `services/config/tests/test_version.py` (`test_response_fields_match_the_shared_contract`, `test_config_app_never_imports_herd_common`, `test_version_build_unset_is_dev`)
- **OPS-VER-6.** Every one of the twelve services registers `/version`. \
  Enforced in: `services/common/herd_common/version.py` (`add_version_route`) \
  Pinned by: `services/acl/tests/test_version.py` (`test_version`); `services/auth/tests/test_version.py` (`test_version`); `services/cabling/tests/test_version.py` (`test_version`); `services/ai-orchestrator/tests/test_version.py` (`test_version`); `services/config/tests/test_version.py` (`test_version`); `services/execution/tests/test_version.py` (`test_version`); `services/inventory/tests/test_version.py` (`test_version`); `services/notifications/tests/test_version.py` (`test_version`); `services/reservations/tests/test_version.py` (`test_version`); `services/secrets/tests/test_version.py` (`test_version`); `services/user-profile/tests/test_version.py` (`test_version`); `services/integration/tests/test_version.py` (`test_version_answers_200`)
- **OPS-DOCS-1.** For every service with a route through the gateway, `/docs` and
  `/redoc` under its public prefix load that service's own description. The gateway cuts
  the prefix off before the service sees the request, so each page names the description
  relative to its own address (`openapi.json`), and no service is told its prefix; a page
  read from the container directly works the same way. The served description carries one
  `servers` entry, `.`, which is the service's public prefix once a client resolves it
  against the description's address, so "Try it out" on the Swagger UI page calls the
  route under that prefix. Issue #2335. \
  Enforced in: `services/common/herd_common/api_pages.py` (`add_api_pages`, `DESCRIPTION_FROM_A_PAGE`, `SERVER_FROM_THE_DESCRIPTION`); `services/config/app/api_pages.py` (`add_api_pages`) \
  Pinned by: `tests/unit/test_api_pages_wiring.py` (`test_every_service_has_one_plain_router_and_every_api_router_a_service`, `test_the_page_loads_the_services_own_description`, `test_the_described_server_is_the_services_public_prefix`, `test_the_check_refuses_an_address_that_misses_the_description`); `services/common/tests/test_api_pages.py` (`test_a_page_names_a_description_that_answers_under_any_prefix`); `tests/integration/test_api_pages.py` (`test_the_page_loads_its_services_description`); `tests/e2e/test_api_page_playwright.py` (`test_the_api_page_lists_routes_and_calls_them_at_the_public_prefix`)
- **OPS-DOCS-2.** The config service registers the same pages from a copy of the helper,
  because its image holds no `herd_common`; the two modules' code is the same, module
  docstrings aside. \
  Enforced in: `services/config/app/api_pages.py` (`add_api_pages`) \
  Pinned by: `services/config/tests/test_api_pages.py` (`test_the_copy_is_the_shared_code`)
- **OPS-DOCS-3.** The description and its pages need no sign-in; the routes they describe
  keep their own checks. The `servers` entry is added only to the served answer: the
  document the application generates has none, so the published `/api/v1` contract
  (INTEG-VERSION-4) holds none either. An application that already registered FastAPI's
  own pages is refused when it starts, since those would answer first. \
  Enforced in: `services/common/herd_common/api_pages.py` (`add_api_pages`) \
  Pinned by: `services/common/tests/test_api_pages.py` (`test_only_the_served_description_carries_the_server_entry`, `test_the_same_paths_answer_as_on_a_plain_fastapi_app`, `test_an_app_that_registered_fastapis_own_pages_is_refused`)
- **OPS-PATH-1.** A route answers at its own path, the one it is defined at. A path that
  differs from it only by a slash at the end is no route unless it is defined as one, and
  answers 404 `{"detail": "Not Found"}` with no `Location`, on every route of all twelve
  services and for every method. One route is defined with a
  slash at its end, the reservations collection (`/`): the gateway cuts the prefix off
  `/api/reservations` and `/api/reservations/` alike and sends both to it. \
  Enforced in: `services/common/herd_common/exact_paths.py` (`answer_exact_paths`); `services/config/app/exact_paths.py` (`answer_exact_paths`) \
  Pinned by: `tests/unit/test_exact_paths_wiring.py` (`test_every_route_of_the_service_answers_at_its_own_path_only`, `test_the_check_refuses_an_app_that_answers_at_another_path_too`, `test_the_check_accepts_an_app_that_answers_exact_paths`); `services/common/tests/test_exact_paths.py` (`test_a_route_answers_at_its_own_path_and_nowhere_else`, `test_a_route_defined_at_both_forms_answers_at_both`, `test_another_method_on_a_route_stays_a_405`); `services/config/tests/test_exact_paths.py` (`test_the_copy_is_the_shared_code`); `tests/integration/test_exact_paths.py` (`test_a_path_with_a_slash_more_is_a_404_at_that_path`, `test_the_reservations_collection_answers_with_and_without_the_slash`)
- **OPS-PATH-2.** The only redirects a service answers with are single sign-on's two
  (IAM-OIDC-17, IAM-OIDC-18): to a path of the web app, or to the identity provider the
  operator configured. \
  Enforced in: `services/auth/app/routers/oidc.py` (`_redirect`) \
  Pinned by: `tests/unit/test_exact_paths_wiring.py` (`test_only_single_sign_on_answers_with_a_redirect`, `test_the_source_check_reads_these_forms`)
- **OPS-PATH-3.** The frontend's nginx answers a directory asked for without its slash
  (`/assets`) with a redirect whose `Location` is a path alone. No directive of the
  file writes another redirect. \
  Enforced in: `frontend/nginx.conf` (`absolute_redirect off`) \
  Pinned by: `tests/unit/test_frontend_nginx_redirects.py` (`test_a_redirect_names_a_path_alone`, `test_no_directive_writes_a_redirect_of_its_own`); `tests/integration/test_exact_paths.py` (`test_the_web_apps_directory_redirect_names_a_path_alone`)

**Out of scope.** Readiness checks: no route reports whether a dependency is reachable.
The AI provider status route (`ai-features.md`). Serving the pages' scripts from the
stack: both load them from a public host (`cdn.jsdelivr.net`), so a browser that cannot
reach it shows an empty page.

### 8.2 Build identifier stamping

**What it does.** Every image built through the Makefile carries the git-derived build
string and the commit date, so a partly rebuilt stack can be told apart from a fresh one.

**Surfaces.** The `HERD_BUILD` block and `make version` in `Makefile`; the build args in
`docker-compose.yml`; every `Dockerfile`; `frontend/vite.config.ts`.

**Rules.**

- **OPS-BUILD-1.** The Makefile computes `HERD_BUILD` as `git describe --tags --always
  --dirty` (`dev` when git gives nothing) and `HERD_BUILD_DATE` as the HEAD commit date
  in UTC, not the wall clock, and exports both; a value already in the environment wins
  and git is not called. \
  Enforced in: `Makefile` (`HERD_BUILD`, `HERD_BUILD_DATE`) \
  Pinned by: none
- **OPS-BUILD-2.** Every compose build stanza passes the two values as build args, with
  `dev` and empty as the defaults; the frontend receives them as `VITE_HERD_BUILD` and
  `VITE_HERD_BUILD_DATE`. \
  Enforced in: `docker-compose.yml` (`HERD_BUILD`, `VITE_HERD_BUILD`) \
  Pinned by: `tests/unit/test_build_args_wiring.py` (`test_every_build_service_is_covered_by_this_test`, `test_every_compose_build_stanza_carries_the_build_args`)
- **OPS-BUILD-3.** Every service Dockerfile declares each of the two args once, in the
  stage that ships, with no `RUN`, `COPY`, or `ADD` after them (so every dependency
  install is ahead of them, whatever it is called), and exports them in one `ENV`
  instruction after both declarations, so a new build string rebuilds only that layer.
  A `RUN` that would need the value after the `ARG` is refused by the guard: the `ENV`
  line already puts the value in the image. \
  Enforced in: `services/auth/Dockerfile` (`HERD_BUILD`) \
  Pinned by: `tests/unit/test_build_args_wiring.py` (`test_every_service_dockerfile_declares_the_build_args_and_env`)
- **OPS-BUILD-4.** The frontend Dockerfile declares its two args, and exports them
  after both, in the stage that runs `npm run build`, before the build and after that
  stage's `npm ci` or `npm install` when it has one, and Vite injects the package
  version, the build, and the build date as compile-time constants (`dev` and empty
  when unset). \
  Enforced in: `frontend/Dockerfile` (`VITE_HERD_BUILD`); `frontend/vite.config.ts` (`__APP_VERSION__`, `__APP_BUILD__`, `__APP_BUILD_DATE__`) \
  Pinned by: `tests/unit/test_build_args_wiring.py` (`test_frontend_dockerfile_declares_vite_build_args_before_npm_run_build`)

**Out of scope.** Release tagging and the version bump (CHANGELOG.md and the release
runbook).

### 8.3 Version display in the browser

**What it does.** The login page and the header show the frontend version. An admin's
About page lists the version, build, and build date of the frontend and of every
backend service, and flags a service that runs a different release or build.

**Surfaces.** `frontend/src/lib/appVersion.ts`, `frontend/src/api/about.ts`,
`frontend/src/pages/admin/AboutPage.tsx` (route `/admin/about`, behind the admin route
guard in `identity-and-access.md`), `frontend/src/components/layout/AppLayout.tsx`,
`frontend/src/pages/LoginPage.tsx`.

**Rules.**

- **OPS-ABOUT-1.** The login page and the header show the frontend version only, never
  the build string or date. \
  Enforced in: `frontend/src/pages/LoginPage.tsx` (`APP_VERSION`); `frontend/src/components/layout/AppLayout.tsx` (`APP_VERSION`) \
  Pinned by: `frontend/src/test/pages/LoginPage.test.tsx` (`shows the injected app version, and nothing else version-shaped (issue #846)`); `frontend/src/test/components/AppLayout.test.tsx` (`shows the injected app version beside the HERD wordmark (issue #846)`)
- **OPS-ABOUT-2.** `appVersion.ts` is the one reader of the injected constants; the build
  falls back to `dev` and the build date to null. \
  Enforced in: `frontend/src/lib/appVersion.ts` (`APP_VERSION`, `APP_BUILD`, `APP_BUILD_DATE`) \
  Pinned by: `frontend/src/test/lib/appVersion.test.ts` (`APP_VERSION is read from package.json's version field, not a hardcoded literal`, `APP_BUILD falls back to 'dev' when VITE_HERD_BUILD is unset (default vitest env)`, `APP_BUILD_DATE is null when VITE_HERD_BUILD_DATE is unset (default vitest env)`)
- **OPS-ABOUT-3.** Two versions are the same release when their release numbers match
  and their pre-release states match, accepting the PEP 440 and semver spellings of one
  dev or rc pre-release; any unparseable string matches nothing. \
  Enforced in: `frontend/src/lib/appVersion.ts` (`sameRelease`) \
  Pinned by: `frontend/src/test/lib/appVersion.test.ts` (`treats matching PEP 440 and semver dev spellings of the same release as the same`, `does not match a tagged release against the dev build of the same number`, `treats matching PEP 440 and semver rc spellings of the same rc as the same`, `does not match different rc numbers on the same release`, `fails closed on an unparseable version string`, `fails closed on a post-release`)
- **OPS-ABOUT-4.** Two builds differ only when both are real build strings and unequal;
  a `dev` build on either side is never flagged. \
  Enforced in: `frontend/src/lib/appVersion.ts` (`buildsDiffer`) \
  Pinned by: `frontend/src/test/lib/appVersion.test.ts` (`is false for two identical build strings`, `is true for two different real build strings`, `never flags a 'dev' build on either side, even against a different real build`)
- **OPS-ABOUT-5.** A build date renders as UTC with a `UTC` label, a dash when absent,
  and the raw string when it does not parse. \
  Enforced in: `frontend/src/lib/appVersion.ts` (`formatBuildDate`) \
  Pinned by: `frontend/src/test/lib/appVersion.test.ts` (`renders UTC with a label, matching what make version prints on the host`, `renders a dash for a missing date`, `returns an unparseable string unchanged`)
- **OPS-ABOUT-6.** The About page asks each of the twelve services separately, with no
  retry, so one service that does not answer shows `unreachable` in its own row while
  the others render. \
  Enforced in: `frontend/src/api/about.ts` (`SERVICES`, `useServiceVersions`) \
  Pinned by: `frontend/src/test/pages/AboutPage.test.tsx` (`renders all 12 services once every /version call answers`, `shows 'unreachable' for one failing service while the other 11 still render`)
- **OPS-ABOUT-7.** A 200 whose body is not the four-key version shape is `invalid
  response`, distinct from `unreachable`, and is never compared. \
  Enforced in: `frontend/src/api/about.ts` (`fetchServiceVersion`, `InvalidVersionResponseError`) \
  Pinned by: `frontend/src/test/api/about.test.ts` (`throws InvalidVersionResponseError for an HTML string body (proxy error page served with 200)`, `throws InvalidVersionResponseError for a body missing version`); `frontend/src/test/pages/AboutPage.test.tsx` (`renders 'invalid response' with dashed cells and no 'differs' for a malformed 200 body (issue #874)`, `still renders 'unreachable' (not 'invalid response') for an ordinary transport/HTTP failure`); `frontend/src/test/api/answerGuard.test.tsx` (`the About page still reads an HTML /version answer as an invalid response`)
- **OPS-ABOUT-8.** A service row is marked `differs` when its version is not the
  frontend's release (OPS-ABOUT-3) or its build differs (OPS-ABOUT-4); Refresh asks every
  service again. \
  Enforced in: `frontend/src/pages/admin/AboutPage.tsx` (`AboutPage`) \
  Pinned by: `frontend/src/test/pages/AboutPage.test.tsx` (`flags a service reporting a different version as 'differs'`, `flags a service reporting a different, non-dev build as 'differs'`, `does not flag a 'dev' build as differing, even against a different frontend build`, `Refresh re-fetches every service`)
- **OPS-ABOUT-9.** Against a running stack, every row of the About page equals the
  service's own `/version` read back through the API. \
  Enforced in: `frontend/src/pages/admin/AboutPage.tsx` (`AboutPage`) \
  Pinned by: `tests/e2e/test_about_page_playwright.py` (`test_about_page_service_versions_match_the_api_readback`)

**Out of scope.** The admin route guard and the Administration menu
(`identity-and-access.md`).

### 8.4 Structured JSON logging

**What it does.** Every service except config writes one JSON object per log line, with
the request log and any structured context, and replaces the value of any field whose
name looks like a credential.

**Surfaces.** `services/common/herd_common/logging.py`, wired in each service's
`app/main.py` through `setup_logging` and `RequestLoggingMiddleware`.

**Rules.**

- **OPS-LOG-1.** Each line carries `timestamp`, `level`, `service`, `logger`, and
  `message`, plus `exception` when the record has exception info. \
  Enforced in: `services/common/herd_common/logging.py` (`JSONFormatter`) \
  Pinned by: `services/common/tests/test_logging.py` (`test_json_formatter_basic_output`, `test_json_formatter_includes_exception`); `services/reservations/tests/test_service_wiring_as_deployed.py` (`test_every_request_logs_one_access_line_through_the_json_handler`); `services/acl/tests/test_service_wiring_as_deployed.py` (`test_every_request_logs_one_access_line_through_the_json_handler`); `services/user-profile/tests/test_service_wiring_as_deployed.py` (`test_every_request_logs_one_access_line_through_the_json_handler`); `services/secrets/tests/test_service_wiring_as_deployed.py` (`test_every_request_logs_one_access_line_through_the_json_handler`)
- **OPS-LOG-2.** Every `extra=` key that is not one of the standard library's own
  record attributes is emitted, and an extra whose value is None is omitted. \
  Enforced in: `services/common/herd_common/logging.py` (`RESERVED_LOG_RECORD_ATTRS`, `JSONFormatter`) \
  Pinned by: `services/common/tests/test_logging.py` (`test_json_formatter_emits_unlisted_extras`, `test_json_formatter_old_allowlisted_keys_unchanged`, `test_json_formatter_omits_reserved_attributes`, `test_json_formatter_omits_none_extra`)
- **OPS-LOG-3.** An extra named like an envelope key (`timestamp`, `level`, `service`,
  `logger`, `message`, `exception`) is emitted as `extra_<name>` and never overwrites the
  envelope. \
  Enforced in: `services/common/herd_common/logging.py` (`ENVELOPE_KEYS`) \
  Pinned by: `services/common/tests/test_logging.py` (`test_json_formatter_envelope_collision_renamed`, `test_json_formatter_envelope_collision_exception_with_real_exc_info`)
- **OPS-LOG-4.** An extra whose key contains (case-insensitively) password, passwd,
  secret, authorization, api key, kek, cookie, credential, jwt, bearer, private key, ssh
  key, community, or token renders `[redacted]`; `input_tokens`, `output_tokens`,
  `token_id`, and `token_count` are not redacted, and any other counter-shaped name that
  contains token is. \
  Enforced in: `services/common/herd_common/logging.py` (`_REDACT_KEY_PATTERN`) \
  Pinned by: `services/common/tests/test_logging.py` (`test_json_formatter_redacts_credential_shaped_keys`, `test_json_formatter_does_not_redact_lookalike_keys`)
- **OPS-LOG-5.** Redaction applies at any depth inside dicts, lists, and tuples, coerces a
  non-string key to text only for the match, stops at depth 8 with `<depth limit>`, and
  never changes the caller's object. \
  Enforced in: `services/common/herd_common/logging.py` (`_redact_nested`, `_MAX_REDACT_DEPTH`) \
  Pinned by: `services/common/tests/test_logging.py` (`test_json_formatter_redacts_nested_dict_key`, `test_json_formatter_redacts_dict_inside_list`, `test_json_formatter_redaction_depth_cap`, `test_json_formatter_redaction_does_not_mutate_caller_object`, `test_json_formatter_redacts_non_string_nested_keys`)
- **OPS-LOG-6.** A value that even `default=str` cannot serialize becomes
  `<unserializable>` for that key alone; the line is still written. \
  Enforced in: `services/common/herd_common/logging.py` (`JSONFormatter`, `_UNSERIALIZABLE_VALUE`) \
  Pinned by: `services/common/tests/test_logging.py` (`test_json_formatter_serializes_uuid_datetime_and_raising_object`)
- **OPS-LOG-7.** Every request logs one `herd.access` line with `method`, `path` (no
  query string), `status_code`, and `duration_ms`; no header or body is logged. \
  Enforced in: `services/common/herd_common/logging.py` (`RequestLoggingMiddleware`) \
  Pinned by: `services/common/tests/test_logging.py` (`test_request_logging_middleware_emits_access_record`); `services/secrets/tests/test_api.py` (`test_plaintext_never_hits_the_logs`); `services/reservations/tests/test_service_wiring_as_deployed.py` (`test_every_request_logs_one_access_line_through_the_json_handler`); `services/acl/tests/test_service_wiring_as_deployed.py` (`test_every_request_logs_one_access_line_through_the_json_handler`); `services/user-profile/tests/test_service_wiring_as_deployed.py` (`test_every_request_logs_one_access_line_through_the_json_handler`); `services/secrets/tests/test_service_wiring_as_deployed.py` (`test_every_request_logs_one_access_line_through_the_json_handler`)
- **OPS-LOG-8.** `setup_logging` installs the one JSON handler on the root logger at
  `LOG_LEVEL` (INFO when the name is unknown) and holds `uvicorn.access`,
  `uvicorn.error`, `sqlalchemy.engine`, and the HTTP client loggers `httpx` and `httpx2`
  at WARNING, so an outbound request writes no line of the client's own at any
  `LOG_LEVEL`; the transport loggers `httpcore` and `httpcore2`, which log only at
  DEBUG, are held at INFO, and the Anthropic SDK logger `anthropic`, whose DEBUG lines
  repeat the request, is held at INFO. \
  Enforced in: `services/common/herd_common/logging.py` (`setup_logging`, `QUIET_LOGGERS`, `HTTP_TRANSPORT_LOGGERS`, `SDK_LOGGERS`) \
  Pinned by: `services/common/tests/test_logging.py` (`test_setup_logging_configures_root_logger`, `test_setup_logging_keeps_httpcore_debug_lines_out_even_at_debug_level`, `test_setup_logging_holds_the_anthropic_sdk_logger_at_info_even_at_debug_level`, `test_an_outbound_request_writes_no_client_line_to_the_service_log`, `test_an_async_outbound_request_writes_no_client_line_to_the_service_log`, `test_the_client_line_is_what_the_quiet_level_holds_back`); `services/ai-orchestrator/tests/test_sdk_client_logging.py` (`test_an_httpx2_request_writes_no_client_line_to_the_service_log`, `test_the_httpx2_client_line_is_what_the_quiet_level_holds_back`, `test_an_anthropic_sdk_call_writes_only_the_services_own_line`, `test_the_anthropic_sdk_line_is_what_the_held_level_holds_back`); `services/reservations/tests/test_service_wiring_as_deployed.py` (`test_the_root_logger_is_the_json_handler_at_log_level`); `services/acl/tests/test_service_wiring_as_deployed.py` (`test_the_root_logger_is_the_json_handler_at_log_level`); `tests/unit/test_schema_placement_and_logging_wiring.py` (`test_the_root_logger_is_the_json_handler_at_log_level`); `services/user-profile/tests/test_service_wiring_as_deployed.py` (`test_the_root_logger_is_the_json_handler_at_log_level`); `services/secrets/tests/test_service_wiring_as_deployed.py` (`test_the_root_logger_is_the_json_handler_at_log_level`)
- **OPS-LOG-9.** The config service does not use this formatter: it logs through the
  standard library with no handler of its own, so its lines are plain text and its INFO
  lines are not emitted. `FEATURES.md` and `docs/ENV_VARS.md` (`LOG_LEVEL`) say so. \
  Enforced in: `services/config/app/main.py` (`logger`) \
  Pinned by: `tests/unit/test_schema_placement_and_logging_wiring.py` (`test_config_logs_through_the_standard_library_with_no_handler_of_its_own`)
- **OPS-LOG-10.** Key-name redaction cannot see inside a string value, so a driver run's
  start line logs the names of the context and method arguments, never their values. By
  decision; issues #872 and #905. \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`) \
  Pinned by: `services/execution/tests/test_execution_service_edges.py` (`test_run_driver_action_start_log_omits_method_kwargs_values`, `test_run_driver_action_start_log_emits_context_keys_not_values`)
- **OPS-LOG-11.** A database error's text names the statement and leaves out
  SQLAlchemy's list of its bound parameters: every service's app engine is built by
  `herd_common.database.make_database`, whose options set `hide_parameters=True`. The
  driver's own message text is unchanged. \
  Enforced in: `services/common/herd_common/database.py` (`engine_options`, `make_database`) \
  Pinned by: `services/common/tests/test_database.py` (`test_engine_options_per_dialect`, `test_a_database_error_names_the_statement_but_not_its_parameters`, `test_without_the_shared_options_the_same_error_carries_its_parameters`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_a_postgres_error_from_the_shared_engine_names_no_bound_parameter`)

**Out of scope.** Log shipping, retention, and metrics. What ai-orchestrator keeps out of
its own log lines (`ai-features.md`).

### 8.5 Settings precedence

**What it does.** Every backend service reads its settings from four places in a fixed
order, so an operator can set a value once in `.env` or once in the config page and know
which one wins.

**Surfaces.** `services/common/herd_common/config_loader.py` and
`services/common/herd_common/base_settings.py`; each service's `app/config.py`
subclasses `HerdBaseSettings`. The full ladder for operators is in
[ENV_VARS.md](../ENV_VARS.md).

**Rules.**

- **OPS-SET-1.** Without the bootstrap marker the order is constructor arguments, then
  `config.json`, then the container environment, then `.env`, then file secrets: a key
  saved in the file outranks the same key in the environment. \
  Enforced in: `services/common/herd_common/config_loader.py` (`herd_settings_sources`) \
  Pinned by: `services/common/tests/test_config_loader.py` (`test_herd_sources_file_beats_env`, `test_herd_sources_init_kwargs_beat_file`); `services/common/tests/test_base_settings.py` (`test_file_beats_env_without_bootstrap_marker`)
- **OPS-SET-2.** While `config.bootstrapped` exists beside `config.json` the file ranks
  below the environment and `.env`. \
  Enforced in: `services/common/herd_common/config_loader.py` (`herd_settings_sources`, `BOOTSTRAP_MARKER`) \
  Pinned by: `services/common/tests/test_config_loader.py` (`test_herd_sources_env_first_while_bootstrap_marker_present`); `services/common/tests/test_base_settings.py` (`test_env_beats_file_while_bootstrap_marker_present`)
- **OPS-SET-3.** A key absent from the file, and every key when the file is missing,
  resolves from the environment as if the file did not exist. \
  Enforced in: `services/common/herd_common/config_loader.py` (`HerdJsonConfigSource`, `_load_json`) \
  Pinned by: `services/common/tests/test_config_loader.py` (`test_herd_sources_env_applies_for_keys_absent_from_file`, `test_herd_sources_pure_env_when_file_missing`); `services/common/tests/test_base_settings.py` (`test_pure_env_when_config_file_missing`)
- **OPS-SET-4.** An empty or whitespace-only string in the file means unset. A path
  where nothing exists, not even a link, is a missing file (OPS-SET-3) and logs nothing.
  Any other path that does not hold a readable JSON object is unusable: unparseable JSON
  (an empty file and a UTF-8 BOM included), a byte that is not UTF-8 (the file is read
  as UTF-8 whatever the locale), nesting deeper than the parser allows, an integer over
  Python's 4300-digit limit, valid JSON that is not an object (a list, a string, a
  number, a boolean, `null`), an unreadable file, a dangling or looping link, and a path
  that is not a regular file (a directory, a FIFO, a socket, a device), which is refused
  from its `stat` before any read, so a FIFO never blocks the import. What an unusable
  file does depends on who wrote it, read from the `config.bootstrapped` marker beside
  it (OPS-SET-2), which every service sees on its read-only `herd-config` mount. With the
  marker, the file is the first-boot copy of the environment and is ignored with one
  WARNING naming the path and the reason, so the environment's values, which the copy
  held, apply. Without it, the file holds the operator's own settings (a config-page
  save, a file from before the marker existed, a hand edit), and every service but
  config refuses to start: the settings load raises `ConfigFileUnusable` naming the
  path, the reason, and the remedy (repair the file, remove it to use the environment,
  or save the settings again on the config page). Falling back to the environment there
  could widen access (a saved `AUTH_METHOD=ldap` or `oidc` becoming compose's default
  `local`, where registration is open) or revive an `AUTH_SECRET_KEY`,
  `INTERNAL_API_TOKEN`, or superadmin password the operator rotated away from. Neither
  answer quotes the content. The config service is not one of the refusing services: its
  own reader, `config_store.load_config`, ignores every unusable path state and content
  above with a WARNING, marker or not, so it keeps serving its page and the operator can
  re-save from it. A valid file's values can also stop a service at import: a value of
  the wrong type (`{"LOG_LEVEL": 5}`) is judged by the field's own validation, as an
  environment value is, and a refusal is a `ValidationError` naming the field, never the
  value (`HerdBaseSettings` sets `hide_input_in_errors`); the `POSTGRES_*` parts are
  OPS-SET-5's. A `MemoryError` on a huge file is not handled. \
  Enforced in: `services/common/herd_common/config_loader.py` (`HerdJsonConfigSource`, `_load_json`, `_read_config_object`, `ConfigFileUnusable`, `BOOTSTRAP_MARKER`); `services/config/app/config_store.py` (`load_config`, `_read_config_object`) \
  Pinned by: `services/common/tests/test_config_loader.py` (`test_source_skips_empty_string_values`, `test_source_falls_back_when_config_json_is_corrupt`, `test_unusable_bootstrap_copy_is_ignored_with_one_warning`, `test_unusable_bootstrap_copy_leaves_every_key_to_the_environment`, `test_unusable_operator_file_refuses_to_start`, `test_unusable_path_state_is_judged_by_who_wrote_it_without_blocking`, `test_readable_file_is_read_whoever_wrote_it`, `test_missing_config_file_logs_nothing`, `test_missing_config_file_with_a_marker_logs_nothing`, `test_link_to_a_readable_file_is_read`, `test_config_file_is_read_as_utf8_whatever_the_locale`); `services/acl/tests/test_settings_config_file.py` (`test_settings_load_from_the_environment_over_an_unusable_bootstrap_copy`, `test_settings_refuse_to_load_over_an_unusable_operator_file`, `test_settings_load_a_valid_file_whose_postgres_parts_form_no_url`, `test_settings_still_read_a_readable_file`); `services/user-profile/tests/test_settings_config_file.py` (`test_settings_load_from_the_environment_over_an_unusable_bootstrap_copy`, `test_settings_refuse_to_load_over_an_unusable_operator_file`, `test_settings_load_a_valid_file_whose_postgres_parts_form_no_url`, `test_settings_still_read_a_readable_file`); `services/config/tests/test_load_config.py` (`test_load_config_ignores_an_unusable_file_naming_only_the_reason`, `test_load_config_refuses_a_path_that_is_not_a_regular_file_without_blocking`, `test_load_config_logs_nothing_for_a_missing_file`, `test_load_config_reads_utf8_whatever_the_locale`)
- **OPS-SET-5.** The file's `AUTH_*` keys map to the services' unprefixed names, and the
  file's `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_DB` build a percent-encoded
  `DATABASE_URL` against `postgres:5432` only when all three are set; `null`, an empty
  string, and a whitespace-only string are unset (OPS-SET-4). A part that is a string
  is used as is; an integer or a float is used as Python writes it (`12345`, `1.5`; `1e3`
  becomes `1000.0`). A part that is a boolean, a list, an object, or a string holding a
  lone surrogate derives no URL, and one WARNING names the keys, never the values. \
  Enforced in: `services/common/herd_common/config_loader.py` (`_KEY_MAP`, `_build_database_url`, `_is_unset`, `_url_part`) \
  Pinned by: `services/common/tests/test_config_loader.py` (`test_source_maps_auth_keys`, `test_source_builds_database_url_when_postgres_fields_present`, `test_source_url_encodes_special_chars_in_password`, `test_source_skips_database_url_when_postgres_incomplete`, `test_postgres_part_that_is_a_number_builds_the_url_from_its_text`, `test_postgres_part_that_cannot_be_url_text_leaves_database_url_underived`, `test_postgres_part_that_is_unset_leaves_database_url_underived_silently`)
- **OPS-SET-6.** A `DATABASE_URL` in the environment always beats the file-derived one,
  in both orders. \
  Enforced in: `services/common/herd_common/config_loader.py` (`HerdJsonConfigSource`) \
  Pinned by: `services/common/tests/test_config_loader.py` (`test_source_database_url_yields_to_env_database_url`); `services/common/tests/test_base_settings.py` (`test_env_database_url_beats_file_derived_database_url`)
- **OPS-SET-7.** Every service but config reads the file at `HERD_CONFIG_FILE`, default
  `/etc/herd/config.json`, mounted read-only from the `herd-config` volume; a missing
  file is not an error (OPS-SET-3). \
  Enforced in: `services/common/herd_common/config_loader.py` (`CONFIG_FILE`); `docker-compose.yml` (`herd-config`) \
  Pinned by: `services/common/tests/test_config_loader.py` (`test_source_returns_nothing_when_file_missing`)
- **OPS-SET-8.** Every service's `Settings` subclasses `HerdBaseSettings`, which supplies
  the source order and `env_file=.env` with case-insensitive names; the config service
  has no `Settings` model. \
  Enforced in: `services/common/herd_common/base_settings.py` (`HerdBaseSettings`) \
  Pinned by: `services/common/tests/test_base_settings.py` (`test_model_config_env_file_and_case_sensitivity`, `test_subclass_inherits_settings_customise_sources_without_override`)
- **OPS-SET-9.** Each service reads its settings once, at import, so a change to the
  file or the environment takes effect only when the container restarts (an environment
  change needs a recreate). \
  Enforced in: `services/execution/app/config.py` (`settings`) \
  Pinned by: none

**Out of scope.** Which keys each service has (each area's Configuration section and
[ENV_VARS.md](../ENV_VARS.md)); the compose wiring of those keys (section 8.16).

### 8.6 Config service

**What it does.** On a new stack the config service writes `config.json` from `.env`
when every required value is there; otherwise an operator opens the config page from
the login screen, signs in with the config password, fills in the required values, and
presses Save and Restart. While the config service answers that the file does not
exist, the HERD login form is disabled; while that answer is still loading, or when the
config service cannot be reached, the form stays enabled and a sign-in goes to auth as
usual (IAM-UI-9 in `identity-and-access.md`).

**Surfaces.** `services/config/app/` (`main.py`, `config_store.py`, `auth.py`,
`docker_ctl.py`, `restart_record.py`, `config_schema.py`, `auth_rules.py`, `oidc_rules.py`, `setting_rules.py`, `validation_errors.py`); the restarter,
`infra/restarter/restarter.py`, one of the two HERD containers that hold the Docker
socket (the other is the socket proxy, OPS-GUARD-14;
[ADR 0017](../design/0017-config-restart-without-the-docker-socket.md));
`frontend/src/pages/ConfigPage.tsx`, `frontend/src/lib/configRestart.ts`, and `frontend/src/stores/configStore.ts`. The login page's use of `GET /status` is
`identity-and-access.md` (IAM-UI-9).

**Rules.**

- **OPS-CONFIG-1.** At startup, when `config.json` does not exist and every required
  field has a non-blank environment value, the access-token settings pass
  OPS-CONFIG-23, no `AUTH_METHOD` or `OIDC_*` value is one auth's settings refuse
  to load (OPS-CONFIG-35), and every other value passes OPS-CONFIG-36 as the bootstrap applies it (a `LOG_LEVEL` the services start with passes), the service writes the file from the environment values of every schema
  field and writes the `config.bootstrapped` marker beside it; otherwise it logs the
  missing names or the refusal and writes nothing. \
  Enforced in: `services/config/app/config_store.py` (`bootstrap_from_env`, `load_env_values`) \
  Pinned by: `services/config/tests/test_bootstrap.py` (`test_bootstrap_writes_config_when_required_env_set`, `test_bootstrap_writes_marker`, `test_bootstrap_skips_when_required_missing`, `test_bootstrap_skips_blank_required`, `test_lifespan_invokes_bootstrap`)
- **OPS-CONFIG-2.** The bootstrap never overwrites an existing `config.json`. \
  Enforced in: `services/config/app/config_store.py` (`bootstrap_from_env`) \
  Pinned by: `services/config/tests/test_bootstrap.py` (`test_bootstrap_skips_when_file_exists`)
- **OPS-CONFIG-3.** A save through `PUT /settings` deletes the bootstrap marker, so the
  file outranks the environment from each service's next start (OPS-SET-1). \
  Enforced in: `services/config/app/config_store.py` (`save_config`) \
  Pinned by: `services/config/tests/test_bootstrap.py` (`test_save_config_clears_bootstrap_marker`)
- **OPS-CONFIG-4.** `GET /status` answers `configured` (the file exists) and
  `password_changed`, which is true only when the auth file is a JSON object whose
  `password_changed` is the JSON boolean `true`. An auth file that is corrupt or not an
  object (a list, a string, a number, `null`, a boolean), or whose `password_changed` is
  anything else (`"yes"`, `1`, `null`, missing), reports `password_changed` false with a
  200 instead of failing (before issue #1427 a file that was not an object was a 500). \
  Enforced in: `services/config/app/main.py` (`get_status`); `services/config/app/config_store.py` (`is_configured`, `is_password_changed`, `load_auth`) \
  Pinned by: `services/config/tests/test_config.py` (`test_status_unconfigured`, `test_status_configured`, `test_status_with_corrupt_auth_file`, `test_status_answers_200_not_rotated_for_a_file_that_is_not_an_object`, `test_is_password_changed_is_false_unless_the_stored_value_is_json_true`, `test_is_password_changed_is_true_for_json_true`)
- **OPS-CONFIG-5.** On first use the config password is `CONFIG_ADMIN_PASSWORD` when set,
  counted as rotated; otherwise a random password is generated, logged once at WARNING,
  and counted as not rotated. No fixed default exists in the service: the development
  one comes from `docker-compose.override.yml` through the variable (OPS-CONFIG-39,
  which also says which stored record a later start replaces). A blank or whitespace-only value
  counts as unset; any other value is used as set, of any length, once it passes
  OPS-CONFIG-8's character rule (`password_problem`). The environment cannot hold a NUL,
  but a byte that is not UTF-8 arrives as a lone surrogate: such a value seeds nothing.
  No auth file is written and no password is generated, every login is a 401, `/status`
  reports `password_changed` false, and each use (each `/status` read, each login
  attempt) logs one ERROR, the fixed text `CONFIG_ADMIN_PASSWORD is not valid UTF-8
  text, so it cannot be the config password; no auth file written, login refused` with
  no arguments, so neither the value nor anything derived from it is logged. Fixing the
  variable is the recovery (before issue #1428 this was a 500 on `/status` and on
  login). \
  Enforced in: `services/config/app/config_store.py` (`_initial_password`, `load_auth`, `password_problem`, `ENV_VALUE_REFUSED_LOG`) \
  Pinned by: `services/config/tests/test_config.py` (`test_old_default_password_rejected`, `test_random_seed_used_and_unrotated`, `test_env_password_is_used_and_marks_rotated`); `services/config/tests/test_config_passwords.py` (`test_the_environment_cannot_hold_a_nul`, `test_an_admin_password_that_is_not_utf8_seeds_nothing_and_fails_closed`, `test_the_only_refusal_an_environment_value_can_reach_is_not_utf8`, `test_a_blank_admin_password_still_means_a_generated_one`, `test_a_legal_admin_password_of_any_length_seeds_and_signs_in`)
- **OPS-CONFIG-6.** `POST /login` checks the password against the stored bcrypt hash and
  answers a session token valid for 30 minutes plus `password_changed`; a wrong password
  is 401 `Invalid password`. Only the first 72 UTF-8 bytes of a password reach bcrypt,
  when hashing and when checking, so two passwords match exactly when those bytes are
  equal (a 32-character change-password value can be 128 bytes). bcrypt 4.0.1 cut there
  silently and bcrypt 5 raises, so the cut is explicit (issue #1355); a table of 284
  decisions the bcrypt 4.0.1 code made is replayed by the tests. New hashes are `$2b$` at
  cost 12. A login password that is empty, holds a NUL anywhere, or cannot be encoded as
  UTF-8 never signs in, whatever the stored hash (issue #1429): bcrypt appends a NUL to
  the key and repeats it, so a hash of NULs alone matches the empty password and every
  run of NULs, and bcrypt alone cannot be trusted with these. Of the 284 replayed
  decisions, the 13 accepted pairs whose password is empty or holds a NUL are now
  refused, by name. An operator whose stored password holds a NUL (only a crafted
  change-password request before #1429 could store one; a browser field cannot type a
  NUL) can no longer sign in with it and recovers by removing the auth file
  (OPS-CONFIG-7). One door stays open until that operator acts: a hash stored from a
  password with NUL separators, such as `ab`, NUL, `ab`, NUL, `ab`, still matches the
  NUL-free password `ab`, because their bcrypt keys are equal. \
  Enforced in: `services/config/app/main.py` (`login`); `services/config/app/auth.py` (`create_session_token`, `_EXPIRE_MINUTES`); `services/config/app/config_store.py` (`_password_bytes`, `_hash_password`, `_check_password`, `password_problem`, `BCRYPT_MAX_BYTES`, `BCRYPT_ROUNDS`) \
  Pinned by: `services/config/tests/test_config.py` (`test_login_success`, `test_login_wrong_password`); `services/config/tests/test_auth.py` (`test_create_session_token_round_trips`); `services/config/tests/test_config_passwords.py` (`test_every_legacy_decision_is_kept`, `test_two_passwords_match_exactly_when_their_first_72_utf8_bytes_match`, `test_bcrypt_never_receives_more_than_72_bytes`, `test_new_hashes_are_2b_at_cost_12`, `test_a_stored_legacy_hash_over_72_bytes_still_signs_in`, `test_change_password_to_32_multibyte_characters_then_sign_in`, `test_an_operator_password_over_72_bytes_seeds_and_verifies`, `test_eight_nuls_never_become_the_password_and_the_empty_password_never_signs_in`, `test_a_legacy_hash_of_a_password_with_a_nul_never_signs_in_with_a_nul_or_empty_password`, `test_a_legacy_nul_separated_hash_still_matches_its_shorter_twin`, `test_every_refused_nul_or_empty_password_has_a_different_bcrypt_twin`)
- **OPS-CONFIG-7.** A present but unreadable auth file denies every login and is never
  regenerated; removing the file is the operator's recovery. Unreadable is every way
  `open` and `json.load` can fail short of running out of memory: unparseable JSON, a
  byte that is not UTF-8, nesting deeper than the parser allows, an integer over
  Python's digit limit, and a path that cannot be opened or is a directory (the middle
  three were a 500 on `/status`, login, save, and change-password before the issue
  #1427 review). Each read of such a file logs one ERROR naming the path and the
  error's class only, never its text, which for a byte that is not UTF-8 quotes the
  byte; the file is read as UTF-8 whatever the container's locale. A file that parses but
  holds no usable hash (not an object, the key missing, not a string, or a value bcrypt
  cannot read) denies every login the same way, with a 401 and one ERROR log naming the
  class only, never the value (before issue #1355 most of these were a 500). That ERROR
  is logged exactly when the stored value is unusable, whatever the client sent: a
  password that is not a string, or that OPS-CONFIG-8's character rule refuses (empty, a
  NUL, a lone surrogate), is refused with no log line, any other password (an over-long
  one) is checked as usual, and against an unusable file the line is still logged once. A file that is
  not an object is refused by `load_auth` itself, so every reader fails closed the
  same way. Nothing rewrites an unreadable or non-object file: every route that needs a
  session answers 503 `The config password store is unusable; the config service log
  names the cause` to a session issued before the file became unusable, and
  `POST /change-password` leaves the file as it was (before issue #1427 it was a 500). \
  Enforced in: `services/config/app/config_store.py` (`load_auth`, `verify_password`, `ConfigAuthError`, `_check_password`, `UNUSABLE_HASH_MESSAGE`, `STORE_UNUSABLE_DETAIL`); `services/config/app/main.py` (`config_store_unusable`) \
  Pinned by: `services/config/tests/test_config.py` (`test_verify_password_fails_closed`, `test_default_password_not_regenerated_on_corrupt`, `test_login_with_corrupt_auth_file`); `services/config/tests/test_config_passwords.py` (`test_an_unusable_auth_file_refuses_login_without_raising`, `test_login_against_an_unusable_auth_file_is_401_not_500`, `test_a_hostile_client_password_against_a_good_auth_file_never_blames_the_file`, `test_a_non_string_client_password_is_refused_by_the_schema_without_blaming_the_file`, `test_check_password_logs_nothing_for_a_hostile_password_and_a_good_hash`, `test_an_unusable_stored_hash_is_reported_exactly_once_whatever_the_password`, `test_a_change_password_that_is_refused_keeps_the_file_and_blames_nothing`, `test_a_hostile_password_never_matches_a_hash_of_the_empty_password`, `test_the_refused_set_is_the_non_strings_the_non_encodable_nul_and_empty`); `services/config/tests/test_config.py` (`test_load_auth_refuses_a_file_that_is_not_an_object`, `test_change_password_from_an_old_session_never_rewrites_an_unusable_file`, `test_load_auth_raises_config_auth_error`, `test_load_auth_logs_the_error_class_and_nothing_from_the_file`, `test_an_undecodable_auth_file_is_logged_by_class_only`, `test_every_route_fails_closed_on_an_unreadable_auth_file`)
- **OPS-CONFIG-8.** `POST /change-password` needs a session and a new password of 8 to 32
  characters, counted as code points, not bytes, and marks the password rotated. One
  character rule, `password_problem`, decides which strings can be a config password at
  every entry point (this route, login, `CONFIG_ADMIN_PASSWORD`), and hashing itself
  refuses what it refuses: no NUL anywhere (issue #1429), encodable as UTF-8, so no lone
  surrogate (issue #1428), and not empty. Every other character is accepted, other
  control characters included. A refusal is a 422 whose `detail` is a string that never
  holds the submitted value, and the stored hash is unchanged. The length is judged
  first: `Password must be at least 8 characters`, `Password must be at most 32
  characters`; then `Password must not contain a NUL character`; then `Password must be
  valid UTF-8 text`; then, for the development default on a stack whose environment does
  not pass it (OPS-CONFIG-39), `Password must not be the development default`. Before these issues eight NULs were accepted (and then the empty
  password signed in), a lone surrogate was a 500, and the length refusals were a
  validation list that echoed the password. A body whose `new_password` is missing or
  not a string is OPS-CONFIG-30's validation list. The config page judges the same
  bound before it sends, counting code points (`configPasswordLengthOk`), and refuses
  nothing else, so it is never stricter than the route; its inputs carry no `minlength`
  or `maxlength`, which count UTF-16 units (an emoji is two) and cut a pasted value. It
  sends the password unchanged, shows a 422 string `detail` from this route as is, and
  shows `Failed to change password` for every other failure, the 503 and a validation
  list included; a 401 returns the page to the sign-in (OPS-CONFIG-18). Before issue #1452 the page refused 17 to 32 emoji, cut a pasted
  value at 32 units, and showed only the generic text for every refusal. \
  Enforced in: `services/config/app/main.py` (`change_password_endpoint`, `ChangePasswordRequest`); `services/config/app/config_store.py` (`password_problem`, `new_password_problem`, `store_chosen_record`, `_hash_password`, `InvalidPassword`); `frontend/src/lib/configPassword.ts` (`codePointLength`, `configPasswordLengthOk`); `frontend/src/lib/errors.ts` (`configChangePasswordErrorText`, `CONFIG_CHANGE_PASSWORD_FALLBACK`); `frontend/src/pages/ConfigPage.tsx` (`PasswordChange`) \
  Pinned by: `frontend/src/test/lib/configPassword.test.ts` (`codePointLength (issue #1452)`, `configPasswordLengthOk (issue #1452, OPS-CONFIG-8)`, `configChangePasswordErrorText (issue #1452)`); `frontend/src/test/pages/ConfigPage.test.tsx` (`ConfigPage change password (issue #1452)`); `services/config/tests/test_config.py` (`test_change_password`, `test_change_password_too_short`, `test_change_password_too_long`, `test_change_password_unauthenticated`); `services/config/tests/test_config_passwords.py` (`test_change_password_refuses_an_illegal_password_without_echo_and_keeps_the_file`, `test_change_password_accepts_every_other_password_and_it_signs_in`, `test_password_problem_enumerates_the_space`, `test_every_legal_password_in_the_space_hashes_and_signs_in`, `test_new_password_problem_checks_the_bound_in_characters_then_the_rule`, `test_an_illegal_password_never_reaches_bcrypt`, `test_new_password_problem_counts_characters`, `test_change_password_bound_counts_characters_over_http`); `services/config/tests/test_stored_record.py` (`test_the_development_default_is_a_new_password_only_where_it_is_passed`)
- **OPS-CONFIG-9.** `PUT /settings` and `POST /apply` answer 403 `Change the config
  password before modifying or applying configuration` until the password is rotated,
  read on every request as OPS-CONFIG-4 reads it: a session whose record's
  `password_changed` became anything but `true` gets the 403 and writes nothing. One
  issued before the auth file became unusable gets OPS-CONFIG-7's 503 and writes nothing. \
  Enforced in: `services/config/app/main.py` (`require_password_rotated`); `services/config/app/config_store.py` (`is_password_changed`) \
  Pinned by: `services/config/tests/test_config.py` (`test_put_settings_locked_until_rotated`, `test_apply_locked_until_rotated`, `test_write_allowed_with_operator_password`, `test_a_session_from_before_the_file_changed_cannot_write_or_apply`)
- **OPS-CONFIG-10.** `GET /schema` lists the editable fields to anyone; `GET /settings`
  needs a session and answers the environment values overlaid by the file's values,
  limited to the schema's keys, with every non-empty secret field shown as `********`.
  A `config.json` that is not a JSON object, or that OPS-CONFIG-7 would call unreadable,
  is logged at WARNING and read as empty: the editor shows the environment's values and
  a save writes a new file (the non-UTF-8, too-deep, and over-long-integer cases were a
  500 on `GET /settings` and `PUT /settings` before the issue #1427 review). A file that
  holds a second spelling of a schema key (OPS-CONFIG-35), a `database_url` key
  (OPS-CONFIG-37), or another key the services read as a setting (OPS-CONFIG-38)
  answers 409 instead. \
  Enforced in: `services/config/app/main.py` (`get_schema`, `get_settings`, `SCHEMA_KEYS`); `services/config/app/config_store.py` (`load_config`) \
  Pinned by: `services/config/tests/test_config.py` (`test_schema`, `test_get_settings_includes_env_values_when_no_file`, `test_get_settings_file_overrides_env`, `test_get_settings_redacts_env_secrets`, `test_settings_unauthenticated`, `test_get_settings_answers_schema_keys_only`, `test_get_settings_with_corrupt_config_file`, `test_load_config_ignores_it`, `test_the_settings_routes_treat_an_unreadable_config_file_as_corrupt`)
- **OPS-CONFIG-11.** A secret field sent back as `********` keeps the file's value, else
  the environment's; with neither it is dropped, and the placeholder itself is never
  written. \
  Enforced in: `services/config/app/main.py` (`update_settings`) \
  Pinned by: `services/config/tests/test_config.py` (`test_save_settings_preserves_redacted_secrets`, `test_save_settings_resolves_masked_secret_from_env`, `test_save_settings_drops_masked_optional_secret_without_source`, `test_save_settings_masked_required_secret_without_source_is_422`)
- **OPS-CONFIG-12.** A save may write only keys `CONFIG_SCHEMA` declares: a body naming
  any other key is 422 `{"errors": ["Unknown settings: <KEY>, ..."]}` (the unknown keys
  sorted, checked first) and writes nothing. A save missing a required field, or carrying
  it blank, is 422 `{"errors": ["<KEY> is required", ...]}` and writes nothing, except
  `AUTH_SECRET_KEY`, which reports OPS-CONFIG-23's message after those entries. Otherwise
  the body's values are written, and a key already in the file outside the schema (placed
  there by hand) is carried over unchanged when it names no settings field the services
  read; while the file holds one that does, the save is refused (OPS-CONFIG-35,
  OPS-CONFIG-37, OPS-CONFIG-38). A file that is not a JSON object reads as empty. \
  Enforced in: `services/config/app/main.py` (`update_settings`, `SCHEMA_KEYS`); `services/config/app/config_schema.py` (`SCHEMA_KEYS`); `services/config/app/config_store.py` (`save_config`, `load_config`) \
  Pinned by: `services/config/tests/test_config.py` (`test_save_settings_refuses_keys_outside_the_schema`, `test_save_settings_with_unknown_key_leaves_existing_file_unchanged`, `test_unknown_key_is_refused_before_the_required_check`, `test_save_settings_with_schema_keys_only_saves`, `test_save_settings_keeps_keys_already_in_the_file_outside_the_schema`, `test_load_config_non_object_returns_empty`, `test_save_settings_missing_required`, `test_save_config_blank_required`, `test_save_and_get_settings`); `services/config/tests/test_service_setting_fields.py` (`test_keys_that_name_no_field_are_carried_over_by_a_save`)
- **OPS-CONFIG-13.** `POST /apply` makes one call, a `POST /restart` with no query and
  an empty body to the restarter at `restarter:8000` on the internal `herd-ctl`
  network; nothing from the apply request (query, body, headers, session) is passed
  on. The restarter restarts only containers of its own compose project,
  `HERD_COMPOSE_PROJECT`, which compose sets from `COMPOSE_PROJECT_NAME`; when that is
  unset or blank it makes no Docker request and its one error is
  `HERD_COMPOSE_PROJECT is unset or blank; refusing a restart that is not scoped to one compose project`. \
  Enforced in: `services/config/app/docker_ctl.py` (`restart_services`, `RESTART_PATH`); `services/config/app/main.py` (`apply_config`); `infra/restarter/restarter.py` (`run_restart`, `PROJECT_ENV`, `PROJECT_UNSET_ERROR`) \
  Pinned by: `services/config/tests/test_docker_ctl.py` (`test_the_one_call_is_a_bare_post_restart`, `test_apply_passes_nothing_from_the_request_on`); `infra/restarter/tests/test_restarter_docker.py` (`test_restarts_exactly_the_allowlist_within_the_project`, `test_unset_or_blank_project_refuses_with_no_docker_request`)
- **OPS-CONFIG-14.** The restarter restarts each container of the daemon's container
  list whose own labels name its project and a service in `RESTART_SERVICES`, the
  eleven services that mount `herd-config:/etc/herd:ro` (acl, ai-orchestrator, auth,
  cabling, execution, integration, inventory, notifications, reservations, secrets,
  user-profile), every replica of such a service included, in service order, each with
  a 30 second stop timeout. A one-off container (`com.docker.compose.oneoff=True`, from
  `docker compose run`) and any other container (config, traefik, postgres, nats,
  frontend, selenium, the restarter, a container of another project, one without
  labels) is never restarted, also when the daemon's answer includes it. The answer's
  `restarted` names each service once, sorted, when every one of its containers
  restarted; each container that did not adds one `errors` entry (OPS-CONFIG-16). \
  Enforced in: `infra/restarter/restarter.py` (`RESTART_SERVICES`, `ONEOFF_LABEL`, `STOP_TIMEOUT_SECONDS`, `run_restart`) \
  Pinned by: `infra/restarter/tests/test_restarter_docker.py` (`test_restart_services_is_exactly_the_expected_literal`, `test_restarts_exactly_the_allowlist_within_the_project`, `test_only_running_members_of_a_are_restarted`, `test_every_replica_is_restarted_and_the_service_is_named_once`, `test_a_service_with_one_failed_replica_is_not_listed_as_restarted`, `test_a_one_off_container_is_never_restarted`); `tests/unit/test_restarter_compose_guard.py` (`test_restart_allowlist_equals_the_services_that_read_config_json`)
- **OPS-CONFIG-15.** `POST /apply` with no `config.json` is 400 `No configuration to
  apply`. \
  Enforced in: `services/config/app/main.py` (`apply_config`) \
  Pinned by: `services/config/tests/test_config.py` (`test_apply_not_configured`)
- **OPS-CONFIG-16.** The restarter reports each failure as an entry in `errors` that
  names what failed and the exception class only (`Cannot connect to Docker: <ClassName>`,
  `Cannot list containers: <ClassName>`, `Failed to restart <service>: <ClassName>`); the
  exception text, the daemon's answer included, goes to its log. A list failure
  restarts nothing; a failed restart does not stop the others. \
  Enforced in: `infra/restarter/restarter.py` (`run_restart`, `DockerAPIError`, `UnexpectedDockerResponse`, `UnexpectedContainerId`) \
  Pinned by: `infra/restarter/tests/test_restarter_docker.py` (`test_missing_socket_is_cannot_connect_with_the_class_only`, `test_list_failure_is_cannot_list_with_the_class_only`, `test_a_malformed_list_answer_is_cannot_list`, `test_a_failed_restart_names_the_service_and_class_and_the_rest_go_on`, `test_restart_is_accepted_on_any_2xx_and_refused_otherwise`)
- **OPS-CONFIG-17.** Session tokens are signed with `CONFIG_SESSION_SECRET` when set,
  else a random per-process key, so a restart ends every session; an expired, tampered,
  or foreign-key token is 401. With the key set, a session goes on across a restart, until
  it expires or its password record is replaced (OPS-CONFIG-40). \
  Enforced in: `services/config/app/auth.py` (`_load_session_secret`, `_verify_token`) \
  Pinned by: `services/config/tests/test_auth.py` (`test_config_session_secret_env_var_is_honored`, `test_verify_token_rejects_expired_token`, `test_verify_token_rejects_bad_signature`, `test_verify_token_rejects_token_signed_with_old_forgeable_constant`)
- **OPS-CONFIG-18.** The browser keeps the config session token in session storage and
  shows the config sign-in form until it has one. With one, the page shows the step that
  changes the password while the password is one nobody chose (`password_changed`
  false), and the editor otherwise, however it was reached. The sign-in answers which;
  a page that finds a session without that answer (a reload, a tab that copied the
  session) reads `GET /status` first, shows neither step and asks for no settings until
  it knows, and offers Retry and Sign out when the read fails or answers no boolean. A
  save or an apply refused by OPS-CONFIG-9's 403 shows its sentence and leads to the
  change step; every other refusal, of Save and of Save and Restart alike, shows the
  server's sentence and leaves the editor open. The change step offers Sign out, and a
  401 there shows its sentence and returns to the sign-in. \
  Enforced in: `frontend/src/stores/configStore.ts` (`setConfigToken`, `clearConfigToken`); `frontend/src/pages/ConfigPage.tsx` (`ConfigPage`, `PasswordChange`); `frontend/src/lib/errors.ts` (`configChangeFirst`, `configSessionEnded`, `CONFIG_CHANGE_FIRST_DETAIL`) \
  Pinned by: `frontend/src/test/pages/ConfigPagePasswordStep.test.tsx` (`asks for a new password first, after %s`, `opens the editor for a chosen password, after %s`, `asks for no status after a sign-in that answered %s`, `goes from the editor to Back to login and forward to the editor again`, `shows neither step while the read is on its way`, `offers Retry and Sign out, and neither step, when the read is %s`, `signs out from the failed read`, `returns to the sign-in when the change step's session has ended`, `offers Sign out on the change step`, `leads from %s to the change step`, `keeps the editor open for another refusal: %i`); `tests/unit/test_config_development_default.py` (`test_the_page_knows_the_change_first_refusal_by_the_services_sentence`); `frontend/src/test/stores/configStore.test.ts` (`setConfigToken updates the state and persists to sessionStorage`, `holds the sign-in's answer with its token, and never past it`, `clearConfigToken nulls the state and removes the sessionStorage entry`); `frontend/src/test/pages/ConfigPage.test.tsx` (`renders the config login form when no token is present`, `posts the password and stores the token on success`, `toasts an error when the config login is rejected`)
- **OPS-CONFIG-19.** Save and Restart saves, then applies, and shows the restarted
  services and each error under "Restart Result", from the answer to `POST /apply` or,
  when that answer is lost, from the config service's record of the run
  (OPS-CONFIG-33). The browser test runs only with `HERD_E2E_RESTART=1`; nightly.yml
  sets it in its last test step, with IPv6 on, where the test asserts no "Restart
  Result" panel before the click, then that the panel lists exactly `RESTART_SERVICES`
  and no error, then that every container of those services has a later start time
  than before the click and is running and healthy within 300 seconds (issue #1326),
  then that `GET /apply/last` answers that same result with a UTC `finished_at`, and
  that after a page reload the result shows again under a `Last restart, finished ...`
  heading (issue #1433). \
  Enforced in: `frontend/src/pages/ConfigPage.tsx` (`handleSaveAndRestart`, `showRestartResult`); `.github/workflows/nightly.yml` (`HERD_E2E_RESTART`) \
  Pinned by: `tests/e2e/test_config_playwright.py` (`test_config_save_and_restart_gated`); `frontend/src/test/pages/ConfigPage.test.tsx` (`shows the answered result directly when POST /apply answers`, `shows an answered result with errors as a partial failure`)
- **OPS-CONFIG-20.** Against a running stack, a value saved in the config page reads back
  through `GET /settings`. \
  Enforced in: `frontend/src/pages/ConfigPage.tsx` (`ConfigPage`) \
  Pinned by: `tests/e2e/test_config_playwright.py` (`test_config_save_persists_value_via_api_readback`, `test_config_full_cycle_edit_and_restore_via_ui`)
- **OPS-CONFIG-21.** The config service answers cross-origin requests from any origin
  (`allow_origins=["*"]`, deliberately not `herd_common`'s CORS helper) and never allows
  credentials: a preflight or a request carrying a cookie gets
  `Access-Control-Allow-Origin: *` and no `Access-Control-Allow-Credentials`. The page
  sends its session in the `Authorization` header, which needs no credentials mode. \
  Enforced in: `services/config/app/main.py` (`CORSMiddleware`, `allow_credentials=False`) \
  Pinned by: `services/config/tests/test_cors.py` (`test_cors_middleware_options_are_wildcard_without_credentials`, `test_preflight_from_any_origin_allows_no_credentials`, `test_simple_request_with_cookie_does_not_echo_the_origin`)
- **OPS-CONFIG-22.** `POST /login` limits failed attempts in process, per source address
  and across all sources. From a source's third consecutive failure on, it waits before
  its next attempt: 1 second, doubling with each further failure, capped at 60 seconds;
  a source with no failure for 15 minutes starts over. When `CONFIG_LOGIN_MAX_ATTEMPTS`
  failures (default 20) from any sources fall within `CONFIG_LOGIN_LOCKOUT_SECONDS`
  (default 300), every source waits that long. While a wait applies the login is 429
  `Too many failed login attempts; try again later` with `Retry-After` in whole seconds,
  answered before the password is checked. A successful login clears its source's
  failures and the cross-source count. Each wait that begins logs one WARNING line
  starting `config_login_locked` with the scope (`source` or `global`), the source
  address, the failure count, and the wait, and never the password. The source is the
  first `X-Forwarded-For` entry when it is an IP address, else the peer, which relies on
  Traefik replacing any client-supplied value; state is per process on the monotonic
  clock, with idle sources dropped and at most 10,000 kept. A knob that is not a positive
  integer falls back to its default with a warning. The config page shows the 429 as
  `Too many failed login attempts; try again in N seconds` when `Retry-After` is a
  positive whole number, and as the server's sentence otherwise, never as the
  wrong-password message a 401 gets; Sign in stays disabled for those N seconds. \
  Enforced in: `services/config/app/login_limits.py` (`LoginLimiter`, `source_delay_seconds`, `client_source`, `LIMITER`); `services/config/app/main.py` (`login`, `LOGIN_LOCKED_DETAIL`); `frontend/src/lib/errors.ts` (`loginRetryAfterText`, `loginRetryAfterSeconds`); `frontend/src/pages/ConfigPage.tsx` (`ConfigLogin`) \
  Pinned by: `frontend/src/test/lib/errors.test.ts` (`loginRetryAfterSeconds and loginRetryAfterText`); `frontend/src/test/pages/ConfigPage.test.tsx` (`shows the wait from Retry-After and disables Sign in until it passes`, `shows the server's sentence and keeps Sign in enabled when Retry-After is absent`, `treats a Retry-After that is not a whole number of seconds as no stated wait`, `keeps the wrong-password wording for a 401 and leaves Sign in enabled`); `services/config/tests/test_login_limits.py` (`test_source_delay_schedule_starts_after_the_third_failure_and_caps_at_60`, `test_each_failure_sets_the_scheduled_wait`, `test_wait_counts_down_and_expires`, `test_success_resets_the_source`, `test_sources_are_isolated`, `test_a_quiet_source_starts_over`, `test_global_lockout_after_max_attempts_across_sources`, `test_global_window_slides`, `test_success_clears_the_cross_source_count`, `test_tracked_sources_are_bounded`, `test_idle_sources_are_dropped`, `test_knobs_are_read_from_the_environment`, `test_knob_defaults`, `test_a_knob_that_is_not_a_positive_integer_falls_back_to_its_default`, `test_source_is_the_first_forwarded_address`, `test_source_falls_back_to_the_peer`, `test_lock_log_line_names_source_scope_and_wait`, `test_login_waits_after_the_third_failure`, `test_login_success_resets_the_count`, `test_login_sources_are_keyed_on_the_forwarded_address`, `test_login_global_lockout_refuses_every_source`, `test_login_lock_log_never_carries_the_password`, `test_login_limits_imports_only_the_standard_library`)

- **OPS-CONFIG-23.** A save through `PUT /settings`, and the first-boot bootstrap, apply
  the services' startup rules for the access-token settings (IAM-JWT-4) through a
  copy that uses the standard library and PyJWT, since the config service has no
  `herd_common`: an
  `AUTH_SECRET_KEY` that is missing, not a string, has no printable character other than
  white space, or, trimmed, starts with `<` and ends with `>` is refused with `AUTH_SECRET_KEY is unset, blank, or still a placeholder; set it in .env, or in the config UI if a configuration was saved there, to a random value, for example the output of openssl rand -hex 32`, a
  masked `********` that resolves to such a value included (OPS-CONFIG-11); an
  `AUTH_ALGORITHM` other than an empty string (which the services read as unset), HS256,
  HS384, or HS512 is refused with `AUTH_ALGORITHM must be one of HS256, HS384, HS512`. A
  save answers 422 `{"errors": [...]}` with these after any `<KEY> is required` entries
  and writes nothing; the bootstrap logs them and writes nothing (OPS-CONFIG-1). The two
  messages are the shared module's, spelled identically. An `AUTH_SECRET_KEY` those
  rules pass is then refused, as the services refuse it, with `AUTH_SECRET_KEY cannot be used as an HMAC secret; set it in .env, or in the config UI if a configuration was saved there, to a random value, for example the output of openssl rand -hex 32`
  when it is shaped like a key (`-----BEGIN ` anywhere, or `ssh-` or `ecdsa-sha2-` after
  any leading white space) or PyJWT cannot sign an HS256 token with it (a JSON Web Key,
  a DER key); the copy signs with PyJWT's `encode`, which prepares the key as the
  services' sign-and-verify round trip does. An `AUTH_ALGORITHM` of `null` or of white
  space only is unset, as the services read it (before issue #1752 white space alone was
  refused, and the key-shape and signing checks were left to service startup). \
  Enforced in: `services/config/app/auth_rules.py` (`auth_setting_errors`, `secret_key_refused`, `secret_key_unusable`, `algorithm_refused`, `SECRET_KEY_REFUSED_MESSAGE`, `SECRET_KEY_UNUSABLE_MESSAGE`, `ALGORITHM_REFUSED_MESSAGE`); `services/config/app/config_store.py` (`save_config`, `bootstrap_from_env`) \
  Pinned by: `services/config/tests/test_auth_rules.py` (`test_messages_are_the_shared_modules_spelled_identically`, `test_the_copy_refuses_the_secrets_the_shared_rule_refuses`, `test_the_copy_refuses_as_unusable_the_secrets_the_shared_rule_does`, `test_the_copy_finds_usable_what_the_shared_rule_admits`, `test_the_copy_refuses_other_algorithms`, `test_the_copy_admits_the_three_algorithms_and_unset`, `test_save_refuses_a_blank_or_placeholder_secret_and_writes_nothing`, `test_save_refuses_an_rs256_algorithm_and_writes_nothing`, `test_save_reports_every_refusal_together`, `test_save_refusal_leaves_an_existing_file_unchanged`, `test_put_refuses_with_the_shared_message_and_leaves_the_file`, `test_put_keeping_a_stored_placeholder_secret_is_refused`, `test_put_keeping_an_env_placeholder_secret_is_refused`, `test_bootstrap_with_a_placeholder_secret_writes_nothing`, `test_bootstrap_with_an_rs256_algorithm_writes_nothing`, `test_bootstrap_with_good_auth_settings_writes`)

- **OPS-CONFIG-24.** The config service passes the restarter's 200 body through only
  when it is exactly `{restarted, errors}`, two lists of at most 64 printable strings
  of 1 to 200 characters, in at most 64 KiB. Otherwise `POST /apply` answers one
  `errors` entry: `Cannot reach the restart service: <ClassName>` (no answer within
  720 seconds, a refused connection, an unresolvable name), `A restart is already in
  progress` (a 409), `The restart service answered HTTP <status>` (any other status),
  or `The restart service answered an unexpected body` (any other 200 body: not JSON,
  not the shape, over 64 KiB, or one the parser refuses, such as an integer too long to
  read or nesting past the interpreter's depth bound). The restarter's body is never
  echoed in those cases; it goes to the log. \
  Enforced in: `services/config/app/docker_ctl.py` (`restart_services`, `_validated`, `IN_PROGRESS_ERROR`, `UNEXPECTED_BODY_ERROR`, `RESTART_TIMEOUT_SECONDS`) \
  Pinned by: `services/config/tests/test_docker_ctl.py` (`test_the_answer_is_passed_through_when_it_has_exactly_the_shape`, `test_a_409_is_the_in_progress_entry`, `test_another_status_is_named_and_the_body_never_echoed`, `test_any_other_200_body_is_the_unexpected_body_entry`, `test_a_parser_recursion_error_is_the_unexpected_body_entry`, `test_the_deep_bodies_are_past_the_parser_bound_here`, `test_a_body_refused_for_its_shape_is_the_unexpected_body_entry`, `test_the_largest_body_that_fits_is_still_passed_through`, `test_apply_answers_and_records_a_shape_refused_body_as_the_unexpected_body_entry`, `test_a_refused_connection_is_cannot_reach_with_the_class_only`, `test_an_unresolvable_restarter_is_cannot_reach`, `test_a_silent_restarter_times_out`, `test_apply_passes_the_409_on_as_an_error_entry`)
- **OPS-CONFIG-25.** The restarter's HTTP surface is `POST /restart` and `GET /health`
  (`{"status": "ok", "service": "restarter"}`, with no Docker call). `POST /restart`
  ignores its query string, body, and headers. Any other path is 404 `Not found` and
  another method on those two paths is 405 `Method not allowed` with `Allow`. A request
  with `Transfer-Encoding`, or a Content-Length that is not one whole number, is 400;
  a body over 4096 bytes is 413; more than 32 headers is 431. Every answer is JSON,
  carries a status line, and closes the connection; a client that sends nothing is
  dropped after 10 seconds. \
  Enforced in: `infra/restarter/restarter.py` (`RestarterHandler`, `_ROUTES`, `MAX_REQUEST_BODY_BYTES`, `MAX_REQUEST_HEADERS`, `REQUEST_READ_TIMEOUT_SECONDS`) \
  Pinned by: `infra/restarter/tests/test_restarter_http.py` (`test_post_restart_answers_the_result_shape`, `test_no_request_parameter_reaches_docker`, `test_any_other_path_is_404_and_reaches_no_docker_call`, `test_another_method_on_restart_is_405`, `test_head_is_405_with_no_body`, `test_another_method_on_health_is_405`, `test_health_answers_without_asking_docker`, `test_a_body_framing_the_server_does_not_take_is_refused`, `test_an_overlong_request_line_is_414_json`, `test_too_many_headers_is_431_json`, `test_garbage_is_400_json`, `test_an_http_0_9_request_line_still_gets_a_status_line_and_json`, `test_a_client_that_sends_nothing_is_dropped_and_others_are_served`)
- **OPS-CONFIG-26.** The restarter's Docker requests are only
  `GET /v1.44/containers/json` with exactly the filter
  `{"label":["com.docker.compose.project=<project>"]}` and
  `POST /v1.44/containers/<id>/restart?t=30`, where `<id>` is 64 lowercase hex
  characters; a listed id of any other shape is never put in a path and is reported
  as `Failed to restart <service>: UnexpectedContainerId`. \
  Enforced in: `infra/restarter/restarter.py` (`DOCKER_API_VERSION`, `_CONTAINER_ID`, `run_restart`) \
  Pinned by: `infra/restarter/tests/test_restarter_docker.py` (`test_restarts_exactly_the_allowlist_within_the_project`, `test_an_odd_container_id_never_reaches_a_path`)
- **OPS-CONFIG-27.** One restart pass runs at a time: a `POST /restart` while another
  runs is 409 `A restart is already in progress` and reaches no Docker call. The pass
  releases the lock when it ends, also after a failed pass or an unexpected error
  (then 500 `Internal Server Error`). \
  Enforced in: `infra/restarter/restarter.py` (`RestarterServer`, `IN_PROGRESS_DETAIL`) \
  Pinned by: `infra/restarter/tests/test_restarter_http.py` (`test_single_flight_under_twenty_concurrent_calls`, `test_the_lock_is_released_after_a_failed_pass`, `test_the_lock_is_released_after_an_unexpected_failure`)
- **OPS-CONFIG-28.** The restarter reads each whole daemon answer within its own
  deadline, 10 seconds for the list and 60 seconds for each restart, and refuses an
  answer over 4 MiB; no call runs past one deadline for the whole pass,
  `PASS_DEADLINE_SECONDS`, a fixed 660 seconds however many containers match. A
  container not reached by then is reported as
  `Failed to restart <service>: PassDeadlineExceeded`, so a hung or slow daemon ends a
  pass within 660 seconds plus the time to write the answer; the config service waits
  720 seconds. \
  Enforced in: `infra/restarter/restarter.py` (`LIST_DEADLINE_SECONDS`, `RESTART_DEADLINE_SECONDS`, `PASS_DEADLINE_SECONDS`, `PassDeadlineExceeded`, `MAX_DOCKER_RESPONSE_BYTES`); `services/config/app/docker_ctl.py` (`RESTART_TIMEOUT_SECONDS`) \
  Pinned by: `infra/restarter/tests/test_restarter_docker.py` (`test_a_hung_daemon_times_out_within_the_deadline`, `test_a_trickling_daemon_is_cut_off_at_the_whole_answer_deadline`, `test_an_oversized_list_answer_is_refused`, `test_the_pass_deadline_is_a_fixed_constant_above_one_list_and_one_restart`, `test_the_whole_pass_ends_at_the_pass_deadline_however_many_containers_match`, `test_a_pass_deadline_shorter_than_the_list_deadline_bounds_the_list`); `tests/unit/test_restarter_compose_guard.py` (`test_config_client_outlasts_the_restarters_worst_case`)
- **OPS-CONFIG-29.** The config service runs as `appuser`. When it cannot write its data
  directory or one of its files (a volume an earlier root-run image created), startup
  logs one error line, `config data directory <dir> is not writable by uid <uid>; run:
  docker compose run --rm --no-deps --user root config chown -R <uid>:<gid> <dir>`, and
  skips the first-boot bootstrap. `GET /status` and `GET /schema` still answer 200;
  with no auth file in such a directory `/status` reports `password_changed` false and
  no password is generated, hashed, or logged. Login and the session reads work when
  the service can read the auth file and its record stands (OPS-CONFIG-39). A file with
  mode 600 that belongs to another user, as after a restore and before the command is run,
  is an unreadable one: login is 401 and every route that needs a session 503
  (OPS-CONFIG-7). A write the directory refuses, and a login that would have to create or
  replace the auth file, is 503 `The config data directory is not writable; the config
  service log names the one-time fix` with the remedy logged again, never a 500. \
  Enforced in: `services/config/Dockerfile` (`appuser`); `services/config/app/config_store.py` (`data_dir_writable`, `data_dir_remedy`, `DATA_DIR_NOT_WRITABLE_DETAIL`, `DataDirNotWritable`, `load_auth`, `is_password_changed`); `services/config/app/main.py` (`lifespan`, `data_dir_not_writable`) \
  Pinned by: `services/config/tests/test_data_dir.py` (`test_the_remedy_names_the_directory_the_uid_and_the_command`, `test_a_read_only_directory_is_not_writable`, `test_one_read_only_file_makes_the_directory_not_writable`, `test_startup_logs_one_error_line_and_skips_the_bootstrap`, `test_startup_on_a_writable_directory_logs_no_error_and_bootstraps`, `test_reads_are_served_from_a_read_only_directory`, `test_an_auth_file_of_another_user_is_named_at_the_start_and_signs_nobody_in`, `test_status_with_no_auth_file_on_a_read_only_directory_generates_nothing`, `test_a_refused_write_is_503_with_the_fixed_detail`, `test_a_first_login_that_cannot_write_the_auth_file_is_503`); `tests/unit/test_dockerfile_users.py` (`test_the_image_runs_as_a_non_root_user_unless_exempt`)
- **OPS-CONFIG-30.** No 422 the config service answers carries pydantic's `input` or
  `ctx`: each validation error is rendered as exactly `{type, loc, msg}`, the shape the
  config service's OpenAPI document advertises, and any lone surrogate in `loc` or `msg`
  is replaced with U+FFFD, so the body always encodes and the 422 never becomes a 500.
  So no 422 holds a submitted password, for every way a login or change-password body
  can fail (the field missing, misspelled, a number, a list, an object, a lone
  surrogate, a body that is not an object or not JSON): each error a password field
  raises has fixed text, and which strings may become the password is OPS-CONFIG-8's
  fixed-string 422. It is not a promise that no submitted text appears: `msg` is the
  validator's own text and could quote part of a value, and `loc` names the keys the
  caller sent. The handler is a standalone copy of the shared one every other service
  installs (OPS-VALID-1 to OPS-VALID-5), its code pinned identical to it, because the
  config service imports neither `herd_common` nor auth; before it, `{"password":
  ["\ud800"]}` on login and `{"np": "abcdefg\ud800"}` on change-password were 500s and
  every other refusal echoed its input. The copy carries the shared body check for a
  lone surrogate (OPS-VALID-6) too, but config installs it with
  `refuse_lone_surrogates=False`, by decision: its password answers below (OPS-CONFIG-8,
  a 401 at login) are its own, and its settings save refuses a surrogate itself
  (OPS-CONFIG-31). \
  Enforced in: `services/config/app/validation_errors.py` (`validation_error_handler`, `render_validation_errors`, `install_validation_errors`, `restrict_validation_error_schema`, `RENDERED_KEYS`); `services/config/app/main.py` (`app`) \
  Pinned by: `services/config/tests/test_validation_errors.py` (`test_the_handler_is_installed_for_request_validation_errors`, `test_the_handler_keeps_type_loc_msg_and_drops_input_ctx_and_everything_else`, `test_the_handler_replaces_a_lone_surrogate_in_loc_and_msg_and_keeps_integers`, `test_the_handler_keeps_honest_non_ascii_text_unchanged`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_every_rendered_error_has_exactly_the_advertised_keys`, `test_login_never_echoes_the_password`, `test_change_password_never_echoes_the_password`, `test_save_settings_never_echoes_a_secret_in_a_malformed_body`, `test_the_review_inputs_are_a_clean_422`, `test_the_code_is_identical_to_the_shared_module`)
- **OPS-CONFIG-31.** A settings save whose `values` hold a lone surrogate in any key or
  value, nested included, is refused first, before the unknown-key and required-field
  checks, with 422 `{"errors": ["Settings must be valid UTF-8 text"]}`, and writes
  nothing. Before it, a value was written to `config.json`, which every service reads
  its settings from, and an unknown key holding one made the unknown-key detail
  unencodable (a 500). Other non-ASCII text and a character outside the BMP are saved. \
  Enforced in: `services/config/app/main.py` (`update_settings`, `SETTINGS_NOT_UTF8_DETAIL`); `services/config/app/validation_errors.py` (`holds_lone_surrogate`) \
  Pinned by: `services/config/tests/test_config.py` (`test_a_lone_surrogate_is_the_fixed_422_and_writes_nothing`, `test_a_surrogate_pair_and_other_non_ascii_text_are_saved`)
- **OPS-CONFIG-32.** The config service keeps its last restart in memory, and
  `GET /apply/last` (a config session) answers it as `{id, state, result, finished_at}`.
  `state` is `none`, with `id`, `result`, and `finished_at` null, until the first
  restart this process starts; `running`, with a new random 32-character lowercase hex
  `id` and `result` and `finished_at` null, from the moment a `POST /apply` has passed
  its session, rotation, and configured checks; and `done` once the restart call
  returns, with `result` exactly what that `POST /apply` answers (OPS-CONFIG-24) and
  `finished_at` the UTC time the worker recorded it, ISO 8601 to the second with its
  `+00:00` offset (`2026-11-27T16:51:23+00:00`). The worker thread that runs the restart
  records the result itself, so it is kept when the apply request is cut off
  mid-restart; a restart call that raises is recorded as `The restart ended without a
  result; check service health` and the apply answers 500. A refused apply (401, 403,
  or 400) leaves the record unchanged. While a run is `running`, another `POST /apply`
  answers 200 `{"restarted": [], "errors": ["A restart is already in progress"]}`,
  makes no call to the restarter, and leaves the record unchanged. The record is per
  process: a restart of the config container itself forgets it. Before issue #1433
  the result existed only in the answer to the one `POST /apply`. \
  Enforced in: `services/config/app/restart_record.py` (`RestartRecord`, `RECORD`, `RESULT_LOST_ERROR`, `STATE_NONE`, `STATE_RUNNING`, `STATE_DONE`, `utc_now`); `services/config/app/main.py` (`apply_config`, `_restart_and_record`, `last_apply`) \
  Pinned by: `services/config/tests/test_restart_record.py` (`test_a_new_record_holds_no_run`, `test_begin_records_a_running_run_with_a_random_hex_id`, `test_begin_while_a_run_is_running_is_refused_and_keeps_that_run`, `test_finish_records_the_result_and_its_time_and_frees_the_next_run`, `test_finished_at_is_the_clock_at_finish_in_utc_with_its_offset`, `test_the_default_clock_is_utc_and_parses_back`, `test_every_run_gets_a_distinct_id`, `test_finish_with_a_stale_id_changes_nothing`, `test_a_second_finish_of_the_same_run_changes_nothing`, `test_the_snapshot_and_the_stored_result_are_copies`, `test_the_lost_result_wording`, `test_restart_record_imports_only_the_standard_library`); `services/config/tests/test_docker_ctl.py` (`test_last_is_no_run_before_any_restart`, `test_last_needs_a_session`, `test_last_holds_the_finished_result_and_each_run_has_a_new_id`, `test_last_records_an_error_result_as_answered`, `test_a_refused_apply_leaves_the_record`, `test_last_is_running_during_the_restart_and_a_second_apply_is_refused`, `test_the_result_is_recorded_when_the_request_is_cut_off`, `test_a_restart_that_raises_is_recorded_as_lost_and_frees_the_next`)
- **OPS-CONFIG-33.** The config page judges Save and Restart by whether the restart
  finished, not by whether its one `POST /apply` got an answer. Once the save succeeds
  it removes any result panel from the page, so an earlier run's result never stands as
  this click's; a refused save leaves the page as it was and shows the refusal as Save
  does, every `{errors}` entry joined by `; ` (`Failed to save or restart` when the
  answer carries none; before issue #37 every refused save showed that text). It then reads
  `GET /apply/last` for the current `id` (when that read fails it sends no apply and
  says `The restart did not start; try Save and Restart again`) and sends
  `POST /apply`. An answer from the config service decides: a 200 is shown as
  OPS-CONFIG-19 says, any other status is `Failed to save or restart`. A lost answer is
  not a failure: no response at all (a restart on a Linux Docker host aborts the
  requests of a browser on that host with `ERR_NETWORK_CHANGED`), or a 502, 503, or 504
  whose body has no string `detail` (every 503 the config service itself sends carries
  one). The page then reads `GET /apply/last` every 2 seconds and shows the result of
  the first run whose `id` differs from the one read before, once it is `done`, exactly
  as an answered result. Each read of `GET /apply/last` is given up and aborted after 10
  seconds; a read given up that way, or otherwise lost, is retried. The wait ends with
  `The restart did not start; try Save and Restart again` when a read that answered
  still shows no new run 10 seconds or more after the wait began, with `The connection
  dropped during the restart and its result could not be read; check service health`
  when the config service refuses a read, and with `The connection dropped during the
  restart and no result arrived in time; check service health` once 750 seconds have
  passed, at the end of the first read that ends after that (so within 762 seconds:
  at most one more 2 second pause and one 10 second read), above the
  config service's own 720 second wait (OPS-CONFIG-28). Save and Restart stays
  disabled, reading `Restarting...`, while the page waits, and a wait ends with no
  further read and no message when the editor goes away. When the editor opens it reads
  `GET /apply/last` once: a `done` run's result is shown with no toast under the
  heading `Last restart, finished <local YYYY-MM-DD HH:MM>`, its `finished_at` in the
  viewer's timezone, never under "Restart Result", which only this click's own run
  gets; a `running` one is waited for the same way and shown under the same kind of
  heading (ending with `The restart that was running did not report a result; check
  service health` when no result comes); nothing is shown for `none`, a failed read, or
  a read that answers after the editor went away; and once a Save and Restart has been
  clicked, the read on open neither shows nor follows anything, so one run is never
  reported twice. Before issue #1433 any failure of the one request was `Failed to save
  or restart` and nothing could show the result afterward. \
  Enforced in: `frontend/src/lib/errors.ts` (`configSaveRefusalText`); `frontend/src/lib/configRestart.ts` (`answerWasLost`, `waitForRestart`, `readWithin`, `readOnOpen`, `LastRestartReadTimedOut`, `formatFinishedAt`, `lastRestartHeading`, `RESTART_RESULT_HEADING`, `RESTART_POLL_INTERVAL_MS`, `RESTART_NOT_STARTED_GRACE_MS`, `RESTART_WAIT_MS`, `RESTART_READ_TIMEOUT_MS`, `RESTART_NOT_STARTED_TEXT`, `RESTART_TIMED_OUT_TEXT`, `RESTART_UNREADABLE_TEXT`, `RESTART_FOLLOW_LOST_TEXT`); `frontend/src/api/config.ts` (`fetchLastRestart`); `frontend/src/pages/ConfigPage.tsx` (`handleSaveAndRestart`, `reportLostAnswer`, `awaitingRestart`, `clickStarted`, `setRestartPanel`) \
  Pinned by: `frontend/src/test/lib/configRestart.test.ts` (`answerWasLost (issue #1433)`, `waitForRestart (issue #1433)`, `readWithin and readOnOpen (issue #1433)`, `formatFinishedAt and lastRestartHeading (issue #1433)`); `frontend/src/test/pages/ConfigPage.test.tsx` (`ConfigPage Save and Restart outcome (issue #1433)`, `ConfigPage last restart on open (issue #1433)`); `frontend/src/test/api/config.test.tsx` (`fetchLastRestart reads GET /apply/last with the bearer token (issue #1433)`); `tests/e2e/test_config_playwright.py` (`test_config_save_and_restart_gated`)
- **OPS-CONFIG-34.** The config editor builds its form from the schema and fills it from
  the saved settings. When either read fails, it shows `Could not load the configuration
  schema.` or `Could not load the saved configuration.` with the server's reason, Retry,
  and Sign out, and renders no form, Save, or Save and Restart, so a save never writes a
  blank form over settings the page never read (issue #1320). An answer that is not the
  JSON the read expects (the web app's HTML page, a schema that is not a list, settings
  that are not an object) is such a failure. When a later refresh of either fails, the
  form stays and `Could not refresh ...` with Retry shows above it. \
  Enforced in: `frontend/src/pages/ConfigPage.tsx` (`ConfigEditor`) \
  Pinned by: `frontend/src/test/pages/pageLoadFailureForms.test.tsx` (`Retry loads the saved values, not the schema defaults`, `ConfigPage: settings answered with HTML show the alert and no Save`, `keeps the record on screen and says the refresh failed, with Retry`)
- **OPS-CONFIG-35.** A save through `PUT /settings`, and the first-boot bootstrap, judge
  `AUTH_METHOD` and the twelve `OIDC_*` settings as auth does (ADR 0016 phase 6, issue
  #37), through a copy, `app/oidc_rules.py`, on the value auth would
  run with once the file outranks the environment: the saved value, unless it is
  missing, `null`, or a string of white space only, which auth's config loader treats as
  unset, then the config service's own environment value, empty included (compose passes
  both services the same `.env` value), then auth's default. First, in every mode, the
  values auth's settings refuse to load, which stop auth from starting: an `AUTH_METHOD`
  other than `local`, `ldap`, or `oidc` (`AUTH_METHOD must be one of local, ldap,
  oidc`); an `OIDC_ID_TOKEN_ALGORITHM` other than the nine of IAM-OIDC-41
  (`OIDC_ID_TOKEN_ALGORITHM must be one of RS256, ...`); an `OIDC_REQUIRE_HTTPS` or
  `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN` that pydantic does not read as a boolean
  (`<KEY> must be true or false`; read as pydantic does: a JSON boolean, 0 or 1, or `1`,
  `0`, `true`, `false`, `yes`, `no`, `on`, `off`, `t`, `f`, `y`, `n` in any case, never
  trimmed); and any other `OIDC_*` value that is not a string (`<KEY> must be text`).
  Then, for a save only, and only when none of those is refused and the effective
  `AUTH_METHOD` is `oidc`, auth's `oidc_configuration_problems`, which leaves auth
  running with single sign-on unavailable: `OIDC_ISSUER` and `OIDC_REDIRECT_URI` an
  absolute https URL (http when `OIDC_REQUIRE_HTTPS` is false) with a host, printable
  ASCII, no user name or password, no query or fragment, no `..` path segment, and the
  redirect URI's path ending in `/oidc/callback` and holding only letters, digits, and
  `-._~/%`; `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_USERNAME_CLAIM`, and
  `OIDC_EMAIL_CLAIM` not blank; `OIDC_SCOPES` naming `openid`. Each refused setting
  is one message that starts with its key and never holds a value; a save answers 422
  `{"errors": [...]}` with them after OPS-CONFIG-23's and writes nothing, and the
  bootstrap logs them and writes nothing. The config page shows a refused save's
  messages, joined by `; `, as text in an alert above its Save buttons, which stays
  until the next edit or save, with a toast that says only that nothing was saved
  (before issue #37's review the joined messages were the toast, gone after four
  seconds). In local and LDAP modes the `OIDC_*` values
  are only type-checked, as auth only type-checks them. Two differences from auth, by
  decision: `OIDC_CA_CERT` names a path in the auth container, which the config service
  cannot see, so a path that is not a file there is reported only by auth's startup
  warning (IAM-OIDC-41's settings, `docs/ENV_VARS.md`); and the bootstrap leaves out
  the single sign-on check, since auth starts with those values and a bootstrapped copy
  ranks below the environment, so an `.env` in OIDC mode with an incomplete provider
  still bootstraps and its first save names what is missing. A saved file outranks the
  environment from then on (OPS-CONFIG-3): an operator who set `OIDC_*` in `.env` and
  then saves the page has saved those values too, since the editor shows the
  environment's values and sends them back (the client secret as `********`, resolved
  from the environment by OPS-CONFIG-11), so a later `.env` change to such a setting
  takes effect only where the saved value is blank. Before issue #37 the config service
  checked none of these values and its `AUTH_METHOD` dropdown offered only `local` and
  `ldap`. Every service but config renames the exact `config.json` keys `AUTH_SECRET_KEY`,
  `AUTH_ALGORITHM`, `AUTH_ACCESS_TOKEN_EXPIRE_MINUTES`, and
  `AUTH_REFRESH_TOKEN_EXPIRE_DAYS` to `SECRET_KEY`, `ALGORITHM`,
  `ACCESS_TOKEN_EXPIRE_MINUTES`, and `REFRESH_TOKEN_EXPIRE_DAYS`, then reads each key
  into the settings field of its lower-cased name (Python's `str.lower`, so a Kelvin
  sign reads as `k`), and the last key of a name wins, a `null` value included (the
  service then falls through to its environment or default; a blank or
  whitespace-only string is skipped); a save writes the keys the page sent before the hand-placed keys it
  carries over (OPS-CONFIG-12). A second spelling of a schema key is a key outside the
  schema that equals a schema key without case, or that equals one of those four
  renamed names without case (a hand-placed `auth_method` or `SECRET_KEY`). While the
  file holds one, a save answers 422 with one entry per such key, alone and in the
  file's order, `<SCHEMA_KEY> is also in config.json as <key>, a second spelling the
  config service refuses; remove <key> from <path> by hand`, where `<path>` is the
  config service's own path of the file (`CONFIG_FILE`, `/data/herd-config/config.json`
  in its container), and writes nothing, and `GET /settings` answers 409 with those
  entries joined by `; ` as its `detail` instead of values the services may not run
  with (before issue #37's review, a save then wrote the hand-placed key after the
  judged one, so a hand-placed `"oidc_require_https": "maybe"` stopped auth and a
  hand-placed `"auth_method": "oidc"` ran OIDC mode under a page that showed
  `local`). The key is refused by name, whatever its value, a blank one and a null one
  included. The rule is by name, so it also refuses second spellings no service reads
  in place of the schema key: a case variant of one of the
  four keys the services rename, such as `auth_secret_key` (the rename applies to the
  exact key only, and no field has that name). The first-boot bootstrap writes only schema
  keys, and only when there is no file, so it never meets one.
  `docs/TROUBLESHOOTING.md` says how to remove such a key. A second spelling in the
  environment's variable names is out of scope: compose passes the services only the
  upper-case names. \
  Enforced in: `services/config/app/oidc_rules.py` (`setting_refusals`, `oidc_setting_errors`, `effective_values`, `load_refusals`, `usability_refusals`, `read_boolean`, `_absolute_url_ok`, `_redirect_uri_ok`, `DEFAULTS`); `services/config/app/config_store.py` (`save_config`, `bootstrap_from_env`, `spelling_conflicts`, `SERVICE_KEY_RENAMES`); `services/config/app/main.py` (`get_settings`) \
  Pinned by: `services/config/tests/test_oidc_settings.py` (`test_the_rules_judge_exactly_auth_method_and_the_oidc_settings`, `test_the_save_refuses_exactly_what_auth_refuses`, `test_the_bootstrap_refuses_exactly_what_stops_auth_loading`, `test_the_table_reaches_every_verdict`, `test_only_the_ca_certificate_check_is_not_copied`, `test_no_message_holds_a_value`, `test_what_auth_runs_with_beside_a_second_spelling_and_the_save_names_each`, `test_the_renames_are_herd_commons_key_map`); `services/config/tests/test_oidc_settings_routes.py` (`test_a_save_is_refused_while_the_file_holds_a_second_spelling`, `test_the_editor_read_names_a_second_spelling_instead_of_hiding_it`, `test_every_second_spelling_is_named_in_the_files_order`, `test_removing_the_second_spelling_lets_the_read_and_the_save_through`, `test_every_case_variant_of_every_schema_key_is_a_second_spelling`, `test_the_name_the_services_rename_a_schema_key_to_is_a_second_spelling`, `test_keys_that_name_no_schema_setting_are_no_second_spelling`, `test_no_two_schema_keys_share_a_name`, `test_a_complete_oidc_save_writes_every_value_and_reads_back_masked`, `test_a_masked_client_secret_keeps_the_saved_one`, `test_a_masked_client_secret_resolves_from_the_environment`, `test_a_masked_client_secret_with_no_source_is_refused_in_oidc_mode`, `test_an_incomplete_oidc_save_names_every_setting_and_writes_nothing`, `test_a_refused_setting_answer_never_holds_the_secret`, `test_local_and_ldap_saves_never_consult_the_oidc_settings`, `test_a_value_auth_cannot_start_with_is_refused_in_every_mode`, `test_a_blank_saved_value_is_judged_by_the_environment_value`, `test_a_config_file_from_before_the_oidc_group_still_loads_and_saves`, `test_bootstrap_copies_an_incomplete_oidc_configuration`, `test_bootstrap_copies_a_complete_oidc_configuration`, `test_bootstrap_with_a_value_auth_cannot_start_with_writes_nothing`); `frontend/src/test/pages/ConfigPageOidc.test.tsx` (`names every refused setting above the buttons, where it stays, when the save is refused`, `renders a refusal that looks like markup as text`, `clears the refusal when a setting is edited`, `clears the refusal on the next save, and shows the new one if that is refused too`, `clears the refusal when the next save fails another way, which a toast reports`, `clears the refusal when Save and Restart saves`, `names the refused settings on Save and Restart too, and restarts nothing`, `shows the config service's reason, and no form, when the read names a second spelling`, `configSaveRefusalText (OPS-CONFIG-35)`); `frontend/src/test/pages/ConfigPage.test.tsx` (`fails without an apply when the save is refused, names the settings, and leaves the earlier run's labelled panel`, `fails with %s, and no apply, when the save fails without a refusal list`); `tests/e2e/test_config_playwright.py` (`test_config_oidc_group_saves_inert_values_and_refuses_an_incomplete_oidc_choice`)

- **OPS-CONFIG-36.** A save through `PUT /settings`, and the first-boot bootstrap,
  refuse a value for a schema setting that a service reading that setting cannot start
  with (issue #1752), for every schema key, judged against every service that reads it.
  `AUTH_SECRET_KEY` and `AUTH_ALGORITHM` are OPS-CONFIG-23's, `AUTH_METHOD` and the
  `OIDC_*` settings OPS-CONFIG-35's; every other setting's rule is declared by its
  schema field and judged with pydantic, the library the services' settings validate
  with, in the same version. A `number` field is a whole number, read as an `int`
  field reads it (an integer, a JSON boolean, a float with no fraction, or text such as
  ` 12 `, `1_000`, or `3.0`; never `1.5`, `1e3`, or a list), within the field's `min`
  and `max` where the schema sets them (`AI_GENERATE_MAX_REPAIRS` 0 to 5,
  `AI_RESOLVER_CANDIDATES_PER_TEMPLATE` 1 to 50, `AI_RESOLVER_MAX_SEARCH_STEPS` at
  least 1): `<KEY> must be a whole number`, with ` from <min> to <max>`, ` of at least
  <min>`, or ` of at most <max>`. A `dropdown` of `true` and `false` is read as a `bool`
  field reads it (OPS-CONFIG-35's spellings): `<KEY> must be true or false`. Any other
  `dropdown` is exactly one of its options: `<KEY> must be one of <options>`. Every
  other field is text, a JSON string: `<KEY> must be text`. By decision, a save refuses a
  `LOG_LEVEL`, a text field to the services, unless its upper-case form names a level in
  Python's `logging` module (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`, `NOTSET`,
  `WARN`, `FATAL`): the services read any other text, then run at `INFO` without a word
  (`verbose`) or stop at start (`basic_format`, `_styles`), and a setting the page
  shows must be the one they use. The message is `LOG_LEVEL must be a logging level
  name in any case: DEBUG, INFO, WARNING, ERROR, CRITICAL, NOTSET, WARN, or FATAL`. The
  bootstrap refuses only a value some service cannot start with: its copy ranks below
  the environment (OPS-SET-2), which the services read in its place, so it refuses a
  `LOG_LEVEL` that is not text or whose upper-case form names something in `logging`
  that is not a level number (`BASIC_FORMAT`, `_STYLES`), with the same message, and
  copies one such as `verbose`, the services then running at `INFO`; the first save
  that sends it back is refused. That is the one difference between the save's rules
  and the bootstrap's (`tolerated_at_start`, marked on `LOG_LEVEL`'s rule only). A
  value that is missing, `null`, or white space only is not judged, since the services
  read the environment in its place (OPS-SET-4); whether a required setting may be
  unset is OPS-CONFIG-12's. Clamps a service applies after loading (the LDAP sync
  interval's 60-second floor) are not refusals. Each refusal is one message that starts
  with its key, says what is allowed, and never holds the value; a save answers 422
  `{"errors": [...]}` with them, in schema order, after OPS-CONFIG-35's, and writes
  nothing, the bootstrap marker included; the bootstrap logs them and writes nothing.
  A `config.json` from before issue #1752 may hold such a value: the editor shows it
  and a save that sends it back is refused naming it, and a secret sent back as
  `********` is judged as the stored value it resolves to (OPS-CONFIG-11), so a refused
  stored secret must be typed anew. The schema carries each `min` and `max`, and the
  page's number inputs take them with a step of 1. A dropdown shows a stored value
  its options do not list (a `LOG_LEVEL` of `debug` or `WARN`, which the save accepts,
  or a value from before this rule) as itself, an extra option for the field's current
  value only, so a save sends it unchanged unless another option is picked, and the
  page can send no unlisted value it did not read; the page shows a refusal as
  OPS-CONFIG-35 describes. The rule's own type, options, and bounds are held equal to
  every reading service's settings field, and the save's verdict equal to whether each
  of those services starts with the value, by loading their own settings in a
  subprocess on a table of values for every schema key. Every environment the project
  ships (`.env.example` as `make init` fills it, only the required keys, the `.env`
  each workflow writes, and every other compose file layered on the `make up` files)
  bootstraps, and its first save, the page's read sent straight back, is accepted. \
  Enforced in: `services/config/app/setting_rules.py` (`value_errors`, `value_accepted`, `_log_level_starts`, `rule_for`, `RULES`, `Rule`, `JUDGED_ELSEWHERE`, `LOG_LEVEL_NAMES`); `services/config/app/config_store.py` (`setting_problems`, `save_config`, `bootstrap_from_env`); `services/config/app/config_schema.py` (`CONFIG_SCHEMA`); `frontend/src/pages/ConfigPage.tsx` (`FieldInput`) \
  Pinned by: `services/config/tests/test_setting_rules.py` (`test_the_readers_are_every_service_that_imports_herd_common`, `test_every_schema_key_is_read_by_some_service`, `test_each_fields_rule_is_what_every_reader_declares`, `test_the_rules_judge_every_key_another_module_does_not`, `test_the_number_bounds_are_on_the_schema_for_the_page`, `test_the_save_refuses_exactly_what_a_reader_cannot_start_with`, `test_the_bootstrap_refuses_exactly_what_a_reader_cannot_start_with`, `test_the_bootstrap_and_the_save_differ_only_where_a_rule_is_tolerated_at_start`, `test_the_flag_not_the_kind_decides_the_start_rule`, `test_the_table_reaches_both_verdicts_for_every_key`, `test_the_table_has_rows_for_every_key`, `test_a_required_key_is_refused_unset`, `test_each_rule_names_what_is_allowed`, `test_no_message_holds_the_value`, `test_the_log_level_names_are_loggings`); `services/config/tests/test_setting_rules_routes.py` (`test_a_value_a_service_cannot_start_with_is_refused_and_nothing_is_written`, `test_the_refusal_never_holds_the_value`, `test_every_refused_setting_is_named_after_the_required_and_auth_messages`, `test_values_every_service_starts_with_save_and_read_back`, `test_a_stored_refused_value_the_editor_sends_back_is_refused_until_changed`, `test_a_masked_secret_resolving_to_a_stored_refused_value_is_refused`, `test_bootstrap_with_a_value_a_service_cannot_start_with_writes_nothing`, `test_bootstrap_with_values_every_service_starts_with_writes`, `test_bootstrap_copies_a_log_level_the_services_start_with_and_the_save_refuses_it`, `test_save_config_judges_the_value_rules_too`); `services/config/tests/test_shipped_settings.py` (`test_a_shipped_environment_bootstraps_and_its_first_save_is_accepted`, `test_every_schema_setting_a_service_receives_passes_the_saves_rules`, `test_every_overlay_is_a_scenario`, `test_the_overlays_settings_are_judged`, `test_the_renderer_reads_compose_substitutions`); `frontend/src/test/pages/ConfigPageNumbers.test.tsx` (`ConfigPage number settings (issue #1752)`); `frontend/src/test/pages/ConfigPageStoredOption.test.tsx` (`ConfigPage dropdown with a stored value it does not list (issue #1752)`); `tests/e2e/test_config_playwright.py` (`test_config_refuses_a_number_past_its_bound_and_saves_nothing`)

- **OPS-CONFIG-37.** The database credentials are set in `.env` only (issue #1755, by
  decision): the schema has no `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, or
  `DATABASE_URL`, so the page neither shows nor saves them, a save naming one is
  OPS-CONFIG-12's `Unknown settings` 422, the first-boot bootstrap neither needs nor
  copies them (the required settings are `AUTH_SECRET_KEY` and `INTERNAL_API_TOKEN`),
  and no compose file gives the config container any of them. Under compose every
  database service connects with the `DATABASE_URL` `docker-compose.yml` builds from the
  three `POSTGRES_*` values in `.env`, which outranks a URL derived from the file
  (OPS-SET-6); a service with no `DATABASE_URL` in its environment still derives one
  from the file's `POSTGRES_*` values (OPS-SET-5). A `config.json` saved before then
  may hold them: they are not shown, and a save carries them over unchanged with the
  file's other keys outside the schema (OPS-CONFIG-12). A key outside the schema whose
  lower-cased name is `database_url` is refused like a second spelling
  (OPS-CONFIG-35), whatever its value, a blank or null one included: `GET /settings`
  answers 409 and a save 422 with `DATABASE_URL is in config.json as <key>, which the
  config service refuses: the database connection is set in .env only; remove <key>
  from <path> by hand`, so a save never carries it over; a key that only contains that
  name (`old_database_url`, `DATABASE_URLS`) is carried over. Before issue #1755 the page
  offered the three `POSTGRES_*` settings as required and a save stored them, though
  no service connected with them under compose, and a hand-placed `database_url` was
  carried over by every save and outranked compose's `DATABASE_URL`. \
  Enforced in: `services/config/app/config_schema.py` (`CONFIG_SCHEMA`, `REQUIRED_KEYS`); `services/config/app/config_store.py` (`spelling_conflicts`); `docker-compose.yml` (`config`) \
  Pinned by: `services/config/tests/test_database_settings.py` (`test_the_schema_offers_no_database_setting`, `test_a_save_naming_a_database_setting_is_refused_and_writes_nothing`, `test_a_file_from_before_keeps_its_database_values_unshown_and_unchanged`, `test_the_bootstrap_needs_and_copies_no_database_setting`, `test_a_hand_placed_database_url_is_refused_by_the_read_and_every_save`, `test_a_key_that_only_contains_database_url_is_carried_over`, `test_removing_the_database_url_lets_the_save_through`, `test_the_refusal_never_holds_the_url`, `test_every_database_service_is_found`, `test_under_compose_every_service_connects_with_the_url_built_from_dot_env`, `test_outside_compose_a_service_derives_the_url_from_the_files_database_values`, `test_no_compose_file_hands_the_config_service_a_database_credential`); `tests/unit/test_compose_settings_wiring.py` (`test_every_database_service_connects_with_the_url_compose_builds_from_dot_env`)

- **OPS-CONFIG-38.** A `config.json` key the services read into the settings field of
  its own name is refused by the config page unless it is a schema key (issue #1801, by
  decision). Every service but
  config reads each key of the file into the settings field of its lower-cased name
  (OPS-CONFIG-35, OPS-SET-5), so a key placed there by hand whose name is a field the page
  does not offer, such as `DB_POOL_SIZE`, `db_schema`, or `SECRETS_SERVICE_URL`, with a
  value that is neither null nor blank (an empty or all-space string, which the loader
  skips), sets that field in every service that has it: in place of the environment's
  value once a save has made the file outrank the environment (OPS-SET-1), and, while
  the bootstrap marker exists, only where the environment leaves the field unset
  (OPS-SET-2). The page neither shows nor judges such a key: before
  issue #1801 `GET /settings` hid it and every save carried it over, so a value the field
  refuses stopped the service at its next start with an error naming a setting the page
  does not show, and any other value ran unseen. A key outside the schema whose
  lower-cased name (Python's `str.lower`) is the name of a field of any reading service's
  `Settings` is refused by name, whatever its value, a blank or null one included: a
  second spelling of a schema key and a `database_url` key keep their own messages
  (OPS-CONFIG-35, OPS-CONFIG-37); every other such key is named as `<key> is in
  config.json, which the config service refuses: the services read it as their <field>
  setting, which the config page does not offer; remove <key> from <path> by hand`,
  where `<field>` is the lower-cased name and `<path>` the config service's own path of
  the file. While the file holds one, `GET /settings` answers 409 with one entry for
  each key this rule, OPS-CONFIG-35, or OPS-CONFIG-37 refuses, in the file's order,
  joined by `; ` as its `detail`, and a save answers 422
  `{"errors": [...]}` with them, alone, and writes nothing, the bootstrap marker
  included; the page shows either as OPS-CONFIG-35 describes. A body that names such a
  key is OPS-CONFIG-12's `Unknown settings` 422, checked first. `POST /apply` writes no
  file and does not check the file's keys; the page's Save and Restart saves first and
  stops on the refusal (OPS-CONFIG-19, OPS-CONFIG-35). A key that names no field
  (`POSTGRES_USER`, `old_database_url`, `DB_POOL_SIZES`, `db_pool_size` with a space) is
  carried over by a save as before (OPS-CONFIG-12); no settings field is read from it
  (the three `POSTGRES_*` keys still derive a `DATABASE_URL` where the environment has
  none, OPS-SET-5).
  The config service imports neither `herd_common` nor the services, so the field names
  are a copy, `SERVICE_SETTING_FIELDS`, held equal to the union of every reading
  service's `Settings` field names by loading each in a subprocess; the same test
  shows, for every field of every reading service, that a file holding its name in
  upper case, with no bootstrap marker beside it, stops that service naming the field
  or sets the field to the file's value, and that a file holding the tested keys that
  name no field loads the same settings as one without them, with compose's
  `DATABASE_URL` in the environment. `docs/TROUBLESHOOTING.md` says how to remove such a
  key. \
  Enforced in: `services/config/app/service_settings.py` (`SERVICE_SETTING_FIELDS`); `services/config/app/config_store.py` (`refused_file_keys`, `save_config`); `services/config/app/main.py` (`get_settings`) \
  Pinned by: `services/config/tests/test_service_setting_fields.py` (`test_the_table_is_every_readers_settings_fields`, `test_every_field_is_read_by_its_lower_cased_name`, `test_a_hand_placed_field_name_is_read_by_every_service_that_has_the_field`, `test_keys_that_name_no_field_change_no_service`, `test_every_field_name_in_any_case_is_refused_with_its_own_message`, `test_a_key_that_names_no_field_is_not_refused`, `test_every_schema_key_as_written_is_not_refused`, `test_the_refusal_is_by_name_whatever_the_value`, `test_no_message_holds_the_value`, `test_every_refused_key_is_named_in_the_files_order_across_the_classes`, `test_save_config_writes_nothing_while_the_file_holds_a_field_name`, `test_the_read_and_the_save_refuse_a_file_holding_any_field_name`, `test_every_refused_key_is_named_on_the_read_and_the_save`, `test_a_body_naming_a_field_is_refused_as_unknown_first`, `test_removing_the_key_lets_the_read_and_the_save_through`, `test_keys_that_name_no_field_are_carried_over_by_a_save`)
- **OPS-CONFIG-39.** The config password a stack signs in with follows that stack. A
  stored record stands when a person chose its password, on the page or through
  `CONFIG_ADMIN_PASSWORD`, and it then stays whatever the variable says later, until the
  password is changed (OPS-CONFIG-8) or the file is removed. Two records do not stand:
  one that holds the development default (the value `docker-compose.override.yml`
  passes when the variable is not set), unless the environment passes that value now;
  and a generated one nobody has changed (`password_changed` is the JSON `false`), once
  the variable is set to anything but the development default. The development default
  takes no record's place: it is stored only when there is no file, so a generated
  password signs in, and keeps the write surface locked (OPS-CONFIG-9), on a stack that
  passes the default too. A record that does not stand counts as a missing file: the
  service stores what OPS-CONFIG-5 says for a first use, which ends every session
  opened with the old record (OPS-CONFIG-40), and logs one WARNING of fixed text
  (`Config sign-in reset: ...`) that says whether the variable or a generated password
  signs in now and holds no value. This happens when the service starts, and on the
  next read when a file is put there while it runs. The record is judged by its hash
  and its flag alone; `config.json` plays no part. A record whose hash bcrypt cannot read
  stands, and signs nobody in (OPS-CONFIG-7). When the replacement cannot be stored,
  login answers what it answers with no file: 503 for a directory that cannot be written
  (OPS-CONFIG-29), 401 for a variable that is not UTF-8 (OPS-CONFIG-5), and the file is
  left as it is. One process writes the file at a time (an advisory lock on the data
  directory) and replaces it in
  one step, so of several containers starting at once on one volume one stores and logs
  a generated password and the others take it, and a stop in the middle leaves the old
  record or the new one, whole. A new file has mode 600, for the service's user alone; a
  replaced one keeps its mode. The service compares a stored hash with the development
  default once and keeps the answer until it compares another, since `GET /status` reads
  the record for anyone. \
  Enforced in: `services/config/app/config_store.py` (`load_auth`, `_settle_auth`, `_record_stands`, `settle_stored_record`, `_auth_file_lock`, `_save_auth`, `DEVELOPMENT_DEFAULT`, `SIGN_IN_RESET_LOGS`); `services/config/app/main.py` (`lifespan`) \
  Pinned by: `services/config/tests/test_stored_record.py` (`test_the_stored_record_by_the_environment`, `test_starts_in_turn_over_one_volume`, `test_a_generated_password_stays_where_the_default_is_passed`, `test_only_the_exact_default_in_the_environment_passes_it`, `test_a_password_chosen_on_the_page_survives_every_later_start`, `test_a_record_with_no_usable_hash_is_left_for_the_operator`, `test_a_record_that_does_not_stand_signs_nobody_in_on_a_read_only_directory`, `test_a_replacement_is_logged_once_and_quotes_nothing`, `test_each_stored_hash_is_compared_with_the_default_once`, `test_two_judgments_at_once_each_answer_for_their_own_hash`, `test_a_record_put_there_while_the_service_runs_is_judged_on_the_next_read`, `test_a_start_that_waited_for_another_takes_the_record_it_stored`, `test_processes_starting_at_once_store_and_log_one_generated_value`, `test_a_directory_that_cannot_be_locked_still_takes_the_record`, `test_a_new_record_is_for_the_services_user_alone_and_a_replaced_one_keeps_its_mode`, `test_the_record_is_on_disk_before_it_takes_the_files_place`, `test_a_start_stopped_before_the_record_is_replaced_leaves_the_next_one_whole`); `tests/unit/test_config_development_default.py` (`test_the_store_and_the_dev_override_name_the_same_default`, `test_the_base_compose_file_passes_no_default`)
- **OPS-CONFIG-40.** A config session belongs to the stored password record it was
  opened with, and ends when that record is replaced: by a password change, the same
  password set again included, by OPS-CONFIG-39, or by removing the file. Every route
  that needs a session holds the token against the stored record on each request and
  answers 401 `This session has ended; sign in again` when they differ, with and without
  `CONFIG_SESSION_SECRET` and across a restart. `POST /change-password` answers
  `{message, token}`: the session that made the change goes on with that token, and the
  page stores it. The token carries a digest of the stored hash keyed with the session
  secret, never the hash; a token that carries none has ended. While the auth file cannot
  be read, or is not an object, those routes answer OPS-CONFIG-7's 503. A sign-in answers
  for the record it checked the password against. Of two changes made at once the second
  finds the first one's record, and its session has ended. \
  Enforced in: `services/config/app/auth.py` (`create_session_token`, `session_holds`, `require_config_session`, `SESSION_ENDED_DETAIL`); `services/config/app/config_store.py` (`store_chosen_record`, `SessionEnded`, `signed_in_record`); `services/config/app/main.py` (`login`, `change_password_endpoint`); `frontend/src/api/config.ts` (`useChangeConfigPassword`) \
  Pinned by: `services/config/tests/test_stored_record.py` (`test_a_password_change_ends_every_other_session_and_the_changer_goes_on`, `test_setting_the_same_password_again_ends_the_other_sessions_too`, `test_a_replaced_or_removed_record_ends_its_sessions`, `test_a_token_that_names_no_record_opens_nothing`, `test_a_token_that_does_not_verify_never_reaches_the_file`, `test_a_record_with_no_hash_holds_no_session`, `test_the_token_holds_nothing_of_the_stored_hash`, `test_of_two_changes_the_second_session_meets_the_first_ones_record`, `test_a_login_answers_for_the_record_it_checked`); `services/config/tests/test_config.py` (`test_every_route_fails_closed_on_an_unreadable_auth_file`); `tests/integration/test_config_sessions.py` (`test_a_password_change_ends_the_other_sessions_and_answers_one_that_goes_on`); `frontend/src/test/pages/ConfigPagePasswordStep.test.tsx` (`asks for a new password first, after %s`)

**Out of scope.** The superadmin seed that reads `SUPERADMIN_*` (`identity-and-access.md`,
IAM-BOOT-1 to IAM-BOOT-5); the meaning of each field (each area's Configuration section).

### 8.7 Schema lifecycle

**What it does.** A brand-new database gets its tables at first boot and is stamped so
later migrations apply cleanly; an existing, migration-managed schema never gets
`create_all`. Since issue #1349 each service brings a managed schema to its build's
Alembic head at start, before it answers any request, and refuses to start on a schema
a newer build migrated; with `DB_MIGRATE_ON_START` off it only says in its log what an
operator must run.

**Surfaces.** `services/common/herd_common/schema_init.py` and
`services/common/herd_common/consumer_schema_gate.py`, called from each database
service's lifespan; each service's `migrations/env.py`; `infra/postgres/init.sql`; the
upgrade in
[OPERATIONS.md](../OPERATIONS.md) (Upgrade path).

**Rules.**

- **OPS-SCHEMA-1.** The schema is classified from its state before anything is created:
  a schema with an `alembic_version` stamp is managed whatever tables it has; with no
  stamp, no model tables means fresh and some model tables means legacy. \
  Enforced in: `services/common/herd_common/schema_init.py` (`decide_schema_action`, `_inspect_state`) \
  Pinned by: `services/common/tests/test_schema_init.py` (`test_decide_fresh_stamps`, `test_decide_legacy_unstamped`, `test_decide_already_managed_when_stamped`)
- **OPS-SCHEMA-2.** A fresh schema gets every model table and is stamped at the
  migration head; a chain with no revisions leaves it unstamped, with a warning. \
  Enforced in: `services/common/herd_common/schema_init.py` (`create_all_and_stamp`, `_stamp_head`) \
  Pinned by: `services/common/tests/test_schema_init.py` (`test_fresh_schema_stamps_head`, `test_fresh_schema_without_revisions_is_left_unstamped`); `tests/integration/test_schema_heads_after_start.py` (`test_the_compose_file_names_every_service_with_a_migration_chain`, `test_each_schema_is_stamped_at_its_chains_head_after_start`); `services/acl/tests/test_schema_start_as_deployed.py` (`test_a_fresh_database_gets_the_grants_table_in_the_acl_schema_stamped_at_the_head`); `services/user-profile/tests/test_schema_at_start.py` (`test_a_start_on_an_empty_database_creates_the_table_and_stamps_the_chain_head`); `services/secrets/tests/test_schema_at_start.py` (`test_a_start_on_an_empty_database_builds_the_schema_and_the_key_ring`)
- **OPS-SCHEMA-3.** A managed schema gets no table from `create_all` and no stamp from it
  at boot; its new tables appear only through its Alembic chain, run at start
  (OPS-SCHEMA-11) or by `make migrate`. By decision; issue #419. \
  Enforced in: `services/common/herd_common/schema_init.py` (`create_all_and_stamp`) \
  Pinned by: `services/common/tests/test_schema_init.py` (`test_already_stamped_schema_is_untouched`, `test_stamped_schema_gets_no_ghost_tables`, `test_upgrade_in_place_unguarded_migration_applies_cleanly`)
- **OPS-SCHEMA-4.** A legacy schema still gets missing tables created, is not stamped,
  and logs a warning that `make migrate` will fail and the volume must be recreated. \
  Enforced in: `services/common/herd_common/schema_init.py` (`create_all_and_stamp`) \
  Pinned by: `services/common/tests/test_schema_init.py` (`test_legacy_unstamped_tables_warn_and_do_not_stamp`, `test_legacy_volume_still_gets_new_tables`)
- **OPS-SCHEMA-5.** On a managed schema the boot logs one advisory warning when the stamp
  is behind the head (naming both and `make migrate`) or not in this build's chain (an
  image rollback), these two only with `DB_MIGRATE_ON_START` off (on, the first is
  upgraded, OPS-SCHEMA-11, and the second refused, OPS-SCHEMA-13), when the stamp is at
  the head but model tables are
  missing (a missing migration), or when the stamp exists with no model table at all; a
  managed schema at the head with every table logs nothing. \
  Enforced in: `services/common/herd_common/schema_init.py` (`_log_managed_schema_drift`) \
  Pinned by: `services/common/tests/test_schema_init.py` (`test_upgrade_in_place_unguarded_migration_applies_cleanly`, `test_stamp_ahead_of_build_head_warns_rollback`, `test_stamped_at_head_missing_table_warns_missing_migration`, `test_stamped_empty_schema_warns_stamp_mismatch`, `test_managed_steady_state_is_quiet`)
- **OPS-SCHEMA-6.** The drift check never blocks boot: with `DB_MIGRATE_ON_START` off an
  unreadable migration directory is a warning (on, it is OPS-SCHEMA-13's refusal), and the
  missing tables are still reported to the caller. \
  Enforced in: `services/common/herd_common/schema_init.py` (`_log_managed_schema_drift`, `SchemaInitOutcome`) \
  Pinned by: `services/common/tests/test_schema_init.py` (`test_managed_path_survives_broken_script_location`, `test_broken_script_location_still_surfaces_missing_tables`, `test_managed_missing_tables_surfaced_in_outcome`)
- **OPS-SCHEMA-7.** When a managed schema lacks model tables, an event consumer's start is
  deferred: the rest of the service starts, a poll every 5 seconds re-checks the tables
  (warning every 60 seconds, retrying a failed check), and the consumer start runs as soon
  as the tables exist, with no restart. A failed check's retry line names the exception
  class only. The service's start reports whether every consumer it starts is running
  (issue #1592), and the gate's line after the deferred start says what happened: `Service
  '<service>': schema is ready; deferred NATS consumer started.` only when it is; when it
  is not, after the start's own warning, `Service '<service>': schema is ready; the
  deferred NATS consumer start ran but did not start every consumer (the warning above
  names those not running).` For notifications and integration that start leaves the
  consumers not running to the runtime's background retry (OPS-NATS-16), which logs its
  own started line once they run; the gate starts no retry of its own. A start that
  raises ends the poll with `Background task
  <service> consumer schema gate ended with <class>` (`background_tasks.log_task_crash`,
  the class name only; shutdown after it is OPS-SCHEMA-8), and a start cancelled at
  shutdown logs nothing more. \
  Enforced in: `services/common/herd_common/consumer_schema_gate.py` (`start_consumer_when_schema_ready`); `services/common/herd_common/schema_init.py` (`missing_model_tables`); `services/execution/app/main.py` (`_start_consumer_and_streams`); `services/execution/app/services/nats_consumer.py` (`start_nats_consumer`); `services/integration/app/services/nats_consumer.py` (`start_nats_consumer`); `services/notifications/app/services/nats_consumer.py` (`start_nats_consumer`) \
  Pinned by: `services/common/tests/test_consumer_schema_gate.py` (`test_managed_schema_with_no_drift_starts_immediately`, `test_fresh_and_legacy_outcomes_never_gate`, `test_gated_defers_then_starts_when_table_appears`, `test_gated_warns_periodically_while_waiting`, `test_readiness_check_failure_is_retried`, `test_a_deferred_start_that_did_not_start_every_consumer_never_logs_started`, `test_a_deferred_start_that_raised_logs_the_class_only_and_never_started`, `test_a_deferred_start_cancelled_at_shutdown_logs_nothing_after_the_deferral`, `test_the_ungated_start_logs_nothing_of_the_gates_own`); `services/common/tests/test_schema_init.py` (`test_missing_model_tables_recheck_clears_when_table_appears`); `services/execution/tests/test_nats_connect_real_client.py` (`test_a_deferred_start_with_the_broker_down_never_logs_started`); `services/integration/tests/test_nats_connect_real_client.py` (`test_a_deferred_start_with_the_broker_down_never_logs_started`); `services/notifications/tests/test_nats_connect_real_client.py` (`test_a_deferred_start_with_the_broker_down_never_logs_started`); `services/execution/tests/test_main.py` (`test_consumer_step_reports_what_the_consumer_start_reported`); `services/integration/tests/test_nats_consumer_lifecycle.py` (`test_start_nats_consumer_reports_whether_both_consumers_run`); `services/notifications/tests/test_nats_consumer.py` (`test_start_nats_consumer_reports_whether_both_consumers_run`)
- **OPS-SCHEMA-8.** Shutdown cancels a pending gate and waits for at most one in-flight
  readiness query to close its connection. A gate whose deferred start raised does not
  end shutdown there: the stop logs `Background task <service> consumer schema gate had
  ended with <class>; shutdown continues` (`background_tasks.await_stopped_task`, the
  class name only) and returns, so the service's `stop_nats_consumer` still runs. \
  Enforced in: `services/common/herd_common/consumer_schema_gate.py` (`stop_consumer_schema_gate`); `services/common/herd_common/background_tasks.py` (`await_stopped_task`) \
  Pinned by: `services/common/tests/test_consumer_schema_gate.py` (`test_stop_cancels_pending_gate`, `test_stop_is_noop_when_never_gated`, `test_cancel_mid_query_does_not_leak_the_connection`, `test_stop_after_a_deferred_start_that_raised_returns_and_logs_the_class_only`); `services/execution/tests/test_main.py` (`test_shutdown_after_a_deferred_start_that_raised_still_stops_the_consumer`); `services/notifications/tests/test_nats_consumer.py` (`test_shutdown_after_a_deferred_start_that_raised_still_stops_the_consumer`); `services/integration/tests/test_nats_consumer_lifecycle.py` (`test_shutdown_after_a_deferred_start_that_raised_still_stops_the_consumer`)
- **OPS-SCHEMA-9.** Service schemas are created by `infra/postgres/init.sql`, which runs
  only on an empty data volume. Its list is the eleven schemas of v0.1.0 to v0.9.0: a
  service added later creates its own schema at start and adds no line here, so an
  existing volume needs neither a recreate nor a hand-made schema (OPS-SCHEMA-17). The file names no role and no
  database: it runs as `POSTGRES_USER` connected to `POSTGRES_DB`, that role owns the
  schemas it creates, and the database search path is set through
  `current_database()`, so any `POSTGRES_USER` and `POSTGRES_DB` initialize (issue
  #1325). That the file runs only on an empty data volume is the postgres image's
  entrypoint behavior; no HERD test exercises it. The tests pin the file's text and,
  against a running stack, that it ran to its last statement. \
  Enforced in: `infra/postgres/init.sql` (`CREATE SCHEMA`, `current_database`) \
  Pinned by: `tests/unit/test_postgres_init.py` (`test_init_files_name_no_role_or_database`, `test_init_sql_still_creates_every_service_schema_and_sets_the_search_path`); `tests/integration/test_postgres_init_applied.py` (`test_init_script_set_the_database_search_path`, `test_init_script_schemas_exist_and_belong_to_the_connected_user`)
- **OPS-SCHEMA-10.** A fresh install (OPS-SCHEMA-2, the models through `create_all`)
  and an install upgraded in place (`make migrate`, the service's chain) hold the same
  schema: for every service with a migration chain, `alembic upgrade head` from an
  empty schema succeeds on a chain with one head, and the result matches what the
  models build in tables (comment, and persistence: permanent or unlogged), columns
  (type, nullability, default, identity, generated, collation, comment),
  constraints of every kind (definition and comment), indexes (with expressions and
  partial-index predicates, and comment), enum labels in order, domains (base type,
  NOT NULL, default, and named constraints), sequences (data type, start,
  increment, minimum, maximum, cache, cycle), views, functions, and triggers, in
  every schema of the database, so an object a chain puts in another schema is a
  difference too. Column order is not compared, nor is anything the suite's module
  docstring lists as a limit. The differences kept are listed, each with the exact
  detail it waives and its reason, in
  `services/common/tests/_migration_parity.py` (`ALLOWED_DIFFERENCES`): the order of
  the `reservationstatus` labels, and six enum types a downgrade to base leaves
  behind. The models are the target: the drift found in 2026-11 (index and constraint
  names, chain-only server defaults, nullability, two indexes no query used, an
  orphaned enum type, and `reservation_fork`'s uniqueness built as a constraint plus
  an index) is removed by one revision per chain, each written to change nothing on a
  schema the models built; `devices.template_id` stays nullable, with a warning in the
  migration log, while a device without a template remains. Issue #1348. \
  Enforced in: `services/acl/migrations/versions/0002_converge_on_model_schema.py` (`upgrade`); `services/ai-orchestrator/migrations/versions/0006_converge_on_model_schema.py` (`upgrade`); `services/auth/migrations/versions/0012_converge_on_model_schema.py` (`upgrade`); `services/cabling/migrations/versions/0014_converge_on_model_schema.py` (`upgrade`); `services/execution/migrations/versions/0023_converge_on_model_schema.py` (`upgrade`); `services/integration/migrations/versions/0004_converge_on_model_schema.py` (`upgrade`); `services/inventory/migrations/versions/0025_converge_on_model_schema.py` (`upgrade`, `template_id left nullable`); `services/notifications/migrations/versions/0004_converge_on_model_schema.py` (`upgrade`); `services/reservations/migrations/versions/0021_converge_on_model_schema.py` (`upgrade`); `services/secrets/migrations/versions/0002_converge_on_model_schema.py` (`upgrade`); `services/user-profile/migrations/versions/0002_converge_on_model_schema.py` (`upgrade`) \
  Pinned by: `services/common/tests/test_migration_model_parity_live_pg.py` (`test_migration_chain_builds_the_model_schema`); `services/common/tests/test_migration_parity.py` (`test_every_service_that_owns_tables_is_discovered`, `test_the_live_suite_is_parametrized_over_the_discovery`, `test_chain_has_one_head_and_walks_every_file_to_its_base`, `test_every_allowlist_entry_is_exact_and_explained`, `test_evaluate_reports_a_difference_the_allowlist_does_not_name`, `test_evaluate_reports_an_entry_that_matched_nothing`, `test_an_entry_whose_detail_differs_waives_nothing_and_is_unused`)

- **OPS-SCHEMA-11.** With `DB_MIGRATE_ON_START` on (the default), a schema stamped at a
  revision of this build's chain other than its head, holding model tables, is upgraded
  to the head with `alembic upgrade head` through the service's own `migrations/env.py`
  (in a worker thread, with no ini file) before `create_all_and_stamp` returns, so
  before the lifespan goes on and uvicorn answers any request, `/health`, the compose
  healthcheck's probe, included. The log names both revisions before and after. A
  schema at the head takes no lock and runs no upgrade; a fresh or legacy schema takes
  OPS-SCHEMA-2 or OPS-SCHEMA-4 whatever the setting; a stamp with no model table present
  is only reported (OPS-SCHEMA-5), by decision. Each of the eleven database services
  awaits the call before its lifespan's first `yield`, passing
  `schema=settings.db_schema`, `migrate=settings.db_migrate_on_start`, and its own name;
  the app its image serves (`app` in `app/main.py`, which uvicorn starts with the
  lifespan not turned off: uvicorn's default, `auto`, with neither `--lifespan off` nor
  a `UVICORN_LIFESPAN` other than `on` or `auto` set) gets as its lifespan the function
  that makes the call, or a top-level function of `app/main.py` that enters it before
  its own first `yield` (issue #1867); and `docker-compose.yml` passes the variable to
  each, defaulting to true. Issue #1349. \
  Enforced in: `services/common/herd_common/schema_init.py` (`create_all_and_stamp`, `decide_start_step`, `_upgrade`, `_alembic_upgrade_head`); `services/common/herd_common/base_settings.py` (`db_migrate_on_start`); `services/acl/app/main.py` (`lifespan`); `services/ai-orchestrator/app/main.py` (`lifespan`); `services/auth/app/main.py` (`lifespan`); `services/cabling/app/main.py` (`lifespan`); `services/execution/app/main.py` (`lifespan`); `services/integration/app/main.py` (`lifespan`); `services/inventory/app/main.py` (`lifespan`); `services/notifications/app/main.py` (`lifespan`); `services/reservations/app/main.py` (`lifespan`); `services/secrets/app/main.py` (`lifespan`); `services/user-profile/app/main.py` (`lifespan`); `docker-compose.yml` (`DB_MIGRATE_ON_START`) \
  Pinned by: `services/common/tests/test_schema_upgrade_on_start.py` (`test_decide_start_step_covers_every_input`, `test_only_the_create_and_upgrade_steps_write`, `test_a_schema_behind_the_head_is_upgraded_and_its_rows_kept`, `test_with_migrate_off_a_schema_behind_the_head_is_left_and_warned_about`, `test_a_schema_at_the_head_starts_with_no_upgrade_call`, `test_a_fresh_schema_with_migrate_on_is_created_and_stamped_as_before`, `test_a_stamp_with_no_model_table_is_reported_not_upgraded`); `services/common/tests/test_schema_upgrade_on_start_socket.py` (`test_health_is_not_answered_until_the_upgrade_has_reached_the_head`); `services/common/tests/test_schema_upgrade_on_start_live_pg.py` (`test_a_used_schema_of_a_real_chain_is_upgraded_at_start_and_its_rows_kept`); `services/acl/tests/test_schema_start_as_deployed.py` (`test_a_schema_stamped_by_a_newer_build_refuses_the_start`, `test_with_migrate_on_start_off_the_same_schema_starts_untouched`); `tests/unit/test_schema_upgrade_wiring.py` (`test_the_schema_owning_services_agree_between_compose_and_the_chains`, `test_every_schema_owning_service_is_wired_for_the_upgrade_at_start`, `test_compose_detector_reports_a_missing_or_wrong_knob_and_accepts_the_right_one`, `test_compose_detector_reports_a_command_or_a_probe_that_skips_the_lifespan`, `test_compose_detector_reports_the_lifespan_turned_off_through_the_environment`, `test_dockerfile_detector`, `test_dockerfile_detector_reads_instructions_the_way_docker_does`, `test_dockerfile_detector_reports_the_lifespan_turned_off_through_env`, `test_uvicorn_reads_its_lifespan_mode_from_the_environment`, `test_main_detector_reports_each_broken_call_and_accepts_an_honest_reorder`, `test_main_detector_requires_the_call_to_pass_the_settings_schema`, `test_main_detector_requires_the_call_awaited_before_every_yield`, `test_main_detector_reports_a_served_app_that_does_not_run_the_lifespan_with_the_call`, `test_main_detector_accepts_honest_reshapings_of_the_lifespan_binding`, `test_main_detector_ends_each_message_on_a_shape_it_does_not_follow_with_what_to_do`, `test_main_detector_says_which_app_lacks_the_lifespan_and_which_function_never_runs`, `test_each_real_service_is_reported_with_its_schema_step_unbound_dropped_unawaited_or_late`, `test_fastapi_takes_its_lifespan_by_keyword_only`, `test_the_derivation_sees_a_new_service_on_either_side`); `services/user-profile/tests/test_schema_at_start.py` (`test_a_start_on_an_empty_database_creates_the_table_and_stamps_the_chain_head`, `test_with_migrate_on_start_off_the_service_starts_on_that_schema_and_leaves_it`); `services/secrets/tests/test_schema_at_start.py` (`test_with_migrate_on_start_off_the_service_starts_on_that_schema_and_leaves_it`)
- **OPS-SCHEMA-12.** Every schema write at start (OPS-SCHEMA-2's create and stamp,
  OPS-SCHEMA-4's create, OPS-SCHEMA-11's upgrade) runs while the process holds a
  session-level Postgres advisory lock on `herd-schema-upgrade:<schema>` (hashed by
  `hashtext()`, so the text must never change), taken on a dedicated connection of a
  NullPool engine, which holds no open transaction while the step runs (a server's
  `idle_in_transaction_session_timeout` would otherwise end that session and free the
  lock mid-step), and released, with that connection closed, when the step ends; the
  schema is read again once the lock is held and the step decided afresh. A process
  that finds the lock held logs `Service '<service>': another process holds the startup
  lock of schema '<schema>'; waiting for it to finish.` and waits; if the schema is then
  done it logs `Service '<service>': schema '<schema>' is at revision <revision> after
  the wait; another process did the work.` and runs nothing. One lock per schema, so
  services never wait for one another; SQLite takes none. \
  Enforced in: `services/common/herd_common/schema_init.py` (`_schema_lock`, `schema_upgrade_lock_key`, `create_all_and_stamp`); `services/common/herd_common/advisory_lock.py` (`session_lock`) \
  Pinned by: `services/common/tests/test_schema_upgrade_on_start_live_pg.py` (`test_two_starts_racing_one_schema_apply_the_upgrade_once`, `test_two_starts_racing_one_fresh_schema_create_and_stamp_it_once`, `test_the_lock_connection_holds_no_open_transaction_while_the_step_runs`); `services/common/tests/test_schema_upgrade_on_start.py` (`test_the_lock_key_is_one_per_schema_and_its_text_is_fixed`); `services/common/tests/test_advisory_lock.py` (`test_session_lock_issues_the_blocking_pg_advisory_lock_on_the_same_key`, `test_session_lock_noop_on_sqlite_no_sql`); `services/common/tests/test_advisory_lock_live_pg.py` (`test_session_lock_waits_for_the_holder_then_acquires`)
- **OPS-SCHEMA-13.** With `DB_MIGRATE_ON_START` on, the start is refused, with one ERROR
  line (`action` `schema_start_refused`, `reason` as named) and `SchemaStartRefused`
  raised with the same text and no chained exception, when: the stamp is not in this
  build's chain (`newer_schema`: `Service '<service>': schema '<schema>' is stamped at
  revision <stamp>, which is not in this build's migration chain (head <head>): a newer
  build migrated it. ...`); the chain cannot be read (`unreadable_chain`); the upgrade
  raised (`upgrade_failed`: `... from revision <old> to <head> failed with <class>;
  <what the schema holds afterwards>. ...`); or it ended short of the head, or its
  revision could not be read afterwards (`not_at_head`; the second form says `ran, but
  its revision could not be read afterwards (<class>), so the service cannot tell
  whether it is at this build's head <head>`). The lines name an exception by its class only, never its text.
  uvicorn then reports the startup failure and exits with status 3. A failed upgrade
  keeps nothing of its revisions, since each `env.py` runs the whole upgrade in one
  transaction and no revision of the eleven chains runs outside it. A newer schema is
  refused by decision (issue #1349): before it, the service started on it with a
  warning, which `DB_MIGRATE_ON_START=false` still gives. \
  Enforced in: `services/common/herd_common/schema_init.py` (`_finish_without_writes`, `_upgrade`, `_refuse`, `SchemaStartRefused`, `upgrade_failed_line`, `not_at_head_line`, `newer_schema_line`, `unreadable_chain_line`) \
  Pinned by: `services/common/tests/test_schema_upgrade_on_start.py` (`test_a_schema_stamped_by_a_newer_build_is_refused_and_left_as_it_is`, `test_a_stamped_schema_whose_chain_cannot_be_read_is_refused`, `test_a_failed_upgrade_is_refused_with_the_class_name_only_and_no_chained_text`, `test_an_upgrade_that_leaves_the_schema_short_of_the_head_is_refused`, `test_an_upgrade_whose_stamp_cannot_be_read_afterwards_is_refused`); `services/common/tests/test_schema_upgrade_on_start_socket.py` (`test_health_is_never_answered_when_the_upgrade_fails`); `services/common/tests/test_schema_upgrade_on_start_live_pg.py` (`test_a_failed_upgrade_on_postgres_keeps_the_schema_at_its_old_revision`); `services/acl/tests/test_schema_start_as_deployed.py` (`test_a_schema_stamped_by_a_newer_build_refuses_the_start`, `test_with_migrate_on_start_off_the_same_schema_starts_untouched`); `services/user-profile/tests/test_schema_at_start.py` (`test_a_start_on_a_schema_a_newer_build_stamped_is_refused_naming_the_service`); `services/secrets/tests/test_schema_at_start.py` (`test_a_start_on_a_schema_a_newer_build_stamped_is_refused_naming_the_service`)
- **OPS-SCHEMA-14.** Every service's `migrations/env.py` hands Alembic its database URL
  through `alembic_config_value`, which doubles each `%`: Alembic's Config is a
  ConfigParser, which refuses a bare `%`, and a URL holds one wherever a character is
  percent-encoded. Issue #1349. \
  Enforced in: `services/common/herd_common/schema_init.py` (`alembic_config_value`); `services/acl/migrations/env.py` (`alembic_config_value`); `services/ai-orchestrator/migrations/env.py` (`alembic_config_value`); `services/auth/migrations/env.py` (`alembic_config_value`); `services/cabling/migrations/env.py` (`alembic_config_value`); `services/execution/migrations/env.py` (`alembic_config_value`); `services/integration/migrations/env.py` (`alembic_config_value`); `services/inventory/migrations/env.py` (`alembic_config_value`); `services/notifications/migrations/env.py` (`alembic_config_value`); `services/reservations/migrations/env.py` (`alembic_config_value`); `services/secrets/migrations/env.py` (`alembic_config_value`); `services/user-profile/migrations/env.py` (`alembic_config_value`) \
  Pinned by: `services/common/tests/test_schema_upgrade_on_start.py` (`test_alembic_config_value_round_trips_a_url_through_alembic_config`); `tests/unit/test_schema_upgrade_wiring.py` (`test_every_schema_owning_service_is_wired_for_the_upgrade_at_start`, `test_env_py_detector`); `services/common/tests/test_schema_upgrade_on_start_live_pg.py` (`test_a_used_schema_of_a_real_chain_is_upgraded_at_start_and_its_rows_kept`)
- **OPS-SCHEMA-15.** On the dev stack, a service whose `docker-compose.override.yml`
  command runs `uvicorn --reload` over a host bind mount of its migrations directory
  (`/app/migrations` in the image, or a parent of it) passes `--reload-exclude
  /app/migrations`, an absolute path: uvicorn's watcher compares an excluded directory
  with the absolute paths it reports, so a relative one excludes nothing. Saving a
  revision file therefore does not restart the service; the revision is applied, as it
  stands then, at the service's next start (a restart, or a reload that a change under
  `app/` or `herd_common` triggers). Inventory is the one service with such a mount.
  Issue #1349. \
  Enforced in: `docker-compose.override.yml` (`--reload-exclude`) \
  Pinned by: `tests/unit/test_schema_upgrade_wiring.py` (`test_every_schema_owning_service_is_wired_for_the_upgrade_at_start`, `test_reload_detector_requires_the_absolute_exclude_only_over_a_migrations_mount`, `test_uvicorn_ignores_an_absolute_excluded_directory_and_not_a_relative_one`)
- **OPS-SCHEMA-16.** A migration run takes its schema from the service's
  `Settings.db_schema` when `DB_SCHEMA` is unset, and from `DB_SCHEMA` unchanged when
  it is set. The revision files read `DB_SCHEMA` from the process environment when
  Alembic loads them, each in one top-level statement,
  `_schema = os.environ.get("DB_SCHEMA") or None`, except inventory's
  `0006_add_device_name_unique.py`, which reads `os.getenv("DB_SCHEMA", "inventory")`.
  Every service's `migrations/env.py` calls `export_db_schema(settings.db_schema)` at
  its top level before the statement that runs the migrations, and
  `create_all_and_stamp` calls `export_db_schema(schema)` before it reads the chain, so
  an `alembic upgrade head` run by hand outside compose builds the tables in the schema
  the models declare, where it used to build them in the database's default schema or
  fail. A command that runs no `env.py` (`alembic history` without `-i`, `heads`,
  `branches`, `show`, and a plain `revision -m`) loads the revision files with the
  variable as the environment holds it and connects to no database. `export_db_schema`
  sets the variable only when the environment lacks it and the schema is not empty; a
  set value, the empty string included, is never replaced. Issue #1830. \
  Enforced in: `services/common/herd_common/schema_init.py` (`export_db_schema`, `DB_SCHEMA_VARIABLE`, `create_all_and_stamp`); `services/acl/migrations/env.py` (`export_db_schema`); `services/ai-orchestrator/migrations/env.py` (`export_db_schema`); `services/auth/migrations/env.py` (`export_db_schema`); `services/cabling/migrations/env.py` (`export_db_schema`); `services/execution/migrations/env.py` (`export_db_schema`); `services/integration/migrations/env.py` (`export_db_schema`); `services/inventory/migrations/env.py` (`export_db_schema`); `services/notifications/migrations/env.py` (`export_db_schema`); `services/reservations/migrations/env.py` (`export_db_schema`); `services/secrets/migrations/env.py` (`export_db_schema`); `services/user-profile/migrations/env.py` (`export_db_schema`) \
  Pinned by: `services/common/tests/test_schema_upgrade_on_start.py` (`test_export_db_schema_sets_only_an_unset_variable_and_only_to_a_schema`, `test_the_upgrade_at_start_runs_the_revisions_in_db_schema_or_else_the_callers_schema`); `tests/unit/test_migration_env_exports_db_schema.py` (`test_every_migration_chain_has_an_env_py_and_there_are_eleven`, `test_every_env_py_exports_db_schema_from_settings_before_the_revisions_load`, `test_the_detector_accepts_the_real_shape_and_honest_reshapings`, `test_the_detector_reports_each_broken_env_py`, `test_the_detector_names_what_it_found`, `test_the_derivation_sees_a_chain_without_an_env_py`, `test_the_detector_names_each_shape_it_reports`, `test_the_detector_reports_a_second_binding_of_the_helper_or_settings`, `test_every_revision_reads_db_schema_in_the_common_shape`, `test_every_read_exception_is_a_revision_that_still_needs_it`, `test_the_revision_check_accepts_the_common_shape_and_its_layouts`, `test_the_revision_check_names_each_other_read`, `test_a_read_exception_goes_stale_when_its_file_goes_or_conforms`); `services/common/tests/test_migration_model_parity_live_pg.py` (`test_migration_chain_builds_the_model_schema`); `services/common/tests/test_schema_upgrade_on_start_live_pg.py` (`test_a_used_schema_of_a_real_chain_is_upgraded_at_start_and_its_rows_kept`)
- **OPS-SCHEMA-17.** A database that did not get the schemas `infra/postgres/init.sql`
  creates is never reported healthy, no later release can turn the database of a
  deployment upgraded in place unhealthy by adding a service, and a start that would
  leave such a database is refused before it starts (issue #2117). The `postgres`
  health check asks for a FROZEN set of eleven schemas: `auth`, `inventory`,
  `reservations`, `acl`, `user_profile`, `cabling`, `execution`, `notifications`,
  `ai_orchestrator`, `integration`, `secrets`, the ones every release from v0.1.0 to
  v0.9.0 creates on a fresh volume. It proves that init.sql ran on the volume, not that
  today's list of schemas is present, so a volume any release initialized passes under
  every later release; the set never grows. As the container's `POSTGRES_USER` on its
  `POSTGRES_DB` (with the image's defaults: `postgres`, and the user's name), the check
  runs `pg_isready`, then `psql` over the local socket with a query that every frozen
  schema exists. Each failure prints its own line into the container's health log: no
  answer from `pg_isready`, `postgres is not accepting connections yet (see
  docs/TROUBLESHOOTING.md)`; a `psql` that fails, `postgres accepts connections, but psql
  could not log in as POSTGRES_USER over the local socket, or the query failed (see
  docs/TROUBLESHOOTING.md)` after psql's own error; any answer but `t`, `a schema
  infra/postgres/init.sql has created since v0.1.0 is missing from this database (see
  docs/TROUBLESHOOTING.md)`. The services that wait on `service_healthy` do not start
  until it passes, and no overlay compose file (`docker-compose*.yml`) gives postgres a
  check of its own. The check needs a password-less login over the local socket, the
  image's default `trust` rule: with a custom `pg_hba.conf` or
  `POSTGRES_INITDB_ARGS=--auth-local=...`, Postgres stays unhealthy with the second
  line. A service added after 0.9.0 creates its own schema when it starts: its
  lifespan runs `CREATE SCHEMA IF NOT EXISTS <its DB_SCHEMA>` before
  `create_all_and_stamp`, as `services/ai-orchestrator/app/main.py` does. The
  `CREATE SCHEMA` in its first Alembic revision is not enough, since `create_all` fails
  on a missing schema and Alembic creates its version table inside the schema before
  the first revision runs. It adds no name to the health check (that would leave every
  upgraded deployment's Postgres unhealthy and the whole stack stopped) and no line to
  init.sql: a fresh volume and an upgraded one then take the same path, so CI's
  `integration` job, which starts every service on a fresh volume, proves the path an
  upgraded deployment takes. A database service whose schema is outside the eleven
  fails the schema placement guard when init.sql creates that schema, or when its
  `app/main.py` holds no `CREATE SCHEMA IF NOT EXISTS` string before its first
  `create_all_and_stamp` call; that is read as text, so whether the statement runs
  first is left to the `integration` job; init.sql's list is pinned at the eleven. An existing volume is left as it is: init.sql does not
  run on it again, the health check still passes, and the new service creates its
  schema at its first start. Before anything is built or started, `make up` (`dev`),
  `prod`, `stack-up`, and the gate's `_master-stack-up` run
  `_assert-init-files-readable`, which refuses when a file in `POSTGRES_INIT_FILES`
  (the init files docker-compose.yml mounts under `/docker-entrypoint-initdb.d/`) lacks
  the other-read permission bit; the container's user is not the checkout's owner, so
  the owner's own read permission proves nothing. The refusal names the file and its
  mode, says the service images built from such a checkout cannot read their own code
  either, and gives the remedy for the whole checkout: clone again under umask 022, or
  `git ls-files -z | xargs -0 chmod a+rX; git ls-tree -r -d -z --name-only HEAD | xargs
  -0 chmod a+rx` in its top directory (every tracked file, and every directory of the
  checked-out commit below the top one; nothing untracked changes, so `.env` and the
  TLS key keep mode 600; the halves are joined by `;`, so a tracked file missing from
  the working tree does not stop the directories being opened), then `make up`, which
  rebuilds the images. A
  checkout made under such a umask is not expected to work beyond that. A missing file is
  refused as a usage error (exit 2). Not checked: the other files the images are built
  from or the compose files bind-mount, so a checkout whose init.sql alone was made
  readable passes the preflight and its services fail at start; and a stack started
  with `docker compose up` directly, which the health check alone covers. \
  Enforced in: `docker-compose.yml` (`healthcheck`, `pg_isready`, `to_regnamespace`); `services/ai-orchestrator/app/main.py` (`CREATE SCHEMA IF NOT EXISTS`); `Makefile` (`_assert-init-files-readable`, `POSTGRES_INIT_FILES`); `scripts/check_init_files_readable.sh` (`-perm -004`, `git ls-files`, `git ls-tree`) \
  Pinned by: `tests/unit/test_postgres_init_readable.py` (`test_healthcheck_asks_for_exactly_the_frozen_schemas`, `test_no_compose_file_disables_or_replaces_the_check`, `test_every_frozen_schema_is_created_by_init_sql`, `test_the_query_check_accepts_the_frozen_set_in_any_order_and_layout`, `test_the_query_check_reports_each_way_a_query_differs`, `test_healthcheck_is_healthy_only_when_every_schema_exists`, `test_healthcheck_is_unhealthy_and_says_why_otherwise`, `test_healthcheck_connects_as_the_image_initialized`, `test_script_refuses_a_file_others_cannot_read`, `test_script_accepts_a_file_others_can_read`, `test_script_reports_every_unreadable_file_and_judges_a_link_by_its_target`, `test_script_missing_file_and_no_argument_are_usage_errors`, `test_start_targets_check_the_init_files_first`, `test_the_rule_reader_follows_continuations_and_ignores_comments_and_recipes`, `test_the_guard_checks_the_init_files_compose_mounts`, `test_the_printed_remedy_opens_the_tracked_files_and_directories_only`, `test_make_dev_stops_before_compose_on_an_unreadable_init_file`); `tests/unit/test_schema_placement_and_logging_wiring.py` (`test_the_deployed_schema_exists_before_its_tables`, `test_a_schema_that_exists_before_its_tables_has_no_problem`, `test_each_way_a_schema_can_be_missing_is_named`); `tests/unit/test_postgres_init.py` (`test_init_sql_still_creates_every_service_schema_and_sets_the_search_path`)

**Out of scope.** Each service's own migrations. Which consumers use the gate
(`provisioning-and-wiring.md`, WIRE-CONSUME-5, and `integration.md`).

### 8.8 Durable event delivery: the transactional outbox

**What it does.** A service that changes state and owes an event writes the event in the
same database transaction, and a background relay publishes it later, so a broker outage
delays an event but cannot lose one.

**Surfaces.** `services/common/herd_common/outbox.py`; each producer's `outbox` table and
relay task (reservations, started in `services/reservations/app/main.py`; execution,
`start_outbox_relay` in `services/execution/app/main.py`; inventory, started in
`services/inventory/app/main.py` since issue #1945).

**Rules.**

- **OPS-OUTBOX-1.** `enqueue_event` adds the outbox row to the caller's session without
  committing, so the event exists if and only if the caller's transaction commits. \
  Enforced in: `services/common/herd_common/outbox.py` (`enqueue_event`) \
  Pinned by: `services/common/tests/test_outbox.py` (`test_enqueue_does_not_commit`)
- **OPS-OUTBOX-2.** The row id is stamped into the payload as `event_id` (a given id is
  honored) and is the stable key consumers deduplicate on. \
  Enforced in: `services/common/herd_common/outbox.py` (`enqueue_event`, `EVENT_ID_FIELD`) \
  Pinned by: `services/common/tests/test_outbox.py` (`test_enqueue_stamps_event_id_into_payload`, `test_enqueue_honors_explicit_event_id`)
- **OPS-OUTBOX-3.** On Postgres, `enqueue_event` also issues `pg_notify` on the channel
  `herd_outbox_<schema>` in the same transaction, so the wake arrives only after commit;
  on any other database it adds the row only. \
  Enforced in: `services/common/herd_common/outbox.py` (`enqueue_event`, `outbox_channel`) \
  Pinned by: `services/common/tests/test_outbox.py` (`test_enqueue_event_postgresql_issues_pg_notify_on_same_session`, `test_enqueue_event_sqlite_only_adds_no_pg_notify`, `test_outbox_channel_derives_from_table_schema`, `test_outbox_channel_defaults_to_public_with_no_schema`)
- **OPS-OUTBOX-4.** The relay claims unpublished rows oldest first, one at a time, with
  `FOR UPDATE SKIP LOCKED`, up to `OUTBOX_BATCH_SIZE` per pass, so two relays never
  publish one row. \
  Enforced in: `services/common/herd_common/outbox.py` (`_publish_pending`) \
  Pinned by: `services/common/tests/test_outbox.py` (`test_publish_respects_batch_size`, `test_publish_is_idempotent_skips_already_published`)
- **OPS-OUTBOX-5.** Each publish carries `Nats-Msg-Id` set to the row id, and the row is
  marked published only after JetStream acknowledges it within 10 seconds. \
  Enforced in: `services/common/herd_common/outbox.py` (`_publish_pending`, `NATS_MSG_ID_HEADER`) \
  Pinned by: `services/common/tests/test_outbox.py` (`test_publish_marks_rows_and_sets_msg_id_header`)
- **OPS-OUTBOX-6.** A failed or timed-out publish counts an attempt, leaves the row
  unpublished, and ends the pass. \
  Enforced in: `services/common/herd_common/outbox.py` (`_publish_pending`) \
  Pinned by: `services/common/tests/test_outbox.py` (`test_publish_failure_leaves_row_unpublished_and_stops_batch`)
- **OPS-OUTBOX-7.** While the broker client is missing or disconnected the relay
  publishes nothing and retries at the base tick; a failed pass backs off by doubling to
  a cap of the larger of ten ticks and 300 seconds, and a healthy pass resets it. \
  Enforced in: `services/common/herd_common/outbox.py` (`run_outbox_relay`) \
  Pinned by: `services/common/tests/test_outbox.py` (`test_relay_backoff_doubles_on_failure_and_resets_on_success`, `test_relay_backoff_caps_at_max`); `tests/integration/test_outbox_durability.py` (`test_outbox_survives_nats_outage`)
- **OPS-OUTBOX-8.** Once per `prune_every_seconds` (an hour) a healthy pass deletes
  published rows older than `OUTBOX_RETENTION_SECONDS`; unpublished rows are never
  pruned. \
  Enforced in: `services/common/herd_common/outbox.py` (`run_outbox_relay`, `prune_published`) \
  Pinned by: `services/common/tests/test_outbox.py` (`test_prune_removes_only_old_published_rows`, `test_relay_prune_gate_runs_once_interval_elapsed`, `test_relay_prune_gate_skips_before_interval_elapses`)
- **OPS-OUTBOX-9.** With `OUTBOX_WAKE_ON_WRITE` on and a Postgres engine, a listener on a
  dedicated connection wakes the relay on every notification, so a healthy relay drains a
  committed row at once instead of at the next tick; the tick stays the fallback. \
  Enforced in: `services/common/herd_common/outbox.py` (`run_outbox_relay`, `_listen_for_wakeups`) \
  Pinned by: `services/common/tests/test_outbox.py` (`test_relay_wake_seam_drains_immediately_after_wake_set`, `test_relay_starts_and_cancels_listener_for_postgres_engine`, `test_relay_never_starts_listener_without_a_postgres_engine`); `services/common/tests/test_outbox_wake_live_pg.py` (`test_wake_on_write_publishes_within_200ms_of_commit`, `test_wake_on_write_disabled_does_not_publish_within_1s`)
- **OPS-OUTBOX-10.** The wake is cleared before each drain, so a notification that arrives
  during a drain triggers the next drain at once; a full batch drains again with no wait;
  a wake is ignored while the relay waits out a broker outage or a failure backoff. \
  Enforced in: `services/common/herd_common/outbox.py` (`run_outbox_relay`) \
  Pinned by: `services/common/tests/test_outbox.py` (`test_relay_wake_set_during_drain_causes_immediate_next_drain`, `test_relay_saturated_batch_drains_remainder_without_waiting_a_tick`, `test_relay_wake_ignored_during_backoff`)
- **OPS-OUTBOX-11.** The listener retries a failed connect or a lost connection after one
  tick, closes the connection it opened on every exit, sets the wake once per successful
  registration (catching up rows committed while it was away), and connects with the
  engine's own driver arguments. A failure to build those arguments (or to import the
  driver) is not retried: it is logged once at ERROR with `action`
  `outbox_listener_setup_failed` and the exception class name only, and the listener
  returns, leaving the relay on its tick. A listener task that ends with an `Exception`,
  or a `BaseException` subclass that asyncio does not treat as a process-exit signal, is
  logged when it ends (OPS-OUTBOX-13) and again, by class name, when the relay's shutdown
  awaits it through `await_stopped_task` (a `KeyboardInterrupt` or `SystemExit` leaves the
  event loop as the listener dies, OPS-OUTBOX-13); the relay, when cancelled, still ends with `CancelledError`, never
  the listener's exception. A `GeneratorExit` thrown into the relay while it awaits the
  listener (the relay coroutine closed there) is not the listener's and propagates at once
  (issue #1549). \
  Enforced in: `services/common/herd_common/outbox.py` (`_listen_for_wakeups`, `run_outbox_relay`); `services/common/herd_common/background_tasks.py` (`await_stopped_task`) \
  Pinned by: `services/common/tests/test_outbox.py` (`test_listen_for_wakeups_retries_then_wakes_on_connect_and_notify`, `test_listen_for_wakeups_termination_closes_conn_then_backs_off_before_reconnect`, `test_listen_for_wakeups_registration_failure_closes_conn_and_leaks_none`, `test_listen_for_wakeups_dsn_from_dialect_connect_args`, `test_listen_for_wakeups_setup_failure_is_logged_once_and_returns`, `test_relay_with_a_listener_whose_setup_fails_ends_cancelled`, `test_relay_logs_a_listener_that_dies_and_still_ends_cancelled`, `test_closing_the_relay_while_it_awaits_its_listener_lets_generator_exit_through`, `test_a_relay_that_ends_with_its_own_exception_keeps_it_after_cancelling_its_listener`)
- **OPS-OUTBOX-12.** A consumer's deduplication key is the payload `event_id`, else the
  JetStream `<stream>:<sequence>`, else none. \
  Enforced in: `services/common/herd_common/outbox.py` (`event_dedupe_key`) \
  Pinned by: `services/common/tests/test_outbox.py` (`test_dedupe_key_prefers_payload_event_id`, `test_dedupe_key_falls_back_to_stream_sequence`, `test_dedupe_key_none_when_no_id_and_no_metadata`, `test_dedupe_key_stable_across_resequence`)
- **OPS-OUTBOX-13.** The relay task is cancelled at shutdown and a crash of it is logged
  when it happens. Reservations logs a crash of any of its three lifespan tasks (the
  expiration loop, the purpose-classify loop, and the relay), and every relay logs a
  crash of its wake-up listener, through the ONE shared done callback `log_task_crash`:
  at ERROR, with `action` `background_task_crashed`, the task's name, and the exception
  class name only. At shutdown reservations cancels all three tasks before it awaits any,
  then awaits each in that order through `await_stopped_task`, which returns, never
  raises, what a task ended with: an `Exception`, or a `BaseException` subclass that
  asyncio does not treat as a process-exit signal, is logged (`action`
  `background_task_failed_at_shutdown`, class name only) and does not stop the rest, and
  the NATS connection, when there is one, is closed after; the lifespan raises none of
  them. A `KeyboardInterrupt` or `SystemExit` never reaches these steps: asyncio raises it
  out of the event loop as the task dies, `asyncio.run` then cancels the lifespan at its
  `yield`, so in that case none of the shutdown steps run (the NATS close included), and
  the signal leaves `asyncio.run`. A `GeneratorExit` thrown into the shutdown while it
  awaits a task (the lifespan closed while suspended there) propagates at once. When the
  lifespan itself is cancelled while it awaits a task, the remaining steps still run and
  the lifespan then ends cancelled. Inventory's relay (issue #1945) is logged through the
  same `log_task_crash` (task name `outbox_relay`) and, at shutdown, after the apply
  scheduler, cancelled and awaited through `await_stopped_task`, then the NATS
  connection is closed (a failed close logged by class name only), whatever the relay
  ended with; cancelled itself while it awaits the apply scheduler or the relay, its
  lifespan still runs the remaining steps and then ends cancelled. Execution's relay task keeps its own callback (issue #1549 leaves
  moving it to the shared one for later). Against a running stack, an event staged by
  reservations reaches its consumers. \
  Enforced in: `services/execution/app/main.py` (`start_outbox_relay`, `stop_outbox_relay`); `services/reservations/app/main.py` (`lifespan`); `services/inventory/app/main.py` (`lifespan`, `OUTBOX_RELAY_TASK_NAME`); `services/common/herd_common/background_tasks.py` (`log_task_crash`, `await_stopped_task`, `TASK_CRASHED_ACTION`, `TASK_FAILED_AT_SHUTDOWN_ACTION`) \
  Pinned by: `services/execution/tests/test_main.py` (`test_start_outbox_relay_starts_task_and_stop_cancels`, `test_stop_outbox_relay_noop_when_never_started`); `services/common/tests/test_outbox.py` (`test_relay_cancelled_error_during_sleep_propagates`, `test_relay_logs_a_listener_that_dies_and_still_ends_cancelled`); `services/common/tests/test_background_tasks.py` (`test_a_task_that_raises_is_logged_when_it_ends_by_class_name_only`, `test_a_task_that_is_cancelled_or_returns_is_not_logged`, `test_await_stopped_task_returns_none_for_a_cancelled_or_returned_task`, `test_await_stopped_task_returns_a_dead_tasks_exception_and_logs_it_once`, `test_an_exception_thrown_into_the_caller_propagates_even_after_the_task_died`); `services/reservations/tests/test_main_task_lifecycle.py` (`test_a_task_that_dies_is_logged_at_once_and_shutdown_still_runs_every_step`, `test_shutdown_cancels_and_awaits_every_task_the_lifespan_starts`, `test_a_process_exit_signal_in_a_task_cancels_the_lifespan_at_its_yield`, `test_closing_the_lifespan_while_it_awaits_a_task_lets_generator_exit_through`, `test_a_lifespan_cancelled_during_shutdown_finishes_the_steps_then_ends_cancelled`); `services/inventory/tests/test_main_outbox.py` (`test_startup_declares_herd_inventory_and_runs_the_relay_with_the_settings`, `test_a_relay_that_dies_is_logged_at_once_and_shutdown_still_closes_the_broker`, `test_shutdown_cancels_the_relay_and_survives_a_failed_close`, `test_a_lifespan_cancelled_during_shutdown_finishes_the_steps_then_ends_cancelled`); `tests/integration/test_outbox_durability.py` (`test_outbox_delivers_reservation_event_end_to_end`)
- **OPS-OUTBOX-14.** A row is marked published when JetStream acknowledges it, and is not
  republished; an event the broker loses afterwards (an ephemeral store recreated before a
  consumer pulled it) is not recovered by the relay. By decision; recorded in
  [OPERATIONS.md](../OPERATIONS.md) (JetStream durability). \
  Enforced in: `services/common/herd_common/outbox.py` (`_publish_pending`) \
  Pinned by: none
- **OPS-OUTBOX-15.** `OUTBOX_BATCH_SIZE`, `OUTBOX_RELAY_TICK_SECONDS`, and
  `OUTBOX_RETENTION_SECONDS` each have one type in `herd_common.outbox`, and the
  reservations, execution, and inventory (issue #1945) `Settings` declare them with it,
  so a value outside the bound stops all three services at startup, with an error that
  names the setting and not the value (issue #1762). A guard checks every settings
  class defined in a service's `app/config.py`, at module level or nested in another
  such class: only those three services' `Settings` may read the three variables, and
  only with the shared types; a
  read through `os.environ` or a settings class defined in another module is not seen. The batch size is a whole number of at least `1`. The tick
  is a finite number of seconds of at least `0.01` (`MIN_OUTBOX_RELAY_TICK_SECONDS`): a
  tick of `0` or less never waits, and one close to `0` drains almost without pause (on
  a development host, a tick of `1e-9` took a whole core, `0.01` about two percent). The
  retention is a finite number of seconds from `0` to `62135596800`
  (`MAX_OUTBOX_RETENTION_SECONDS`, the seconds from 0001-01-01 to the Unix epoch): a
  fixed bound under which the prune cutoff is a date `datetime` can hold at any current
  time from 1970 on. `run_outbox_relay` holds its `batch_size`, `tick_seconds`, and
  `retention_seconds` arguments to the same types, strictly (text, bytes, a bool, or a
  float for the batch size is refused, an int for the two seconds is taken), and raises
  `ValueError` naming the argument before it starts, so a caller that does not load
  Settings is held to them too. No upper bound applies to the batch size or the tick; a
  very large tick is taken as written, and after a broker outage the relay looks for
  the client again only once the tick elapses (issue #1763). \
  Enforced in: `services/common/herd_common/outbox.py` (`OutboxBatchSize`, `OutboxRelayTickSeconds`, `OutboxRetentionSeconds`, `MIN_OUTBOX_RELAY_TICK_SECONDS`, `MAX_OUTBOX_RETENTION_SECONDS`, `run_outbox_relay`); `services/reservations/app/config.py` (`Settings`); `services/execution/app/config.py` (`Settings`); `services/inventory/app/config.py` (`Settings`) \
  Pinned by: `services/inventory/tests/test_outbox_settings_bounds.py` (`test_a_value_outside_the_bound_stops_settings_from_loading`, `test_a_value_inside_the_bound_is_taken_as_written`, `test_the_loaded_values_pass_the_relays_strict_check`, `test_the_service_does_not_start_and_names_every_refused_setting`); `services/common/tests/test_outbox_setting_types.py` (`test_a_value_outside_the_bound_stops_the_model_from_loading`, `test_a_value_inside_the_bound_loads_as_written`, `test_the_retention_maximum_keeps_the_cutoff_a_valid_date_from_the_epoch_on`, `test_the_relay_refuses_an_argument_outside_its_type_before_starting`, `test_the_relay_starts_with_every_argument_at_its_bound`); `services/reservations/tests/test_settings_bounds.py` (`test_a_value_outside_the_bound_stops_settings_from_loading`, `test_the_loaded_values_pass_the_relays_strict_check`, `test_the_service_does_not_start_and_names_every_refused_setting`); `services/execution/tests/test_outbox_settings_bounds.py` (`test_a_value_outside_the_bound_stops_settings_from_loading`, `test_a_value_inside_the_bound_is_taken_as_written`, `test_the_default_is_inside_the_bound`, `test_the_loaded_values_pass_the_relays_strict_check`, `test_the_service_does_not_start_and_names_every_refused_setting`, `test_the_service_starts_with_every_setting_at_either_end_of_its_rows`, `test_the_service_starts_with_the_defaults`); `tests/unit/test_outbox_settings_wiring.py` (`test_exactly_the_readers_read_each_variable`, `test_every_reader_declares_each_variable_with_the_shared_type`, `test_every_reader_names_the_shared_type_in_its_source`, `test_runtime_refuses_each_shape`, `test_runtime_ignores_every_spelling_of_the_variables_in_the_environment`)

**Out of scope.** Which events each producer stages and when (`reservations.md`,
RES-EVENT-1 to RES-EVENT-3, and OPS-POLL-11 here); consumer behavior.

### 8.9 Shared JetStream rules

**What it does.** Every stream, every durable consumer, every retry delay, and every
in-progress heartbeat is declared through one shared module, so a configuration change
reaches a stack that keeps its broker state and no consumer drifts from the others.

**Surfaces.** `services/common/herd_common/jetstream.py`; the stream declarations in
`services/reservations/app/main.py` (`HERD_RESERVATIONS`) and
`services/execution/app/main.py` (`HERD_HEALTH`, `HERD_EXECUTION`, `HERD_DLQ`), and
`services/inventory/app/main.py` (`HERD_INVENTORY`, issue #1945); the `nats` service in
`docker-compose.yml` and `docker-compose.override.yml`; the DLQ commands in
[OPERATIONS.md](../OPERATIONS.md) (Inspecting the NATS DLQ).

**Rules.**

- **OPS-NATS-1.** Each service that uses NATS connects through `connect_nats`: the first
  connection is tried at most `NATS_INITIAL_CONNECT_ATTEMPTS` (5) more times, 2 seconds
  apart, and then raises, so a service whose broker is down at boot logs the failure and
  finishes starting without NATS (about 10 seconds for a refused connection). Once a
  connection is established the reconnect cap is unlimited, so a broker restart never
  closes it. Execution, and the outbox relay connections of reservations and inventory
  (issue #1945), once started without NATS, do not connect later: each stays without
  the broker until it is restarted, and the relays' events wait in their outboxes. Notifications, integration, and reservations' activity consumer, on the
  shared durable-consumer runtime, keep retrying the connect in the background and
  start their consumers once it succeeds (OPS-NATS-16); the activity consumer's
  connection is its own, never the relay's (RES-ACTIVITY-6). \
  Enforced in: `services/common/herd_common/jetstream.py` (`connect_nats`, `NATS_INITIAL_CONNECT_ATTEMPTS`, `run_durable_consumer`); `services/reservations/app/main.py` (`lifespan`); `services/inventory/app/main.py` (`_connect_nats_and_ensure_stream`); `services/execution/app/services/nats_consumer.py` (`start_nats_consumer`); `services/notifications/app/services/nats_consumer.py` (`start_nats_consumer`); `services/integration/app/services/nats_consumer.py` (`start_nats_consumer`) \
  Pinned by: `services/common/tests/test_nats_connect.py` (`test_initial_connect_to_a_down_broker_raises_instead_of_hanging`, `test_established_connection_reconnects_past_the_initial_bound`); `services/reservations/tests/test_main_task_lifecycle.py` (`test_lifespan_starts_without_nats_using_the_real_client`); `services/inventory/tests/test_main_outbox.py` (`test_a_broker_down_at_boot_leaves_the_events_in_the_outbox`); `services/execution/tests/test_nats_connect_real_client.py` (`test_start_nats_consumer_returns_when_broker_is_down`); `services/integration/tests/test_nats_connect_real_client.py` (`test_a_broker_that_comes_up_late_starts_the_consumers_without_a_restart`); `services/notifications/tests/test_nats_connect_real_client.py` (`test_a_broker_that_comes_up_late_starts_the_consumers_without_a_restart`)
- **OPS-NATS-2.** The owner of a stream declares it with `ensure_stream`: add, and on the
  server's stream-name-in-use error (code 10058) update to the same config; any other
  error propagates. \
  Enforced in: `services/common/herd_common/jetstream.py` (`ensure_stream`, `JS_STREAM_NAME_IN_USE`) \
  Pinned by: `services/common/tests/test_jetstream.py` (`test_fresh_create_calls_add_stream_once_and_never_update_stream`, `test_identical_config_add_stream_succeeds_is_a_noop_for_update`, `test_stream_name_in_use_error_triggers_exactly_one_update_stream_with_same_config`, `test_bad_request_error_with_different_err_code_propagates`, `test_non_bad_request_error_propagates`)
- **OPS-NATS-3.** `max_age` comes from `NATS_STREAM_MAX_AGE_SECONDS`; 0 or none means no
  retention cap. The setting has one type, `StreamMaxAgeSeconds` in
  `herd_common.jetstream`, which every service that reads it (reservations, execution,
  and inventory) declares: a whole number of seconds from `0` to `9223372036`
  (`MAX_STREAM_MAX_AGE_SECONDS`, the most whole seconds whose nanoseconds fit the signed
  64-bit duration the server reads), and any other value stops each of those services at
  startup with an error that names the setting and not the value (issue #1762), since the
  server refuses a negative max age and the stream would never be created. `ensure_stream`
  itself does not check the value. There is no floor above `0` (issue #1763): a very
  small max age is taken as written, and a message can then expire unread while its
  consumers are down. \
  Enforced in: `services/common/herd_common/jetstream.py` (`ensure_stream`, `StreamMaxAgeSeconds`, `MAX_STREAM_MAX_AGE_SECONDS`); `services/reservations/app/config.py` (`Settings`); `services/execution/app/config.py` (`Settings`); `services/inventory/app/config.py` (`Settings`) \
  Pinned by: `services/common/tests/test_jetstream.py` (`test_max_age_seconds_none_yields_config_with_no_max_age`, `test_max_age_seconds_zero_yields_config_with_no_max_age`); `services/common/tests/test_outbox_setting_types.py` (`test_a_value_outside_the_bound_stops_the_model_from_loading`, `test_the_stream_max_age_maximum_is_the_last_one_whose_nanoseconds_fit_64_bits`); `services/execution/tests/test_outbox_settings_bounds.py` (`test_a_value_outside_the_bound_stops_settings_from_loading`); `tests/unit/test_outbox_settings_wiring.py` (`test_every_reader_declares_each_variable_with_the_shared_type`)
- **OPS-NATS-4.** Execution owns `HERD_HEALTH` (`herd.health.*`) and declares it with
  `ensure_stream` once its consumer has connected (also when the consumer's durable
  setup then failed, since the connection is kept); a failed declaration is logged with
  the exception class name only and the service keeps running (issue #1418): `JetStream
  stream HERD_HEALTH could not be created or updated (<class>); the connection is kept;
  while the stream is missing, the outbox relay stops at the oldest unpublished health
  event and retries it every tick, and every later execution event, activity events
  included, waits behind it`. That is what the relay does (issue #1972): it publishes
  execution's outbox oldest row first and ends its pass at a failed publish
  (OPS-OUTBOX-4, OPS-OUTBOX-6), and that one outbox carries the `device.activity` events
  on `herd.execution.activity` (OPS-NATS-18) as well as the health events, so while
  `HERD_HEALTH` is missing the outbox waits at its oldest unpublished row once that row
  is a health event, and every execution event staged after it, the activity events
  included, waits behind it until the stream exists. \
  Enforced in: `services/execution/app/main.py` (`_ensure_health_stream`, `_start_consumer_and_streams`) \
  Pinned by: `services/execution/tests/test_main.py` (`test_lifespan_starts_consumer_immediately_when_schema_ready`, `test_ensure_health_stream_failure_says_health_events_wait_in_the_outbox`); `services/execution/tests/test_nats_consumer_full.py` (`test_setup_failure_keeps_the_connection_for_the_stream_ensures`)
- **OPS-NATS-15.** Reservations owns `HERD_RESERVATIONS` (`herd.reservations.*`) and
  declares it with `ensure_stream` and `NATS_STREAM_MAX_AGE_SECONDS` right after a
  successful connect (a failed connect declares nothing); a failed declaration is logged
  with the exception class name only and the service keeps running with the connection
  it has: `JetStream stream HERD_RESERVATIONS could not be created or updated (<class>);
  the connection is kept; while the stream is missing, the outbox relay stops at the
  oldest unpublished event and retries it every tick, and every later event waits behind
  it`. That is what the relay does (issue #1972): it publishes reservations' outbox
  oldest row first and ends its pass at a failed publish (OPS-OUTBOX-4, OPS-OUTBOX-6),
  and that outbox holds only `herd.reservations.*` events, so while the stream is missing
  the relay retries only the oldest of them each tick and every other waits behind it. \
  Enforced in: `services/reservations/app/main.py` (`lifespan`) \
  Pinned by: `services/reservations/tests/test_main_task_lifecycle.py` (`test_lifespan_declares_herd_reservations_with_the_configured_max_age`, `test_lifespan_declares_no_stream_when_the_connect_fails`, `test_lifespan_names_a_failed_stream_ensure_apart_from_a_failed_connect`)
- **OPS-NATS-18.** Execution owns `HERD_EXECUTION` (`herd.execution.*`, issue #1944),
  which carries the `device.activity` event on `herd.execution.activity` and the
  `provision.progress` event on `herd.execution.provision_progress` (DYN-SIGN-1), and declares it
  with `ensure_stream` and `NATS_STREAM_MAX_AGE_SECONDS`, as `HERD_HEALTH`, once its
  consumer has connected (also when the consumer's durable setup then failed); a failed
  declaration is logged with the exception class name only and the service keeps
  running: `JetStream stream HERD_EXECUTION could not be created or updated (<class>);
  the connection is kept; while the stream is missing, the outbox relay stops at the
  oldest unpublished activity event and retries it every tick, and every later
  execution event waits behind it`. That is what the relay does: it publishes
  execution's outbox oldest row first and ends its pass at a failed publish
  (OPS-OUTBOX-4, OPS-OUTBOX-6), so while `HERD_EXECUTION` is missing the outbox waits at
  its oldest unpublished row once that row is an activity event, and every execution
  event staged after it, `HERD_HEALTH`'s included, waits behind it until the stream
  exists. Reservations' activity consumer checks the stream with `ensure_stream_exists`
  through the runtime (OPS-NATS-5). \
  Enforced in: `services/execution/app/main.py` (`_ensure_execution_stream`, `_start_consumer_and_streams`) \
  Pinned by: `services/execution/tests/test_main.py` (`test_ensure_execution_stream_binds_the_activity_stream`, `test_ensure_execution_stream_is_a_no_op_without_nats`, `test_ensure_execution_stream_failure_says_activity_events_wait_in_the_outbox`, `test_lifespan_starts_consumer_immediately_when_schema_ready`); `services/execution/tests/test_nats_consumer_full.py` (`test_setup_failure_keeps_the_connection_for_the_stream_ensures`)
- **OPS-NATS-19.** Inventory owns `HERD_INVENTORY` (`herd.inventory.*`, issue #1945),
  which carries the `device.activity` event of each committed config version on
  `herd.inventory.activity` (`device-configuration.md`, CFG-VER-16). Its lifespan
  connects the outbox relay's client through `connect_nats` and declares the stream
  right after, with `ensure_stream` and `NATS_STREAM_MAX_AGE_SECONDS`, then starts the
  relay. A broker down at boot is logged `NATS unavailable (<class>); events wait in
  the outbox until the service is restarted with the broker reachable` and the service
  starts without NATS (OPS-NATS-1). A failed declaration keeps the connection and is
  logged `JetStream stream HERD_INVENTORY could not be created or updated (<class>);
  the connection is kept; while the stream is missing, the outbox relay stops at the
  oldest unpublished event and retries it every tick, and every later event waits
  behind it`. That is what the relay does: it publishes inventory's outbox oldest row
  first and ends its pass at a failed publish (OPS-OUTBOX-4, OPS-OUTBOX-6), and that
  outbox holds only `herd.inventory.*` events, so while the stream is missing the relay
  retries only the oldest of them each tick and every other waits behind it. Each line names the exception's class only, never its text
  or the broker URL. Reservations' inventory durable checks the stream with
  `ensure_stream_exists` through the runtime (OPS-NATS-5), which creates it with no max
  age when inventory has not yet; inventory's next startup updates it to the max age. \
  Enforced in: `services/inventory/app/main.py` (`_connect_nats_and_ensure_stream`, `lifespan`); `services/inventory/app/services/activity_events.py` (`INVENTORY_STREAM`, `INVENTORY_STREAM_SUBJECTS`) \
  Pinned by: `services/inventory/tests/test_main_outbox.py` (`test_startup_declares_herd_inventory_and_runs_the_relay_with_the_settings`, `test_a_broker_down_at_boot_leaves_the_events_in_the_outbox`, `test_a_failed_stream_declaration_keeps_the_connection`)
- **OPS-NATS-5.** A service that only consumes a stream checks it with `stream_info` and
  creates it, with no `max_age`, only on not-found; it never updates an existing stream's
  config, and any other error propagates. \
  Enforced in: `services/common/herd_common/jetstream.py` (`ensure_stream_exists`) \
  Pinned by: `services/common/tests/test_jetstream.py` (`test_ensure_stream_exists_existing_stream_never_calls_add_stream`, `test_ensure_stream_exists_not_found_triggers_one_add_stream_with_no_max_age`, `test_ensure_stream_exists_other_stream_info_error_propagates`, `test_ensure_stream_exists_add_stream_failure_propagates`)
- **OPS-NATS-6.** Every durable is created or updated with `add_consumer` before it is
  bound, so a changed consumer config reaches a durable that already exists on a kept
  store; the helper names the durable and fills the filter subject only when none is set. \
  Enforced in: `services/common/herd_common/jetstream.py` (`ensure_consumer`) \
  Pinned by: `services/common/tests/test_jetstream.py` (`test_ensure_consumer_sets_name_durable_name_filter_subject_and_calls_add_consumer`, `test_ensure_consumer_does_not_overwrite_an_already_set_filter_subject`, `test_ensure_consumer_tolerates_a_config_double_missing_filter_subject_attrs`); `services/execution/tests/test_nats_consumer_full.py` (`test_start_nats_consumer_success`); `services/notifications/tests/test_nats_consumer.py` (`test_start_nats_consumer_wires_both_subscriptions`); `services/integration/tests/test_nats_consumer_lifecycle.py` (`test_start_nats_consumer_wires_both_subscriptions`)
- **OPS-NATS-7.** No durable carries `backoff`; against a running stack every durable the
  services declare reports its service's configured `ack_wait` and no `backoff`. The live
  check reads its own list of durables, and a repository guard holds that list, in both
  directions, to the durables the services declare: each `DurableSubscription(...)` and
  each direct `ensure_consumer(...)` call under `services/*/app/` (the helper under its
  own name, an alias imported from any module, or a module attribute), read by an AST
  scan that also refuses a consumer bound by `pull_subscribe`, `pull_subscribe_bind`,
  `subscribe_bind`, or a `subscribe` given a `durable=`, on a durable its module does
  not declare, or on another stream than the one it declares it on when the call names
  one, and a `replace(...)` that changes a `durable` or a `stream`; the same guard holds
  the live check's expected `ack_wait` of each service to that service's
  `NATS_ACK_WAIT_SECONDS` in the test stack's compose files. The guard's
  module docstring lists what the scan does not see. By decision; issues #895, #1997. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`start_nats_consumer`); `services/common/herd_common/jetstream.py` (`run_durable_consumer`) \
  Pinned by: `tests/integration/test_nats_consumer_configs_live.py` (`test_consumers_have_real_ack_wait_and_no_backoff`); `tests/unit/test_live_durable_list.py` (`test_the_live_check_reads_every_declared_durable`, `test_the_scan_finds_every_consumer_service`, `test_the_scan_refuses_a_value_it_cannot_follow`, `test_a_pull_consumer_on_an_undeclared_durable_is_refused`, `test_a_push_consumer_on_an_undeclared_durable_is_refused`, `test_a_consumer_on_another_stream_than_its_declaration_is_refused`, `test_a_replace_that_changes_a_durable_or_stream_is_refused`, `test_the_live_lists_are_compared_both_ways`, `test_the_expected_ack_wait_is_held_to_the_services_and_the_stack`)
- **OPS-NATS-8.** A NAK's delay for delivery n is entry n of the schedule, clamped to the
  last entry; a missing or non-positive count takes the first entry, and an empty
  schedule raises. \
  Enforced in: `services/common/herd_common/jetstream.py` (`nak_delay`) \
  Pinned by: `services/common/tests/test_jetstream.py` (`test_nak_delay_maps_each_delivery_to_its_schedule_entry`, `test_nak_delay_clamps_num_delivered_past_schedule_length`, `test_nak_delay_falls_back_to_first_entry_for_non_positive_or_missing`, `test_nak_delay_empty_schedule_raises`)
- **OPS-NATS-9.** `NATS_NAK_BACKOFF_SECONDS` is a comma-separated list of non-negative
  integers (default `1,5,15,60,120`); an empty list, an empty entry, a non-integer, or a
  negative entry refuses to load, naming the entry. \
  Enforced in: `services/common/herd_common/jetstream.py` (`parse_nak_backoff_schedule`, `NakBackoffSchedule`); `services/execution/app/config.py` (`Settings`); `services/notifications/app/config.py` (`Settings`); `services/integration/app/config.py` (`Settings`); `services/reservations/app/config.py` (`Settings`) \
  Pinned by: `services/common/tests/test_jetstream.py` (`test_parse_nak_backoff_schedule_from_comma_string`, `test_parse_nak_backoff_schedule_strips_whitespace`, `test_parse_nak_backoff_schedule_rejects_empty_string`, `test_parse_nak_backoff_schedule_rejects_empty_entry`, `test_parse_nak_backoff_schedule_rejects_non_integer_entry`, `test_parse_nak_backoff_schedule_rejects_negative_entry`); `services/execution/tests/test_config_nak_backoff.py` (`test_every_documented_text_form_loads_from_the_environment`, `test_the_default_schedule_is_unchanged`, `test_a_malformed_text_value_refuses_to_load_naming_the_entry`); `services/notifications/tests/test_config_nak_backoff.py` (`test_every_documented_text_form_loads_from_the_environment`, `test_the_default_schedule_is_unchanged`, `test_a_malformed_text_value_refuses_to_load_naming_the_entry`); `services/integration/tests/test_config_nak_backoff.py` (`test_every_documented_text_form_loads_from_the_environment`, `test_the_default_schedule_is_unchanged`, `test_a_malformed_text_value_refuses_to_load_naming_the_entry`); `services/reservations/tests/test_activity_consumer.py` (`test_a_malformed_nak_schedule_stops_settings_from_loading`, `test_a_nak_schedule_is_normalized`)
- **OPS-NATS-17.** A `NATS_NAK_BACKOFF_SECONDS` value that is not text (a number, list,
  object, boolean, or null handed to Settings; in `config.json` a null is unset) refuses
  to load with one pydantic `ValidationError` located at `nats_nak_backoff_seconds`,
  `Input should be a valid string [type=string_type]`, in execution, notifications, and
  integration, because `NakBackoffSchedule` validates after pydantic's own type check. The shared
  parser refuses any value that is not a `str` with a `ValueError` naming only its type,
  so a validator that hands it raw input still gives a `ValidationError` at its field
  (issue #1872). \
  Enforced in: `services/common/herd_common/jetstream.py` (`parse_nak_backoff_schedule`, `NakBackoffSchedule`); `services/execution/app/config.py` (`Settings`); `services/notifications/app/config.py` (`Settings`); `services/integration/app/config.py` (`Settings`) \
  Pinned by: `services/common/tests/test_jetstream.py` (`test_parse_nak_backoff_schedule_refuses_a_value_that_is_not_text`, `test_parse_nak_backoff_schedule_refusal_inside_a_before_validator_names_the_field`); `services/execution/tests/test_config_nak_backoff.py` (`test_a_value_that_is_not_text_refuses_to_load_naming_the_setting`); `services/notifications/tests/test_config_nak_backoff.py` (`test_a_value_that_is_not_text_refuses_to_load_naming_the_setting`); `services/integration/tests/test_config_nak_backoff.py` (`test_a_value_that_is_not_text_refuses_to_load_naming_the_setting`, `test_a_config_file_value_that_is_not_text_stops_the_service_naming_the_setting`, `test_a_config_file_text_value_loads_and_null_leaves_the_default`)
- **OPS-NATS-10.** `NATS_ACK_WAIT_SECONDS` below 2 refuses to load, with the text
  `NATS_ACK_WAIT_SECONDS must be at least 2 seconds`, which never holds the refused
  value, and the in-progress heartbeat runs at exactly half of it, by true division. \
  Enforced in: `services/common/herd_common/jetstream.py` (`validate_ack_wait_seconds`, `AckWaitSeconds`, `MIN_ACK_WAIT_SECONDS`, `heartbeat_interval`) \
  Pinned by: `services/common/tests/test_jetstream.py` (`test_validate_ack_wait_accepts_the_minimum_and_above`, `test_validate_ack_wait_refuses_below_the_minimum_with_pinned_wording`, `test_heartbeat_interval_is_exactly_half_of_ack_wait`, `test_heartbeat_interval_never_floors_to_zero_at_the_minimum_ack_wait`)
- **OPS-NATS-11.** A fetched batch is processed in order while every unsettled message,
  the running one and any queued behind it, gets `in_progress` each interval; a message
  leaves the heartbeat when its handler returns or raises, a raising handler does not stop
  the batch, a failed heartbeat is ignored, and the heartbeat task is always cancelled
  and awaited, letting a shutdown cancel propagate. \
  Enforced in: `services/common/herd_common/jetstream.py` (`process_batch_with_heartbeat`, `keep_messages_alive`) \
  Pinned by: `services/common/tests/test_jetstream.py` (`test_keep_messages_alive_heartbeats_until_settled_or_cancelled`, `test_keep_messages_alive_swallows_in_progress_errors`, `test_process_batch_settles_in_order_and_survives_a_raising_message`, `test_process_batch_cancelled_mid_message_leaks_no_task`, `test_process_batch_cancel_while_stopping_heartbeat_still_propagates`)
- **OPS-NATS-12.** Every module that calls `pull_subscribe(` runs its batches through
  `process_batch_with_heartbeat`, keeps no heartbeat of its own, and takes its ack wait
  from settings and its heartbeat from `heartbeat_interval`. A module that calls the
  shared runtime `run_durable_consumer` instead hands it `ack_wait` from settings and
  binds no durable itself, and the runtime takes its heartbeat cadence and every
  durable's `ack_wait` from its one `ack_wait` parameter (issue #1350; the guard's
  `runtime_wiring_problems` reads `herd_common/jetstream.py` for that). The repository guard
  refuses an own heartbeat by an AST scan: any call to `keep_messages_alive` under its
  own name, `_keep_messages_alive`, an import alias, or a module attribute, and any
  `.in_progress(` call (what a hand-rolled heartbeat loop must make); a mention in a
  comment or docstring is not a call and does not count (#1145). The same scan requires
  a call to the shared `process_batch_with_heartbeat` (own name, import alias, or module
  attribute; an import, a comment, or a local function of that name is not one), an
  interval that is `heartbeat_interval` of `settings.nats_ack_wait_seconds`, directly or
  through names their scope binds exactly once (a rebinding from a nested function
  through `global` or `nonlocal` counts as a second binding), at least one place in the
  module that sets `ack_wait`, and that same configured value at every `ack_wait`
  setting the scan reads (a call keyword, a key of a call's last `**{...}` dict literal,
  or an assignment to an `.ack_wait` attribute), with `ack_wait` present on every
  `ConsumerConfig` call; an own fraction, a literal, a cast, or a reassigned name fails.
  The scan follows names within one module and does not judge whether the code is
  reached; the guard's module docstring lists those limits and the settings of
  `ack_wait` it does not read (a tuple, `for`, or `with` target, a `**` dict that is not
  a call's last, a config built from a dict by `ConsumerConfig.from_response`) (#1158). \
  Enforced in: `services/common/herd_common/jetstream.py` (`process_batch_with_heartbeat`, `heartbeat_interval`) \
  Pinned by: `tests/unit/test_consumer_heartbeat_wiring.py` (`test_consumer_modules_are_discovered`, `test_no_pull_consumer_module_keeps_an_inline_heartbeat`, `test_every_pull_consumer_module_uses_the_shared_heartbeat`, `test_every_pull_consumer_module_takes_ack_wait_and_heartbeat_from_one_source`, `test_the_converted_consumers_run_on_the_shared_runtime`, `test_a_runtime_user_keeps_no_pull_consumer_of_its_own`, `test_wiring_scan_flags_a_runtime_user_that_is_not_wired`, `test_runtime_scan_flags_every_way_to_split_the_heartbeat_from_ack_wait`, `test_the_shared_runtime_derives_the_heartbeat_and_ack_wait_from_one_value`)
- **OPS-NATS-13.** Under `make prod` the broker stores JetStream state in the `nats-data`
  volume (`-sd /data`), so streams, unconsumed events, dead letters, and consumer
  positions survive a recreate; the dev and gate stacks point the store at an unmounted
  directory, so every recreate starts every stream empty. By decision; issue #620. \
  Enforced in: `docker-compose.yml` (`nats-data`); `docker-compose.override.yml` (`nats-ephemeral`) \
  Pinned by: none
- **OPS-NATS-14.** The `nats` image carries no CLI; operator commands run from a
  `natsio/nats-box` container on the stack network, and no tracked document runs the
  CLI inside the `nats` service. \
  Enforced in: `docs/OPERATIONS.md` (`nats-box`) \
  Pinned by: `tests/unit/test_docs_nats_cli_form.py` (`test_no_tracked_doc_runs_the_nats_cli_inside_the_nats_service`, `test_nats_service_image_is_the_cli_less_server_image`, `test_operations_dlq_section_uses_nats_box`)
- **OPS-NATS-16.** The shared durable-consumer runtime (`run_durable_consumer`, issue
  #1350; notifications, integration, and reservations' activity consumer run on it,
  execution does not yet) makes one
  start attempt inline and, when it leaves any durable not running, retries in a
  background task with no restart, by decision on #1593: the waits are
  `CONSUMER_START_RETRY_FIRST_SECONDS` (1) doubled each time up to
  `CONSUMER_START_RETRY_MAX_SECONDS` (60), forever until every durable runs or the
  service stops, starting over at the first wait after an attempt that connected or
  started a durable. A retry connects only when there is no connection and sets up only
  the durables not running. Each failure line is logged once per attempt class (the
  step, the durable or stream, and the error label), with the class name only. While the
  retry keeps failing, the first failed attempt `CONSUMER_START_RETRY_REMINDER_SECONDS`
  (300) or more after the first failure, or after the previous reminder, logs one
  WARNING reminder naming the durables not running, the whole seconds since the first
  failure, and the latest attempt's error class (class name only, never the URL or the
  exception text), so the log still says the consumers are down after the once-per-class
  lines have rotated out; no reminder follows the start or the shutdown. A retried
  connect passes `connect_nats(..., quiet_first_connect=True)`, which hands the NATS
  client an `error_cb` that logs nothing while that connect runs, so the client's own
  `nats: encountered error` traceback is not logged for each failed try of a retry; the
  first, inline connect, every other `connect_nats` caller, and an established
  connection's errors log that line as the client's default callback does. A crash of
  the retry task is logged by class (`background_tasks.log_task_crash`). Shutdown
  (`stop_durable_consumer`) cancels the retry first, also mid-wait or mid-connect, then
  each loop, then closes the connection, and returns without waiting for a handler. \
  Enforced in: `services/common/herd_common/jetstream.py` (`run_durable_consumer`, `stop_durable_consumer`, `consumer_start_retry_delays`, `log_consumer_start_reminder`, `connect_nats`, `CONSUMER_START_RETRY_FIRST_SECONDS`, `CONSUMER_START_RETRY_MAX_SECONDS`, `CONSUMER_START_RETRY_REMINDER_SECONDS`, `CONSUMER_START_RETRY_TASK_ATTR`) \
  Pinned by: `services/common/tests/test_durable_consumer_runtime.py` (`test_the_retry_waits_double_from_the_first_delay_up_to_the_cap`, `test_a_retry_schedule_without_0_lt_first_le_cap_is_refused`, `test_a_bad_retry_schedule_is_refused_before_any_connect`, `test_a_failed_connect_is_retried_with_backoff_until_it_connects`, `test_the_retry_wait_never_exceeds_the_cap`, `test_a_different_failure_class_is_logged_again`, `test_a_failed_setup_retries_only_the_durables_not_running`, `test_an_attempt_that_makes_progress_restarts_the_backoff`, `test_stop_during_a_retry_wait_returns_and_nothing_connects_after`, `test_stop_during_a_retried_connect_returns_with_nothing_running`, `test_a_cancelled_inline_attempt_propagates_and_leaves_no_retry`, `test_a_retry_that_crashes_is_logged_by_class_and_stop_still_closes`, `test_a_setup_failure_is_logged_once_per_durable`, `test_a_stream_check_failure_is_logged_once_per_stream`, `test_only_a_retried_connect_is_quieted`, `test_a_reminder_is_logged_at_the_interval_until_the_start_succeeds`, `test_a_reminder_names_only_the_durables_still_not_running`, `test_stop_ends_the_reminders`, `test_a_bad_reminder_interval_is_refused_before_any_connect`); `services/common/tests/test_nats_connect.py` (`test_a_quiet_first_connect_logs_no_client_traceback_per_failed_try`, `test_a_quiet_first_connect_logs_the_established_connections_errors_as_the_client_does`, `test_the_quiet_callback_logs_what_the_clients_default_logs`); `services/integration/tests/test_nats_connect_real_client.py` (`test_a_broker_that_comes_up_late_starts_the_consumers_without_a_restart`); `services/notifications/tests/test_nats_connect_real_client.py` (`test_a_broker_that_comes_up_late_starts_the_consumers_without_a_restart`); `tests/integration/test_consumer_start_retry_live.py` (`test_consumers_started_while_nats_was_down_start_when_it_returns`)

**Out of scope.** Each consumer's own subjects, `max_deliver`, dead-letter routing, and
use of the schedule (`provisioning-and-wiring.md`, WIRE-CONSUME-1 to WIRE-CONSUME-15, and
`integration.md`); broker authentication, which does not exist (OPS-GUARD-3).

### 8.10 Device health polling

**What it does.** An admin who gives a device or its template a poll interval gets that
device polled in the background: the execution service logs in, asks for status, logs
out, records the result, backs off from a device that keeps failing, and announces when a
device goes bad or recovers. Devices under a live reservation can be polled on a
different cadence from idle ones.

**Surfaces.** `services/execution/app/services/health_scheduler.py`, started from
`services/execution/app/main.py`; the inventory registry route (`inventory.md`,
INV-POLL-3); the event in section 6.

**Rules.**

- **OPS-POLL-1.** The scheduler runs when `HEALTH_POLL_SCHEDULER_ENABLED` is on, one tick
  every `HEALTH_POLL_SCHEDULER_TICK_SECONDS`; a failed tick backs off by doubling to the
  larger of ten ticks and 300 seconds, a healthy tick resets it, and a crash of the task
  is logged. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`start_health_scheduler`, `run_health_scheduler_loop`) \
  Pinned by: `services/execution/tests/test_health_scheduler_registry.py` (`test_start_health_scheduler_disabled_is_noop`, `test_start_and_stop_health_scheduler_roundtrip`, `test_loop_tick_failure_backs_off`, `test_start_health_scheduler_surfaces_crash`, `test_loop_cancelled_mid_tick_exits`)
- **OPS-POLL-2.** The registry of devices to poll is read from inventory at most once per
  `HEALTH_POLL_REGISTRY_REFRESH_SECONDS`; no internal token, a transport error, a
  non-200, or an unusable body keeps the previous registry. A body is unusable when
  `read_json_body` refuses it (not JSON, nested past the decoder's recursion limit, or
  not a list) or when it holds rows of which not one is usable, but for the case below:
  read as an empty registry, it would stop every poll. A row is usable when it has a UUID
  `device_id` and a JSON integer `resolved_interval_seconds` at or above 30
  (`MIN_REGISTRY_INTERVAL_SECONDS`, execution's own copy of inventory's floor, INV-POLL-2;
  a boolean, a string, and a number with a fraction are not integers). An empty list is an
  honest empty registry, and so is a list whose every row has a UUID and a JSON integer
  below 30: there is nothing to poll. Every row of a body that is taken but is not usable
  is skipped, and one warning per refresh gives the number skipped. The
  log carries the status, the exception class, or `read_json_body`'s reason, never the
  body (issue #2032). Between two reads a tick adds a device to the registry when
  inventory's answer about its due row names a usable interval (OPS-POLL-4), the value a
  read at that moment would give (INV-POLL-3); the next read that succeeds replaces the
  whole registry, so a device whose interval was removed meanwhile is dropped then. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`_fetch_registry`, `_refresh_registry_if_due`, `_usable_registry_row`, `_readable_registry_row`, `_usable_interval`, `MIN_REGISTRY_INTERVAL_SECONDS`) \
  Pinned by: `services/execution/tests/test_health_scheduler_registry.py` (`test_fetch_registry_no_token_returns_none`, `test_fetch_registry_transport_error_returns_none`, `test_fetch_registry_non_200_returns_none`, `test_fetch_registry_malformed_json_returns_none`, `test_fetch_registry_parses_rows_and_skips_bad_ones`, `test_refresh_registry_skips_when_not_due`, `test_refresh_registry_fetch_failure_leaves_cache`); `services/execution/tests/test_peer_body_reads.py` (`test_an_unusable_registry_answer_keeps_the_previous_registry`, `test_an_empty_list_is_an_honest_empty_registry`, `test_rows_all_below_the_floor_are_an_honest_answer_with_nothing_to_poll`, `test_a_row_without_a_usable_id_or_interval_is_skipped`, `test_a_refused_registry_read_logs_the_status_only`); `services/execution/tests/test_health_row_removal.py` (`test_a_registry_answer_with_no_usable_row_puts_off_no_due_row`); `services/execution/tests/test_health_first_poll.py` (`test_a_usable_interval_registers_the_device_and_polls_it_in_the_same_tick`, `test_the_next_registry_read_wins_over_what_an_answer_named`)
- **OPS-POLL-3.** A refreshed registry seeds an `UNKNOWN` status row, due now, for every
  device that has none. The insert names only those devices: one that named a device with
  a row would wait for any transaction that is updating the row, `ON CONFLICT DO NOTHING`
  or not. What the refresh does with the rows that exist is OPS-POLL-16 for devices the
  registry does not list and OPS-POLL-17 for those it does: the row of a listed device that
  was never polled is made due now too, so a first poll does not depend on whether a
  booking had inserted the row already (issue #2277). \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`_seed_missing_status_rows`) \
  Pinned by: `services/execution/tests/test_health_scheduler_registry.py` (`test_refresh_registry_success_updates_cache_and_seeds`, `test_seed_missing_status_rows_inserts_new_and_skips_existing`, `test_seed_missing_status_rows_falls_back_to_per_row`); `services/execution/tests/test_health_shortened_interval_live_pg.py` (`test_a_refresh_never_waits_for_a_booking_that_holds_a_row`)
- **OPS-POLL-4.** A tick has two shares, so a row of a device outside the registry never
  takes a poll's place (issue #2189). The tick reads the ids of all due rows, oldest due
  first, without a lock and sorts them by its registry. It takes up to 500 rows of
  devices not in the registry (`UNREGISTERED_ROWS_PER_TICK`, the ids one batch read
  takes) and then, apart from those, up to `HEALTH_POLL_BATCH_SIZE` rows of registered
  devices to poll. Each share is taken oldest due first with `FOR UPDATE SKIP LOCKED`,
  only while the row is still due: a row another writer holds is passed over for the next
  one and stays due. \
  A device not in the registry has no poll interval, was deleted, or got its interval
  after this poller last read the registry. The tick pushes the rows it takes of such
  devices one refresh period ahead under those locks, commits, and then asks inventory
  about all of them in one request (OPS-POLL-15). What the answer says of a device
  decides its row:
  - The device does not exist: the row is removed (OPS-POLL-15).
  - `resolved_poll_interval_seconds` is an interval a registry read would keep (OPS-POLL-2:
    a JSON integer at or above 30): the device joins this poller's registry with that
    interval, its row gets back the due time it had, and it is among the registered
    devices this same tick takes its polls from, in due order (issue #2216).
  - The field is null: the device has no interval, and its row stays one refresh period
    ahead, so it is asked about at most once in one.
  - The field holds anything else (below 30, or not a JSON integer): the row stays one
    refresh period ahead too, and one warning per answer gives the number of devices
    skipped so and no value.
  - The field is missing: inventory predates it, and the row stays one refresh period
    ahead, as in every release before the field.

  So no poller puts off a device that has a usable interval, whenever each of them last
  read the registry, while inventory answers that question and names the field. A row
  that is put off before its device gets an interval waits for the next tick that finds it
  due, at most one refresh period ahead, or for the next registry read of any poller,
  which lists the device, whichever comes first: that read makes the row of a device never
  polled due at once (issue #2277), and one of a device polled before it pulls to within
  the longest wait its interval and failure count allow (both OPS-POLL-17). When inventory
  does not answer (OPS-POLL-15), when giving the due time back fails (OPS-POLL-14), or when
  the poller stops in between, the row stays one refresh period ahead, or until a registry
  read that lists the device makes it due or pulls it closer, if that is sooner
  (OPS-POLL-17). \
  The due time is given back by one statement and one commit per device, only to a row
  that was not polled since, whose time is later than that due time, and whose poll is
  not running (OPS-POLL-5). The row may hold the time the tick wrote or an earlier one
  that a booking (OPS-TIER-3) or another poller's registry refresh (OPS-POLL-17) pulled it
  to meanwhile: both saw the tick's time and not the due one. A row a peer has polled, or
  has claimed, is left to it, whatever the tier and the in-use interval (issue #2278). \
  Until the registry has been read once since the service started, a tick takes no row
  outside it and polls nothing: the empty registry lacks every device, and the tick
  would ask about the whole fleet. While later registry reads fail and the batch read
  answers, polls go on for every device with an interval and a row; one with no row gets it
  from the next read that succeeds (OPS-POLL-3) or from a booking (OPS-TIER-3). \
  How late a poll starts: a due row of a device this poller's registry lists, with r such
  rows due no later than it, is taken at the latest in tick
  floor(r / `HEALTH_POLL_BATCH_SIZE`) + 1 after it comes due, so in the first one while r
  is below that size, however many rows of devices outside the registry exist. The due
  row of a device with a usable interval that this poller's registry does not list joins
  those rows in tick floor(u / 500) + 1, where u is the number of rows outside the
  registry due no later than it, so in the first one while u is below 500. A tick follows
  the one before it by `HEALTH_POLL_SCHEDULER_TICK_SECONDS` plus that tick's own work, of
  which the rows outside the registry are at most one request (10 seconds at worst) and
  one statement for each of up to 500 rows, plus the updates of OPS-POLL-16 and
  OPS-POLL-17 in a tick that refreshes the registry. A row whose lock another writer holds just then, or that
  another poller is asking about, is left for the first tick that finds it free. \
  The other share keeps up with 500 rows for each tick of a refresh period, about 5000
  rows at the defaults. Past that each row waits its turn, so it is asked about less than
  once a refresh; polls of registered devices do not wait. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`_due_ids`, `_due_rows`, `UNREGISTERED_ROWS_PER_TICK`, `run_tick`, `_usable_intervals`, `_make_due_again`); `services/execution/app/services/device_absence.py` (`ask_inventory_about`, `DevicesAnswer`) \
  Pinned by: `services/execution/tests/test_health_scheduler.py` (`test_due_ids_returns_only_rows_in_the_past`); `services/execution/tests/test_health_scheduler_scale.py` (`test_run_tick_claims_at_most_batch_size`, `test_run_tick_skips_device_dropped_from_registry`); `services/execution/tests/test_health_scheduler_registry.py` (`test_loop_pushes_forward_device_dropped_from_registry`); `services/execution/tests/test_health_row_removal.py` (`test_one_tick_asks_once_for_every_row_that_left_the_registry`, `test_a_tick_polls_the_registered_row_beside_the_unregistered_ones`, `test_a_poll_starts_by_the_first_tick_after_it_is_due_beside_any_number_of_other_rows`, `test_polls_past_the_batch_start_in_due_order_whatever_else_is_due`, `test_an_existing_device_outside_the_registry_is_asked_about_once_a_refresh`, `test_before_the_registry_is_read_once_a_tick_defers_no_row`, `test_a_tick_asks_inventory_one_request_at_most`); `services/execution/tests/test_health_row_removal_live_pg.py` (`test_a_tick_passes_over_a_bookings_locked_rows_and_fills_both_shares`, `test_two_ticks_at_once_ask_about_different_rows_a_full_share_each`, `test_a_tick_leaves_the_rows_a_peer_took_after_its_read`, `test_ticks_refreshes_and_bookings_at_once_lose_no_row_and_poll_no_device_twice`); `services/execution/tests/test_health_first_poll.py` (`test_a_second_poller_with_an_older_registry_makes_no_first_poll_late`, `test_a_device_booked_before_the_next_registry_read_is_polled_in_the_next_tick`, `test_a_row_put_off_before_the_device_got_its_interval_is_put_off_no_further`, `test_an_older_registry_puts_off_no_later_poll_either`, `test_a_device_with_no_interval_is_asked_about_at_most_once_a_refresh`, `test_a_usable_interval_registers_the_device_and_polls_it_in_the_same_tick`, `test_an_interval_a_registry_read_would_not_keep_puts_the_row_off`, `test_an_inventory_that_predates_the_field_changes_nothing`, `test_polls_go_on_while_the_registry_route_fails_and_the_batch_route_answers`, `test_before_the_first_registry_read_no_row_is_asked_about`, `test_a_learned_row_keeps_its_place_among_the_due_rows`, `test_a_new_device_waits_for_the_rows_asked_about_before_it_and_no_longer`, `test_a_booking_while_inventory_answers_does_not_delay_the_first_poll`, `test_a_row_another_poller_has_meanwhile_is_left_to_it`, `test_a_claimed_row_is_left_to_the_peer_whatever_the_in_use_interval`, `test_a_refresh_by_a_peer_while_inventory_answers_does_not_delay_the_first_poll`, `test_a_row_a_peer_made_due_earlier_keeps_the_earlier_time`); `services/execution/tests/test_health_first_poll_live_pg.py` (`test_a_second_poller_with_an_older_registry_makes_no_first_poll_late`, `test_a_device_booked_before_the_next_registry_read_is_polled_in_the_next_tick`, `test_two_pollers_at_once_poll_each_new_device_once_and_lose_no_row`, `test_a_due_time_given_back_behind_a_booking_leaves_the_row_due`, `test_a_tick_that_gives_due_times_back_never_deadlocks_with_a_booking`, `test_no_row_lock_is_held_while_inventory_is_asked`); `tests/integration/test_health_first_poll.py` (`test_a_booked_device_with_a_new_interval_is_polled_in_the_next_tick`)
- **OPS-POLL-5.** A poll first claims its row with a conditional update that moves
  `next_poll_at` five minutes ahead only while the row is still due; a lost claim skips
  the poll, so concurrent ticks and replicas poll each device once. The claim writes the
  same time to `claimed_until`, and the poll clears it when it writes its outcome. A row
  whose `claimed_until` is in the future is one whose poll is running, or died: its
  `next_poll_at` alone looks like the schedule of any device polled every five minutes.
  OPS-POLL-4 and OPS-POLL-17 leave such a row alone. A poller of a release without the
  column claims without writing it, so beside one a row it is polling can still be pulled
  closer, or, during the device's first poll, made due. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`_claim_row`, `_not_claimed`, `fire_poll`, `CLAIM_WINDOW`); `services/execution/app/models/device_health_status.py` (`DeviceHealthStatus`); `services/execution/migrations/versions/0032_health_row_claimed_until.py` (`upgrade`) \
  Pinned by: `services/execution/tests/test_health_shortened_interval.py` (`test_a_read_during_a_poll_leaves_the_device_to_that_poll`, `test_a_poll_that_ends_clears_its_claim_whatever_its_outcome`); `services/execution/tests/test_health_shortened_interval_live_pg.py` (`test_a_refresh_during_a_poll_leaves_the_device_to_it`); `services/execution/tests/test_health_scheduler.py` (`test_claim_row_wins_when_still_due`, `test_claim_row_loses_when_already_claimed`); `services/execution/tests/test_health_scheduler_scale.py` (`test_sequential_ticks_do_not_double_poll`, `test_concurrent_ticks_claim_each_row_exactly_once`); `services/execution/tests/test_health_scheduler_registry.py` (`test_loop_skips_when_claim_lost`)
- **OPS-POLL-6.** At most `HEALTH_POLL_MAX_CONCURRENCY` polls run at once in a replica,
  the claim is taken only after a slot is free, and the tick waits for all its polls; a
  setting above the default thread pool size logs a warning at start. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`run_tick`, `_warn_if_concurrency_exceeds_pool`) \
  Pinned by: `services/execution/tests/test_health_scheduler_scale.py` (`test_run_tick_bounds_concurrency_to_k`, `test_run_tick_default_concurrency_is_sequential`, `test_concurrency_over_thread_pool_warns`, `test_concurrency_at_pool_size_does_not_warn`)
- **OPS-POLL-7.** A poll reads the device and its template, then runs the driver's
  `login`, `status`, and `logout` as the nil user, each run's initiator `health_poll`
  (CFG-RUN-10): a read failure (a device inventory
  answered with `field_data_withheld` true included, which runs no driver,
  CFG-EXEC-17; a 404 on the device only when inventory does not confirm that the device
  is gone, OPS-POLL-15) or a failed `login` is `UNREACHABLE`, a failed `status` is `DEGRADED`, success is `HEALTHY`, and a failed or
  raising `logout` changes nothing. Success is judged by the driver result, not only the
  sandbox. A `status` run that ends `SUCCESS` is still a failed `status`, so `DEGRADED`
  with the failure counted (OPS-POLL-8), when its stored output decodes to a JSON object
  that holds a `reachable` key with a falsy value (false, 0, an empty string, null, an
  empty list or object), either at the top level or inside a JSON object under the key
  `output` (#1694). The run itself stays `SUCCESS` with that output (CFG-RUNSTATE-4). No
  stored output, text that is not JSON, JSON that is not an object, and an object with
  no `reachable` key in either place keep the run's verdict, so a driver that never
  reports reachability is judged by the run alone. Only the `status` answer is read: a
  `login` or `logout` answer holding a falsy `reachable` changes nothing. The reading is
  one public predicate, `status_output_says_unreachable`, which the device check
  applies too (OPS-HEALTH-9, #1702). \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`fire_poll`, `SYSTEM_POLL_USER_ID`); `services/execution/app/services/execution_service.py` (`status_output_says_unreachable`) \
  Pinned by: `services/execution/tests/test_execution_service_edges.py` (`test_status_output_says_unreachable_table`); `services/execution/tests/test_health_scheduler.py` (`test_fire_poll_login_failure_marks_unreachable`, `test_fire_poll_status_success_marks_healthy`, `test_fire_poll_status_non_success_marks_degraded`, `test_fire_poll_logout_failure_does_not_mask_outcome`, `test_fire_poll_fetch_device_failure_marks_unreachable`, `test_fire_poll_driver_result_status_failure_marks_degraded`, `test_fire_poll_driver_result_login_failure_marks_unreachable`, `test_fire_poll_status_reachable_false_marks_degraded`, `test_fire_poll_status_falsy_reachable_fails_poll`, `test_fire_poll_status_without_falsy_reachable_stays_healthy`, `test_fire_poll_status_output_that_does_not_decode_stays_healthy`, `test_fire_poll_reads_reachability_on_the_status_run_only`, `test_fire_poll_status_reachable_false_stages_bad_news_then_recovery`); `services/execution/tests/test_health_poll_audit.py` (`test_poll_runs_are_audited_as_the_nil_user`); `services/execution/tests/test_device_field_data_withheld.py` (`test_the_health_poll_records_a_withheld_device_unreachable_and_drives_nothing`, `test_the_health_poll_drives_the_same_device_when_nothing_is_withheld`)
- **OPS-POLL-8.** A failed poll adds one to `consecutive_failures` and a successful one
  resets it to zero; the row records the status, the last run id, and the poll time. The
  row is read under its lock, and a poll that finds no row writes nothing and stages no
  event: a claimed row is expected to be missing only when a peer removed it for a
  device that no longer exists (OPS-POLL-15). \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`fire_poll`) \
  Pinned by: `services/execution/tests/test_health_scheduler.py` (`test_fire_poll_resets_failures_on_recovery`); `services/execution/tests/test_health_row_removal.py` (`test_a_poll_that_ends_after_its_row_was_removed_writes_nothing`); `services/execution/tests/test_health_row_removal_live_pg.py` (`test_a_poll_that_ends_behind_an_uncommitted_removal_writes_nothing`)
- **OPS-POLL-9.** The next poll is one interval away while the failure count is at or
  below `HEALTH_POLL_MAX_CONSECUTIVE_FAILURES`; past it the interval doubles per extra
  failure, capped at `HEALTH_POLL_BACKOFF_CAP_SECONDS`, plus up to half an interval of
  jitter. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`_next_poll_at`) \
  Pinned by: `services/execution/tests/test_health_scheduler.py` (`test_next_poll_at_uses_base_interval_within_threshold`, `test_next_poll_at_uses_base_interval_at_exactly_threshold`, `test_next_poll_at_backoff_kicks_in_past_threshold`, `test_next_poll_at_backoff_capped`)
- **OPS-POLL-10.** Templates read by the poller are cached per template for
  `TEMPLATE_CACHE_TTL_SECONDS`; a failed read is not cached. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`_fetch_template_cached`) \
  Pinned by: `services/execution/tests/test_health_scheduler_template_cache.py` (`test_two_calls_within_ttl_fetch_once`, `test_call_after_ttl_expiry_refetches`, `test_different_template_ids_are_cached_independently`, `test_failed_fetch_is_not_cached_as_permanent_negative`, `test_fire_poll_shares_template_cache_across_devices`)
- **OPS-POLL-11.** When the failure count rises from below the threshold to at or above it
  (`bad_news`), or a poll succeeds after a failure that was reported (`recovery`), the poll
  stages `herd.health.status_changed` in the same transaction as the status update. So a
  recovery is sent exactly when the failure it ends was reported (issue #2329), except
  that nothing is sent while notifications are off (OPS-POLL-12): a reported failure that
  ends then ends without one, and none is sent later. A device
  that stays above the threshold, a failure that ends below it, and a healthy repeat stage
  nothing, and lowering the threshold at runtime does not fire again: a device whose count
  passed the new threshold before is reported neither as failed nor as recovered, if its
  failure was not reported under the old one. A threshold raised above the count of a
  reported failure is reached again, and `bad_news` staged again, when the failure goes on. \
  Whether the failure was reported is stored on the row (`failure_reported`): the poll that
  stages `bad_news` sets it in that same transaction, and a successful poll clears it. The
  count does not say it, since the threshold can have changed and notifications can have
  been off in between. A row that no poll has written since execution migration 0033 holds
  NULL, and its next poll settles it once: reported when the count is at or above the
  threshold and notifications are on, by the settings in force then. That is wrong only
  for a failure that was going on during the upgrade and whose threshold or notification
  setting was changed while it lasted. A poller of a release without the column reports a
  failure and does not record it, so when one still runs beside a new one, a failure it
  reported on a row that no longer holds NULL ends without a recovery. A record is read
  only while the failure count is above zero, so one that such a poller left behind
  reports no second recovery. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`_decide_transition`, `fire_poll`, `HEALTH_NATS_SUBJECT`); `services/execution/app/models/device_health_status.py` (`DeviceHealthStatus`); `services/execution/migrations/versions/0033_health_row_failure_reported.py` (`upgrade`) \
  Pinned by: `services/execution/tests/test_health_scheduler.py` (`test_enqueue_on_threshold_crossing`, `test_enqueue_shares_transaction_with_status_update`, `test_no_enqueue_below_threshold`, `test_no_re_enqueue_on_continued_failure`, `test_enqueue_on_recovery`, `test_no_enqueue_healthy_to_healthy`, `test_decide_transition_over_every_old_count`, `test_decide_transition_bad_news_crossing_above_threshold`, `test_decide_transition_threshold_lowered_at_runtime`, `test_fire_poll_status_reachable_false_stages_bad_news_then_recovery`); `services/execution/tests/test_health_recovery_notice.py` (`test_a_failure_nobody_was_told_about_ends_in_silence`, `test_a_reported_failure_ends_in_one_recovery`, `test_a_recovery_is_staged_exactly_when_its_failure_was`, `test_a_failure_from_before_the_upgrade_is_judged_once_by_its_count`, `test_a_record_an_earlier_release_left_behind_reports_no_second_recovery`, `test_a_threshold_of_zero_reports_nothing_and_recovers_nothing`, `test_a_degraded_device_is_judged_the_same_way`, `test_a_notice_that_is_not_staged_is_not_recorded`, `test_polls_that_come_closer_together_keep_the_rule`); `services/execution/tests/test_health_row_columns_migration_live_pg.py` (`test_the_upgrade_keeps_what_was_reported_and_round_trips`); `tests/integration/test_health_alerting_flow.py` (`test_a_device_that_fails_once_and_recovers_sends_no_notification`)
- **OPS-POLL-12.** `HEALTH_POLL_NOTIFY_ENABLED` off stages no health event while polling
  continues. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`fire_poll`) \
  Pinned by: `services/execution/tests/test_health_scheduler.py` (`test_notify_disabled_knob_suppresses_enqueue`)
- **OPS-POLL-13.** Each tick logs `health_tick` with `rows_due` (every due row, whatever
  the tick takes), `rows_unregistered` (those of them whose device is not in the
  registry once inventory answered, so a device the answer added is not counted),
  `rows_claimed`, `polls_fired`, and `polls_deferred`, at INFO when anything
  was due. Until the registry has been read once since the service started,
  `rows_unregistered` is every due row and no poll fires (OPS-POLL-4). \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`run_tick`, `_due_ids`) \
  Pinned by: `services/execution/tests/test_health_scheduler_scale.py` (`test_tick_emits_structured_log`, `test_rows_due_counts_the_backlog_of_both_kinds_past_both_limits`); `services/execution/tests/test_health_first_poll.py` (`test_a_usable_interval_registers_the_device_and_polls_it_in_the_same_tick`, `test_a_new_device_waits_for_the_rows_asked_about_before_it_and_no_longer`)
- **OPS-POLL-14.** A crashed poll is logged and does not stop the tick; its row becomes due
  again when the claim window ends. A removal that fails (OPS-POLL-15) stops neither the
  other removals nor the polls of the tick: it logs one ERROR `health_row_removal_failed`
  with the device id and the exception class, and its row becomes due again at the time
  its claim or deferral gave it. The same holds for a due time that cannot be given back
  (OPS-POLL-4), whose ERROR is `health_row_left_put_off`. A deferred row is due sooner when
  a registry read that lists its device makes it due or pulls it closer before that time
  (OPS-POLL-17). \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`run_tick`, `_remove_rows_of_absent_devices`, `_make_due_again`) \
  Pinned by: `services/execution/tests/test_health_scheduler_registry.py` (`test_loop_swallows_fire_poll_crash`); `services/execution/tests/test_health_row_removal.py` (`test_a_removal_that_fails_does_not_stop_the_tick`); `services/execution/tests/test_health_first_poll.py` (`test_a_due_time_that_cannot_be_given_back_stops_neither_the_rest_nor_the_tick`)
- **OPS-POLL-15.** A health row does not outlive its device past the next tick that takes
  the row and gets an answer from inventory (issue #2134): that tick removes it, so
  `GET /device-health` neither returns nor counts it. The one answer that means the device
  does not exist is a 200 from inventory's `POST /internal/devices/batch` (internal token,
  no visibility filter, 10 seconds in all) whose body is a list of objects each with the
  UUID `id` of a device that was asked about, and which leaves the row's device out
  (INV-INT-3); an unusable poll interval in an entry does not make the answer unusable.
  It is asked for a device the registry does not list (OPS-POLL-4), and for a
  registered device whose own read answered 404. That 404 alone is not enough, because a
  server without the route and a gateway answer 404 too. Every other answer to the batch
  read (any other status, a transport error, a timeout, an unusable body, no internal
  token) removes nothing and logs one WARNING `device_absence_unknown` whose `reason` is a
  status, a fixed code, or an exception class; a device read that fails with anything but
  404, and a 404 on the template, never ask. The row then stays as OPS-POLL-4 and
  OPS-POLL-7 say. \
  The removal is one statement and one commit per device, guarded on the `next_poll_at`
  value the tick wrote when it took the row: a row rescheduled since is left to that
  schedule, whose tick asks again. It logs INFO `health_row_removed` with the device id
  and the reason `device_absent`, and stages no event and writes no run. A row that a
  booking event inserts for a device already deleted (OPS-TIER-3) is due at once and goes
  the same way. Rows that earlier releases left behind go too, with no migration. With
  `HEALTH_POLL_SCHEDULER_ENABLED` off on every replica nothing removes a row, although
  booking events still insert them. \
  How long a row can outlive its device: at most two
  `HEALTH_POLL_REGISTRY_REFRESH_SECONDS` plus the wait for two ticks, whatever poll
  interval, backoff, or tier the device had (660 seconds at the defaults: 300 twice and
  30 twice). The next successful refresh leaves the row at most one refresh away
  (OPS-POLL-16), or, when another writer holds the row's lock just then, the refresh
  after it does. A wait for a tick is longer than `HEALTH_POLL_SCHEDULER_TICK_SECONDS`
  by the time the tick before it takes. A tick takes 500 rows outside the registry
  (OPS-POLL-4), so while more are due the second wait is as many ticks as the rows taken
  before it need: the rows of N devices deleted at once, with no other such row due, are
  gone within two refreshes plus 1 + ceil(N / 500) ticks. A refresh that fails, and
  a question inventory does not answer, each add up to one more refresh and tick. \
  Enforced in: `services/execution/app/services/device_absence.py` (`ask_inventory_about`, `devices_absent_from_inventory`, `DEVICE_ABSENCE_DEADLINE_SECONDS`); `services/execution/app/services/health_scheduler.py` (`run_tick`, `fire_poll`, `DeviceAbsentError`, `_remove_rows_of_absent_devices`) \
  Pinned by: `services/execution/tests/test_health_row_removal.py` (`test_a_row_outlives_its_device_by_at_most_two_refreshes_and_two_ticks`, `test_the_row_of_a_deleted_device_is_removed_at_its_next_poll`, `test_one_tick_asks_once_for_every_row_that_left_the_registry`, `test_a_tick_with_no_absent_device_asks_nothing`, `test_an_absence_inventory_does_not_confirm_keeps_the_row`, `test_a_404_for_a_device_inventory_lists_is_a_failed_poll`, `test_a_device_read_that_fails_without_a_404_keeps_the_row`, `test_a_template_404_is_not_a_missing_device`, `test_a_row_rescheduled_after_the_claim_is_left_to_its_new_schedule`, `test_a_booking_event_after_the_removal_leaves_a_row_the_next_tick_removes`, `test_the_absence_read_without_a_token_calls_no_device_absent`, `test_the_absence_read_splits_at_inventorys_cap_and_one_failure_voids_all`, `test_the_absence_read_of_no_ids_asks_nothing`, `test_the_absence_read_is_bounded_in_total`); `services/execution/tests/test_health_row_removal_live_pg.py` (`test_a_removal_behind_a_tier_update_that_keeps_the_claim_removes_the_row`, `test_a_removal_behind_a_tier_update_that_moves_the_poll_leaves_the_row`, `test_a_booking_behind_an_uncommitted_removal_leaves_a_row_the_next_tick_removes`, `test_two_ticks_at_once_remove_each_deleted_devices_row_once`, `test_removals_and_bookings_of_the_same_devices_never_deadlock`); `tests/integration/test_health_row_of_deleted_device.py` (`test_the_health_row_of_a_deleted_device_leaves_the_admin_list`)
- **OPS-POLL-16.** A successful registry refresh makes due now every health row whose
  device is not in the new registry and whose `next_poll_at` is more than one
  `HEALTH_POLL_REGISTRY_REFRESH_SECONDS` ahead (issue #2134): normally a row scheduled
  while its device was polled, whose device was deleted or lost its interval since. The
  tick that takes it asks inventory about the device, then removes the row, keeps it one
  refresh ahead, or polls a device that got an interval since (OPS-POLL-4). A row of a registered device is
  OPS-POLL-17's, and a row outside the registry that is at most one refresh ahead keeps
  its schedule: a booked
  device with no interval is outside the registry on purpose and is asked about once per
  refresh already. A refresh that fails changes no row. \
  The rows are locked with `FOR UPDATE SKIP LOCKED`, up to 500 in one transaction, so the
  statement never waits for a row lock and cannot deadlock with a tier write that updates
  several rows at once (OPS-TIER-4). A row it skips because another writer holds the lock
  is taken at the next refresh. A failure logs one ERROR `health_rows_not_made_due` with
  the exception class and stops neither the refresh nor the tick; the rows it left are
  taken at the next refresh. \
  The number of rows one refresh makes due has no limit of its own: it is normally the
  number of devices that were deleted, or lost their interval, since they were last
  scheduled. A tick takes and asks about at most 500 of them, so N such rows need
  ceil(N / 500) ticks, and no poll waits behind them (OPS-POLL-4). \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`_refresh_registry_if_due`, `_make_unregistered_rows_due`, `MAKE_DUE_CHUNK`) \
  Pinned by: `services/execution/tests/test_health_row_removal.py` (`test_a_refresh_takes_the_far_off_rows_outside_the_registry_and_no_other`, `test_without_a_successful_refresh_no_row_is_made_due`, `test_a_failure_to_make_rows_due_stops_neither_the_refresh_nor_the_tick`, `test_rows_past_one_chunk_are_made_due_too_and_a_tick_takes_its_share`, `test_a_row_outlives_its_device_by_at_most_two_refreshes_and_two_ticks`); `services/execution/tests/test_health_row_removal_live_pg.py` (`test_a_refresh_never_waits_for_a_bookings_row_lock`, `test_a_row_a_booking_pulled_closer_during_the_refresh_keeps_that_schedule`)
- **OPS-POLL-17.** After a successful registry refresh the next poll of a device in the
  new registry is no further away than a poll that ended then could put it (issue #2276):
  one interval (OPS-TIER-2, so a tier override counts), or, past the failure threshold,
  the longest backoff for the row's failure count and that interval (OPS-POLL-9). A row
  that is further away is given the time a poll that ended then would give it. It is
  pulled earlier and never later: a lengthened interval counts from the next poll, which
  keeps its time. So a shortened interval, on the device or on its template, by a move to
  another template, by a tier override, or by a move to the other tier, takes effect
  within one `HEALTH_POLL_REGISTRY_REFRESH_SECONDS` plus that interval, whatever the old
  one was, plus the wait for a tick and for the polls due before it (OPS-POLL-4). \
  A device in the new registry that was never polled (`last_polled_at` is null) has no poll
  an interval could count from: its row, if not due yet, is made due as of the start of the
  tick that does the refresh, which can poll it (issue #2277). Such a row was
  normally put off while its device had no interval, or, although it had one, in one of the
  cases OPS-POLL-4 names: inventory did not answer or does not send the field, or the due
  time was not given back. It is made due once: a row that is due already
  keeps its time, and so its place among the due rows, at every read. \
  The rule reads the row, the new interval, and the settings in force, never what the
  registry held before. So the first read after a start finds a change made while the
  poller was down, and each read corrects a row that another poller scheduled with an
  older registry. A row scheduled with the interval and the settings in force is never
  too far away: a refresh does not undo a backoff, and one with nothing changed adds one
  read of the health rows and writes nothing. \
  A row whose poll is running keeps its claim (OPS-POLL-5), a first poll included: it has no
  `last_polled_at` either, and at the default settings its claim ends as far ahead as a row
  is put off, so `claimed_until` alone tells the two apart. Its outcome schedules the next
  poll with the interval that poll was started with, and the refresh after it pulls that
  closer. Locks and chunks are as in OPS-POLL-16: `FOR UPDATE SKIP LOCKED`, up to 500 rows
  in one transaction, each judged again as it is under its lock, so the refresh never
  waits for a row lock and cannot deadlock with a tier write. A row it skips because
  another writer holds it keeps its time until the next refresh. A failure logs one ERROR
  `health_polls_not_pulled_closer` with the exception class and stops neither the refresh
  nor the tick; the rows it left are taken at the next refresh. A refresh that fails
  changes no row. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`_refresh_registry_if_due`, `_pull_polls_closer`, `_poll_wait`, `_not_claimed`, `MAKE_DUE_CHUNK`) \
  Pinned by: `services/execution/tests/test_health_shortened_interval.py` (`test_each_change_of_an_interval_counts_from_the_next_registry_read`, `test_a_change_made_while_the_poller_was_down_is_found_at_its_first_read`, `test_a_peer_with_an_older_registry_does_not_bring_the_old_interval_back`, `test_a_registry_read_leaves_each_row_at_most_one_interval_away`, `test_a_device_outside_the_registry_is_not_pulled`, `test_a_backoff_is_recomputed_from_the_new_interval_and_never_dropped`, `test_devices_in_backoff_pulled_by_one_read_are_spread_out`, `test_a_device_in_backoff_is_polled_no_more_often_for_the_registry_reads`, `test_a_raised_threshold_ends_a_backoff_at_the_next_read`, `test_a_read_during_a_poll_leaves_the_device_to_that_poll`, `test_the_interval_in_force_is_the_tiers`, `test_a_booking_that_shortens_the_interval_without_an_override_counts_too`, `test_a_row_put_off_before_its_device_got_an_interval_is_polled_at_the_read_that_lists_it`, `test_a_put_off_row_is_polled_in_the_tick_whose_registry_read_was_slow`, `test_a_read_with_nothing_changed_adds_one_select_and_no_write`, `test_rows_past_one_chunk_are_pulled_too`, `test_a_failure_to_pull_stops_neither_the_refresh_nor_the_tick`, `test_a_failed_registry_read_pulls_nothing`, `test_the_device_health_list_shows_the_closer_poll`); `services/execution/tests/test_health_shortened_interval_live_pg.py` (`test_a_refresh_never_waits_for_a_booking_that_holds_a_row`, `test_a_refresh_leaves_a_put_off_row_a_booking_holds_to_the_next_one`, `test_two_pollers_that_list_put_off_rows_at_once_poll_each_device_once`, `test_a_row_another_writer_changed_after_the_read_is_judged_as_it_is`, `test_the_step_before_that_fails_in_the_database_does_not_stop_the_pull`, `test_refreshes_and_bookings_at_once_never_deadlock_and_move_no_poll_later`, `test_more_rows_than_one_chunk_are_pulled_in_one_refresh`, `test_a_refresh_during_a_poll_leaves_the_device_to_it`)
- **OPS-TIER-1.** A corroborated `reservation.created` moves its devices to `in_use`; a
  terminal event moves them to `idle`; `reservation.updated` moves `device_ids` to
  `in_use` and `removed_device_ids` to `idle`; any other event changes nothing. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`apply_reservation_event_tiers`, `TIER_IN_USE_EVENTS`, `TIER_IDLE_EVENTS`) \
  Pinned by: `services/execution/tests/test_health_scheduler_scale.py` (`test_reservation_created_moves_devices_in_use`, `test_terminal_events_move_devices_idle`, `test_reservation_updated_splits_kept_and_removed`, `test_unrelated_event_changes_nothing`, `test_handle_reservation_event_applies_tiers`)
- **OPS-TIER-2.** The interval for a poll is `HEALTH_POLL_IN_USE_INTERVAL_SECONDS` for an
  `in_use` row and `HEALTH_POLL_IDLE_INTERVAL_SECONDS` for any other row when that
  setting is above 0, else the registry interval. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`_effective_interval`) \
  Pinned by: `services/execution/tests/test_health_scheduler_scale.py` (`test_effective_interval_defaults_resolve_registry_interval`, `test_effective_interval_per_tier_overrides`, `test_effective_interval_single_override`, `test_run_tick_fires_with_tier_resolved_interval`)
- **OPS-TIER-3.** Moving to `in_use` with an in-use interval set pulls `next_poll_at`
  earlier, never later, and creates a missing row on the `in_use` tier (re-applying the
  tier if the registry seeder inserted the row first); moving to `idle` changes only the
  tier. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`apply_tier_transition`) \
  Pinned by: `services/execution/tests/test_health_scheduler_scale.py` (`test_in_use_transition_shortens_next_poll`, `test_in_use_transition_never_delays_a_due_row`, `test_in_use_transition_with_default_config_leaves_schedule`, `test_idle_transition_sets_tier_only`, `test_in_use_transition_inserts_missing_row`, `test_in_use_transition_survives_seeder_insert_race`)
- **OPS-TIER-4.** The tier is stored on the row, so it survives a restart, and a
  redelivered event writes the same tier again. \
  Enforced in: `services/execution/app/services/health_scheduler.py` (`apply_tier_transition`) \
  Pinned by: `services/execution/tests/test_health_scheduler_scale.py` (`test_tier_survives_restart_via_persistence`, `test_reservation_event_redelivery_is_idempotent`)
- **OPS-TIER-5.** The defaults reproduce the pre-tier cadence: batch 10, concurrency 1,
  both tier overrides 0. \
  Enforced in: `services/execution/app/config.py` (`health_poll_batch_size`, `health_poll_max_concurrency`, `health_poll_in_use_interval_seconds`, `health_poll_idle_interval_seconds`) \
  Pinned by: `services/execution/tests/test_health_scheduler_scale.py` (`test_fleet_scale_defaults_match_pre_24_behavior`)

**Out of scope.** The poll interval and its floor (`inventory.md`, INV-POLL-1 to
INV-POLL-4); the on-demand device check (8.11); the driver runs each poll records
(`device-configuration.md`); who is notified of a health event (`integration.md`).

### 8.11 Device health snapshot

**What it does.** The device page shows a colored health badge with the last poll time,
and an admin can list every device's health. Another service can also ask execution to
check one device now, through the same login, status, and logout sequence a poll runs.

**Surfaces.** `services/execution/app/routers/health.py`;
`services/execution/app/routers/executions.py` (`device_check`);
`frontend/src/components/inventory/DeviceHealthBadge.tsx` and
`frontend/src/api/health.ts`.

**Rules.**

- **OPS-HEALTH-1.** `GET /device-health/{device_id}` answers an admin with the stored
  snapshot for any device id. A non-admin gets the stored snapshot only for a device
  inside their device-group visibility, asked once of inventory
  `GET /device-groups/visible-devices` with the caller's own token and 10 seconds through
  execution's one visibility helper; any other device answers byte for byte as an id
  with no snapshot (OPS-HEALTH-2), so the answer does not tell a hidden polled device
  from an unknown id. No token, a transport error, a non-200, a body `read_json_body`
  refuses, or a body that is not `{"device_ids": [<UUID string>, ...]}` is 503
  `Could not verify device visibility; nothing was returned. Retry the request.` \
  Enforced in: `services/execution/app/routers/health.py` (`get_device_health`); `services/execution/app/services/device_visibility.py` (`resolve_caller_visibility`, `fetch_visible_device_ids`) \
  Pinned by: `services/execution/tests/test_health_endpoints.py` (`test_get_health_returns_persisted_row`, `test_get_health_available_to_non_admin`, `test_hidden_polled_device_health_answers_exactly_like_an_unknown_device`, `test_get_health_visible_set_empty_hides_every_snapshot`, `test_get_health_fails_closed_when_visibility_unanswerable`, `test_get_health_non_admin_without_token_fails_closed`, `test_get_health_admin_sees_every_row_without_a_lookup`); `tests/integration/test_execution_device_scope.py` (`test_health_read_of_a_visible_device_answers_under_its_id`, `test_health_read_of_a_hidden_device_answers_like_an_unknown_id`); `services/execution/tests/test_peer_body_reads.py` (`test_the_visibility_read_fails_closed`)
- **OPS-HEALTH-2.** A device with no snapshot answers 200 with a synthesized `UNKNOWN`
  record (no poll time, zero failures), never 404. \
  Enforced in: `services/execution/app/routers/health.py` (`get_device_health`) \
  Pinned by: `services/execution/tests/test_health_endpoints.py` (`test_get_health_unknown_device_returns_synthetic_200`)
- **OPS-HEALTH-3.** `GET /device-health` is admin only, pages with `skip` and `limit` (1
  to 500, default 50), filters by `last_status`, and orders by last poll time, newest
  first, never-polled last; rows that tie (one poll instant, or never polled, which
  every unpolled device shares) are ordered by `device_id` ascending, the table's
  primary key, so pages never overlap or skip (issue #1589). It reads the stored rows and
  asks inventory nothing, so a deleted device stays listed until a tick removes its row
  (OPS-POLL-15). \
  Enforced in: `services/execution/app/routers/health.py` (`list_device_health`) \
  Pinned by: `services/execution/tests/test_health_endpoints.py` (`test_list_health_admin_only`, `test_list_health_pagination_and_filter`); `services/execution/tests/test_list_order_tiebreak.py` (`test_device_health_list_breaks_ties_by_device_id`, `test_device_health_order_by_reads_nulls_last_on_postgres`)
- **OPS-HEALTH-4.** An unknown `last_status` filter answers 422 `Unknown last_status;
  allowed: UNKNOWN, HEALTHY, DEGRADED, UNREACHABLE` only when it matches no row. The
  detail never holds the submitted value (it read `Invalid last_status: <value>` before
  issue #1458's sweep). \
  Enforced in: `services/execution/app/routers/health.py` (`list_device_health`, `HEALTH_STATUSES`); `services/common/herd_common/error_details.py` (`unknown_value_detail`) \
  Pinned by: `services/execution/tests/test_health_endpoints.py` (`test_list_health_invalid_status_filter_returns_422`)
- **OPS-HEALTH-5.** The badge shows Healthy, Degraded, Unreachable, or Unknown, with the
  last poll time (or Never polled) as its tooltip, and `...` while loading (OPS-HEALTH-12). \
  Enforced in: `frontend/src/components/inventory/DeviceHealthBadge.tsx` (`DeviceHealthBadge`); `frontend/src/api/health.ts` (`useDeviceHealth`) \
  Pinned by: `frontend/src/test/components/DeviceHealthBadge.test.tsx` (`renders Healthy in green when status is HEALTHY`, `renders Unknown in gray when device hasn't been polled`, `renders a placeholder while loading`, `renders 'Never polled' tooltip when last_polled_at is null`); `frontend/src/test/api/health.test.tsx` (`useDeviceHealth fetches a snapshot for a device`)
- **OPS-HEALTH-6.** `POST /device-check` takes a body of `device_id` and `user_id` and
  is guarded by the internal token only: 500 `Internal API token not configured` when
  execution has no token, 403 `Invalid internal token` when the header is missing or
  wrong. It reads no user JWT and applies no visibility or grant check; it acts on the
  device id given and records the body's `user_id` on every run it writes. \
  Enforced in: `services/execution/app/routers/executions.py` (`device_check`, `_require_internal_token`) \
  Pinned by: `services/execution/tests/test_api_endpoints.py` (`test_device_check_requires_internal_token`); `services/execution/tests/test_router_endpoints.py` (`test_require_internal_token_rejects_missing`, `test_require_internal_token_errors_when_not_configured`)
- **OPS-HEALTH-7.** The device check reads the device and its template through
  inventory's internal routes, the same reads as `device-configuration.md` (CFG-EXEC-4):
  a 404 answers 404 `Device <id> not found` or `Template <id> not found`, and any other
  failure, a 200 whose body is not a JSON object included, answers 503 `Failed to fetch
  device: <reason>` (or template) with a HERD-authored reason (`upstream service answered
  HTTP <status>`, `upstream service unreachable (<ClassName>)`, `upstream service answered
  with a malformed body`, or the exception's class name), never the exception text, which
  goes to the log message only. A device with no driver answers 409
  `{"error": "device_has_no_driver", "message"}` before any run is written
  (`device-configuration.md`, CFG-GATE-4), and so does a device inventory answered
  with `field_data_withheld` true, with 409 `{"error": "device_field_data_withheld",
  "message"}` (CFG-EXEC-17). \
  Enforced in: `services/execution/app/services/execution_service.py` (`fetch_device`, `fetch_template`, `_fetch_inventory_internal`, `_inventory_failure_text`, `_assert_action_permitted`, `device_field_data_withheld`) \
  Pinned by: `services/execution/tests/test_router_endpoints.py` (`test_fetch_device_404_raises_404`, `test_fetch_device_other_error_raises_503`, `test_fetch_template_404_raises_404`, `test_fetch_template_other_error_raises_503`, `test_fetch_failure_detail_never_carries_foreign_text`); `services/execution/tests/test_configure_capability_gate.py` (`test_assert_action_permitted_raises_409_for_no_driver_regardless_of_action`); `services/execution/tests/test_device_field_data_withheld.py` (`test_a_route_refuses_a_withheld_device_before_any_run_or_driver`, `test_a_route_drives_the_same_device_when_nothing_is_withheld`); `tests/integration/test_device_check_internal_fetch.py` (`test_device_check_uses_internal_inventory_routes`); `services/execution/tests/test_peer_body_reads.py` (`test_the_on_demand_reads_answer_503_malformed`)
- **OPS-HEALTH-8.** The check runs `login` first; when the login run is not `SUCCESS` it
  answers 200 with `status` `FAILED`, the login run's id, and the login run's `error`,
  and runs neither `status` nor `logout`. \
  Enforced in: `services/execution/app/routers/executions.py` (`device_check`) \
  Pinned by: `services/execution/tests/test_api_endpoints.py` (`test_device_check_login_failure`, `test_device_check_login_failure_short_circuits_before_status`, `test_device_check_login_that_raises_short_circuits`); `services/execution/tests/test_router_direct.py` (`test_device_check_login_failure_short_circuits`); `services/execution/tests/test_router_endpoints.py` (`test_device_check_login_failure_short_circuits`)
- **OPS-HEALTH-9.** After a successful login the check runs `status` and then `logout`
  and answers 200 with the status run's id and `output`, and a `status` and `error` that
  are the check's verdict on the device; the logout run's outcome is not reported. The
  verdict is the status run's own `status` and `error`, except when that run ended
  `SUCCESS` and its stored output says the device is unreachable by the poll's reading
  (OPS-POLL-7, the one predicate `status_output_says_unreachable`): then the answer is
  `status` `FAILED` with the fixed `error` `device reported unreachable`, never the
  driver's own text, while the run row stays `SUCCESS` with no error (#1702). A status
  run that ended `FAILED` or `TIMEOUT` answers its own status and error even when its
  output also says unreachable. A `POST /execute` or a retry of a `status` run reports
  the run, not this verdict (CFG-RUNSTATE-4). The answer is taken from the status run
  before `logout` runs, so no logout outcome changes it: a logout run that ends
  `FAILED` or `TIMEOUT`, or whose sandbox call raises inside the service (finished as
  `execution failed: <ClassName>`), leaves the same 200 answer. \
  Enforced in: `services/execution/app/routers/executions.py` (`device_check`); `services/execution/app/services/execution_service.py` (`status_output_says_unreachable`, `STATUS_UNREACHABLE_ERROR`) \
  Pinned by: `services/execution/tests/test_router_direct.py` (`test_device_check_status_success_path`, `test_device_check_unreachable_output_verdict`); `services/execution/tests/test_api_endpoints.py` (`test_device_check_success`, `test_device_check_verdict_follows_the_shared_predicate`, `test_device_check_status_run_that_failed_keeps_its_own_verdict`, `test_device_check_reads_reachability_on_the_status_run_only`, `test_device_check_answer_does_not_depend_on_logout`); `services/execution/tests/test_router_endpoints.py` (`test_device_check_success`); `tests/integration/test_device_check_internal_fetch.py` (`test_device_check_answers_failed_when_status_says_unreachable`)
- **OPS-HEALTH-10.** The check writes only execution run rows, one per action it ran,
  with no reservation; it writes nothing to the device's health status row, so the
  badge and the poll schedule do not change, and it stages no event; a `FAILED`
  verdict from an unreachable answer (OPS-HEALTH-9) is not a failed poll. \
  Enforced in: `services/execution/app/routers/executions.py` (`device_check`) \
  Pinned by: `services/execution/tests/test_api_endpoints.py` (`test_device_check_writes_no_health_row_and_stages_no_event`)
- **OPS-HEALTH-11.** `GET /device-health` with a `last_status` holding a NUL character
  answers 422 with one item of type `text_holds_nul` at `["query", "last_status"]` and
  the message `Value holds a NUL character, which no database column takes`, before
  any query: the filter is compared with a text column, which PostgreSQL refuses a NUL
  in (SQLSTATE 22021), so before issue #1764 it answered 500. \
  Enforced in: `services/execution/app/routers/health.py` (`list_device_health`); `services/common/herd_common/column_text.py` (`ColumnText`) \
  Pinned by: `services/execution/tests/test_request_text_nul.py` (`test_a_filter_holding_a_nul_is_a_422_naming_it`)
- **OPS-HEALTH-12.** The badge's `...` stands only while the health read, or a Retry of
  it, is out. A read that failed with no earlier answer, or an answer the badge cannot use
  (not an object, a status other than the four, a last poll time that is neither null nor
  a time), shows `Could not load this device's health.` and the reason with Retry in place
  of the badge, and no status: `Unknown` is said only when the answer's status is
  `UNKNOWN`. The reason is the server's own, so execution's 503 for a caller whose
  visibility could not be read (OPS-HEALTH-1) says that and nothing about the device. When
  a read fails after a usable answer, that answer's status stays, under `Could not refresh
  this device's health.` with the reason and Retry (issue #2227). \
  Enforced in: `frontend/src/components/inventory/DeviceHealthBadge.tsx` (`DeviceHealthBadge`, `isSnapshot`); `frontend/src/lib/loadState.ts` (`loadState`); `frontend/src/components/ui/LoadError.tsx` (`LoadError`, `LoadErrorNotice`) \
  Pinned by: `frontend/src/test/components/DeviceHealthBadge.test.tsx` (`renders a placeholder while loading`, `shows the load error with Retry, no placeholder and no status, after a %i`, `reads again on Retry, with the placeholder while that read is out`, `shows the load error when the answer is %s`, `keeps the status under a refresh notice when a later read fails`, `shows one error strip, and no refresh notice, when the Retry of an unreadable answer fails`); `frontend/src/test/pages/failedReadsUnderTheAppClient.test.tsx` (`waits through one failed request, and shows the answer of the next`, `says the read failed once the second request failed too, and recovers on Retry`); `tests/e2e/test_device_panel_groups_load_error_playwright.py` (`test_a_failed_health_read_shows_an_error_and_retry_shows_the_badge`)

**Out of scope.** Health history: each poll's driver runs are the history
(`device-configuration.md`).

### 8.12 Secret store

**What it does.** An admin stores a credential (a password, key, or token) once, by
name; HERD keeps it encrypted at rest and hands its plaintext only to an admin, to a user
an admin granted `manage` on it, and to other HERD services that need it to reach a
device or hypervisor.

**Surfaces.** `services/secrets/app/routers/secrets.py`,
`services/secrets/app/routers/internal.py`, `services/secrets/app/services/crypto.py`,
`services/secrets/app/services/keyring.py`, and
`services/secrets/app/services/inventory_guard.py`; the
Secrets page (OPS-SECRET-25 to OPS-SECRET-29, below); the
hypervisor page's secret selector (`inventory.md`); key rotation in
[OPERATIONS.md](../OPERATIONS.md) (Secrets-service key rotation). Grants are
`identity-and-access.md`'s ACL rules with resource type `secret`.

**Rules.**

- **OPS-SECRET-1.** `POST /secrets` is admin only and takes a `name` of 1 to 255
  characters, a `type` of `api_key`, `ssh_key`, `password`, `token`, or `generic`
  (default `generic`), an optional `description` up to 1024 characters, and a non-empty
  `data` object of string values; it answers 201 with metadata only, `created_by` and
  `updated_by` both the id of the admin who made it. A `data` key or
  value holding a lone surrogate is refused with the shared 422, one `string_unicode`
  item at `["body"]` (OPS-VALID-6), and nothing is stored: before issue #1456 the plain `dict[str, str]`
  accepted one, and every reveal of the stored secret then answered 500 (a value) or
  returned a changed key (U+FFFD in place of the surrogate). Other non-ASCII text, a
  character outside the BMP, and a NUL in a value are stored and returned unchanged. A
  `name` holding a control character, Unicode category `Cc` (U+0000 to U+001F, U+007F,
  U+0080 to U+009F: NUL, tab, LF, CR, ESC, DEL, and the C1 characters among them), or
  the line or paragraph separator U+2028 or U+2029 (categories `Zl` and `Zp`), anywhere
  in the name, is refused with the shared 422, one `value_error` item at `["body",
  "name"]` with the message `Value error, name must not contain a control character`,
  which never carries the name, and nothing is stored. One rule, `name_problem`, decides
  this for both creates, before the reserved prefix (OPS-SECRET-20) and the managed
  shape (OPS-SECRET-22) are judged. Format characters (`Cf`, such as U+200B and U+FEFF),
  U+0020, U+00A0, U+2027, U+202A, and characters outside the BMP are stored. By
  decision (issue #1703): before it only NUL was refused, which a PostgreSQL text column
  does not store. A row stored before the rule may hold such a name (never a NUL); it is
  listed, read, revealed, updated, and deleted by id as before, since no response shape
  applies the rule, and the internal read by name does not find it (OPS-SECRET-9). \
  Enforced in: `services/secrets/app/routers/secrets.py` (`create_secret`); `services/secrets/app/schemas/secret.py` (`SecretCreate`, `SecretResponse`, `name_problem`, `REFUSED_NAME_CATEGORIES`, `NAME_CONTROL_CHARACTER_REFUSAL`, `NAME_MAX_LENGTH`); `services/common/herd_common/validation_errors.py` (`RefuseLoneSurrogates`) \
  Pinned by: `services/secrets/tests/test_api.py` (`test_admin_create_returns_metadata_only`, `test_empty_data_is_422`, `test_non_admin_cannot_create`); `services/secrets/tests/test_secret_names.py` (`test_the_rule_refuses_exactly_the_control_characters_and_the_two_separators`, `test_the_rule_finds_a_refused_character_anywhere_in_a_name`, `test_the_rule_allows_the_neighbors_format_characters_and_wide_characters`, `test_the_name_limit_is_the_columns_width`, `test_the_admin_create_refuses_a_control_character_and_stores_nothing`, `test_the_admin_create_refuses_a_name_that_is_only_a_refused_character`, `test_the_admin_create_refuses_a_control_character_before_the_reserved_prefix`, `test_both_creates_store_an_allowed_character_and_the_name_is_found`, `test_a_stored_name_the_rule_now_refuses_works_on_every_admin_route_by_id`, `test_a_managed_stored_name_the_rule_now_refuses_works_on_the_internal_routes`); `services/secrets/tests/test_unencodable_data.py` (`test_a_create_holding_a_lone_surrogate_is_422_and_stores_nothing`, `test_honest_data_sent_escaped_round_trips_exactly`); `tests/integration/test_secrets_flow.py` (`test_a_lone_surrogate_in_data_is_refused_and_nothing_is_stored`, `test_a_name_with_a_control_character_is_refused_and_nothing_is_stored`); `services/secrets/tests/test_secret_row.py` (`test_create_records_its_admin_and_a_put_records_its_own`)
- **OPS-SECRET-2.** A taken name is 409 `A secret with this name already exists`. \
  Enforced in: `services/secrets/app/routers/secrets.py` (`create_secret`) \
  Pinned by: `services/secrets/tests/test_api.py` (`test_duplicate_name_is_409`); `services/secrets/tests/test_routers_direct.py` (`test_create_secret_direct_duplicate_name_is_409`)
- **OPS-SECRET-3.** `data` is stored as AES-GCM ciphertext under the active data key with
  the secret id and key version as associated data, so altered ciphertext, a row swapped
  onto another secret, or a changed key version fails to decrypt; the stored row holds no
  plaintext. The stored format, which a row written by an earlier release keeps: a
  value's nonce is 12 bytes, in its own column, and its associated data is
  `herd-secrets:value:<secret id>:<key version>`; a wrapped data key is its 12-byte
  nonce followed by the AES-GCM ciphertext of the key under `SECRETS_KEK`, with
  `herd-secrets:kek-wrap:<version>` as associated data. \
  Enforced in: `services/secrets/app/services/crypto.py` (`encrypt_value`, `decrypt_value`, `_value_aad`, `NONCE_BYTES`, `wrap_dek`, `unwrap_dek`, `_wrap_aad`) \
  Pinned by: `services/secrets/tests/test_crypto.py` (`test_value_round_trip`, `test_tampered_ciphertext_fails_auth_tag`, `test_row_swap_fails_via_aad`, `test_key_version_swap_fails_via_aad`); `services/secrets/tests/test_api.py` (`test_ciphertext_in_db_has_no_plaintext`); `services/secrets/tests/test_crypto_format.py` (`test_a_wrapped_key_is_a_12_byte_nonce_then_the_ciphertext`, `test_a_key_wrapped_in_that_format_unwraps`, `test_a_value_nonce_is_12_bytes_and_the_ciphertext_is_aes_gcm_over_the_row`, `test_a_value_encrypted_in_that_format_decrypts`)
- **OPS-SECRET-4.** No metadata response and no log line carries plaintext. \
  Enforced in: `services/secrets/app/schemas/secret.py` (`SecretResponse`) \
  Pinned by: `services/secrets/tests/test_api.py` (`test_admin_create_returns_metadata_only`, `test_plaintext_never_hits_the_logs`)
- **OPS-SECRET-5.** `GET /secrets` lists every secret, by name, for an admin; for anyone
  else only the secrets the ACL service reports a `view` or `manage` grant on, and none
  from an answer that fails or is anything but a usable 200: a JSON list of objects each
  with a UUID `resource_id` in the canonical spelling. A body that is not JSON, is nested
  too deep, is of another type, or holds one entry without such an id (a number, null)
  names no secret at all, and is logged `acl_resources_unusable` with the reader's fixed
  reason (issue #2256). \
  Enforced in: `services/secrets/app/routers/secrets.py` (`list_secrets`, `_granted_secret_ids`); `services/common/herd_common/internal_client.py` (`call_service`, `internal_client_lifespan`) \
  Pinned by: `services/secrets/tests/test_api.py` (`test_admin_list_sees_all`, `test_non_admin_list_is_acl_filtered`); `services/secrets/tests/test_managed_secrets.py` (`test_the_list_and_the_metadata_read_show_a_managed_secret_as_managed`); `services/secrets/tests/test_routers_direct.py` (`test_granted_secret_ids_transport_error_returns_empty_set`, `test_granted_secret_ids_non_200_returns_empty_set`, `test_granted_secret_ids_malformed_body_returns_empty_set`); `services/secrets/tests/test_peer_answers_that_cannot_be_used.py` (`test_a_grant_list_that_cannot_be_used_names_no_secret`, `test_a_non_admins_list_shows_nothing_from_such_a_body`, `test_a_non_admins_list_shows_the_secret_a_usable_body_names`)
- **OPS-SECRET-6.** `GET /secrets/{secret_id}` answers metadata to an admin or a holder of
  `view` or `manage`; anyone else gets the same 404 `Secret not found` as an unknown id. \
  Enforced in: `services/secrets/app/routers/secrets.py` (`get_secret`) \
  Pinned by: `services/secrets/tests/test_api.py` (`test_no_grant_get_is_404_not_403`, `test_an_unusable_grant_answer_is_the_404_of_no_grant`); `services/secrets/tests/test_routers_direct.py` (`test_get_secret_direct_non_admin_with_grant_sees_metadata`, `test_get_secret_direct_not_found`); `services/secrets/tests/test_route_contract.py` (`test_an_unknown_id_is_the_exact_404_on_every_admin_route`, `test_a_caller_without_a_grant_gets_the_exact_404_on_both_reads`)
- **OPS-SECRET-7.** `GET /secrets/{secret_id}/value` answers `{id, name, data}` in
  plaintext to an admin or a holder of `manage`, and 404 `Secret not found` for an
  unknown id. \
  Enforced in: `services/secrets/app/routers/secrets.py` (`reveal_secret`) \
  Pinned by: `services/secrets/tests/test_api.py` (`test_admin_reveal_round_trips`, `test_manage_grant_reveals`); `tests/integration/test_secrets_flow.py` (`test_manage_grant_lets_a_member_reveal`); `services/secrets/tests/test_route_contract.py` (`test_an_unknown_id_is_the_exact_404_on_every_admin_route`)
- **OPS-SECRET-8.** A holder of `view` only gets 403 `manage permission required` on
  reveal; a caller with no grant gets 404 `Secret not found`. \
  Enforced in: `services/secrets/app/routers/secrets.py` (`reveal_secret`) \
  Pinned by: `services/secrets/tests/test_api.py` (`test_view_grant_sees_metadata_but_reveal_is_403`); `services/secrets/tests/test_routers_direct.py` (`test_reveal_secret_direct_no_grant_is_404`, `test_reveal_secret_direct_view_only_is_403`); `services/secrets/tests/test_route_contract.py` (`test_a_caller_without_a_grant_gets_the_exact_404_on_both_reads`)
- **OPS-SECRET-9.** The internal reveal by id or by exact name answers the plaintext to a
  caller with the internal token, and 404 `Secret not found` for an unknown one. The
  read by name answers that 404 without a query for every name no create could have
  stored (`could_be_stored`): one the rule of OPS-SECRET-1 refuses, one longer than 255
  characters (the column's width), or one holding a lone surrogate (which the shared
  body check refuses in every create; the server decodes a path's bytes with
  replacement characters, so one arrives only through a direct call). The one exception
  is the empty name: `/internal/secrets/by-name//value` has no segment for the name, so
  it matches no route and the framework answers its own 404 `{"detail": "Not Found"}`
  before the token is checked. The name is the
  path segment after the ASGI server percent-decodes it, so `%00` is a NUL. Before
  issue #1703 a NUL reached PostgreSQL, which refuses it in a bound text value
  (SQLSTATE 22021), and the read answered 500. By decision (issue #1703), a row stored
  before the rule of OPS-SECRET-1 whose name that rule now refuses is not found by name;
  it is read by id. A stored name that holds `/` does not match the route either (the
  name is one path segment, however the slash is written), and the framework answers its
  own 404 `{"detail": "Not Found"}`, so such a row is reached by id only. The token is
  still checked first (OPS-SECRET-24) wherever the route matches. \
  Enforced in: `services/secrets/app/routers/internal.py` (`internal_reveal_by_id`, `internal_reveal_by_name`); `services/secrets/app/schemas/secret.py` (`could_be_stored`, `name_problem`, `NAME_MAX_LENGTH`) \
  Pinned by: `services/secrets/tests/test_api.py` (`test_internal_reveal_by_id`, `test_internal_reveal_by_name`, `test_internal_unknown_secret_is_404`); `services/secrets/tests/test_secret_names.py` (`test_could_be_stored_holds_the_field_bounds_and_the_body_check`, `test_the_read_by_name_answers_404_for_a_control_character_without_a_query`, `test_the_read_by_name_answers_404_for_a_name_that_is_only_a_refused_character`, `test_the_empty_name_matches_no_by_name_route_and_is_404_before_the_token`, `test_a_stored_name_holding_a_slash_is_not_found_by_name_and_is_read_by_id`, `test_the_read_by_name_answers_404_for_a_name_past_the_limit_without_a_query`, `test_the_read_by_name_finds_a_stored_name_up_to_the_limit`, `test_the_read_by_name_queries_for_an_unknown_name_it_could_store`, `test_the_read_by_name_without_the_token_is_403_for_an_unstorable_name`, `test_the_read_by_name_handler_never_queries_for_an_unstorable_name`, `test_a_stored_name_the_rule_now_refuses_is_not_found_by_name`); `services/secrets/tests/test_secret_names_live_pg.py` (`test_a_refused_character_is_the_ordinary_404_with_no_query`, `test_a_name_past_the_column_is_the_ordinary_404_with_no_query`, `test_a_storable_unknown_name_is_the_ordinary_404_from_a_query`, `test_postgres_refuses_a_nul_in_the_routes_select`); `tests/integration/test_secrets_flow.py` (`test_internal_token_retrieval`, `test_the_read_by_name_answers_404_for_a_name_no_create_could_store`); `services/secrets/tests/test_route_contract.py` (`test_an_unknown_secret_is_the_exact_404_on_both_internal_reveals`)
- **OPS-SECRET-10.** A missing, empty, or wrong internal token is 403 `Invalid internal
  token`, checked before any lookup. \
  Enforced in: `services/secrets/app/routers/internal.py` (`_check_internal_token`) \
  Pinned by: `services/secrets/tests/test_internal_router_direct.py` (`test_check_internal_token_wrong_token_raises_403`, `test_check_internal_token_empty_token_raises_403`, `test_internal_reveal_by_id_direct_wrong_token_raises_before_lookup`); `services/secrets/tests/test_api.py` (`test_internal_wrong_token_is_403`)
- **OPS-SECRET-11.** `PUT /secrets/{secret_id}` is admin only and replaces the type and
  description when given; a given `data` replaces the whole object, re-encrypted under the
  active key, and without it the ciphertext is untouched. The name cannot change. A
  `data` key or value holding a lone surrogate is refused as on create (OPS-SECRET-1)
  and the stored data is kept. A description is up to 1024 characters, as on create; a
  longer one is the shared 422, one `too_long` item at `["body", "description"]`, and
  the stored one is kept. `updated_by` becomes the id of the admin making the PUT,
  whichever fields the body gives, none included, and `created_by` stays. An unknown id
  is 404 `Secret not found`. \
  Enforced in: `services/secrets/app/routers/secrets.py` (`update_secret`); `services/secrets/app/schemas/secret.py` (`SecretUpdate`) \
  Pinned by: `services/secrets/tests/test_api.py` (`test_update_data_reencrypts`); `services/secrets/tests/test_routers_direct.py` (`test_update_secret_direct_reencrypts_and_updates_metadata`, `test_update_secret_direct_no_data_leaves_ciphertext_untouched`, `test_update_secret_direct_not_found`); `services/secrets/tests/test_unencodable_data.py` (`test_an_update_holding_a_lone_surrogate_is_422_and_keeps_the_old_data`); `services/secrets/tests/test_secret_row.py` (`test_create_records_its_admin_and_a_put_records_its_own`, `test_a_put_with_no_field_moves_updated_at_only_for_another_admin`, `test_a_put_stores_a_description_up_to_1024_characters`, `test_a_put_refuses_a_description_past_1024_characters_and_keeps_the_old`); `services/secrets/tests/test_route_contract.py` (`test_an_unknown_id_is_the_exact_404_on_every_admin_route`)
- **OPS-SECRET-12.** `DELETE /secrets/{secret_id}` is admin only, answers 204, and 404
  `Secret not found` for an unknown id. \
  Enforced in: `services/secrets/app/routers/secrets.py` (`delete_secret`) \
  Pinned by: `services/secrets/tests/test_api.py` (`test_delete_then_404`); `services/secrets/tests/test_routers_direct.py` (`test_delete_secret_direct_not_found`); `services/secrets/tests/test_route_contract.py` (`test_an_unknown_id_is_the_exact_404_on_every_admin_route`)
- **OPS-SECRET-13.** A delete is refused with 409 `{"error": "secret_in_use",
  "hypervisor_ids", "hypervisor_names"}` while inventory reports a hypervisor that
  references the secret; there is no force flag. By decision; issue #456. \
  Enforced in: `services/secrets/app/routers/secrets.py` (`delete_secret`); `services/secrets/app/services/inventory_guard.py` (`find_hypervisors_referencing_secret`) \
  Pinned by: `services/secrets/tests/test_api.py` (`test_delete_refused_while_hypervisor_references_secret`); `services/secrets/tests/test_routers_direct.py` (`test_delete_secret_direct_refused_while_referenced`)
- **OPS-SECRET-14.** An unreachable inventory (a timeout of 5 seconds a phase, the wait
  for a pooled connection included), a non-200 answer whatever its body (a JSON list of
  objects, the empty list included, is not read unless the status is 200), or a 200
  whose body cannot be used refuses the delete, the admin's and the internal one, with 503
  and deletes nothing; the unusable 200 uses the non-200 wording. A body is usable only
  when it is a JSON list of objects each with a UUID `id` in the canonical spelling and a
  string `name`, so one that is not JSON, is nested too deep, is of another type, or holds
  one entry without them (an id that is a number or null) is the 503, logged with the
  reader's fixed reason (issue #2256). With `INTERNAL_API_TOKEN` unset
  the guard answers the
  non-200 503 without calling inventory, whose internal route refuses an empty token
  (issue #1346). \
  Enforced in: `services/secrets/app/services/inventory_guard.py` (`find_hypervisors_referencing_secret`, `UPSTREAM_ERROR_DETAIL`, `INVENTORY_TIMEOUT_SECONDS`); `services/common/herd_common/internal_client.py` (`call_service`, `internal_client_lifespan`) \
  Pinned by: `services/secrets/tests/test_inventory_guard.py` (`test_transport_error_fails_closed_503`, `test_upstream_error_fails_closed_503`, `test_malformed_200_fails_closed_503`, `test_unset_internal_token_fails_closed_503_without_calling`); `services/secrets/tests/test_api.py` (`test_delete_fails_closed_when_inventory_unreachable`, `test_delete_fails_closed_on_malformed_inventory_200`); `services/secrets/tests/test_reference_check_status.py` (`test_a_non_200_is_the_503_whatever_its_body`, `test_a_200_carrying_that_body_is_read`, `test_the_admin_delete_keeps_the_secret_on_a_non_200_carrying_an_empty_list`, `test_the_internal_delete_keeps_the_secret_on_a_non_200_carrying_an_empty_list`); `services/secrets/tests/test_peer_answers_that_cannot_be_used.py` (`test_a_reference_list_that_cannot_be_used_is_the_503`, `test_neither_delete_removes_a_secret_on_such_a_body`, `test_either_delete_goes_through_on_the_empty_list`)
- **OPS-SECRET-15.** The service refuses to start unless `SECRETS_KEK` is base64 for
  exactly 32 bytes, naming the variable; the base64 is strict, so a character outside
  its alphabet refuses the start even where the rest decodes to 32 bytes, and the
  refusal never repeats the key. On an empty key table it creates key version 1,
  wrapped under `SECRETS_KEK`. \
  Enforced in: `services/secrets/app/services/crypto.py` (`load_kek`); `services/secrets/app/services/keyring.py` (`bootstrap_keyring`); `services/secrets/app/main.py` (`lifespan`) \
  Pinned by: `services/secrets/tests/test_crypto.py` (`test_load_kek_empty_is_a_boot_error`, `test_load_kek_invalid_base64`, `test_load_kek_wrong_length`, `test_load_kek_names_the_variable`, `test_load_kek_refuses_a_32_byte_key_with_its_encoding_bent`); `services/secrets/tests/test_keyring.py` (`test_first_boot_creates_version_1`, `test_reboot_recovers_the_same_dek`, `test_missing_kek_refuses_to_boot`); `services/secrets/tests/test_crypto_format.py` (`test_load_kek_refuses_a_character_outside_the_base64_alphabet`); `services/secrets/tests/test_schema_at_start.py` (`test_a_start_on_an_empty_database_builds_the_schema_and_the_key_ring`)
- **OPS-SECRET-16.** At start, a key version that does not unwrap under `SECRETS_KEK` is
  unwrapped under `SECRETS_KEK_PREVIOUS` and re-wrapped under the current key; one that
  unwraps under neither refuses the start, and so does one under the previous key while
  `SECRETS_KEK_PREVIOUS` is unset. A `SECRETS_KEK_PREVIOUS` that is set and is not
  base64 for exactly 32 bytes refuses the start, naming `SECRETS_KEK_PREVIOUS`. A start
  that re-wraps logs one INFO line `keyring_rewrapped` (action `kek_rotation`) with the
  number of versions it re-wrapped in `count`, and a start that re-wraps none logs no
  such line. \
  Enforced in: `services/secrets/app/services/keyring.py` (`bootstrap_keyring`); `services/secrets/app/main.py` (`lifespan`) \
  Pinned by: `services/secrets/tests/test_keyring.py` (`test_wrong_kek_refuses_to_boot`, `test_kek_rotation_rewraps_and_sticks`); `services/secrets/tests/test_crypto.py` (`test_dek_unwrap_wrong_kek_fails`); `services/secrets/tests/test_keyring_rules.py` (`test_the_start_logs_how_many_versions_it_rewrapped`, `test_a_previous_kek_that_is_not_a_key_refuses_the_start_naming_it`); `services/secrets/tests/test_schema_at_start.py` (`test_a_key_version_under_the_previous_kek_is_rewrapped_at_start`, `test_without_the_previous_kek_that_key_version_refuses_the_start`)
- **OPS-SECRET-17.** `POST /keys/rotate` is admin only: in one transaction it adds key
  version `max + 1`, re-encrypts every secret to it, and retires every earlier version
  without deleting it, then answers `{new_version, reencrypted}`. The key table is the
  source of truth and each process's keyring is a cache of it: a key version a process
  has not seen (another replica's rotation) is read and unwrapped on first use, and every
  write encrypts under the newest unretired version in the table (not the newest
  version: a retired version numbered above it is passed over; with every version
  retired, which no rotation leaves, the write keeps the version the process holds),
  so a rotation binds every replica with no restart. A version that is missing or does
  not unwrap under this
  process's `SECRETS_KEK` answers 503 `Secret key material is unavailable to this service`
  on reveal, internal reveal, create, update, and rotate, logged with action
  `key_version_unavailable`. \
  Enforced in: `services/secrets/app/routers/secrets.py` (`rotate_keys`, `_encrypt_into`, `_decrypt`); `services/secrets/app/routers/internal.py` (`_reveal`); `services/secrets/app/services/keyring.py` (`rotate_dek`, `load_dek`, `current`, `key_unavailable_http`) \
  Pinned by: `services/secrets/tests/test_keyring.py` (`test_dek_rotation_reencrypts_and_retires`, `test_dek_rotation_survives_reboot`, `test_peer_replica_loads_a_rotated_version_on_first_use`, `test_peer_replica_encrypts_new_data_under_the_rotated_version`, `test_load_dek_unknown_version_is_unavailable`, `test_load_dek_under_a_different_kek_is_unavailable`, `test_stale_replica_rotation_picks_the_next_version`); `services/secrets/tests/test_api.py` (`test_rotate_endpoint`, `test_rotate_requires_admin`, `test_reveal_on_a_replica_that_missed_the_rotation`, `test_write_on_a_replica_that_missed_the_rotation_uses_the_new_version`, `test_unloadable_key_version_is_503_with_a_fixed_detail`); `tests/integration/test_secrets_flow.py` (`test_rotation_preserves_plaintext`); `services/secrets/tests/test_keyring_rules.py` (`test_current_is_the_newest_unretired_version`, `test_with_every_version_retired_current_keeps_the_held_version`, `test_the_admin_create_writes_under_the_newest_unretired_version`, `test_a_rotation_that_cannot_unwrap_a_key_version_is_the_fixed_503`)
- **OPS-SECRET-18.** Every rotation takes one transaction-scoped Postgres advisory lock
  (`herd-secrets-dek-rotation`) before it reads the key table, so two rotations, in one
  process or two replicas, run one after the other and the second moves to the next
  version. If the new version is taken anyway, the rotation rolls back its session,
  which its caller can go on using, and answers 409
  `Another key rotation committed first; nothing was changed. Retry.`; it never answers 500. \
  Enforced in: `services/secrets/app/services/keyring.py` (`rotate_dek`, `DEK_ROTATION_LOCK_KEY`); `services/secrets/app/routers/secrets.py` (`rotate_keys`) \
  Pinned by: `services/secrets/tests/test_keyring.py` (`test_rotation_takes_the_lock_before_reading_the_key_table`, `test_concurrent_rotation_conflict_is_refused_and_changes_nothing`); `services/secrets/tests/test_api.py` (`test_rotation_conflict_is_409_not_500`); `services/secrets/tests/test_keyring_rules.py` (`test_a_rotation_that_loses_the_race_leaves_its_session_rolled_back`)
- **OPS-SECRET-19.** A secret stored before OPS-SECRET-1 refused a lone surrogate can
  hold one in a `data` key or value. Its reveal, the user reveal and both internal reveals,
  fails closed: 409 `Stored secret data is not valid UTF-8 text; an admin must replace it
  with PUT /secrets/{secret_id}`, logged at error with the secret's id and nothing from
  its data, never a 500 and never the data with the surrogate replaced (a credential is
  returned as stored or not at all). Metadata, the list, rotation, a PUT of new `data`
  (which restores reveals), and delete work as for any secret not managed by a service
  (a managed one is refused by OPS-SECRET-21; its manager removes it, and for a webhook
  signing key deleting the webhook and registering it again issues a new key). Inventory
  answers the 409
  at hypervisor registration with a 422 (`inventory.md`), and execution's secret fetch
  treats it as permanent, like a 404, so the message is not retried. By decision (issue
  #1456): returning the value with U+FFFD and a flag would hand a consumer a credential
  that differs from the stored one. \
  Enforced in: `services/secrets/app/services/keyring.py` (`deserialize_data`, `SecretDataUnreadableError`, `secret_data_unreadable_http`, `SECRET_DATA_UNREADABLE_DETAIL`); `services/secrets/app/routers/secrets.py` (`_decrypt`); `services/secrets/app/routers/internal.py` (`_reveal`) \
  Pinned by: `services/secrets/tests/test_unencodable_data.py` (`test_deserialize_refuses_data_holding_a_lone_surrogate`, `test_deserialize_returns_honest_data_unchanged`, `test_a_stored_lone_surrogate_is_a_fixed_409_on_every_reveal`, `test_a_stored_lone_surrogate_leaves_metadata_rotation_and_replacement_working`); `services/execution/tests/test_nats_consumer.py` (`test_fetch_secret_value_returns_none_on_an_unreadable_secret_409`)

- **OPS-SECRET-20.** A secret records `managed_by`: null for a secret an admin created,
  or the name of the service that manages it on a subscription's behalf, from a fixed
  list (today only `integration`, the webhook signing keys of `integration.md`). The list
  and the metadata read return it with the other metadata, so an admin sees a managed
  secret exists. The admin create and update have no such field: a `managed_by` in their
  body is ignored and the secret stays unmanaged. The admin create refuses a name that
  starts with a prefix a managing service owns (today `webhook-signing-key-`, exactly and
  case sensitively) with the shared 422, one `value_error` item at `["body", "name"]`
  with the message `Value error, name starts with a prefix reserved for service-managed
  secrets`, and stores nothing, so a name with that prefix is only ever a managed
  secret's (OPS-SECRET-22). Migration 0003 adds the nullable column
  and sets `integration` on every existing row whose name starts with
  `webhook-signing-key-`, compared as the first 20 characters, exactly and case
  sensitively (not with `LIKE`), so a name that holds the prefix further in, in another
  case, or with `_` for `-` stays null; its downgrade drops the column. A row an admin
  creates with such a name while a release without the refusal runs (after a downgrade)
  is marked by the next upgrade. Issue #1650. \
  Enforced in: `services/secrets/app/models/secret.py` (`Secret`); `services/secrets/app/schemas/secret.py` (`SecretResponse`, `SecretCreate`); `services/secrets/app/services/managed.py` (`ManagedBy`, `MANAGING_SERVICES`, `RESERVED_NAME_PREFIXES`, `RESERVED_NAME_REFUSAL`, `is_reserved_name`); `services/secrets/migrations/versions/0003_secret_managed_by.py` (`upgrade`, `downgrade`) \
  Pinned by: `services/secrets/tests/test_managed_secrets.py` (`test_the_list_and_the_metadata_read_show_a_managed_secret_as_managed`, `test_an_admin_cannot_mark_a_secret_managed`, `test_the_manager_list_and_the_details_agree`, `test_the_admin_create_refuses_a_name_reserved_for_managed_secrets`, `test_the_admin_create_accepts_a_name_that_only_resembles_the_prefix`); `tests/integration/test_secrets_flow.py` (`test_managed_secret_lifecycle_through_the_internal_routes`); `services/secrets/tests/test_managed_by_migration.py` (`test_upgrade_marks_exactly_the_rows_whose_name_starts_with_the_prefix`, `test_downgrade_drops_the_column_and_keeps_every_row`, `test_the_prefix_is_the_one_the_integration_service_names_its_keys_with`)
- **OPS-SECRET-21.** `GET /secrets/{secret_id}/value`, `PUT /secrets/{secret_id}`, and
  `DELETE /secrets/{secret_id}` refuse a secret whose `managed_by` is set with 409 and a
  fixed detail chosen by its manager, `This secret is managed by the integration
  service; it can be changed or removed only through that service` (a manager not in
  the list gets `This secret is managed by a service; it can be changed or removed only
  through that service`), for an admin, a superadmin, and a holder of `manage` alike,
  and change nothing: no column of the row moves and the delete asks inventory nothing.
  The reveal checks the caller's grants first, so a caller without `manage` gets the 404
  or 403 of OPS-SECRET-8, exactly as for an unmanaged secret. Every other route is
  allowed by decision: the list and the metadata read show the row (OPS-SECRET-20), the
  admin create cannot make one, rotation re-encrypts it with every other secret
  (OPS-SECRET-17) and its manager still reads it, and the internal routes are
  OPS-SECRET-22 to OPS-SECRET-24. A test walks every route registered on the app at
  import, read from its routes (every included router's too) and not only from its
  OpenAPI document; a route added later, in the lifespan, is not seen. It fails on a
  route that is not classified, on a route left out of the document, on anything but a
  FastAPI route other than the framework's own docs routes (their paths with GET and
  HEAD; a plain route at a docs path with another method fails), and on a route under
  `/internal` whose route class is not `InternalTokenFirstRoute` (OPS-SECRET-24). Issue
  #1650. \
  Enforced in: `services/secrets/app/services/managed.py` (`refuse_if_managed`, `managed_secret_detail`, `MANAGED_SECRET_DETAILS`, `MANAGED_SECRET_FALLBACK_DETAIL`); `services/secrets/app/routers/secrets.py` (`reveal_secret`, `update_secret`, `delete_secret`) \
  Pinned by: `services/secrets/tests/test_managed_secrets.py` (`test_every_route_of_the_app_is_classified`, `test_the_route_walk_sees_a_route_left_out_of_the_schema`, `test_the_route_walk_sees_an_internal_route_that_does_not_check_the_token_first`, `test_the_route_walk_sees_a_plain_route_at_a_docs_path_with_another_method`, `test_every_admin_route_that_takes_a_secret_id_and_is_not_a_read_is_refused`, `test_an_admin_route_refuses_a_managed_secret_and_changes_nothing`, `test_a_manage_grant_holder_is_refused_the_reveal_of_a_managed_secret`, `test_a_caller_without_manage_learns_no_more_about_a_managed_secret`, `test_the_same_routes_still_work_on_an_unmanaged_secret`, `test_rotation_reencrypts_a_managed_secret_and_its_manager_still_reads_it`); `tests/integration/test_secrets_flow.py` (`test_managed_secret_lifecycle_through_the_internal_routes`); `tests/integration/test_webhooks_flow.py` (`test_a_webhook_signing_key_is_managed_by_the_integration_service`)
- **OPS-SECRET-22.** `POST /internal/secrets` creates a secret a service manages: the
  fields of OPS-SECRET-1 plus a required `managed_by` from the fixed list; any other
  value, or none, is the shared 422, which names the field and never echoes the value.
  The secret must have its manager's shape, one row per manager: for `integration` a
  name that starts with `webhook-signing-key-` (exactly and case sensitively; the prefix
  alone is accepted), the type `token`, and `data` with exactly the one key `hmac_key`.
  A name holding a character the rule of OPS-SECRET-1 refuses is refused as on the
  admin create, before the shape is judged: the one item at `["body", "name"]`, even
  after a valid prefix, and alone when the character also breaks the prefix. A mismatch is the shared 422, one `value_error` item at `["body"]` whose message is
  fixed text naming the first part that differs (`Value error, name does not start with
  the prefix of the managing service's secrets`, `Value error, type is not the type of
  the managing service's secrets`, or `Value error, data does not hold exactly the keys
  of the managing service's secrets`), never the submitted value, and nothing is
  stored. `created_by` and `updated_by` are null (no acting user), and the answer is 201 with
  the metadata. A taken name is 409 `A secret with this name already exists`, and the
  existing row, managed or not, keeps its data and its manager: nothing is overwritten
  or adopted. Issue #1650. \
  Enforced in: `services/secrets/app/routers/internal.py` (`internal_create_managed`); `services/secrets/app/schemas/secret.py` (`InternalSecretCreate`); `services/secrets/app/services/managed.py` (`MANAGED_SECRET_SHAPES`, `shape_refusal`) \
  Pinned by: `services/secrets/tests/test_managed_secrets.py` (`test_internal_create_stores_a_managed_secret`, `test_internal_create_accepts_only_a_listed_manager_and_never_echoes_it`, `test_internal_create_without_a_manager_is_422`, `test_internal_create_on_a_taken_name_is_409_and_neither_overwrites_nor_adopts`, `test_internal_create_accepts_a_name_that_starts_with_the_managers_prefix`, `test_internal_create_refuses_a_name_without_the_managers_prefix`, `test_internal_create_refuses_any_type_but_the_managers`, `test_internal_create_refuses_data_without_exactly_the_managers_keys`); `services/secrets/tests/test_secret_names.py` (`test_the_internal_create_refuses_a_control_character_before_the_shape`, `test_both_creates_store_an_allowed_character_and_the_name_is_found`); `services/secrets/tests/test_managed_by_migration.py` (`test_the_prefix_is_the_one_the_integration_service_names_its_keys_with`); `services/secrets/tests/test_internal_router_direct.py` (`test_internal_create_managed_direct_records_the_manager`, `test_internal_create_managed_direct_taken_name_is_409`); `tests/integration/test_secrets_flow.py` (`test_managed_secret_lifecycle_through_the_internal_routes`); `services/secrets/tests/test_secret_row.py` (`test_a_managed_secret_has_no_acting_user_and_its_managers_type`)
- **OPS-SECRET-23.** `DELETE /internal/secrets/{secret_id}?managed_by=<name>` removes a
  secret for the service that manages it: a missing or unlisted `managed_by` is the
  shared 422; an unknown id is 404 `Secret not found`; a secret that is unmanaged, or
  managed by another service, is 409 `This secret is not managed by the calling
  service` and is kept, before inventory is asked; otherwise the reference check of the
  admin delete runs (OPS-SECRET-13 and OPS-SECRET-14: 409 `secret_in_use` or 503, the
  secret kept), since a hypervisor may have been pointed at the secret before it was
  marked managed; then the secret is deleted, 204. By decision: the internal token is
  shared by every service, so the manager name guards against one service removing
  another's secret by mistake; it does not identify the caller. Issue #1650. \
  Enforced in: `services/secrets/app/routers/internal.py` (`internal_delete_managed`); `services/secrets/app/services/managed.py` (`NOT_MANAGED_BY_CALLER_DETAIL`); `services/secrets/app/services/inventory_guard.py` (`secret_in_use_http`) \
  Pinned by: `services/secrets/tests/test_managed_secrets.py` (`test_internal_delete_removes_a_secret_its_caller_manages`, `test_internal_delete_refuses_a_secret_its_caller_does_not_manage`, `test_internal_delete_takes_only_a_listed_manager`, `test_internal_delete_of_an_unknown_id_is_404`, `test_internal_delete_keeps_a_secret_a_hypervisor_references`, `test_internal_delete_fails_closed_when_the_reference_check_cannot_answer`); `services/secrets/tests/test_internal_router_direct.py` (`test_internal_delete_managed_direct`); `services/secrets/tests/test_route_contract.py` (`test_an_unknown_id_is_the_exact_404_on_the_internal_delete`)
- **OPS-SECRET-24.** Every internal route checks the token before FastAPI reads the
  request body or validates the path, the query, or the body (the router's route
  class), so a missing, empty, or wrong token is 403 `Invalid internal token`
  (OPS-SECRET-10) for any request, a body that is not JSON, holds a lone surrogate, or
  runs past the body limit, a path value that is not a UUID, and a token header holding
  a byte past ASCII (IAM-INTERNAL-1) included: never a 422, a 413, or a 500, nothing of
  the body is read,
  and nothing is created, removed, or looked up. With the token, the body is judged as
  on every route (a body that is not JSON is the shared 422 `json_invalid`, one over the
  limit the 413 of OPS-VALID-9). The route walk of OPS-SECRET-21 fails on a route under
  `/internal` served by any other route class. Both internal reveals answer `managed_by` with `{id,
  name, data}` and keep answering a managed secret: that is how its manager reads it,
  and how execution reads the credential of a hypervisor pointed at it before it was
  marked managed. No value of a managed secret reaches a log line. Issue #1650. \
  Enforced in: `services/secrets/app/routers/internal.py` (`InternalTokenFirstRoute`, `require_internal_token`, `_reveal`); `services/secrets/app/schemas/secret.py` (`InternalSecretValueResponse`) \
  Pinned by: `services/secrets/tests/test_managed_secrets.py` (`test_internal_create_without_the_token_is_403_before_the_body_is_read`, `test_internal_create_without_the_token_is_403_and_reads_nothing_of_the_body`, `test_internal_create_with_the_token_reads_the_body_and_answers_its_errors`, `test_internal_delete_without_the_token_is_403_whatever_the_path_and_query`, `test_internal_delete_without_the_token_is_403_before_any_lookup`, `test_internal_reveal_without_the_token_is_403_whatever_the_path`, `test_an_internal_token_holding_a_non_ascii_byte_is_403`, `test_the_route_walk_sees_an_internal_route_that_does_not_check_the_token_first`, `test_internal_create_stores_a_managed_secret`, `test_internal_reveals_answer_null_for_an_unmanaged_secret`, `test_no_log_record_of_a_managed_cycle_holds_the_value`); `services/secrets/tests/test_internal_router_direct.py` (`test_require_internal_token_dependency_refuses_a_wrong_token`); `tests/integration/test_secrets_flow.py` (`test_managed_secret_lifecycle_through_the_internal_routes`)

**The Secrets page.** Administration, Secrets (`/admin/secrets`, issue #1330) lists,
creates, edits, and deletes the secrets an admin manages and rotates the data key, over
the routes above with no backend change. A value goes in and never comes out: the page
never calls the reveal route, and no answer of a route it calls carries a value, so it
has no one-time display. Its surfaces are `frontend/src/pages/admin/SecretsPage.tsx`,
`frontend/src/components/admin/CreateSecretDialog.tsx`,
`frontend/src/components/admin/EditSecretDialog.tsx`,
`frontend/src/components/admin/SecretEntriesFields.tsx`,
`frontend/src/components/admin/SecretName.tsx`, `frontend/src/api/secrets.ts`,
`frontend/src/lib/secrets.ts`, and `frontend/src/types/secret.types.ts`.

- **OPS-SECRET-25.** The Secrets page sits in the AdminGuard route group, so only an
  admin or superadmin reaches it, and it has no role check of its own: every write route
  is admin only (OPS-SECRET-1, OPS-SECRET-11, OPS-SECRET-12, OPS-SECRET-17) and both roles
  may do everything on it. It lists, in the list route's order (by name), every secret
  whose `managed_by` is empty, with its name, type (labelled, or as answered for a type
  the page does not know), description, key version, and last update in the viewer's
  time zone. A secret a service manages is left out by owner decision (issue #1330): the
  admin routes refuse to change it (OPS-SECRET-21) and its webhook removes it; when only
  such secrets exist, the page shows its empty state. The page never calls `GET
  /secrets/{secret_id}/value`. A secret's name is operator text that may hold a format
  character, a direction control among them (OPS-SECRET-1): in the table, the delete
  confirmation, and the edit dialog's title it is in a `<bdi>` (`SecretName`) that
  breaks anywhere, as `containedText` gives it, in a toast it is as `isolated` gives it
  (`containedText` of it between U+2068 and U+2069; CONVENTIONS, Toasts), so no character
  of it reorders text outside it; the description in the table is in a `<bdi>` as
  `containedText` gives it too; the name is rendered as text and never as a link, and
  each row's actions, `Edit secret <name>` and `Delete secret <name>`, are plain text
  labels that end with the name. \
  Enforced in: `frontend/src/routes.tsx` (`SecretsPage`); `frontend/src/lib/adminNav.ts` (`ADMIN_NAV`); `frontend/src/lib/secrets.ts` (`adminSecrets`, `secretTypeLabel`); `frontend/src/components/admin/SecretName.tsx` (`SecretName`); `frontend/src/pages/admin/SecretsPage.tsx` (`SecretsPage`, `noAdminSecrets`); `frontend/src/lib/operatorText.ts` (`containedText`, `isolated`) \
  Pinned by: `frontend/src/test/routes.test.tsx` (`the set of AdminGuard-guarded paths equals the expected list exactly`); `frontend/src/test/pages/SecretsPage.test.tsx` (`lists every secret no service manages, in the route's order, with metadata only and actions named for it`, `shows the empty state when there is no secret, or only managed ones`, `each row's actions end with the name, and the confirmation and the edit title isolate it`, `a name or description holding a stray U+2069, an open isolate, or a separator is contained in its <bdi>`); `frontend/src/test/lib/secrets.test.ts` (`lists every secret no service manages, in the route's order`, `labels the five types and shows any other type as the server answered it`); `tests/integration/test_secrets_flow.py` (`test_the_secrets_page_calls_answer_no_secret_value`); `tests/e2e/test_secrets_playwright.py` (`test_secret_create_replace_refused_delete_then_delete`); `tests/e2e/test_secrets_playwright.py` (`test_secret_and_hypervisor_names_with_a_stray_isolate_close_reorder_nothing_outside`)
- **OPS-SECRET-26.** The create form takes a name, a type (the five of OPS-SECRET-1,
  `generic` preselected), an optional description, and the value as one or more
  entries, each a key and a value, sent as `data`; the edit form takes the type, the
  description, and, only when Replace the stored value is on, new entries that replace
  the whole value (OPS-SECRET-11). The name cannot be edited. Each edit field starts as
  the secret's own; a type the page does not know is offered first in the type select,
  as the service answered it and isolated (`isolated`, so a stray U+2069 in it is
  dropped from the option's text, never from its value). The edit request carries only
  the fields the
  admin changed, and only those are judged: an untouched type, even one the service no
  longer accepts, and an untouched description are never sent. Save with nothing
  changed sends no request (the route would still record the admin as `updated_by`,
  and move `updated_at` when that admin is not the one who last updated the secret,
  OPS-SECRET-31)
  and closes the dialog with the toast `No changes to save`. Both forms refuse what the
  service refuses: an empty name, a name over 255 code points, a name holding a lone
  surrogate, a control character, U+2028, or U+2029, or starting with
  `webhook-signing-key-` (case-sensitive); a description over 1024 code points or
  holding a lone surrogate; no entries, a key or value holding a lone surrogate, and two
  entries with the same key (an object holds a key once). An entry whose key and value
  are both empty is blank: the form starts with one, and Add entry adds one. A blank
  entry is never sent or judged, wherever it stands and however many there are, so an
  entry the admin added and did not fill is never stored, and two blank entries are not
  two entries with the same key; an entry with only a key, or only a value, is filled
  and sent, an empty key included. They refuse more in two recorded kinds of case,
  never silently: a value whose
  every entry is blank, on create or on a replacement, which the service accepts and
  stores as one entry keyed `""` and valued `""`, refused by decision because Save with
  nothing typed would otherwise replace a stored credential with it, with the toast
  `A value needs at least one entry with a key or a value; an entry with both empty can be stored through the API`
  (the API accepts it for a caller who means it); and text the page's fields cannot
  hold as typed, which the service accepts: a line break in a key or a description (one-line fields) and a carriage return in a
  value (a browser text field turns it into a line feed). Such a value is stored through
  the API, and the refusal says so. A NUL in the description is refused by both: the
  form first, and the service with the 422 of OPS-SECRET-30. Everything else is sent exactly as typed, nothing
  trimmed or normalized: an empty key or value in a filled entry, spaces anywhere, a NUL or control
  character in a value, a line feed in a multi-line value, and a key named `__proto__`, `constructor`, `prototype`, or like any other
  member of a JavaScript object: each entry is defined as an own key of the body, never
  assigned, and the HTTP client sends a body exactly as built (`sendBodiesAsBuilt`,
  `docs/specs/CONVENTIONS.md`), so every entry reaches the service, which stores each
  byte for byte. The page promises no order of the entries: the body holds array-index
  keys first, and the service stores the entries ordered by key (`serialize_data`). A
  refusal is a toast before any request whose text names the field and the entry's
  number, never a typed name, key, value, or description. A body past the service's body
  limit (configurable per deployment) is left to the service, whose 413 the page shows.
  A value field is a password input with `autocomplete` off and the placeholder
  `password`, and no show control; an entry's Multi-line value turns it into a textarea
  for a key file or certificate, which keeps line feeds byte for byte. A browser changes
  some text on its way into a field, so a paste or a drop is refused with a notice tied
  to the field through `aria-describedby`, never changed, when it holds a line break and
  goes into a one-line field (the name, the description, a key, a one-line value: each
  would drop it) or holds a carriage return and goes into the textarea (which would turn
  it into a line feed); Multi-line value cannot be turned off while the value holds a
  line break. A stored description holding a line break is read-only in the edit form,
  with a hint, and is kept byte for byte and never sent unless the admin presses the
  button Replace description (shown only then, described by the same hint), which
  unlocks the field, empties it, and moves focus to it, so nothing of the old text is
  altered: what is typed then is sent as the new description, and a field left empty
  sends `description: ""`, which clears it (the route keeps the stored description when
  it is given null or no `description`). Every field carries `autocomplete="off"` (never
  `new-password`, which invites a generated password) and the password-manager opt-outs
  `data-1p-ignore`, `data-lpignore="true"`, `data-bwignore`, and
  `data-form-type="other"`; the name, the keys, and the multi-line value also carry
  `autocorrect="off"`, `autocapitalize="off"`, and `spellcheck="false"`, and the
  multi-line value `data-gramm="false"` and `data-enable-grammarly="false"`. A browser
  may still offer to save a typed value; the admin declines. These attributes are pinned
  in jsdom only; no test runs a real browser or password manager.
  `frontend/src/test/fixtures/secretFormCases.json` holds forms, the body sent for each,
  and the service's answer, with each case the page cannot send marked
  `page_cannot_send` and each case the form refuses although the service accepts it
  marked `known_disagreement` (a value of only blank entries, `accepted` true); the frontend test holds the form to it and the
  backend test sends each body to the running app. \
  Enforced in: `frontend/src/lib/secrets.ts` (`secretFormProblem`, `secretEditProblem`, `isSecretType`, `secretDescriptionProblem`, `secretEntriesProblem`, `isBlankEntry`, `sentEntries`, `NO_FILLED_ENTRY_TEXT`, `holdsLoneSurrogate`, `holdsRefusedNameCharacter`, `secretCreateBody`, `secretUpdateBody`, `entriesData`, `pasteRefusal`, `oneLinePasteRefusal`, `RESERVED_SECRET_NAME_PREFIXES`, `SECRET_TYPES`); `frontend/src/api/sendAsBuilt.ts` (`sendBodiesAsBuilt`, `bodyAsBuilt`, `copiedByAxios`); `services/secrets/app/services/keyring.py` (`serialize_data`); `frontend/src/components/admin/SecretEntriesFields.tsx` (`SecretEntriesFields`, `PasteNotice`); `frontend/src/components/admin/secretFieldGuards.ts` (`PASSWORD_MANAGER_OPT_OUT`, `NO_TEXT_ASSIST`, `GRAMMAR_OPT_OUT`, `useOneLinePasteGuard`); `frontend/src/components/admin/CreateSecretDialog.tsx` (`CreateSecretFlow`, `SecretTypeField`); `frontend/src/components/admin/EditSecretDialog.tsx` (`EditSecretFlow`); `frontend/src/lib/operatorText.ts` (`isolated`) \
  Pinned by: `frontend/src/test/lib/secrets.test.ts` (`offers exactly the service's types and reserved prefixes`, `covers both outcomes, so a check too strict or too lax fails a case`, `the only cases the form refuses although the service accepts them are values of only blank entries`, `a blank entry is never sent or judged, whatever its place, and only a value of nothing but blank entries is refused`, `the only cases the page cannot send, though the service accepts them, are line breaks in a one-line field and a carriage return in a value`, `the body builder keeps a multi-line value byte for byte: every line feed, carriage return, and trailing space`, `two entries with the same key are refused, naming the entries and never the key or a value`, `keys that differ only in case or in spaces are different keys`, `no refusal ever carries a typed name, key, value, or description`, `finds a lone surrogate anywhere and accepts every well-formed pair`, `refuses in a name exactly Cc and the two separators, at the edges of each run`, `the paste guard (OPS-SECRET-26)`); `services/secrets/tests/test_secret_form_parity.py` (`test_the_form_offers_exactly_the_schemas_types_and_reserved_prefixes`, `test_the_cases_cover_both_outcomes_on_every_field`, `test_the_only_known_disagreements_are_values_of_only_blank_entries`, `test_a_blank_entry_is_never_in_a_sent_body`, `test_the_only_cases_the_page_cannot_send_are_line_breaks_and_carriage_returns`, `test_the_service_accepts_a_sent_create_body_exactly_when_the_table_says`, `test_the_service_accepts_a_sent_edit_body_exactly_when_the_table_says`); `frontend/src/test/api/sendAsBuilt.test.tsx` (`%s: every user-chosen key arrives with its value, in the order built, at every depth and at the top`, `a body of only __proto__, constructor, or prototype arrives with that entry`, `the token-refresh replay sends the same body as the first attempt`, `%s: %s`, `each call above reaches the server with its own method`); `frontend/src/test/pages/SecretsPage.test.tsx` (`a multi-line value goes in a textarea and is sent byte for byte`, `every entry the admin entered is in the JSON text the server receives, keys named like object members included`, `a secret whose only entry is keyed %s is sent with that entry`, `Replace sends every entry the admin entered in the JSON text the server receives, keys named like object members included`, `a paste the field would change is refused with a notice, never changed`, `a paste or drop with a line break into %s is refused with a notice tied to the field, never changed`, `every field opts out of password managers and of text the browser would rewrite`, `a stored description holding a line break is read-only, kept, and never sent`, `Replace description empties the field, and what is typed then is sent as the new description`, `Replace description with the field left empty clears it, sending an empty description`, `Replace description is reached and pressed from the keyboard, and moves focus to the emptied field`, `a stored description without a line break offers no Replace description control`, `Create with no entry filled is refused before any request; an entry left blank beside a filled one is not sent`, `an entry with only a key or only a value is filled, and is sent, an empty key included`, `Replace with nothing typed is refused before any request, so the stored value is kept`, `Replace sends only the entries filled: one added and left blank is not stored`, `the edit description refuses a pasted line break with a notice, and its fields opt out of password managers`, `a form the service would refuse is refused before any request, with a message that holds no typed text`, `without Replace it sends only what changed and never a value; the stored value is never shown`, `turning Replace off drops what was typed, and the save sends no value`, `Save with no field changed sends no request and closes the dialog`, `changing only %s sends only that field`, `a secret of a type the page does not know keeps it unless the admin picks another`); `frontend/src/test/lib/secrets.test.ts` (`an untouched field is neither sent nor judged, a type the page does not know included`, `each changed field alone is the only field in the body`); `frontend/src/test/pages/SecretsPage.test.tsx` (`a stored type holding a stray U+2069 is offered contained in its isolate, and kept as answered`)
- **OPS-SECRET-27.** What the admin types is held only in the state of the dialog's
  inner flow (`CreateSecretFlow`, `EditSecretFlow`), mounted while the dialog is open
  and unmounted when it closes: never in the query or mutation cache (the request goes
  through `useOneTimeSecretRequest`, which keeps neither the body nor the answer), a
  store, web storage, the URL, history or router state, a cookie, `window.name`, a
  toast, the console, the document title, or an attribute of any element but its own
  field. Closing the dialog drops it; reopening starts empty. While a create or edit is
  out, the dialog's close paths do nothing (Escape, the close button, a native close),
  its fields and buttons are disabled, the page asks before an in-app navigation leaves
  it, and the browser asks before a reload or a tab close (`OneTimeSecretLeaveGuard`,
  with one text for the request; a filled form that was not sent asks nothing). The
  list is refetched whatever the outcome. A success closes the dialog with a toast; an
  answer that lands after the page was left is reported in a toast that stays until
  dismissed as created, or saved, but never confirmed on the page, never as a success;
  a failure that is not a refusal the service wrote (`REFUSES_WITH_4XX_OR_503`: no answer,
  an unreadable or unusable one, any status that is neither a 4xx nor a 503 the service wrote) says the
  secret may have been created, or the change saved, in a toast that stays until
  dismissed; a refusal shows the service's text, and the form stays as typed. That rule
  holds for these routes: each answers its 4xx and its 503 with nothing written. \
  Enforced in: `frontend/src/components/admin/CreateSecretDialog.tsx` (`CreateSecretDialog`, `CreateSecretFlow`); `frontend/src/components/admin/EditSecretDialog.tsx` (`EditSecretDialog`, `EditSecretFlow`); `frontend/src/api/secrets.ts` (`useCreateSecret`, `useUpdateSecret`, `isUsableSecretAnswer`); `frontend/src/api/oneTimeSecret.ts` (`useOneTimeSecretRequest`); `frontend/src/lib/removalOutcome.ts` (`REFUSES_WITH_4XX_OR_503`, `toastWriteFailure`); `frontend/src/lib/unsavedChanges.ts` (`UNSAVED_SECRET_SAVING_TEXT`) \
  Pinned by: `frontend/src/test/pages/SecretsPage.test.tsx` (`sends what was typed as typed, closes, and holds the value nowhere but its field, before or after close`, `a value holding characters that markup escapes is held nowhere else either`, `does not close while the request is out, asks before leaving, and sends one request`, `does not ask before leaving with a filled form, since nothing is sent yet`, `an answer that lands after the page was left is reported as created but unconfirmed, never as a success`, `Replace sends the new value as typed, and holds it nowhere but its field, before or after close`, `a 404 (another admin deleted it) shows the server's text, and the refetched list drops the row`, `an answer that lands after the page was left is reported as saved but unconfirmed`); `tests/e2e/test_secrets_playwright.py` (`test_secret_create_replace_refused_delete_then_delete`)
- **OPS-SECRET-28.** Delete asks in a confirm dialog before it sends the delete; while it
  is out, the confirm dialog's buttons and the row's Edit and Delete are disabled, so a
  double click sends one request. The list is refetched whatever the outcome. A delete
  refused because hypervisors reference the secret (OPS-SECRET-13) keeps the row and
  says, in a toast that stays until dismissed, which hypervisors use it, each name
  isolated (`isolated`), and to point it (one hypervisor) or each of them (several) at
  another secret,
  or delete it, first (issue #1788); any other refusal
  (the 503 of OPS-SECRET-14) shows the service's text and keeps the row; a 404 (another
  admin deleted it) shows the text, and the refetched list drops the stale row. A delete
  with no usable answer (no answer, an unreadable one, a 500, a gateway 502, 503, or 504) says,
  in a toast that stays until dismissed, that the secret may have been deleted
  (`toastWriteFailure`: the route answers its 4xx and its 503 before the delete). The
  page's tests fail on any request under the secrets API but the list, create, update,
  delete, and rotate routes. After a delete or an edit the server took, every row's Edit
  and Delete are held (`aria-disabled`, their click ignored, focus kept) from that
  success until the list read after it (the one it started, or the next one when the
  page was left before the answer) has landed or failed, whenever the rows shown were
  stored before that success, the page left and opened again meanwhile included, so a
  secret is never edited or deleted again from the old list; before a success, and after
  that read, no read of the list holds them (`useReadAfterAction`, issue #1799). \
  Enforced in: `frontend/src/pages/admin/SecretsPage.tsx` (`handleDelete`, `inUseText`, `DELETE_ANSWER_LOST_TEXT`); `frontend/src/lib/secrets.ts` (`secretInUseHypervisors`); `frontend/src/api/secrets.ts` (`useDeleteSecret`); `frontend/src/lib/removalOutcome.ts` (`toastWriteFailure`); `frontend/src/pages/admin/SecretsPage.tsx` (`listRead`) \
  Pinned by: `frontend/src/test/pages/SecretsPage.test.tsx` (`Delete asks first, and Cancel sends nothing`, `Delete deletes that secret, toasts, and the row is gone; a double click sends one request`, `a delete refused because hypervisors use the secret names them, isolated, and keeps the row`, `one hypervisor is named in the singular`, `a 503 (the reference check could not run) shows the server's text and keeps the row`, `a 404 (another admin deleted it) shows the server's text and refetches, so the stale row goes`, `a delete with no usable answer (%s) says it may have happened, until dismissed, and refetches the list`); `frontend/src/test/lib/secrets.test.ts` (`reads the hypervisors of an in-use refusal, and nothing else as one`); `tests/e2e/test_secrets_playwright.py` (`test_secret_create_replace_refused_delete_then_delete`); `frontend/src/test/removal/removalPages.test.tsx` (`after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`); `frontend/src/test/removal/readAfterAction.test.tsx` (`after a delete the server took, another row's Edit is held until the read lands`, `after an edit the server took, the row's Edit is held until the read lands`); `frontend/src/test/hooks/useReadAfterAction.test.tsx` (`an unmount and remount while the read is out still holds the old rows, until the read lands`, `the page left while the action was out (no query active at the success): the old rows are held when shown again, until the next read lands`, `a key change before the read lands holds the new key until its data is newer; after the read lands a key change holds nothing`, `the read after a success fails: nothing is held, and a later read that lands replaces the rows, holding nothing`, `before any success, a read (a refetch, another component's invalidation) holds nothing`); `frontend/src/test/lib/operatorText.test.ts` (`wraps text between U+2068 and U+2069, and leaves a plain or right-to-left name as it is`, `the two reported shapes stay inside: db, U+2069, U+202E, -root; and U+05D0, U+2067, x`, `treats an unmatched opener, an extra closer, a nested pair, and a separator together, each by its own rule`, `holds the invariant for every one, ordered pair, and ordered triple of the class, between ordinary and right-to-left letters`); `tests/e2e/test_secrets_playwright.py` (`test_secret_and_hypervisor_names_with_a_stray_isolate_close_reorder_nothing_outside`)
- **OPS-SECRET-29.** Rotate Encryption Key asks in a confirm dialog, then sends one
  `POST /keys/rotate` (OPS-SECRET-17) and refetches the list whatever the outcome. The
  confirmation says that it re-encrypts every stored secret, webhook signing keys
  included, under a new data key; that no value changes and `SECRETS_KEK` stays as it is
  (`rotate_dek` wraps the new data key under the running `SECRETS_KEK`); that it is not
  the answer to a leaked credential (replace that value) or to a leaked `SECRETS_KEK`
  (the `SECRETS_KEK_PREVIOUS` steps in `docs/OPERATIONS.md`); and that with more than one
  secrets replica it must not run while the replicas run different `SECRETS_KEK` values
  (a replica whose `SECRETS_KEK` did not wrap the new data key cannot load it). A success
  names the new version and the count re-encrypted; a refusal (the 409 of OPS-SECRET-18,
  a 503) shows the service's text; any other failure (no answer, a 500, a gateway 503 or 504)
  says, in a toast that stays until dismissed, that the key may have been rotated and the
  rotation may still be in progress, to reload the page in a moment, and that rotating
  again is safe: the rotation commits in one transaction or changes nothing, a second
  one waits on the advisory lock and moves to the next version, and no value changes. \
  Enforced in: `frontend/src/pages/admin/SecretsPage.tsx` (`handleRotate`, `ROTATE_ANSWER_LOST_TEXT`); `frontend/src/api/secrets.ts` (`useRotateSecretKeys`); `services/secrets/app/services/keyring.py` (`rotate_dek`) \
  Pinned by: `frontend/src/test/pages/SecretsPage.test.tsx` (`asks first; Cancel sends nothing; Rotate sends one request and the list shows the new version`, `after %s it shows the service's text and refetches the list`, `after %s it says the rotation may have happened or be in progress, until dismissed, and refetches`)
- **OPS-SECRET-30.** A create (`POST /secrets`, `POST /internal/secrets`) or an update
  (`PUT /secrets/{secret_id}`) whose `description` holds a NUL character, anywhere in
  the string, answers 422 with one item `{"type": "text_holds_nul", "loc": ["body",
  "description"], "msg": "Value holds a NUL character, which no database column
  takes"}` before the route runs, and stores or changes nothing. PostgreSQL refuses a
  NUL in `secrets.description` (SQLSTATE 22021); before issue #1764 the schema took one
  and the commit answered 500. A tab or a line break is stored. A name keeps its own
  rule (OPS-SECRET-1 on a create, OPS-SECRET-9 on the read by name), and a value is
  encrypted, so neither needs this one. \
  Enforced in: `services/common/herd_common/column_text.py` (`ColumnText`, `refuse_nul`, `NUL_TEXT_TYPE`, `NUL_TEXT_MESSAGE`); `services/secrets/app/schemas/secret.py` (`_SecretFields`, `SecretUpdate`) \
  Pinned by: `services/secrets/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_a_create_with_a_nul_in_its_description_is_a_422_and_stores_nothing`, `test_an_internal_create_with_a_nul_in_its_description_is_a_422_and_stores_nothing`, `test_an_update_with_a_nul_in_its_description_is_a_422_and_changes_nothing`, `test_a_description_with_tabs_and_newlines_is_stored`); `services/secrets/tests/test_request_text_nul_live_pg.py` (`test_a_create_and_an_update_with_a_nul_description_are_a_422_with_no_query`, `test_postgres_refuses_a_nul_in_a_description`)
- **OPS-SECRET-31.** Both tables, `key_versions` and `secrets`, live in the schema
  `DB_SCHEMA` names (`secrets` in compose; the unit suites set it empty, the default
  schema). A secret's `created_at` and `updated_at` are set by the database when the
  row is inserted (a server default). The service's ORM sets `updated_at` again
  whenever a write through it changes a column of the row (`onupdate` in the model):
  a PUT that changes a field, and a PUT by an admin other than the one who last
  updated the secret, since it changes `updated_by` (OPS-SECRET-11). A PUT that changes
  no column, such as one with no field by the admin who last updated the secret,
  leaves `updated_at` as it was, and so does a read, the metadata read or a reveal.
  The service never writes `created_at` after the insert. The migration chain gives
  `updated_at` only the server default and no trigger, so a write made outside the
  service's ORM leaves it as it was. \
  Enforced in: `services/secrets/app/models/secret.py` (`KeyVersion`, `Secret`, `_schema`, `_fk_target`); `services/secrets/app/routers/secrets.py` (`update_secret`) \
  Pinned by: `services/secrets/tests/test_secret_row.py` (`test_a_put_moves_updated_at_and_a_read_does_not`, `test_create_records_its_admin_and_a_put_records_its_own`, `test_a_put_with_no_field_moves_updated_at_only_for_another_admin`); `services/secrets/tests/test_service_wiring_as_deployed.py` (`test_both_tables_are_built_and_written_in_the_db_schema`)
- **OPS-SECRET-32.** The service's OpenAPI document declares each route's answer as the
  route tables of sections 5 and 7 give it, and documents the `X-Internal-Token` header
  on every internal route. \
  Enforced in: `services/secrets/app/routers/secrets.py` (`create_secret`, `list_secrets`, `get_secret`, `reveal_secret`, `update_secret`, `delete_secret`, `rotate_keys`); `services/secrets/app/routers/internal.py` (`internal_create_managed`, `internal_delete_managed`, `internal_reveal_by_id`, `internal_reveal_by_name`, `require_internal_token`) \
  Pinned by: `services/secrets/tests/test_route_contract.py` (`test_the_expected_table_names_every_route_of_the_routers`, `test_each_route_declares_its_success_status_and_body`, `test_each_declared_body_schema_names_its_fields`, `test_each_internal_route_documents_the_token_header`)

**Out of scope.** Granting `view` and `manage` (`identity-and-access.md`); hypervisor
registration and its secret check (`inventory.md`); how execution uses a hypervisor
credential (`dynamic-resources.md`).

### 8.13 User preferences

**What it does.** Each user's saved list filters, page sizes, and other per-user settings
are stored on the server, so they follow the user between browsers.

**Surfaces.** `services/user-profile/app/routers/preferences.py`,
`services/user-profile/app/services/preferences_service.py`; the browser side is
`frontend/src/stores/preferencesStore.ts` (OPS-PREF-12, OPS-PREF-13, OPS-PREF-15, and OPS-PREF-16), its use
specified with the pages (`inventory.md`, `topology.md`, `reservations.md`).

**Rules.**

- **OPS-PREF-1.** Every route acts on the caller's own row, keyed by the token's subject;
  a missing or non-UUID subject is 401. `GET /preferences` creates an empty row on first
  access, and two first accesses at once converge on one row. Every route, the internal
  read included, answers `PreferencesResponse` (`user_id`, `saved_filters`,
  `page_sizes`, `extras`, `updated_at`) and declares it as its 200 answer in the
  service's OpenAPI document. \
  Enforced in: `services/user-profile/app/routers/preferences.py` (`get_preferences_endpoint`, `response_model`); `services/user-profile/app/services/preferences_service.py` (`get_or_create`) \
  Pinned by: `services/user-profile/tests/test_preferences.py` (`test_get_preferences_auto_creates_empty`, `test_get_preferences_idempotent`, `test_user_isolation`); `services/user-profile/tests/test_preferences_edge.py` (`test_get_preferences_invalid_uuid_in_sub_returns_401`, `test_get_or_create_recovers_from_lost_insert_race`); `services/user-profile/tests/test_preferences_route_contract.py` (`test_the_expected_table_names_every_route_of_the_router`, `test_each_route_declares_its_response_model`)
- **OPS-PREF-2.** `PUT /preferences` replaces all three objects, an omitted one becoming
  empty; unknown body fields are ignored. \
  Enforced in: `services/user-profile/app/routers/preferences.py` (`put_preferences_endpoint`); `services/user-profile/app/services/preferences_service.py` (`replace`) \
  Pinned by: `services/user-profile/tests/test_preferences.py` (`test_put_preferences_replaces_all`, `test_put_preferences_clobbers_existing`, `test_put_preferences_defaults`); `services/user-profile/tests/test_preferences_edge.py` (`test_put_unknown_field_is_ignored`)
- **OPS-PREF-3.** `PATCH /preferences` merges each given object one level deep into the
  stored one, but for a page of `saved_filters` it names in `saved_filter_fields`
  (OPS-PREF-14), and for the notification switches it names (OPS-PREF-17); an omitted or null
  object is left alone, an empty object changes nothing in
  it, and no PATCH can remove a key of the three objects (only `PUT` and `DELETE` can).
  Writes of one user's row (`PUT`, `PATCH`, `DELETE`) take turns: each reads the row under
  a lock it holds until it has committed, so of two sent at the same moment the later one
  starts from what the earlier one stored (issue #2271). \
  Enforced in: `services/user-profile/app/services/preferences_service.py` (`patch`, `_merge`, `_get_for_write`) \
  Pinned by: `services/user-profile/tests/test_preferences.py` (`test_patch_merges_page_sizes_without_clobbering_filters`, `test_patch_shallow_merge_overwrites_same_key`, `test_patch_empty_body_is_noop`); `services/user-profile/tests/test_preferences_edge.py` (`test_patch_explicit_null_does_not_clear`, `test_patch_partial_updates_only_named_keys`, `test_patch_empty_dict_for_key_replaces_with_empty`); `services/user-profile/tests/test_preferences_concurrent_live_pg.py` (`test_patches_at_once_each_keep_what_the_others_changed`, `test_a_put_or_a_delete_queued_behind_a_patch_stands_whole`, `test_first_writes_at_once_converge_on_one_row`); `tests/integration/test_saved_filters_two_sessions.py` (`test_saves_sent_at_the_same_moment_all_land`)
- **OPS-PREF-4.** Each object holds at most 200 keys, `saved_filters` and `extras` at most
  64 KB serialized, and every page size is an integer from 1 to 500 (a boolean is
  refused); a request over a cap is 422. A `page_sizes` object that OPS-PREF-8 and
  OPS-PREF-9 pass is refused with one item `{"type": "value_error", "loc": ["body",
  "page_sizes"], "msg": "Value error, <message>"}` and writes nothing. The key cap is
  judged first (`page_sizes has too many keys (max 200)`); then the keys, in the order
  the request gives them, and the item names the first that fails:
  `page_sizes[<key>] must be an integer` for a value that is not an integer, or
  `page_sizes[<key>] must be between 1 and 500` for one outside that range, `<key>`
  being the key as Python's `repr` writes it (`'devices'`, or `"a'b"` for a key that
  holds an apostrophe). 1 and 500 are stored. \
  Enforced in: `services/user-profile/app/schemas/preferences.py` (`_validate_page_sizes`, `_validate_blob`, `_MAX_KEYS`, `_MAX_PAGE_SIZE`, `_MAX_BLOB_BYTES`) \
  Pinned by: `services/user-profile/tests/test_preferences.py` (`test_put_preferences_rejects_invalid_page_sizes`, `test_put_preferences_accepts_valid_page_size`, `test_put_preferences_rejects_oversized_blob`); `services/user-profile/tests/test_preferences_edge.py` (`test_put_with_non_dict_saved_filters_returns_422`); `services/user-profile/tests/test_preferences_caps.py` (`test_a_page_size_from_1_to_500_is_stored`, `test_a_page_size_past_either_end_is_refused_naming_its_key`, `test_the_refusal_names_the_first_key_that_fails_as_python_repr`)
- **OPS-PREF-5.** The caps apply to the merged result of a PATCH too, for each of the
  three objects: a merge over a cap is 422 `merged <reason>` (for example `merged extras
  has too many keys (max 200)`) and leaves all three objects of the row unchanged; a
  merge that lands exactly on the key cap is stored. \
  Enforced in: `services/user-profile/app/services/preferences_service.py` (`patch`) \
  Pinned by: `services/user-profile/tests/test_preferences_edge.py` (`test_patch_past_blob_cap_returns_422_and_leaves_row_unchanged`, `test_patch_merge_past_key_cap_returns_422`, `test_patch_merge_past_page_sizes_key_cap_returns_422`, `test_patch_rejection_leaves_other_fields_untouched`, `test_patch_overwriting_existing_keys_stays_within_cap`); `services/user-profile/tests/test_preferences_caps.py` (`test_a_patch_whose_merge_is_over_a_cap_is_refused_and_changes_nothing`, `test_the_service_patch_refuses_a_merge_over_a_cap_and_changes_nothing`, `test_a_patch_whose_merge_lands_on_the_key_cap_is_stored`)
- **OPS-PREF-6.** `DELETE /preferences` empties all three objects and answers the empty
  row. \
  Enforced in: `services/user-profile/app/services/preferences_service.py` (`reset`) \
  Pinned by: `services/user-profile/tests/test_preferences.py` (`test_delete_resets_to_defaults`, `test_delete_without_existing_row`)
- **OPS-PREF-7.** The internal read takes a `user_id` (422 when missing or not a UUID),
  needs the internal token (401 `Invalid internal token` when missing, empty, or wrong,
  and then it creates nothing), and creates an empty row when none exists. \
  Enforced in: `services/user-profile/app/routers/preferences.py` (`get_preferences_internal`, `_require_internal_token`) \
  Pinned by: `services/user-profile/tests/test_preferences.py` (`test_internal_endpoint_requires_token`, `test_internal_endpoint_rejects_wrong_token`, `test_internal_endpoint_returns_prefs_and_auto_creates`); `services/user-profile/tests/test_preferences_edge.py` (`test_internal_endpoint_missing_user_id_returns_422`, `test_internal_endpoint_blank_token_value_rejected`); `services/user-profile/tests/test_preferences_route_contract.py` (`test_the_internal_read_refuses_without_the_token_and_creates_nothing`, `test_the_internal_read_with_the_token_answers_and_creates_the_row`)
- **OPS-PREF-8.** A PUT or a PATCH whose `saved_filters`, `page_sizes`, or `extras`
  holds a NUL character in any string or key, at any depth, answers 422 with one item
  of type `text_holds_nul` at `["body", "<field>"]` and the message `Value holds a NUL
  character, which no database column takes`, and writes nothing. The three objects are
  stored in `jsonb` columns, which refuse a NUL (SQLSTATE 22P05); before issue #1764
  the write answered 500. A tab or a line break is stored. \
  Enforced in: `services/user-profile/app/schemas/preferences.py` (`JsonbObject`, `PreferencesReplaceRequest`, `PreferencesPatchRequest`); `services/common/herd_common/column_text.py` (`refuse_nul_deep`) \
  Pinned by: `services/user-profile/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_a_preference_holding_a_nul_is_a_422_and_stores_nothing`, `test_a_preference_with_tabs_and_newlines_is_stored`); `services/user-profile/tests/test_request_text_nul_live_pg.py` (`test_preferences_holding_a_nul_are_a_422_with_no_query`, `test_postgres_refuses_a_nul_in_a_jsonb_preference`)

- **OPS-PREF-9.** A PUT or a PATCH whose `saved_filters`, `page_sizes`, or `extras`
  is nested deeper than 63 levels (`JSON_OBJECT_MAX_DEPTH`, the object itself being
  level 1) answers 422 with one item `{"type": "json_too_deep", "loc": ["body",
  "<field>"], "msg": "Value is nested deeper than 63 levels"}`, naming no value, and
  writes nothing; one at the bound passes this rule (a `saved_filters` or `extras` at
  the bound is stored and answered back). It is judged after
  OPS-PREF-8 and before OPS-PREF-4's caps, by an iterative walk. The response cannot
  serialize an object nested past 255 levels: before issue #1842 such a PUT stored the
  row and answered 500, and so did every later read of it. The bound is
  `herd_common.json_depth`'s, the one inventory holds `field_data` to (INV-COL-7). A
  PATCH's merged result is not judged by it: the merge puts each value at the level the
  request had it, so the result is
  deeper only when the stored object already was (OPS-PREF-10). `saved_filter_fields`
  (OPS-PREF-14) needs no bound: it holds lists of names only, and is not stored. \
  Enforced in: `services/user-profile/app/schemas/preferences.py` (`JsonbObject`, `PreferencesReplaceRequest`, `PreferencesPatchRequest`); `services/common/herd_common/json_depth.py` (`refuse_too_deep`, `JSON_OBJECT_MAX_DEPTH`) \
  Pinned by: `services/user-profile/tests/test_preferences_depth.py` (`test_every_request_object_field_is_guarded_by_the_depth_bound`, `test_the_response_serializes_an_object_at_the_bound`, `test_an_object_one_level_past_the_bound_is_a_422_and_writes_nothing`, `test_an_object_at_the_bound_is_stored_and_answered_back`)
- **OPS-PREF-10.** Every preferences route (`GET`, `PUT`, `PATCH`, `DELETE`, and the
  internal read) answers a stored `saved_filters`, `page_sizes`, or `extras` nested
  deeper than 63 levels without the top-level keys whose values make it too deep: a
  key is kept exactly when the object holding only that key nests at most 63 levels,
  so every other key, and the other two objects, are answered as stored. So a
  notifications opt-out stored in `extras.notifications` beside a deep key is still
  answered to notifications by the internal read (OPS-PREF-7). Each object that leaves
  keys out logs one WARNING per answer with `action` `preferences_object_withheld`,
  `user_id`, and `preference` (the object's name), naming no key and no content, in
  its message or its extras. The answer carries no marker: `PreferencesResponse` has
  no field for one, and the objects are free-form. Only a row stored before issue
  #1842 can hold such an object, and past 255 levels every answer for it was a 500.
  The stored row is not changed by a read; a PUT or a DELETE replaces the stored
  object, and a PATCH merges into it and keeps the deep keys it does not replace
  (OPS-PREF-3); a deep page it names in `saved_filter_fields` becomes the fields named
  (OPS-PREF-14), and a deep `notifications` becomes the switches the PATCH holds
  (OPS-PREF-17). Another
  user's row is not affected. \
  Enforced in: `services/user-profile/app/routers/preferences.py` (`_answer`); `services/common/herd_common/json_depth.py` (`answerable_object`, `nested_deeper_than`) \
  Pinned by: `services/user-profile/tests/test_preferences_depth.py` (`test_every_route_answers_a_row_stored_past_the_bound_without_its_deep_keys`, `test_a_put_or_a_delete_replaces_a_stored_object_past_the_bound`, `test_only_the_keys_that_nest_past_the_bound_are_left_out_of_each_object`, `test_a_stored_notifications_opt_out_beside_a_deep_key_is_still_read`)
- **OPS-PREF-11.** A preferences row created with only its user id holds three empty
  objects, and the table refuses a row whose `saved_filters`, `page_sizes`, or `extras`
  is SQL NULL. The answer's `updated_at` is written by the database: when the row is
  created, and again by each PUT, PATCH, or DELETE that changes a stored object; a read
  (`GET /preferences` or the internal read) leaves it as it was. \
  Enforced in: `services/user-profile/app/models/preferences.py` (`UserPreferences`) \
  Pinned by: `services/user-profile/tests/test_preferences_row.py` (`test_a_row_created_with_only_its_user_id_holds_three_empty_objects`, `test_the_table_refuses_a_row_whose_object_is_sql_null`, `test_the_create_stamps_updated_at`, `test_a_write_that_changes_the_row_sets_updated_at_to_its_time`, `test_a_read_leaves_updated_at_as_it_was`)
- **OPS-PREF-12.** The browser saves nothing over preferences it never read (issue
  #2253). "Not read" is a state of its own, apart from "read, and nothing stored": it
  holds while no read has succeeded for the signed-in account, so while the first read is
  out, after a read that failed, and after an answer that lacks any of the three objects
  (OPS-PREF-1). In that state the pages work with their defaults and every change shows
  at once, but none is sent. The first read that succeeds sends one PATCH with all of
  them: a page's filter object is the stored
  one with only the fields the user changed put over it, and the PATCH names those fields
  (OPS-PREF-15), or it is the user's alone after Clear
  filters, which chooses every field; a page size or a sort is one value under its own
  key and wins over the stored one. A typed search is a change once it applies
  (INV-LIST-9): a text still waiting when the read succeeds, or erased before it
  applied, is applied and saved after the read (INV-LIST-8). The page that is open takes
  the stored value of every control the user has not changed, and goes back to its first
  page when that changes what its list shows. A change is held until a save of it has
  succeeded, and a save that fails is said (OPS-PREF-16). Changes not saved yet are lost on a
  reload and on a sign-out. The preferences store belongs to one account: it is cleared, and read again,
  when the signed-in account changes (IAM-UI-15). Changes not saved yet are then dropped,
  the open page starts anew, and an answer to a read or a save begun before the change, or before
  a sign-out, is ignored. New tokens of the same account change nothing. The browser
  knows who is signed in from the access token, which is also where the service reads the
  account (OPS-PREF-1), so the read does not wait for `GET /auth/me`: one that fails, or
  never answers, holds no change (issue #2274). \
  Enforced in: `frontend/src/queryClient.ts` (`resetOnSignOut`); `frontend/src/components/layout/AppLayout.tsx` (`AppLayout`); `frontend/src/hooks/usePreferencesLoad.ts` (`usePreferencesLoad`); `frontend/src/stores/preferencesStore.ts` (`usePreferencesStore`, `readStoredPreferences`, `readAndApply`, `mergeUnsavedFilter`); `frontend/src/hooks/useRestartOnLatePreferences.ts` (`useRestartOnLatePreferences`) \
  Pinned by: `frontend/src/test/stores/preferencesStore.test.ts` (`tells could-not-be-read from read-and-nothing-stored`, `after %s nothing is sent, and a later read saves every change once, merged`, `a change held through several failed reads is still saved once`, `a filter saved whole leaves no stored field behind, nor does a change after it`, `a read begun before a sign-out that %s after it is not the next account's`, `sign-out drops the failure and the writes held through it`); `frontend/src/test/pages/preferencesNotRead.test.tsx` (`is not sent while the read is %s, then saved once over what was stored`, `is not sent when the read it was made during then fails, nor by a later change`, `is kept across a visit to another page`, `Clear filters is a choice of every filter: no stored one comes back`, `stored filters that arrive late apply from the first page`, `a late read with nothing stored for the page leaves the person on their page`, `rows per page and a sort chosen meanwhile are saved over the stored ones, and nothing else`, `is no search, applied and saved, when the first read answers $when`, `is no search, applied and saved, when the first read ends in $how and $again reads again`, `a text $what ends as the last one, applied and saved once`, `another filter changed meanwhile is saved by the read, and the emptied search 300 ms after it`); `frontend/src/test/pages/preferencesOneAccount.test.tsx` (`when the first account's read was %s`, `starts anew with the new account's stored filters`, `keeps what the person typed when the same account gets new tokens`); `frontend/src/test/components/AppLayout.test.tsx` (`reads the preferences of each account signed in, once, when /auth/me %s`); `tests/e2e/test_inventory_saved_search_late_load_playwright.py` (`test_filter_change_after_a_failed_preferences_read_keeps_the_saved_filters`, `test_a_search_erased_after_a_failed_preferences_read_stays_erased`, `test_a_filter_change_is_saved_while_auth_me_fails`)
- **OPS-PREF-13.** After a failed read the browser reads the preferences again on each
  change of page and each time the browser tab, having been hidden, becomes visible
  again (going to another window beside it and back is no such time), one read at a time
  and never on a timer, until one succeeds; it then reads them no more for that signed-in
  account, so a later failure cannot replace the values held. A read that has not
  ended 15 s after it was sent (`PREFERENCES_TIMEOUT_MS`), whatever it waits on, a token refresh or
  its lock included (issue #2467), is given up and is a failed read. From
  the first failure to the first success one strip under the header, on every page, says
  `Could not load your saved list settings.` with the reason, `Lists open with the default filters, sorting, and rows per page.
  Changes you make now are kept for this visit and saved once your settings load.`, and
  Retry. The button reads `Retrying...` only for a Retry the user asked for, so a read
  tried again on a page change is not announced. \
  Enforced in: `frontend/src/hooks/usePreferencesLoad.ts` (`usePreferencesLoad`); `frontend/src/components/layout/PreferencesNotice.tsx` (`PreferencesNotice`); `frontend/src/stores/preferencesStore.ts` (`usePreferencesStore`); `frontend/src/api/userProfile.ts` (`getPreferences`) \
  Pinned by: `frontend/src/test/api/boundWrites.test.ts` (`%s ends at 15 seconds while the refresh is never answered, and later tokens send nothing`, `%s ends at 15 seconds while another tab holds the refresh lock`); `tests/e2e/test_lost_write_answers_playwright.py` (`test_the_list_settings_notice_does_not_wait_for_another_tabs_refresh`); `frontend/src/test/pages/preferencesNotRead.test.tsx` (`a %s read is said once, with its reason and what happens to changes`, `says nothing while the first read is out, or once a read succeeded with nothing stored`, `Retry stays with its focus while it runs, comes back on another failure, and goes on success`, `a page change reads again, without a word of it, until a read succeeds`, `a hidden tab that becomes visible again reads again, until a read succeeds`, `a read with no answer within 15 seconds is a failed read, said so, and Retry works`, `never repeats a failed read by itself`); `frontend/src/test/stores/preferencesStore.test.ts` (`asks again after a failure, never twice at once, and not at all after a success`); `frontend/src/test/components/AppLayout.test.tsx` (`does not read again on new tokens of the same account after a failed read`)
- **OPS-PREF-14.** A PATCH may name, in `saved_filter_fields`, the fields of a page's
  filter object that it changes: `{"inventory": ["status"]}`. Of a page named there only
  those fields change (issue #2271): a named field that the page's object in
  `saved_filters` holds is stored with its value, null included, a named field it lacks is
  removed, and every other field keeps the value the row holds at that moment, whatever
  the request holds for it. A page not named is replaced whole (OPS-PREF-3), so a caller
  that sends no `saved_filter_fields` is answered as before the field existed. A stored
  value that is no object, or that no read answers (OPS-PREF-10), counts as an empty
  object. Each page named must have an object in the request's `saved_filters`, else the
  PATCH is 422 with one item of type `value_error` at `["body", "saved_filter_fields"]`,
  `Value error, every page named must hold an object in saved_filters`; a page named with
  no field is 422 too. A refused PATCH writes nothing. OPS-PREF-5 judges the result. \
  Enforced in: `services/user-profile/app/services/preferences_service.py` (`_merge_filters`); `services/user-profile/app/schemas/preferences.py` (`PreferencesPatchRequest`) \
  Pinned by: `services/user-profile/tests/test_preferences_named_fields.py` (`test_only_the_named_fields_of_a_page_change`, `test_a_page_not_named_is_replaced_whole`, `test_a_page_with_no_usable_stored_object_takes_the_named_fields`, `test_a_named_page_without_an_object_is_a_422_and_changes_nothing`, `test_a_page_named_with_no_field_is_a_422`, `test_a_refused_saved_filters_is_the_only_item`, `test_named_fields_that_grow_the_row_past_its_cap_are_refused`); `tests/integration/test_saved_filters_two_sessions.py` (`test_a_session_that_read_earlier_keeps_what_the_other_saved`)
- **OPS-PREF-15.** A filter change on a list page saves only what the person changed in
  that browser tab (issue #2271). A tab reads the preferences once (OPS-PREF-13), so
  another tab or browser of the account may have stored newer values since: two tabs that
  change different filters of one list both keep their change, and of two that change the
  same filter the later save stands. The PATCH carries the page's whole filter object as
  the tab shows it and names the changed fields in `saved_filter_fields`: each field
  changed since the last save of it that succeeded, so a field whose save failed is named
  again by the tab's next save, whatever starts it (OPS-PREF-16). That save then stores
  this tab's value of the field, or removes it, even over a value another tab saved in
  between. Clear filters chooses every field: its PATCH names
  none and replaces the page's object, and so does each later PATCH of that page until one
  of them has succeeded, whatever another tab saved in between. A tab does not show
  what another one stored until it reads the preferences again, on a reload or a new
  sign-in. The object is sent whole for a service that does not know
  `saved_filter_fields`: it ignores the field and replaces the page's object, as it did
  for every tab. A tab opened before the field existed still replaces the object. Rows per
  page and a sort are one value under their own key, so their save replaces nothing else;
  one whose save failed is sent again in the same way, and then replaces a newer one that
  another tab saved for the same list in between. Known gap, see #2372. \
  Enforced in: `frontend/src/stores/preferencesStore.ts` (`usePreferencesStore`, `recordFilterChange`, `unsavedPatch`, `settleChanges`); `frontend/src/pages/InventoryPage.tsx` (`persistFilters`); `frontend/src/pages/ReservationsPage.tsx` (`persistFilters`); `frontend/src/pages/TopologyPage.tsx` (`persistFilters`) \
  Pinned by: `frontend/src/test/stores/preferencesStore.test.ts` (`names each field changed since the last save, once, and forgets it once saved`, `names a cleared field, which the object it sends does not hold`, `names nothing after Clear filters, and only the later change once that is saved`, `names a field again with the next change, of any page, when its save failed`, `still names a field changed again while its save was out`, `keeps a change held through the read named until a save of it succeeds`, `a sign-out forgets the changes whose save failed`); `frontend/src/test/pages/preferencesNotRead.test.tsx` (`a %s picked here is saved, and nothing else`, `a %s cleared here is removed, and nothing else`, `a search of %j is saved, and nothing else`, `a change whose save failed replaces the newer value of its filter, and nothing else`, `Clear filters clears the newer values too`); `tests/e2e/test_two_tabs_saved_filters_playwright.py` (`test_two_tabs_that_change_different_filters_keep_both`)
- **OPS-PREF-16.** A change of a filter, a sort, or the rows per page is saved, or the
  page says that it is not (issue #2272). The browser lets go of a change only when a
  PATCH that carries it has succeeded. Until then it stays unsaved in that browser tab, and
  every PATCH carries every unsaved change, of every page, with the value the tab holds
  when the PATCH is sent. A PATCH that fails, or has not ended 15 s after it was
  sent (`SETTINGS_SAVE_LIMIT_MS`), whatever it waits on, a token refresh or its lock included, leaves all of them unsaved. From then until one succeeds,
  or the user reloads the page or signs out, the strip under the header (OPS-PREF-13) says `Could not save your list settings.` with the
  reason, `Your latest changes to filters, sorting, or rows per page are kept for this visit but
  are not saved yet. HERD tries again when you make another change or open another page.`, and
  Retry. It says so of every save, whether or not the page had said before that the
  change would be saved. The PATCH is sent again on Retry, on a change of page, when the
  hidden browser tab becomes visible again, and with the next change, never on a timer.
  The button reads `Retrying...` only for a Retry the user asked for. One PATCH is out at
  a time, so two saves of one tab are stored in the order of its changes, unless one was
  given up after 15 s and reaches the service later; a change made while one is out is
  sent when that one has ended, with that one's changes if it failed. A PATCH the service
  refuses because of one change (OPS-PREF-4) saves none of those it carries; the strip shows
  the reason, and the next PATCH after that change is corrected saves them all. \
  Enforced in: `frontend/src/stores/preferencesStore.ts` (`usePreferencesStore`, `unsavedPatch`, `save`, `saveWhenFree`, `settleChanges`); `frontend/src/api/userProfile.ts` (`patchPreferences`); `frontend/src/hooks/usePreferencesLoad.ts` (`usePreferencesLoad`); `frontend/src/components/layout/PreferencesNotice.tsx` (`PreferencesNotice`) \
  Pinned by: `frontend/src/test/api/boundWrites.test.ts` (`%s ends at 15 seconds while the refresh is never answered, and later tokens send nothing`, `%s ends at 15 seconds while another tab holds the refresh lock`); `frontend/src/test/stores/preferencesStore.test.ts` (`changes made %s stay unsaved when their save fails, and the next try saves each once`, `any later change carries what a failed save left, with the value it has by then`, `never sends a failed save again by itself`, `a sign-out drops the failure and the changes left unsaved`, `trying again does nothing while no save has failed: a waiting change keeps its wait`, `trying again joins a save already out, and takes along a change still waiting`, `a change taken along by a try that fails is not sent again when its own wait ends`, `a change due at a sign-out does not send the next account's failed save again`, `sends one save at a time: changes made while one is out follow once it %s`, `a save begun before a sign-out that %s after it is not the next account's`); `frontend/src/test/pages/preferencesNotRead.test.tsx` (`$reads: the change is saved, and nothing is said`, `$reads: said, kept, and saved on $again`, `the notice stays, with the focus of its Retry, until a save succeeds`, `a change the service refuses is said, and holds back the later ones until it is corrected`, `a save tried again on a page change says nothing new, and fails quietly`, `never repeats a failed save by itself`); `frontend/src/test/pages/preferencesOneAccount.test.tsx` (`a change whose save failed is dropped, with its notice, on %s (issue #2272)`, `a Retry of the first account still out leaves the next account's Retry working`); `tests/e2e/test_inventory_saved_search_late_load_playwright.py` (`test_a_change_whose_save_failed_is_said_and_saved_by_retry`)

- **OPS-PREF-17.** A PATCH may name, in `notification_switches`, the switches of
  `extras.notifications` that it changes, with a default for others (issue #2385):
  `{"changed": {"channels": {"email": true}, "events": {}}, "defaults": {...}}`, each of the
  two holding a boolean by name under `channels` and `events`. Under the row lock
  (OPS-PREF-3) a switch in `changed` is stored, every other stored switch keeps the value the
  row holds at that moment, and one that is neither stored nor in `changed` is stored with
  its default, when the request holds one; the rest of `notifications` and of `extras` stays. A stored value that
  notifications cannot read counts as not stored: a `notifications`, `channels`, or `events`
  that is no object, a switch that is no boolean (a text or a number pydantic reads as one,
  such as `"on"` or 1, is stored as that boolean), or a `notifications` no read answers
  (OPS-PREF-10). `extras` in the same PATCH is merged first. This service knows no
  switch's name or default. A value that does not read as a boolean, or a name that holds a
  NUL, is 422, and OPS-PREF-5 judges the result; a refused PATCH writes nothing. A PATCH whose
  `extras` holds a `notifications` still replaces that object whole (OPS-PREF-3).
  Notifications is the caller (INTEG-PREFS-4). \
  Enforced in: `services/user-profile/app/services/preferences_service.py` (`_merge_switches`, `_readable_switches`, `patch`); `services/user-profile/app/schemas/preferences.py` (`NotificationSwitches`, `NotificationSwitchesPatch`, `PreferencesPatchRequest`) \
  Pinned by: `services/user-profile/tests/test_preferences_notification_switches.py` (`test_only_the_switch_named_changes`, `test_a_switch_neither_stored_nor_named_takes_its_default`, `test_a_switch_with_no_default_is_stored_and_kept`, `test_a_patch_that_names_no_switch_changes_none`, `test_the_rest_of_the_row_stays_and_extras_beside_it_is_merged_first`, `test_a_stored_value_no_read_takes_counts_as_not_stored`, `test_a_switch_that_is_no_boolean_or_holds_a_nul_is_a_422`, `test_switches_that_grow_the_row_past_its_cap_are_refused`, `test_what_else_the_notifications_object_holds_stays`, `test_a_key_beside_the_switches_that_no_read_answers_stays_stored`, `test_a_patch_that_names_no_switch_stores_the_missing_defaults`, `test_a_patch_without_switches_still_replaces_the_object_whole`); `services/user-profile/tests/test_preferences_concurrent_live_pg.py` (`test_saves_of_notification_switches_at_once_all_land`, `test_of_two_saves_of_one_switch_at_once_the_later_stands`); `tests/integration/test_notification_settings_two_sessions.py` (`test_saves_sent_at_the_same_moment_all_land`)

**Out of scope.** Which keys each page stores and the browser's debounce
(the page owners' documents); notification channel preferences (`integration.md`).

### 8.14 Reporting and analytics

**What it does.** An admin picks a time window and sees how many hours each user, device,
topology type, day, group, and lab purpose used, how busy every device in the fleet was,
which devices sat idle, how much of each user's, group's, and device's reserved
device-hours had activity through HERD, and downloads any table as CSV.

**Surfaces.** `GET /reports/utilization` and `GET /reports/utilization.csv` in
`services/reservations/app/routers/reservations.py`; the builder in
`services/reservations/app/services/reporting_service.py`;
`frontend/src/pages/ReportingPage.tsx` (route `/reporting`, behind the admin route guard)
and `frontend/src/api/reporting.ts`. The purpose categories and suggestions it counts are
`reservations.md` (section 8.11); the activity figures are `reservations.md` (section
8.19).

**Rules.**

- **OPS-REPORT-1.** Both report routes are admin only; `start` and `end` are required, an
  `end` not after `start` is 422, and a window longer than `UTILIZATION_MAX_SPAN_DAYS`
  (default 366; 0 disables; a negative value stops the reservations service at startup,
  `reservations.md` RES-CONFIG-1) is 422 naming the limit. A bound whose instant has no UTC
  equivalent (an offset near year 1 or year 9999, such as `0001-01-01T00:00:00+05:00`)
  is 422 `<start or end> must fall between 0001-01-01T00:00:00Z and
  9999-12-31T23:59:59.999999Z once converted to UTC`, checked `start` first; no value of
  `start` or `end` answers 5xx (issue #1523). \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`build_utilization_report`, `_checked_window`); `services/reservations/app/routers/reservations.py` (`_as_utc`, `get_utilization_report`, `get_utilization_report_csv`) \
  Pinned by: `services/reservations/tests/test_rbac_denial.py` (`test_non_admin_denied`); `services/reservations/tests/test_reporting_service.py` (`test_build_report_rejects_inverted_window`, `test_build_report_span_over_max_raises`, `test_build_report_span_at_max_succeeds`, `test_build_report_span_guard_disabled_when_zero`); `services/reservations/tests/test_reporting_edges.py` (`test_a_span_cap_of_one_day_is_a_cap`); `services/reservations/tests/test_coverage_gaps.py` (`test_csv_report_inverted_window_returns_422`); `services/reservations/tests/test_report_utc_days.py` (`test_report_routes_answer_422_for_a_bound_with_no_utc_equivalent`, `test_report_routes_never_answer_5xx_for_extreme_bounds_seeded_sweep`); `services/reservations/tests/test_settings_bounds.py` (`test_a_value_outside_the_bound_stops_settings_from_loading`); `tests/integration/test_reporting.py` (`test_utilization_report_non_admin_forbidden`)
- **OPS-REPORT-2.** A reservation counts for the hours from its `start_time` to its real
  end, clipped to the window: the real end is the earlier of `end_time` and `ended_at`
  (`reservations.md` RES-STATUS-4), or `end_time` when `ended_at` is null (issue #1938).
  So a reservation released or cancelled early counts only up to that instant, and one
  the sweep completed after its `end_time` counts no more than its booking. One with no
  hours in the window, including one that ended at or before its own start or before
  the window opens, is skipped: it adds nothing to any section, its reservation count
  included, and never a negative number. Every section takes these hours: user, device
  (reserved and transit), topology type, day, group, purpose, and fleet. The report query
  loads only reservations whose booked window ends after the window's start and starts
  before the first UTC hour boundary at or after its end (the activity section counts a
  bucket that starts before the end, OPS-REPORT-19), in a status the user, device,
  fleet, or activity section counts; a zero-length reservation inside the window, one
  whose real end makes it zero, and one that starts at or after the window's end, is
  loaded and skipped by these sections. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`build_utilization_report`, `_load_reservations`, `_use_in_window`); `services/reservations/app/services/activity_service.py` (`real_end`) \
  Pinned by: `services/reservations/tests/test_reporting_service.py` (`test_build_report_clamps_window`, `test_build_report_skips_zero_hours`); `services/reservations/tests/test_reporting_edges.py` (`test_build_report_clips_hours_to_window`, `test_a_row_with_no_overlap_is_skipped`, `test_the_report_query_loads_only_rows_that_overlap_the_window`, `test_the_report_query_loads_only_the_statuses_a_section_counts`, `test_the_report_query_loads_the_activity_sections_default_statuses`, `test_a_users_row_counts_each_of_the_users_reservations`); `services/reservations/tests/test_activity_surfaces.py` (`test_a_reservation_starting_after_the_end_inside_its_hour_counts_that_hour`); `services/reservations/tests/test_report_real_end.py` (`test_a_reservation_counts_to_the_earlier_of_its_booked_and_real_end`, `test_every_section_counts_an_early_release_to_its_real_end`, `test_the_report_route_counts_an_early_release_to_its_real_end`); `services/reservations/tests/test_reservation_status_cas_live_pg.py` (`test_the_report_counts_an_ended_at_written_at_an_offset_as_its_instant`); `tests/integration/test_reporting.py` (`test_an_early_release_counts_to_its_real_end_in_the_report`)
- **OPS-REPORT-3.** Without `status`, the user, device, topology type, day, group, and
  purpose sections count only `COMPLETED` reservations and the fleet section counts
  `ACTIVE` and `COMPLETED`; a given `status` list applies to every section. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_utilization_report`, `get_utilization_report_csv`, `FLEET_DEFAULT_STATUS_FILTER`) \
  Pinned by: `services/reservations/tests/test_fleet_report.py` (`test_fleet_counts_active_but_legacy_default_does_not`, `test_explicit_filter_applies_to_fleet_too`, `test_report_route_fleet_defaults_count_active`); `services/reservations/tests/test_reporting_service.py` (`test_build_report_filters_status`); `services/reservations/tests/test_utilization_report_routes.py` (`test_each_section_counts_the_rule_s_statuses_on_both_routes`)
- **OPS-REPORT-4.** The day section splits each reservation's hours at UTC midnight,
  labels each slice with its UTC date, and counts a reservation once per day it touches.
  `start` and `end` may carry any UTC offset, and a value without one is UTC (never the
  host's zone): both routes convert the bounds to UTC before anything reads them, and
  the split converts on its own, so its slices are positive, contiguous, and sum to the
  hours OPS-REPORT-2 counts, the day hours sum to `total_hours` within the four-decimal rounding of each
  value (each day bucket and the total are rounded on their own), and the report echoes
  the window in UTC (issue #1523). The split also holds on the first and the last
  representable UTC day: a slice on 9999-12-31 runs to the window's end, and a day
  before year 1000 is labeled with four digits (`0001-01-01`). \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`_split_per_day`, `to_utc_instant`, `_checked_window`, `_DayHours`, `build_utilization_report`); `services/common/herd_common/timeutil.py` (`to_utc_instant`); `services/reservations/app/routers/reservations.py` (`_as_utc`, `get_utilization_report`, `get_utilization_report_csv`) \
  Pinned by: `services/reservations/tests/test_reporting_edges.py` (`test_split_hours_across_midnight`, `test_split_hours_three_days_full_middle`, `test_build_report_day_buckets_count_unique_reservations_per_day`); `services/reservations/tests/test_reporting_service.py` (`test_build_report_aggregates_by_day_across_midnight`); `services/reservations/tests/test_report_utc_days.py` (`test_split_hours_negative_offset_start_late_in_local_day`, `test_split_hours_positive_offset_labels_the_utc_dates`, `test_split_hours_mixed_offsets_crossing_several_utc_midnights`, `test_split_hours_start_exactly_at_utc_midnight_in_an_offset`, `test_split_hours_naive_bounds_are_utc_under_a_minus_eight_host_zone`, `test_split_hours_last_representable_day_has_no_next_midnight`, `test_split_hours_labels_a_year_before_1000_with_four_digits`, `test_split_hours_naive_start_with_an_offset_end`, `test_split_hours_property_any_offsets_any_window`, `test_build_report_by_day_sums_to_total_for_any_offset_window`, `test_build_report_takes_a_naive_and_an_offset_bound_and_echoes_utc`, `test_report_route_by_day_is_split_at_utc_midnight_for_any_offset`, `test_report_route_hands_utc_bounds_downstream`, `test_report_routes_take_a_naive_bound_as_utc_not_the_host_zone`, `test_report_routes_answer_a_window_at_the_edges_of_the_range`); `tests/integration/test_reporting.py` (`test_utilization_report_by_day_sums_to_total_with_an_offset_start`)
- **OPS-REPORT-5.** The group section rolls each user's hours into every group the user
  belongs to (a user in two groups counts in both) and a user in none into `Ungrouped`;
  when auth cannot answer, every user is `Ungrouped` and the report still answers 200.
  The lookup asks auth in batches of 500 users with a 5 second timeout each, and all
  its batches share one deadline, `USER_GROUPS_LOOKUP_DEADLINE_SECONDS` (10; issue
  #2016): at t seconds a batch it holds 10 / t batches, so 100 batches (50,000 users)
  at 100 milliseconds each and 166 at the 60 milliseconds a request AI-GEN-21 is sized
  at, where an honest report is one batch. A lookup not finished by then is one auth
  could not answer, every user `Ungrouped`, the users of the batches that answered
  included. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`fetch_user_groups_map`, `rollup_by_group`, `USER_GROUPS_LOOKUP_DEADLINE_SECONDS`) \
  Pinned by: `services/reservations/tests/test_reporting_service.py` (`test_rollup_by_group_buckets_users_into_groups`, `test_rollup_by_group_counts_multi_group_user_against_each_group`, `test_fetch_user_groups_map_uses_single_batch_call`, `test_fetch_user_groups_map_fails_soft_on_non_200`, `test_fetch_user_groups_map_fails_soft_on_unreachable`, `test_the_user_groups_lookup_deadline_is_ten_seconds`, `test_fetch_user_groups_map_past_its_deadline_leaves_every_user_ungrouped`, `test_fetch_user_groups_map_under_its_deadline_is_unchanged`); `services/reservations/tests/test_utilization_report_routes.py` (`test_a_slow_user_group_lookup_leaves_every_user_ungrouped`)
- **OPS-REPORT-6.** The purpose sections count device-hours; a reservation with a
  confirmed category counts under it, one with neither a category nor a suggestion
  counts as `unclassified`, and one with only an AI suggestion counts only in
  `by_purpose_suggested` under the suggestion's top category, never in the confirmed
  totals. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`_counted_purpose`, `_PurposeHours`, `_UserPurposeHours`, `_DevicePurposeHours`, `UNCLASSIFIED_PURPOSE`) \
  Pinned by: `services/reservations/tests/test_reporting_service.py` (`test_build_report_aggregates_by_purpose`, `test_build_report_by_purpose_suggested_split`); `services/reservations/tests/test_reporting_edges.py` (`test_a_suggested_purpose_counts_in_no_confirmed_section`, `test_a_reservation_with_no_device_counts_under_its_purpose_with_no_hours`)
- **OPS-REPORT-7.** With `include_transit` on (the default) the device sections also
  count every device on the reservation's fork wiring that it did not reserve, with the
  reservation's hours and confirmed category; a reserved device on a path counts once,
  as reserved, and a suggestion-only reservation adds transit hours but no transit
  purpose rows. In a 200 answer from cabling, an entry whose reservation id is not a UUID
  string is ignored, a device id string that is not a UUID is ignored while the entry's
  other device ids still count, and a null device list adds no transit devices. A device
  list that is not a list (a number, a string, a boolean, an object) adds no transit
  devices either, and a device id that is not a string (a number, a boolean, null, an
  object, a list) is ignored while the entry's other device ids still count; these
  wrongly typed values are logged once per report at WARNING with `action`
  `transit_gear_entries_skipped` and the two counts, never the body (issue #1553). The
  report is still produced. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`build_utilization_report`, `_transit_gear`, `_DeviceHours`, `_DevicePurposeHours`, `_fetch_transit_devices`) \
  Pinned by: `services/reservations/tests/test_transit_gear_rollup.py` (`test_transit_device_inherits_category_and_hours`, `test_reserved_and_transit_dedupes_to_reserved_only`, `test_duplicate_device_ids_in_fork_response_count_once`, `test_mixed_reserved_in_one_transit_in_another`, `test_reservation_absent_from_cabling_map_has_no_transit`, `test_ai_suggested_only_reservation_contributes_no_device_purpose_transit`, `test_transit_devices_of_every_chunk_are_merged`); `services/reservations/tests/test_utilization_report_routes.py` (`test_transit_devices_come_from_one_internal_cabling_call_for_the_counted_rows`, `test_valid_fork_devices_count_around_entries_that_are_not_uuids`, `test_wrongly_typed_entries_are_skipped_and_the_report_is_still_produced`); `services/reservations/tests/test_transit_gear_rollup.py` (`test_a_device_list_of_the_wrong_type_is_skipped_and_logged_once`, `test_device_ids_of_the_wrong_type_are_skipped_and_the_rest_count`, `test_wrongly_typed_entries_across_chunks_log_one_line_per_report`, `test_the_pinned_leniency_logs_nothing`)
- **OPS-REPORT-8.** Transit devices are read from cabling in chunks of 500 reservations;
  a transport error, a non-200, or a 200 whose body is not the declared shape (a body
  that does not parse: not JSON, not UTF-8, or nested deeper than the decoder's recursion
  limit; or one that is not an object holding a `devices` object: a list, a string, a
  boolean, a number, null, an object without `devices`, or `devices` that is not an
  object) from any chunk
  fails the report closed with 503 `{"error": "transit_gear_unavailable"}`, and
  `include_transit=false` makes no cabling call. Each chunk's request has a 10 second
  timeout, and all of them share one deadline set before the first,
  `TRANSIT_LOOKUP_DEADLINE_SECONDS` (20; issue #2016): at t seconds a chunk it holds
  20 / t chunks, so 200 chunks (100,000 reservations in the window) at 100 milliseconds
  each and 333 at the 60 milliseconds a request AI-GEN-21 is sized at, where an honest
  report is one chunk. A lookup not finished by then fails the report closed the same
  way, with none of the chunks that answered used. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`_fetch_transit_devices`, `_TRANSIT_BATCH_CHUNK_SIZE`, `TransitGearUnavailable`, `TRANSIT_LOOKUP_DEADLINE_SECONDS`, `TRANSIT_GEAR_DEADLINE_PASSED`) \
  Pinned by: `services/reservations/tests/test_transit_gear_rollup.py` (`test_chunking_splits_into_500_and_1`, `test_transport_failure_raises_transit_gear_unavailable`, `test_non_200_raises_transit_gear_unavailable`, `test_include_transit_false_skips_the_cabling_call`, `test_transit_devices_of_every_chunk_are_merged`, `test_a_failure_from_any_chunk_raises_transit_gear_unavailable`, `test_a_200_that_is_not_an_object_with_a_devices_object_is_unavailable`, `test_a_200_that_is_not_json_is_unavailable_without_its_text`, `test_a_wrongly_shaped_body_in_any_chunk_is_unavailable`, `test_the_transit_lookup_deadline_is_twenty_seconds`, `test_a_transit_lookup_past_its_deadline_is_unavailable`, `test_a_transit_lookup_under_its_deadline_is_unchanged`); `services/reservations/tests/test_utilization_report_routes.py` (`test_transit_devices_come_from_one_internal_cabling_call_for_the_counted_rows`, `test_a_cabling_failure_is_503_transit_gear_unavailable_on_both_routes`, `test_a_200_of_the_wrong_shape_is_503_transit_gear_unavailable_on_both_routes`, `test_a_cabling_outage_fails_every_csv_section_closed`, `test_include_transit_false_makes_no_cabling_call_on_both_routes`, `test_a_slow_transit_lookup_is_503_within_its_deadline_on_both_routes`)
- **OPS-REPORT-9.** The routes map that failure to 503 `{"error":
  "transit_gear_unavailable"}`. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_utilization_report`, `get_utilization_report_csv`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_utilization_report_cabling_unreachable_is_503`, `test_utilization_report_cabling_non_200_is_503`, `test_utilization_report_csv_cabling_unreachable_is_503`, `test_utilization_report_csv_cabling_non_200_is_503`); `services/reservations/tests/test_utilization_report_routes.py` (`test_a_cabling_failure_is_503_transit_gear_unavailable_on_both_routes`, `test_a_200_of_the_wrong_shape_is_503_transit_gear_unavailable_on_both_routes`, `test_a_cabling_outage_fails_every_csv_section_closed`)
- **OPS-REPORT-10.** The fleet section lists every device inventory returns (paged by 500,
  with the caller's token, stopping at 100,000), each with its hours over the whole
  window as `utilization_pct`, unclamped; devices with no hours are the idle count, and a
  deleted device stays only in the device section. The fleet section lists its devices
  by `utilization_pct` (rounded to two decimals), highest first, then by `name` in code
  point order; devices equal in both keep inventory's order. The device fetch stops after
  a page shorter than 500, or, when the page carries a `total`, after the page that
  brings the distinct devices held to at least `total`; with no `total` only the short
  page stops it. Each device is listed once (issue #2021): inventory lists newest first
  (`created_at` descending, then `id`), so a device created during the walk pushes the
  rest back and an honest later page repeats one, which is dropped and not counted while
  the walk goes on. An inventory that ignores `skip` and answers its first page again
  never brings the count to a `total` past that page and is a null fleet at the page
  bound below. An
  entry without a usable id is not counted either. A `total` that is present must be a non-negative JSON integer (a number written
  without a fraction or exponent, at least 0, and not a boolean); any other (a boolean,
  a negative number, `500.0`, a string, `null`) makes the page unusable (OPS-REPORT-11)
  rather than end the walk early (issue #1977). So a fleet whose size is an exact
  multiple of 500, reported in `total`, takes no extra request. The fetch asks for at
  most 200 pages (100,000 devices); when the 200th page is full and does not reach
  `total`, the fleet is null as if inventory could not answer. The 200 is the shared
  page bound of every walk over another service's list (issue #1991). Each page's
  request has a 10 second timeout, and the whole walk has one deadline,
  `FLEET_DEVICE_WALK_DEADLINE_SECONDS` (20; issue #2016), sized from the page bound:
  the 200 pages fit in 20 seconds at up to 100 milliseconds a page (12 seconds at the
  60 milliseconds a request AI-GEN-21 is sized at), and at t seconds a page it holds
  20 / t pages, so past 100 milliseconds a page the largest fleets the bound accepts
  are null. An honest fleet of 1,000 devices is two pages. A walk not finished by then
  is cancelled and the fleet is null as if inventory could not answer, never the
  devices of the pages read. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`fetch_fleet_devices`, `_fleet_device_id`, `_build_fleet_section`, `FLEET_DEVICE_WALK_DEADLINE_SECONDS`); `services/common/herd_common/upstream_body.py` (`list_walk_pages`, `LIST_WALK_MAX_PAGES`) \
  Pinned by: `services/reservations/tests/test_fleet_report.py` (`test_fleet_section_math_and_idle_devices`, `test_fleet_pct_is_not_clamped_at_100`, `test_device_missing_from_inventory_stays_in_legacy_section_only`, `test_empty_inventory_yields_empty_fleet_section`, `test_fleet_devices_are_listed_busiest_first_then_by_name`, `test_fleet_order_compares_the_rounded_pct_and_keeps_inventory_order_on_a_full_tie`, `test_fetch_fleet_devices_paginates_past_500`, `test_fetch_fleet_devices_lists_every_device_inventory_returns`, `test_fetch_fleet_devices_takes_no_extra_request_at_a_multiple_of_500_in_total`, `test_fetch_fleet_devices_stops_once_the_devices_held_reach_an_integer_total`, `test_a_total_that_is_not_a_non_negative_integer_makes_the_fleet_unusable`, `test_fetch_fleet_devices_stops_at_100_000_devices`, `test_the_200th_page_nulls_the_fleet_only_when_full_and_short_of_an_integer_total`, `test_a_fleet_past_the_200_page_cap_is_null_like_an_unreachable_inventory`, `test_fetch_fleet_devices_takes_its_bound_from_the_shared_constant`, `test_the_fleet_walk_deadline_is_twenty_seconds`, `test_a_fleet_walk_past_its_deadline_is_null_never_the_pages_read`, `test_a_fleet_walk_under_its_deadline_is_unchanged`, `test_an_inventory_that_repeats_its_first_page_is_a_null_fleet`, `test_devices_created_during_the_walk_repeat_none_and_hide_none`, `test_an_entry_without_a_usable_id_is_kept_but_not_counted_toward_total`); `services/reservations/tests/test_utilization_report_routes.py` (`test_a_slow_fleet_walk_is_a_null_fleet_and_a_503_fleet_csv`, `test_an_inventory_that_repeats_its_first_page_is_a_null_fleet_and_a_503_fleet_csv`); `tests/integration/test_reporting.py` (`test_fleet_section_counts_active_and_lists_idle_devices`)
- **OPS-REPORT-11.** When inventory cannot answer, the JSON report answers 200 with
  `fleet` null. Inventory cannot answer also when a page is a 200 whose body does not
  parse (not JSON, not UTF-8, or nested deeper than the decoder's recursion limit) or
  is not an object holding an `items` list, or holds a `total` that is not a
  non-negative JSON integer (`herd_common.upstream_body.is_page_total`; issue #1977),
  on any page; entries inside a well-formed list stay lenient (OPS-REPORT-10) (issue
  #1577). Such a page is logged at WARNING with `action`
  `fleet_inventory_answer_unusable` and the fixed `reason` only. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`fetch_fleet_devices`); `services/common/herd_common/upstream_body.py` (`is_page_total`) \
  Pinned by: `services/reservations/tests/test_fleet_report.py` (`test_fetch_fleet_devices_none_on_non_200`, `test_fetch_fleet_devices_none_on_unreachable`, `test_report_route_fleet_null_when_inventory_unreachable`, `test_an_inventory_page_the_report_cannot_use_is_like_an_unreachable_inventory`, `test_a_later_page_with_an_unusable_total_makes_the_fleet_unusable`, `test_a_full_page_with_an_unusable_total_nulls_the_fleet_through_the_routes`); `services/common/tests/test_upstream_body.py` (`test_only_a_non_negative_json_integer_is_a_page_total`)
- **OPS-REPORT-12.** `execution_run_count` is the number of execution runs created in
  the window (`created_at` at or after `start` and before `end`) whose initiator
  (CFG-RUN-10) is neither `health_poll` nor `device_check`: execution's `total` for
  `GET /runs` with `exclude_initiator=health_poll&exclude_initiator=device_check`. It
  counts the runs a person, an API token, a scheduled apply, a retry, the wiring
  consumer, or a dynamic instance started, and runs written before issue #1937 whose
  initiator is `unknown`. `health_poll_run_count` is the number of runs the health poll
  created in the window, the `total` for `initiator=health_poll`; device check runs are
  in neither count. Both are read from execution with the caller's token, 5 seconds
  each, asked at once, and each is null on its own when its read cannot be answered: no
  token, a transport error, a non-200, a 200 whose body does not parse or is not an
  object (issue #1577), or a `total` that is absent or not a JSON integer at or above 0
  (`is_page_total`). These are not a usable `total`: a negative number (since issue
  #1990), a JSON number with a fraction or an exponent (`7.0` included), `true`, and
  `false`. A 200 that cannot be used is logged at WARNING with its reason code alone.
  The page shows
  `execution_run_count` as its "Execution runs" card and does not show the poll count
  (issue #1937). \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`fetch_execution_run_count`, `fetch_health_poll_run_count`, `_fetch_run_total`, `RUN_COUNT_EXCLUDED_INITIATORS`); `services/reservations/app/routers/reservations.py` (`get_utilization_report`); `services/common/herd_common/upstream_body.py` (`is_page_total`) \
  Pinned by: `services/reservations/tests/test_reporting_service.py` (`test_fetch_execution_run_count_returns_total`, `test_fetch_execution_run_count_swallows_http_errors`, `test_fetch_execution_run_count_returns_none_on_non_200`, `test_fetch_execution_run_count_leaves_out_polls_and_device_checks`, `test_fetch_health_poll_run_count_asks_for_the_polls_only`, `test_each_run_count_is_none_without_a_token_or_a_usable_answer`); `services/reservations/tests/test_fleet_report.py` (`test_an_execution_answer_the_report_cannot_use_is_a_null_run_count`, `test_the_report_counts_runs_without_the_polls_and_the_polls_on_their_own`, `test_each_run_count_is_null_on_its_own_when_execution_cannot_answer_it`); `services/reservations/tests/test_report_utc_days.py` (`test_report_route_hands_utc_bounds_downstream`); `tests/integration/test_reporting.py` (`test_the_run_count_leaves_out_health_polls`)
- **OPS-REPORT-13.** The CSV route serves one `section` (`user`, `device`, `fleet`,
  `purpose`, `user_purpose`, `device_purpose`, `purpose_suggested`, `activity`; anything
  else is 422) as `text/csv` with an attachment name dated with the UTC dates of `start` and
  `end`; hours have four decimals. The `device` and `device_purpose` sections end with a
  `device_name` column and `user_purpose` with an `owner_name` one (issue #2150): each is
  the last column, so a reader by position finds every older column where it was, and the
  id stays as the key. A name that is not known is an empty cell. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_utilization_report_csv`); `services/reservations/app/services/reporting_service.py` (`report_to_csv`) \
  Pinned by: `services/reservations/tests/test_reporting_service.py` (`test_report_to_csv_user_section`, `test_report_to_csv_device_section_carries_transit_columns`, `test_report_to_csv_purpose_suggested_section`, `test_report_to_csv_rejects_unknown_section`); `services/reservations/tests/test_report_utc_days.py` (`test_csv_route_reproduction_matches_json_and_names_utc_dates`); `tests/integration/test_reporting.py` (`test_utilization_report_csv_download`, `test_utilization_report_csv_rejects_unknown_section`); `services/reservations/tests/test_kept_device_names.py` (`test_the_new_name_columns_are_last_and_neutralized`)
- **OPS-REPORT-14.** The `fleet` CSV is 503 `Inventory service is unreachable` when
  inventory cannot answer (OPS-REPORT-11, a page that cannot be read included, issue
  #1577). The `activity`, `device`, and `device_purpose` CSVs read inventory's device list
  once, under the bounds of OPS-REPORT-10, for the current names of their devices, and fail
  soft: when inventory cannot answer, each still answers 200 with the names the
  reservations kept (OPS-REPORT-25; issues #1946 and #2150). The other sections make no
  inventory call. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_utilization_report_csv`); `services/reservations/app/services/reporting_service.py` (`device_names_from_fleet`) \
  Pinned by: `services/reservations/tests/test_fleet_report.py` (`test_csv_route_fleet_503_when_inventory_unreachable`, `test_csv_route_other_sections_skip_inventory_fetch`, `test_csv_route_fleet_section`, `test_an_inventory_page_the_report_cannot_use_is_like_an_unreachable_inventory`); `services/reservations/tests/test_activity_surfaces.py` (`test_the_activity_csv_still_answers_when_inventory_and_auth_cannot`); `services/reservations/tests/test_utilization_report_routes.py` (`test_a_slow_fleet_walk_is_a_null_fleet_and_a_503_fleet_csv`); `services/reservations/tests/test_kept_device_names.py` (`test_only_the_sections_with_device_rows_read_inventory`)
- **OPS-REPORT-15.** Free-text CSV cells (owner names, device names, group names, and
  the browser's template names) are neutralized against spreadsheet formulas; numbers and enumerations
  are not. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`report_to_csv`); `frontend/src/pages/ReportingPage.tsx` (`csvSafeCell`) \
  Pinned by: `services/reservations/tests/test_reporting_service.py` (`test_report_to_csv_user_section_neutralizes_formula_trigger_in_owner_name`); `services/reservations/tests/test_fleet_report.py` (`test_report_to_csv_fleet_section_neutralizes_formula_trigger_in_device_name`); `services/reservations/tests/test_activity_surfaces.py` (`test_the_csv_section_lists_users_then_groups_then_devices_with_neutralized_names`); `frontend/src/test/pages/ReportingPage.test.tsx` (`neutralizes a by-template CSV row whose template name opens as a formula (issue #910)`); `services/reservations/tests/test_kept_device_names.py` (`test_the_new_name_columns_are_last_and_neutralized`)
- **OPS-REPORT-16.** The page shows headline numbers, the per-user, per-device, and
  per-template tables (the last built in the browser, OPS-REPORT-26), the fleet section with
  an idle-only toggle, a notice when the fleet is null, and an error strip when the
  report fails; presets request a fresh 7 or 30 day window and an end before the start is
  refused. The "Activity through HERD" section (issue #1946) shows the user, group, and
  device tables in the order the server sent them, each with the name and the four
  figures (`Active device-hours`, `Reserved device-hours`, `Declared long-running`,
  `Of which cancelled`) under plain headings that are not sort controls, a device named as
  OPS-REPORT-25 says, then `Measured since <local date>. HERD sees
  only actions taken through HERD; sessions opened directly on a device are not seen.`
  and `Of which cancelled is the part of Reserved that belongs to cancelled
  reservations, counted up to the booked end or the recorded cancel, whichever came
  first; those hours may have been held without ever being activated.`, and a CSV button for the `activity` section; a report
  without `activity` (an older backend) shows no section. \
  Enforced in: `frontend/src/pages/ReportingPage.tsx` (`ReportingPage`, `ActivityReportCard`); `frontend/src/lib/activity.ts` (`measuredSinceText`, `REPORT_CANCELLED_SENTENCE`) \
  Pinned by: `frontend/src/test/pages/ReportingPage.test.tsx` (`populates the headline stats and the per-user and per-device tables`, `rolls up by-device hours into a by-template table`, `filters the fleet table to idle devices with the toggle`, `shows an unavailable notice when the fleet section is null`, `shows an error strip when the report request fails`, `switches to the 7-day and 30-day presets, requesting a fresh window each time`, `warns when a custom range has an end before its start`); `frontend/src/test/pages/ReportingPageActivity.test.tsx` (`shows the user, group, and device tables in the server's order, with every figure`, `says since when, what HERD cannot see, and what the Of which cancelled column holds, byte for byte`, `names the figure columns with plain headings, none of them a sort control`, `downloads the activity CSV section`, `shows an empty line for a list with no rows`, `hides the section cleanly when the field is %s (an older backend)`, `never calls a reservation idle, inactive, unused, or wasted`); `tests/e2e/test_reporting_page.py` (`test_reporting_page_shows_headline_cards`, `test_reporting_range_preset_buttons`); `tests/e2e/test_reservation_activity_playwright.py` (`test_the_list_the_reservation_and_the_report_show_an_execute`)
- **OPS-REPORT-17.** The purpose section draws confirmed and suggested bars distinctly,
  shows transit columns, hides itself for a backend without `by_purpose`, and offers a
  CSV per section. \
  Enforced in: `frontend/src/pages/ReportingPage.tsx` (`ReportingPage`) \
  Pinned by: `frontend/src/test/pages/ReportingPagePurpose.test.tsx` (`renders suggested rows as additional, distinctly labeled bars with a legend`, `shows the Transit column, the mixed-row percentage, and the transit-only tag`, `hides the whole section cleanly when by_purpose is absent (older backend)`, `clicking each purpose CSV button downloads with that section's own name`)

- **OPS-REPORT-18.** The report's `activity` section (issue #1946) is `since` (the
  activity ledger's start, `reservations.md` RES-ACTIVITY-7), `scope` (RES-ACTIVITY-8's
  fixed text), and `by_user`, `by_group`, and `by_device`, each row an `id`, a `name`,
  `active_device_hours`, `reserved_device_hours`, `declared_long_running_device_hours`
  (the R of the row's reservations with a declared long-running test, RES-LONGRUN-1),
  and `cancelled_device_hours`, shown as `Of which cancelled` because it is a part of
  R and never to be added to it: the R of the row's `CANCELLED` reservations, each
  counted up to the earlier of its booked end and its recorded cancel (`ended_at`; a
  legacy row with no `ended_at`, or a cancel after `end_time`, counts to `end_time`),
  and, since nothing records whether such a reservation was ever `ACTIVE`, possibly
  held without ever being activated, which is how the owner's decision on issue #1974
  has the page label them (OPS-REPORT-16). It counts the
  reservations whose status counts activity (RES-ACTIVITY-1): `ACTIVE`, `COMPLETED`, and
  `CANCELLED` without `status` (open question 1 of issue #1946, the default taken), and
  the statuses of a given `status` list that count activity otherwise. Without the
  ledger start row `since` is null and every list is empty. The admin-only rule
  (OPS-REPORT-1) is unchanged. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`_counted_statuses`, `_ActivitySums`, `_add_activity`); `services/reservations/app/routers/reservations.py` (`get_utilization_report`, `get_utilization_report_csv`); `services/reservations/app/schemas/reservation.py` (`ActivityReportSection`, `ActivityReportRow`) \
  Pinned by: `services/reservations/tests/test_activity_surfaces.py` (`test_the_declared_and_cancelled_columns_count_only_their_own_reservations`, `test_the_section_counts_the_given_statuses_that_count_activity`, `test_without_a_ledger_start_the_section_is_empty_and_says_so`, `test_the_json_report_answers_the_section_with_names_and_groups`, `test_both_report_routes_pass_the_status_filter_to_the_section`, `test_a_non_admin_still_gets_403_on_both_report_routes`)
- **OPS-REPORT-19.** An hour counts in the section when the instant it starts lies in
  `[start, end)`: of each counted reservation, the UTC hours of its measured window `H`
  at the request's clock (RES-ACTIVITY-7) that start in the window, so a bucket that
  starts one microsecond before `start` is out, one that starts at `start` is in, and
  one that starts at `end` is out; the same hours bound A and R, R being the device set
  times those hours and A the ledger rows of the device set in them. The ledger is read
  in ONE grouped statement over the window's hours (through the `hour_start` index for
  a window in the middle of the history), joined to `reservations` on its primary key
  for each row's status and real window (a row counts
  only when its hour ends after `start_time` and starts before the real end, so A never
  exceeds R), with the join also bounded by the window on the reservations side
  (`end_time` after the first counted hour, `start_time` before the first hour
  boundary at or after the last). Those two bounds change no figure; they let a window
  at either end of a long history reach `reservations` through a time index: one that
  ends near the request's clock through its `end_time` index, and one that starts at
  the oldest reservations through its `start_time` index (the planner's choice on
  100,000 reservations with fresh statistics and its settings untouched; without the
  bound it reaches `reservations` through its primary key once per ledger row of the
  window). For such a window the ledger side is the planner's choice of either ledger
  index: the `hour_start` index under a hash join, or the ledger's primary key in a
  nested loop from the time index's rows. One in the middle of a long history, or one
  holding the whole ledger, may read the table whole, as the report's own reservation
  query does. \
  Enforced in: `services/reservations/app/services/activity_service.py` (`window_in_report`, `ceil_hour`, `report_ledger`, `_ledger_counts_query`, `_hour_ends_after`); `services/reservations/app/services/reporting_service.py` (`_load_reservations`, `_ActivitySums`) \
  Pinned by: `services/reservations/tests/test_activity_surfaces.py` (`test_ceil_hour_is_the_next_boundary_or_itself`, `test_an_hour_counts_when_it_starts_in_the_report_window`, `test_no_hour_of_the_window_in_the_report_is_none`, `test_bucket_membership_at_the_report_windows_edges`, `test_a_reservation_starting_after_the_end_inside_its_hour_counts_that_hour`, `test_the_report_figures_equal_a_brute_force_count_of_the_definition`, `test_a_ledger_row_past_the_real_end_counts_on_neither_surface`, `test_a_ledger_row_before_the_start_counts_on_no_surface`, `test_the_report_counts_no_ledger_row_at_or_after_the_hour_past_now`, `test_the_report_reads_the_ledger_in_one_statement`); `services/reservations/tests/test_activity_ledger_live_pg.py` (`test_the_report_reads_a_windows_ledger_once_by_the_hour_index`, `test_a_report_window_at_either_end_of_a_long_history_reaches_reservations_by_a_time_index`)
- **OPS-REPORT-20.** Every figure of a row is a sum over the row's reservations, never an
  average of ratios: a user's over the user's reservations, a device's over the
  reservations that hold it (each adding its own hours of that device), and a group's
  over its users, each user rolled into every group the user is in and a user in none
  into `Ungrouped` (null `id`), exactly as OPS-REPORT-5 rolls the hours, from the same
  one group lookup over the users of both sections, failing soft the same way. A
  reservation with no reserved device-hour in the window adds no row. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`_add_activity`, `rollup_activity_by_group`); `services/reservations/app/routers/reservations.py` (`_roll_up_groups`) \
  Pinned by: `services/reservations/tests/test_activity_surfaces.py` (`test_a_users_figure_is_the_sum_of_a_over_the_sum_of_r`, `test_a_user_in_two_groups_counts_in_both_and_a_user_in_none_is_ungrouped`, `test_when_auth_cannot_answer_every_user_is_ungrouped`, `test_the_report_figures_equal_a_brute_force_count_of_the_definition`, `test_the_json_report_answers_the_section_with_names_and_groups`); `tests/integration/test_reservation_activity.py` (`test_the_list_item_and_the_report_rows_carry_an_execute`)
- **OPS-REPORT-21.** Each list is in display-name order, code point order of `name` then
  of the id (the `Ungrouped` row's null id sorts as empty), never by a figure; no field
  ranks, compares, or judges a row. A reservation keeps its owner's name as it was at
  booking (`owner_name`), so the names a user is stored under can differ. A user shows under
  one name in every section and every CSV of a report: the one on the reservation booked
  last (`created_at`, then the higher id) that has one, of those the report read, whichever
  section counts it; empty when none has one (issue #2475). A group's name is auth's, and a device's is OPS-REPORT-25's: inventory's, read from the device
  list the JSON route already fetches for the fleet section, else the kept one. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`_activity_rows`, `device_names_from_fleet`, `_booked_user_names`, `_load_reservations`) \
  Pinned by: `services/reservations/tests/test_activity_surfaces.py` (`test_rows_come_out_in_name_order_whatever_the_figures`, `test_no_row_field_names_a_ranking_or_a_judgement`, `test_the_json_report_answers_the_section_with_names_and_groups`); `services/reservations/tests/test_report_row_order.py` (`test_a_user_shows_under_one_name_in_every_section`, `test_a_reservation_outside_the_window_or_uncounted_gives_no_name`); `services/reservations/tests/test_reporting_edges.py` (`test_a_user_whose_reservation_has_no_owner_name_has_an_empty_one`)
- **OPS-REPORT-22.** The CSV `activity` section has the columns `scope` (`user`,
  `group`, `device`), `id` (empty for `Ungrouped`), `name` (neutralized, OPS-REPORT-15),
  `active_device_hours`, `reserved_device_hours`, `declared_long_running_device_hours`,
  and `of_which_cancelled_device_hours` (the JSON `cancelled_device_hours`), the figures
  with four decimals; the user rows, then the
  group rows, then the device rows, each in the section's order; a report without the
  section writes the header alone. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`report_to_csv`); `services/reservations/app/routers/reservations.py` (`get_utilization_report_csv`) \
  Pinned by: `services/reservations/tests/test_activity_surfaces.py` (`test_the_csv_section_lists_users_then_groups_then_devices_with_neutralized_names`, `test_a_report_without_the_section_writes_the_header_alone`, `test_the_csv_route_serves_the_activity_section`); `tests/integration/test_reservation_activity.py` (`test_the_list_item_and_the_report_rows_carry_an_execute`)
- **OPS-REPORT-23.** A server CSV download that fails saves no file and shows an error
  toast (issue #2065): the server's `detail` through `errorDetail` when the error answer is a
  JSON object that carries one, else `Could not download the CSV.`, the same sentence for
  an answer that is not JSON and for a request that got no answer. The download reads a
  success as text whatever it holds and parses an error status's body as JSON only when it
  is a JSON object. \
  Enforced in: `frontend/src/pages/ReportingPage.tsx` (`ReportingPage`, `CSV_DOWNLOAD_FAILED_TEXT`); `frontend/src/api/reporting.ts` (`downloadUtilizationCsv`, `csvResponseBody`) \
  Pinned by: `frontend/src/test/pages/ReportingPage.test.tsx` (`toasts the server's string detail of a 503`, `toasts a 422 list as field and message`, `toasts the fixed sentence when the error answer is not JSON`, `toasts the fixed sentence when no answer arrives`, `keeps a successful CSV answer as text, even one that reads as JSON, and parses only an error answer (issue #2065)`)
- **OPS-REPORT-24.** The daily trend chart draws three gridlines, at 0, a step, and two
  steps, and labels each with its exact value: the step is the smallest of 1, 2, 2.5, or
  5 times a power of ten that is at least half the largest day's hours, so the top line is
  at or above every bar and no two labels read alike (a largest day of 1 hour reads 0, 0.5,
  1); a window whose largest day is 0 hours draws the axis for 1 hour. \
  Enforced in: `frontend/src/lib/trendAxis.ts` (`trendAxis`, `trendAxisLabel`); `frontend/src/pages/ReportingPage.tsx` (`DailyTrendChart`) \
  Pinned by: `frontend/src/test/lib/trendAxis.test.ts` (`labels a largest bar of %s as %j`, `puts each line at its own exact value, the midline at half the top, every bar under the top, and no two labels alike`, `writes a label with no trailing zeros or floating point noise`); `frontend/src/test/pages/ReportingPage.test.tsx` (`labels the daily trend's gridlines with distinct exact values when the largest day is 1 hour`)
- **OPS-REPORT-25.** Every device row carries the device's name: `device_name` in
  `by_device` and `by_device_purpose`, `name` in the activity section's `by_device`. It is
  the name inventory's device list gives now, when the report read that list, whose names
  an admin may read; else the one the report's reservations kept (`reservations.md`,
  RES-CREATE-24), the latest joined when they kept several; else empty. So a deleted
  device, an instance device of an ended reservation above all, is named, a renamed one has
  its new name, and a report whose inventory read failed still names what was booked. A row
  is empty for a deleted device no counted reservation kept a name for, which includes one
  that was only transit (OPS-REPORT-7), and for a transit device when inventory did not
  answer. A `by_user_purpose` row carries `owner_name`, as `by_user` does. The page shows
  the name of its own batch read of the report's devices, else the row's; where neither has
  one it says `Loading name` while that read is out and `Unknown device` after it, with the
  id in the tooltip, and never any part of the id as text. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`build_utilization_report`, `_kept_device_names`, `_DeviceHours`, `_DevicePurposeHours`, `_UserPurposeHours`); `services/reservations/app/schemas/reservation.py` (`DeviceBucket`, `DevicePurposeBucket`, `UserPurposeBucket`); `frontend/src/pages/ReportingPage.tsx` (`ReportingPage`, `ActivityReportCard`) \
  Pinned by: `services/reservations/tests/test_kept_device_names.py` (`test_the_report_names_a_device_by_its_current_name_else_the_kept_one`, `test_a_blank_current_name_does_not_hide_the_kept_one`); `frontend/src/test/pages/ReportingPageActivity.test.tsx` (`names them in the by-device, purpose, and activity tables`, `keeps the server's names when the page's own read of inventory fails`); `tests/integration/test_dynamic_resources.py` (`test_an_ended_reservation_names_its_torn_down_instance_device`); `tests/e2e/test_deleted_device_names_playwright.py` (`test_a_deleted_devices_name_stays_on_the_dialog_the_calendar_and_the_report`)
- **OPS-REPORT-26.** The By Template card, and the CSV its button saves, add up the
  report's `by_device` rows by the template inventory gives each device now, in the page's
  batch read of the report's devices. The rows exist only once that read was answered: a
  window with no `by_device` row says `No data in this window` whatever became of the read;
  with one, the card shows its loading bars while the read, or a Retry of a read that
  gave no answer, is out, and
  `Could not load the report's devices.` and the reason with Retry, in place of the table,
  when it failed with no earlier answer, when one request of a read of more than 500
  devices failed, or when the answer is not a list of devices each with an id, a
  name, and a template name or null. The CSV button is disabled in each of these states. When a
  later read of the same devices fails after a usable answer, the table and its CSV stay,
  under `Could not refresh the report's devices.` with the reason and Retry; a report that
  has gained or lost a device asks anew, and the states above are that read's. The answer holds
  every device asked for that still exists, since only an admin reaches the page, so a
  device it leaves out was deleted: its hours are under `Deleted devices`, whatever its
  template was, since a reservation keeps a device's name and not its template.
  A device answered with a null template name is under `No template`, and one whose
  template's name is empty or only white space under `Unnamed template`; By Device says
  the same two under the device's name. A template that has one of these words for its
  name keeps a row of its own, which in the CSV reads alike. A row reads `Unknown` only
  for a template of that name (issue #2229). \
  Enforced in: `frontend/src/pages/ReportingPage.tsx` (`ReportingPage`, `isDeviceList`); `frontend/src/lib/nameLabels.ts` (`deviceTemplateLabel`); `frontend/src/api/inventory.ts` (`fetchDevicesByIds`); `frontend/src/lib/loadState.ts` (`loadState`); `frontend/src/components/ui/LoadError.tsx` (`LoadError`, `LoadErrorNotice`) \
  Pinned by: `frontend/src/test/pages/ReportingPage.test.tsx` (`rolls up by-device hours into a by-template table`, `attributes device 501's hours to its real template, not Unknown (issue #703)`, `shows no row and hands out no CSV while the devices read is out`, `shows the load error in place of the table, and hands out no CSV, when the devices read failed`, `reads again on Retry and shows the templates once the read succeeds`, `shows the load error when one request of a large report's read fails`, `shows the load error when the answer has %s`, `keeps the table and its CSV under a refresh notice when a later read fails`, `tells a deleted device, one with no template, and a blank template name apart, on the page and in the CSV`, `puts every hour under Deleted devices when the read is answered with no device`, `says No data, not an error, when no device has hours, even if the activity rows' read fails`); `frontend/src/test/lib/nameLabels.test.ts` (`the template of a device in an answer that holds every device`); `frontend/src/test/pages/failedReadsUnderTheAppClient.test.tsx` (`waits through one failed request, and shows the answer of the next`, `says the read failed once the second request failed too, and recovers on Retry`); `tests/e2e/test_report_template_read_error_playwright.py` (`test_a_failed_devices_read_shows_an_error_and_retry_shows_the_templates`)
- **OPS-REPORT-27.** The user, device, group and topology type rows list the largest
  reported hours first. The four purpose sections do the same by device-hours. Ties
  follow the bucket keys in ascending order (issue #2476). Users, devices and groups
  use their IDs, with the null ID of `Ungrouped` first. Topology types and purpose
  categories use their text in code point order. A user or device split by purpose
  uses the ID first and the category second. CSV sections keep the report order. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`_UserHours`, `_DeviceHours`, `rollup_by_group`, `_TopologyTypeHours`, `_PurposeHours`, `_UserPurposeHours`, `_DevicePurposeHours`, `report_to_csv`) \
  Pinned by: `services/reservations/tests/test_reporting_edges.py` (`test_every_section_lists_its_largest_hours_first`, `test_group_hours_sort_before_group_id`, `test_equal_hours_sort_by_id_then_purpose`, `test_equal_hours_sort_topology_types_and_suggestions_by_category`, `test_equal_group_hours_sort_by_id_with_ungrouped_first`, `test_csv_sections_keep_report_order`)
- **OPS-REPORT-28.** The same reservations and the same window give the same report, whatever
  order the database returns the rows in (issue #2539). The query orders them by `created_at`
  and then by id, and every total of hours or device-hours is added up as time, in whole
  microseconds, and turned into hours once, when it is rounded to four decimals, so no
  total depends on the order it was added in. A group's hours are the sum of its users'
  rounded hours, added in the order of the user rows, which OPS-REPORT-27 fixes. The report
  reads its reservations once: a write that lands after that read changes no hour section, no
  name, and no reserved figure of the activity section. The activity ledger is read after the
  reservations, so the active hours are those of that later moment: fewer for a reservation
  that ended meanwhile, more for one with new activity. \
  Enforced in: `services/reservations/app/services/reporting_service.py` (`_hours`, `_load_reservations`, `_Tally`, `_WindowUse`, `_split_per_day`, `_build_fleet_section`, `build_utilization_report`) \
  Pinned by: `services/reservations/tests/test_report_row_order.py` (`test_a_total_on_a_half_is_one_value_in_every_section_and_order`, `test_any_order_gives_the_same_report_and_each_figure_is_the_exact_one`, `test_the_reservations_come_in_the_order_they_were_booked_then_by_id`, `test_a_device_reserved_by_one_and_crossed_by_another_is_rounded_once`); `services/reservations/tests/test_report_row_order_live_pg.py` (`test_an_update_that_changes_no_value_changes_no_figure_and_no_name`, `test_a_write_between_the_reads_gives_the_report_of_the_first_read`)

**Out of scope.** Setting or classifying a purpose (`reservations.md`, `ai-features.md`).

### 8.15 In-app help link and author credit

**What it does.** The `?` icon in the header opens the published user manual in a new
tab. A one-line author credit, `Designed and built by Lane Nelms`, sits under the
sign-in, Register, config sign-in, and config change-password cards and in the About
page's Frontend card; the name links to the author's LinkedIn profile in a new tab.

**Surfaces.** `frontend/src/lib/links.ts`, `frontend/src/components/layout/HeaderHelpLink.tsx`,
`frontend/src/components/layout/AppLayout.tsx` (AppLayout renders the link),
`frontend/src/components/layout/AuthorCredit.tsx` (rendered by `LoginPage.tsx`,
`RegisterPage.tsx`, `ConfigPage.tsx`, and `admin/AboutPage.tsx` under
`frontend/src/pages/`).

**Rules.**

- **OPS-HELP-1.** The header links to `MANUAL_URL`, the published manual address, defined
  once. \
  Enforced in: `frontend/src/lib/links.ts` (`MANUAL_URL`); `frontend/src/components/layout/HeaderHelpLink.tsx` (`MANUAL_URL`) \
  Pinned by: `frontend/src/test/components/AppLayout.test.tsx` (`renders a Settings link and a help link to the published manual`); `frontend/src/test/components/HeaderHelpLink.test.tsx` (`is a link named Help that points at the published manual`)
- **OPS-CREDIT-1.** The author credit's wording and profile address are defined once,
  in `links.ts`, and every surface renders them through `AuthorCredit`. The link opens
  in a new tab with `rel="noopener noreferrer"`, names itself `Lane Nelms on LinkedIn
  (opens in a new tab)`, and follows every sign-in control in tab order: it sits in a
  footer after the card, never before the first field. On About it closes the Frontend
  card, after the Version, Build, and Build date list. \
  Enforced in: `frontend/src/lib/links.ts` (`AUTHOR_CREDIT_PREFIX`, `AUTHOR_NAME`, `AUTHOR_LINKEDIN_URL`); `frontend/src/components/layout/AuthorCredit.tsx` (`AuthorCredit`); `frontend/src/pages/LoginPage.tsx` (`AuthorCredit`); `frontend/src/pages/RegisterPage.tsx` (`AuthorCredit`); `frontend/src/pages/ConfigPage.tsx` (`AuthorCredit`); `frontend/src/pages/admin/AboutPage.tsx` (`AuthorCredit`) \
  Pinned by: `frontend/src/test/pages/LoginPage.test.tsx` (`renders under the card in local mode and follows every form control in tab order`, `renders while the sign-in options are pending, after the configuration link`, `renders with single sign-on only, after the Sign in with button`, `renders with the Administrator sign-in toggle, after the opened form's submit`, `renders with the LDAP answer, whose form is the local one`); `frontend/src/test/pages/RegisterPage.test.tsx` (`renders under the card and follows every form control in tab order`); `frontend/src/test/pages/ConfigPage.test.tsx` (`renders under the config sign-in card, after its controls in tab order`, `renders under the change-password card`); `frontend/src/test/pages/AboutPage.test.tsx` (`shows the author credit inside the Frontend card, after its Version, Build, and Build date`); `tests/e2e/test_login.py` (`test_login_page_has_author_credit`); `tests/e2e/test_register_and_roles.py` (`test_register_page_has_author_credit`); `tests/e2e/test_config.py` (`test_config_login_card_has_author_credit`)

**Out of scope.** The manual's content (`docs/manual/`).

### 8.16 Compose and image guards

**What it does.** Static tests keep the deployment files honest: every setting can be set
from `.env`, nothing but the gateway listens beyond the host, every published host port
is a setting so a second stack can run beside the first, the gateway serves a
certificate the checkout generated, the gateway reads Docker only through a GET-only
socket proxy and sends the browser security headers the owner decided on, and the
images run the locked dependency set. The
frontend build fails when its bundle breaks its budget, and the frontend's nginx never
lets a browser reuse a cached `index.html` without asking. One more static test keeps
every service's reads of another service's answers on one reader (OPS-GUARD-21), and one
keeps product functions from growing past a size limit (OPS-GUARD-22).

**Surfaces.** `docker-compose.yml`, `docker-compose.override.yml`,
`docker-compose.ai-mock.yml`, `.github/dependabot.yml`, `docker-compose.stack.yml` with `scripts/extra_stack.sh` and the Makefile's `stack-up`
and `stack-down`, `scripts/check_gateway_ports_free.sh`, the service Dockerfiles, `frontend/nginx.conf`, the Makefile's `certs` target with `scripts/make_certs.sh` and
`infra/traefik/dynamic.yml` (which also holds the security header middlewares), and the unit tests under `tests/unit/` named below; the CI
backend shards (`.github/workflows/ci.yml`); `frontend/vite.config.ts` and
`frontend/tooling/bundleBudget.ts`, which every `npm run build` runs (the CI frontend
job, the gates' "Building frontend" step, and the frontend image build).

**Rules.**

- **OPS-GUARD-1.** Every `Settings` field of every service is passed by the base compose
  file or is listed as an exemption with a reason. Passed means the whole value under
  the field's key is exactly `${VAR}` or `${VAR:-default}`, the default (when there is
  one) equal to the code's except for `CORS_ORIGINS`, whose compose default differs by
  decision, where `VAR` is the field's own name or, for `SECRET_KEY`,
  `ALGORITHM`, and auth's two token lifetimes, the renamed variable the guard records;
  `DATABASE_URL` is the one field built from several variables and must interpolate
  all three `POSTGRES_*` variables. Another variable, an escaped `$${VAR}`, text
  around the substitution, or any other substitution form (`${VAR-x}`, `${VAR:?x}`,
  `${VAR:+x}`, a bare `$VAR`) is not passed. A stale exemption or renamed-variable
  entry fails, and no field declares an alias. \
  Enforced in: `docker-compose.yml` (`environment`) \
  Pinned by: `tests/unit/test_compose_settings_wiring.py` (`test_service_names_matches_discovered_services`, `test_no_settings_field_declares_an_alias`, `test_every_settings_field_is_wired_or_exempt`, `test_no_stale_exemptions`, `test_no_stale_default_mismatch_exemptions`, `test_wired_compose_defaults_match_settings_defaults`, `test_every_active_ai_env_example_key_is_wired_to_ai_orchestrator`, `test_no_stale_renamed_wiring`)
- **OPS-GUARD-2.** The base compose file publishes Traefik's 80 and 443 to every
  interface and every other port, the Traefik dashboard included, on loopback only; the
  dev override adds no second dashboard binding and publishes its own ports on loopback
  unless listed with a reason. \
  Enforced in: `docker-compose.yml` (`127.0.0.1`); `docker-compose.override.yml` (`127.0.0.1`) \
  Pinned by: `tests/unit/test_compose_ports.py` (`test_base_compose_publishes_every_port_loopback_only_except_traefik_http_https`, `test_base_compose_publishes_traefik_dashboard_on_loopback_only`, `test_dev_override_adds_no_second_dashboard_binding`, `test_dev_override_publishes_every_port_loopback_only`)
- **OPS-GUARD-3.** NATS has no authentication; its client and monitoring ports are bound
  to loopback, and operators reach it from a container on the stack network or over an
  SSH forward. By decision; issue #708 and [OPERATIONS.md](../OPERATIONS.md) (Remote
  access to NATS and Postgres). \
  Enforced in: `docker-compose.yml` (`4222`) \
  Pinned by: `tests/unit/test_compose_ports.py` (`test_base_compose_publishes_every_port_loopback_only_except_traefik_http_https`)
- **OPS-GUARD-4.** The CI `backend-guards` job builds the ai-orchestrator image and fails when the
  packages installed in it differ from the locked export's pins for the image's
  environment: each pin's marker is evaluated against the marker environment `pip
  inspect` reports inside the image, and the image must hold, for every package with a
  pin whose marker is true there (or with no marker), exactly that pin's version, and no
  package without one beyond the allowed editable packages and pip. A marker that does
  not parse or evaluate, two pins at different versions both true for the image, and an
  environment missing a PEP 508 variable each fail the check. \
  Enforced in: `scripts/check_image_matches_lock.py` (`main`, `load_image_environment`) \
  Pinned by: `tests/unit/test_check_image_matches_lock.py` (`test_main_matching_sets_pass`, `test_main_version_mismatch_fails_with_exact_message`, `test_main_missing_from_image_fails_with_exact_message`, `test_main_unexpected_in_image_fails_with_exact_message`, `test_main_two_forks_pass_when_image_holds_its_own_fork`, `test_main_two_forks_fail_when_image_holds_another_version`, `test_main_three_forks_pass_only_on_the_image_fork`, `test_main_marker_true_for_image_package_absent_fails`, `test_main_marker_false_for_image_package_present_fails`, `test_main_evaluates_markers_against_the_image_not_the_host`, `test_main_overlapping_markers_at_two_versions_fail_as_ambiguous`, `test_main_unmarked_pin_beside_a_true_marked_pin_is_ambiguous`, `test_main_one_version_under_two_true_markers_is_one_pin`, `test_main_reads_every_marker_variable_from_the_image`, `test_main_environment_missing_or_non_string_variable_fails`, `test_main_invalid_marker_fails_closed_with_a_message`, `test_main_unreadable_image_environment_fails_before_comparing`, `test_main_real_forked_export_passes_on_a_312_linux_image`)
- **OPS-GUARD-5.** The gateway serves a certificate the checkout generated, never
  Traefik's built-in one, to clients with and without SNI (issue #1239). No certificate
  or key is tracked; `make certs` writes `server.key` and a self-signed
  `server-chain.crt` valid for 3650 days, with the subject alternative names
  `DNS:localhost`, `IP:127.0.0.1`, the `HERD_GATEWAY_BIND` address unless it is unset or
  `0.0.0.0`, and each `CERT_SANS` entry (an entry that is not `DNS:<name>` or
  `IP:<address>` is refused and nothing is written), only when the key is absent; with
  both files present it runs no openssl and changes nothing, with the key present and
  the certificate missing it issues a certificate for that key, and only `CERT_FORCE`
  regenerates the key. `make dev`, `make prod` (so `make up`), and the gate's stack
  start depend on it after their ports guard, and `infra/traefik/dynamic.yml` names the
  same two files under `tls.certificates` and as the default store's
  `defaultCertificate`. Every GitHub workflow job that starts the stack with a bare
  `docker compose up` or with `make _ci-stack-up` (ci.yml's integration job and
  nightly.yml's full-stack job use the latter, OPS-GUARD-19) runs a `make certs` step
  before it. \
  Enforced in: `Makefile` (`certs`, `_master-stack-up`); `scripts/make_certs.sh` (`CERT_SANS`, `CERT_FORCE`, `HERD_CERT_BIND`); `infra/traefik/dynamic.yml` (`defaultCertificate`); `.github/workflows/ci.yml` (`make certs`); `.github/workflows/nightly.yml` (`make certs`) \
  Pinned by: `tests/unit/test_make_certs_wiring.py` (`test_stack_start_targets_depend_on_certs_after_their_ports_guard`, `test_start_targets_reach_make_certs_through_real_make`, `test_present_key_and_certificate_run_no_openssl_and_change_nothing`, `test_missing_certificate_is_issued_for_the_existing_key`, `test_fresh_checkout_gets_a_ten_year_certificate_naming_the_bind_address`, `test_every_interface_bind_names_only_localhost`, `test_cert_sans_entries_are_added_once_each`, `test_malformed_cert_sans_entry_is_refused_and_writes_nothing`, `test_cert_force_regenerates_both_and_says_so`, `test_dynamic_config_serves_the_pair_to_sni_and_no_sni_clients`, `test_no_certificate_or_key_is_tracked`, `test_every_workflow_stack_start_follows_a_make_certs_step`, `test_no_other_workflow_starts_the_stack`)

- **OPS-GUARD-11.** `make init` creates or completes the checkout's `.env` (issue #1310)
  and runs only when typed: no rule lists `init` as a prerequisite and no recipe or
  workflow runs it or its script. Run with no `.env`, it writes `.env.example`'s bytes as
  a new file of mode 0600, never over a file or link that appears meanwhile. It judges a
  value the way Docker Compose reads the line (`KEY=value` or `KEY: value`, an
  `export ` prefix, a leading byte order mark ignored, an unquoted value from its first
  character after the separator's white space to the first ` #`, a quoted value to its
  closing quote, the last line of a key counting): a value is unset when compose reads it
  as empty or as a placeholder (trimmed, starting with `<` and ending with `>`). It fills
  POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB, AUTH_SECRET_KEY, and INTERNAL_API_TOKEN
  when unset or missing, SECRETS_KEK when it is a placeholder or the run created the
  file, and the superadmin seed only in place of a placeholder; a value that is only a
  reference to another variable, or a key with no separator, is left alone with a note
  naming the key. Every other byte stays, a complete file is not written, and an
  existing file keeps all its permission bits. Generated values come from the `secrets`
  module in `[A-Za-z0-9_-]` (the KEK adds its `=` pad). Standard output names each key it
  set and prints no generated secret except a superadmin password it generated, once;
  errors name paths and reasons, never file data. It notes an unset KEK or an incomplete
  superadmin seed it left alone, warns when git does not ignore the file it wrote, and
  removes its temporary file on an error or a SIGINT, SIGTERM, SIGHUP, or SIGQUIT (which
  ends it with status 131 and no core dump). Where the file system has no hard links it
  creates the new `.env` with O_EXCL, and the same error or signal removes that file
  too, so none of them leaves an empty or partly written `.env`. The files the run would
  remove are kept in one set: it holds those four signals from just before it creates
  a file until the file is in the set, and takes the file out once it is no longer the
  run's to remove (the temporary file once it has replaced the `.env` or been unlinked,
  the O_EXCL `.env` once it is written, synced, and closed), so a whole `.env` stays.
  One handler serves the four: it first switches each of them it serves to a handler
  that does nothing, then removes every file in the set and ends the run with 128 plus
  its signal's number, so a second signal cannot interrupt the removal; one that lands
  while the handlers are being switched, before its own is, runs the handler in its
  place, and the run ends with that signal's status. When several are pending at once,
  the lowest-numbered is acted on (SIGHUP 129, SIGINT 130, SIGQUIT 131, SIGTERM 143);
  the status of a stopped run is never 1, it prints `make init: interrupted` once, and
  no traceback is printed. A signal during the removal an error started removes the
  rest and ends the run with its status. Once the run has ended, `main` switches the
  four to the handler that does nothing, and from then on a stop signal does nothing;
  one that lands before that switch, after the run's files are settled, ends the run
  with its status and `make init: interrupted` after the run's output, removing
  nothing, so a `.env` the run completed stays whole. A file the system refuses to
  remove (its directory made read-only, say) does not stop the removal of the others;
  once the run is over, before it puts back the handlers it found, the script names
  each such file on standard error (`make init: could not remove <path>: <reason>;
  delete it, it holds credentials`), with no traceback and the status unchanged: 128
  plus the signal's number on a signal, 1 on an error (an existing `.env` is unchanged
  then, and every other file the run created is removed), and 0 when the run ended
  normally with the whole `.env` written, where the line is the only sign. One of those
  four signals that it was started with ignored (the SIGINT and SIGQUIT of a command a
  shell without job control runs with `&`, a `nohup` run's SIGHUP) stays ignored: it
  stops nothing, and the run ends as it would have without it; one it was started with
  blocked stays blocked, and it ends with the signal mask it started with. Where Python
  has signal masks (every Unix), exactly these can still leave either file behind:
  SIGKILL, a crash of the machine or of the interpreter, a signal the script neither
  handles nor ignores whose default action ends the process, and a file the system
  refuses to remove, which the script names on standard error. \
  Enforced in: `scripts/init_env.py` (`ENTRIES`, `NOT_FILLED`, `find_slots`, `plan`, `run`, `_create`, `_create_exclusive`, `_write_temp`, `_replace`, `_hold_signals`, `_remove_owned`, `_stop`, `_disarm`, `_git_would_stage`, `main`); `Makefile` (`init`) \
  Pinned by: `tests/unit/test_make_init.py` (`test_make_init_fills_exactly_the_shapes_compose_reads_as_unset`, `test_compose_reads_every_shape_as_the_table_says`, `test_a_second_run_changes_nothing_and_prints_no_value`, `test_a_created_file_differs_from_the_template_only_in_the_values_it_filled`, `test_an_absent_file_is_created_from_the_template_with_mode_0600_under_any_umask`, `test_an_existing_file_keeps_its_mode`, `test_the_first_run_names_each_key_and_prints_only_the_superadmin_password_once`, `test_a_blank_kek_in_an_existing_file_is_left_alone_with_a_note`, `test_a_blank_superadmin_seed_in_an_existing_file_is_left_alone`, `test_a_file_that_appears_while_it_runs_is_never_replaced`, `test_without_hard_links_a_file_or_link_that_appears_is_never_written`, `test_a_failed_write_leaves_no_temporary_file`, `test_a_signal_during_the_write_leaves_no_temporary_file`, `test_a_signal_ignored_when_it_starts_stays_ignored_and_the_run_completes`, `test_without_hard_links_a_signal_leaves_no_empty_or_partial_file`, `test_a_signal_as_the_temporary_file_is_removed_leaves_the_whole_env_only`, `test_a_signal_blocked_when_it_starts_stays_blocked_and_the_run_completes`, `test_signals_pending_together_are_acted_on_once_with_the_lowest_numbered_status`, `test_a_signal_while_the_handlers_are_installed_stops_the_run_before_any_file`, `test_a_signal_after_the_run_has_ended_does_nothing`, `test_a_signal_during_the_removal_an_error_started_removes_every_file`, `test_a_signal_after_the_run_but_before_the_final_switch_ends_it_and_keeps_the_env`, `test_a_second_signal_while_the_handlers_are_switched_ends_the_run_with_its_status`, `test_a_file_the_system_refuses_to_remove_on_a_signal_is_named_and_stays`, `test_a_file_the_system_refuses_to_remove_on_the_normal_path_is_named_and_the_run_succeeds`, `test_a_file_the_system_refuses_to_remove_on_an_error_is_named_and_the_status_is_1`, `test_a_file_at_the_temporary_name_after_the_replace_is_not_the_run_s_to_remove`, `test_a_sigkill_once_the_new_env_is_whole_leaves_only_the_env`, `test_a_failed_replace_prints_no_file_data`, `test_a_written_file_git_would_stage_gets_a_warning`, `test_every_generated_value_is_fresh_and_needs_no_quoting`, `test_the_required_set_is_the_one_compose_and_the_config_service_require`, `test_nothing_runs_init_implicitly`, `test_make_init_creates_the_checkout_s_env_and_calls_no_docker`); `services/auth/tests/test_make_init_settings.py` (`test_auth_settings_load_from_the_generated_file`, `test_the_generated_superadmin_seed_passes_the_rules_the_seed_applies`); `services/secrets/tests/test_make_init_settings.py` (`test_the_secrets_service_boots_its_key_material_from_the_generated_file`)

- **OPS-GUARD-6.** In `docker-compose.yml` and `docker-compose.override.yml` together,
  the services whose mounts reach the Docker socket are exactly the restarter and the
  socket proxy, so Traefik holds none (issue #1424, OPS-GUARD-14). A host path reaches it when, normalized, it is `/var/run/docker.sock`,
  `/run/docker.sock`, or a directory above one of them by whole path components; the
  mount may be a bind, a named volume whose `driver_opts.device` is such a path, or a
  top-level `configs` or `secrets` file the service uses, and no such top-level entry
  may exist at all. No service uses `volumes_from` or `extends`, or a `network_mode` of
  `service:` or `container:`. The
  restarter mounts exactly the socket at `/var/run/docker.sock`, is on the `herd-ctl`
  network only, publishes no port, carries no `traefik.*` label, and sets none of
  `user`, `devices`, `privileged`, `cap_add`, `pid`, `ipc`, `network_mode`, `configs`,
  or `secrets`; only config and the restarter join `herd-ctl`, which is
  `internal: true`, not external, not renamed, and not aliased by another network's
  `name`; the restarter runs with `read_only: true`, a `cap_drop` containing `ALL`,
  and `no-new-privileges` (any of its three spellings), which the override does not
  change; its `HERD_COMPOSE_PROJECT` is one `${COMPOSE_PROJECT_NAME:?...}`
  substitution; and the services other than config that mount `herd-config` equal
  `RESTART_SERVICES`, each read-only at `/etc/herd`. The socket proxy's own definition
  is OPS-GUARD-14's. \
  Enforced in: `docker-compose.yml` (`restarter`, `herd-ctl`, `socket-proxy`); `docker-compose.override.yml` (`config`) \
  Pinned by: `tests/unit/test_restarter_compose_guard.py` (`test_socket_holders_are_exactly_restarter_and_socket_proxy`, `test_restarter_is_on_herd_ctl_only_with_no_ports_or_gateway_route`, `test_only_config_and_restarter_join_the_internal_herd_ctl`, `test_restarter_runs_read_only_without_capabilities`, `test_restarter_project_is_the_compose_project_name`, `test_restart_allowlist_equals_the_services_that_read_config_json`, `test_reaches_socket_compares_whole_components`, `test_each_check_fails_on_a_broken_file`, `test_no_check_fails_on_an_honest_change`)
- **OPS-GUARD-7.** Every `services/*/Dockerfile` ships a final stage that runs as a
  non-root user: the last `USER` of the final stage, or, when it has none, of the
  earlier stage its `FROM` names, followed through every such link; a stage built
  from an image starts as root, and `root`, any all-zero number (`0`, `00`, `0000`),
  an empty user, and a user spelled through a variable count as root. The restarter's
  `infra/restarter/Dockerfile` is the one exemption, by path with its reason, and must
  still run as root. \
  Enforced in: `services/config/Dockerfile` (`appuser`); `infra/restarter/Dockerfile` (`root`) \
  Pinned by: `tests/unit/test_dockerfile_users.py` (`test_every_service_dockerfile_is_scanned`, `test_the_image_runs_as_a_non_root_user_unless_exempt`, `test_every_exemption_names_a_scanned_file`, `test_reads_root`, `test_reads_non_root`)
- **OPS-GUARD-8.** An `/api/` path that no service router claims (its service stopped or
  unhealthy, so Traefik dropped the route, or a prefix no service owns) reaches the
  frontend's catch-all router, and the frontend's nginx answers it 503 with
  `application/json` and `{"detail": "This part of HERD is not answering right now. Try
  again in a moment."}`, never the web app's `index.html` with a 200, for any method and
  for a path ending like a static asset (`location ^~ /api/`, issue #1320). Page routes
  outside `/api/` are still the web app. \
  Enforced in: `frontend/nginx.conf` (`location ^~ /api/`) \
  Pinned by: `tests/unit/test_frontend_nginx_api_fallback.py` (`test_api_block_answers_503_json_with_the_fixed_detail`, `test_api_block_is_prefix_priority_so_the_asset_regex_cannot_claim_it`, `test_api_block_does_not_fall_back_to_the_spa`); `tests/integration/test_gateway_unrouted_api.py` (`test_an_unrouted_api_path_is_a_json_503_not_the_web_app`, `test_an_unrouted_api_path_ending_like_a_static_asset_is_still_the_json_503`, `test_a_page_route_still_serves_the_web_app`)
- **OPS-GUARD-9.** The frontend's nginx serves `index.html`, for `/` and for every page
  route that falls back to it, with `Cache-Control: no-cache`, so a browser revalidates it
  on every load: it names the hashed chunks of the build that serves it, and a copy kept
  from before a deploy would ask for chunks the new image no longer holds (issue #1340).
  `/herd.svg`, the logo, is served the same way, because it keeps its name when the
  drawing changes. The other static assets (`.js`, `.css`, images, fonts) keep
  `Cache-Control: public, immutable` for a year. A browser that stored the logo under
  that rule, before issue #2180, keeps its copy under the bare URL, so the app links
  `/herd.svg?v=2`. \
  Enforced in: `frontend/nginx.conf` (`location = /index.html`, `location = /herd.svg`); `frontend/index.html` (`/herd.svg?v=2`); `frontend/src/components/layout/HerdMark.tsx` (`HerdMark`) \
  Pinned by: `tests/unit/test_logo_files.py` (`test_the_app_links_the_logo_by_a_url_no_old_copy_is_stored_under`); `tests/unit/test_frontend_nginx_caching.py` (`test_index_html_is_revalidated_on_every_load`, `test_the_logo_is_revalidated_on_every_load`, `test_the_spa_fallback_redirects_to_the_index_html_block`, `test_html_is_not_in_the_immutable_asset_rule`)
- **OPS-GUARD-10.** `vite build` fails, listing every problem, when the production
  bundle breaks its budget (issue #1340). The initial load is the entry chunk plus every
  chunk it reaches through static imports. It fails when the initial load holds a module
  of an `@xyflow/` package; a module under one of the `src/components/` directories
  `LAZY_COMPONENT_DIRS` names, the ones only lazy pages import (`admin`, `device-config`,
  `devices`, `equipment-browser`, `inventory`, `profile`, `reservations`, `templates`,
  `topology-editor`, subdirectories included); or any page under `src/pages/` but the
  four the entry keeps (`ENTRY_PAGES`: the sign-in, registration, single sign-on return,
  and first-startup config pages). Such a problem names the module, the initial chunk
  that holds it, and a shortest chain of static imports from the entry to that chunk. It
  also fails when the initial load is over `MAX_INITIAL_BYTES`; when any chunk is over
  `MAX_CHUNK_BYTES`, the 500 kB of Vite's default chunk size warning; or when the bundle
  has no entry or the initial load names a chunk it does not hold. Sizes are printed in
  bytes and are the UTF-8 bytes of each chunk's minified code as written to `dist/`,
  read in the plugin's `writeBundle` hook after Vite has inserted its preload map (1 kB
  is 1000 bytes). Every directory under `src/components/` must be in
  `LAZY_COMPONENT_DIRS` or `EAGER_COMPONENT_DIRS` (`layout`, `ui`), or the unit suite
  fails naming the list to edit. Not judged: a file directly in `src/components/`, any
  module outside `src/pages/` and `src/components/` (`src/lib/`, `src/api/`, the stores,
  the hooks), and CSS. A failing build has already written its files to `dist/` and
  still exits non-zero. \
  Enforced in: `frontend/tooling/bundleBudget.ts` (`bundleBudgetProblems`, `bundleBudgetPlugin`, `initialChunks`, `initialImportChains`, `ENTRY_PAGES`, `LAZY_COMPONENT_DIRS`, `EAGER_COMPONENT_DIRS`, `LAZY_MODULES`) \
  Pinned by: `frontend/src/test/tooling/bundleBudget.test.ts` (`initialChunks`, `bundleBudgetProblems: lazy modules stay out of the initial load`, `src/components/ directories`, `bundleBudgetProblems: sizes`, `bundleBudgetPlugin`); `frontend/src/test/routes.test.tsx` (`the pages outside AppLayout are imported directly and are exactly the budget's ENTRY_PAGES`)

- **OPS-GUARD-12.** Every host port a compose file publishes is a variable whose
  default is the port the entry published before: Traefik's `HERD_GATEWAY_HTTP_PORT`
  (80) and `HERD_GATEWAY_HTTPS_PORT` (443) on `HERD_GATEWAY_BIND`, and on `127.0.0.1`
  `HERD_GATEWAY_DASHBOARD_PORT` (8080), `POSTGRES_PORT` (5433), `HERD_NATS_PORT` (4222),
  `HERD_NATS_MONITOR_PORT` (8222), `HERD_SELENIUM_PORT` (4444), and
  `HERD_SELENIUM_VNC_PORT` (7900), beside the labs' own; each variable moves one entry.
  With none set, every compose-file combination the Makefile uses renders the
  configuration the literal ports rendered; with all set, only the published ports
  change. The Makefile reads the HTTPS, NATS, Selenium, and Postgres ports as it reads
  the bind (environment first, else the last `.env` line that sets the name, in every
  shape compose's reader accepts: leading white space, `export `, `=` or `:` with white
  space around it, quotes, a trailing ` #` comment; empty means the default), and drops
  a port's leading zeros as compose does (`0443` is 443):
  the gateway URL, and so `HERD_BASE_URL` and `E2E_HOST_BASE_URL`, carries
  `:<HTTPS port>` when that port is not 443, it exports `NATS_URL_HOST` and
  `SELENIUM_HUB` from their ports, and the Postgres-live phase's DSN uses
  `POSTGRES_HOST_PORT`. The gateway ports guard asks Docker about exactly this stack's
  HTTP and HTTPS host ports, so a stack on other gateway ports passes it beside the
  holder of 80 and 443 and a second stack on the same ones is refused; a value that is
  not a port number from 1 to 65535 is a usage error. Its refusal ends with one line,
  the same whoever holds the ports, that names the setting of every host port the
  compose files of `make prod`, `make up`, and the gate publish without a profile
  (today the gateway's two, the dashboard, Postgres, and NATS's two) and asks for a
  free port for each; under `make stack-up`, where the base sets them all, it asks for
  another `STACK_PORT_BASE` instead (issue #2326). The line cannot promise that the
  ports a reader picks are free, and it leaves out what a profile publishes (Selenium's
  two). A remedy that ends in "then run" names the make command that was refused:
  `make up`, `make dev`, `make prod`, the gate target that was run, or the stack's own
  `make stack-up`. `make logs` passes the guard's `--list`
  mode the same two ports when it looks for the stack that is serving. \
  Enforced in: `docker-compose.yml` (`HERD_GATEWAY_HTTPS_PORT`, `HERD_NATS_PORT`); `docker-compose.override.yml` (`HERD_SELENIUM_PORT`); `Makefile` (`env_or_dotenv`, `dotenv_value`, `env_port`, `GATEWAY_URL`, `POSTGRES_HOST_PORT`, `NATS_URL_HOST`, `SELENIUM_HUB`, `START_RETRY`, `GATE_TARGETS`, `HERD_GATE_GOAL`); `scripts/check_gateway_ports_free.sh` (`https_port`, `stack_base`, `retry`) \
  Pinned by: `tests/unit/test_extra_stack.py` (`test_make_reads_a_dotenv_port_as_compose_publishes_it`, `test_a_stack_up_refusal_names_that_stacks_own_command`); `tests/unit/test_compose_ports.py` (`test_every_published_host_port_is_its_variable_with_the_old_port_as_default`, `test_each_port_variable_moves_one_entry_only`, `test_defaults_render_exactly_the_configuration_of_the_literal_ports`, `test_setting_every_port_variable_moves_only_the_published_ports`, `test_traefik_http_and_https_publish_on_the_gateway_bind_knob`); `tests/unit/test_gateway_ports_guard.py` (`test_the_ports_asked_about_are_this_stacks_gateway_ports`, `test_a_stack_on_other_ports_starts_beside_the_holder_of_80_and_443`, `test_a_second_stack_on_the_same_ports_is_refused_with_its_url`, `test_a_port_that_is_not_a_port_number_is_a_usage_error`, `test_every_refusal_ends_naming_every_port_setting`, `test_the_line_names_every_host_port_a_start_publishes`, `test_following_the_line_shares_no_host_port_with_a_stack_on_the_defaults`, `test_an_extra_stacks_refusal_names_another_base_not_the_settings`, `test_a_start_without_a_base_ends_with_the_settings_line_through_make`, `test_a_start_refusal_names_the_start_that_was_refused`, `test_a_gates_refusal_names_the_gate_that_was_run`, `test_every_target_that_starts_the_gate_stack_is_a_gate_make_can_name`, `test_both_guards_pass_this_stacks_gateway_ports`, `test_up_on_other_ports_starts_beside_a_gate_on_80_and_443_through_real_make`, `test_a_holder_of_this_stacks_ports_is_refused_through_real_make`, `test_gateway_url_carries_a_non_default_https_port`, `test_host_side_clients_follow_their_port_variables`, `test_the_postgres_live_phase_takes_its_port_from_postgres_host_port`, `test_logs_asks_about_this_stacks_gateway_ports_and_names_its_url`)
- **OPS-GUARD-13.** An isolated extra stack is the test stack's three compose files plus
  `docker-compose.stack.yml`, which labels every service, volume, and network, and every
  image a service builds, `herd.extra-stack=true`, and replaces the gateway's port list
  (`ports: !override`) with its HTTPS and dashboard entries, so an extra stack
  publishes no plain-HTTP port (Traefik's HTTP entry point redirects to port 443,
  another stack); it changes nothing else. Given `STACK` (a compose project name) and
  `STACK_PORT_BASE` (10000, 20000, 30000, 40000, or 50000), the Makefile sets every
  port variable to the base plus its default (every default is under 10000, so stacks
  on different bases share no port) and exports them with `COMPOSE_PROJECT_NAME`,
  `COMPOSE_FILE`, the harness URLs (`SEED_BASE_URL` and `E2E_BASE_URL` included), and
  `CORS_ORIGINS`, over any value from the environment, the command line, or an
  `--eval`; the e2e artifact and load stats directories default to ones named after
  the stack. A malformed name or base stops make before Docker is asked, and so does
  any goal not in `STACK_TARGETS` (no goal is judged as help, and one refused goal
  refuses a goal list): the targets whose every docker and compose call, through their
  prerequisites, sub-makes, and test code, acts on the stack's own project. Make also
  stops before any recipe, with or without `STACK`, when `MAKECMDGOALS` has an origin
  other than make's own (`default` for goals given, `undefined` for none), since every
  goal check reads it; under `STACK` it refuses `--eval`; and when `STACK` or
  `STACK_PORT_BASE` is given in any form (command line, environment, `MAKEFLAGS`,
  `--eval`), even empty, while `STACK` is blank, it stops rather than falling back to
  the default stack (an `export STACK=` in a shell profile stops plain make too). So a
  command line that gives `STACK` or `STACK_PORT_BASE` either acts only on that stack's
  own marked project or stops before any recipe. Then
  `scripts/extra_stack.sh owned` refuses the project unless each of its containers
  (running or stopped), each volume and network labelled with it or named
  `<project>_...`, and each image labelled with it carries the label, or it has none.
  The list, the ownership check, and the internal variables are `override`, so the
  command line cannot widen or skip them, nor can an `--eval`, which runs before the
  Makefile is read. `make stack-up` runs the gateway ports guard,
  `make certs`, and one `up --build --wait`; `make stack-down` runs one `--profile e2e
  down -v --remove-orphans`, removes through `scripts/extra_stack.sh rmi` only the
  images that carry both the project's label and the marker label, and fails unless
  `scripts/extra_stack.sh gone` finds no container, volume, network, or image of the
  project left; both name `-p <STACK>` and the four files on the compose call. The OIDC
  test lab registers the callback on each base's HTTPS port beside 443. The test that
  runs every target under `STACK` judges each recorded docker call by compose's global
  options in every form (`-p X`, `-pX`, `-p=X`, `--project-name X`,
  `--project-name=X`, and the same for `-f`); a state-changing call with
  `--env-file` or `--project-directory`, or with an option it does not know, fails,
  and a compose call that only reads (`logs`, `ps`) fails unless it names or inherits
  the stack's project. `make logs` under `STACK` follows the stack's own project and,
  when that has no container, fails saying so without asking Docker about any port,
  so it never follows another stack (issue #1745). \
  Enforced in: `docker-compose.stack.yml` (`herd.extra-stack`, `x-extra-stack-built-service`); `Makefile` (`MAKECMDGOALS`, `STACK_TARGETS`, `STACK_REFUSED`, `STACK_PORT_BASES`, `STACK_PORTS`, `STACK_COMPOSE`, `STACK_OWNER_CHECK`, `SEED_BASE_URL`); `scripts/extra_stack.sh` (`LABEL`, `marked_images`); `infra/oidc-test/dex.yaml` (`redirectURIs`) \
  Pinned by: `tests/unit/test_compose_ports.py` (`test_the_extra_stack_marker_replaces_the_gateway_ports_without_plain_http`); `tests/unit/test_extra_stack.py` (`test_every_target_under_stack_is_refused_or_acts_only_on_the_stack`, `test_the_stray_call_judge_reads_project_files_and_subcommand`, `test_no_goal_and_every_goal_of_a_list_are_judged`, `test_the_command_line_cannot_widen_the_targets_or_skip_the_ownership_check`, `test_a_blank_stack_given_in_any_form_stops_make`, `test_a_goal_list_not_from_make_stops_make`, `test_an_eval_cannot_widen_the_stack_mode`, `test_an_eval_under_stack_is_refused_before_docker_is_asked`, `test_each_stack_keeps_its_e2e_artifacts_and_load_stats_apart`, `test_rmi_removes_only_the_images_with_both_labels`, `test_stack_down_never_removes_the_images_of_a_project_it_did_not_start`, `test_stack_down_fails_when_an_image_of_the_stack_is_left`, `test_the_oidc_lab_registers_each_extra_stack_bases_callback`, `test_the_nats_probe_reads_the_port_from_the_url`, `test_no_stack_suite_probes_a_loopback_port_at_a_literal_number`, `test_the_literal_probe_scan_flags_both_kinds`, `test_the_marker_adds_only_the_label_and_each_services_logging`, `test_the_marker_names_every_service_volume_and_network_of_the_stack`, `test_the_marked_stack_runs_exactly_what_the_test_stack_runs`, `test_owned_accepts_only_a_fully_marked_or_empty_project`, `test_docker_that_cannot_answer_is_a_distinct_failure`, `test_gone_lists_every_leftover_and_fails`, `test_gone_is_silent_when_nothing_is_left`, `test_a_malformed_call_is_a_usage_error_that_asks_docker_nothing`, `test_a_compose_project_name_is_accepted`, `test_stack_mode_moves_every_port_by_its_base_and_addresses_the_stack`, `test_the_environment_and_the_command_line_cannot_redirect_a_stack`, `test_without_stack_nothing_is_exported_for_a_stack`, `test_a_malformed_stack_is_refused_before_docker_is_asked`, `test_the_stack_targets_need_a_stack`, `test_a_project_stack_up_did_not_start_is_never_acted_on`, `test_docker_that_cannot_answer_refuses_a_stack`, `test_stack_up_starts_the_marked_stack_beside_a_gate_on_80_and_443`, `test_stack_up_is_refused_while_another_stack_holds_its_ports`, `test_stack_down_removes_exactly_the_project_and_proves_it`, `test_stack_down_fails_when_something_of_the_stack_is_left`, `test_every_compose_call_of_the_stack_targets_names_the_project_and_files`, `test_logs_under_stack_follows_the_stacks_own_project`, `test_logs_under_stack_with_no_container_stops_and_never_looks_elsewhere`, `test_the_base_moves_every_port_the_stacks_files_publish`, `test_every_default_port_is_under_the_smallest_base_so_stacks_are_disjoint`)
- **OPS-GUARD-14.** Traefik reads Docker only through the `socket-proxy` service
  (`wollomatic/socket-proxy`, issue #1424, owner decision 2026-12-05). Traefik mounts no
  Docker socket (OPS-GUARD-6); its one `--providers.docker.endpoint` is
  `tcp://socket-proxy:2375`, it sets no environment variable whose name starts with
  `DOCKER_` in any root compose file (the Docker client reads `DOCKER_HOST` after the
  flag), it joins `herd-sock`, and it waits for the proxy to be healthy. The proxy's
  command is exactly `-listenip=0.0.0.0`, `-proxyport=2375`, `-allowfrom=traefik`,
  `-allowGET=(/_ping|/v1\.[0-9]+/(version|containers/json|containers/[0-9a-f]{64}/json|events))`,
  `-allowhealthcheck`, `-watchdoginterval=60`, and `-stoponwatchdog`: GET is the one
  method with an allowlist, so the proxy answers any other method 405 and a GET of any
  other path 403. The proxy searches the path with `^` + that expression + `$`, so it
  admits exactly `/_ping` and, under `/v1.<n>/`, `version`, `containers/json`,
  `containers/<64 lowercase hex>/json`, and `events`, the requests Traefik's
  discovery makes (its client's HEAD `/_ping` is refused, and it falls back to GET); a
  container's export, archive, logs, or exec, a create, start, stop, or restart, and an
  inspect by name or short id are refused. It answers only requests from the address
  `traefik` resolves to (another peer's request is 403). The proxy runs
  `wollomatic/socket-proxy` at a `MAJOR.MINOR.PATCH` tag of 1.13.0 or later (outside GHSA-c7vj-4cqh-8cv9) with a
  digest, as uid `0:0` (the image's own user cannot open the root-owned socket without a
  host-specific group id), mounts exactly the host's `/var/run/docker.sock` read-only
  at the same path, joins `herd-sock` only, runs with `read_only: true`, a `cap_drop`
  containing `ALL`, and `no-new-privileges`, uses the image's `/healthcheck`, carries no
  `traefik.*` label, and in no root compose file sets an environment (which could add an
  allowlist), an entrypoint, a published or exposed port, a profile, a privilege key, a
  `container_name`, or a `userns_mode`; `docker-compose.override.yml`,
  `docker-compose.ai-mock.yml`, and
  `docker-compose.stack.yml` give it only `logging` and `labels` and give Traefik only
  `logging`, `labels`, and `ports`. Only traefik and the proxy join `herd-sock`, which is
  `internal: true`, not external, not renamed, and not aliased by another network's
  `name`. Traefik sets no `container_name`, and no service in any root compose file has
  a `network_mode` of `service:traefik` or `service:socket-proxy`, or any `container:`
  value (which could name either), since sharing Traefik's network stack would give a
  service the address the proxy answers without its listing `herd-sock`. A
  `docker-compose` block of `.github/dependabot.yml` tracks the proxy image and does not
  ignore all its updates. Residual exposure, by decision: a container
  inspect returns the container's environment, and Traefik lists and inspects every
  container on the host, so a flaw in Traefik can still read the environment of any
  container on the host; it can no longer change one (ADR 0017, "Addendum: Traefik
  behind a read-only socket proxy"). \
  Enforced in: `docker-compose.yml` (`socket-proxy`, `herd-sock`, `traefik`); `docker-compose.stack.yml` (`socket-proxy`, `herd-sock`); `.github/dependabot.yml` (`docker-compose`) \
  Pinned by: `tests/unit/test_socket_proxy_guard.py` (`test_the_proxy_admits_only_the_discovery_reads`, `test_the_allowlist_string_is_pinned_exactly`, `test_the_proxy_holds_the_socket_read_only_and_hardened`, `test_traefik_reads_docker_only_through_the_proxy`, `test_only_traefik_and_the_proxy_join_the_internal_herd_sock`, `test_dependabot_tracks_the_proxy_image`, `test_admits_reads_the_expression_as_the_proxy_anchors_it`, `test_each_check_fails_on_a_broken_file`, `test_no_check_fails_on_an_honest_change`, `test_the_dependabot_check_fails_when_the_proxy_is_not_kept_current`, `test_the_dependabot_check_passes_a_major_ignore`); `tests/unit/test_socket_proxy_requests.py` (`test_the_proxy_command_has_one_allow_flag_and_it_is_get`, `test_each_request_expects_the_status_the_proxy_gives`, `test_the_admitted_rows_are_the_discovery_reads_and_the_rest_are_refused`, `test_the_unversioned_version_is_a_refused_row`, `test_each_row_has_a_bare_path_and_a_method_wget_can_send`, `test_a_row_target_adds_the_query_after_the_filled_path`, `test_the_api_version_is_read_from_the_ping_headers`, `test_the_integration_test_sends_only_rows_of_the_table`, `test_the_scan_sees_a_hand_written_path_and_skips_docstrings`); `tests/unit/test_gateway_ports_guard.py` (`test_traefik_static_flags_are_exactly_the_old_files_settings`); `tests/integration/test_socket_proxy.py` (`test_every_router_answers_through_the_gateway`, `test_traefik_holds_no_docker_socket`, `test_the_proxy_answers_the_discovery_reads`, `test_the_proxy_refuses_each_request_discovery_does_not_make`, `test_a_herd_net_only_service_cannot_resolve_the_proxy`)
- **OPS-GUARD-15.** Every answer a router on the gateway's `websecure` entry point
  serves carries `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and
  `Referrer-Policy: same-origin` (issue #1332): the `security-headers` middleware sets
  exactly those three, and the Traefik command attaches it to that entry point, so a
  router added later carries them too. Every router HERD defines is on `websecure`
  alone (a router that names no entry point would also be on the dashboard's), and
  there is no TCP or UDP router, in a label or in the file provider (Traefik applies
  no HTTP middleware to a TCP router). An answer Traefik makes itself, with no router
  (its own 404 for a path no working router matches), carries none of the three. No
  answer carries `Strict-Transport-Security`, by decision while the certificate is
  self-signed (issue #1239); the owner's decision is recorded on issue #1332. \
  Enforced in: `infra/traefik/dynamic.yml` (`security-headers`, `contentTypeNosniff`, `frameDeny`, `referrerPolicy`); `docker-compose.yml` (`security-headers@file`) \
  Pinned by: `tests/unit/test_gateway_security_headers.py` (`test_the_middlewares_set_exactly_the_decided_headers`, `test_the_baseline_is_attached_to_the_websecure_entry_point`, `test_every_router_is_on_websecure_and_only_the_frontend_has_the_policy`, `test_the_base_file_alone_carries_every_header_line`, `test_each_check_fails_on_a_broken_file`, `test_no_check_fails_on_an_honest_change`); `tests/integration/test_gateway_security_headers.py` (`test_every_api_router_sends_the_baseline_and_no_policy`, `test_an_error_answer_from_an_api_router_carries_the_baseline`, `test_the_frontend_router_sends_the_baseline_and_the_policy`)
- **OPS-GUARD-16.** The frontend router, and no other, adds an enforcing
  `Content-Security-Policy` of exactly `default-src 'self'; script-src 'self';
  style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self';
  object-src 'none'; base-uri 'self'; frame-ancestors 'none'` (the `frontend-csp`
  middleware, named by the frontend router's label). Every other router to the web app
  carries it too: every router a label of the `frontend` compose service defines,
  every label router whose `service` is `frontend` or `frontend@docker`, and every file
  router whose `service` is `frontend@docker`. The frontend router is the only router
  with the catch-all rule PathPrefix(`/`), and no router outside the web app sets an
  explicit `priority` equal to or above the frontend router's (its explicit priority,
  else the length of its rule, Traefik's default), so no other router can take the web
  app's pages. The API routers carry no policy,
  by decision (issue #1332): each service's Swagger page loads its script from a CDN
  with an inline bootstrap, which `script-src 'self'` would block. Each source's reason
  is in `docs/OPERATIONS.md` ("Browser security headers"). \
  Enforced in: `infra/traefik/dynamic.yml` (`frontend-csp`, `contentSecurityPolicy`); `docker-compose.yml` (`frontend-csp@file`) \
  Pinned by: `tests/unit/test_gateway_security_headers.py` (`test_the_middlewares_set_exactly_the_decided_headers`, `test_every_router_is_on_websecure_and_only_the_frontend_has_the_policy`, `test_each_check_fails_on_a_broken_file`); `tests/integration/test_gateway_security_headers.py` (`test_every_api_router_sends_the_baseline_and_no_policy`, `test_the_frontend_router_sends_the_baseline_and_the_policy`)
- **OPS-GUARD-17.** The web app runs under that policy: in Chromium the policy admits
  every kind of load the built app makes (same-origin module scripts, `modulepreload`
  links, and `import()`; same-origin stylesheets; a `<style>` element written at run
  time, as react-hot-toast's goober writes one; `style` attributes; `data:` and
  same-origin images; same-origin `fetch`) and refuses an inline script, `eval`, a
  script, stylesheet, image, or connection on another origin, a `blob:` image, an
  `<object>`, a `<base>` on another origin, and framing; and the smoke pass loads every
  routed page and fails it unless its document was served with exactly this policy
  (one header, this value) and no refusal was seen. The smoke check records the
  browser's `securitypolicyviolation` events from every document the page loads and
  fails the page with `CSP violation: <directive> <blocked URI>` for each (the event's
  `effectiveDirective` and `blockedURI`; ` (report only)` added for a report-only
  policy); it also fails the page on a console error naming a Content Security Policy
  refusal unless the line holds a recorded event's blocked URI. In Chromium 159 a
  refused `eval` logs no console line and a page refused as a frame fires no event in
  the page that frames it, so each signal catches a refusal the other misses. No
  known console text excuses either. \
  Enforced in: `infra/traefik/dynamic.yml` (`frontend-csp`); `tests/e2e/smoke_checks.py` (`LoadProbe`, `_CSP_RECORDER_JS`, `CSP_MARKER`, `check_page`) \
  Pinned by: `tests/unit/test_smoke_csp_probe.py` (`test_a_csp_refusal_is_reported_as_a_violation`, `test_no_known_console_text_excuses_a_csp_refusal`, `test_the_policy_the_smoke_pass_requires_is_the_gateways`, `test_each_violation_event_is_one_problem_line`, `test_an_events_own_console_lines_are_not_reported_again`, `test_a_console_refusal_no_event_names_is_still_reported`, `test_an_event_with_no_blocked_uri_hides_no_console_line`, `test_no_known_text_excuses_an_event`, `test_every_smoke_page_is_checked_against_the_gateway_policy`, `test_the_policy_wiring_guard_fails_a_broken_module`, `test_the_policy_wiring_guard_passes_an_honest_change`); `tests/e2e/test_smoke_checks_playwright.py` (`test_the_gateway_policy_admits_what_the_web_app_loads`, `test_the_gateway_policy_refuses_and_the_check_reports_it`, `test_framing_is_refused_and_reported_from_the_console`, `test_two_refusals_are_two_problems`, `test_a_csp_violation_fails_the_page_and_no_known_text_excuses_it`, `test_a_report_only_violation_is_reported_too`, `test_a_page_must_be_served_with_the_policy_it_is_checked_against`, `test_a_page_served_with_the_policy_twice_is_not_served_with_exactly_it`); `tests/e2e/test_smoke_playwright.py` (`test_admin_signs_in_through_the_login_page`, `test_page_loads_renders_and_scrolls`)
- **OPS-GUARD-18.** The `Default` cell of every `docs/ENV_VARS.md` row for a
  `Settings` field states that field's default (issue #1737). Compared: every field
  with a default reached through one variable (its own name or the renamed one
  OPS-GUARD-1 records; a required field and `DATABASE_URL` are not compared). The
  variable must have a row somewhere in the document, exempt or not; an exempt
  variable is judged no further. Otherwise at least one of its rows must be in a
  table with a `Default` column, unless the variable is listed in `NO_DEFAULT_CELL`
  with a reason (today the six documented only in the Required table and the
  superadmin seed table); its services must share one default; a default with no
  written form (None, a dict) fails, saying the variable needs an exemption; and
  every row of it in a table with a `Default` column is read. A table is read when
  its lines start with `|` after at most three spaces and its header has a cell
  exactly `Variable`. In every table a header cell that, ignoring case, `*`, `_`,
  backticks, and surrounding white space, starts with `variable` must be exactly
  `Variable`; in a table with a `Variable` cell one that starts with `default` must
  be exactly `Default`; a header holds at most one cell of each kind; a header that
  breaks this fails, naming its line. A row counts when its `Variable` cell is
  exactly the name in single backticks. A cell is read as the code span it starts
  with, the text after the span ignored even when it contradicts the span, or as the
  empty string when it is exactly `(empty)`; any other cell is unreadable. A number
  default matches a value of decimal digits with an optional sign and fraction
  compared as a number (`90.0` matches 90); every other default is compared as exact
  text, a bool written `true` or `false` and a list as its items joined by commas
  with no spaces. A variable whose cells the guard cannot judge (`DB_SCHEMA`, whose
  services each default to their own schema, and `CORS_ORIGINS`, whose cell states
  the code and compose defaults separately) is exempt with a reason in
  `DEFAULT_CELL_EXEMPTIONS`. An entry of `DEFAULT_CELL_EXEMPTIONS` or
  `NO_DEFAULT_CELL` is stale, and fails, when no compared field has the variable; an
  exemption also when the variable would pass without it, a `NO_DEFAULT_CELL` entry
  also when the variable has a row with a `Default` cell. Not read: a table indented
  four or more spaces (GitHub renders one inside a list item; a variable documented
  only there fails as having no row, and the message says to unindent it), the defaults of the
  `NO_DEFAULT_CELL` variables, rows of variables that are no `Settings` field, tables
  in other documents, and the compose default (OPS-GUARD-1 holds that one). Rows
  inside an HTML comment or a fenced code block are read like any other. \
  Enforced in: `docs/ENV_VARS.md` (`Default`) \
  Pinned by: `tests/unit/test_env_vars_default_column.py` (`test_every_default_cell_states_the_settings_default`, `test_no_stale_default_cell_exemptions`, `test_no_stale_no_default_cell_entries`, `test_only_env_vars_md_is_read`, `test_read_default_cell`, `test_a_value_that_states_the_default_matches`, `test_a_value_that_does_not_state_the_default_fails`, `test_table_reader_finds_rows_and_their_default_cells`, `test_a_table_indented_four_spaces_is_not_read_and_the_message_says_to_unindent`, `test_split_cells_keeps_an_escaped_pipe_in_its_cell`, `test_a_variable_cell_that_is_not_exactly_the_name_in_backticks_is_not_a_row`, `test_a_header_near_miss_fails_naming_the_line`, `test_an_exact_header_or_a_table_without_a_variable_column_passes`, `test_an_honest_document_passes`, `test_a_drifted_default_fails_naming_the_line_and_both_values`, `test_text_after_the_leading_code_span_is_ignored_even_when_it_contradicts`, `test_a_field_with_no_row_fails`, `test_an_unreadable_cell_fails`, `test_every_default_row_of_a_variable_is_compared`, `test_a_row_in_a_table_without_a_default_column_is_a_row_but_not_compared`, `test_a_variable_with_rows_only_in_tables_without_a_default_column_fails`, `test_a_no_default_cell_variable_still_needs_a_row`, `test_a_no_default_cell_variable_with_a_default_cell_is_compared`, `test_a_stale_no_default_cell_entry_fails`, `test_a_no_default_cell_entry_still_needed_is_not_stale`, `test_a_default_with_no_written_form_fails_saying_to_exempt_it`, `test_rows_in_an_html_comment_or_a_fenced_block_are_read`, `test_services_that_disagree_fail_unless_exempt`, `test_required_and_several_variable_fields_are_not_compared`, `test_a_renamed_field_is_compared_under_its_operator_variable`, `test_an_exempt_variable_is_skipped`, `test_an_exempt_variable_still_needs_a_row`, `test_an_exemption_for_a_field_that_no_longer_exists_is_stale`, `test_an_exemption_that_is_no_longer_needed_is_stale`, `test_an_exemption_still_needed_is_not_stale`)

- **OPS-GUARD-19.** On a CI runner the stack's gateway is published on host ports
  10080 and 10443, so a process that holds 80 or 443 there does not keep the stack
  from starting, and a held gateway port is named in the log (issue #2039). A process
  that holds 10080 or 10443 through every attempt still fails the job. ci.yml's `integration` job and nightly.yml's `full-stack` job set
  `HERD_GATEWAY_HTTP_PORT` to `10080` and `HERD_GATEWAY_HTTPS_PORT` to `10443` in their
  job `env`, and no step and no other job of any workflow sets either; the OIDC lab
  registers `https://localhost:10443/api/auth/oidc/callback`. Each of the two jobs has
  exactly one step whose whole `run` is `make _ci-stack-up`, no step that runs
  `docker compose ... up` on the stack's own compose files, no step that names
  `https://localhost`, and every step that runs pytest over `tests/integration` or
  `tests/e2e` without make has `$(make -s gateway-url)` in its `run`.
  `_ci-stack-up` runs `scripts/ci_stack_up.sh` with the gateway ports the Makefile
  derives (environment, then `.env`, then 80 and 443). The script prints every TCP
  listener on the two ports, or `(none)`, through `sudo -n ss` when `CI` is `true` and
  plain `ss` otherwise, then runs `docker compose up -d` with its output passed
  through. When compose fails and its output holds `failed to bind host port
  <address>:<port>/tcp: address already in use` for one of the two gateway ports, it
  prints `Docker could not bind gateway host port <port>: something this job did not
  start holds it. Listeners on it now:` and the listeners on that port, and runs
  `docker compose up -d` again after `HERD_CI_STACK_UP_DELAY` seconds (default 10),
  up to `HERD_CI_STACK_UP_ATTEMPTS` attempts in all (default 3); after the last it
  prints `Gave up after <n> attempt(s): gateway host port <port> stayed in use.` and
  exits with compose's status. Any other compose failure prints `docker compose up -d
  failed (exit <status>), not on a held gateway port: not retried.` and exits with
  compose's status at once. A port, attempt count, or delay out of range exits 2
  before compose runs. Not covered: a stack started from another script or make
  target a step calls, and a Docker that words a held port differently (no retry; it
  fails as before). \
  Enforced in: `scripts/ci_stack_up.sh` (`list_listeners`, `HERD_CI_STACK_UP_ATTEMPTS`, `HERD_CI_STACK_UP_DELAY`); `Makefile` (`_ci-stack-up`); `.github/workflows/ci.yml` (`HERD_GATEWAY_HTTPS_PORT`, `_ci-stack-up`); `.github/workflows/nightly.yml` (`HERD_GATEWAY_HTTPS_PORT`, `_ci-stack-up`, `gateway-url`) \
  Pinned by: `tests/unit/test_ci_stack_up.py` (`test_free_ports_start_the_stack_once_and_list_the_listeners_first`, `test_a_port_held_then_released_is_named_and_the_start_runs_again`, `test_a_port_held_forever_fails_after_the_last_attempt_with_composes_status`, `test_the_attempt_count_is_a_setting`, `test_any_other_failure_is_not_retried_and_keeps_composes_status`, `test_the_default_ports_are_80_and_443`, `test_on_ci_the_listeners_are_listed_through_sudo`, `test_off_ci_sudo_is_never_called`, `test_a_listing_that_fails_is_reported_and_the_start_goes_on`, `test_a_setting_out_of_range_stops_before_compose`, `test_the_make_target_passes_the_derived_ports`, `test_the_make_target_fails_with_the_scripts_failure`, `test_both_stack_jobs_publish_the_gateway_on_the_ci_ports_and_start_it_one_way`, `test_no_other_job_sets_the_gateway_ports`, `test_the_oidc_lab_registers_the_ci_callback`, `test_the_workflow_scan_refuses_a_broken_workflow`, `test_the_workflow_scan_ignores_a_lab_compose_up`)
- **OPS-GUARD-20.** The gateway reads a whole request, body included, for at most 300
  seconds (issue #2040). The Traefik command in `docker-compose.yml` sets
  `--entryPoints.websecure.transport.respondingTimeouts.readTimeout=300s` on the HTTPS
  entry point. Without the flag Traefik v3 reads under its default of 60 seconds, and a
  request whose body takes longer than that to arrive is cut at 60 seconds while the
  client is still sending (a 75 second upload, measured on 2026-12-17 over HTTP/1.1 and
  over HTTP/2: cut without the flag with a 504 or a 499, answered 200 with it). The
  value bounds how long a request takes to arrive, not how long the service takes to
  answer: answers of 50, 75, 130, and 320 seconds were measured through the gateway
  under the default, and a 130 second answer under the shipped 300 seconds, over
  HTTP/1.1 and HTTP/2, and none was cut. The value is sized from body size: the largest
  body a route takes at its defaults is AI generate's, 5 files of 5 MiB plus 256 KiB,
  26,476,544 bytes, which in 300 seconds needs a link of 706 kbit/s or faster (a driver
  package, 10 MiB plus 256 KiB, needs 287 kbit/s). It is finite because `0s` disables the
  bound and a slow client could then hold a request read open for ever. The guard fails
  on a missing flag, a second readTimeout flag, a value without a whole number and a
  unit, zero, and a value under 120 seconds (the largest body would need 1.77 Mbit/s) or
  over 600 seconds (a slow client could hold the read for longer than the largest body
  needs at 353 kbit/s). Not covered: the `web` entry point (it only redirects),
  `writeTimeout` and `idleTimeout` (left at Traefik's defaults: 0, no bound, and 180
  seconds), a static `traefik.yml` or `--configFile` added by a later compose file (it
  would silence every flag), a Traefik container created before the flag (it keeps the old
  value until it is recreated, not restarted), and a request body that stays slow past 300
  seconds, which is cut. \
  Enforced in: `docker-compose.yml` (`traefik`, `readTimeout`) \
  Pinned by: `tests/unit/test_gateway_read_timeout.py` (`test_the_base_compose_file_carries_a_value_in_range`, `test_a_missing_zero_out_of_range_or_malformed_value_fails`, `test_an_honest_value_passes`); `tests/unit/test_gateway_ports_guard.py` (`test_traefik_static_flags_are_exactly_the_old_files_settings`); `tests/unit/test_gateway_security_headers.py` (`test_the_baseline_is_attached_to_the_websecure_entry_point`, `test_the_base_file_alone_carries_every_header_line`)
- **OPS-GUARD-21.** Every JSON body a service reads from another HERD service is parsed by
  `herd_common.upstream_body.read_json_body` (a relay's by `read_relayed_body`, which calls
  it), so a body that cannot be used takes the read's own documented failure, never an
  unhandled 500 (issues #1577, #2032, #2249, #2256). A source scan holds the parse part of
  that: under the `app/` directory of every directory of `services/` with a
  `pyproject.toml`, and in `herd_common`, it fails on any attribute named `json` (the
  reader's own is the one exception); in reservations on every `json.loads` and
  `json.load` too; and in every other service but ai-orchestrator on those calls when an
  argument holds an attribute named `text` or `content`. The services come from the tree,
  so a new one is scanned without a change to the guard. Config is left out by name: it
  imports nothing of `herd_common`, which the guard checks, and asks no HERD service. The
  scan does not see whether a read checks its fields or what it answers (each read's own
  rule and tests hold that), nor the forms its module docstring lists; and it flags an
  attribute named `json` that is no HERD service's answer, such as an OIDC provider's,
  which no scanned service reads that way. \
  Enforced in: `services/common/herd_common/upstream_body.py` (`read_json_body`, `read_relayed_body`) \
  Pinned by: `tests/unit/test_upstream_json_reads.py` (`test_a_peers_json_is_read_only_through_the_shared_helper`, `test_the_scan_covers_every_service_and_leaves_out_only_config`, `test_a_service_added_to_the_tree_is_scanned`, `test_a_service_may_parse_text_that_is_no_peers_body`, `test_the_scan_finds_each_form_and_passes_the_helper_call`)
- **OPS-GUARD-22.** A Python function under `services/*/app/`,
  `services/common/herd_common/`, or `drivers/` has at most 100 code lines and complexity
  20, or is listed in the budget file with its present numbers. A listed function may not
  exceed either of its numbers, and the guard fails until a smaller number is recorded and
  until the entry of a deleted function is removed. A function that moves keeps its entry
  by its name when the old place is gone; one renamed in its file keeps it when both
  numbers are the same. Numbers typed by hand need a reason in the same line. Lines are the
  lines of the file that hold code, as `ruff format` lays them out: a comment, a docstring,
  and a blank line do not count, and a string or a table of constants is one line.
  Complexity is counted from the syntax tree. The guard does not see code outside
  functions, the frontend, or whether a reason is a good one. \
  Enforced in: `tests/unit/function_budget.py` (`judge`, `pair`, `lower`, `MAX_LINES`, `MAX_COMPLEXITY`); `Makefile` (`function-budget`) \
  Pinned by: `tests/unit/test_function_budget.py` (`test_every_product_function_is_within_the_limit_or_its_budget`, `test_every_service_the_shared_package_and_the_drivers_are_scanned`, `test_a_change_that_must_fail`, `test_a_change_that_must_pass`, `test_only_product_code_is_scanned`, `test_the_limits_are_100_lines_and_complexity_20`, `test_a_raise_without_a_reason_for_its_numbers_fails`, `test_lines`, `test_complexity`, `test_lower_records_a_gain_and_nothing_else`, `test_make_function_budget_lowers_the_file`)

**Out of scope.** The build-identifier wiring guard (OPS-BUILD-2, OPS-BUILD-3); the NATS
CLI documentation guard (OPS-NATS-14).

### 8.17 Request validation errors

**What it does.** When a request does not have the shape a route expects (a field
missing, a value of the wrong type, a body that is not JSON), every HERD service answers
422 with a list that says where the problem is and what is wrong, without a field
holding what was sent (OPS-VALID-3 lists the text a message can still quote). So such
a refused request cannot copy a password, a secret's plaintext, a webhook signing
secret, or a device's credential fields into the answer, a proxy log, or a browser
toast, and no body that fails validation turns the 422 into a 500 (OPS-VALID-2,
OPS-VALID-5). A body holding text that cannot be encoded as UTF-8 (a lone surrogate,
written as an escape such as `\ud800` with no pair) is refused the same way in every
service, whatever field holds it, so no such text is stored, forwarded, or echoed
(OPS-VALID-6). A body larger than the service's limit (`MAX_REQUEST_BODY_BYTES`, 256
KiB by default; a route that takes a large JSON body, a canvas or a device
configuration, adds 4 MiB, an upload route adds the files it accepts, and a route
another service forwards a body to adds an envelope) is refused with 413 before it is
parsed, scanned, or authenticated, in every service, config included (OPS-VALID-9 to
OPS-VALID-12); a body one service admitted is not refused for its size by the
service it forwards it to (OPS-VALID-12).

**Surfaces.** `services/common/herd_common/validation_errors.py`, the ONE handler,
body check, and body limit, which each service's `app/main.py` installs; the config
service's standalone copy, `services/config/app/validation_errors.py` (OPS-CONFIG-30),
and its limit reader `services/config/app/request_limits.py`; the wiring guards
`tests/unit/test_validation_errors_wiring.py` and `tests/unit/test_request_body_limit_wiring.py`;
`services/common/herd_common/error_details.py`, the ONE detail for a value outside a
fixed set (OPS-VALID-7).

**Rules.**

- **OPS-VALID-1.** No 422 a request-validation failure produces, in any service, carries
  pydantic's `input` or `ctx` (issue #1455): the body is `{"detail": [...]}` and each
  item is exactly `{type, loc, msg}`, the shape each service's OpenAPI `ValidationError`
  component lists. So no such 422 holds a submitted value as such. Before #1455 only auth
  (IAM-HASH-9 in `identity-and-access.md`) and config (OPS-CONFIG-30) did this; every
  other service echoed `input`, which for a missing field is the whole body: a secrets
  create without `name` returned the plaintext `data`, and a webhook registration its
  `secret`. Because `input` is dropped, a refused body holding a lone surrogate is a 422
  too: the echo of it was a 500, since Starlette cannot encode a surrogate as UTF-8. \
  Enforced in: `services/common/herd_common/validation_errors.py` (`render_validation_errors`, `validation_error_handler`, `restrict_validation_error_schema`, `install_validation_errors`, `RENDERED_KEYS`) \
  Pinned by: `services/common/tests/test_validation_errors.py` (`test_the_handler_keeps_type_loc_msg_and_drops_input_ctx_and_everything_else`, `test_render_takes_any_iterable_of_errors_and_an_error_without_a_loc`, `test_restrict_leaves_a_document_without_the_component_alone`, `test_install_registers_the_handler_for_request_validation_errors`, `test_install_makes_the_openapi_document_advertise_exactly_the_rendered_keys`, `test_an_installed_app_never_echoes_the_body`); `services/acl/tests/test_validation_errors.py` (`test_the_shared_handler_is_installed`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_a_refused_body_never_echoes_the_submitted_value`); `services/ai-orchestrator/tests/test_validation_errors.py` (`test_the_shared_handler_is_installed`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_a_refused_body_never_echoes_the_submitted_value`); `services/cabling/tests/test_validation_errors.py` (`test_the_shared_handler_is_installed`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_a_refused_body_never_echoes_the_submitted_value`); `services/execution/tests/test_validation_errors.py` (`test_the_shared_handler_is_installed`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_a_refused_body_never_echoes_the_submitted_value`); `services/integration/tests/test_validation_errors.py` (`test_the_shared_handler_is_installed`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_a_refused_body_never_echoes_the_submitted_value`); `services/inventory/tests/test_validation_errors.py` (`test_the_shared_handler_is_installed`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_a_refused_body_never_echoes_the_submitted_value`); `services/notifications/tests/test_validation_errors.py` (`test_the_shared_handler_is_installed`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_a_refused_body_never_echoes_the_submitted_value`); `services/reservations/tests/test_validation_errors.py` (`test_the_shared_handler_is_installed`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_a_refused_body_never_echoes_the_submitted_value`); `services/secrets/tests/test_validation_errors.py` (`test_the_shared_handler_is_installed`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_a_refused_body_never_echoes_the_submitted_value`); `services/user-profile/tests/test_validation_errors.py` (`test_the_shared_handler_is_installed`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_a_refused_body_never_echoes_the_submitted_value`); `services/auth/tests/test_validation_errors.py` (`test_the_handler_is_installed_for_request_validation_errors`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_every_rendered_error_has_exactly_the_advertised_keys`); `tests/integration/test_secrets_flow.py` (`test_a_refused_create_never_echoes_the_plaintext`)
- **OPS-VALID-2.** Every lone surrogate in a string in `loc` or `msg` is replaced with
  U+FFFD, so an error this handler renders always encodes as UTF-8. A constrained
  string (a length bound, a pattern) refuses a surrogate as `string_unicode` with a
  fixed message, but a plain `str` and the keys and values of a `dict[str, str]`
  accept one, so a key of a free-form mapping could carry one into `loc`. Since
  OPS-VALID-6 no JSON request body reaches the schema holding one in a service that
  installs the body check, so the replacement is defense in depth there; it is the rule in the
  config service, which installs its copy without the check. \
  Enforced in: `services/common/herd_common/validation_errors.py` (`_encodable`, `render_validation_errors`) \
  Pinned by: `services/common/tests/test_validation_errors.py` (`test_the_handler_replaces_a_lone_surrogate_in_loc_and_msg_and_keeps_integers`, `test_the_handler_keeps_honest_non_ascii_text_unchanged`)
- **OPS-VALID-3.** It is not a promise that no submitted text appears, by decision (the
  module docstring of `herd_common.validation_errors` records the limits). `loc` names
  the keys the caller sent where a value failed or a key was refused: an unknown key on
  an `extra="forbid"` body, and a key of a free-form mapping, such as a key inside a
  secret's `data` (never its value). `msg` is the validator's own text: pydantic's names
  the permitted values of an enum or literal, never the input, but quotes the character
  at fault in a UUID, an email's invalid character, and the tag of a discriminated
  union; three of the services' own validators quote input, none of them a
  secret-bearing field: inventory's dropdown default and options, integration's unknown
  event types, and user-profile's `page_sizes` key names. \
  Enforced in: `services/common/herd_common/validation_errors.py` (`render_validation_errors`) \
  Pinned by: `services/common/tests/test_validation_errors.py` (`test_an_installed_app_still_names_a_refused_key_in_loc`); `services/secrets/tests/test_validation_errors.py` (`test_loc_still_names_a_data_key_but_never_its_value_by_documented_limit`); `services/inventory/tests/test_validation_errors.py` (`test_msg_can_still_quote_a_dropdown_default_by_documented_limit`); `services/auth/tests/test_password_input_validation.py` (`test_msg_and_loc_can_still_quote_submitted_text`)
- **OPS-VALID-4.** Every service app installs the handler: each `app/main.py` passes
  every app it builds to `install_validation_errors` from `herd_common.validation_errors`
  in a module-level statement whose only other argument is the body limit,
  `max_body_bytes=settings.max_request_body_bytes` (OPS-VALID-9), which also installs
  the body check (OPS-VALID-6), except the config service, which installs its standalone
  copy because it must not import `herd_common`, passes
  `max_body_bytes=max_request_body_bytes()` from `app/request_limits.py`, and passes
  exactly `refuse_lone_surrogates=False`
  (by decision: it answers a lone surrogate in a password itself, OPS-CONFIG-8, and its
  settings save refuses one, OPS-CONFIG-31); the copy's code, docstrings aside, is
  identical to the shared module's. No module under a service's `app/` builds another
  FastAPI app, registers its own `RequestValidationError` handler, or replaces an app's
  `openapi`. The guard finds the services from the `services/` directory, so a new
  service is checked with no edit; its limits are in its module docstring. \
  Enforced in: `services/acl/app/main.py` (`install_validation_errors`); `services/ai-orchestrator/app/main.py` (`install_validation_errors`); `services/auth/app/main.py` (`install_validation_errors`); `services/cabling/app/main.py` (`install_validation_errors`); `services/execution/app/main.py` (`install_validation_errors`); `services/integration/app/main.py` (`install_validation_errors`); `services/inventory/app/main.py` (`install_validation_errors`); `services/notifications/app/main.py` (`install_validation_errors`); `services/reservations/app/main.py` (`install_validation_errors`); `services/secrets/app/main.py` (`install_validation_errors`); `services/user-profile/app/main.py` (`install_validation_errors`); `services/config/app/main.py` (`install_validation_errors`); `tests/unit/test_validation_errors_wiring.py` (`service_dirs`, `service_problems`, `install_problems`, `foreign_registrations`, `STANDALONE_COPY`, `BODY_CHECK_EXEMPT`) \
  Pinned by: `tests/unit/test_validation_errors_wiring.py` (`test_every_service_app_installs_the_shared_handler`, `test_no_other_module_builds_an_app_or_registers_another_handler`, `test_services_are_discovered_from_the_directory`, `test_fixture_mains_that_pass`, `test_fixture_mains_that_fail`, `test_config_must_install_its_copy_not_the_shared_module`, `test_config_passes_the_limit_its_environment_reader_returns`, `test_a_new_service_without_the_line_fails`, `test_only_an_exempt_service_may_opt_out_of_the_body_check`, `test_an_exempt_service_may_opt_out_only_with_exactly_that_keyword`, `test_only_config_may_opt_out_by_service_name`); `services/config/tests/test_validation_errors.py` (`test_the_code_is_identical_to_the_shared_module`, `test_the_code_comparison_sees_a_one_character_change`, `test_config_installs_its_copy_without_the_body_check`)

- **OPS-VALID-5.** A service's own validator never puts a submitted string into its
  error message as is; it quotes it with `repr` (or a list's `str`, which is the `repr`
  of each item), which writes a lone surrogate, and any control character, as its
  escape. Pydantic-core cannot build an error whose message holds a lone surrogate: a
  `ValueError` or `AssertionError` raised with one becomes a UnicodeEncodeError, not a
  validation error, so the handler never runs and the route answers 500. Before this
  rule, `POST /templates` on inventory with a dropdown default or option of `"Z\ud800"`
  was such a 500 (#1455 review); the message now reads `Default 'x' is not in options:
  'a', 'b'`, the options newly quoted. No guard scans for the rule; the module
  docstring of `herd_common.validation_errors` states it for validator authors. Since
  OPS-VALID-6 a request body holding a lone surrogate is refused before any validator
  runs, so through a route these three answer the body check's one `string_unicode`
  item at `["body"]`; the
  rule still holds for a validator run on any other data, and each one's `repr`
  quoting is pinned on the schema directly. \
  Enforced in: `services/inventory/app/schemas/template.py` (`validate_options_and_default`); `services/integration/app/schemas/webhook.py` (`_validate_events`); `services/user-profile/app/schemas/preferences.py` (`_validate_page_sizes`) \
  Pinned by: `services/common/tests/test_validation_errors.py` (`test_a_validator_message_holding_a_lone_surrogate_is_a_500_the_handler_cannot_see`, `test_a_validator_message_quoting_with_repr_is_a_clean_422`); `services/inventory/tests/test_validation_errors.py` (`test_a_lone_surrogate_the_dropdown_message_quotes_is_a_422_not_a_500`); `services/integration/tests/test_validation_errors.py` (`test_a_lone_surrogate_in_an_unknown_event_type_is_a_422_not_a_500`); `services/user-profile/tests/test_validation_errors.py` (`test_a_lone_surrogate_in_a_page_sizes_key_is_a_422_not_a_500`)

- **OPS-VALID-6.** Every service but config refuses a JSON request body that holds a
  lone surrogate (issues #1456, #1458, #1459): a plain `str` field, the keys and values
  of a `dict[str, str]`, and a value typed `Any` accept one, and every later step that
  must encode it as UTF-8 failed with a 500 (a JSON response, an httpx call to another
  service, a database write, a NATS payload). `install_validation_errors` adds
  `RefuseLoneSurrogates`, an ASGI middleware placed innermost. It looks only at a body
  FastAPI parses as JSON: content type `application/json` or an `application/*+json`
  subtype, decided with FastAPI's own header parsing; with `strict_content_type` on, as
  everywhere in HERD (a wiring guard fails when a service's source sets the option at all; it is an AST scan and does not see `setattr` or `**kwargs`), FastAPI does
  not parse a body that has no content type, so neither does the check. Any other body
  (multipart, a form, `text/plain`, octet-stream, or none) is passed through unread and
  unbuffered; a query string, path, urlencoded form, multipart field, header, and
  cookie cannot carry a lone surrogate anyway (each is percent-decoded with
  replacement, decoded strictly, or decoded as Latin-1). The first time a route reads a
  JSON body, the whole body is read and scanned as raw text, never parsed (OPS-VALID-8);
  if the scan finds a lone surrogate the read is refused with 422 and exactly one item,
  `{"detail": [{"type": "string_unicode", "loc": ["body"], "msg": "Input should be a
  valid string, unable to parse raw data as a unicode string"}]}` (138 bytes),
  pydantic's own type and message. By decision (round 4 of the #1456 review) the answer
  never names the field that holds the surrogate, and never holds the value; this holds
  for every route, so a field pydantic would refuse itself (a constrained string, which
  answered `string_unicode` at the field before) is answered at `["body"]` too, since
  the check runs first. Other rules that pin a surrogate answer point here. For a body
  that is valid JSON the scan refuses exactly when any member, also one a later
  duplicate key replaces, holds a lone surrogate once parsed; a valid surrogate pair
  written as two escapes is one code point and is accepted, as is all other text, NUL
  included. A body that is not valid JSON but holds a surrogate written as raw bytes, or
  an escape that would be one, is refused the same way instead of answered with the
  route's own JSON error (`json_invalid`); both are client errors. The check runs when
  the route reads its body, so an unknown route (404), a method not allowed (405), and a
  route that takes no body answer as before. Every route with a body reads it before its
  dependencies and its own validation run, so the refusal comes before authentication,
  before any role gate, and before the route's own checks of the body, to any caller
  with or without a token: the same order FastAPI uses for a body that is not JSON, and
  an answer that says nothing about the caller or any account. Other rules that state
  an order of checks point here for this exception. A JSON document a route parses
  itself from an uploaded file, a CSV cell, a stored secret, or config's settings save is
  checked by that code with `holds_lone_surrogate` on the parsed value (`inventory.md`,
  `topology.md`, OPS-SECRET-19, OPS-CONFIG-31). The only HERD route that reads a raw body
  itself, integration's test-stack webhook sink `POST /echo` (refused through the
  gateway), keeps only an event id from it and needs no check of its own. \
  Enforced in: `services/common/herd_common/validation_errors.py` (`RefuseLoneSurrogates`, `_parses_as_json`, `_raw_text_holds_a_lone_surrogate`, `LONE_SURROGATE_BODY_ERROR`, `install_validation_errors`, `STRING_UNICODE_MSG`); `tests/unit/test_validation_errors_wiring.py` (`strict_content_type_settings`) \
  Pinned by: `services/common/tests/test_validation_errors.py` (`test_the_raw_scan`, `test_the_message_is_pydantics_own_for_a_constrained_string`, `test_a_lone_surrogate_anywhere_in_a_json_body_is_the_one_item`, `test_the_answer_is_these_exact_bytes`, `test_every_json_content_type_is_scanned`, `test_a_body_fastapi_does_not_parse_as_json_is_not_scanned`, `test_a_body_not_parsed_as_json_is_handed_on_as_it_arrives_unread`, `test_without_the_check_those_bodies_reach_the_route`, `test_honest_text_is_accepted`, `test_a_body_that_is_not_json_but_holds_a_surrogate_escape_is_the_one_item`, `test_a_route_that_reads_no_body_and_an_unknown_route_are_unchanged`, `test_the_refusal_comes_before_a_dependency_as_a_malformed_body_does`, `test_a_multipart_body_is_passed_through_and_cannot_carry_a_lone_surrogate`, `test_a_query_path_header_cookie_and_urlencoded_form_cannot_carry_one`, `test_a_body_split_across_messages_is_checked_whole`, `test_a_read_after_the_response_started_is_not_refused`, `test_the_refusal_survives_a_base_http_middleware_in_either_order`, `test_install_adds_the_check_unless_told_not_to`); `tests/unit/test_validation_errors_wiring.py` (`test_no_service_turns_off_strict_content_type`, `test_the_strict_content_type_scan_both_ways`); `services/auth/tests/test_federated_identity_routes.py` (`test_a_lone_surrogate_in_a_subject_is_the_shared_422_before_the_role_gate`); `services/auth/tests/test_validation_errors.py` (`test_the_body_check_is_installed`, `test_a_lone_surrogate_anywhere_in_a_login_body_is_refused`); `services/acl/tests/test_validation_errors.py` (`test_the_body_check_is_installed`, `test_a_lone_surrogate_anywhere_in_a_body_is_refused`); `services/ai-orchestrator/tests/test_validation_errors.py` (`test_the_body_check_is_installed`, `test_a_lone_surrogate_anywhere_in_a_body_is_refused`); `services/cabling/tests/test_validation_errors.py` (`test_the_body_check_is_installed`, `test_a_lone_surrogate_anywhere_in_a_body_is_refused`); `services/execution/tests/test_validation_errors.py` (`test_the_body_check_is_installed`, `test_a_lone_surrogate_anywhere_in_a_body_is_refused`); `services/integration/tests/test_validation_errors.py` (`test_the_body_check_is_installed`, `test_a_lone_surrogate_anywhere_in_a_body_is_refused`); `services/inventory/tests/test_validation_errors.py` (`test_the_body_check_is_installed`, `test_a_lone_surrogate_anywhere_in_a_body_is_refused`); `services/notifications/tests/test_validation_errors.py` (`test_the_body_check_is_installed`, `test_a_lone_surrogate_anywhere_in_a_body_is_refused`); `services/reservations/tests/test_validation_errors.py` (`test_the_body_check_is_installed`, `test_a_lone_surrogate_anywhere_in_a_body_is_refused`); `services/secrets/tests/test_validation_errors.py` (`test_the_body_check_is_installed`, `test_a_lone_surrogate_anywhere_in_a_body_is_refused`); `services/user-profile/tests/test_validation_errors.py` (`test_the_body_check_is_installed`, `test_a_lone_surrogate_anywhere_in_a_body_is_refused`)
- **OPS-VALID-7.** A detail a route builds itself for a value outside a fixed set names
  the field and the allowed values, which are the service's own data, and never the
  submitted value: `Unknown <field>; allowed: <a>, <b>`, built by the ONE helper
  `unknown_value_detail` (issues #1458, #1459). An echo copied whatever a caller sent,
  of any length, into the answer, a proxy log, and a toast. Its users are reservations'
  `purpose_category` (RES-PURPOSE-1) and execution's `last_status` filter
  (OPS-HEALTH-4); execution's internal execute names its one allowed action in fixed text
  (CFG-EXEC-6). A detail may still quote an identifier the caller needs to see (a name in
  a 409, an id that was not found, a field key it sent); since OPS-VALID-6 such text can
  no longer hold a lone surrogate. \
  Enforced in: `services/common/herd_common/error_details.py` (`unknown_value_detail`) \
  Pinned by: `services/common/tests/test_error_details.py` (`test_the_detail_names_the_field_and_the_allowed_values_in_order`, `test_the_allowed_values_may_be_any_iterable`, `test_an_empty_allowed_set_still_names_the_field`)
- **OPS-VALID-8.** The check's whole cost is one scan of the raw bytes of a JSON body;
  it never parses one, so a body it refuses costs the scan alone, and the route never
  parses it. A body with no `\u` and no byte 0xED passes after two substring searches.
  Otherwise the scan replaces each escaped backslash pair (so every backslash left
  starts an escape) and lower-cases the text, at most two copies of the body made in C,
  then searches for a high-surrogate escape not followed by a low one (a search with a
  literal prefix) and, with none, counts low and high surrogate escapes: a low one is
  lone exactly when there are more lows than highs. A raw UTF-8 surrogate is one more
  search. Every pass runs in C; time is linear in the body's length and memory at most
  about two copies of the UTF-8 text, whatever its number of elements or escapes (a
  UTF-16 or UTF-32 body is decoded first, so the scan alone peaked at 4.0 times the
  body for a UTF-16 body holding a character outside the BMP). It was
  fuzzed against `json.loads` (2,600,000 bodies from two generators, zero mismatches on
  valid JSON: refused exactly when any member, also one a later duplicate key replaces,
  holds a lone surrogate). Measured through a FastAPI app whose route sits behind a
  dependency that answers 401, pinned to one core, against the same app without the
  check, at 1, 4, and 16 MB (observations, not a bound): a structural body refused for a
  trailing lone surrogate costs 0.01 to 0.10 times what the same request costs without
  the check, which parses it (chains of 900 nested lists 2.5 ms against 70 ms at 1 MB,
  21 ms against 1,445 ms and 16 MB of memory against 787 MB at 16 MB), and so does a
  structural body that is not JSON (0.02 to 0.07 times; a body that is not JSON and is
  made of escapes, such as repeated `\ud`, costs 17 to 33 times, about 7 ms per MB,
  because the parser stops at its first bad escape); a `text/plain` body costs the same as without
  the check. The scan's own worst case is a string made of escapes, which `json.loads`
  decodes at 1 to 3 ms per MB: escaped surrogate pairs, accepted, add 7.3 to 7.8 ms per
  MB, 4.9 to 7.6 times the request without the check (25 ms against 143 ms at 16 MB),
  the worst ratio measured; other escape runs add 0.1 to 8.4 ms per MB (1.0 to 5.6
  times). The check runs on the event loop, like FastAPI's own parse, so while it runs
  the service answers nothing else. Its cost grows with the body's length; what the
  service pays without it, the parse, grows with it too, and only a bound on the body's
  size limits either: since OPS-VALID-9 the scan never sees more than the limit. Before round 4 of
  the review the check parsed every body that was not multipart, `text/plain`
  included (a 16 MB chain cost 1,693 ms and 802 MB against 1.8 ms and 17 MB), and
  searched it for locations. \
  Enforced in: `services/common/herd_common/validation_errors.py` (`_raw_text_holds_a_lone_surrogate`, `_escapes_hold_a_lone_surrogate`, `_HIGH_NOT_PAIRED`, `_LOW_ESCAPES`, `_HIGH_ESCAPES`, `holds_lone_surrogate`) \
  Pinned by: `services/common/tests/test_validation_errors.py` (`test_a_structural_body_costs_a_small_part_of_its_parse`, `test_an_escape_heavy_body_costs_linear_work_in_two_copies`, `test_a_utf16_body_costs_its_decode_and_the_escape_passes`, `test_a_body_with_no_surrogate_marker_is_passed_after_two_searches`, `test_through_an_app_a_refused_structural_body_costs_less_than_without_the_check`, `test_holds_lone_surrogate_costs_about_one_serialization`, `test_holds_lone_surrogate`, `test_holds_lone_surrogate_on_a_value_too_deep_to_serialize`, `test_holds_lone_surrogate_answers_at_every_depth_where_serializing_stops`, `test_the_walk_finds_a_lone_surrogate_wherever_it_sits`); `services/inventory/tests/test_lone_surrogate_cost.py` (`test_a_deep_and_wide_json_import_file_costs_about_one_parse`, `test_a_deep_and_wide_csv_json_cell_costs_about_one_parse`); `services/cabling/tests/test_lone_surrogate_cost.py` (`test_a_deep_and_wide_json_import_file_costs_about_one_parse`); `services/secrets/tests/test_lone_surrogate_cost.py` (`test_deserializing_deep_and_wide_data_costs_about_one_parse`); `services/config/tests/test_lone_surrogate_cost.py` (`test_the_save_check_on_deep_and_wide_values_costs_about_one_parse`)

- **OPS-VALID-9.** Every service, config included, refuses a request body larger than
  its route's limit with 413 (issue #1466). Before this rule nothing bounded a body:
  the gateway has no body limit, uvicorn has none, and FastAPI reads and parses a whole
  JSON body before a route's dependencies run, so a client with no token made acl parse
  a 9.8 MB list (58 MB of memory, 0.23 s of the event loop) before its 401.
  `install_validation_errors` adds `LimitRequestBody`, a pure ASGI middleware, just
  outside `RefuseLoneSurrogates` (in config, which installs without that check, it is
  the innermost middleware), with the service's `MAX_REQUEST_BODY_BYTES`, default
  262144 (256 KiB since issue #1484; 4194304 before it, when every route took what a
  canvas needs, so every unauthenticated route parsed up to 4 MiB): the Settings
  field `max_request_body_bytes` of `HerdBaseSettings`, or
  in config, which has no Settings model, `app/request_limits.py`. Both read the value
  with `max_body_bytes_from_text`: ASCII decimal digits, surrounding whitespace
  ignored, at least `MIN_MAX_REQUEST_BODY_BYTES` (65536); a sign, a decimal point, an
  exponent, or an underscore is refused. A service refuses to start on a value it
  refuses (a number in `config.json` is held to the same floor); config logs a warning
  and uses the default instead, as it does for its login limits, and reads only its
  environment, so a key written into `config.json` by hand does not reach it. The
  limit is judged at the first read of the body, after routing. A `Content-Length`
  declaring more than the limit is refused before one byte of the body is read; the
  digits are compared exactly, whatever their number. Otherwise each `http.request`
  message is counted as it is handed on, unchanged, and the read that takes the count
  past the limit is refused instead of handed on, so a chunked body, or one longer than
  its `Content-Length`, never reaches the route past the limit. A body of exactly the
  limit is accepted. A `Content-Length` that is not a whole number (empty, negative,
  signed, decimal, text) declares nothing, and the count alone bounds that body; when
  there are several, each is judged. The answer is `{"detail": [{"type":
  "body_too_large", "loc": ["body"], "msg": "Request body is larger than <limit>
  bytes"}]}`: the one-item shape of OPS-VALID-6's refusal, naming the limit and never
  anything of the body. It does not close the connection (the first version did, and a
  client still writing its body, httpx or the gateway, then met a connection reset
  instead of the 413). What is left of the body is read and discarded by uvicorn, in
  both its h11 and its httptools protocol, which drop body data that arrives once the
  response is complete, and the connection then serves the next request. So memory and
  parse work stay bounded (refusing a 64 MiB chunked body at a 4 MiB limit peaked at 5.8 MiB of Python
  allocations in the process, client included, the same as for 16 MiB), but the bytes
  still cross the network and cost the reading: this check bounds memory and parsing,
  not bandwidth. Every route with a body (JSON or a form) reads it before its
  dependencies, so the refusal comes before authentication and any role gate, to any
  caller with or without a token, and the surrogate check reads through the limit, so a
  body over it is refused before it is scanned or parsed. A route that never reads its
  body, an unknown route (404), and a method not allowed (405) answer as before, and the
  route reads nothing of the body, with one exception, a known limit: a route that
  answers with a streaming response without reading its body. Starlette's disconnect
  listener then reads the body. Nothing is refused once the response has started, and
  because the listener's first read can come while that response's start is still
  scheduled, the check yields to the event loop once before it refuses: if the response
  has started by then, the read answers `http.disconnect` instead, as does every read
  after it, which the listener takes as the client leaving. In a HERD service, built
  with the request logger (a BaseHTTPMiddleware) around the app, the start is still
  held in the logger's stream at that point, so: a body whose `Content-Length` is over
  the limit is refused, the response never starts, and Starlette raises `RuntimeError:
  No response returned.`, a 500 to the client (or a reset when the server cannot send
  it); a chunked body is read until the count passes the limit after the start, and the
  stream is cut short. In both cases nothing of the body reaches the route and no byte
  past the limit is handed on, but the route does not answer as before. So a route that
  streams takes its body as a parameter, which FastAPI reads before the route runs, or
  is listed by decision, with a reason, in the wiring guard's `STREAMING_WITHOUT_BODY`
  (none is; issue #1483 chose this guard over changing the limit). The guard finds a
  streaming route (a class named `StreamingResponse` or `EventSourceResponse` in the
  MRO of its `response_class`, of its endpoint's return annotation, or of a call its
  endpoint returns, directly or through a local name assigned once) in every built app
  and fails on one with no body parameter that is not listed; it does not see a stream
  built in another function, returned from a dependency, or sent through the ASGI
  `send`. No HERD route is affected: the one streaming route, the reservation
  assistant, takes its JSON body as a parameter. A client that sends `Expect: 100-continue` with a `Content-Length` over
  the limit gets the 413 without a `100 Continue`, since the check refuses before the
  first read that would send it; such a client must not send the body, and the server
  then waits for that body on the connection, so a client that reused the connection
  for its next request would have that request read and discarded as the refused
  body. HTTP clients close such a connection instead of reusing it, so this is a
  limit, not a defect. A websocket and the lifespan pass through untouched. Each refusal logs one
  INFO line (`action` `request_body_too_large`, the limit, and `declared` or
  `received`), never any of the body. The one raw read of a body in HERD, integration's
  test-stack webhook sink `POST /echo`, takes the default. \
  Enforced in: `services/common/herd_common/validation_errors.py` (`LimitRequestBody`, `declares_more_than`, `route_body_limit`, `body_too_large_error`, `BODY_TOO_LARGE_TYPE`, `DEFAULT_MAX_REQUEST_BODY_BYTES`, `MIN_MAX_REQUEST_BODY_BYTES`, `max_body_bytes_from_text`, `install_validation_errors`, `_log_refusal`); `services/common/herd_common/base_settings.py` (`HerdBaseSettings`, `MAX_REQUEST_BODY_BYTES_RULE`); `services/config/app/request_limits.py` (`max_request_body_bytes`); `tests/unit/test_request_body_limit_wiring.py` (`built_app`, `MIDDLEWARE`, `streaming_reasons`, `STREAMING_WITHOUT_BODY`) \
  Pinned by: `services/common/tests/test_request_body_limit.py` (`test_declares_more_than`, `test_declares_more_than_is_exact_for_any_limit`, `test_the_one_item_names_the_limit_and_nothing_else`, `test_the_default_and_the_allowances_are_pinned`, `test_the_setting_is_read_as_decimal_digits_at_least_the_floor`, `test_a_declared_length_over_the_limit_is_refused_before_anything_is_read`, `test_a_body_of_exactly_the_limit_is_handed_on`, `test_a_chunked_body_is_refused_at_the_read_that_crosses_the_limit`, `test_a_body_longer_than_its_content_length_is_refused_by_the_count`, `test_an_invalid_content_length_leaves_the_count_to_bound_the_body`, `test_after_the_response_started_nothing_is_refused_and_the_reading_stops`, `test_after_the_response_started_a_declared_length_is_not_refused`, `test_a_read_racing_a_response_start_is_not_refused`, `test_a_streaming_route_that_never_reads_its_body_answers_with_no_middleware_around`, `test_known_limit_a_streaming_route_that_never_reads_its_body_fails_behind_the_logger`, `test_known_limit_the_same_route_with_a_chunked_body_over_the_limit_is_cut_short`, `test_a_disconnect_and_later_reads_pass_through`, `test_a_websocket_or_lifespan_scope_is_passed_through_untouched`, `test_a_request_whose_body_is_never_read_judges_nothing`, `test_a_refusal_logs_the_limit_and_the_reason_never_the_body`, `test_the_refusal_is_these_exact_bytes`, `test_over_the_limit_is_413_before_authentication`, `test_a_body_over_the_limit_is_never_parsed`, `test_a_body_over_the_limit_is_never_scanned_for_a_lone_surrogate`, `test_a_chunked_body_over_the_limit_is_refused_before_the_surrogate_check_buffers_it`, `test_a_chunked_body_over_the_limit_is_413_through_the_app`, `test_every_content_type_is_bounded`, `test_a_route_that_reads_no_body_an_unknown_route_and_a_stream_are_unchanged`, `test_the_limit_holds_without_the_surrogate_check`, `test_install_puts_the_limit_just_outside_the_surrogate_check`, `test_install_refuses_a_limit_that_is_not_a_positive_int`, `test_install_requires_the_limit`, `test_the_refusal_survives_a_base_http_middleware_in_either_order`); `services/common/tests/test_request_body_limit_socket.py` (`test_every_refusal_reaches_the_client_and_the_connection_serves_the_next_request`, `test_a_body_at_the_limit_still_reaches_the_route`, `test_refusing_a_64_mib_chunked_body_holds_no_more_than_the_limit`); `services/common/tests/test_base_settings.py` (`test_the_body_limit_defaults_to_256_kibibytes`, `test_the_body_limit_reads_decimal_digits_from_env_and_numbers_from_the_file`, `test_the_body_limit_refuses_what_config_also_refuses`, `test_the_body_limit_floor_holds_for_a_number_in_the_config_file`); `services/common/tests/test_validation_errors.py` (`test_install_adds_the_check_unless_told_not_to`); `services/acl/tests/test_request_body_limit.py` (`test_the_body_limit_is_installed_just_outside_the_body_check`, `test_a_body_at_the_limit_is_parsed_and_one_over_it_is_413_unparsed`, `test_a_chunked_body_over_the_limit_is_413`, `test_a_lone_surrogate_over_the_limit_is_the_413_not_the_surrogate_422`, `test_without_credentials_the_limit_answers_before_authentication`); `services/ai-orchestrator/tests/test_request_body_limit.py` (`test_the_body_limit_is_installed_just_outside_the_body_check`, `test_a_body_at_the_limit_is_parsed_and_one_over_it_is_413_unparsed`, `test_a_chunked_body_over_the_limit_is_413`, `test_a_lone_surrogate_over_the_limit_is_the_413_not_the_surrogate_422`, `test_without_credentials_the_limit_answers_before_authentication`); `services/auth/tests/test_request_body_limit.py` (`test_the_body_limit_is_installed_just_outside_the_body_check`, `test_a_body_at_the_limit_is_parsed_and_one_over_it_is_413_unparsed`, `test_a_chunked_body_over_the_limit_is_413`, `test_a_lone_surrogate_over_the_limit_is_the_413_not_the_surrogate_422`, `test_without_credentials_the_limit_answers_before_authentication`); `services/cabling/tests/test_request_body_limit.py` (`test_the_body_limit_is_installed_just_outside_the_body_check`, `test_a_body_at_the_limit_is_parsed_and_one_over_it_is_413_unparsed`, `test_a_chunked_body_over_the_limit_is_413`, `test_a_lone_surrogate_over_the_limit_is_the_413_not_the_surrogate_422`, `test_without_credentials_the_limit_answers_before_authentication`); `services/execution/tests/test_request_body_limit.py` (`test_the_body_limit_is_installed_just_outside_the_body_check`, `test_a_body_at_the_limit_is_parsed_and_one_over_it_is_413_unparsed`, `test_a_chunked_body_over_the_limit_is_413`, `test_a_lone_surrogate_over_the_limit_is_the_413_not_the_surrogate_422`, `test_without_credentials_the_limit_answers_before_authentication`); `services/integration/tests/test_request_body_limit.py` (`test_the_body_limit_is_installed_just_outside_the_body_check`, `test_a_body_at_the_limit_is_parsed_and_one_over_it_is_413_unparsed`, `test_a_chunked_body_over_the_limit_is_413`, `test_a_lone_surrogate_over_the_limit_is_the_413_not_the_surrogate_422`, `test_without_credentials_the_limit_answers_before_authentication`); `services/inventory/tests/test_request_body_limit.py` (`test_the_body_limit_is_installed_just_outside_the_body_check`, `test_a_body_at_the_limit_is_parsed_and_one_over_it_is_413_unparsed`, `test_a_chunked_body_over_the_limit_is_413`, `test_a_lone_surrogate_over_the_limit_is_the_413_not_the_surrogate_422`, `test_without_credentials_the_limit_answers_before_authentication`); `services/notifications/tests/test_request_body_limit.py` (`test_the_body_limit_is_installed_just_outside_the_body_check`, `test_a_body_at_the_limit_is_parsed_and_one_over_it_is_413_unparsed`, `test_a_chunked_body_over_the_limit_is_413`, `test_a_lone_surrogate_over_the_limit_is_the_413_not_the_surrogate_422`, `test_without_credentials_the_limit_answers_before_authentication`); `services/reservations/tests/test_request_body_limit.py` (`test_the_body_limit_is_installed_just_outside_the_body_check`, `test_a_body_at_the_limit_is_parsed_and_one_over_it_is_413_unparsed`, `test_a_chunked_body_over_the_limit_is_413`, `test_a_lone_surrogate_over_the_limit_is_the_413_not_the_surrogate_422`, `test_without_credentials_the_limit_answers_before_authentication`); `services/secrets/tests/test_request_body_limit.py` (`test_the_body_limit_is_installed_just_outside_the_body_check`, `test_a_body_at_the_limit_is_parsed_and_one_over_it_is_413_unparsed`, `test_a_chunked_body_over_the_limit_is_413`, `test_a_lone_surrogate_over_the_limit_is_the_413_not_the_surrogate_422`, `test_without_credentials_the_limit_answers_before_authentication`); `services/user-profile/tests/test_request_body_limit.py` (`test_the_body_limit_is_installed_just_outside_the_body_check`, `test_a_body_at_the_limit_is_parsed_and_one_over_it_is_413_unparsed`, `test_a_chunked_body_over_the_limit_is_413`, `test_a_lone_surrogate_over_the_limit_is_the_413_not_the_surrogate_422`, `test_without_credentials_the_limit_answers_before_authentication`); `services/config/tests/test_request_body_limit.py` (`test_the_body_limit_is_installed_innermost_without_the_surrogate_check`, `test_a_body_at_the_limit_is_parsed_and_one_over_it_is_413_unparsed`, `test_a_chunked_body_over_the_limit_is_413`, `test_without_a_session_the_limit_answers_before_the_session_check`, `test_the_reader_takes_decimal_digits_at_least_the_floor`, `test_a_value_the_services_refuse_is_the_default_with_a_warning`, `test_the_reader_is_the_copy_of_the_shared_reading`); `tests/unit/test_request_body_limit_wiring.py` (`test_every_service_is_found`, `test_the_installed_middleware_is_exactly_the_declared_list`, `test_the_middleware_table_names_every_service`, `test_the_limit_is_the_services_setting`, `test_compose_passes_the_setting_with_the_shared_default`, `test_every_streaming_route_reads_its_body_first_or_is_listed`, `test_the_streaming_exemptions_name_only_existing_services_with_reasons`, `test_the_scan_sees_the_one_streaming_route_herd_has`, `test_a_streaming_route_with_no_body_parameter_is_flagged`, `test_an_honest_route_is_not_flagged`, `test_a_flagged_route_passes_only_while_it_is_listed`); `tests/integration/test_request_body_limit.py` (`test_a_body_over_the_limit_is_413_through_the_gateway`, `test_a_chunked_body_over_the_limit_is_413_through_the_gateway`, `test_a_body_at_the_limit_reaches_the_parser_through_the_gateway`, `test_the_connection_serves_a_request_after_each_refusal`)
- **OPS-VALID-10.** A route whose body may hold more than the default declares it: its
  endpoint is marked with `extends_body_limit(extra_bytes)`, the ONE way to raise a
  route's limit, and its limit is `MAX_REQUEST_BODY_BYTES + extra_bytes()`, where
  `extra_bytes` is read at each request. The extra bytes add to the setting, so an
  operator who raises `MAX_REQUEST_BODY_BYTES` raises every marked route by as much (a
  large-JSON route takes the setting plus 4 MiB, never less than either). It is used
  for four reasons only. An upload route adds the files it bounds itself, read from
  the route's own setting so the two cannot drift, and the default covers the form's
  other fields. A route that legitimately takes a large JSON body adds
  `LARGE_JSON_BODY_BYTES` (4194304, issue #1484): a canvas, a device configuration, an
  AI commit that builds a canvas, and a bulk connection create, the routes whose
  largest legitimate body was measured over the default (or has no bound in its schema
  and can pass it in honest use). A route another HERD service forwards a body to adds
  `FORWARD_ENVELOPE_BYTES` (262144), what the sender adds to the body it admitted
  (OPS-VALID-12), on top of `LARGE_JSON_BODY_BYTES` when the sender admitted that body
  through a large-JSON route. A bounded internal route whose largest body is over the
  default but far under 4 MiB adds exactly that body, the `schema_body_estimate` of its
  own schema, so the body passes at any setting and nothing more is added; the guard's
  `SIZED_JSON_ROUTES` names each one with its bytes and fails when they are not the
  estimate. Every route that takes a form (a `File` or `Form`
  parameter) carries the mark unless it is named, with a reason, in the guard's
  `FORM_EXEMPT` (none is: no HERD route takes a small form). A guard builds every
  service's app and fails on an unmarked form route, on a marked route outside this
  table or a row whose route is not marked, on extra bytes that are not the sum of the
  route's rows or do not follow its setting, and on a JSON route whose schema admits a
  body over the shipped default without a mark. That estimate (`schema_body_estimate`,
  read from the OpenAPI document) is an upper bound on the compact body a standard
  encoder writes, assuming canonical UUIDs and timestamps, 6 bytes a character of a
  free string, and 24 a number; it does not count whitespace a client adds. A schema
  that bounds nothing (a free-form mapping, a model that keeps extra keys, a string
  or list with no bound) has no estimate, and the guard fails on such an unmarked
  route unless its `UNBOUNDED_AT_THE_DEFAULT` table names it or it is measured, as below. The routes,
  with the default totals:

  | Route | Service | Extra bytes | Limit with the defaults |
  |---|---|---|---|
  | `POST /drivers`, `PUT /drivers/{driver_id}/file` | inventory | `DRIVER_MAX_SIZE_BYTES` (10485760) | 10747904 |
  | `POST /devices/import`, `POST /templates/import`, `POST /import/rehearsal` | inventory | `IMPORT_UPLOAD_BYTES`, 10485760 fixed in `app/routers/bulk.py`; `_read_capped` applies the same number to the file itself (INV-BULK-23) | 10747904 |
  | `POST /topologies/import` | cabling | `IMPORT_UPLOAD_BYTES`, 10485760 fixed in `app/routes/bulk.py`; `_read_capped` applies the same number to the file itself (TOPO-BULK-20) | 10747904 |
  | `POST /generate` | ai-orchestrator | `UPLOAD_MAX_FILES` times `UPLOAD_MAX_FILE_BYTES` (5 times 5242880), the aggregate `_read_uploads` enforces | 26476544 |
  | `POST /admin/plans/table`, `POST /admin/plans/table/columns` | ai-orchestrator | `TABLE_MAX_BYTES`, 1048576 fixed in `app/services/device_plan_table.py`; `the_table` applies the same number to the file itself (AI-TABLE-3) | 1310720 |
  | `POST /internal/validate-package` | execution | the base64 length of `VALIDATE_PACKAGE_MAX_BYTES` (13981016 for 10485760), the JSON `package_b64` the validator decodes | 14243160 |
  | `PUT /topologies/{topology_id}`, `POST /templates`, `PUT /templates/{template_id}` | cabling | `LARGE_JSON_BODY_BYTES`: a canvas. In the shape the topology editor's Save sends (UUID node and edge ids, the seven persisted device keys plus `label` and `topologyType`, React Flow's `measured`, `selected`, and `dragging`, and each link's port ids, port names, `portsCabled`, `pathValid`, and `pathHopCount`) a device node is about 520 bytes and a link about 460: 1,000 devices and 4,000 links are 2361613 bytes, a 250-device reservation's canvas with 1,000 links is 590443, already over the default, and this limit holds 1,887 devices with four links each (1,776 within the 4 MiB allowance alone) | 4456448 |
  | `POST /internal/forks` | cabling | `LARGE_JSON_BODY_BYTES`: up to 250 device ids, and for each of up to 50 instances an id and two names of up to 255 characters, under 130 KB in all | 4456448 |
  | `POST /connections/bulk` | cabling | `LARGE_JSON_BODY_BYTES`: 200 items at the schema's bounds, 2,745 bytes each of ASCII text, 549211 bytes in all (3109211 at the guard's 6 bytes a character) | 4456448 |
  | `PUT /{reservation_id}/fork/canvas`, `POST /{reservation_id}/fork/save` | reservations | `LARGE_JSON_BODY_BYTES`: the fork's canvas | 4456448 |
  | `POST /commit` | ai-orchestrator | `LARGE_JSON_BODY_BYTES`: a whole topology's devices with their configurations, links, and elements, from which the commit builds a canvas (no bound in its schema) | 4456448 |
  | `POST /devices/{device_id}/config-versions` | inventory | `LARGE_JSON_BODY_BYTES`: a device configuration (no bound in its schema), which may be a whole running configuration | 4456448 |
  | `PUT /internal/forks/{reservation_id}/canvas`, `POST /internal/forks/{reservation_id}/save` | cabling | `LARGE_JSON_BODY_BYTES` plus `FORWARD_ENVELOPE_BYTES`: the fork canvas reservations admitted | 4718592 |
  | `POST /execute`, `POST /execute/internal` | execution | `LARGE_JSON_BODY_BYTES` plus `FORWARD_ENVELOPE_BYTES`: a configuration inventory's config-versions route or ai-orchestrator's commit admitted | 4718592 |
  | `POST /internal/wiring/unreleased-ports` | execution | `UNRELEASED_PORTS_BODY_BYTES` (318611), its largest body: 200 entries of a UUID and a port of up to 255 characters at the guard's 6 bytes a character, 1592 bytes each, plus 199 commas and the 12 bytes around them | 580755 |
  | `POST /` | reservations | `FORWARD_ENVELOPE_BYTES` | 524288 |
  | `PATCH /preferences` | user-profile | `FORWARD_ENVELOPE_BYTES` | 524288 |

  The routes measured to fit the default stay unmarked: `POST /pathfind/batch`
  (cabling), whose largest body, 2,000 pairs of two device ids, is 236011 bytes as
  compact JSON (244011 with Python's default separators, 288019 indented by two
  spaces, so a pretty-printing client near the bound gets the 413); and user-profile's `PUT /preferences` and `PATCH /preferences`, whose
  largest is 139319 bytes (two blobs at their 64 KiB cap as the validator serializes
  them, and 200 page sizes under 32-character keys; the schema does not bound a page
  size key's length). Every other unmarked JSON route whose schema bounds nothing
  stays at the default by decision, and the guard's `UNBOUNDED_AT_THE_DEFAULT` table
  is that decision: it names each such route with why its legitimate body is small
  (among them inventory's device and template create and update, whose `field_data`
  and field sections are a form's values, and the secrets create and update, where
  256 KiB holds a full public CA bundle in PEM), and the guard fails on an unmarked
  route with no bound that the table does not name and on a row whose route is gone,
  marked, or bounded now. Raising `MAX_REQUEST_BODY_BYTES` is the remedy for a larger
  body. Where an upload route bounds its files itself (every
  upload row but the imports and the two of a device plan's table), a file just over that bound still gets the route's own
  answer, its status and wording, since the body that holds it is under the route's
  limit; a body past the files and the default is the 413 naming the route's limit.
  The routes that take the envelope are also called from outside HERD (the browser,
  the facade's callers), so the envelope raises what any caller may send them by 256
  KiB. A large-JSON route parses up to its limit before authentication runs, like any
  route; so the default bounds what an unauthenticated caller can make every other
  route parse. An operator who set `MAX_REQUEST_BODY_BYTES=4194304` explicitly keeps 4 MiB on every route, gaining nothing, and the large-JSON routes then take 8 MiB and the routes they forward to 8.25 MiB; remove an explicit 4194304 to take the new default. \
  Enforced in: `services/common/herd_common/validation_errors.py` (`extends_body_limit`, `route_body_limit`, `EXTRA_BODY_BYTES_ATTRIBUTE`, `FORWARD_ENVELOPE_BYTES`, `LARGE_JSON_BODY_BYTES`); `services/cabling/app/routes/topologies.py` (`update_topology`); `services/cabling/app/routes/templates.py` (`create_template`, `update_template`); `services/cabling/app/routes/connections.py` (`create_connections_bulk_endpoint`); `services/ai-orchestrator/app/routes/commit.py` (`commit`); `services/inventory/app/routers/device_configs.py` (`create_config_version`); `services/inventory/app/routers/drivers.py` (`create_new_driver`, `replace_driver_file_endpoint`); `services/inventory/app/routers/bulk.py` (`IMPORT_UPLOAD_BYTES`, `import_devices_endpoint`, `import_templates_endpoint`); `services/cabling/app/routes/bulk.py` (`IMPORT_UPLOAD_BYTES`, `import_topologies_endpoint`); `services/ai-orchestrator/app/routes/generate.py` (`generate`); `services/ai-orchestrator/app/routes/device_plan_tables.py` (`draft_plan_from_table`, `read_table_columns`); `services/execution/app/routers/validation.py` (`base64_length`, `validate_package_endpoint`); `services/cabling/app/routes/forks.py` (`update_fork_canvas_internal`, `save_fork_internal`); `services/execution/app/routers/executions.py` (`manual_execute`, `internal_execute`, `UNRELEASED_PORTS_BODY_BYTES`, `internal_unreleased_ports`); `services/reservations/app/routers/reservations.py` (`create_new_reservation`, `update_reservation_fork_canvas`, `save_reservation_fork`); `services/user-profile/app/routers/preferences.py` (`patch_preferences_endpoint`); `tests/unit/test_request_body_limit_wiring.py` (`UPLOAD_ROUTES`, `JSON_UPLOAD_ROUTES`, `LARGE_JSON_ROUTES`, `SIZED_JSON_ROUTES`, `sized_route_problems`, `FORWARD_ROUTES`, `FORM_EXEMPT`, `MEASURED_UNDER_THE_DEFAULT`, `UNBOUNDED_AT_THE_DEFAULT`, `marked_route_problems`, `schema_body_estimate`, `unbounded_problems`) \
  Pinned by: `services/common/tests/test_request_body_limit.py` (`test_route_body_limit`, `test_route_body_limit_of_a_large_json_route_adds_the_allowance_to_any_setting`, `test_extends_body_limit_returns_the_endpoint_unchanged`, `test_a_marked_route_takes_its_own_limit`, `test_an_upload_route_takes_its_own_limit_and_another_form_does_not`); `services/inventory/tests/test_request_body_limit.py` (`test_an_upload_route_takes_its_own_limit`, `test_the_upload_routes_follow_the_driver_setting_and_the_import_bound`, `test_a_large_json_route_takes_the_allowance`, `test_the_larger_routes_are_exactly_the_uploads_and_the_config_version_create`); `services/reservations/tests/test_request_body_limit.py` (`test_a_large_json_route_takes_the_allowance`); `services/user-profile/tests/test_request_body_limit.py` (`test_the_largest_preferences_body_fits_the_default_and_is_valid`); `services/common/tests/test_request_body_limit_socket.py` (`test_a_large_json_route_refuses_one_byte_over_its_own_limit_and_keeps_the_connection`, `test_a_body_at_a_large_json_routes_limit_reaches_it`); `services/cabling/tests/test_request_body_limit.py` (`test_the_import_route_takes_its_own_limit`, `test_the_larger_routes_are_exactly_the_import_the_large_json_routes_and_the_fork_forwards`, `test_a_large_json_route_takes_the_allowance`, `test_a_generated_large_canvas_is_over_the_default_and_under_the_allowance`, `test_the_largest_pathfind_batch_fits_the_default_and_is_not_marked`, `test_the_largest_bulk_connection_create_is_over_the_default`); `services/ai-orchestrator/tests/test_request_body_limit.py` (`test_the_generate_route_takes_its_own_limit`, `test_the_larger_routes_are_exactly_the_uploads_and_commit`, `test_a_large_json_route_takes_the_allowance`); `services/execution/tests/test_request_body_limit.py` (`test_base64_length_is_the_padded_length`, `test_the_package_validator_takes_its_own_limit`, `test_the_unreleased_ports_route_takes_its_largest_body_and_no_more`); `services/cabling/tests/test_request_body_limit.py` (`test_a_forwarded_body_up_to_the_envelope_is_parsed_and_one_byte_more_is_413`); `services/execution/tests/test_request_body_limit.py` (`test_a_forwarded_body_up_to_the_envelope_is_parsed_and_one_byte_more_is_413`); `services/reservations/tests/test_request_body_limit.py` (`test_a_forwarded_body_up_to_the_envelope_is_parsed_and_one_byte_more_is_413`); `services/user-profile/tests/test_request_body_limit.py` (`test_a_forwarded_body_up_to_the_envelope_is_parsed_and_one_byte_more_is_413`); `tests/unit/test_request_body_limit_wiring.py` (`test_every_marked_route_is_in_the_tables_and_every_form_is_marked`, `test_the_mark_check_fails_both_ways`, `test_each_sized_route_adds_exactly_its_largest_body`, `test_the_sized_route_check_fails_both_ways`, `test_the_route_tables_name_only_existing_services_and_routes`, `test_each_measured_route_fits_the_default_and_is_not_a_large_json_route`, `test_every_bounded_json_route_over_the_default_is_marked`, `test_the_estimate_matches_each_bounded_measure`, `test_schema_body_estimate`, `test_the_estimate_is_the_compact_json_of_the_largest_body`, `test_every_unbounded_unmarked_json_route_is_listed_with_a_reason`, `test_the_unbounded_table_names_existing_services_with_reasons`, `test_the_unbounded_check_fails_both_ways`, `test_the_specification_names_every_marked_route`); `tests/integration/test_request_body_limit.py` (`test_a_canvas_save_at_the_large_json_limit_succeeds_and_one_byte_more_is_413`, `test_a_large_json_route_reads_a_body_over_the_default_to_authentication`, `test_a_fork_canvas_over_the_default_is_saved_through_reservations_to_cabling`)
- **OPS-VALID-11.** The limit's cost is constant per message, on the event loop like
  everything else in the request: per request two small closures; at the first read
  one pass over the headers and the route lookup; per `http.request` message one
  addition and one comparison; one extra pass of the event loop before a refusal. It
  never copies, joins, or scans the body: the messages it hands on are the ones it
  received. Measured pinned to one core through an ASGI client against the same app
  without it (observations, not a bound): 4.9 microseconds more per small JSON request
  (1.02 times), 20 more for a 1 MB body in one message, 84 more for a 1 MB body in 256
  messages (about 0.3 a message). A declared body over the limit costs no read by the
  app: a 9 MB structural body to a route behind a 401 dependency costs 0.4 ms refused
  against 300 ms parsed. A chunked body over the limit costs the app reading up to the
  limit and one message past it; after the 413 the server still reads and discards the
  rest (OPS-VALID-9), which over loopback cost about 0.09 s of CPU for 64 MiB. \
  Enforced in: `services/common/herd_common/validation_errors.py` (`LimitRequestBody`) \
  Pinned by: `services/common/tests/test_request_body_limit.py` (`test_messages_are_handed_on_as_received_never_copied_or_joined`, `test_handing_on_a_body_allocates_nothing_that_grows_with_it`, `test_the_cost_per_message_does_not_grow_with_its_size`, `test_through_an_app_an_over_limit_body_costs_less_than_parsing_it`); `services/common/tests/test_request_body_limit_socket.py` (`test_refusing_a_64_mib_chunked_body_holds_no_more_than_the_limit`)
- **OPS-VALID-12.** A body one HERD service admitted is not refused for its size by the
  service it forwards it to, by decision of the #1466 review. Every outbound call that
  sends a body (50 call sites in `app/` and `herd_common`, found by a source scan) is
  classified in the guard's `FORWARDS` table, and a new one fails the guard until it
  is. The scan finds a call with a `json=` or non-`None` `json_body=` keyword; an
  httpx method, `client.request`, `client.stream`, `client.build_request`, or
  `httpx.Request` with a body keyword or a `**` splat; and a call to one of HERD's own
  forwarders (`call_service`, `_cabling_fork_call`, `_cabling_canvas_write`,
  `_execution_wiring_call`, the facade's `_forward`) with a body by keyword or by position. Each call site is keyed
  by its function and its receiver (the method and the URL or path as written, with an
  ordinal for a repeat), never by its line, so a second body call in a classified
  function fails until it is classified and moving a call does not. It does not see a
  body sent through a forwarder not yet named in the guard, a client method of another
  name or a non-httpx client, or a call made through `getattr` or a function held
  under another name; the receiver in a key is the text the code wrote, not the URL it
  resolves to. Each forward that takes the envelope names its source, the route that
  admitted what travels (or none, when the sender builds a body of the receiver's own
  schema from fields it bounded), and the receiver must add at least what its source
  adds plus `FORWARD_ENVELOPE_BYTES`, so a body a large-JSON route admitted is
  forwarded to a route with the large-JSON allowance plus the envelope (issue #1484):

  | Sender | Receiver | What travels | How it fits |
  |---|---|---|---|
  | reservations fork canvas PUT and fork save | cabling `PUT /internal/forks/{reservation_id}/canvas`, `POST /internal/forks/{reservation_id}/save` | the canvas the user sent, admitted by a large-JSON route; the save adds `created_by` and at most 250 member device ids (about 10 KB) | large-JSON allowance plus envelope |
  | inventory immediate apply; ai-orchestrator commit with `apply_configs` | execution `POST /execute` | a stored or submitted device configuration inside `method_kwargs`, admitted by inventory's config-versions route or the commit, both large-JSON routes, plus ids (under 1 KB) | large-JSON allowance plus envelope |
  | inventory apply scheduler | execution `POST /execute/internal` | a stored device configuration inside `method_kwargs`, admitted by inventory's config-versions route, plus ids | large-JSON allowance plus envelope |
  | the `/api/v1` facade; ai-orchestrator commit | reservations `POST /` | a reservation create body: the facade's admitted body with defaults and normalized datetimes (about 150 bytes more at most), or one the commit builds from its own bounded fields | envelope |
  | notifications preference PUT | user-profile `PATCH /preferences` | the update, with the default of every switch (under 1 KB) | envelope |
  | ai-orchestrator commit | cabling `PUT /topologies/{topology_id}` | a canvas built from the commit, larger than the commit itself | capped: measured before anything is written (`canvas_put_bytes`) against cabling's limit for that large-JSON route, the setting plus `LARGE_JSON_BODY_BYTES` (`canvas_put_limit`); over it the commit is a 413 naming both numbers, and nothing is created |
  | cabling topology import | inventory `POST /devices/resolve-by-name` | the device names an import file holds | capped: batches of at most 32 KiB (`name_batches`); a name longer than a device name may be, or holding a NUL character, is not sent |
  | reservations utilization report | auth `POST /groups/users/groups` | every user of the report | capped: batches of 500 ids, auth's own cap (before, more than 500 users answered 422 and the report showed every user Ungrouped) |
  | ai-orchestrator recipe drafting | execution `POST /internal/validate-package` | a drafted package as base64 | an upload route (OPS-VALID-10) |
  | every other call: id lists of at most 500, a 2,000-character purpose, a status, a name, a pathfinding pair | auth, inventory, cabling, acl, reservations, ai-orchestrator | bounded by schemas and caps | under `MIN_MAX_REQUEST_BODY_BYTES`, so no setting can make it fail |

  Two bodies are bounded by something other than a schema: the assistant's
  configuration proposal to inventory, by the model's output tokens (`AI_MAX_TOKENS`),
  and a dynamic device's `field_data` from execution to inventory, by what the
  hypervisor driver returns. The rest go to services outside HERD (webhooks, chat, the
  identity provider) or to the restarter. Should a receiving service still answer 413
  (a different `MAX_REQUEST_BODY_BYTES` there, or a crafted body that grows when it is
  parsed and written again: a number such as `1e15` is written `1000000000000000.0`,
  up to 3.8 times its text), the sender answers a 4xx, never a 503 that says the other
  service is down: reservations relays cabling's 413 and its item as they are, the
  facade relays reservations' status and detail, ai-orchestrator's commit answers
  cabling's or reservations' status, inventory's apply records `execution answered HTTP
  413`, and notifications answers 413 `The merged notification preferences are too
  large to store`. \
  Enforced in: `tests/unit/test_request_body_limit_wiring.py` (`FORWARDS`, `body_calls`, `outbound_body_calls`, `envelope_shortfalls`); `services/ai-orchestrator/app/services/committer.py` (`canvas_put_bytes`, `canvas_put_limit`, `CANVAS_TOO_LARGE_DETAIL`, `commit_proposal`); `services/cabling/app/services/device_resolver.py` (`name_batches`, `RESOLVE_BATCH_BYTES`, `DEVICE_NAME_MAX_LENGTH`); `services/reservations/app/services/reporting_service.py` (`fetch_user_groups_map`, `USER_GROUPS_BATCH`); `services/notifications/app/routers/notifications.py` (`PREFERENCES_TOO_LARGE_DETAIL`) \
  Pinned by: `tests/unit/test_request_body_limit_wiring.py` (`test_every_outbound_body_is_classified_and_every_entry_exists`, `test_each_classified_call_is_covered`, `test_every_forward_route_has_a_sender`, `test_the_envelope_check_fails_both_ways`, `test_every_envelope_source_is_a_route_of_its_service`, `test_the_body_call_scan_both_ways`, `test_the_real_module_has_no_unclassified_body_call`, `test_each_bypass_the_review_found_is_an_unclassified_call`, `test_moving_a_call_without_changing_it_keeps_its_key`, `test_the_receiver_is_the_method_and_the_url_as_written`, `test_a_repeated_call_gets_an_ordinal`, `test_a_transport_call_without_a_body_is_not_a_body_call`); `services/ai-orchestrator/tests/test_committer_error_paths.py` (`test_a_canvas_over_the_limit_is_refused_before_anything_is_written`, `test_a_canvas_at_or_under_the_limit_goes_on_to_cabling`, `test_a_canvas_one_byte_over_the_limit_is_refused`, `test_the_canvas_limit_is_the_setting_plus_the_large_json_allowance`, `test_canvas_put_bytes_is_the_httpx_encoding`); `services/cabling/tests/test_route_handlers_direct.py` (`test_device_resolver_batches_stay_under_the_batch_bytes`, `test_device_resolver_drops_a_name_no_device_can_have`, `test_device_resolver_sends_every_batch_and_merges_the_answers`, `test_device_resolver_batch_edge_is_exact`); `services/reservations/tests/test_reporting_edges.py` (`test_fetch_user_groups_map_sends_batches_of_auth_s_own_cap`, `test_fetch_user_groups_map_one_failed_batch_fails_soft_for_all`); `services/reservations/tests/test_fork_endpoints.py` (`test_a_cabling_413_is_relayed_as_413_with_its_detail`); `services/notifications/tests/test_router.py` (`test_put_preferences_relays_a_user_profile_413_as_413`)
**Out of scope.** An error body a route builds itself (`HTTPException(detail=...)`) is
not rendered by this handler; each such detail is its area's rule (OPS-VALID-7 for a
value outside a fixed set). What auth's and config's password fields refuse is
IAM-REG-2, IAM-LOGIN-5 (`identity-and-access.md`), and OPS-CONFIG-8.

### 8.18 Database connection pool and browser origins

**What it does.** Each backend service keeps a bounded pool of database connections,
sized by three settings, and answers a browser's cross-origin requests only from the
web origins an operator lists.

**Surfaces.** `services/common/herd_common/database.py` (`make_database`), called from
each database service's `app/database.py`; `services/common/herd_common/cors.py`
(`add_cors_middleware`), called from each service's `app/main.py` but config's; the
services' `environment` blocks in `docker-compose.yml`.

**Rules.**

- **OPS-POOL-1.** Each service that owns a database (the eleven with an
  `app/database.py`: acl, ai-orchestrator, auth, cabling, execution, integration,
  inventory, notifications, reservations, secrets, and user-profile) builds the engine
  its sessions use through `make_database`, with `DB_POOL_SIZE` as the pool's size,
  `DB_MAX_OVERFLOW` as its overflow, and `DB_POOL_PRE_PING` as its pre-ping
  (`docs/ENV_VARS.md`), so that engine holds at most size plus overflow
  connections.
  The settings' defaults are `make_database`'s: 5, 10, and pre-ping on;
  `docker-compose.yml` passes the three to each of the eleven with the same defaults.
  An SQLite URL (the unit suites) takes the pre-ping only. Issue #1352. \
  Enforced in: `services/common/herd_common/database.py` (`make_database`, `engine_options`, `DEFAULT_POOL_SIZE`, `DEFAULT_MAX_OVERFLOW`, `DEFAULT_POOL_PRE_PING`); `services/common/herd_common/base_settings.py` (`db_pool_size`, `db_max_overflow`, `db_pool_pre_ping`); `services/acl/app/database.py` (`make_database`); `services/ai-orchestrator/app/database.py` (`make_database`); `services/auth/app/database.py` (`make_database`); `services/cabling/app/database.py` (`make_database`); `services/execution/app/database.py` (`make_database`); `services/integration/app/database.py` (`make_database`); `services/inventory/app/database.py` (`make_database`); `services/notifications/app/database.py` (`make_database`); `services/reservations/app/database.py` (`make_database`); `services/secrets/app/database.py` (`make_database`); `services/user-profile/app/database.py` (`make_database`); `docker-compose.yml` (`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_PRE_PING`) \
  Pinned by: `services/common/tests/test_database.py` (`test_postgres_engine_gets_the_pool_defaults_and_pre_ping`, `test_postgres_engine_takes_the_pool_arguments_it_is_given`, `test_sqlite_size_arguments_are_dropped_because_its_pool_refuses_them`); `services/common/tests/test_base_settings.py` (`test_pool_settings_default_to_five_ten_and_pre_ping`, `test_pool_settings_read_their_env_vars`); `tests/unit/test_compose_capacity.py` (`test_every_service_passes_its_pool_settings_to_make_database`); `services/acl/tests/test_service_wiring_as_deployed.py` (`test_the_pool_settings_reach_the_engine_pool`); `services/user-profile/tests/test_service_wiring_as_deployed.py` (`test_the_pool_settings_reach_the_service_engine`); `services/secrets/tests/test_service_wiring_as_deployed.py` (`test_the_pool_settings_reach_the_service_engine`)
- **OPS-CORS-1.** Each service that serves browsers through the gateway, config
  excepted, allows cross-origin requests from exactly the origins its `CORS_ORIGINS`
  setting lists, comma-separated, with spaces around an entry and empty entries
  dropped, and allows credentials, every method, and every header: a request or a
  preflight from a listed origin gets that origin back in
  `Access-Control-Allow-Origin`; a request from any other origin gets no such header,
  and a preflight from one is refused with 400 and none. Those services are the eleven
  of OPS-POOL-1; each one's own default is empty, which allows no origin, and
  `docker-compose.yml` passes `CORS_ORIGINS` to each with the default
  `https://localhost`. Config, also served through the gateway, is the exception by
  decision (OPS-CONFIG-21, and the `herd_common.cors` module docstring): it allows any
  origin and no credentials. Of the eleven, only acl, reservations, secrets, and
  user-profile have a test that sees their own CORS answer; for the other seven, nothing
  beyond their `app/main.py` shows the call. \
  Enforced in: `services/common/herd_common/cors.py` (`add_cors_middleware`); `services/acl/app/main.py` (`add_cors_middleware`); `services/ai-orchestrator/app/main.py` (`add_cors_middleware`); `services/auth/app/main.py` (`add_cors_middleware`); `services/cabling/app/main.py` (`add_cors_middleware`); `services/execution/app/main.py` (`add_cors_middleware`); `services/integration/app/main.py` (`add_cors_middleware`); `services/inventory/app/main.py` (`add_cors_middleware`); `services/notifications/app/main.py` (`add_cors_middleware`); `services/reservations/app/main.py` (`add_cors_middleware`); `services/secrets/app/main.py` (`add_cors_middleware`); `services/user-profile/app/main.py` (`add_cors_middleware`); `docker-compose.yml` (`CORS_ORIGINS`) \
  Pinned by: `services/common/tests/test_cors.py` (`test_registers_cors_middleware`, `test_add_cors_middleware_parses_origins`, `test_allowed_origin_receives_cors_headers`, `test_disallowed_origin_gets_no_cors_header`); `services/reservations/tests/test_service_wiring_as_deployed.py` (`test_an_origin_in_cors_origins_is_allowed_and_another_is_not`); `services/acl/tests/test_service_wiring_as_deployed.py` (`test_an_origin_in_cors_origins_is_allowed_and_another_is_not`); `services/user-profile/tests/test_service_wiring_as_deployed.py` (`test_every_origin_in_cors_origins_is_allowed_and_another_is_not`); `services/secrets/tests/test_service_wiring_as_deployed.py` (`test_every_origin_in_cors_origins_is_allowed_and_another_is_not`)

**Out of scope.** Where each schema's tables go and what the start does to them
(section 8.7); the connection budget compose sets against Postgres's
`max_connections` (`docs/ENV_VARS.md`, `tests/unit/test_compose_capacity.py`); the
config service's own CORS rule (OPS-CONFIG-21).

## 9. Errors

| Status | Error key or detail | When | Rule |
|---|---|---|---|
| 404 | `Not Found` | any service: a path no route is defined at | OPS-PATH-1 |
| 401 | `Invalid password` | config login with a wrong password, or with an unreadable auth file | OPS-CONFIG-6, OPS-CONFIG-7 |
| 429 | `Too many failed login attempts; try again later`, with `Retry-After` | config login while its source, or every source, is waiting after failed attempts | OPS-CONFIG-22 |
| 401 | `Session expired`, `Invalid session token` | a config route with an expired or bad session token | OPS-CONFIG-17 |
| 401 | `This session has ended; sign in again` | a config route with a session whose password record is not the stored one | OPS-CONFIG-40 |
| 403 | `Change the config password before modifying or applying configuration` | config save or apply before the password is rotated | OPS-CONFIG-9 |
| 422 | `Password must be at least 8 characters`, `Password must be at most 32 characters`, `Password must not contain a NUL character`, `Password must be valid UTF-8 text`, `Password must not be the development default` | a new config password outside 8 to 32 characters, holding a NUL, holding a lone surrogate, or equal to the development default where the environment does not pass it (judged in that order) | OPS-CONFIG-8 |
| 422 | `{"errors": ["<KEY> is required", ...]}` | a config save missing a required field, including a masked secret with no source | OPS-CONFIG-11, OPS-CONFIG-12 |
| 422 | `{"errors": ["Settings must be valid UTF-8 text"]}` | a config save whose values hold a lone surrogate in a key or value (checked first) | OPS-CONFIG-31 |
| 422 | `{"errors": ["Unknown settings: <KEY>, ..."]}` | a config save naming a key outside `CONFIG_SCHEMA` | OPS-CONFIG-12 |
| 422 | `{"errors": ["AUTH_SECRET_KEY is unset, blank, or still a placeholder; ...", "AUTH_ALGORITHM must be one of HS256, HS384, HS512"]}`, or `AUTH_SECRET_KEY cannot be used as an HMAC secret; ...` in place of the first (either or both) | a config save with a missing, blank, or placeholder `AUTH_SECRET_KEY`, one shaped like a key or that PyJWT cannot sign with, or a set `AUTH_ALGORITHM` outside the three | OPS-CONFIG-23 |
| 422 | `{"errors": ["AUTH_METHOD must be one of local, ldap, oidc", "OIDC_ISSUER must be ...", ...]}` | a config save with an `AUTH_METHOD` or `OIDC_*` value auth's settings refuse to load, or, in OIDC mode, an OIDC setting auth would leave single sign-on unavailable for | OPS-CONFIG-35 |
| 422 | `{"errors": ["<SCHEMA_KEY> is also in config.json as <key>, a second spelling the config service refuses; remove <key> from <path> by hand", ...]}`, `<path>` the config service's path of the file | a config save while `config.json` holds a second spelling of a schema key: a key outside the schema equal to a schema key, or to a name the services rename a schema key to, without case | OPS-CONFIG-35 |
| 409 | the same entries joined by `; ` | a config `GET /settings` while `config.json` holds such a key | OPS-CONFIG-10, OPS-CONFIG-35 |
| 422 | `{"errors": ["<KEY> must be a whole number", ...]}`, or `<KEY> must be a whole number from <min> to <max>`, `<KEY> must be a whole number of at least <min>`, or `<KEY> must be a whole number of at most <max>` where the schema bounds it | a config save with a value for a `number` setting that is not a whole number, or past its `min` or `max` | OPS-CONFIG-36 |
| 422 | `{"errors": ["<KEY> must be true or false", ...]}` | a config save with a value for a `true` and `false` dropdown setting that pydantic does not read as a boolean | OPS-CONFIG-36 |
| 422 | `{"errors": ["<KEY> must be one of <option>, <option>, ...", ...]}`, the options in the schema's order | a config save with a value for any other dropdown setting that is not exactly one of its options | OPS-CONFIG-36 |
| 422 | `{"errors": ["<KEY> must be text", ...]}` | a config save with a value that is not a JSON string for a text setting | OPS-CONFIG-36 |
| 422 | `{"errors": ["LOG_LEVEL must be a logging level name in any case: DEBUG, INFO, WARNING, ERROR, CRITICAL, NOTSET, WARN, or FATAL"]}` | a config save with a `LOG_LEVEL` whose upper-case form is not a level name in Python's `logging` module | OPS-CONFIG-36 |
| 422 | `{"errors": ["DATABASE_URL is in config.json as <key>, which the config service refuses: the database connection is set in .env only; remove <key> from <path> by hand", ...]}`, `<path>` the config service's path of the file | a config save while `config.json` holds a key outside the schema whose lower-cased name is `database_url` | OPS-CONFIG-37 |
| 409 | the same entries joined by `; ` | a config `GET /settings` while `config.json` holds such a key | OPS-CONFIG-10, OPS-CONFIG-37 |
| 422 | `{"errors": ["<key> is in config.json, which the config service refuses: the services read it as their <field> setting, which the config page does not offer; remove <key> from <path> by hand", ...]}`, `<field>` the key lower-cased, `<path>` the config service's path of the file | a config save while `config.json` holds a key outside the schema, neither a second spelling nor `database_url`, whose lower-cased name is a settings field of a service that reads the file | OPS-CONFIG-38 |
| 409 | the same entries joined by `; ` | a config `GET /settings` while `config.json` holds such a key | OPS-CONFIG-10, OPS-CONFIG-38 |
| 400 | `No configuration to apply` | config apply with no `config.json` | OPS-CONFIG-15 |
| 200 | `{"restarted": [...], "errors": [...]}` | config apply; failures are entries in `errors` | OPS-CONFIG-13, OPS-CONFIG-16, OPS-CONFIG-24 |
| 503 | `The config data directory is not writable; the config service log names the one-time fix` | a config write (the auth file a login stores or replaces, change-password, save) the data directory refuses | OPS-CONFIG-29 |
| 503 | `The config password store is unusable; the config service log names the cause` | any config route that needs a session, from a session issued earlier, while the auth file is unreadable or not a JSON object, or while there is no auth file and `CONFIG_ADMIN_PASSWORD` holds a value OPS-CONFIG-8's rule refuses | OPS-CONFIG-7, OPS-CONFIG-5 |
| 422 | validation list, each item exactly `{type, loc, msg}` | a config login, change-password, or save body that is not the documented shape (a field missing or of the wrong type, a body that is not a JSON object) | OPS-CONFIG-30 |
| 422 | validation list, each item exactly `{type, loc, msg}` | any request that does not have a route's documented shape, in every service; a body holding a lone surrogate anywhere, in every service but config (`string_unicode`, one item at `["body"]`, before authentication) | OPS-VALID-1, OPS-VALID-2, OPS-VALID-5, OPS-VALID-6 |
| 409 | `A restart is already in progress` | a restarter `POST /restart` while another runs | OPS-CONFIG-27 |
| 404 | `Not found` | a restarter request to any path but `/restart` and `/health` | OPS-CONFIG-25 |
| 405 | `Method not allowed`, with `Allow` | a restarter request to `/restart` with a method other than POST, or to `/health` with one other than GET | OPS-CONFIG-25 |
| 400 | `Transfer-Encoding is not accepted`, `Content-Length must be one whole number` | a restarter request with a chunked body or a Content-Length that is not one whole number | OPS-CONFIG-25 |
| 413 | `Request body too large` | a restarter request body over 4096 bytes | OPS-CONFIG-25 |
| 413 | `{"detail": [{"type": "body_too_large", "loc": ["body"], "msg": "Request body is larger than <limit> bytes"}]}`; the connection stays open | any request whose body is read and is over its route's limit (`MAX_REQUEST_BODY_BYTES`, plus the files an upload route accepts, the large-JSON allowance of a large-JSON route, the largest body of a sized route, or the envelope of a forward route), in every service, before authentication | OPS-VALID-9, OPS-VALID-10 |
| 413 | the receiving service's own 413 detail, relayed (reservations' fork routes, the `/api/v1` facade), or `The merged notification preferences are too large to store` (notifications), or `The topology this commit builds is <n> bytes, over the <limit>-byte request body limit; ...` (ai-orchestrator commit) | a body forwarded to another service that refuses it for its size, or a commit whose canvas would be | OPS-VALID-12 |
| 403 | `Admin or superadmin role required` | a non-admin lists health snapshots, reads a report, or writes a secret | OPS-HEALTH-3, OPS-REPORT-1, OPS-SECRET-1 |
| 422 | `Unknown last_status; allowed: UNKNOWN, HEALTHY, DEGRADED, UNREACHABLE` | an unknown health filter that matches nothing | OPS-HEALTH-4 |
| 500 | `Internal API token not configured` | a device check while execution has no internal token | OPS-HEALTH-6 |
| 403 | `Invalid internal token` | a device check without the right token | OPS-HEALTH-6 |
| 404 | `Device <id> not found`, `Template <id> not found` | a device check on a device or template inventory does not know | OPS-HEALTH-7 |
| 503 | `Could not verify device visibility; nothing was returned. Retry the request.` | a non-admin health read whose visibility lookup cannot be answered | OPS-HEALTH-1 |
| 503 | `Failed to fetch device: <reason>`, `Failed to fetch template: <reason>` (HERD-authored reason: an upstream status, `unreachable (<ClassName>)`, a malformed body, or a class name) | a device check when inventory cannot answer, or answers a body that is not a JSON object | OPS-HEALTH-7 |
| 409 | `{"error": "device_has_no_driver", "message"}` | a device check on a device with no driver | OPS-HEALTH-7 |
| 409 | `{"error": "device_field_data_withheld", "message"}` | a device check on a device inventory answered with `field_data_withheld` true | OPS-HEALTH-7 |
| 422 | validation list | a secret body outside the schema, an empty `data`, a lone surrogate in a `data` key or value | OPS-SECRET-1, OPS-SECRET-11 |
| 422 | validation list, `Value error, name must not contain a control character` | a secret create whose name holds a `Cc` character, U+2028, or U+2029 | OPS-SECRET-1, OPS-SECRET-22 |
| 422 | validation list, `Value error, name starts with a prefix reserved for service-managed secrets` | an admin create whose name starts with a managing service's prefix | OPS-SECRET-20 |
| 422 | validation list, one fixed `value_error` message | an internal create whose name, type, or `data` keys are not its manager's | OPS-SECRET-22 |
| 409 | `A secret with this name already exists` | a taken secret name | OPS-SECRET-2 |
| 404 | `Secret not found` | an unknown secret id or name (a name no create could store included, answered without a query), or a non-admin with no grant | OPS-SECRET-6, OPS-SECRET-8, OPS-SECRET-9, OPS-SECRET-12 |
| 403 | `manage permission required` | reveal by a holder of `view` only | OPS-SECRET-8 |
| 403 | `Invalid internal token` | a secrets internal route without the right token | OPS-SECRET-10 |
| 409 | `{"error": "secret_in_use", "hypervisor_ids", "hypervisor_names"}` | deleting a secret a hypervisor references, through the admin or the internal delete | OPS-SECRET-13, OPS-SECRET-23 |
| 409 | `This secret is managed by the integration service; it can be changed or removed only through that service` (or the `... managed by a service; ...` fallback) | the admin reveal, update, or delete of a secret a service manages | OPS-SECRET-21 |
| 409 | `This secret is not managed by the calling service` | the internal delete of a secret that is unmanaged or managed by another service | OPS-SECRET-23 |
| 503 | `inventory service unreachable while checking secret references`, `inventory service returned an error while checking secret references` | the delete guard cannot ask inventory, or cannot use its 200 | OPS-SECRET-14 |
| 409 | `Another key rotation committed first; nothing was changed. Retry.` | two rotations at once that the lock did not serialize | OPS-SECRET-18 |
| 409 | `Stored secret data is not valid UTF-8 text; an admin must replace it with PUT /secrets/{secret_id}` | a reveal or internal reveal of a secret stored with a lone surrogate before OPS-SECRET-1 refused one | OPS-SECRET-19 |
| 503 | `Secret key material is unavailable to this service` | a key version that is missing or does not unwrap under this process's key | OPS-SECRET-17 |
| 401 | `Invalid subject in token` | a preferences route with a missing or non-UUID subject | OPS-PREF-1 |
| 422 | validation list, or `merged <reason>` | a preferences body or merged result over a cap | OPS-PREF-4, OPS-PREF-5 |
| 401 | `Invalid internal token` | the internal preferences read without the right token | OPS-PREF-7 |
| 422 | `window_end must be after window_start`, `Utilization window cannot exceed <N> days (...)`, `<start or end> must fall between 0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z once converted to UTC`, a validation list | a bad report window, a bound with no UTC equivalent, or an unknown CSV section | OPS-REPORT-1, OPS-REPORT-13 |
| 503 | `{"error": "transit_gear_unavailable"}` | cabling cannot list transit devices, or answers 200 with a body that is not an object holding a `devices` object | OPS-REPORT-8, OPS-REPORT-9 |
| 503 | `Inventory service is unreachable` | the fleet CSV when inventory cannot answer | OPS-REPORT-14 |

Startup refusals (no HTTP answer; the container exits or waits):

| Outcome | When | Rule |
|---|---|---|
| secrets exits with `SECRETS_KEK is not set`, `... is not valid base64`, or `... must decode to exactly 32 bytes` | missing or malformed key material | OPS-SECRET-15 |
| secrets exits naming the key version | a stored key that unwraps under neither key | OPS-SECRET-16 |
| a service logs that NATS is unavailable and starts without it | the NATS broker is unreachable at boot | OPS-NATS-1, OPS-NATS-16 |
| a service refuses to load its settings: for a bad `NATS_NAK_BACKOFF_SECONDS` entry naming the setting and the entry, for `NATS_ACK_WAIT_SECONDS` below 2 with `NATS_ACK_WAIT_SECONDS must be at least 2 seconds`, which holds no value | a bad `NATS_NAK_BACKOFF_SECONDS` entry or `NATS_ACK_WAIT_SECONDS` below 2 | OPS-NATS-9, OPS-NATS-10 |
| a service refuses to load its settings with `Input should be a valid string` at `nats_nak_backoff_seconds` | a `NATS_NAK_BACKOFF_SECONDS` in `config.json` that is a number, list, object, or boolean | OPS-NATS-17 |

## 10. Interactions with other services

| Direction | Peer | Call | Purpose | On failure |
|---|---|---|---|---|
| Out (every producer) | NATS | outbox relay publish, 10 s per message | deliver staged events | Fail safe: the row stays unpublished and is retried (OPS-OUTBOX-6, OPS-OUTBOX-7) |
| Out (reservations, execution, inventory) | Postgres | `LISTEN herd_outbox_<schema>` on a dedicated connection | wake the relay | Logged and retried each tick; the tick still drains (OPS-OUTBOX-11) |
| Out (every NATS user) | NATS | connect at startup | streams, consumers, relay | Startup finishes without NATS after a bounded first connect; reservations, execution, and inventory do not connect later until a restart (OPS-NATS-1), notifications and integration retry in the background until they connect (OPS-NATS-16) |
| Out (execution) | inventory | `GET /devices/health-config` (internal token, 10 s) | poll registry | Fail safe: the previous registry is kept (OPS-POLL-2) |
| Out (execution) | inventory | device and template reads per poll | what to poll and with which driver | The poll records `UNREACHABLE` (OPS-POLL-7) |
| Out (execution) | inventory | `POST /internal/devices/batch` (internal token, 10 s in all), at most one request of up to 500 ids per tick for the due rows of devices not in the registry and one per poll whose device read answers 404 | whether the device still exists, and its poll interval | Fail closed: no health row is removed (OPS-POLL-15) and no device joins the registry (OPS-POLL-4) |
| Out (execution) | the device's driver | `login`, `status`, `logout` in the sandbox | health check | Recorded as the poll's status (OPS-POLL-7) |
| Out (execution, device check) | inventory | device and template reads (internal token, 10 s) | the device check | Fail closed: 404 or 503 (OPS-HEALTH-7) |
| Out (execution, health read) | inventory | `GET /device-groups/visible-devices` with the caller's token (10 s) | a non-admin's single-device health read | Fail closed: 503 (OPS-HEALTH-1) |
| Out (execution, device check) | the device's driver | `login`, then `status` and `logout` in the sandbox | the device check | Answered 200 with the failed run's status and error (OPS-HEALTH-8, OPS-HEALTH-9) |
| Out (secrets) | acl | `GET /resources` with the caller's token (5 s); the shared grant check | which secrets a user may see or reveal | Fail closed, an unusable 200 included: nothing listed, 404 or 403 (OPS-SECRET-5) |
| Out (secrets) | inventory | `GET /hypervisors/by-secret/{id}/internal` (internal token, 5 s) | delete guard | Fail closed: 503, an unusable 200 included (OPS-SECRET-14) |
| Out (reservations, report) | cabling | `POST /internal/forks/devices/batch` (internal token, 10 s, chunks of 500) | transit devices | Fail closed, a 200 of the wrong shape included: 503 (OPS-REPORT-8); a wrongly typed entry is skipped and logged (OPS-REPORT-7) |
| Out (reservations, report) | inventory | `GET /devices` with the caller's token (10 s, paged by 500) | fleet section | Fail open: `fleet` null, or 503 for the fleet CSV (OPS-REPORT-11, OPS-REPORT-14) |
| Out (reservations, report) | auth | `POST /groups/users/groups` with the caller's token (5 s) | group section | Fail open: every user `Ungrouped` (OPS-REPORT-5) |
| Out (reservations, report) | execution | `GET /runs` with the caller's token (5 s), twice at once: `exclude_initiator=health_poll&exclude_initiator=device_check`, and `initiator=health_poll` | run count, health-poll run count | Fail open: each null on its own (OPS-REPORT-12) |
| Out (config) | restarter | `POST /restart` on `herd-ctl` (720 s) | Save and Restart | Reported as one `errors` entry with a fixed sentence; the restarter's body is passed through only in the expected shape (OPS-CONFIG-24) |
| Out (traefik) | socket-proxy, then Docker | `GET /_ping`, the version, the container list, an inspect of each container, and the event stream, over `herd-sock` | route discovery | A refused or failed read leaves the routes Traefik last built; its provider retries with backoff (OPS-GUARD-14) |
| Out (restarter) | Docker | the container list (10 s) and one restart per container (60 s each) over the host socket | Save and Restart | Reported in `errors` by exception class; nothing restarted when the project is unset (OPS-CONFIG-13, OPS-CONFIG-16, OPS-CONFIG-28) |
| In | every service | reads `config.json` at import | settings | A missing or corrupt file falls back to the environment (OPS-SET-3, OPS-SET-4) |

## 11. Configuration

[ENV_VARS.md](../ENV_VARS.md) has the full list and the precedence ladder.

| Setting | Default | Effect |
|---|---|---|
| `LOG_LEVEL` (every service but config) | `INFO` | Root log level (OPS-LOG-8) |
| `MAX_REQUEST_BODY_BYTES` (every service, config included) | `262144` | Request body limit, decimal digits, at least 65536; a large-JSON route adds 4 MiB, an upload route its files, a sized route its largest body, a forward route the envelope (OPS-VALID-9, OPS-VALID-10) |
| `HERD_BUILD`, `HERD_BUILD_DATE` | `dev`, empty | Build identity reported by `/version` (OPS-VER-3) |
| `HERD_CONFIG_FILE` | `/etc/herd/config.json` | Where services read the config file (OPS-SET-7) |
| `HERD_CONFIG_DATA_DIR` (config) | `/data/herd-config` | Where the config service keeps `config.json`, the marker, and the auth file |
| `CONFIG_ADMIN_PASSWORD` (config) | empty | The config-page password; empty means a generated one (OPS-CONFIG-5); what a later value changes is OPS-CONFIG-39 |
| `CONFIG_SESSION_SECRET` (config) | empty | Session signing key; empty means a random per-process key (OPS-CONFIG-17) |
| `CONFIG_LOGIN_MAX_ATTEMPTS` (config) | `20` | Failed config logins across all sources, within the lockout window, that make every source wait (OPS-CONFIG-22) |
| `CONFIG_LOGIN_LOCKOUT_SECONDS` (config) | `300` | The cross-source window and wait (OPS-CONFIG-22) |
| `HERD_COMPOSE_PROJECT` (restarter) | set by compose from `COMPOSE_PROJECT_NAME`; not an `.env` setting | The compose project whose services a restart may touch; unset or blank refuses (OPS-CONFIG-13) |
| `OUTBOX_RELAY_TICK_SECONDS` (reservations, execution, inventory) | `5.0` | Relay base cadence (OPS-OUTBOX-7); finite, at least `0.01`, bounded in `herd_common` (OPS-OUTBOX-15) |
| `OUTBOX_BATCH_SIZE` (reservations, execution, inventory) | `100` | Rows per relay pass (OPS-OUTBOX-4); at least `1`, bounded in `herd_common` (OPS-OUTBOX-15) |
| `OUTBOX_RETENTION_SECONDS` (reservations, execution, inventory) | `604800` | Age after which published rows are pruned (OPS-OUTBOX-8); finite, `0` to `62135596800`, bounded in `herd_common` (OPS-OUTBOX-15) |
| `OUTBOX_WAKE_ON_WRITE` | `true` | Wake the relay on commit through Postgres notifications (OPS-OUTBOX-9) |
| `NATS_URL` | `nats://nats:4222` | Broker address |
| `NATS_STREAM_MAX_AGE_SECONDS` (reservations, execution, inventory) | `604800` | Retention of the owned streams; 0 means none; a whole number, `0` to `9223372036`, bounded in `herd_common` (OPS-NATS-3) |
| `NATS_NAK_BACKOFF_SECONDS` (execution, notifications, integration, reservations) | `1,5,15,60,120` | NAK delay schedule; the dev override pins `0,1,1,1,1` (OPS-NATS-9) |
| `NATS_ACK_WAIT_SECONDS` (execution, notifications, integration, reservations) | `30` | Consumer ack wait; heartbeat at half; minimum 2 (OPS-NATS-10) |
| `HEALTH_POLL_SCHEDULER_ENABLED` (execution) | `true` | Run the scheduler (OPS-POLL-1) |
| `HEALTH_POLL_SCHEDULER_TICK_SECONDS` | `30` | Tick length; the poll floor (`inventory.md`, INV-POLL-2) |
| `HEALTH_POLL_REGISTRY_REFRESH_SECONDS` | `300` | Registry refresh period (OPS-POLL-2), so also the longest a shortened interval waits before it counts (OPS-POLL-17); half of the longest a deleted device's health row stays, ticks aside (OPS-POLL-15) |
| `HEALTH_POLL_MAX_CONSECUTIVE_FAILURES` | `3` | Backoff and `bad_news` threshold (OPS-POLL-9, OPS-POLL-11) |
| `HEALTH_POLL_BACKOFF_CAP_SECONDS` | `3600` | Longest backed-off interval (OPS-POLL-9) |
| `HEALTH_POLL_NOTIFY_ENABLED` | `true` | Stage health events (OPS-POLL-12) |
| `HEALTH_POLL_BATCH_SIZE` | `10` | Due rows of registered devices per tick (OPS-POLL-4) |
| `HEALTH_POLL_MAX_CONCURRENCY` | `1` | Polls at once per replica (OPS-POLL-6) |
| `HEALTH_POLL_IN_USE_INTERVAL_SECONDS`, `HEALTH_POLL_IDLE_INTERVAL_SECONDS` | `0`, `0` | Tier overrides; 0 means none (OPS-TIER-2) |
| `TEMPLATE_CACHE_TTL_SECONDS` (execution) | `300` | Poller template cache (OPS-POLL-10) |
| `EXECUTION_POLLER_ONLY` (execution) | `false` | Serve no API routes on this replica (OPS-LIVE-2) |
| `DB_MIGRATE_ON_START` (every database service) | `true` | Upgrade the schema to the build's head at start and refuse a newer one (OPS-SCHEMA-11, OPS-SCHEMA-13) |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_PRE_PING` (every database service) | `5`, `10`, `true` | The size, overflow, and pre-ping of the pool of the engine the service's sessions use (OPS-POOL-1) |
| `CORS_ORIGINS` (every service but config) | empty in code; `https://localhost` in `docker-compose.yml` | The browser origins the service's CORS middleware allows, comma-separated (OPS-CORS-1) |
| `SECRETS_KEK` (secrets) | none; required | Key-encryption key, base64 of 32 bytes (OPS-SECRET-15) |
| `SECRETS_KEK_PREVIOUS` (secrets) | empty | Previous key during a key rotation (OPS-SECRET-16) |
| `UTILIZATION_MAX_SPAN_DAYS` (reservations) | `366` | Longest report window; 0 disables; a negative value stops startup (OPS-REPORT-1) |

Fixed in code, not configurable: the 10 s outbox publish timeout and the hourly prune;
the five-minute poll claim window; the 5 s and 60 s schema-gate poll and warning
periods; the 30-minute config session; the restarter's allowlist, its 30 s stop
timeout, its 10 s list and 60 s restart deadlines, and the config client's 720 s wait; the per-source config login schedule (two free
failures, then 1 s doubling to 60 s, a source forgotten after 15 quiet minutes, at most
10,000 sources kept); the 500-reservation transit chunk and the
100,000-device fleet stop; the preference caps of 200 keys, 64 KB, and page sizes of 1
to 500; the 10 MiB import file bound of the inventory and cabling import routes
(OPS-VALID-10).

## 12. Test coverage map

| Level | Where | Notes |
|---|---|---|
| Unit | `tests/unit/test_api_pages_wiring.py` (each real app's API pages under its prefix from `docker-compose.yml`, OPS-DOCS-1); `tests/unit/test_exact_paths_wiring.py` (every route of each real app at its path with one slash more or less, OPS-PATH-1); `services/common/tests/` (`test_api_pages.py`, `test_exact_paths.py`, `test_logging.py`, `test_config_loader.py`, `test_base_settings.py`, `test_schema_init.py`, `test_schema_upgrade_on_start.py`, `test_consumer_schema_gate.py`, `test_outbox.py`, `test_jetstream.py`, `test_version.py`, `test_validation_errors.py`, `test_request_body_limit.py`, `test_error_details.py`, `test_database.py`, `test_cors.py`); `services/execution/tests/test_health_scheduler*.py`, `test_health_row_removal.py`, `test_health_first_poll.py`, `test_health_shortened_interval.py`, `test_health_recovery_notice.py`; `services/config/tests/`; `services/secrets/tests/test_crypto.py`, `test_keyring.py`, `test_crypto_format.py`, `test_keyring_rules.py`, `test_secret_row.py`, `test_schema_at_start.py` (the service's own lifespan against an in-memory database), `test_service_wiring_as_deployed.py`; `services/reservations/tests/test_reporting_*.py`, `test_fleet_report.py`, `test_transit_gear_rollup.py`; `services/user-profile/tests/test_schema_at_start.py` (the service's own start, in a process of its own, against a SQLite file), `test_service_wiring_as_deployed.py`, `test_preferences_route_contract.py`, `test_preferences_row.py`; `infra/restarter/tests/` (the restarter against a fake Docker daemon on a Unix socket, and its HTTP surface in process); the `tests/unit/` guards (`test_schema_upgrade_wiring.py`, `test_validation_errors_wiring.py`, `test_request_body_limit_wiring.py`, `test_restarter_compose_guard.py`, `test_dockerfile_users.py`, `test_gateway_security_headers.py`, `test_smoke_csp_probe.py`, `test_compose_settings_wiring.py`, `test_env_vars_default_column.py`, `test_compose_ports.py`, `test_build_args_wiring.py`, `test_consumer_heartbeat_wiring.py`, `test_docs_nats_cli_form.py`, `test_check_image_matches_lock.py`, `test_compose_capacity.py`, `test_schema_placement_and_logging_wiring.py`); the frontend tests named in sections 8.3, 8.6, 8.11, 8.14, and 8.15 | SQLite in memory; the scheduler's concurrency is driven within one process |
| Functional (through the service API) | `services/common/tests/test_schema_upgrade_on_start_socket.py` (uvicorn on a real socket: `/health` unanswered during and after a failed upgrade at start); each service's `test_version.py`, `test_validation_errors.py`, and `test_request_body_limit.py`; `services/execution/tests/test_health_endpoints.py`; the device check tests in `services/execution/tests/test_api_endpoints.py`, `test_router_endpoints.py`, and `test_router_direct.py`; `services/config/tests/test_config.py`, `test_config_passwords.py`, `test_stored_record.py` (two starts over one data directory, OPS-CONFIG-39); `services/secrets/tests/test_api.py`, `test_unencodable_data.py`, `test_route_contract.py`, `test_reference_check_status.py`; `services/user-profile/tests/test_preferences*.py`; the report route tests in `test_fleet_report.py`; `services/reservations/tests/test_service_wiring_as_deployed.py` and `services/acl/tests/test_service_wiring_as_deployed.py` (`app.main` imported in a subprocess with what compose passes: the JSON log, the access log, and CORS, and for acl the pool); `services/acl/tests/test_schema_start_as_deployed.py` (acl's start through its own lifespan in a subprocess, on a fresh schema and on one a newer build stamped) | httpx against the app |
| Integration (running stack) | `tests/integration/test_config_sessions.py` (config sessions across a password change through the gateway, OPS-CONFIG-40), `tests/integration/test_api_pages.py` (every service's two API pages, followed through the gateway), `tests/integration/test_exact_paths.py` (every described route of every service with one slash more, through the gateway), `tests/integration/test_socket_proxy.py` (every router answers through the gateway, no socket in Traefik, the proxy answering the discovery reads from Traefik and refusing a container's contents, another read, and a POST, and unresolvable from `herd-net`), `tests/integration/test_restarter_isolation.py` (no socket in config, config not root, the restarter answering on `herd-ctl` and unresolvable from `herd-net`; it never restarts; the absence of a gateway route is pinned statically by OPS-GUARD-6, since Traefik could not reach `herd-ctl` even with labels), `tests/integration/test_saved_filters_two_sessions.py`, `tests/integration/test_notification_settings_two_sessions.py`, `tests/integration/test_device_check_internal_fetch.py`, `test_outbox_durability.py`, `test_nats_consumer_configs_live.py`, `test_health_alerting_flow.py`, `test_health_row_of_deleted_device.py`, `test_health_first_poll.py`, `test_secrets_flow.py`, `test_reporting.py`, `test_dlq_and_idempotency.py`, `test_request_body_limit.py` (the 413 through the gateway, without signing in, a canvas save at the large-JSON limit and one byte over it, and a 1 MiB fork canvas saved through reservations to cabling, signed in), `test_schema_heads_after_start.py` (every schema at its chain's head), `test_gateway_security_headers.py` (the headers each router sends, read through the gateway without signing in); the live-Postgres suites `services/common/tests/test_outbox_wake_live_pg.py` and `test_schema_upgrade_on_start_live_pg.py`, and `services/execution/tests/test_health_row_removal_live_pg.py` | No running-stack integration test sends a restart (the nightly browser step does), covers a scheduler poll end to end (the alerting test publishes its own events), or covers a JetStream store surviving a recreate |
| Stress and load | `tests/load/locustfile.py` ([LOAD_TESTING.md](../LOAD_TESTING.md)) | The load test drives reservations, inventory, ACL, export, validation, notifications, and bulk cabling, and `OversizedBodySender` sends bodies over the limit to one route of every service beside them (OPS-VALID-9) while `LargeCanvasSaver` saves a canvas over the default to a large-JSON route (OPS-VALID-10); since issue #1305 the run also fails when a row of `tests/load/p95_budgets.json` recorded no requests, or recorded at least 21 with a p95 over its budget, or 5 to 20 with a median over it ([LOAD_TESTING.md](../LOAD_TESTING.md), "p95 latency budgets"); none of its users polls health, reads reports, or touches secrets or the config service. Save and Restart cannot be load tested, since a restart bounces the stack under test; its concurrency property (one pass at a time under twenty concurrent calls) is pinned at the unit level (OPS-CONFIG-27). Scheduler fleet scale is covered only by the unit bounds in section 8.10 |
| Browser end-to-end | `tests/e2e/test_api_page_playwright.py` (one service's Swagger UI page lists its routes and calls one; it skips where the script's public host cannot be reached), `tests/e2e/test_two_tabs_saved_filters_playwright.py`, `tests/e2e/test_two_tabs_notification_settings_playwright.py`, `tests/e2e/test_about_page_playwright.py`, `tests/e2e/test_config_playwright.py` (Save and Restart runs only with `HERD_E2E_RESTART=1`, which nightly.yml sets in its last test step), `tests/e2e/test_config.py`, `tests/e2e/test_reporting_page.py`, `tests/e2e/test_report_template_read_error_playwright.py` (OPS-REPORT-26), `tests/e2e/test_device_panel_groups_load_error_playwright.py` (OPS-HEALTH-12), `tests/e2e/test_large_canvas_save_playwright.py` (the editor's Save of a canvas over the default, OPS-VALID-10); the author credit's placement under its card (OPS-CREDIT-1) in `tests/e2e/test_login.py`, `tests/e2e/test_register_and_roles.py`, and `tests/e2e/test_config.py`; the Content-Security-Policy in `tests/e2e/test_smoke_checks_playwright.py` (the policy itself, stack-free) and `tests/e2e/test_smoke_playwright.py` (every routed page, OPS-GUARD-17) | The health badge is covered only by its failed read and its Unknown (OPS-HEALTH-12); no browser test covers the help link |

Not run for this document: nothing was checked against a running stack. The
integration, live-Postgres, load, and browser suites were read, not run; `tests/unit/`
was run. The startup behavior with an unreachable broker (OPS-NATS-1) was reproduced on
the host with the installed NATS client against a closed local port. The restarter rules
(OPS-CONFIG-13 to OPS-CONFIG-16, OPS-CONFIG-24 to OPS-CONFIG-29) were written at
`86765c9e` from their unit and functional suites, which were run; their integration test
and the nightly browser step were not run against a stack. The body limit rules
(OPS-VALID-9 to OPS-VALID-12) were written from their unit and functional suites, the
real-socket suite against uvicorn on an ephemeral port, and
the `tests/unit/` guard, which were run; `tests/integration/test_request_body_limit.py`
and the `OversizedBodySender` load user were written against their neighbours and not
run against a stack; so were the large canvas save and the 1 MiB fork canvas save added to that integration test, the
`LargeCanvasSaver` load user, and the browser test of a large canvas save, for issue
#1484, whose unit and functional suites were run. OPS-CREDIT-1 was added on
2026-11-20 with its unit tests run; its three browser tests were written, not run.
OPS-GUARD-9 and OPS-GUARD-10 were added for issue #1340 with their unit tests and a
production build run; the nginx file was not loaded by nginx (`nginx -t`) and no
browser suite was run against the split bundle.
OPS-GUARD-14 was added for issue #1424 with its unit guard run; the request set
Traefik's discovery makes was read from Traefik v3.8.0's provider and its Docker client
(moby client v0.6.0), and the proxy's matching from its 1.14.0 source, not observed on
a daemon; `tests/integration/test_socket_proxy.py` was written and not run against a
stack.
OPS-GUARD-11 was added for issue #1310 with its unit and functional tests run (every
line shape checked against real `docker compose config`, no daemon); the review ran
`make init` then a stack start in an isolated compose project, which no automated suite
does.
OPS-GUARD-18 was added for issue #1737 with its unit tests run; it is a static
repository guard, so functional, integration, load, and browser tests do not apply.
OPS-GUARD-19 was added for issue #2039 with its unit tests run against stub `docker`,
`ss`, and `sudo`. The holder was observed once, on a dispatched nightly run that failed
at "Start stack": `outbound-proxy` listening on 127.0.0.2:443 (`sudo ss -tanup` and
`lsof` on the runner). The new ports are exercised by the CI `integration` job and
the nightly themselves, whose suites (integration, contract, smoke, e2e, OIDC, load)
all run against them; no separate load or browser test applies.
OPS-GUARD-20 was added for issue #2040 with its unit tests run. The mechanism was
measured on throwaway gateways (`traefik:v3.8.0`, containers named `herd-2040-*`, bound to
127.0.0.1). Without the flag a 75 second upload was cut at 60 seconds over HTTP/1.1 (a 504
in two runs, a 499 in a third) and over HTTP/2 (a 504), the service behind seeing 12 of 15
bytes; with the flag set to 900 seconds, and again to 300, both were answered 200 with all
15 bytes. A slow answer was not cut: 50, 75, 130, and 320 seconds under the default, GET
and POST, over both protocols, and 130 seconds under 300. No stack test exercises it,
since no HERD route can be made to read a body for over a minute without a fault seam;
load and browser tests do not apply to one timeout value.

OPS-GUARD-21 was added for issue #2256 with its unit tests run and a bare read added to
and removed from each service it newly scans; it is a static repository guard, so
functional, integration, load, and browser tests do not apply to it. The reads it covers
have their unit and functional tests beside their own rules; no stack test makes a HERD
service answer an unusable body, since none can be made to.

OPS-GUARD-22 was added with its unit tests run; it is a static repository guard, so
functional, integration, load, and browser tests do not apply to it.

OPS-GUARD-15 to OPS-GUARD-17 (issue #1332) were written with their `tests/unit/` guards run
and a production `vite build` read for the policy's sources. The stack-free browser tests
(`tests/e2e/test_smoke_checks_playwright.py` and `tests/e2e/test_editor_checks_playwright.py`)
were run in Chromium 159 (Playwright 1.65.3, the versions the lock pins). The review of
the change opened a production build of the web app in headless Chromium under exactly
the policy and saw no violation on the smoke routes. The Traefik configuration was not
loaded by Traefik, and `tests/integration/test_gateway_security_headers.py` and the smoke
pass against a stack (`tests/e2e/test_smoke_playwright.py`) were written, not run. Load
tests do not apply: the headers are fixed text added to every answer.

OPS-NATS-16 (issue #1350) was written with its unit tests and the two services' real
client tests run (a closed port, then a listener on it); the live test
`tests/integration/test_consumer_start_retry_live.py` runs in CI's `integration` job
against the CI stack, not on the host that wrote it. Load and browser tests do not
apply: the retry runs once per failed start, before any event.

OPS-POOL-1 and OPS-CORS-1 were written with the acl, reservations, secrets, user-profile, and common suites
and the `tests/unit/` guards run; no stack was started, so neither was seen through
the gateway, and no load or browser test applies: both are fixed when a process
starts.

OPS-SCHEMA-11 to OPS-SCHEMA-15 (issue #1349) were written with their unit, socket, and
wiring tests run and their live-Postgres suite run against a throwaway PostgreSQL 16;
OPS-SCHEMA-15's reloader exclusion was run with uvicorn on the host, not in a container;
`tests/integration/test_schema_heads_after_start.py` was written, not run, and no stack
was started or upgraded in place for them. Load and browser tests do not apply: the
upgrade runs once per start, before any request is served.

OPS-SCHEMA-16 (issue #1830) was written with its unit tests and its repo-root guard run,
and the migration parity and upgrade-at-start live-Postgres suites, whose child
processes no longer set `DB_SCHEMA`, run against a throwaway PostgreSQL 16. No stack was
started for it. Functional, load, and browser tests do not apply: no route or request
path changes, and on a compose stack `DB_SCHEMA` is set, so nothing changes there.

OPS-POLL-17 (issues #2276 and #2277) and the recovery rule of OPS-POLL-11 (issue #2329) were
written with their unit and functional suites run, and their live-Postgres suites run
against a throwaway PostgreSQL 16. The stack test
`test_a_device_that_fails_once_and_recovers_sends_no_notification` runs in CI's
`integration` job.
No load run was made: per `HEALTH_POLL_REGISTRY_REFRESH_SECONDS` in each poller the refresh
adds two reads of the health rows without a lock, no longer inserts for devices that have
a row, and makes one lock statement and one batch of updates for each 500 rows it pulls.
The ticks between two refreshes are unchanged. No page changes, so no browser test applies.

## 13. Known limits and gaps

### Open defects

- Issue #2372: a filter, sort, or rows per page whose save failed is sent again over a newer
  value that another tab of the account stored in between (OPS-PREF-15).

(#1577 is resolved by OPS-REPORT-11, OPS-REPORT-12, and OPS-REPORT-14; #2216 and
#2278 by OPS-POLL-4; #2276 and #2277 by OPS-POLL-17.)

### Limits by decision

- `/health` is a liveness answer only (OPS-LIVE-1); there is no readiness route and no
  built-in metrics stack. Recorded in [OPERATIONS.md](../OPERATIONS.md) (Healthchecks
  and monitoring: "There is no built-in Prometheus/Grafana stack").
- A managed schema gets new tables only from its Alembic chain, at start or by
  `make migrate`, never from `create_all` (OPS-SCHEMA-3). Recorded in issue #419 and
  [OPERATIONS.md](../OPERATIONS.md) (Upgrade path).
- `make migrate` takes no startup lock (OPS-SCHEMA-12): it execs `alembic upgrade head` in
  the running container, which finds a started service's schema at its head. Recorded in
  the Makefile's comment above `migrate`.
- An upgrade at start longer than the healthcheck's allowance (about 70 to 85 seconds) still
  finishes, but `docker compose up` reports the services that wait on it as failed to
  start (OPS-SCHEMA-11); `make prod` again starts them. Recorded in
  [OPERATIONS.md](../OPERATIONS.md) (Upgrade path).
- A stamp with no model table present is reported, never upgraded or refused
  (OPS-SCHEMA-5, OPS-SCHEMA-11), by decision: it keeps issue #419's warn-and-start. An
  upgrade replays only the revisions after the stamp, so it would not recreate the
  tables of the stamp's own revision and those before it. The hole that remains: a
  schema stamped behind the head at a revision that creates no model table
  (integration's 0001 creates only its schema), a state startup itself never produces,
  starts with no tables and the warning although an upgrade would
  repair it. Recorded in the docstring of `decide_start_step`.
- The dev and gate stacks keep no JetStream state across a recreate, and the relay does
  not republish an event the broker acknowledged (OPS-NATS-13, OPS-OUTBOX-14). Recorded
  in issue #620 and [OPERATIONS.md](../OPERATIONS.md) (JetStream durability).
- No durable carries `backoff`; delays come from the NAK schedule (OPS-NATS-7). Recorded
  in issue #895.
- The integration service's OpenAPI version is the `/api/v1` contract version, and its
  `/version` route is left out of that document (OPS-VER-4). Recorded in issue #846.
- The config service carries its own copy of the version helper and imports nothing
  from `herd_common` (OPS-VER-5). Recorded in issue #846 and the module docstring of
  `services/config/app/version.py`.
- Secret deletion has no force flag; the referencing hypervisor must be re-pointed first
  (OPS-SECRET-13). Recorded in issue #456.
- No admin, superadmin included, can reveal, replace, or delete a secret a service
  manages (OPS-SECRET-21); only its manager changes or removes it, and the manager name
  the internal delete takes is a guard against mistakes, not an identity, since every
  service holds the same internal token (OPS-SECRET-23). Recorded in issue #1650.
- A lost secret key-encryption key makes stored secrets unrecoverable (OPS-SECRET-15).
  Recorded in [OPERATIONS.md](../OPERATIONS.md) (Secrets-service key rotation).
- The fleet section's utilization is not clamped at 100 percent (OPS-REPORT-10).
  Recorded in the docstring of `_build_fleet_section`.
- A user in several groups counts in each group's line (OPS-REPORT-5). Recorded in the
  comment in `rollup_by_group`.
- Config login attempt counts live in one config process: a restart clears them,
  replicas count separately, and a cross-source wait applies to the operator too
  (OPS-CONFIG-22). Recorded in the module docstring of
  `services/config/app/login_limits.py`.
- The restarter and the socket proxy run as root inside their containers, because the
  host's Docker socket is root-owned; both are hardened instead (OPS-GUARD-6,
  OPS-GUARD-7, OPS-GUARD-14). Recorded in
  [ADR 0017](../design/0017-config-restart-without-the-docker-socket.md).
- Traefik's discovery reads through the socket proxy include a container inspect, which
  returns the container's environment, of every container on the host, so a flaw in
  Traefik can still read other containers' settings, though it can change none
  (OPS-GUARD-14). The proxy judges a request by method and path only: it does not check
  the query string, so the container list and the inspect accept `size=1` (the daemon
  then computes container sizes, reading the host's disk) and the event stream accepts
  `since=` (past events the daemon still holds); the event stream covers every
  container on the host, and an exec event carries the command line the exec ran. The
  proxy's read-only mount of the socket protects nothing by itself, since a read-only
  bind mount does not stop a `connect` to a socket; the protection is the filtering.
  Recorded in
  [ADR 0017](../design/0017-config-restart-without-the-docker-socket.md), "Addendum:
  Traefik behind a read-only socket proxy".
- The config service's restart set is an allowlist (OPS-CONFIG-14): a new service is
  not restarted until it mounts the config file, when the guard makes the list follow.
  Recorded in [ADR 0017](../design/0017-config-restart-without-the-docker-socket.md).
- The config session ends on every config-service restart unless
  `CONFIG_SESSION_SECRET` is set (OPS-CONFIG-17), and when its password is changed or replaced either way
  (OPS-CONFIG-40). Recorded in issue #246 and the
  docstring of `_load_session_secret`.
- The config service installs the shared 422 handler without the body check for a
  lone surrogate (OPS-VALID-4, OPS-VALID-6): its password routes keep their own answers
  (OPS-CONFIG-8) and its settings save refuses one itself (OPS-CONFIG-31). Recorded in
  the module docstrings of `herd_common.validation_errors` and
  `services/config/app/validation_errors.py`.
- A secret stored with a lone surrogate before OPS-SECRET-1 refused one answers a 409 on
  every reveal until an admin replaces its data; there is no sweep that lists such
  secrets (OPS-SECRET-19). Recorded in issue #1456.
- The body limit lives in each service, not the gateway (issue #1466, the owner's
  option (b)): Traefik still forwards a body of any size, and each service refuses it
  at its first read (OPS-VALID-9). A route that never reads its body is not refused,
  since the route reads nothing of it. The limit bounds memory and parsing, not
  bandwidth: the server reads and discards what is left of a refused body, so a
  client may still send any number of bytes over a connection. Recorded in the module
  docstring of `herd_common.validation_errors`.
- A route that streams its answer without reading its body, given a body over the
  limit, does not answer as before: behind the request logger a declared body ends in
  a 500 (`RuntimeError: No response returned.`) and a chunked one cuts the stream
  short; nothing of the body reaches the route (OPS-VALID-9). No HERD route streams
  without a body parameter, and the wiring guard fails on one that is not listed by
  decision (issue #1483 kept the limit and added the guard). Recorded in the tests
  named for it in `services/common/tests/test_request_body_limit.py` and in issue
  #1483.
- A client that sends `Expect: 100-continue` with an over-limit `Content-Length` gets
  the 413 without a `100 Continue`; reusing that connection without sending the body
  would have its next request read as the refused body (OPS-VALID-9). Recorded in
  OPS-VALID-9.
- A crafted body that grows when it is parsed and written again (numbers in exponent
  form) can still be refused by the service it is forwarded to, which answers 413 and
  the sender relays a 4xx (OPS-VALID-12); the envelope covers what the senders add, not
  that growth. Recorded in issue #1466.
- A bulk import's file work runs off the event loop (INV-BULK-27, TOPO-BULK-23), except
  each single C call within it (the whole-file JSON decode and the surrogate scan's
  serialization, from about 20 ms to about 130 ms and from about 35 ms to about 75 ms for a 10 MiB file on one core, more the smaller and more numerous its items; on Python 3.13 and later a JSON export's render is one such call as well), but its row
  loop does not. Each row's schema checks and writes on inventory, and each topology's
  canvas rewrite and validation on cabling, run on the event loop between that row's
  queries, so a single row as large as the file holds the loop for that row's work, as
  an interactive save of that size does. Rows rejected before any query (an unknown
  template or a missing name on inventory; a missing name or unresolved device names on
  cabling) run with no await between them, and so does building and serializing the
  report, so a file of many such rows holds the loop for all of them. The longest stall
  measured on one core, the same before and after issue #1417: about 1.1 s on
  inventory; on cabling about 1.7 s for rows with no name imported by a non-admin,
  about 0.8 s for rows with unresolved device names, and about 0.59 s for one canvas as
  large as the file. Recorded in INV-BULK-27 and TOPO-BULK-23.
- A multipart upload that the body limit refuses part way through its read (sent
  chunked, or declaring less than it sends) leaves the temporary file Starlette spooled
  it to open until the object is freed, not when the 413 is sent: Starlette's parser
  closes its files only when the parse fails with its own error. The file holds at
  most the route's limit. Recorded in the tests named
  `test_an_import_body_over_its_limit_is_413_however_it_is_sent` in
  `services/inventory/tests/test_request_body_limit.py` and
  `services/cabling/tests/test_request_body_limit.py`.

### Rules with no test

- OPS-BUILD-1: the Makefile's build identifier and date.
- OPS-SET-9: settings read once at import.
- OPS-OUTBOX-14: the relay does not republish an acknowledged event.
- OPS-NATS-13: JetStream store durability under `make prod`.
