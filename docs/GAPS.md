# Testing Gaps

Tracking doc for test coverage not yet implemented. Shipped work lives under
the usual service test directories; this file is the backlog.

Last audit: 2026-05-04, refreshed 2026-11-13. When you close a gap, delete the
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
  request bodies the UI builds inline are not compared at all (33 of the 61 schemas in the
  map's two request-body groups are bodies the UI sends, such as `auth.SetRoleRequest` and
  `cabling.PathfindRequest`); it checks each type against the schema the map names, not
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

- **[MEDIUM] Execution consumer: inventory/cabling 5xx during fetch.** Covered
  in principle by the existing transient-error NAK test, but no concrete test
  drives an HTTP 5xx from `_fetch_device` / `_fetch_fork_intended_wires`
  through to NAK and then DLQ after max-deliver. Target: extend
  `services/execution/tests/test_nats_consumer.py`.

## AI orchestrator

- **[MEDIUM] committer.py rollback edge cases.** `test_commit.py` covers the
  canvas-save-fail and reservation-fail rollback paths. Not covered: rollback
  when the rollback DELETE itself fails (what does the user see?), and
  rollback when the /execute admin-required path is hit on a partial commit.
- **[LOW] Malformed model output: a proposal missing required keys.**
  `services/ai-orchestrator/app/services/extractor.py` reads uploaded files and
  never sees model output, so it is not where this gap lives. A forced
  `propose_topology` tool_use block whose input lacks a required key (`purpose`,
  `devices`, or `edges` of `GenerateResponse`) reaches `GenerateResponse.model_validate`
  in `generator.py`, which answers 502 `AI returned a response that did not match
  the expected schema`. The only test of that branch,
  `test_generate_schema_violation_never_leaks_offending_input` in `test_generate.py`,
  sends a wrongly typed `purpose` with every key present; no test omits a key. What
  `test_ai_client.py` covers on the `ai_client.py` side is an empty content list and
  a text block that is not JSON (`AI did not return a tool_use block`), both asserted
  as a bare `AIError` without the message.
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
covering the Routing panel's editor-level wiring (badge, validation toasts, the
unsaved-routing-changes warning). `TopologyEditorPage.tsx` itself is now at 96.7% lines.

- [HIGH] `frontend/src/pages/ReservationCalendarPage.tsx`: its suite
  (`ReservationCalendarPage.test.tsx`, issue #1000) pins only the could-not-load
  state on a 503 and the empty-range message. Calendar rendering, month navigation,
  and reservation-click handling are still untested.

Measured frontend coverage at the v0.9.0 release gate is 97.64% lines (96.32% statements, 93.51% branches, 95.41% functions; 9,653 tests, 293 test files).
Measured backend line coverage at the same gate is 96.9% (38,305 statements, 1,189 missed), with every service at 91.6% or higher; the coverage target is 85% or more per backend service, and `make coverage` prints the current per-service report.
Suite sizes the README carried until 2026-12-07, last counted on 2026-11-30: over 22,000 backend unit tests across the 13 backend suites and the repo-root suite, over 3,500 frontend tests, 364 cross-service integration tests, and 373 end-to-end browser tests across Selenium and Playwright.
The per-file percentages below date from the 2026-09-09 refresh or the issue named beside them and were not updated for v0.7.0, v0.8.0, or v0.9.0; the v0.9.0 gate's per-file report puts several of them above 85% (for example `ConfigPage.tsx` at 92.5% and `UserManagementTable.tsx` at 100%), so treat the list as stale until it is re-measured.
The files below 85% lines, all predating v0.2.0, grouped by area with a note on
what a test would still need to cover:

- [MEDIUM] `frontend/src/pages/ConfigPage.tsx` (30.6%): has a suite covering
  initial render, but the save-and-restart flow (compose-project self-check plus
  restart confirmation) is untested.
- [LOW] `frontend/src/App.tsx`: `src/test/App.test.tsx` (issue #942) now mounts it
  and pins the `Toaster` placement. `ErrorBoundary` and the per-route
  `RouteErrorBoundary` (issue #1344) have suites of their own, and `routes.test.tsx`
  walks the route table without rendering it. `src/test/lazyRoutes.test.tsx` (issue
  #1340) renders the real route table through a data router, with the pages it opens
  replaced by stubs; the real pages under the real table are still exercised only
  through the browser suites.
- [LOW] Device-config panels: `frontend/src/components/device-config/DeviceConfigSection.tsx`
  (82.4% of lines since issue #1098, which added the Apply dialog and Restore refusal
  tests) and `frontend/src/components/device-config/ApplyJobsPanel.tsx` (100%, its own
  suite `ApplyJobsPanel.test.tsx` since #1098). The view and diff modals' loading
  states are the untested remainder; the browser journey stays with the E2E section
  below.
- [MEDIUM] AI assistant tab: `frontend/src/components/reservations/AIAssistantTab.tsx`
  (77.8% before issue #1338, has a suite). Issue #1338 made it the only assistant UI
  and deleted the single-shot form; its suite gained the
  pre-stream status map, the expired-conversation reset, and the per-reservation
  conversation id across a remount. The coverage figure was not re-measured.
- [LOW] Topology editor and canvas dialogs: `frontend/src/components/topology-editor/AIDialog.tsx`
  (52.6%, has a suite), `frontend/src/components/topology-editor/VersionDiffDialog.tsx`
  (63.6%, has a suite), `frontend/src/components/topology-editor/RestoreConfirmDialog.tsx`
  (77.8%, no suite of its own, exercised only through the `TopologyEditorPage`
  suites that mount it), and `frontend/src/components/ui/FloatingPanel.tsx`
  (40.6%, same: no direct suite).
- [LOW] `frontend/src/components/devices/PortsSection.tsx` (68.4%) and
  `frontend/src/components/devices/DynamicFieldRenderer.tsx` (83.3%): both have a
  targeted suite; validation and edge-case branches are the remainder.
- [MEDIUM] `frontend/src/components/admin/UserManagementTable.tsx` (0%):
  `UsersPage.test.tsx` mocks it out entirely rather than rendering it, so its
  fetch, sort, and promote/demote actions have no test at all.
- [LOW] `frontend/src/components/NotificationBell.tsx` (76.2% since issue #1076,
  which added mark read, delete, and keyboard tests) and
  `frontend/src/components/ui/BulkImportExport.tsx` (83.3%): both have a
  targeted suite; the outside-click close, the Settings link, and the
  export-format branches are the remainder.

A file with no test importing it (`App.tsx`, and effectively
`UserManagementTable.tsx`) now shows 0% rather than being omitted from the report:
PR #658 switched the vitest coverage config to include-based reporting, so an
untested file surfaces at 0% instead of staying invisible.

`CreateReservationModal`, `ReservationDetailModal`, `AIProposalBar`,
`AICommitDialog`, `EditDevicesModal`, `AppLayout`, and `FieldRow` all carry
targeted suites above the 85% line-coverage threshold; no gap. The dead `TopologyEditor`
component was deleted in issue #489, and the dead `DeviceDetailModal` component
was deleted in PR #600; device detail is rendered by `DevicePage.tsx` as a full
page, not a modal.

## Frontend: API clients

Tests live under `frontend/src/test/api/`; every client under `frontend/src/api/`
now has a test file (the 2026-08-30 batch added `recipes.ts`, now 100%). Four
clients have a suite but stay below 85% lines on error and edge-case branches:

- [MEDIUM] `api/deviceConfig.ts` (71.4%), `api/notifications.ts` (72.4%).
- [LOW] `api/config.ts` (80.0%), `api/reporting.ts` (82.6%).

## Frontend: stores and hooks

- All four stores under `frontend/src/stores/` (`authStore`, `configStore`,
  `preferencesStore`, `topologyStore`) now carry tests; no gap.
- The four hooks under `frontend/src/hooks/` carry tests: `useForkAutosave`,
  `useForkVersionPreview`, and `usePurposeSuggestion` in `frontend/src/test/hooks/`,
  and `useRouteTitle` (issue #1317) through `AppLayout.test.tsx`; no gap.

## E2E

`tests/e2e/` has 93 test files and 468 tests across Selenium and Playwright (the
three in `test_oidc_login_playwright.py` run only in the OIDC-mode stack phase and
skip as exempt elsewhere; the 2026-11-12 nightly collected 221 unseeded: 157 passed, 63 skipped, 1 failed; the v0.7.0 release gate ran 206: 148 passed and 58 skipped unseeded, 202 passed and 4 exempt skips seeded; the v0.8.0 release gate ran the 11 tests marked for the empty stack unseeded, all passed, and 443 passed and 7 exempt skips seeded; the v0.9.0 release gate ran the same 11 unseeded, all passed, and 461 passed and 7 exempt skips seeded; see README.md's Testing section; since issue #1307 the unseeded pass runs only the tests marked `empty_stack` and the seeded pass the whole suite, docs/specs/TESTING.md). Remaining UI gaps:

- [HIGH] AI Generate generate-to-commit flow. `tests/e2e/test_ai_generate_dialog.py`
  covers opening the dialog, the empty-prompt disabled state, and escape-to-close,
  but submitting a prompt, accepting the proposal, and committing is not driven in a
  browser. Since issue #1408 the gate, CI, and nightly stacks answer the LLM call from
  the scripted AI mock (`docker-compose.ai-mock.yml`), so the flow can now be written
  against a fixed proposal; the integration tests in
  `tests/integration/test_ai_generate_uploads.py` drive `/generate` on that stack, and
  `tests/integration/test_ai_status.py::test_ai_generate_succeeds_when_provider_configured`
  on any stack with a provider.
- [LOW] Device-config apply UI flow, remainder. `tests/e2e/test_device_config_apply_playwright.py`
  (issue #1100) drives Apply now, Schedule (watched in the Scheduled applies panel
  until the scheduler fires it), Cancel from the panel, and the dry-run review's
  Confirm, each read back through the API. Not driven in a browser: a push that
  reaches a real device (the device page offers no dry run, so both its pushes go
  to a device with no `HERD_ip`; the live push is `docs/MANUAL_TESTING.md` M1), the
  review's Cancel dry-run button, and a refused confirm (both pinned by
  `frontend/src/test/components/AIApplyConfirmModal.test.tsx`).
- [MEDIUM] Pathfind UI: "Find Path" button, result rendering, dedup display.
- [MEDIUM] Device detail modal edit workflows (not the passive view already tested).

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
`OidcLoginUser` (ADR 0016 phase 5b) drives the single sign-on chain through the OIDC
test provider, only in the OIDC-mode stack phase (`HERD_LOAD_OIDC=1`); a 30 s run of
five users, so it shows the chain holds under concurrency and the flow table is
pruned, not a throughput figure.
Since issue #1305 `make test-load` also fails on a p95 over budget, but only for the
eight rows of `tests/load/p95_budgets.json` (see docs/LOAD_TESTING.md, "p95 latency
budgets", which has the numbers for each row from the 15 green nightlies the table
came from). Since issue #1739 a budget is 1.5 times the row's worst green p95, never
under 250 ms, rounded up to the step to which locust records a time of that size. The
seven rows at the 250 ms floor are judged only against it: an added delay fails every
one of those runs only once it is over 226 to 251 ms, by row (a 2 s delay always does),
and a slowdown only once it is large (a threefold slowdown of the topology list failed
3 of the 15 runs); the login, at 1200 ms, needs an added delay over 800 ms to fail
every run, or a slowdown over 2.2 times to fail half.
Busy rows with no budget, judged by nothing but request errors:

- `GET /api/reservations/calendar` (18 to 30 requests a run over its per-window
  rows, 21 or more in 12 of the 15 runs) and `GET /api/inventory/templates` (20 to
  41; 21 or more in 14 of the 15): too few requests in some runs.
- `POST /api/reservations/ [create]` (5 to 18) and
  `POST /api/reservations/ [create several]` (issue #1351; 8 to 20): under 21 in
  every one of the 15 runs.
- The rows added after every stored run (`NOT_IN_THE_DATA` in
  `tests/load/p95_budgets.py`): no stored run recorded them. Of these only the two
  edits of `ReservationEditor` are sent often enough for a budget (over 50 a run); the
  availability check, the activity reads, the 500-row list, the yearly report, and the
  names reads stay under 21 in most runs.

Since issue #2230 a row is judged from its own runs: it has a budget once five stored
runs recorded it, each with at least 21 requests, and one run of 1 to 20 keeps it out
for good. So the rows above stay out at the one-minute run length and their present
weights; each refresh of the data (`uv run python tests/load/p95_budgets.py`,
docs/LOAD_TESTING.md, "Refreshing the data") budgets any that qualify.
Missing coverage:

- [MEDIUM] Reservation writes other than create, edit, and release: the purpose category,
  the long-running declaration, the fork's draft save, fork save, and version restore,
  and the wiring retry.
- [MEDIUM] Topology write endpoints (update other than `LargeCanvasSaver`'s repeated
  save of one unchanged canvas, versions) beyond the bulk export path.
- [MEDIUM] Drivers: list, upload, download.
- [LOW] Reporting, pathfinding, AI.

## Suites that never run in GitHub CI

Each suite below skips unless an environment variable or a reachable server says
otherwise, and no GitHub workflow supplies it, so a green PR check and a green
nightly say nothing about them.

- **[MEDIUM] Live-LDAP auth suite.** `services/auth/tests/test_ldap_service_live.py`
  (51 test functions, 69 collected items) skips through its module `pytestmark`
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
