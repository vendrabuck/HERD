# Brief for Claude Design: bring the HERD manual up to v0.8.0

Repo: vendrabuck/HERD, branch main at `{{MAIN_COMMIT}}` (this brief was drafted against
main 9b445af7, 0.8.0.dev0). The manual is the HTML under `docs/manual/` (23 pages plus
`assets/`: 16 ordinary pages and seven release pages), published at
<https://vendrabuck.github.io/HERD/manual/>. It was last refreshed to 0.7.0 by the commits
e6bed6c4 to 36d5fe38 (2026-11-08). Since then the manual gained search (ad3fabf0,
1dfb7918, ffee847b, 6d14ef18) and about 45 spot edits, each made by the code PR that
changed the screen it describes. Those spot edits stay as they are; most of what 0.8.0
changed on screen is therefore already on the pages, and this brief lists only what is
still missing or wrong. The spot edits are in `git log 36d5fe38..9b445af7 --
docs/manual/` and touch every ordinary page except `admin-purpose-review.html`,
`admin-ldap-sync.html`, `user-live-editing.html`, `user-notifications.html`, and
`index.html` (which only the search commits touched). v0.8.0
is tagged at commit `{{TAG_COMMIT}}`, release date {{RELEASE_DATE}}, GitHub Release
<https://github.com/vendrabuck/HERD/releases/tag/v0.8.0>. The manual still presents
0.7.0 as the current release everywhere.

Scope: `docs/manual/**` only. Do not touch code, tests, `CHANGELOG.md`, or other docs.
Deliver as one PR on a branch named `docs/manual-0-8-0`. Model the whole change on the
0.7.0 refresh (commits e6bed6c4, 17e327b3, 1439f917, a77d7eac, 7251f267, c9012df5): one
new release page, the release repoint across every page, then the content commits.

0.8.0 is a large release: about 280 Added, Changed, and Fixed entries, 28 upgrade notes,
and five manual notes in the changelog. Most of the fixes change nothing a manual reader
sees. The visible part: single sign-on through an OpenID Connect provider; three new
admin pages (API Tokens, Webhooks, Secrets); the booking dialogs say which devices are
busy and when they are free; the AI planner offers only devices free for the window you
will book; reservations show how much of their booked device time saw activity through
HERD, and a holder can declare a long-running test; the topology editor asks before
throwing away unsaved work and refuses to overwrite a canvas someone saved after you
loaded yours; every service upgrades its own database schema when it starts. So the work
is Part A (new page), Part B (repoint, 23 existing files), Part C (fills), and Part D
(corrections). Part E lists what was checked and left alone, and the changes a manual
reader cannot see.

Sources of truth, in priority order: the running UI (a seeded 0.8.0 stack at the address
the supervisor gives you; never assume a local address), `frontend/src/` for exact
labels, `CHANGELOG.md` section `## [0.8.0] - {{RELEASE_DATE}}`, `FEATURES.md`,
`docs/USER_GUIDE.md`, `docs/ADMIN_HANDBOOK.md`, `docs/ROLES.md`,
`docs/TROUBLESHOOTING.md`, `docs/OPERATIONS.md`, `docs/ENV_VARS.md`, `FRESH_SETUP.md`,
`docs/EXTERNAL_API.md`. Every label this brief quotes was read from the frontend or
service source named beside it; none was seen rendered, because no stack was available
while it was written (see "Could not verify").

## To fill at release

Every placeholder in this brief is an upper-case name inside double braces, such as `{{TAG_COMMIT}}`. The lead replaces each before
the brief is handed over:

| Placeholder | Where it is used | What it is |
|---|---|---|
| `{{MAIN_COMMIT}}` | header of this brief | main's commit when the brief is handed over |
| `{{TAG_COMMIT}}` | header; A relmeta strip | the commit tag `v0.8.0` points at, 8 hex digits |
| `{{RELEASE_DATE}}` | header; A relmeta strip; A quality intro; B About mockup | the release date, `YYYY-MM-DD` |
| `{{BACKEND_TESTS_TOTAL}}` | A quality bar | backend unit tests passed, all suites |
| `{{BACKEND_TESTS_SERVICES}}` | A quality bar | of which in the 13 service suites |
| `{{BACKEND_TESTS_ROOT}}` | A quality bar | of which in the repo-root suite |
| `{{BACKEND_SKIPPED}}` | A quality bar | backend tests skipped |
| `{{BACKEND_COVERAGE_PCT}}` | A quality bar | backend line coverage, one decimal |
| `{{BACKEND_STATEMENTS}}` | A quality bar | backend statements measured |
| `{{BACKEND_MISSED}}` | A quality bar | backend statements missed |
| `{{BACKEND_SERVICE_FLOOR_PCT}}` | A quality bar | the lowest single-service coverage |
| `{{FRONTEND_TESTS}}` | A quality bar | vitest tests passed |
| `{{FRONTEND_TEST_FILES}}` | A quality bar | vitest test files |
| `{{FRONTEND_COV_LINES}}` | A quality bar | frontend line coverage |
| `{{FRONTEND_COV_STATEMENTS}}` | A quality bar | frontend statement coverage |
| `{{FRONTEND_COV_BRANCHES}}` | A quality bar | frontend branch coverage |
| `{{FRONTEND_COV_FUNCTIONS}}` | A quality bar | frontend function coverage |
| `{{CONTRACT_SUITES}}` | A quality bar | OpenAPI contract snapshot suites |
| `{{SMOKE_PAGES}}` | A quality bar | routed pages the Playwright smoke pass visits |
| `{{INTEGRATION_TOTAL}}` | A quality bar | cross-service integration tests |
| `{{INTEGRATION_BREAKDOWN}}` | A quality bar | how the gate log splits them (main pass, AI pass, LDAP phase, gated) |
| `{{E2E_TOTAL}}` | A quality bar | end-to-end browser tests |
| `{{E2E_EMPTY_PASSED}}` | A quality bar | passed in the unseeded pass (empty-stack tests only) |
| `{{E2E_SEEDED_PASSED}}` | A quality bar | passed in the seeded pass |
| `{{E2E_EXEMPT}}` | A quality bar | skips exempt in the seeded pass |
| `{{LDAP_TESTS}}` | A quality bar | live-LDAP tests |
| `{{NOS_TESTS}}` | A quality bar | driver tests against the NOS lab |
| `{{PG_LIVE_SUITES}}` | A quality bar | Postgres-live suites |
| `{{PG_LIVE_TESTS}}` | A quality bar | tests in those suites |
| `{{LOAD_USERS}}` | A quality bar | simulated users in the load run |
| `{{LOAD_DURATION}}` | A quality bar | load run length, in words |
| `{{LOAD_REQUESTS}}` | A quality bar | requests sent |
| `{{LOAD_FAILURES}}` | A quality bar | failed requests |
| `{{LOAD_MEDIAN_MS}}` | A quality bar | median latency in ms |
| `{{LOAD_P95_MS}}` | A quality bar | p95 latency in ms |

PENDING lines (work that reaches main before the release but that this brief could not
see) are in Part C, each starting `PENDING:`. The lead fills or deletes each one before
handing the brief over.

## Working rules (standing project rules)

- Branch from main, one branch `docs/manual-0-8-0`, one PR, opened as a normal PR against
  main. Do not merge it: Lane or his reviewing session merges on green. Do not rebase or
  force-push once it is open; add commits.
- Commit only files under `docs/manual/`. Never stage environment files, key or
  certificate files, editor or assistant working folders, `frontend/node_modules`, or
  anything the local ignore rules hide. Stage by file name, never `git add -A`. A PR that
  touches `docs/manual/` runs the full CI, not the docs-only mode; expect every job.
- Commit messages and the PR body carry no `Co-Authored-By` trailer and no Claude or
  Anthropic attribution of any kind. Commits are authored under Lane's git identity from
  the local config.
- Write the PR body to `docs/PR_BODY.md` (it is ignored, local only) and open the PR with
  `gh pr create --body-file docs/PR_BODY.md`; never commit that file. Do not run
  `gh auth` in any form; on an auth error stop and report.
- Prose rules for every sentence you write into the manual or the PR: plain declarative
  sentences built from concrete facts; no em-dashes or en-dashes; no filler enthusiasm
  ("excited", "leverage", "delve", "seamless"); no tidy three-item parallel constructions
  for their own sake; no bullet glyphs, arrows, box-drawing, or emojis anywhere in a
  tracked file. Existing page voice wins over your own.
- Every claim about the UI must be checked against the running stack or the source
  under `frontend/src/`; do not describe a control you have not seen. If something in
  this brief contradicts the running UI, follow the UI and say so in the PR body.
- Do not touch the CHANGELOG, FEATURES.md, or any doc outside `docs/manual/` even if you
  find an error there; list it in the PR body instead.
- Do not spawn subagents for the work; do it in one pass so there is one writer in the
  checkout.
- Security wording: describe every hardening item by what the product does now (the
  "Hardened" line in Part A gives the wording). Do not describe what a fixed defect
  allowed, and do not copy advisory identifiers, severity ratings, or advisory text into
  the manual or the PR. If the lead tells you that security advisories are addressed by
  this release, say only that, in the plain words the lead gives.
- Addresses: the manual names the stack by the reader's own address
  (`https://herd.yourcompany.com` style, or `https://<your-host>`). Do not add any
  loopback or private network address to any page.

## Conventions you must keep

- Manual "screenshots" are hand-built inline HTML/CSS mockups (`<figure class="shot">`
  with the `hd-*` classes in `assets/app.css`), never images. This brief asks for no new
  figure; where it changes a figure it says which line.
- A legend (`<ol class="legend">`) numbers its items to the `data-anno` pins of the
  figure above it. Never add a legend item without a matching pin. Where this brief adds
  text near a legend it asks for a paragraph after the `</ol>`, not a new item.
- Every page carries one `<header class="manualbar">` whose nav holds exactly one release
  link; release pages add a sidebar list of every release page. The rule for an old
  release page is in `docs/specs/DEVELOPMENT.md` (the paragraph that starts "Each release
  also gets a manual page") and is enforced by `tests/unit/test_manual_release_pages.py`;
  Part B applies it.
- Search: every page loads `assets/manual.js` exactly once and never loads
  `assets/search-index.js` itself. The index is built by section: every
  `<h2 class="sec">` needs an `id`, every `<p class="sectitle">` with an `id` that does
  not directly follow an `<h2 class="sec">` starts a section, every glossary `<div>`
  inside `<dl class="gloss">` needs an `id`, every sidebar "On this page" target must be
  one of those, and no `id` may occur twice on a page. After the last page edit, run
  `make manual-index` (it runs `python3 scripts/build_manual_search_index.py`, standard
  library only) and commit the regenerated `docs/manual/assets/search-index.js` with the
  pages. If you cannot run it, say so at the top of the PR body; CI fails until it is
  regenerated (`tests/unit/test_manual_search_index.py`).
- Style rules for every file: no em-dashes or en-dashes (use colon, semicolon, comma),
  no box-drawing characters, no bullet glyphs or arrows in text (use `-`, `,`, the word
  `to`), no emojis. Password placeholders are literally `password`. HTML entities that
  existing pages already use for dashes and arrows stay as they are in lines you do not
  change; do not add new ones, except the trailing arrow entity on card and "Also" links,
  which copies `release-0-7-0.html` exactly.
- Voice: second person, plain, task-first, same as the existing pages.
- Links to the repo use `https://github.com/vendrabuck/HERD/...`; relative links stay
  relative. Every link must resolve.

## A. New page: `release-0-8-0.html`

Copy the structure of `release-0-7-0.html` exactly (174 lines): the `.relmeta` style
block (lines 10 to 17), the header (lines 21 to 33) with the nav link
`<a href="release-0-8-0.html" class="active">Release 0.8.0</a>`, the sidebar, the
kicker, the dek, the relmeta strip, the source-of-record line, the "Read this before you
file a bug" box, `#what`, `#highlights` with its card grid and "Also in this release"
list, a new `#upgrade` subsection, the architecture paragraph, `#quality`, `#boundaries`,
the feature-gate warn callout, `#manual`, and the footer. The `<title>` is
`HERD Manual: Release 0.8.0`; the h1 is `Release 0.8.0`. The page loads
`assets/manual.js` once, before `</body>`, as every page does.

Sidebar "On this page" list, in this order: `#what` "What 0.8.0 is", `#highlights`
"What shipped", `#upgrade` "Upgrading from 0.7.0", `#quality` "Quality bar",
`#boundaries` "Known boundaries", `#manual` "Reading the manual against this release".
Sidebar "Shared reference" list: Troubleshooting, Glossary, then the release pages newest
first, `release-0-8-0.html` (with `class="active"`), then 0.7.0, 0.6.0, 0.5.0, 0.4.0,
0.3.0, 0.2.0, 0.1.0.

Relmeta strip values:

- Version: v0.8.0
- Released: {{RELEASE_DATE}}
- Tagged commit: {{TAG_COMMIT}}

Source-of-record line under the strip: the same markup as `release-0-7-0.html` line 69,
linking `https://github.com/vendrabuck/HERD/releases/tag/v0.8.0` ("v0.8.0 release
notes") and `CHANGELOG.md`.

Dek (write it in this form; do not open with "The version this manual documents", so the
page needs only its successor link when it is demoted in turn): "0.8.0 adds single
sign-on through an OpenID Connect provider and three admin pages, API Tokens, Webhooks,
and Secrets. Booking got smarter about time: the reservation dialogs say which devices
are busy and when each is free again, and the AI planner offers only devices that are
free for the window you will book. Reservations now show how much of their booked device
time saw activity through HERD, and the holder can declare a long-running test. The
topology editor asks before it throws away unsaved work and will not overwrite a canvas
someone saved after you loaded yours. Every service now upgrades its own database schema
when it starts."

"Read this before you file a bug" box: copy `release-0-7-0.html` lines 71 to 74, with
0.8.0 in place of 0.7.0.

`#what` (h2 "The short version", sectitle "What 0.8.0 is"), two paragraphs. Facts to
carry, in this order:

1. 0.7.0 was a hardening release; 0.8.0 adds features as well as hardening. A deployment can
   now send people to its own identity provider to sign in. Admins manage API tokens,
   outbound webhooks, and stored secrets from their own pages under Administration
   instead of the API. The reservation dialogs check the devices you picked against
   other bookings before you save and show each busy one with a Busy badge and the time
   it is free again; a booking the server refuses for a time conflict names each refused
   device and its free time. The AI planner resolves devices for the window you give it.
   Reservations show reserved against active device-hours, a holder can declare a
   long-running test, and the utilization report has an Activity through HERD card.
2. Under the floor: every database service brings its schema to its release's head
   when it starts, so an upgrade is `git pull` then `make prod` with no separate migrate
   step. Traefik reads Docker through a socket proxy, the config service no longer holds
   the Docker socket or runs as root, every service bounds the size of a request body,
   sign-in attempts are limited per network address, and the gateway sends browser
   security headers. Webhook signing keys are kept in the secrets service, encrypted at
   rest. The manual itself has a search box. Pages that could not load their data now
   say so with a Retry button instead of showing an empty list, and an action whose
   answer was lost says it may have happened.

`#highlights` (h2 "The contents", sectitle "What shipped"). Keep the card markup and the
link style of `release-0-7-0.html` lines 83 to 90: two columns, six cards, each with
`<span class="num">`, an h3, and one paragraph ending in one or two links.

1. "Single sign-on". With `AUTH_METHOD=oidc` the sign-in page shows a **Sign in with**
   button named for the provider (the button reads "Sign in with" followed by
   `OIDC_PROVIDER_NAME`) and no Register link; a person's first sign-in creates their
   HERD account as a user. Roles and groups stay in HERD. An admin sets it up in the
   config editor's OIDC group, and an optional break-glass login lets the local
   superadmin sign in with a password behind an **Administrator sign-in** toggle. Links:
   `quickstart.html#signin` ("Signing in") and `admin-setup.html#roles` ("Where accounts
   come from"). Sources: `frontend/src/lib/sso.ts` (`ssoLabel`), `pages/LoginPage.tsx`,
   `docs/ADMIN_HANDBOOK.md` "Wiring up OpenID Connect single sign-on".
2. "Admin pages for tokens, webhooks, and secrets". Administration gains **API Tokens**
   (create a token for automation and see it once, revoke it), **Webhooks** (register,
   pause, resume, and delete an outbound webhook, see its signing key once, read its
   newest 100 deliveries), and **Secrets** (create, edit, and delete stored credentials,
   rotate the encryption key; a value is never shown). Links: `admin-setup.html#api-tokens`,
   `admin-setup.html#webhooks`, `admin-setup.html#secrets`. Source: `FEATURES.md`
   "API tokens page", "Webhooks page", "Secrets page".
3. "Bookings say when a device is free". The create dialog, the end-time edit, Edit
   devices, and the AI commit dialog check the devices against other bookings and list
   each busy one with **Busy** and "free from" a time in your time zone, never who
   holds it. A check that cannot be made says so with **Retry** and never blocks saving.
   A refused booking names each device and its free time. A new reservation may start at
   most 365 days ahead by default. Links: `user-reservations.html#create` and
   `user-ai.html#prompt`. Sources: `components/reservations/WindowAvailability.tsx`,
   changelog entries for issues #1939 and #1556.
4. "Was the gear used?". A reservation shows how many of its booked device-hours saw at
   least one action taken through HERD, for example 12 of 96 h, on the Reservations list
   and in its Details tab. The holder of a PENDING or ACTIVE reservation can declare a
   long-running test with a short note, so a week-long soak driven from outside HERD is
   not mistaken for idle gear. The utilization report gains an Activity through HERD
   card, counts an early release or cancel only up to when it really ended, and its
   Execution runs card leaves out HERD's own health checks. Links:
   `user-reservations.html#detail` and `admin-reporting.html#activity`. Sources:
   `components/reservations/ActivitySection.tsx`, `LongRunningSection.tsx`,
   `pages/ReportingPage.tsx`; changelog issues #1943, #1944, #1946, #1937, #1938.
5. "Your work is not lost quietly". The topology and template editors ask **Leave
   without saving?** before unsaved changes are thrown away. A topology Save that finds
   the topology saved, restored, renamed, or imported since you loaded it stores nothing
   and opens a **Topology changed** dialog with **Reload**, **Overwrite**, and **Keep
   editing**. The reservations list, the reservation dialog, and the Wiring tab refresh
   on their own while work is in flight. Links: `user-topology.html#save` and
   `user-live-editing.html#wiring`. Sources: `lib/topologySaveConflict.ts`,
   `lib/statusPolling.ts`; changelog issues #1342, #1813, #1331.
6. "Upgrades migrate themselves". Each service applies its own pending migrations when it
   starts and answers its health check only once its schema is current; a service
   refuses to start on a schema a newer release migrated. `make init` creates `.env` and
   generates the values a first start needs. Link: `#upgrade` ("Upgrading from 0.7.0").
   Sources: changelog entries for issues #1349 and #1310; `docs/OPERATIONS.md` "Upgrade
   path".

"Also in this release" (sectitle with the inline `margin-top:34px` style, as line 92;
`<ul class="list">`; one item each; links only where shown):

- Hardened: Traefik reads container labels through a `socket-proxy` container that
  allows only the read requests route discovery needs, and mounts no Docker socket; the
  config service no longer holds the Docker socket and runs as a non-root user, and
  **Save and Restart** asks a separate `restarter` container; every service refuses a
  request body over its size limit with 413 before reading it (256 KiB by default, 4 MiB
  on the routes that need more); sign-in attempts are limited per network address and
  passwords are checked off the service's request loop; the gateway sends browser
  security headers and a content security policy on the web app; a device configuration
  that fails its schema is refused without being quoted back; a saved `config.json` that
  becomes unreadable stops the services instead of being replaced by `.env` values.
  (Changelog Security entries for issues #1424, #1326, #1466, #1484, #1457, #1451, and
  the login-attempt entry; `#1332` for the headers.)
- The manual has a search box in its header (`/` focuses it); a result opens the
  accordion that holds the match. (Issues #1298, #1361.)
- The reservation assistant is the multi-turn chat on every deployment; the older
  single-question form is gone. Link `user-assistant.html#multi`. (Issue #1338.)
- Webhook signing keys are stored in the secrets service, encrypted at rest; a webhook
  whose delete did not finish shows **Delete unfinished**. Link
  `admin-setup.html#webhooks`. (Issues #1106, #1650, #1771.)
- The topology editor: the Topology Templates page is linked from the Topologies list,
  **Save as Template** confirms with a toast, a topology can be built and wired from the
  keyboard, canvas line labels meet the contrast minimum, and the History panel lists
  every version. Link `user-topology.html#reuse`. (Issues #1328, #1323, #1591.)
- Reservations: in a row and in the dialog, **Cancel** now comes before **Release**, and
  a row's cancel confirmation names the reservation; overlapping bookings of one device
  on the calendar stack in lanes. Link `user-reservations.html#calendar`. (Issues #1331,
  #1903.)
- Devices and templates: a health poll whose driver says the device is not reachable
  shows DEGRADED; values stored under a key the template no longer defines are listed
  masked under **Values with no template field**, and an admin can remove them; a
  template refuses two field keys that differ only in case and keys a driver's context
  reserves; while instances of a dynamic template exist, its recipe driver and hypervisor
  cannot be changed and its password fields cannot be removed, renamed, or retyped. Link `admin-setup.html#templates`. (Issues #1694,
  #1785, #1988, #1989.)
- Directory sign-in: when the directory cannot be asked, sign-in says HERD could not be
  reached instead of reporting a wrong password; a login name that matches more than one
  directory entry is refused; the directory sync's deactivation sweep reads at most
  2,000 pages of the directory listing and otherwise ends the run `partial` with no
  account changed. Link `admin-ldap-sync.html#history`. (Issues #1403, #1447, #2020.)
- Layer 2: releasing a VLAN deletes it only from switches where HERD created it, so a
  VLAN that existed before the reservation stays. (Changelog: the `created_switch_ids`
  entries and the Layer 2 driver contract entry.)
- Operations: every host port a stack publishes is a setting, and `make stack-up` runs an
  isolated second stack beside the first; container logs are capped at 50 MB each; the
  database pool sizes are settings; execution runs under `EXECUTION_PIDS_LIMIT` (1024
  processes for the container) instead of a host-wide process count. (Changelog entries
  for issue #1352 and the published-ports entry.)
- External API: a `POST /api/v1/reservations` answered 503 may still have booked the
  reservation, so a client lists its reservations before it retries. Link
  `https://github.com/vendrabuck/HERD/blob/main/docs/EXTERNAL_API.md`. (Issue #2023.)
- Developer facing: changelog entries are fragments in `changelog.d/`; a Playwright smoke
  pass visits every routed page on each pull request; `make test-load` fails when an
  endpoint is slower than its p95 budget; `make everything-withsummary` prints each
  phase's counts and time; the repository pins Python 3.12 in `.python-version`.

The parentheses at the end of each item above are sources for you and the reviewer; do
not copy them onto the page.

`#upgrade`: a `<p class="sectitle" id="upgrade">Upgrading from 0.7.0</p>` after the
"Also" list (it does not directly follow an h2, so it starts its own search section),
then one intro sentence and an `<ol class="list">` with the steps below, in this order,
each one sentence or two, in an operator's words. Then the architecture paragraph
(unchanged from `release-0-7-0.html` line 105).

Intro sentence: "Upgrade with `git pull` and then `make prod` (or `make up` on a
development stack). Read these first; most are one-time checks."

1. Settings that now stop a service. A value outside its range now stops the service at
   startup with a message naming the setting, never its value: `OUTBOX_BATCH_SIZE`,
   `OUTBOX_RELAY_TICK_SECONDS`, `OUTBOX_RETENTION_SECONDS`, and
   `NATS_STREAM_MAX_AGE_SECONDS` in reservations and execution, and the reservations
   numbers (`RESERVATION_MAX_DURATION_SECONDS`, `RESERVATION_START_GRACE_SECONDS`,
   `RESERVATION_MAX_START_AHEAD_SECONDS`, `EXPIRATION_INTERVAL_SECONDS`, and the
   purpose-classification, reminder, provisioning, calendar, and report settings).
   Check any of these your `.env` sets against the ranges in `docs/ENV_VARS.md`
   (link `https://github.com/vendrabuck/HERD/blob/main/docs/ENV_VARS.md`).
2. Remove `VITE_AI_CHAT_ENABLED` from `.env`: it is no longer read, the reservation
   assistant is the chat for everyone, and there is no switch back.
3. Process bound: if `.env` does not set `DRIVER_RLIMIT_NPROC`, execution is now bounded
   by `EXECUTION_PIDS_LIMIT` (1024 processes for the whole container) once its container
   is recreated; a `.env` that sets `DRIVER_RLIMIT_NPROC` keeps that value. Check it with
   `docker inspect` on the execution container: its `HostConfig.PidsLimit` and
   `HostConfig.Init` show the bound and the init process.
4. The config page no longer offers the database user, password, or name. To change the
   database password, change it in the database and in `.env`, then recreate the
   services.
5. Keys placed in `config.json` by hand: the config page now refuses a hand-placed key
   that names a setting, shows the refusal in place of the form, and refuses every save
   until the key is removed. After the upgrade and before any save, list such keys with
   `docker compose exec config python -c 'from app.config_store import load_config, refused_file_keys; print("\n".join(refused_file_keys(load_config())) or "none")'`.
   Before you remove one, put any value you rely on (for example `SECRETS_KEK`) in the
   environment. The steps are in `docs/TROUBLESHOOTING.md`, "The config page refuses a
   key in config.json".
6. No `make migrate` step. Each service applies its own migrations when it starts and
   answers its health check only once its schema is current. If `docker compose up`
   reports services as failed to start because one upgrade took longer than its health
   check allows, run `make prod` again. A service refuses to start on a schema a newer
   release migrated; to run an older image, downgrade the schema with the newer image
   first. `DB_MIGRATE_ON_START=false` turns this off.
7. Plan for two slow migrations. Execution migration 0027 rewrites the whole
   `execution_runs` table under a lock, so execution is unavailable while it runs (about
   20 to 40 seconds per million rows on a test host, longer on real disks, and the table
   about doubles in size until it is vacuumed). Reservations migration 0023 holds a lock
   on `reservations` while it records the real end of every finished reservation, so
   every booking read and write waits until it finishes.
8. Order on a multi-replica or rolling upgrade: upgrade the secrets service first, then
   integration and inventory; upgrade execution with or before inventory; upgrade
   cabling in one step. Under `make prod` every service is recreated together and this
   needs no action.
9. Recreate Traefik with `make up`, `make prod`, or `docker compose up -d`; `make
   restart` keeps the old Traefik. The new `socket-proxy` image is pulled from Docker
   Hub. One `blocked request` warning for `HEAD /_ping` in the proxy's log each time
   Traefik connects is expected.
10. Webhooks: the upgrade drops every existing webhook's signing key and pauses every
    webhook. Resuming one is refused with "This subscription has no signing key; delete
    it and register it again". Delete each one on the Webhooks page, register it again,
    and give the receiver the new signing key. Then run
    `VACUUM integration.webhook_subscriptions;` once in the database.
11. Layer 2 drivers: re-upload `drivers/srl_l2` (`make seed-nos` replaces it) and update
    any custom Layer 2 driver so `create_vlan` answers whether it created the VLAN. Until
    then, and for every VLAN allocated before the upgrade, HERD leaves the VLAN on the
    switch at release; remove such a VLAN by hand once you have checked no live
    reservation uses the number there.
12. Driver cache: each cached driver package is downloaded once more on its first use
    after the upgrade and checked. Expect one extra download per driver; until that
    download succeeds, a load during an inventory or package storage outage fails.
13. What the new figures start from: activity through HERD is counted from the upgrade
    on, with no backfill; no existing reservation is declared long-running; a reservation
    released or cancelled early before 4 September 2026 has no recorded end and still
    counts its whole booking; execution runs recorded before the upgrade that HERD cannot
    place are recorded as started by `unknown`.
14. Inventory now connects to NATS at startup. If the broker is down when inventory
    starts, its events wait in its outbox until inventory is restarted with the broker
    reachable.
15. ai-orchestrator now reads `RESERVATION_START_GRACE_SECONDS`,
    `RESERVATION_MAX_DURATION_SECONDS`, and `RESERVATION_MAX_START_AHEAD_SECONDS` too;
    compose passes each from the same `.env` line, so nothing changes unless you set one
    outside compose.
16. A template icon set through the API to an image on another site, or to a `blob:`
    address, is no longer shown in the web app. Upload the icon instead.
17. A secret whose name holds a control character still works by id but is no longer
    found by name; to read it by name, create it again under a clean name and point its
    users at the new one.
18. Scripts outside HERD that save a topology canvas must now read the topology first and
    send its `expected_revision`, or the save is refused with 428.
19. Downgrading: recreate reservations before inventory; execution's migration 0025
    cannot be downgraded while any port name is longer than 128 characters; integration's
    migration 0005 downgrade pauses every webhook whose delete had begun, and such a
    webhook should be deleted, not resumed, after a later upgrade.
20. Developers: run `make install` once; uv replaces a `.venv` built on a Python other
    than 3.12.
21. Accepted as they are: a very large outbox relay tick, and a very small stream maximum
    age, are still allowed (issue #1763).

Coverage of the 28 `- Upgrade:` lines in `make changelog` (line numbers of its output at
main 9b445af7), for the reviewer:

| Changelog line | Topic | Step |
|---|---|---|
| 51 | ai-orchestrator reads the reservation window settings | 15 |
| 65 | inventory migration 0026, NATS at startup | 14 |
| 71 | reservations migration 0024, activity ledger, no backfill | 13 |
| 76 | reservations migration 0022, long-running columns | 13 |
| 87 | reservations migration 0023, real end, lock | 7, 13 |
| 95 | execution migration 0027, initiator, lock and size | 7, 13 |
| 173 | upgrade execution with or before inventory | 8 |
| 231 | execution migration 0025, downgrade limit | 19 |
| 234 | execution migration 0026, driver cache rechecked | 12 |
| 244 | cabling migration 0015, `expected_revision`, one step | 8, 18 |
| 262 | `.venv` replaced, `make install` | 20 |
| 285 | hand-placed `config.json` keys | 5 |
| 336 | integration migration 0005, downgrade | 19 |
| 341 | execution migration 0024, VLAN `created`, `srl_l2` | 11 |
| 356 | outbox and stream settings refused at startup | 1 |
| 357 | accepted by decision (#1763) | 21 |
| 361 | database password set in `.env` only | 4 |
| 380 | `EXECUTION_PIDS_LIMIT` | 3 |
| 398 | reservations settings below their bounds | 1 |
| 406 | recreate Traefik, socket proxy | 9 |
| 416 | `VITE_AI_CHAT_ENABLED` removed | 2 |
| 419 | Traefik recreated by `make up`; external icons | 9, 16 |
| 482 | device holds batch, downgrade order | 19 |
| 490 | no migrate step, schema newer than the image | 6 |
| 495 | secret names with control characters | 17 |
| 501 | secrets service first | 8 |
| 531 | webhook keys dropped, subscriptions paused, VACUUM | 10 |
| 563 | reservations migration 0020 | 6 |

`#quality` (h2 "What it was tested against", sectitle "Quality bar"): the same list shape
as `release-0-7-0.html` lines 109 to 120. Intro line: "Measured at the tagged commit by
the full `make everything` run on {{RELEASE_DATE}}:". Do not reuse 0.7.0's numbers.

- {{BACKEND_TESTS_TOTAL}} backend unit tests passed across the 13 service suites
  ({{BACKEND_TESTS_SERVICES}}) plus the repo-root suite ({{BACKEND_TESTS_ROOT}}), with
  {{BACKEND_SKIPPED}} skipped; backend line coverage {{BACKEND_COVERAGE_PCT}}%
  ({{BACKEND_STATEMENTS}} statements, {{BACKEND_MISSED}} missed) with every service at
  {{BACKEND_SERVICE_FLOOR_PCT}}% or higher.
- {{FRONTEND_TESTS}} frontend tests via vitest in {{FRONTEND_TEST_FILES}} test files, run
  a second time under `TZ=America/Los_Angeles` with the same result; coverage is
  {{FRONTEND_COV_LINES}}% lines, {{FRONTEND_COV_STATEMENTS}}% statements,
  {{FRONTEND_COV_BRANCHES}}% branches, and {{FRONTEND_COV_FUNCTIONS}}% functions.
- {{CONTRACT_SUITES}} OpenAPI contract snapshot suites.
- A Playwright smoke pass over {{SMOKE_PAGES}} routed pages, run on every pull request
  and in the gate.
- {{INTEGRATION_TOTAL}} cross-service integration tests: {{INTEGRATION_BREAKDOWN}}.
- {{E2E_TOTAL}} end-to-end browser tests: {{E2E_EMPTY_PASSED}} tests marked for the empty
  stack passed on the unseeded stack, and {{E2E_SEEDED_PASSED}} passed on the seeded
  stack with no unexpected skip allowed ({{E2E_EXEMPT}} exempt).
- {{LDAP_TESTS}} live-LDAP tests against the checked-in `infra/ldap-test` directory,
  hard-required in the gate.
- {{NOS_TESTS}} driver tests against real FRRouting and Nokia SR Linux nodes in the
  checked-in lab, run on every pull request and inside the gate.
- {{PG_LIVE_SUITES}} Postgres-live suites against the gate database, hard-required,
  {{PG_LIVE_TESTS}} tests in all.
- Load: {{LOAD_USERS}} simulated users for {{LOAD_DURATION}}, {{LOAD_REQUESTS}} requests,
  {{LOAD_FAILURES}} failures, median {{LOAD_MEDIAN_MS}} ms, p95 {{LOAD_P95_MS}} ms, and
  every endpoint inside its p95 budget.

Closing paragraph: keep `release-0-7-0.html` line 121 from "The release gate is
unchanged" to its end, and replace its first sentence with: "New in the gate this
release: the unseeded end-to-end pass runs only the tests marked for an empty stack and
every other end-to-end test runs once, on the seeded stack; `make test-load` fails when an
endpoint is slower than its p95 budget; the backend coverage suites run at once instead
of one after another; and a Playwright smoke pass of every routed page runs in the
`integration` job of every pull request." (Changelog entries for issues #1307, #1305,
#1739, #1303, and the coverage-suites entry.)

`#boundaries` (h2 "The honest part", sectitle "Known boundaries"). Intro: "These are
limits of 0.8.0, not bugs. If you hit one, the answer is "not yet", not "file a ticket".
One of 0.7.0's boundaries closed in this release: pausing a webhook now has a screen. Six
are new." Carry forward `release-0-7-0.html` lines 127 to 145 verbatim, in order, with one
change: replace line 143 ("Pausing a webhook subscription is an API call only. ...") with
"<b>Resuming a paused webhook does not replay what it missed.</b> Events that happened
while it was paused are never sent. A delivery already under way when you pause finishes
and is recorded." Then add these six, each grounded where shown:

- "<b>Activity through HERD sees only HERD.</b> A session opened directly on a device
  (SSH, a console cable) is not counted, and nothing before the upgrade to 0.8.0 is
  measured, so a low figure is a prompt to ask, not proof that nobody used the gear."
  (`admin-reporting.html` lines 140 and 146; changelog line 71.)
- "<b>The availability check is advice.</b> The server judges the booking when you save
  it, and a booking that starts now also needs each device to be available now, which
  the check does not read." (`frontend/src/components/reservations/WindowAvailability.tsx`
  header comment and `WindowAvailability` doc comment.)
- "<b>Single sign-on never links accounts by email.</b> A first sign-in whose email or
  username already belongs to a HERD account is refused, accounts it creates start as
  user, and repairing accounts after the provider's issuer changes is a superadmin API
  call with no screen." (`docs/ADMIN_HANDBOOK.md` "Wiring up OpenID Connect single
  sign-on" step 5; changelog Auth entry for issue #1399.)
- "<b>Rootless Docker is not supported.</b> Traefik reads Docker through the
  `socket-proxy` container, which opens the host's `/var/run/docker.sock`; a rootless
  daemon or one with user namespace remapping cannot be reached that way."
  (`docs/TROUBLESHOOTING.md` "Every path answers Traefik's `404 page not found`, or the
  stack waits on `socket-proxy`".)
- "<b>VLANs allocated before 0.8.0 stay on the switch.</b> HERD now deletes a VLAN at
  release only where it created it, and it has no record for an allocation made before
  the upgrade, so such a VLAN is left in place; remove it by hand." (Changelog line 341.)
- "<b>A directory sync run has no overall time limit.</b> The deactivation sweep stops at
  2,000 pages of 500 directory entries a listing and then changes no account, but a run
  is not bounded in time." (Changelog line 3; `docs/TROUBLESHOOTING.md` "Every LDAP sync
  run ends `partial` with `enumeration_unavailable`".)

Feature-gate warn callout: copy `release-0-7-0.html` lines 148 to 151 and add "the
<b>Sign in with</b> button," after "the <b>Use AI</b> button,".

`#manual` (h2 "Version and docs", sectitle "Reading the manual against this release"):
write it in the lasting form the demoted pages use, so it needs no edit when 0.9.0
ships: "This manual is published from the repository and describes the current release,
named in the header of every page. The <a href="release-0-7-0.html">0.7.0 page</a>
remains as the record of the release before 0.8.0, and links the 0.6.0 and earlier
records in turn. If a screen in front of you does not match a page here, check your
deployed version before assuming the page is wrong: it shows beside the HERD wordmark in
the header and on the sign-in card." Calm callout: the GitHub Release link to
`releases/tag/v0.8.0`, same markup as line 158.

Footer: `HERD User Manual &middot; Release 0.8.0`; pagenav with the back link "Release
0.7.0" to `release-0-7-0.html` and the forward link "Home" to `index.html`, as lines 163
to 166.

## B. Repoint the existing pages (23 files)

`docs/specs/DEVELOPMENT.md` sets the rule, and it takes precedence over the 0.7.0 brief's
Part B: a release edits the old pages in exactly three ways. The header link on EVERY
manual page, ordinary and release, is repointed to the new page; every release page's
sidebar list gains the new entry at the top; and the page being demoted
(`release-0-7-0.html`) swaps its "current" sentences for lasting ones. No other old
release page is edited. `tests/unit/test_manual_release_pages.py` enforces the header
link, the sidebar list, the successor link in the demoted dek, and the absence of "The
current release is", "now describes", "now documents", and "The version this manual
documents" on demoted pages.

Header link, all 23 existing files. Ordinary pages carry it without a class; release
pages carry `class="active"`. Exact lines today:

| File | Line | Today | New |
|---|---|---|---|
| admin-equipment.html | 23 | `<a href="release-0-7-0.html">Release 0.7.0</a>` | `<a href="release-0-8-0.html">Release 0.8.0</a>` |
| admin-health-config.html | 23 | same | same change |
| admin-ldap-sync.html | 23 | same | same change |
| admin-purpose-review.html | 23 | same | same change |
| admin-reporting.html | 23 | same | same change |
| admin-setup.html | 23 | same | same change |
| quickstart.html | 23 | same | same change |
| troubleshooting.html | 23 | same | same change |
| user-ai.html | 23 | same | same change |
| user-assistant.html | 23 | same | same change |
| user-live-editing.html | 23 | same | same change |
| user-notifications.html | 23 | same | same change |
| user-topology.html | 23 | same | same change |
| user-reservations.html | 30 | same | same change |
| glossary.html | 32 | same | same change |
| index.html | 53 | same | same change |
| release-0-1-0.html to release-0-7-0.html | 31 | `<a href="release-0-7-0.html" class="active">Release 0.7.0</a>` | `<a href="release-0-8-0.html" class="active">Release 0.8.0</a>` |

Sidebar list, the seven release pages: insert `<li><a href="release-0-8-0.html">Release
0.8.0</a></li>` directly above the existing `Release 0.7.0` entry, which is line 50 in
`release-0-1-0.html` and line 49 in the other six. The active entry stays the page's own.

Other version text on ordinary pages (content, not the rule, but stale on release day):

| File | Lines | Change |
|---|---|---|
| glossary.html | 109 | the "Release / version" entry: badge `v0.8.0`; "This manual documents <b>0.8.0</b>"; the link becomes `release-0-8-0.html` with text "Release 0.8.0" and the same trailing arrow entity |
| index.html | 190 to 193 | the release card: `href="release-0-8-0.html"`, h3 "Release 0.8.0", dek "What shipped in 0.8.0: single sign-on, admin pages for API tokens, webhooks, and secrets, and booking dialogs that say when a busy device is free. Known boundaries and the earlier release records inside." |
| quickstart.html | 72, 93, 171, 190 | every `v0.7.0` becomes `v0.8.0` |
| admin-setup.html | 301, 307, 308, 309, 317, 318, 319, 321, 335 | the About mockup, below |

The About mockup in `admin-setup.html` (lines 296 to 331) is a fixture, not a
description. Set the wordmark version (line 301), the Frontend card Version and Build
(lines 307 and 308), and the ACL, Auth, and Config rows (lines 317, 319, 321) to `0.8.0`
and `v0.8.0`. Set the build date in lines 309, 317, 319, and 321 to an illustrative
`{{RELEASE_DATE}} 18:20 UTC`. Line 318, the amber AI Orchestrator row that shows a
"differs" badge, reads `0.6.0`, `v0.6.0`, and `2026-10-01 14:05 UTC`; change them to
`0.7.0`, `v0.7.0`, and `2026-11-08 18:20 UTC` so the row still shows one release of skew.
Line 335 (the legend's skew examples) uses `0.7.0.dev0`, `0.7.0-dev`, `0.7.0rc1`,
`0.7.0-rc.1`, and `0.7.0-rc.2`; change each to the `0.8.0` form.

Demoting `release-0-7-0.html`, modeled on `release-0-6-0.html` lines 62 and 149 and its
footer:

- Header (line 31) and sidebar (insert above line 49): as in the two tables above. The
  0.7.0 entry keeps `class="active"` in the sidebar.
- Dek (line 62): it opens "The version this manual documents." Replace that opening with
  "The seventh tagged release of HERD, kept as the record of what 0.7.0 shipped." Keep
  the rest of the dek as it is, and end it with "The release after it is
  <a href="release-0-8-0.html">0.8.0</a>. The rest of this manual documents the current
  release, named in the header of every page." (the same two sentences
  `release-0-6-0.html` line 62 ends with).
- `#manual` paragraph (line 155): replace it with "This manual is published from the
  repository and describes the current release, named in the header of every page; this
  page is kept as the record of 0.7.0. The <a href="release-0-6-0.html">0.6.0 page</a>
  remains as the record of the release before it. If your deployment still runs 0.7.0,
  read the manual pages alongside the known boundaries above, since the current pages
  describe surfaces 0.7.0 does not have."
- Footer pagenav (lines 164 to 165): keep the back link to 0.6.0 and replace the Home
  link with a forward link "Release 0.8.0" to `release-0-8-0.html`, copying
  `release-0-6-0.html`'s forward link markup.
- Leave everything else on the 0.7.0 page alone, the boundary list included: it is the
  record of 0.7.0.

## C. Content that is missing

For each fill: the page, the place, the text to write (in the page's voice; the facts
are fixed, the wording may be smoothed), and the source. Line numbers are as of main
9b445af7.

C1. `quickstart.html`, `#signin` (lines 95 to 110): single sign-on. After the stepblock
that ends at line 105 ("Type your email and password, then Sign in"), add a stepblock
with the h3 "Or press <b>Sign in with</b> your company's provider" and this text: "If
your deployment uses single sign-on, the card shows a <b>Sign in with</b> button named
for your company's identity provider and no Register link. Press it, sign in at the
provider, and you come back to HERD signed in; your first visit creates your account. If
the card also shows <b>Administrator sign-in</b>, that opens a password form for the
superadmin only. If the sign-in options cannot be loaded the card says "Sign-in options
could not be loaded." with a <b>Try again</b> button." Sources:
`frontend/src/pages/LoginPage.tsx` (the `view.ssoLabel` button, the "Administrator
sign-in" toggle, the "Try again" button), `frontend/src/lib/sso.ts`
(`LOGIN_OPTIONS_FAILED_MESSAGE`, `ssoLabel`).

C2. `troubleshooting.html`, `#login`: three accordions in the existing
`details.accordion` markup, inserted after the "Too many sign-in attempts" accordion
(which ends at line 60).

- "Sign-in says "Could not reach HERD"": "The sign-in request got no answer, or HERD
  answered with a server error. On a deployment that signs you in through LDAP or
  Active Directory this is also what you see when HERD cannot ask the directory; it does
  not mean your password is wrong. Try again in a moment. If it keeps happening, tell an
  admin: the directory or the auth service is down." Sources: `frontend/src/lib/login.ts`
  (`LOGIN_UNREACHABLE` = "Could not reach HERD. Try again in a moment.", returned for no
  answer, 404, and any 5xx); `docs/specs/identity-and-access.md` IAM-LDAP-12 (503
  "Directory unavailable, credentials not checked").
- "Sign-in says "Invalid credentials"": "The email or login name and the password do not
  match an account. In LDAP mode type your directory login name, which need not be an
  email address. A login name that matches more than one entry in the directory is
  refused the same way; an admin fixes the directory filter." Sources: `lib/login.ts`
  (`LOGIN_INVALID_CREDENTIALS` = "Invalid credentials. Check your email or login name
  and your password."); changelog entries for issues #1335 and #1447.
- "Single sign-on says it failed, was cancelled, or is unavailable": "You come back to
  the sign-in page with one of three messages. "Sign-in was cancelled." means you
  stopped at the provider; press the button again. "Single sign-on is unavailable right
  now. Try again later." means HERD could not reach the provider. "Single sign-on
  failed. If this continues, contact an administrator." covers everything else, for
  example an email that already belongs to another HERD account, which HERD never links
  by itself. Send that message to your admin." Sources: `lib/sso.ts`
  (`SSO_ERROR_CANCELLED`, `SSO_ERROR_UNAVAILABLE`, `SSO_ERROR_FAILED`);
  `docs/ADMIN_HANDBOOK.md` OIDC step 5.

C3. `user-reservations.html`, `#create`, the "Busy devices, before and on submit"
callout (line 194). Replace its sentence "If the check cannot be made, the form says
Could not check availability for this window with the reason and a Retry button, and you
can still submit: the server checks again when you do." with: "While it asks, the form
shows Checking availability...; a time you are still typing is asked about once it has
stayed unchanged for a moment. If the check cannot be made, or gets no answer within 15
seconds, the form says Could not check availability for this window with the reason (for
example The server did not answer.) and You can still save; the server checks the
devices when you do., with a Retry button. The check always ends one way or the other,
and it never blocks saving." Sources:
`frontend/src/components/reservations/WindowAvailability.tsx`
(`AvailabilityCheckFailed`, `AVAILABILITY_SAVE_STILL_CHECKED`, "Checking
availability..."); `frontend/src/api/reservations.ts` (`AVAILABILITY_TIMEOUT_MS` =
15000); `frontend/src/lib/errors.ts` (`LOAD_FAILURE_NO_ANSWER`); changelog issues #1971
and #1968.

C4. `user-reservations.html`, `#detail`, the "Need to add a device mid-run?" callout
(line 289). After "That catches a device that is free now but booked later in your
window." add: "The list keeps up with the clock: when the booking that holds a busy
device ends while the dialog is open, the device becomes addable without closing the
dialog, which is how the server judges the save." The dialog is titled **Edit
Reservation Devices** and its list is headed **Add Devices**
(`frontend/src/components/reservations/EditDevicesModal.tsx` lines 205 and 251);
changelog issue #1970.

C5. `user-reservations.html`, `#create`, legend item "Start & end" (line 180). Append:
"A new reservation may start at most 365 days ahead (your admin can change the limit);
a later start is refused with "start_time is too far in the future (more than 365 days
after now)"." Source: changelog entry for `RESERVATION_MAX_START_AHEAD_SECONDS` (issue
#1556); the create dialog shows the server's detail in its error toast
(`CreateReservationModal.tsx` line 242).

C6. `user-reservations.html`, `#list`, after the paragraph at line 140 (the per-row
buttons, corrected in D1): one paragraph on refresh. "The list refreshes on its own
while any row on the page is in flight: a PENDING_PROVISION row, a PENDING row past its
start, or an ACTIVE row past its end. It reads the same page again every 4 seconds, or
every 30 seconds once that work has been in flight for more than 15 minutes, pauses
while the browser tab is hidden, and never resets your page, selection, or open dialog.
The reservation dialog and its Wiring tab refresh the same way." Sources:
`frontend/src/lib/statusPolling.ts` (`STATUS_POLL_INTERVAL_MS` = 4000,
`STATUS_POLL_SLOW_INTERVAL_MS` = 30000, `STATUS_POLL_STALE_THRESHOLD_MS` = 15 minutes);
changelog issue #1331.

C7. `user-live-editing.html`, `#wiring`: a paragraph after the legend's `</ol>` (line
307). "While the reservation is provisioning, or a commit is still being applied, the
Wiring tab reads the rows again on its own every 4 seconds (every 30 seconds after 15
minutes). If one of those reads fails, the rows stay on screen under "Could not refresh
wiring status." with a Retry button." Sources: `components/reservations/ReservationWiringTab.tsx`
line 166 (`LoadErrorNotice what="wiring status"`), `components/ui/LoadError.tsx`
("Could not refresh {what}."); changelog issue #1331.

C8. `user-ai.html`, `#commit`: a paragraph after the legend's `</ol>` (line 205). "While
it is open the commit dialog checks the proposed devices against other bookings for the
window it holds, the same check the reservation form runs: each busy device is listed
under Busy in this window with when it is free again, and a check that cannot be made
says so with a Retry button and does not block the commit." Sources:
`frontend/src/components/topology-editor/AICommitDialog.tsx` line 245
(`WindowAvailability`); `user-reservations.html` line 194 for the shared wording.

C9. `user-topology.html`, `#save`: a paragraph after the Restore paragraph (line 483)
and before "Leaving with unsaved changes" (line 485). "<b>When someone else saved
first.</b> Save stores your canvas only if the topology has not changed since you loaded
it. If it was saved, restored, renamed, or imported in the meantime, Save stores nothing
and a dialog titled <b>Topology changed</b> says so. <b>Reload</b> shows the stored
canvas and drops the changes on your screen, <b>Overwrite</b> saves your canvas in place
of the stored one, and <b>Keep editing</b> closes the dialog with your canvas as it is."
Sources: `frontend/src/lib/topologySaveConflict.ts` (`TOPOLOGY_CHANGED_TITLE`,
`TOPOLOGY_CHANGED_TEXT`, `RELOAD_LABEL`, `OVERWRITE_LABEL`, `KEEP_EDITING_LABEL`),
`components/topology-editor/TopologyChangedDialog.tsx`; changelog issue #1813.

C10. `admin-ldap-sync.html`, `#history` (lines 139 to 146): the run outcomes. Change the
intro at line 141 from "Three things worth knowing" to "Four things worth knowing" and
add, as the first list item: "<b>Status.</b> A run is <code>running</code>, then one of
<code>success</code> (nothing was skipped), <code>partial</code> (it finished but
skipped something, and Details says what), <code>aborted</code> (the deactivation
sweep's circuit breaker stopped it; Error gives the reason), or <code>failed</code> (the
run itself broke; Error gives the reason). A run ends <code>partial</code> with a
<code>sweep</code> entry whose reason is <code>enumeration_unavailable</code> when the
directory's listing of accounts could not be read to its end, for example when it did
not end within 2,000 pages of 500 entries. Such a run deactivates and reactivates no
one; group sync is not affected. If every run ends that way, raise the directory's page
size for HERD's service account to at least 500, or narrow
<code>LDAP_USER_BASE_DN</code>; the details are in the repository's
<a href="https://github.com/vendrabuck/HERD/blob/main/docs/TROUBLESHOOTING.md">docs/TROUBLESHOOTING.md</a>."
The run table's columns are Started, Trigger, Status, Provisioned, Added, Removed,
Skipped, Deactivated, Reactivated, Error, and Detail, and Detail holds a **Details**
button that shows the run's detail as JSON (`frontend/src/pages/admin/LdapSyncPage.tsx`
lines 360 to 428; the badge prints the status as stored, `components/ui/StatusBadge.tsx`).
Statuses: `docs/specs/identity-and-access.md` IAM-RUN-2 to IAM-RUN-5; the sweep note:
`services/auth/app/services/ldap_sync_service.py` (`SWEEP_REASON_ENUMERATION_UNAVAILABLE`),
IAM-SWEEP-5.

C11. `troubleshooting.html`, `#admin`: four accordions after "Traefik fails to restart
with a not a directory error after an upgrade" (ends at line 179).

- "Every LDAP sync run ends partial with enumeration_unavailable": "The deactivation
  sweep could not read the directory's list of accounts to its end, so it changed no
  account; group sync still ran. Usually the directory hands out fewer than 500 entries
  a page, or more than about a million accounts with an email sit under
  <code>LDAP_USER_BASE_DN</code>. Raise the service account's page size to at least 500,
  or narrow the base DN. The auth log line <code>ldap_enumeration_page_bound</code>
  carries <code>entries_seen</code>, which tells the two apart; see the repository's
  docs/TROUBLESHOOTING.md." Link `admin-ldap-sync.html#history`. Source:
  `docs/TROUBLESHOOTING.md` "Every LDAP sync run ends `partial` with
  `enumeration_unavailable`, and auth logs `ldap_enumeration_page_bound`".
- "A service will not start after an upgrade": "Read its log
  (<code>docker compose logs &lt;service&gt;</code>). A line that says upgrading its
  schema failed means one of the release's migrations failed and the schema is
  unchanged; run the upgrade by hand to see the database's own message, fix the cause,
  and restart the service. A line that says the schema is stamped at a revision not in
  this build means the database was migrated by a newer release than the image you are
  running; start the newer release again, or downgrade the schema with it first. A line
  naming config.json means the settings saved on the config page can no longer be read;
  save them again on the config page, or repair or remove the file. Each case, with the
  exact commands, is in the repository's docs/TROUBLESHOOTING.md." Sources:
  `docs/TROUBLESHOOTING.md` "A service does not start: `upgrading schema ... failed with
  <class>`", "A service does not start: `is stamped at revision ..., which is not in
  this build's migration chain`", "A service exits at startup naming config.json".
- "The config page shows no form, only reasons naming config.json": "A key placed in
  config.json by hand names a setting the page refuses, so the page shows "Could not load
  the saved configuration." with the reasons and refuses every save. Each reason names
  the key and ends with what to remove. Move any value you rely on into the environment
  first, remove the key with the command in the repository's docs/TROUBLESHOOTING.md,
  then press Retry." Source: `docs/TROUBLESHOOTING.md` "The config page refuses a key in
  config.json".
- "Every page answers 404 page not found, or the stack never comes up": "Traefik builds
  its routes from the containers through the <code>socket-proxy</code> container. If the
  proxy cannot reach the Docker socket, Traefik never starts; if Traefik runs but reads
  no routes, every path answers 404 page not found in plain text. Read
  <code>docker compose logs socket-proxy</code> and <code>docker compose logs
  traefik</code>, fix the cause, then recreate (not restart) with
  <code>docker compose up -d</code>. Rootless Docker is not supported." Source:
  `docs/TROUBLESHOOTING.md` "Every path answers Traefik's `404 page not found`, or the
  stack waits on `socket-proxy`".

C12. `troubleshooting.html`: two accordions for messages every page can show.

- In `#empty`, after the "Inventory / palette shows nothing" accordion (ends at line 79):
  "A page says "Could not load ..." with a Retry button": "The page asked the server for
  its list and got no usable answer, so it says so instead of showing an empty list, and
  a form whose record did not load cannot be saved. The reason follows the sentence, for
  example "The server did not answer." Press Retry. If a list that was already on screen
  could not be refreshed, it stays visible under an amber "Could not refresh ..." notice
  with its own Retry." Sources: `components/ui/LoadError.tsx` ("Could not load {what}.",
  "Could not refresh {what}.", Retry); `lib/errors.ts` (`loadFailureDetail`,
  `LOAD_FAILURE_NO_ANSWER`, `LOAD_FAILURE_UNREADABLE` = "The server's answer could not
  be read."); changelog issues #1320 and #1590.
- In `#resv`, after "Stuck in PENDING past its start time" (ends at line 101): "A
  message says an action "may have" happened": "No usable answer came back for a
  cancel, release, delete, revoke, or save, so HERD cannot tell whether it went through.
  The message says so, for example "No usable answer came back, so the reservation may
  have been cancelled. Check the list before trying again.", and stays until you dismiss
  it. Look at the list, which is read again, before you repeat the action." Sources: the
  sentences in `frontend/src/lib/reservationBulk.ts`, `pages/ReservationsPage.tsx`, and
  the admin pages (grep "No usable answer came back"); changelog issue #1782.

C13. `user-notifications.html`, `#panel`: a paragraph after the legend's `</ol>` (line
102). "If the bell cannot read your unread count, it shows a gray ? instead of a number
(hover: "Unread count unavailable"). If the panel cannot load your notifications it says
"Could not load notifications." with the reason and a Retry button, never "No
notifications yet.". If marking read or deleting gets no usable answer, the panel says
it may have happened; check the list before trying again." Source:
`frontend/src/components/NotificationBell.tsx` (lines 157, 171 to 181, 218 to 242, and
the three "No usable answer came back" sentences at lines 17 to 21); changelog issues
#1781 and #1800.

C14. `admin-setup.html`, `#webhooks`. Two additions.

- Line 351, the sentence "Status reads Active or Paused.": replace with "Status reads
  Active, Paused, or Delete unfinished. A webhook whose delete did not finish receives
  no events and offers only Delete; delete it again to finish." Source:
  `pages/admin/WebhooksPage.tsx` lines 160 to 168 ("Delete unfinished", "It receives no
  events. Delete it again to finish.").
- Line 356 (Deliveries), append: "Beside a delivery recorded signing key not found the
  row says "Its signing key is gone: delete this webhook and register it again."; do
  that." Source: `components/admin/WebhookDeliveriesDialog.tsx` lines 15 to 16.

C15. `admin-setup.html`, `#templates` (lines 148 to 159): two sentences.

- Line 154, after "Password fields are masked and excluded from search.", add: "Field
  keys must differ by more than letter case (ip and IP cannot both exist), and a few
  names a driver's context uses are reserved: connection_type, device_id, device_name,
  hypervisor_endpoint, hypervisor_type, request_id, reservation_id, sandbox_rlimits,
  transcript_path, and user_id, plus any key starting with secret_ on a dynamic
  template. Saving such a key is refused with "Field keys that differ only in case: ..."
  or "Field keys reserved for driver context: ..."." Source:
  `services/common/herd_common/driver_context.py` (`RESERVED_FIELD_KEYS`,
  `RESERVED_DYNAMIC_FIELD_KEY_PREFIX`, the two `*_DETAIL_PREFIX` constants); the
  template editor toasts the server's detail (`pages/TemplateEditorPage.tsx` line 333).
- The callout at line 158 ("Editing a template later is fine, ..."), append: "A field you
  rename or remove leaves its old values on existing devices. The device page lists them
  under Values with no template field, masked, with the note "The template no longer
  defines these keys, so their values are hidden."; an admin removes each with Remove in
  the device's edit form, then Save." Source: `pages/DevicePage.tsx` lines 443 to 490
  (`UntypedFieldValues`); `docs/specs/inventory.md` INV-DEV-17.

C16. `admin-setup.html`, `#dynamic`, after the legend item "Hypervisor" (line 285) and
before the callout at line 290: a paragraph. "While instance devices of a dynamic
template exist, its Recipe Driver and its Hypervisor cannot be changed, and none of its
password fields can be removed, renamed, or retyped: a save that does one of these is
refused, and the message says to wait for those instances to be torn down, or end the
reservations that hold them, then edit the template. Adding a field, editing any other
field, and changing a password field's label or default still work. A template import is
refused the same way."
Sources: `services/inventory/app/services/template_service.py`
(`DRIVER_IN_USE_DETAIL`, `HYPERVISOR_IN_USE_DETAIL`, `PASSWORD_FIELD_IN_USE_DETAIL`); the
editor shows the server's detail in its error toast (`TemplateEditorPage.tsx` line 333);
changelog issues #1988 and #1989 and the password-field entry.

C17. `admin-equipment.html`, `#inspect`, after the paragraph at line 156 (ports): a
paragraph on Duplicate, which the manual never described. "On the Inventory page an
admin's row also has a copy icon, Duplicate device. It creates a device named "Copy of
<name>" with the same template, values, and ports. Values stored under keys the
template no longer defines are left out and named in the toast ("Values with no template
field were left out: ..."); a port that could not be copied is named with the server's
reason in a toast that stays until you dismiss it." Sources:
`pages/InventoryPage.tsx` lines 265 to 273 (title "Duplicate device"), lines 540 to 600;
`lib/copyName.ts` (`COPY_NAME_PREFIX` = "Copy of "); `lib/deviceCopy.ts` lines 185 to
204; changelog issue #1827.

C18. `admin-equipment.html`, `#bulk`, the "Always dry-run first" step (line 224): append
"If the server refuses the file itself (not UTF-8, not readable JSON, the wrong shape,
or too large), the dialog shows the server's reason under the file input instead of a
plain failure." Source: changelog entry for issue #1575 (INV-BULK-17).

C19. `admin-reporting.html`, `#read`, the list at lines 116 to 119: replace the last item
("Execution runs can read n/a ...") with two items.

- "<b>A dash for a number means it could not be read.</b> Execution runs reads
  <code>n/a</code> when the execution service is unreachable or its answer cannot be
  used, and the Fleet Utilization card says "Inventory service was unreachable; fleet
  utilization is unavailable for this window." in the same case for inventory. The rest
  of the report still renders." Sources: `pages/ReportingPage.tsx` lines 600 to 620 and
  692; `docs/specs/operations-and-observability.md` OPS-REPORT-11 and OPS-REPORT-12;
  changelog issues #1977 and #1990.
- "<b>Ungrouped is people in no group.</b> In By Group and in Activity through HERD, a
  user in no user group counts under Ungrouped. If HERD could not ask for group
  membership when the report was built, every user lands in Ungrouped for that report;
  reload it later." Source: OPS-REPORT-5 ("when auth cannot answer, every user is
  `Ungrouped` and the report still answers 200"); `services/reservations/app/services/reporting_service.py`
  line 745.

C20. `glossary.html`: five entries, each a `<div id="...">` in the existing markup, placed
where shown.

- After `ldap-active-directory` (line 99): `id="single-sign-on"`, "Single sign-on
  (OIDC)": "An optional sign-in method where people press <b>Sign in with</b> and sign in
  at the company's OpenID Connect identity provider; HERD creates their account on the
  first visit and keeps roles and groups itself. A deployment setting." Link
  `quickstart.html#signin`.
- After `notification-channel` (line 95): `id="webhook"`, "Webhook": "An outbound
  subscription that sends chosen HERD events to another system as signed POSTs,
  registered by an admin on the Webhooks page. Not the same as the per-user webhook
  notification channel." Link `admin-setup.html#webhooks`.
- After `role` (line 83): `id="api-token"`, "API token": "A credential a script or
  pipeline exchanges for a short-lived access token, created by an admin for an account
  and shown once." Link `admin-setup.html#api-tokens`; and `id="secret"`, "Secret": "A
  credential HERD keeps encrypted by name for its own use, such as a hypervisor's login.
  Its value is never shown again." Link `admin-setup.html#secrets`.
- After `reservation` (line 57): `id="activity-through-herd"`, "Activity through HERD":
  "How many of a reservation's booked device-hours saw at least one action taken through
  HERD, shown as 12 of 96 h. Sessions opened directly on a device are not seen. A holder
  can declare a long-running test so a busy but quiet reservation is not read as idle."
  Link `user-reservations.html#detail`.

C21. `index.html`, two card deks.

- Line 148 (the card headed A, First-day setup): "The exact order: drivers, templates, devices,
  groups, permissions. Then API tokens, webhooks, and secrets." Keep the existing arrow
  entities only if you leave the first sentence unchanged; otherwise use commas as here.
- Line 163 (the card headed D, Utilization reporting): "Answer "who used what, for how long",
  and how much of it saw activity through HERD. CSV included."

C22. PENDING lines. Each is a placeholder for work that reaches main before the release
and that this brief could not see. The lead replaces each with fills of the kind above,
or deletes it when the merged change needs no manual edit.

- PENDING: published schema bounds, to be filled by the lead after PR #2010 merges. (The
  bounds on a published driver config schema's size and nesting, and the supported
  pattern syntax, are stated in `docs/DRIVERS.md` only on that unmerged branch; describe
  nothing about them until it lands.)
- PENDING: PR #2028 (gate and lab make targets), to be filled by the lead after it
  merges; no manual impact expected.
- PENDING: the lane for #2008 and #2009, to be filled by the lead after it merges; no
  manual impact expected.
- PENDING: the lane for #2016 (request deadlines: some pages answer "unavailable"
  sooner), to be filled by the lead after it merges; likely touches the C12 "Could not
  load" accordion and any page that names a wait time.
- PENDING: the lane for #2004 and #2005 (template and hypervisor edits and deletes
  refused with a reason while an instance is being created or torn down), to be filled
  by the lead after it merges; likely extends C16 and the hypervisor delete sentence at
  `admin-setup.html` line 252.
- PENDING: the directory-connection change in auth (LDAP: HERD reads the configured
  server only; Active Directory forests may need a Global Catalog URL), to be filled by
  the lead after it merges; likely touches `admin-ldap-sync.html` and the C2 "Could not
  reach HERD" accordion.
- PENDING: #2007, to be filled by the lead after it merges. The changelog names it as
  the wiring retry channel's map of a switch to the last route pin it loaded; no manual
  impact expected (this brief's judgment, not verified).

## D. Corrections to existing text

D1. `user-reservations.html` line 140, the per-row buttons. Today: "The last column
holds a green <b>Release</b> and a red <b>Cancel</b> text button, ... Cancel asks first,
in a dialog titled <b>Cancel Reservation</b>: "Cancel this reservation? This releases
its devices and cannot be undone.", with the buttons <b>Cancel reservation</b> and
<b>Keep reservation</b>." In 0.8.0 the red Cancel comes first and the green Release
after it, and the row's confirmation names the reservation. Replace with: "The last
column holds a red <b>Cancel</b> and, after it, a green <b>Release</b> text button, shown
by the same rule as the bulk actions: Cancel on any PENDING, PENDING_PROVISION, or ACTIVE
reservation you own or, as an admin, anyone's; Release on an ACTIVE reservation you own.
Cancel comes first so a refresh that adds Release never moves it. Release acts at once.
Cancel asks first, in a dialog titled <b>Cancel Reservation</b> that names the
reservation: "Cancel reservation f1a2b3c4 ("HA failover regression")? This releases its
devices and cannot be undone.", with the buttons <b>Cancel reservation</b> and <b>Keep
reservation</b>." Source: `pages/ReservationsPage.tsx` lines 268 to 318; changelog
issue #1331 (RES-CANCEL-7, RES-CANCEL-8).

D2. `user-reservations.html` line 265 (the detail-modal mockup) and line 294 (the
"Re-wiring a live reservation" callout). The mockup draws Release before Cancel; swap
the two `<span>`s so the red Cancel comes first. In line 294 change "The green Release
and red Cancel buttons at the bottom of the Details tab" to "The red Cancel and green
Release buttons at the bottom of the Details tab". The modal's confirmation keeps "Cancel
this reservation?", so the rest of line 294 is right. Source:
`components/reservations/ReservationDetailModal.tsx` lines 426 to 448 and 523 to 527.

D3. `user-assistant.html` line 84: "It sits alongside Details, Inventory, Routes, and
Schedule." The tab row is Details, Inventory, Routes, Wiring, Schedule, then AI
Assistant. Replace with "It sits after Details, Inventory, Routes, Wiring, and
Schedule." This error predates 0.8.0. Source:
`components/reservations/ReservationDetailModal.tsx` lines 251 to 257.

D4. `admin-reporting.html` line 119: replaced by C19's two items.

D5. The five `- Manual:` changelog lines (there are seven in `make changelog`; two are
not edits to make). Each was checked against the page it names:

| Changelog line | Manual note | State on main 9b445af7 |
|---|---|---|
| 53 | the AI page describes the generate window and the commit dialog's carried times | done: `user-ai.html` lines 118 and 173 |
| 60 | the Activity column, the Details figure, and the report's activity section and CSV | done: `user-reservations.html` lines 137 and 284, `admin-reporting.html` lines 138 to 153 |
| 90 | early endings count to the real end; before 4 September 2026 the whole booking | done: `admin-reporting.html` lines 107 and 117 |
| 96 | the Execution runs card leaves out HERD's own health checks | done: `admin-reporting.html` line 107 |
| 131 | calendar overlaps stack in lanes | done: `user-reservations.html` line 342 |
| 493 | search opens the accordion holding the match (#1361) | describes the search script, not a page; done in `assets/manual.js` and `troubleshooting.html` line 49 |
| 743 | search across the manual (#1298) | describes the search feature; done; the release page's "Also" list mentions it |

No sentence these notes name is false on main. Nothing to correct beyond D1 to D4.

## E. Verified as already correct, and changes a reader cannot see

E1. Verified in the current manual; do not re-do (page and lines checked against the
source named):

- `admin-setup.html` lines 98 to 100 (roles table rows for tokens, webhooks, secrets),
  108 (single sign-on in "Where accounts come from"), 206 to 207 (Users page), 251 to 254
  (hypervisor Secret, Bookable by device group, Enabled), 341 to 371 (API tokens,
  webhooks, secrets): match `FEATURES.md` and the three admin pages, except C14's two
  webhook additions.
- `user-reservations.html` lines 133 to 137 (filter panel, saved choices, Activity
  column), 194 (busy devices, except C3's sentence), 279 (Schedule tab), 283 to 284
  (long-running test, Activity row), 342 (calendar lanes).
- `user-ai.html` lines 118 (the generate window: free for the whole window, start grace,
  365 days, 30 days, retry when bookings cannot be checked) and 173 (the commit dialog's
  carried times and the "Devices were chosen for the earlier window" note).
- `admin-reporting.html` lines 107, 117, and 138 to 153 (real end, execution runs,
  Activity through HERD).
- `admin-health-config.html` lines 112 to 115 (health badge states after issue #1694)
  and 188 to 194 (scheduled apply rules).
- `user-topology.html` lines 68 to 119 (Topologies list), 208 and 336 (keyboard), 479
  (saves that change nothing), 485 (leaving with unsaved changes), 501 to 503 (Save as
  Template toast and the Topology Templates page).
- `user-assistant.html` lines 179 to 180 (thread survives tab switches; Start new
  conversation): the chat is the only assistant, as issue #1338 made it.
- `quickstart.html` lines 91, 119, 124 (no Register link in LDAP mode), 154 (empty
  device text), 194 (Reporting hidden from non-admins), 197 (header name).
- `troubleshooting.html` lines 58 to 59 (too many sign-in attempts), 65 to 66 (tabs
  share one session), 68 to 69 (certificate), 171 to 178 (token settings, gateway
  ports, Traefik mount).
- `admin-equipment.html` line 149 (role-aware empty inventory text).

E2. Not described in the manual, by decision:

- The external `/api/v1` facade. The manual covers the API only by pointing at
  `docs/EXTERNAL_API.md` (`admin-setup.html` lines 348 and 359). The 503-on-create note
  (issue #2023: a create answered 503 may still have booked; list before retrying) goes
  on the release page's "Also" list only.
- Superadmin API routes that repair single sign-on accounts (issue #1399), the admin
  re-drive for pinned release wiring rows (issue #1199), the `GET /runs` initiator
  filters (issue #1937), and `POST /device-check` (issue #1702): API only, no screen.
- The config page: OIDC group, refused-save alert, bounded number inputs, no database
  credential fields (issues #37, #1752, #1755). The manual does not describe the config
  editor's fields; C11's accordion covers the one refusal an admin meets, and the
  upgrade steps cover the rest.
- "Values withheld" badges and the field-data notice on the device page, the purpose
  review, and run lists (issues #1856, #1828, the depth-bound entries). They appear only
  for records stored before 0.8.0 with extremely deeply nested values; the manual does
  not describe them.
- The author credit line under the sign-in, Register, and config cards and in the About
  page's Frontend card (changelog Frontend entry). The mockups need not draw it.
- Accessibility work with no new control: dialogs named by their own titles, list name
  cells as links, the edit-devices rows as buttons, announced availability answers
  (issues #1317, #1318, #1405, #1939).

E3. Not visible to a manual reader: no manual page change, release page mention at most.
The remaining Added, Changed, and Fixed entries fall in these groups:

| Group | Examples (issue numbers are the changelog's) | Where it shows on the release page |
|---|---|---|
| Request bounds and refusals of malformed input | NUL characters, lone surrogates, nesting depth, column widths, body size (#1764, #1803, #1455, #1456, #1466, #1484, the depth entries) | "Also": hardened line |
| Upstream answers read through one guarded helper | paging bounds, `total` checks, unusable bodies (#1977, #1990, #1991, #2023, #1577) | "Also": external API line; C19 |
| Wiring, VLAN, and route-pin ledgers | claims, parks, release races, pin order (#1357, #1479, #1496, #1497, #1501, #1814, #1823, #1987) | "Also": Layer 2 line for the visible part |
| Driver sandbox and package handling | process groups, threads, stdout, tar ceilings, cache SHA256, file names (#1407, #1649, #1701, #1747, #1785) | "Also": operations line (process bound); upgrade steps 3 and 12 |
| Concurrency of inventory writes | 404 or 409 instead of 500 when a row is deleted mid-write (#1829) | not mentioned |
| Reservation booking internals | advisory locks, batch status writes, exclusive-hold overlap log (#1351, #1964, #1965) | not mentioned |
| Auth and directory internals | bcrypt off the event loop, cost cap, multi-tab refresh, LDAP filter and attribute handling (#1316, #1355, #1425, #1446, #1448) | "Also": hardened and directory lines |
| Assistant provider protocol | tool-choice fallbacks, conversation replay, masks (#1464, the tool-loop entries) | not mentioned |
| Frontend internals | query client, structural sharing, isolates for operator text, list walkers (#1336, #1841, #1854) | not mentioned |
| Tooling, gates, CI, seed, load | `make init` signals, gate traps, seed reruns, p95 budgets (#1305, #1307, #1739, #1742, #1753) | quality bar; "Also": developer line |
| Tests and Docs entries | 174 Tests and 55 Docs lines | none |

Coverage ledger: `make changelog` at main 9b445af7 holds 31 Added, 107 Changed, 277
Fixed, 8 Security, 5 Auth, 3 Frontend, 1 Ops, 28 Upgrade, and 7 Manual entries, plus
Tests, Docs, Build, CI, Chore, License, and Tooling lines. Every Upgrade line is in the
table under Part A's `#upgrade`. The user-visible Added, Changed, Fixed, Security, Auth,
and Frontend entries are in Parts A, C, and D, or are in E1 as already described; the
rest are in E2 and E3 by group. If a reviewer finds an entry that changes text on a
screen and is in none of these places, add it to the PR body and fix it; do not drop it.

## Could not verify

- Nothing in this brief was seen rendered: no stack was available, so every label comes
  from the source file named beside it. Check each against the running UI.
- The exact JSON a run's Details shows for `enumeration_unavailable`. The service adds a
  record `{"reason": "enumeration_unavailable", ...}` to a `sweep` category
  (`ldap_sync_service.py`, `sweep_note`), but the shape of the category container in the
  stored detail was not traced; C10 says only "a `sweep` entry whose reason is
  `enumeration_unavailable`".
- Whether any security advisory is addressed by 0.8.0. Nothing in the repository says
  so; the lead decides, and the working rules say how to word it.
- The final wording of everything under the PENDING lines in C22.
- The quality figures and the release and tag facts listed under "To fill at release".

## F. Definition of done

- `env -u VIRTUAL_ENV uv run --frozen pytest tests/unit/test_manual_release_pages.py
  tests/unit/test_manual_search_index.py -q` passes: every page's header link targets
  `release-0-8-0.html` with the text "Release 0.8.0", every release page's sidebar lists
  0.8.0 to 0.1.0 newest first with its own entry active, the 0.7.0 dek links 0.8.0, no
  demoted page carries an expiring phrase, and the committed search index matches a
  fresh `make manual-index`.
- `grep -l "release-0-7-0" docs/manual/*.html` lists only the eight release pages (their
  sidebars, the 0.8.0 page's back link, and the 0.6.0 page's forward link); no ordinary
  page links it.
- `grep -n "0\.7\.0" docs/manual/*.html` outside `release-0-*.html` finds only the
  deliberate ones: the skew row at `admin-setup.html` line 318, and the facts that stay
  true, `admin-setup.html` line 253 ("before 0.7.0") and `troubleshooting.html` lines 172
  and 178.
- A byte scan of every touched file finds no em-dash, en-dash, box-drawing character,
  bullet glyph, arrow character, or emoji, and no loopback or private address was added.
- Every `href` in `docs/manual/` resolves, including the new anchors `#upgrade` on the
  release page and the glossary ids from C20.
- Visual QA in a browser: the new page, the demoted 0.7.0 page, `index.html`, and one
  repointed ordinary page render with the header's active state correct; the edited
  modal mockup in `user-reservations.html` and the About mockup render without horizontal
  overflow at phone width.
- Every UI string in Parts C and D is checked once against the running stack or the
  source line cited; any mismatch is reported in the PR body.
- The PR body lists every page touched, cites the brief part for each change, states
  which Part E items were verified unchanged, and says how each PENDING line was
  resolved.
