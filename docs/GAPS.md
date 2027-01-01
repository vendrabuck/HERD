# Testing Gaps

Tracking doc for test coverage not yet implemented. Shipped work lives under
the usual service test directories; this file is the backlog.

Last audit: 2026-05-04, refreshed 2026-12-23. When you close a gap, delete the
entry. When a new one surfaces, add it with a severity tag (CRITICAL, HIGH,
MEDIUM, LOW) and a concrete target file path.

## Contract and drift

- **[MEDIUM] Generated TypeScript types.** No pipeline generates `frontend/src/types/*`
  from the backend OpenAPI; the types are written by hand. Since issue #1322 a key-level
  guard, `frontend/src/test/contract/apiTypeDrift.test.ts` (run by `npm test`, so by CI's
  `frontend` job), compares every exported shape in `frontend/src/types/` and
  `frontend/src/api/` with the committed snapshots in `tests/contract/snapshots/`, which
  CI's `integration` job keeps equal to each live service: a key the backend sends that a
  response type lacks, a key a type has that the schema lacks, a new exported type, and a
  new snapshot schema each fail it until mapped or exempted with a reason in
  `frontend/src/test/contract/apiTypeMap.ts`. What remains: the guard compares key NAMES
  only (no value types, nullability, array items, or `?` against `required`, which the
  snapshots cannot carry); it compares only exported shapes declared in those two
  folders, so a type declared elsewhere (`OidcExchangeResult` in `frontend/src/lib/sso.ts`),
  an inline anonymous type on a call (the token refresh in `frontend/src/api/client.ts`),
  and a nested inline object (`PurposePreviewRequest.dynamic_requests`) are not compared;
  request bodies the UI builds inline are not compared at all (the map lists them in the
  first request-body group of its `unmappedSchemas`, such as `auth.SetRoleRequest` and
  `cabling.PathfindBatchRequest`); it checks each type against the schema the map names, not
  which type a call uses for which route (the snapshots record no route-to-schema link and
  store `items` only as `array`), so a list call typed `PaginatedResponse<TopologyDetail>`
  would pass; a snapshot schema with no properties and a `type` of `object` is read as an
  empty object, although the snapshot writer also records a schema with no `type` (a
  RootModel union) that way; and the forward-generation step itself (for example `openapi-typescript` against each service's
  live `openapi.json` during the contract refresh, re-exported from `frontend/src/types/`)
  is still missing.

## Security and cross-cutting

- **[MEDIUM] TLS/Traefik cert chain verification.** No test verifies that
  `https://localhost` serves the expected cert chain or that
  `infra/traefik/dynamic.yml` loads it (the static configuration, the
  `traefik` command in `docker-compose.yml`, is pinned by
  `tests/unit/test_gateway_ports_guard.py`; the private key is not tracked,
  issue #1239). Target: a small integration check that
  fetches `/api/auth/health` with `verify=True` against the certificate `make certs` writes.
- **[LOW] Alembic downgrade per revision.** Since issue #1348,
  `services/common/tests/test_migration_model_parity_live_pg.py` (the gates, the
  nightly, and CI's `integration` job) runs every chain's `alembic upgrade head`
  from an empty schema, compares the result with what the models build, and runs
  `alembic downgrade base`, reporting anything it leaves behind. Not run: a
  `downgrade -1` and re-upgrade at each revision, and a second upgrade after the
  downgrade to base, which fails today for auth, inventory, and reservations because
  their 0001 `downgrade()` drops the tables and not the enum types (listed in the
  suite's `ALLOWED_DIFFERENCES`; fixing it means editing shipped revisions). No
  install runs a downgrade. Target, if wanted: a per-revision down-and-up walk in the
  same child process.
- **[LOW] OIDC break-glass ON against a running stack (by decision, ADR 0016
  phase 5b).** `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN=true` is exercised at the
  functional level only (`services/auth/tests/test_oidc_break_glass.py`, phase 3),
  not against a running stack: `_gate-oidc-stack-tests` recreates the gate's auth
  with the switch OFF, and `tests/integration/test_oidc_auth.py` proves the seeded
  superadmin's password login is refused there. A second recreate of the gate auth
  service with the switch on costs a full restart cycle for one branch, so it was
  left out by decision. Target, if it is ever wanted: a second recreate inside the
  same phase, after the OFF suites, with one integration test admitting the
  seeded superadmin and refusing a local user.
- **[MEDIUM] DB enum rejection on Postgres.** `services/inventory/tests/test_storage_constraints.py`
  covers uniqueness, FK, and cascade on SQLite; Postgres-native enum rejection
  of out-of-range values is not exercised. Target: gate a Postgres fixture in
  the inventory integration flow and add `test_invalid_enum_rejected_by_postgres`.

## NATS and background workers

- **[LOW] Execution consumer: inventory/cabling 5xx during fetch.** Each half is
  tested on its own: a 5xx from `_fetch_device` raises `TransientUpstreamError`
  (`test_fetch_device_raises_on_5xx`), and a transient error is NAKed up to the fourth
  delivery and dead-lettered at the fifth
  (`services/execution/tests/test_nats_consumer_delivery_policy.py`). No one test drives
  an HTTP 5xx from `_fetch_device` or `_fetch_fork_intended_wires` through to the NAK and
  the DLQ, and no test gives `_fetch_fork_intended_wires` a 5xx.
  Target: extend `services/execution/tests/test_nats_consumer.py`.

## AI orchestrator

- **[LOW] committer.py: a rollback that fails after a refused step.** What the person is
  told when the DELETE of the new topology fails is tested for a booking whose answer
  could not be read (`services/ai-orchestrator/tests/test_commit_peer_answers.py`). After
  a failed canvas save or a refused booking, the failed DELETE is tested only as a log
  line (`services/ai-orchestrator/tests/test_committer_error_paths.py`), not through the
  route.
- **[LOW] Malformed model output: a proposal missing required keys.**
  `services/ai-orchestrator/app/services/extractor.py` reads uploaded files and
  never sees model output, so it is not where this gap lives. A forced
  `propose_topology` tool_use block whose input lacks a required key (`purpose`,
  `devices`, or `edges` of `GenerateResponse`) reaches `GenerateResponse.model_validate`
  in `generator.py`, which answers 502 `AI returned a response that did not match
  the expected schema`. The only test of that branch,
  `test_generate_schema_violation_never_leaks_offending_input` in `test_generate.py`,
  sends a wrongly typed `purpose` with every key present; no test omits a key.
- **[LOW] The unconfigured stack.** Every stack that decides a result runs on the AI
  mock (issue #1408), so no stack-level test now proves that compose's default (no
  provider) yields a disabled stack; the unit tests named in AI-PROV-1, AI-PROV-2, and
  AI-PROV-6 of `docs/specs/ai-features.md` pin the unconfigured status and each route's
  503.

## Frontend: pages and components

Every page under `frontend/src/pages/` has at least one test file today;
`ReservationCalendarPage` was the last to get one (issue #1000). The 2026-08-30 coverage batch (PRs #650 to #660)
added direct suites for the seven pages this register used to list as untested
(`AddDevicePage`, `DeviceGroupsPage`, `GroupDetailPage`, `GroupsPage`, `UsersPage`,
`TopologyPage`, `TopologyTemplatesPage`), plus three more `TopologyEditorPage`
suites (`TopologyEditorPage.HistoryAndSave`, `TopologyEditorPage.ElementAttachAndDrop`,
`TopologyEditorPage.AIProposal`) covering the base editor flows this register used
to call out as missing: device drop, element attach, AI-proposal edge mapping,
version-history preview/restore, save-as-template, and pathfind-status reconcile.
ADR 0014 phase 2 (issue #34) added a fourth, `TopologyEditorPage.L3Routing`,
covering the Routing panel's editor-level wiring (badge, validation toasts). `TopologyEditorPage.tsx` itself was at 98.2% lines at the v0.9.2 gate.

Measured frontend coverage at the v0.9.2 release gate is 97.66% lines (96.37% statements, 93.77% branches, 95.45% functions; 9,942 tests, 297 test files).
Measured backend line coverage at the same gate is 96.9% over the 13 backend suites, with every service at 91.6% or higher; the coverage target is 85% or more per backend service, and `make coverage` prints the current per-service report.
That gate passed 45,718 tests in the backend phase (the 13 suites, the repo-root suite, the restarter, and the AI mock), 469 cross-service integration tests, and 466 browser tests on the seeded stack.

The files below 85% lines in that gate's per-file report that are still below it on
2026-12-23, with what is not run:

- [LOW] `frontend/src/components/ui/FloatingPanel.tsx` (40.6%, no suite of its own):
  dragging the panel by its title bar, and Collapse.
- [LOW] `frontend/src/components/devices/PortsSection.tsx` (74.5%, has a suite): the bulk
  port create.
- [LOW] `frontend/src/components/topology-editor/RestoreConfirmDialog.tsx` (77.8%, has a
  suite): the description and the restore-name checkbox.
- [LOW] `frontend/src/components/reservations/WiringRefusalNotice.tsx` (83.3%) and
  `frontend/src/components/admin/connections/ShareableChainsPanel.tsx` (84.2%): neither
  has a suite of its own; the pages that mount them exercise them.
- [LOW] `frontend/src/lib/topLevelNavigation.ts` (0%): one line, replaced in tests because
  jsdom does not implement navigation.

Above 85% lines and still with a gap:

- [LOW] `frontend/src/pages/ReservationCalendarPage.tsx` (93.1%, has a suite): the month
  view, Prev, and the status filter's checkboxes. No browser test uses them either.

A file with no test importing it shows 0% rather than being left out of the report, since
the vitest coverage config includes every source file (PR #658).

## Frontend: API clients

Tests live under `frontend/src/test/api/`. At the v0.9.2 gate every client under
`frontend/src/api/` is above 85% lines; no gap.

## Frontend: stores and hooks

- All four stores under `frontend/src/stores/` (`authStore`, `configStore`,
  `preferencesStore`, `topologyStore`) now carry tests; no gap.
- The hooks under `frontend/src/hooks/` have suites in `frontend/src/test/hooks/` or are
  exercised through the pages that use them, and none is below 85% lines; no gap.

## E2E

`tests/e2e/` had 115 test files and 537 tests across Selenium and Playwright on
2026-12-28 (the three in `test_oidc_login_playwright.py` run only in the OIDC-mode stack phase and skip as
exempt elsewhere). The v0.9.2 release gate ran the 11 tests marked for the empty stack
unseeded, all passed, and then the whole suite seeded: 466 passed and 7 exempt skips. Since
issue #1307 the unseeded pass runs only the tests marked `empty_stack` and the seeded pass
the whole suite (docs/specs/TESTING.md). Remaining UI gaps:

- [MEDIUM] AI Generate: the commit itself. `tests/e2e/test_ai_generate_window_playwright.py`
  submits a prompt on the AI mock stack, accepts the proposal, and reads the commit dialog,
  then cancels it. `tests/e2e/test_ai_commit_outcome_playwright.py` presses the dialog's
  commit button and reads back the topology and the reservation, but drops the answer. No
  browser test sees the page after a commit that is answered.
- [LOW] Device-config apply UI flow, remainder. `tests/e2e/test_device_config_apply_playwright.py`
  (issue #1100) drives Apply now, Schedule (watched in the Scheduled applies panel
  until the scheduler fires it), Cancel from the panel, and the dry-run review's
  Confirm, each read back through the API. Not driven in a browser: a push that
  reaches a real device (the device page offers no dry run, so both its pushes go
  to a device with no `HERD_ip`; the live push is `docs/MANUAL_TESTING.md` M1), the
  review's Cancel dry-run button, and a refused confirm (both pinned by
  `frontend/src/test/components/AIApplyConfirmModal.test.tsx`).
- [LOW] Editing a device on its page, remainder. `tests/e2e/test_device_untyped_field_values_playwright.py`
  changes a text field through the page's edit form, saves it, and reads the device back, on
  a device that also holds a value its template no longer defines. No browser test changes a
  device's name, topology type, or status there.

## Load tests

`tests/load/locustfile.py` covers auth login, reservations, inventory list/detail,
reservation edits (`ReservationEditor`: device set and end time, issue #2230), templates
list, ACL check, bulk export (devices/templates/topologies, JSON and CSV,
plus a dry-run import), notifications (unread-count, list, preferences write), a
routed-topology validation task, bulk connection creation (`POST /connections/bulk`),
and device configuration (`DeviceConfigUser`: config versions, the config-schema
proxy, and the apply-job list on a device of its own; no apply or schedule), the
login attempt limit (`LoginLimitProbe`), bodies over the request body limit
(`OversizedBodySender`), and a canvas save over the default limit (`LargeCanvasSaver`:
it creates one topology, saves the same large canvas to it, and deletes it).
`SlowDriverCaller` (issue #2386) runs alone, only under `make test-load-slow-drivers`,
`DevicePlanner` (issue #2592) only under `make test-load-device-plans`, `AssistantCrowd`
(issue #2557) only under `make test-load-assistant-turns`, and `ImportRehearser` (issue
#2610) only under `make test-load-import-rehearsals`; no gate calls any of them.
`OidcLoginUser` (ADR 0016 phase 5b) drives the single sign-on chain through the OIDC
test provider, only in the OIDC-mode stack phase (`HERD_LOAD_OIDC=1`); a 30 s run of
five users, so it shows the chain holds under concurrency and the flow table is
pruned, not a throughput figure.
Since issue #1305 `make test-load` also fails on a p95 over budget, but only for the
twelve rows of `tests/load/p95_budgets.json` (see docs/LOAD_TESTING.md, "p95 latency
budgets", which has the numbers for each row from the 15 green nightlies the table came
from). Since issue #1739 a budget is 1.5 times the row's worst green p95, never under 250
ms, rounded up to the step to which locust records a time of that size. The nine rows at
the 250 ms floor are judged only against it: an added delay fails every one of those runs
only once it is over 226 to 251 ms, by row (a 2 s delay does, as long as it leaves the row
at least 5 requests in the run), and a slowdown only once it is large (a threefold
slowdown of the topology list failed 3 of the 15 runs); the login, at 1200 ms, needs an
added delay over 800 ms to fail every run, or a slowdown over 2.2 times to fail half.
Since issue #2304 a budgeted row with 1 to 20 requests in a run fails only when it has at
least 5 and their median is over the budget, and is otherwise reported and not judged in
that run: four of the twelve rows (the templates list, the reservations calendar, the
single ACL check, and the release) were that thin in 1 to 5 of the 15 runs, and a few slow
answers there pass.
Busy rows with no budget, judged by nothing but request errors:

- `DELETE /api/cabling/connections/[id]` (11 to 25 requests a run, 21 or more in 3 of the
  15 runs), `GET /api/inventory/drivers/[id]/download` (9 to 23, 3 of the 15),
  `GET /api/notifications/notifications?limit=50&offset=0` (12 to 23, 3 of the 15),
  `GET /api/cabling/topologies [search, owner, sort]` (9 to 26, 2 of the 15), and
  `PUT /api/cabling/topologies/[id] [large canvas save]` (18 to 21, 1 of the 15): fewer
  than the five runs with enough requests that a budget needs.
- `POST /api/reservations/ [create]` (5 to 18) and
  `POST /api/reservations/ [create several]` (issue #1351; 8 to 20): under 21 in
  every one of the 15 runs.
- The rows added after every stored run (`NOT_IN_THE_DATA` in
  `tests/load/p95_budgets.py`): no stored run recorded them. Of these only the two
  edits of `ReservationEditor` are sent often enough for a budget (over 50 a run); the
  availability check, the activity reads, the 500-row list, the yearly report, and the
  names reads stay under 21 in most runs.

Since issues #2230 and #2304 a row is judged from its own runs with at least 21 requests:
it has a budget once five stored runs recorded it that often. A budgeted row whose newest
five runs all have fewer fails the unit test on the table until its weight is raised or
its budget is given up by name. So the rows above that stay under 21 stay out at the
one-minute run length and their present weights; each refresh of the data (`uv run python
tests/load/p95_budgets.py`, docs/LOAD_TESTING.md, "Refreshing the data") budgets any that
qualify.
Missing coverage:

- [MEDIUM] Reservation writes other than create, edit, and release: the purpose category,
  the long-running declaration, the fork's draft save, fork save, and version restore,
  and the wiring retry.
- [MEDIUM] Topology write endpoints (update other than `LargeCanvasSaver`'s repeated
  save of one unchanged canvas, versions) beyond the bulk export path.
- [MEDIUM] Drivers: upload and file replacement (the list and the download are covered).
- [LOW] Pathfinding, AI. Reporting has one request, a year of utilization.

## Suites that never run in GitHub CI

Each suite below skips unless an environment variable or a reachable server says
otherwise, and no GitHub workflow supplies it, so a green PR check and a green
nightly say nothing about them.

- **[MEDIUM] Live-LDAP auth suite.** `services/auth/tests/test_ldap_service_live.py`
  skips through its module `pytestmark`
  unless `HERD_TEST_LDAP_REQUIRED` is set or a directory answers at
  `HERD_TEST_LDAP_HOST`/`HERD_TEST_LDAP_PORT`. It runs only through `make
  test-auth-ldap`, which `make master` and `make everything` call through
  `_gate-ldap-tests`. ci.yml's backend shards have no directory, so it skips there, and
  nightly.yml and ci.yml's integration job boot the directory (`make ldap-up`) but
  neither runs this suite. Target:
  a `make test-auth-ldap` step in `.github/workflows/nightly.yml` after the
  existing `make ldap-up` step.
- **[MEDIUM] Live OIDC auth suite.** `services/auth/tests/test_oidc_service_live.py`
  (11 tests, ADR 0016 phase 5a, extended by the recovery stories of #1399) skips through its module `pytestmark` unless
  `HERD_TEST_OIDC_REQUIRED` is set or a provider answers at
  `HERD_TEST_OIDC_HOST`/`HERD_TEST_OIDC_PORT`. It runs only through `make
  test-auth-oidc`, which `make master` and `make everything` call through
  `_gate-oidc-tests`. ci.yml's backend shards have no provider, so it skips there, and
  nightly.yml boots the provider (`make oidc-up`, for the OIDC-mode stack phase of
  ADR 0016 phase 5b) and ci.yml's integration job boots it too, but neither runs
  this suite. Target: a `make test-auth-oidc` step
  in `.github/workflows/nightly.yml` after the existing `make oidc-up` step.
- **[LOW] Real-model assistant tests and the AI measurements, by decision.** The
  tests marked `ai_model` run only through `make test-integration-ai`, and the
  measurements under `tests/ai_eval/` (generation, and the proposal of a device template)
  only through `make ai-eval`; both need a stack with a real provider. The nightly
  deselects the first (`-m "not ai_model"`), and no gate calls either. No measurement
  scores how a real model fills a plan of devices or maps the columns of a table (issue
  #2633).
- **[LOW] A cut recipe refinement through a stack.**
  `test_a_refinement_that_is_cut_leaves_the_draft_as_it_was` in
  `tests/integration/test_ai_cut_replies.py` skips where recipe authoring is off, and the AI
  mock stacks of the gates and of CI hold it off. Its in-process twin
  (`test_stack_twin_a_cut_refinement_leaves_the_draft`, with a canned validator) runs with the
  ai-orchestrator suite. Target: a phase that recreates ai-orchestrator with
  `AI_RECIPE_AUTHORING_ENABLED` on.
- **[LOW] Live OpenAI-compatible provider smoke.**
  `services/ai-orchestrator/tests/integration/test_vllm_live.py` (2 tests) skips
  through its module `pytestmark` unless `HERD_VLLM_BASE_URL` is set; no workflow,
  Makefile target, or compose file sets it, so it runs only by hand against a bench
  server. Target: a manual or scheduled job with a reachable OpenAI-compatible
  server, or a line in `docs/MANUAL_TESTING.md` naming when to run it.

## Notes

- All items are actionable; each has a target file or clearly-identified
  subject under test. Severity reflects impact of regression, not effort to
  implement.
- Before picking up an item, rerun the relevant service's test command
  (`make test-<svc>`) to make sure the baseline is green.
