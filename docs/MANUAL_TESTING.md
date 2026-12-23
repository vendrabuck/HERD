# Manual test plan

Test cases that are deliberately NOT automated. Each entry explains why
automation is excluded, so a future contributor does not waste effort
re-attempting it (or knows exactly what changed if the reason expires).
Run the applicable cases before a release or after changes to the named
areas; record results in the release notes or the relevant issue.

Conventions: each case lists preconditions, steps, and expected results.
"Per release" cases gate a release; "on change" cases run only when their
named area changes. The automated suites (unit, contract, integration,
e2e, load; see the Makefile targets) are the baseline and are not repeated
here.

E2E note: the `standalone-chrome` container caps concurrent sessions at 3
(`SE_NODE_MAX_SESSIONS=3`, `docker-compose.override.yml`). A pytest fixture
that creates a driver and raises before quitting it leaks a session slot
until the container is recreated (the conftest's own Selenium fixtures
register the quit as a finalizer before they log in, issue #1266, so a
login that raises there no longer leaks); within one e2e run this surfaces as later tests queuing for up
to `SE_SESSION_REQUEST_TIMEOUT` (300s) before failing to acquire a browser
session, not a clean failure at the point of the leak. Recover with
`docker compose --profile e2e up -d --force-recreate selenium`, the same
step `make test-e2e` and `make test-e2e-seeded` already run at the start of
every invocation, so a fresh `make test-e2e*` run is unaffected; the risk is
mid-run exhaustion within a single long invocation.

The container publishes the Grid (4444) and its noVNC browser view (7900) on
127.0.0.1 only (issue #964); to watch a run from another machine, forward the
port over ssh (`ssh -L 7900:127.0.0.1:7900 <host>`) and open
`http://localhost:7900` there.

## M1. FRR live-config apply (real router path)

- Why manual: needs the external network-simulator lab; netmiko over real
  SSH; CI has no hardware. The dry-run half IS automated.
- Cadence: on change to drivers/frr_mgmt/ or the execution configure path.
- Preconditions: lab reachable; `make seed-frr` run (or `make seed` with
  SEED_FRR=1 in the environment); the two lab routers up.
- Steps: from the Inventory page, open the FRR router; apply a config version
  adding a static route (live, not dry-run); open the device again and
  fetch status.
- Expected: execution run recorded SUCCESS with a per-command transcript;
  `vtysh -c "show ip route"` on the router shows the route; removing the
  route via a second apply removes it live.
- UPDATE (ADR 0010 phase 3a): this case's own Management-driver, generic
  config-apply flow against the EXTERNAL network-simulator lab is still
  manual only, since that lab is not checked in. But the EQUIVALENT live
  proof for the narrower Layer 3 Switch driver contract (`drivers/frr_l3`,
  ADR 0009/0014's reservation routing-intent path rather than a generic
  config-apply job) is now automated end to end against the checked-in NOS
  test lab (`infra/nos-test`, docs/NOS_LAB.md):
  `tests/nos_lab/test_frr_l3_via_stack_live.py`. It drives a real static
  route onto the real FRR node through HERD's own API (reservation, fork,
  execution service, driver sandbox), verifies the execution run and the
  device independently, removes the route via cancellation, and also
  proves a device-rejected route lands as a FAILED execution run. The
  nightly runs it (`make nos-test-feature`); by hand that target needs
  `make nos-up` and a running stack (see docs/NOS_LAB.md).

## M2. AI topology generate with a real model

- Why manual: output is nondeterministic; quality judgment (sensible
  wiring, plausible port choices) is a human call. The pipeline mechanics
  (gating, uploads, resolution, the assistant's tool loop) ARE automated
  against the scripted AI mock in the gates, CI, and the nightly (issue #1408),
  which proves the plumbing and nothing about a model's choices; the
  model-dependent assistant tests are the opt-in `make test-integration-ai`
  against a stack whose `.env` names a real provider.
- Cadence: on change to services/ai-orchestrator/ prompts or tools; before
  a demo.
- Preconditions: vLLM (or hosted key) configured; `/api/ai/status` reports
  configured.
- Steps: request a 3-device topology in natural language with one
  constraint (e.g. "two servers through an L1 switch"); review the ghost
  proposal; commit it.
- Expected: proposal respects inventory (no invented devices), constraint
  satisfied, commit creates topology + reservation; a second, deliberately
  impossible request (equipment not in inventory) is refused with a
  useful explanation rather than hallucinated hardware.

## M3. Recipe drafting loop quality (AI recipe authoring)

- Why manual: same nondeterminism as M2; the validation loop is automated
  but "is the generated driver sensible" is not machine-checkable.
- Cadence: on change to the recipe-authoring prompts or validator.
- Preconditions: AI_RECIPE_AUTHORING_ENABLED=true, provider configured,
  admin user.
- Steps: draft a recipe for a simple fictional hypervisor from the
  DriversPage panel; read the generated driver.py; approve and upload.
- Expected: validation report green; generated code uses only stdlib
  imports; upload lands in the driver list; a draft that failed validation
  cannot be uploaded.

## M4. Config Save and Restart, production-like scope

- Why manual: the restart-scope behavior (issue #373, PR #383) is about
  OTHER compose projects on the host, and CI runs no second project.
  Since issue #1326 the scoping lives in the restarter (`infra/restarter/`),
  whose unit tests pin it against a fake Docker daemon that lists other
  projects' containers, and nightly.yml runs the single-project restart
  for real; this check is the one against a real second project.
- Cadence: on change to `infra/restarter/` or to the config service's
  restart client.
- Preconditions: HERD up via `make prod`; a second unrelated compose
  project running on the same host.
- Steps: change a schema key in the config UI; Save and Restart; watch
  `docker ps` timestamps for both projects.
- Expected: only the eleven HERD services that read `config.json`
  restart (the Restart Result panel lists them); config, traefik,
  socket-proxy, postgres, nats, frontend, and restarter keep their uptime,
  and so do the unrelated project's containers; the changed key is live afterward
  (verify via the relevant service's behavior or /api/config).

## M5. LDAP login edge cases against a real directory

- Why manual: the happy path is covered by `make test-auth-ldap` against
  the checked-in OpenLDAP container (`infra/ldap-test/`) and StartTLS
  ordering by the mocked unit suite; referrals, nested groups, TLS against
  a real certificate chain, and password-policy lockouts depend on
  directory-server behavior that the plain-LDAP seeded container does not
  exercise.
- Cadence: on change to auth LDAP code or before enabling a new customer
  directory.
- Preconditions: AUTH_METHOD=ldap against a real lab directory (the
  checked-in container has no nested groups, lockout policy, or TLS); a
  user in a nested group; a user near lockout.
- Steps: log in as the nested-group user; log in with a wrong password
  repeatedly to trip the directory's lockout; log in during a simulated
  referral.
- Expected: the nested-group user logs in and is JIT-provisioned; directory
  group membership mirrors into the matching HERD group only if an admin
  has mapped that directory group at `/admin/ldap-sync` (ADR 0011, issue
  #38), either via sync-now or the background interval loop, and an
  unmapped group still needs manual HERD group assignment; a
  directory-locked account fails with the generic auth error (no lockout
  detail leaked); a referral is never followed: login answers the 503
  `Directory unavailable, credentials not checked` (the 401 `Invalid
  credentials` for a referral to the user's own bind), never a hang.

## M6. Reservation expiration at wall-clock scale

- Why manual: dev/test pins EXPIRATION_INTERVAL_SECONDS=5 so integration
  tests fit the harness cap; the default elsewhere is 60 seconds. Timer arithmetic is
  unit-tested; this case observes the real cadence once.
- Cadence: on change to the expiration sweep or its intervals.
- Preconditions: `make prod` stack (no override pin); a reservation with
  end_time a few minutes out.
- Steps: let the reservation expire naturally; watch it transition and
  the fork archive; check notifications.
- Expected: transition happens within one production sweep interval of
  end_time; fork archived; notification delivered; no duplicate events
  (check the outbox/consumer logs for single delivery).

## M7. Browser matrix and canvas ergonomics

- Why manual: e2e runs Chromium only; rendering, zoom/resize reflow, and
  drag "feel" are visual judgments.
- Cadence: per release.
- Preconditions: seeded stack; Firefox and a Chromium-family browser at
  100%, 150%, and browser-zoomed-out views; one small-laptop window size.
- Steps: exercise the topology editor (drag devices, draw an edge, open
  the minimap), the reservation detail modal (all tabs), and the
  Reservations calendar in each browser/zoom combination.
- Expected: no clipped controls or unreachable buttons; canvas drag
  tracks the pointer without offset drift; modals fit the viewport;
  floating panels remain draggable and on-screen.

## M8. Toast timing and stacking under rapid actions

- Why manual: assertions on transient overlapping toasts are inherently
  flaky in WebDriver. Placement is automated:
  `tests/e2e/test_toast_placement_playwright.py` pins that no toast, single
  or three deep, covers a control on the topology editor or the inventory
  list (issue #942). Timing and ghost toasts stay manual.
- Cadence: per release, brief.
- Steps: perform several quick mutations in a row (e.g. save preferences,
  cancel a reservation, trigger a validation error) and watch the toast
  region at the bottom centre of the window.
- Expected: toasts stack without overlap or orphaned "ghost" toasts; each
  dismisses on its own timer; an error toast is not hidden behind a
  success toast.

## M9. Health-poll tier flip observation

- Why manual: the interval of each tier (issue #24) is minutes on a real
  deployment; integration covers the tier-flip logic, not the real cadence.
- Cadence: on change to the health scheduler.
- Preconditions: `make prod` stack; a device with a working driver and a
  poll interval; `HEALTH_POLL_IN_USE_INTERVAL_SECONDS` and
  `HEALTH_POLL_IDLE_INTERVAL_SECONDS` set to two different values (both
  default to 0, which gives both tiers the device's own interval).
- Steps: watch execution logs for poll timestamps of one device; reserve
  it (tier flips to in_use); later release it (tier flips back).
- Expected: observed poll spacing matches the configured interval for
  each tier, and the flip happens on the reservation lifecycle event, not
  on a poll boundary.

## Explicitly automated instead (do not add here)

The following were considered for this list and rejected because the
automated suites cover them: bulk import/export round-trips (integration),
driver upload/delete (integration + e2e), port-conflict 409s
(integration; the two-user dialog flow is `test_two_session_port_conflict` in
`tests/e2e/test_tier2_playwright.py`), DLQ and
redelivery behavior (integration with mock drivers), config precedence
ladder (unit + integration).
Since v0.6.0 the Reservations bulk Cancel and Release
(`test_reservations_bulk_playwright.py`), the Reservations sort
(`test_reservations_sort_playwright.py`), the Inventory Status, Template, and
Topology filters (`test_inventory_filters_playwright.py`), the expanded inventory
row surviving a refetch (`test_inventory_expanded_playwright.py`), the admin
Classify now action (`test_purpose_classify_playwright.py`), and a slow webhook
receiver getting exactly one POST (`test_webhook_slow_receiver_live.py`,
integration) are automated too.
