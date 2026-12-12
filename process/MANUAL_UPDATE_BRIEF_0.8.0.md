# Brief for Claude Design: bring the HERD manual up to v0.8.0

Repo: vendrabuck/HERD, branch main at `{{MAIN_COMMIT}}` (this brief was drafted against
main 9b445af7 and brought up to the merged release commit 096765aa, version 0.8.0; no
commit between the two touched `docs/manual/`). The manual is the HTML under
`docs/manual/` (23 pages plus `assets/`: 16 ordinary pages and seven release pages),
published at <https://vendrabuck.github.io/HERD/manual/>. It was last refreshed to 0.7.0
by the commits e6bed6c4 to 36d5fe38 (2026-11-08). Since then the manual gained search
(ad3fabf0, 1dfb7918, ffee847b, 6d14ef18) and about 45 spot edits, each made by the code
PR that changed the screen it describes. Those spot edits stay as they are; most of what
0.8.0 changed on screen is therefore already on the pages, and this brief lists only what
is still missing or wrong. The spot edits are in `git log 36d5fe38..096765aa --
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

0.8.0 is a large release: its changelog section holds 436 Added, Changed, and Fixed
entries (31, 116, and 289), an Upgrading block of 28 numbered steps and a downgrade
paragraph, and seven Manual entries, five of which name page edits. Most of the fixes
change nothing a manual reader sees. The visible part: single sign-on through an OpenID
Connect provider; three new admin pages (API Tokens, Webhooks, Secrets); the booking
dialogs say which devices are busy and when they are free; the AI planner offers only
devices free for the window you will book; reservations show how much of their booked
device time saw activity through HERD, and a holder can declare a long-running test; the
topology editor asks before throwing away unsaved work and refuses to overwrite a canvas
someone saved after you loaded yours; every service upgrades its own database schema when
it starts. So the work is Part A (new page), Part B (repoint, 23 existing files), Part C
(fills), and Part D (corrections). Part E lists what was checked and left alone, and the
changes a manual reader cannot see.

Who carries this out: an agent working in this repository's checkout, with the
`herd-design` skill invoked before it writes or restyles any page (the skill holds the
manual's colors, type, and mockup components). There is no running HERD stack for this
work, and the agent sends no request to any HERD stack, at any address. It checks its
pages by opening the HTML files under `docs/manual/` from disk (`file://` URLs) in a
headless browser and reading screenshots of them, and it runs `make manual-index` after
its last page edit.

Sources of truth, in priority order: `frontend/src/` for exact labels and messages, the
service source named beside a quoted server message, `CHANGELOG.md` section
`## [0.8.0] - {{RELEASE_DATE}}`, `FEATURES.md`, `docs/USER_GUIDE.md`,
`docs/ADMIN_HANDBOOK.md`, `docs/ROLES.md`, `docs/TROUBLESHOOTING.md`,
`docs/OPERATIONS.md`, `docs/ENV_VARS.md`, `FRESH_SETUP.md`, `docs/EXTERNAL_API.md`. Each
label this brief quotes names the source file it was read from, and a line or a constant
where that helps; recheck it there before you write it onto a page.

## To fill at release

Every placeholder in this brief is an upper-case name inside double braces, such as `{{TAG_COMMIT}}`. The lead replaces each before
the brief is handed over:

| Placeholder | Where it is used | What it is |
|---|---|---|
| `{{MAIN_COMMIT}}` | header of this brief | main's commit when the brief is handed over |
| `{{TAG_COMMIT}}` | header; A relmeta strip | the commit tag `v0.8.0` points at, 8 hex digits |
| `{{RELEASE_DATE}}` | header; "Sources of truth" (the changelog heading); A relmeta strip; A quality intro; B About mockup | the release date, `YYYY-MM-DD` |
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

The eight pull requests merged after the first draft (#2010, #2028, #2031, #2037, #2038,
#2043, #2044, and #2045) and the release pull request (#2047, which assembled the
changelog section and its Upgrading block) are folded in: what they change on a
page is in C10, C16, C19, C22, and C23 and in Part A, and the ones a manual reader cannot
see are in E4. The brief holds no open item for the lead except the placeholders above.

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
- Every claim about the UI must be checked against the source under `frontend/src/` (or,
  for a server message, the service source this brief names); do not describe a control
  you have not found there. If something in this brief contradicts the source, follow the
  source and say so in the PR body.
- No stack: send no request to any HERD stack, at any address, and do not start one. The
  pages are static files; check them as files (see Part F).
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
  figure; where it changes a figure it says which line. A long shell command goes in a
  `<div class="cmd"><code>...</code></div>` block (styled in `assets/manual.css`, it
  scrolls sideways instead of overflowing), never in an inline `<code>`, which does not
  wrap.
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
  pages; CI fails until it is regenerated (`tests/unit/test_manual_search_index.py`).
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
list, a new `#upgrade` subsection (in place of the one-paragraph "Upgrade notes." at
line 103), the architecture paragraph, `#quality`, `#boundaries`,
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
  request body over its size limit with 413 before parsing it (256 KiB by default, with
  4 MiB more on the routes that take canvases); sign-in attempts are limited per network
  address and passwords are checked off the service's request loop; the gateway sends
  browser security headers and a content security policy on the web app; a device
  configuration that fails its schema is refused without being quoted back; a
  `config.json` of saved settings that cannot be read stops the services at startup.
  (Changelog summary "Hardening"; Security entries for issues #1424, #1326, #1466, #1484,
  #1457, #1451, and the login-attempt entry; `#1332` for the headers.)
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
  reserves; while a dynamic template has instances, its recipe driver and hypervisor
  cannot be changed, its password fields cannot be removed, renamed, or retyped, and
  neither it nor its hypervisor can be deleted. Link `admin-setup.html#templates`.
  (Issues #1694, #1785, #1988, #1989, #2004, #2005; changelog summary "Behaviour that
  changes with no upgrade step".)
- Directory sign-in: when the directory cannot be asked, sign-in says HERD could not be
  reached instead of reporting a wrong password; a login name that matches more than one
  directory entry is refused; HERD reads users and groups only from the server
  `LDAP_SERVER_URL` names, following no referral; a sync run that cannot read a mapped
  group, its whole member list included, skips the group with its members unchanged and
  holds back the deactivation of that group's members; the deactivation sweep reads at most
  2,000 pages of the directory listing and otherwise ends the run `partial` with no
  account changed. Link `admin-ldap-sync.html#history`. (Issues #1403, #1447, #2020,
  #2030; changelog summary "Sign-in and directory sync".)
- Layer 2: releasing a VLAN deletes it only from switches where HERD created it, so a
  VLAN that existed before the reservation stays. (Changelog: the `created_switch_ids`
  entries and the Layer 2 driver contract entry.)
- Operations: every host port a stack publishes is a setting, and `make stack-up` runs an
  isolated second stack beside the first; container logs are capped at 50 MB each; the
  database pool sizes are settings; execution runs under `EXECUTION_PIDS_LIMIT` (1024
  processes and threads for the whole container) instead of a host-wide process count.
  (Changelog entries for issue #1352 and the published-ports entry; Upgrading step 5.)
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
"Also" list (it does not directly follow an h2, so it starts its own search section).
The section carries the changelog's `### Upgrading from 0.7.0` block whole
(`CHANGELOG.md` lines 86 to 277 at 096765aa): its intro paragraph, its 28 steps in the
block's order, numbering, and grouping, and its "Downgrading to 0.7.0" paragraph. Then
the architecture paragraph (unchanged from `release-0-7-0.html` line 105).

How the page presents it:

- The intro paragraph as one `<p>`.
- Each of the block's group headings, "Before you upgrade", "The upgrade", and "After the
  upgrade", as a lead-in `<p><b>...</b></p>`: not an `h3`, and not a sectitle with an
  `id`, so the whole block stays one search section under `#upgrade`.
- Under each lead-in, one `<ol class="list">` with that group's steps. The second list
  carries `start="8"` and the third `start="12"`, so the numbers run 1 to 28 as in the
  changelog and a reader can quote a step by its changelog number.
- The two shell commands (steps 13 and 14) each in a
  `<div class="cmd"><code>...</code></div>` block inside the step's `<li>`, copied
  character for character from the changelog.
  Every other command, setting, file, and log name is an inline `<code>`.
- A lead-in `<p><b>Downgrading to 0.7.0</b></p>` and the downgrade paragraph as one `<p>`.
- Each repository document a step names (`docs/ENV_VARS.md`, `docs/TROUBLESHOOTING.md`,
  `docs/DRIVERS.md`, `docs/OPERATIONS.md`, `docs/EXTERNAL_API.md`) is linked at its first
  mention in the section to `https://github.com/vendrabuck/HERD/blob/v0.8.0/<path>`, so
  the link shows the text as it was at the release; later mentions are plain `<code>`.
  A heading named in quotes stays in quotes, unlinked.

The text follows: the changelog's, with the markup changed and the one edit named after
it. Keep its wording: steps 7, 8, and 17 in particular are worded as the repository words
them and say only what HERD does now; add nothing to them and take nothing out.

Intro: "Upgrade with `git pull`, then `make prod` (`make up` on a development stack).
Each service applies its own migrations when it starts, so there is no `make migrate`
step. Under `make prod`, add `-f docker-compose.yml` after `docker compose` in the
commands below. A step that names a kind of deployment applies only to that kind."

**Before you upgrade**

1. Plan for migrations that lock tables. Execution migration 0027 rewrites
   `execution_runs` in one transaction under an ACCESS EXCLUSIVE lock, so execution reads
   and writes no run until it ends: about 20 to 40 seconds per million rows on a test host
   with fsync off, longer on real disks (a year of health polls is about 5 million rows).
   The table about doubles on disk; autovacuum makes the old space reusable, and only
   `VACUUM FULL` returns it to the operating system. Reservations migration 0023 holds the
   `reservations` table's ACCESS EXCLUSIVE lock while it fills the new `ended_at` column,
   so every booking read and write waits until it commits. The schema convergence
   revisions in all eleven chains take an ACCESS EXCLUSIVE lock on each table they alter
   until that service's upgrade commits.
2. Check every number your `.env` or `config.json` sets against its range in
   `docs/ENV_VARS.md`. A value outside its range now stops the service at startup, naming
   the setting and never its value: `OUTBOX_BATCH_SIZE`, `OUTBOX_RELAY_TICK_SECONDS`,
   `OUTBOX_RETENTION_SECONDS`, and `NATS_STREAM_MAX_AGE_SECONDS` in reservations,
   execution, and now inventory; `RESERVATION_MAX_DURATION_SECONDS`,
   `RESERVATION_START_GRACE_SECONDS`, `EXPIRATION_INTERVAL_SECONDS`, and the
   purpose-classification, reminder, provisioning, calendar, and report settings in
   reservations; and `MAX_REQUEST_BODY_BYTES` (decimal digits, at least 65536) in every
   service. A very large relay tick and a very small stream maximum age are still
   accepted.
3. Remove an explicit `MAX_REQUEST_BODY_BYTES=4194304` from `.env` to take the new
   default, 262144 (256 KiB). Left in place it keeps 4 MiB on every route and gives the
   large-JSON routes 8 MiB. A client that sends a body over 256 KiB to any other route now
   gets 413 `Request body is larger than 262144 bytes`; if such bodies are legitimate,
   raise the setting on every service together.
4. Delete `VITE_AI_CHAT_ENABLED` from `.env`. It is no longer read: the reservation
   assistant is the chat for everyone, with no switch back.
5. Check the process bound. `DRIVER_RLIMIT_NPROC` now defaults to `0` (unset), and
   execution is bounded by `EXECUTION_PIDS_LIMIT`, 1024 processes and threads for the
   whole container. A `.env` that sets `DRIVER_RLIMIT_NPROC` keeps that value and its
   host-wide count. On a host whose `docker info` reports `PidsLimit: false` there is no
   process bound unless `DRIVER_RLIMIT_NPROC` is set, and then execution should run under
   a uid of its own with the value above everything that uid runs.
6. Database credentials are set in `.env` only: the config page no longer offers
   `POSTGRES_USER`, `POSTGRES_PASSWORD`, or `POSTGRES_DB`. To change the database
   password, change it in the database and in `.env`, then recreate the services.
7. LDAP deployments. If `LDAP_USERNAME_ATTRIBUTE` names `objectGUID` or `objectSid`, set
   it to `sAMAccountName` (the default) or `userPrincipalName`; until you do, sync skips
   every member as `missing_username` and holds back every removal. HERD now reads users
   and groups only from the server `LDAP_SERVER_URL` names and follows no referral: when
   your users or groups live on more than one server, point it at a server that holds the
   whole tree you search (in an Active Directory forest, a Global Catalog on port 3268, or
   3269 for `ldaps://`), or set `LDAP_USER_BASE_DN` to the part of the tree the configured
   server holds. `docs/TROUBLESHOOTING.md`, "HERD reads the configured LDAP server only",
   lists the attributes a Global Catalog must carry.

**The upgrade**

8. Run `git pull`, then `make prod`. It rebuilds every image (the images that install
   `herd-common` now install `google-re2`), pulls the pinned images,
   `wollomatic/socket-proxy` among them, recreates every container, Traefik included, and
   each service migrates its schema as it starts. Do not use `make restart`: it swaps no
   image and keeps the old Traefik, which still mounts the Docker socket. A host without
   registry access needs the new images loaded first.
9. If `docker compose up` reports services as failed to start because one service's
   upgrade took longer than its health check allows (about 70 to 85 seconds), let that
   service finish and run `make prod` again.
10. Rolling or split upgrades only (more than one replica of a service, or services
    recreated one at a time; `make prod` needs none of this). Upgrade the secrets service
    first, then integration and inventory, and register no hypervisor until inventory is
    upgraded. Upgrade execution before inventory, then inventory within about 81 seconds:
    in between, every dynamic create is held and retried, and one that still meets the old
    inventory at its fifth delivery is dead-lettered and its reservation fails, so book it
    again. Upgrade cabling in one step. Finish the rolling upgrade before relying on the
    driver cache check: a replica on 0.7.0 deletes an entry the new release marked and
    records a fresh download without the check.
11. With `DB_MIGRATE_ON_START=false` only: run `make migrate` right after the recreate.
    Until it runs, every webhook route and delivery fails on integration's missing column,
    reservations' reads fail on theirs, and execution's wiring state reads fail; an
    execution terminal event is dead-lettered about 80 seconds after its first delivery,
    so where you can, apply execution's migrations first with the one-off container
    `docs/OPERATIONS.md`, "Upgrade path", names. Migrate secrets before recreating
    integration and inventory.

**After the upgrade**

12. Register every webhook again. The upgrade pauses every subscription and drops its
    signing key, and resuming one is refused with 409 `This subscription has no signing
    key; delete it and register it again`. On Administration, Webhooks, delete each one,
    register it again, and give its receiver the new signing key, which is shown once.
    Then run `VACUUM integration.webhook_subscriptions;` once in the database
    (`docker compose exec postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"`), so the
    dropped keys leave the table's older row versions. (On the page, link the words
    "Administration, Webhooks" to `admin-setup.html#webhooks`.)
13. Give the config volume to the config service's user. On a `herd-config` volume an
    earlier release created, run once (a `cmd` block):
    `docker compose run --rm --no-deps --user root config chown -R appuser:appuser /data/herd-config`
    Until you do, the config service logs this command at startup and every save answers
    503 `The config data directory is not writable; the config service log names the
    one-time fix`. A volume created by 0.8.0 needs nothing.
14. List the keys the config page refuses. The page now refuses a key placed in
    `config.json` by hand that names a setting (another spelling of a schema key, a field
    a service reads, or `database_url`), shows the refusal in place of the form, and
    refuses every save until the key is removed. Before any save, run (a `cmd` block):
    `docker compose exec config python -c 'from app.config_store import load_config, refused_file_keys; print("\n".join(refused_file_keys(load_config())) or "none")'`
    Removing a key hands the setting to the environment or its default from the services'
    next start, so put any value you rely on, such as `SECRETS_KEK` or a tuned
    `DB_POOL_SIZE`, in `.env` first. `docs/TROUBLESHOOTING.md`, "The config page refuses
    a key in config.json", gives the command that removes one key.
15. If a service other than config exits at startup naming `config.json`, the file holds
    saved settings and cannot be read as a JSON object; `docs/TROUBLESHOOTING.md`, "A
    service exits at startup naming config.json", has the three fixes.
16. Layer 2 drivers. Re-upload `drivers/srl_l2` (`make seed-nos` replaces it) and update
    any custom Layer 2 driver so `create_vlan` answers `"created": true` or `false`
    (`docs/DRIVERS.md`). Until then, and for every VLAN allocated before the upgrade, HERD
    leaves the VLAN on the switch at release. Remove such a VLAN by hand once no live
    reservation uses its number on that switch (`docs/TROUBLESHOOTING.md`,
    `vlan_delete_skipped_not_created`).
17. Drivers that publish a config schema. Look in the inventory and execution logs for
    `driver_config_schema_too_large`, `stored_driver_config_schema_too_large`, and the
    fallback WARNING lines that name a bound, the supported pattern syntax, the step
    budget, the cap on errors, or the processor-time bound. Such a schema is judged by
    HERD's registry schema from now on; a driver needs a new schema, within the bounds in
    `docs/DRIVERS.md`, to be judged by its own.
18. Expect one extra download of each cached driver package on its first load after the
    upgrade. Until that download succeeds, a load of it during an inventory or package
    storage outage fails.
19. Read the first wiring warnings. The retry tick's first `wiring_frozen_unsettled`
    WARNING can name reservations that ended before the upgrade and still hold wiring;
    `docs/TROUBLESHOOTING.md` says what to do next. A switch whose stored routing intent
    holds more than 1,000 routes, and is not already pinned `ACTIVE` with exactly those
    routes, is recorded FAILED `l3_too_many_routes` the next time it is provisioned; cut
    its routes to 1,000 or fewer. More than one execution replica only: execution
    migration 0029 settles each Layer 3 switch that holds more than one live route pin and
    logs one WARNING per switch it settles; read those lines.
20. If the inventory log shows `devices.template_id left nullable`, give each device it
    counts a template, then run the `ALTER TABLE` statement the line gives.
21. External API clients and scripts. A `POST /api/v1/reservations` answered 503 may
    still have booked the reservation, so list your reservations before you retry
    (`docs/EXTERNAL_API.md`). A script that saves a canvas onto a topology that already
    has one must read the topology and send its `revision` as `expected_revision`, or it
    is refused with 428. A template icon set to an image on another site, or to a `blob:`
    URL, is no longer shown in the web app; upload the icon instead.
22. A secret whose name holds a control character, or U+2028 or U+2029, still works by id
    but is no longer found by name. To read it by name, create it again under a clean
    name, point its users at the new id, and delete the old one.
23. A local account whose stored password hash has a bcrypt cost above 14 (only a direct
    database write or an import makes one) no longer signs in; `docs/TROUBLESHOOTING.md`,
    "One local account always gets `Invalid credentials` after an upgrade", has the query
    and the reset. LDAP accounts whose stored email or username is the text of a binary
    attribute value are found and fixed with "LDAP accounts with a bytes-repr email or
    username" in the same file.
24. Execution withholds the refusal text of a `configure` run recorded before the upgrade
    whenever it answers a run, and the assistant masks stored configurations and runs
    before it sends them to the model provider; the upgrade rewrites no row. To find and
    rewrite those runs in the database itself, and for what stays in stored assistant
    conversations, read the issue #1457 and #1464 paragraphs of `docs/OPERATIONS.md`,
    "Upgrade path".
25. What the new figures start from. Activity through HERD counts from the upgrade on,
    with no backfill: a reservation that ended before it reads as not measured. No
    existing reservation is declared long-running. A reservation released or cancelled
    early before 2026-09-04 has no recorded end and still counts its whole booked window.
    Execution runs recorded before the upgrade take an `initiator` from what execution's
    tables show, and `unknown` where they show nothing.
26. Inventory now connects to NATS at startup and publishes through an outbox. If the
    broker is down when inventory starts, its events wait in the outbox until inventory is
    restarted with the broker reachable.
27. ai-orchestrator now reads `RESERVATION_START_GRACE_SECONDS`,
    `RESERVATION_MAX_DURATION_SECONDS`, and `RESERVATION_MAX_START_AHEAD_SECONDS` as well.
    Compose passes each from the same `.env` line, so set them in both services only if
    you set them outside compose.
28. Developers: run `make install` once. The repository pins Python 3.12, and uv replaces
    a `.venv` built on another minor version on the next `uv sync` or `uv run`.

**Downgrading to 0.7.0**

"A full downgrade to 0.7.0 has not been tested end to end. Each schema is downgraded with
the 0.8.0 image (`docker compose run --rm <svc> alembic downgrade <revision>`) before the
services are recreated on 0.7.0, reservations before inventory. Known limits follow.
Execution migration 0025's downgrade fails, changing nothing, while any wiring ledger row
holds a port name longer than 128 characters. Integration migration 0005's downgrade
pauses every webhook whose delete had begun; after a later upgrade, delete such a webhook
instead of resuming it. Integration migration 0003's downgrade gives every webhook a new
random key and keeps it paused. The downgrades of inventory 0026 and reservations 0024
drop their tables, with any unpublished event and the activity figures in them, and
secrets 0003's drops the record of which secrets a service manages." In the HTML,
`<svc>` and `<revision>` are written `&lt;svc&gt;` and `&lt;revision&gt;`.

One edit to the changelog's text, for the page: the issue numbers the block carries in
parentheses (#1348 in step 1, #1763 in step 2, #2007 in step 19) are left out above, as
the "Also" list leaves its sources out. Nothing else differs from `CHANGELOG.md`.

Coverage, for the reviewer: each `- Upgrade:` line in the 0.8.0 Delivery detail
(`CHANGELOG.md` line at 096765aa) and the block step that carries it. Steps 3, 7, 13, 15,
19, 20, 23, and 24 come from the release's own scan of the older entries, not from an
`- Upgrade:` line.

| Line | Topic | Step |
|---|---|---|
| 297 | execution migration 0028, split upgrade order for dynamic creates | 10 |
| 351 | ai-orchestrator reads the reservation window settings | 27 |
| 365 | inventory migration 0026, NATS at startup | 26; Downgrading |
| 371 | reservations migration 0024, activity ledger, no backfill | 25; Downgrading |
| 376 | reservations migration 0022, long-running columns | 25 |
| 387 | reservations migration 0023, real end, lock | 1, 25 |
| 395 | execution migration 0027, initiator, lock and size | 1, 25 |
| 473 | upgrade execution with or before inventory | 10 |
| 531 | execution migration 0025, downgrade limit | Downgrading |
| 534 | execution migration 0026, driver cache rechecked | 10, 18 |
| 544 | cabling migration 0015, `expected_revision`, one step | 10, 21 |
| 562 | `.venv` replaced, `make install` | 28 |
| 585 | hand-placed `config.json` keys | 14 |
| 636 | integration migration 0005, downgrade | Downgrading |
| 641 | execution migration 0024, VLAN `created`, `srl_l2` | 16 |
| 656 | outbox and stream settings refused at startup | 2 |
| 657 | accepted by decision (#1763) | 2 |
| 661 | database password set in `.env` only | 6 |
| 680 | `EXECUTION_PIDS_LIMIT` | 5 |
| 698 | reservations settings below their bounds | 2 |
| 706 | recreate Traefik, socket proxy | 8 |
| 716 | `VITE_AI_CHAT_ENABLED` removed | 4 |
| 719 | Traefik recreated; external icons | 8, 21 |
| 782 | `google-re2` rebuild, published-schema WARNING lines | 8, 17 |
| 793 | no migration (#1351), reservations before inventory on a downgrade | Downgrading |
| 801 | no migrate step, schema newer than the image, slow health check | intro, 9 |
| 806 | secret names with control characters | 22 |
| 812 | secrets service first | 10, 11 |
| 842 | integration migration 0003, webhook keys dropped, subscriptions paused | 11, 12; Downgrading |
| 874 | reservations migration 0020 | 11 |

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
One of 0.7.0's boundaries closed in this release: pausing a webhook now has a screen. Seven
are new." Carry forward `release-0-7-0.html` lines 127 to 145 verbatim, in order, with one
change: replace line 143 ("Pausing a webhook subscription is an API call only. ...") with
"<b>Resuming a paused webhook does not replay what it missed.</b> Events that happened
while it was paused are never sent. A delivery already under way when you pause finishes
and is recorded." Then add these seven, each grounded where shown:

- "<b>Activity through HERD sees only HERD.</b> A session opened directly on a device
  (SSH, a console cable) is not counted, and nothing before the upgrade to 0.8.0 is
  measured, so a low figure is a prompt to ask, not proof that nobody used the gear."
  (`admin-reporting.html` lines 140 and 146; `CHANGELOG.md` line 371 and Upgrading step
  25.)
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
  the upgrade, so such a VLAN is left in place; remove it by hand." (`CHANGELOG.md` line
  641; Upgrading step 16.)
- "<b>A directory sync run has no overall time limit.</b> The deactivation sweep stops at
  2,000 pages of 500 directory entries a listing and then changes no account, but a run
  is not bounded in time." (`CHANGELOG.md` line 283; `docs/TROUBLESHOOTING.md` "Every LDAP
  sync run ends `partial` with `enumeration_unavailable`".)
- "<b>A held deactivation has no time limit.</b> While a mapped directory group cannot be
  read, the deactivation sweep holds back the deactivation of every directory member of
  its HERD group, run after run, until the group is read again or its mapping is deleted.
  Meanwhile an admin deactivates a person who has left by hand." (Changelog summary,
  "Behaviour that changes with no upgrade step": "The LDAP hold above has no time bound";
  `docs/TROUBLESHOOTING.md` "HERD reads the configured LDAP server only", its last
  paragraph and the list under it.)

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
096765aa, rechecked there; the manual is byte for byte as it was at 9b445af7.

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
#1556); the text is built in `services/common/herd_common/reservation_window.py`
(`check_start_bounds`, `start_ahead_text`); the create dialog shows the server's detail
in its error toast (`frontend/src/components/reservations/CreateReservationModal.tsx`
line 242, through `errorDetail`; check there how a 422 validation detail reads before
you quote it whole).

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

C8. `user-ai.html`, `#commit`: a paragraph after the legend's `</ol>` (line 206). "While
it is open the commit dialog checks the proposed devices against other bookings for the
window it holds, the same check the reservation form runs: each busy device is listed
under Busy in this window with when it is free again, and a check that cannot be made
says so with a Retry button and does not block the commit." Sources:
`frontend/src/components/topology-editor/AICommitDialog.tsx` line 245
(`WindowAvailability`); `user-reservations.html` line 194 for the shared wording.

C9. `user-topology.html`, `#save`: a paragraph after the "Restore is blocked" callout
(lines 481 to 484) and before "Leaving with unsaved changes" (line 485). "<b>When
someone else saved first.</b> Save stores your canvas only if the topology has not changed since you loaded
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
<a href="https://github.com/vendrabuck/HERD/blob/main/docs/TROUBLESHOOTING.md">docs/TROUBLESHOOTING.md</a>.
A run that skipped a mapped group because the directory could not be read also has a
<code>sweep</code> entry whose reason is <code>group_unread</code>, with
<code>held</code>, the accounts whose deactivation it held back, and
<code>held_passes</code>, the runs in a row that held (see
<a href="#run">Running a sync</a>)."
The run table's columns are Started, Trigger, Status, Provisioned, Added, Removed,
Skipped, Deactivated, Reactivated, Error, and Detail, and Detail holds a **Details**
button that shows the run's detail as JSON (`frontend/src/pages/admin/LdapSyncPage.tsx`
lines 360 to 428; the badge prints the status as stored, `components/ui/StatusBadge.tsx`).
Statuses: `docs/specs/identity-and-access.md` IAM-RUN-2 to IAM-RUN-5; the sweep note:
`services/auth/app/services/ldap_sync_service.py` (`SWEEP_REASON_ENUMERATION_UNAVAILABLE`,
`SWEEP_REASON_GROUP_UNREAD`), IAM-SWEEP-5, IAM-SWEEP-11; `docs/TROUBLESHOOTING.md` "HERD
reads the configured LDAP server only" for `held` and `held_passes` (#2037).

C11. `troubleshooting.html`, `#admin`: four accordions after "Traefik fails to restart
with a not a directory error after an upgrade" (ends at line 178).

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

- In `#empty`, after the "Inventory says "No devices to show"" accordion (ends at line
  79), before "The Inventory list has devices but the topology palette is empty":
  "A page says "Could not load ..." with a Retry button": "The page asked the server for
  its list and got no usable answer, so it says so instead of showing an empty list, and
  a form whose record did not load cannot be saved. The reason follows the sentence, for
  example "The server did not answer." Press Retry. If a list that was already on screen
  could not be refreshed, it stays visible under an amber "Could not refresh ..." notice
  with its own Retry." Sources: `components/ui/LoadError.tsx` ("Could not load {what}.",
  "Could not refresh {what}.", Retry); `lib/errors.ts` (`loadFailureDetail`,
  `LOAD_FAILURE_NO_ANSWER`, `LOAD_FAILURE_UNREADABLE` = "The server's answer could not
  be read."); changelog issues #1320 and #1590.
- In `#resv`, after "Stuck in PENDING past its start time" (ends at line 100): "A
  message says an action "may have" happened": "No usable answer came back for a
  cancel, release, delete, revoke, or save, so HERD cannot tell whether it went through.
  The message says so, for example "No usable answer came back, so the reservation may
  have been cancelled. Check the list before trying again.", and stays until you dismiss
  it. Look at the list, which is read again, before you repeat the action." Sources:
  `frontend/src/api/reservations.ts` line 245 (`CANCEL_ANSWER_LOST_TEXT`, the quoted
  sentence), `lib/removalOutcome.ts` (`bulkAnswerLostSentence`, used by
  `lib/reservationBulk.ts`), and the admin pages (grep "No usable answer came back");
  changelog issue #1782.

C13. `user-notifications.html`, `#panel`: a paragraph after the legend's `</ol>` (line
102). "If the bell cannot read your unread count, it shows a gray ? instead of a number
(hover: "Unread count unavailable"). If the panel cannot load your notifications it says
"Could not load notifications." with the reason and a Retry button, never "No
notifications yet.". If marking read or deleting gets no usable answer, the panel says
it may have happened; check the list before trying again." Source:
`frontend/src/components/NotificationBell.tsx` (lines 157, 171 to 181, 218 to 242, and
the three "No usable answer came back" sentences at lines 16 to 21); changelog issues
#1781 and #1800.

C14. `admin-setup.html`, `#webhooks`. Two additions.

- Line 351, the sentence "Status reads <b>Active</b> or <b>Paused</b>.": replace with
  "Status reads Active, Paused, or Delete unfinished. A webhook whose delete did not finish receives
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

C16. `admin-setup.html`, `#dynamic`, after the legend's `</ol>` (line 286, after the item
"Hypervisor" at line 285) and before the calm callout that starts at line 288: a
paragraph. "While a dynamic template has instances, its Recipe Driver and its Hypervisor
cannot be changed, and neither the template nor its hypervisor can be deleted. That holds
from the moment HERD starts creating an instance until its teardown has finished, even
when no instance device shows in Inventory. While instance devices of the template exist,
none of its password fields can be removed, renamed, or retyped either. A save or delete
that does one of these is refused, and the message says why: while instance devices
exist it says to wait for those instances to be torn down, or end the reservations that
hold them, then edit the template; while an instance is still being created or torn down
it says execution still tracks an instance of the template (one being created, or one
whose teardown has not finished). Adding a field, editing any other field, and changing a
password field's label or default still work. A template import is refused the same way.
If HERD cannot check, the change is refused with "The execution service could not say
whether a dynamic instance still depends on this; nothing was changed. Try again once the
execution service answers"; "Another change to this template or hypervisor is in
progress; nothing was changed. Try again" means two such changes met; try again."
Sources: `services/inventory/app/services/template_service.py`
(`PASSWORD_FIELD_IN_USE_DETAIL` line 247, `DRIVER_IN_USE_DETAIL` line 257, `HYPERVISOR_IN_USE_DETAIL` line 262);
`services/inventory/app/services/live_ledger.py` lines 69 to 96 (`LIVE_ROWS_UNKNOWN_DETAIL`,
`ROW_BUSY_DETAIL`, `DRIVER_LIVE_ROWS_DETAIL`, `HYPERVISOR_LIVE_ROWS_DETAIL`,
`TEMPLATE_LIVE_ROWS_DETAIL`, `HYPERVISOR_DELETE_LIVE_ROWS_DETAIL`); the editor shows the
server's detail in its error toast (`frontend/src/pages/TemplateEditorPage.tsx` lines 333
and 334), and the Templates page's Delete shows the server's text for a 4xx or 503
(`pages/TemplatesPage.tsx` line 107, `lib/removalOutcome.ts` `toastRemovalFailure`);
`docs/specs/inventory.md` INV-TPL-19, INV-TPL-31, INV-TPL-33; `docs/TROUBLESHOOTING.md`
"Editing a dynamic template's driver or hypervisor, deleting a dynamic template, or
deleting a hypervisor is refused with `409` or `503`"; changelog issues #1988, #1989,
#2004, and #2005 (#2043) and the password-field entry.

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

- "<b>A figure that reads <code>n/a</code> could not be read.</b> Execution runs reads
  <code>n/a</code> when the execution service is unreachable or its answer cannot be
  used, and the Fleet Utilization card says "Inventory service was unreachable; fleet
  utilization is unavailable for this window." in the same case for inventory, and also
  when inventory has not listed the whole fleet within 20 seconds. The rest of the report
  still renders." Sources: `frontend/src/pages/ReportingPage.tsx` lines 604 to 608 (the
  fleet notice) and 692 (Execution runs); `docs/specs/operations-and-observability.md`
  OPS-REPORT-10 (`FLEET_DEVICE_WALK_DEADLINE_SECONDS`, 20, issue #2016), OPS-REPORT-11,
  and OPS-REPORT-12; changelog issues #1977, #1990, and #2016.
- "<b>Ungrouped is people in no group.</b> In By Group and in Activity through HERD, a
  user in no user group counts under Ungrouped. If HERD could not ask for group
  membership when the report was built, or did not get every answer within 10 seconds,
  every user lands in Ungrouped for that report; reload it later." Sources: OPS-REPORT-5
  ("when auth cannot answer, every user is `Ungrouped` and the report still answers
  200"; `USER_GROUPS_LOOKUP_DEADLINE_SECONDS`, 10, issue #2016);
  `services/reservations/app/services/reporting_service.py` line 772 (the `Ungrouped`
  name) and lines 951 to 956 (the deadline).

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

C22. `admin-setup.html`, `#dynamic`, the hypervisor figure's legend item 4 (line 252,
"<b>Register.</b> Deleting later fails while any template references it, same as
drivers."): append "It also fails while HERD still tracks an instance on the hypervisor,
one being created or one whose teardown has not finished, even when the instance's
template now names another hypervisor: the message starts "Cannot delete hypervisor:
execution still tracks an instance on it". End the reservations that use it, wait for
their teardown to finish, then delete again." The 503 and the busy refusal C16 quotes
apply to this delete too; C16's paragraph names them once for all four writes. Sources:
`services/inventory/app/services/live_ledger.py` line 93
(`HYPERVISOR_DELETE_LIVE_ROWS_DETAIL`); the Hypervisors page's Delete shows the server's
text for a 4xx or 503 (`frontend/src/pages/admin/HypervisorsPage.tsx` line 170,
`toastRemovalFailure`); `docs/specs/inventory.md` INV-HYP-7; `docs/TROUBLESHOOTING.md`
"Editing a dynamic template's driver or hypervisor, deleting a dynamic template, or
deleting a hypervisor is refused with `409` or `503`", its last two paragraphs; changelog
issue #2004 (#2043).

C23. `admin-ldap-sync.html`: what a sync run does when it cannot read the directory, and
which server it reads (#2037 and #2044). Two edits. Take the wording from the sources
named and add nothing to it: these two say only what HERD does now.

- `#where`, a paragraph after the list that ends at line 66 (`</ul>`): "<b>One directory
  server.</b> HERD reads users and groups only from the server <code>LDAP_SERVER_URL</code>
  names and follows no referral. When your users or groups live on more than one server,
  point it at a server that holds the whole tree you search (in an Active Directory
  forest, a Global Catalog on port 3268, or 3269 for <code>ldaps://</code>), or set
  <code>LDAP_USER_BASE_DN</code> to the part of the tree the configured server holds. The
  attributes a Global Catalog must carry are listed in the repository's
  <a href="https://github.com/vendrabuck/HERD/blob/main/docs/TROUBLESHOOTING.md">docs/TROUBLESHOOTING.md</a>,
  "HERD reads the configured LDAP server only"." Source: `CHANGELOG.md` Upgrading step 7;
  `docs/TROUBLESHOOTING.md` "HERD reads the configured LDAP server only"; IAM-LDAP-17.
- `#run`, the list item "An outage skips the group." (line 127): replace it with
  "<b>An outage skips the group.</b> If the directory cannot be asked about a group, or
  does not hand over the group's whole member list, that group's reconcile is skipped
  entirely for the run rather than guessed at, and its members stay as they are; the
  next run converges it. While the group stays unread, the deactivation sweep holds back
  the deactivation of every directory account in its HERD group, with no time limit, and
  the run's Details say so (see <a href="#history">Run history</a>)." Sources: changelog
  summary "Sign-in and directory sync" ("A sync run that cannot read a mapped group holds
  back the deactivation of that group's members. ... a group whose read does not finish
  is skipped with its members unchanged"); `docs/TROUBLESHOOTING.md` "A large LDAP group
  is skipped as `directory_unavailable`, ..." and the last paragraph of "HERD reads the
  configured LDAP server only"; IAM-SWEEP-11, IAM-LDAP-18. C10 gives the `group_unread`
  entry the Details show.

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

D5. The five `- Manual:` changelog lines that name page edits (the 0.8.0 section of
`CHANGELOG.md` holds seven; two are not edits to make). Each was checked against the page
it names; line numbers are `CHANGELOG.md` lines at 096765aa:

| Changelog line | Manual note | State on main 096765aa |
|---|---|---|
| 353 | the AI page describes the generate window and the commit dialog's carried times | done: `user-ai.html` lines 118 and 173 |
| 360 | the Activity column, the Details figure, and the report's activity section and CSV | done: `user-reservations.html` lines 137 and 284, `admin-reporting.html` lines 138 to 153 |
| 390 | early endings count to the real end; before 4 September 2026 the whole booking | done: `admin-reporting.html` lines 107 and 117 |
| 396 | the Execution runs card leaves out HERD's own health checks | done: `admin-reporting.html` line 107 |
| 431 | calendar overlaps stack in lanes | done: `user-reservations.html` line 342 |
| 804 | search opens the accordion holding the match (#1361) | describes the search script, not a page; done in `assets/manual.js` and `troubleshooting.html` line 49 |
| 1054 | search across the manual (#1298) | describes the search feature; done; the release page's "Also" list mentions it |

No sentence these notes name is false on main. Nothing to correct beyond D1 to D4.

## E. Verified as already correct, and changes a reader cannot see

E1. Verified in the current manual; do not re-do (page and lines checked against the
source named):

- `admin-setup.html` lines 98 to 100 (roles table rows for tokens, webhooks, secrets),
  108 (single sign-on in "Where accounts come from"), 206 to 207 (Users page), 251, 253,
  and 254 (hypervisor Secret, Bookable by device group, Enabled; line 252 is C22's), 341
  to 371 (API tokens, webhooks, secrets): match `FEATURES.md` and the three admin pages,
  except C14's two webhook additions.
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
  on the release page only, in its "Also" list and its upgrade step 21.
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
| Upstream answers read through one guarded helper, and request-path deadlines | paging bounds, `total` checks, unusable bodies, one deadline for a chain of reads (#1977, #1990, #1991, #1992, #2016, #2023, #1577) | "Also": external API line; C19 |
| Wiring, VLAN, and route-pin ledgers | claims, parks, release races, pin order, key-based writes, one live route pin per switch (#1357, #1479, #1496, #1497, #1501, #1814, #1823, #1987, #2007, #2008, #2009) | "Also": Layer 2 line for the visible part; upgrade step 19 |
| Driver sandbox and package handling | process groups, threads, stdout, tar ceilings, cache SHA256, file names (#1407, #1649, #1701, #1747, #1785) | "Also": operations line (process bound); upgrade steps 5 and 18 |
| Driver-published config schemas | structural bounds, step budget, processor-time bounds, RE2 patterns (the `PUBLISHED_SCHEMA_*` entries, CFG-SCHEMA-15 and CFG-SCHEMA-16) | upgrade steps 8 and 17 |
| Concurrency of inventory writes | 404 or 409 instead of 500 when a row is deleted mid-write (#1829) | not mentioned |
| Reservation booking internals | advisory locks, batch status writes, exclusive-hold overlap log (#1351, #1964, #1965) | not mentioned |
| Auth and directory internals | bcrypt off the event loop, cost cap, multi-tab refresh, LDAP filter and attribute handling, one builder for every directory connection, ranged member reads (#1316, #1355, #1425, #1446, #1448, #2030) | "Also": hardened and directory lines; C23; upgrade steps 7 and 23 |
| Assistant provider protocol | tool-choice fallbacks, conversation replay, masks (#1464, the tool-loop entries) | not mentioned |
| Frontend internals | query client, structural sharing, isolates for operator text, list walkers (#1336, #1841, #1854) | not mentioned |
| Tooling, gates, CI, seed, load | `make init` signals, gate traps, hang-up traps on gate and lab lines, seed reruns, p95 budgets (#1305, #1307, #1739, #1742, #1753, #1999, #2000) | quality bar; "Also": developer line |
| Tests and Docs entries | 182 Tests and 57 Docs lines | none |

Coverage ledger: the 0.8.0 Delivery detail in `CHANGELOG.md` at 096765aa holds 31 Added,
116 Changed, 289 Fixed, 8 Security, 5 Auth, 3 Frontend, 1 Ops, 30 Upgrade, and 7 Manual
entries, plus 182 Tests, 57 Docs, 8 Build, 5 CI, 2 Chore, 1 License, and 1 Tooling lines.
Every Upgrade line is in the coverage table under Part A's `#upgrade`, and every step of
the Upgrading block is on the page. The user-visible Added, Changed, Fixed, Security, Auth,
and Frontend entries are in Parts A, C, and D, or are in E1 as already described; the
rest are in E2, E3, and E4. If a reviewer finds an entry that changes text on a screen
and is in none of these places, add it to the PR body and fix it; do not drop it.

E4. The pull requests merged after the first draft (9b445af7), each checked against the
manual at 096765aa. What one of them changes on a page is a fill above; these lines say
what was checked where a manual reader sees nothing.

- #2010 (published driver config schema bounds; `docs/DRIVERS.md` states them). The
  manual does not describe driver-published config schemas: a search of
  `docs/manual/*.html` for "schema" finds only the Template glossary entry, the
  assistant's "Config schema" tool row, the route import's "device config schema" note,
  and release pages. The operator's part is the release page's upgrade steps 8 and 17;
  nothing else goes on a page.
- #2028 (closes #1999 and #2000): the hang-up traps of the gate and lab make targets. The
  manual names none of those targets outside the old release pages' quality notes,
  which stay as they are.
- #2031 (closes #2008 and #2009): execution's key-based wiring ledger writes and the
  order it picks a row by key. No label, message, or status on a screen changes; the
  Wiring tab shows the same row statuses (`user-live-editing.html` `#wiring`).
- #2038 (closes #2016 and #1992): one deadline for a request's chain of reads of another
  service. Reaching a deadline takes the failure path the request already had, with the
  message it already showed, and the manual names none of these waits. The two report
  cases a reader can tell apart are in C19 (the fleet notice, Ungrouped). #1992 answers
  503 instead of 500 on inventory's reads of auth's groups, with no page text.
- #2037 (auth builds every directory connection one way): the page part is C23 and the
  "Also" directory line. C2 stays as written: a referral answer to the login search, the
  service-account bind, or StartTLS answers the 503 that its "Could not reach HERD"
  accordion covers, and one to the user's own bind answers the 401 its "Invalid
  credentials" accordion covers (`docs/TROUBLESHOOTING.md` "HERD reads the configured
  LDAP server only"; `frontend/src/lib/login.ts` lines 88 to 90).
- #2043 (closes #2004 and #2005): the page part is C16 and C22.
- #2044 (closes #2030): a group whose member list is not read whole is skipped with its
  members unchanged; the page part is C23's `#run` item and the "Also" directory line.
- #2045 (closes #2007): one live route pin per reservation and switch, held by a
  database index. No screen changes; migration 0029's WARNING lines are the release
  page's upgrade step 19.
- #2047 (the release): the changelog section and its Upgrading block, which Part A's
  `#upgrade` now carries step for step, and the version 0.8.0.
- Three that merged before 9b445af7 and that the first draft covered by issue number,
  rechecked against the merged text: #2024 (closes #2020; C10, C11, the "Also" directory
  line, and the boundary on sync run time), #2025 (closes #1990 and #2023; C19, the "Also"
  external API line, and upgrade step 21), and #2027 (tests only, #1997 and #2014; no
  page).

## Could not verify

- How each fill looks rendered: no stack is available, so every label comes from the
  source file named beside it, and only the static pages can be seen, in screenshots of
  the files from disk.
- Whether any security advisory is addressed by 0.8.0. Nothing in the repository says
  so; the lead decides, and the working rules say how to word it.
- The quality figures and the release and tag facts listed under "To fill at release".

Traced since the first draft: a sync run's Details show the run's stored detail, an
object with one key per category; `sweep` is a list of records, each with a `reason`
(`enumeration_unavailable`, `breaker_tripped`, `email_unreadable`, or `group_unread`) and
that reason's fields (`ldap_sync_service.py`, `_CappedCategory.dump`, `_Tally.detail`,
`sweep_note`). C10's wording holds.

## F. Definition of done

- `make manual-index` was run after the last page edit, and the regenerated
  `docs/manual/assets/search-index.js` is committed with the pages.
- The three manual guards pass, run from the checkout's root:
  - `tests/unit/test_manual_release_pages.py`: every page's header link targets
    `release-0-8-0.html` with the text "Release 0.8.0", every release page's sidebar
    lists 0.8.0 to 0.1.0 newest first with its own entry active, the 0.7.0 dek links
    0.8.0, and no demoted page carries an expiring phrase.
  - `tests/unit/test_manual_search_index.py`: the committed search index matches a fresh
    generation, every page loads `assets/manual.js` once, and every anchor and sidebar
    target is a section boundary.
  - `frontend/src/test/manual/manualSearch.test.ts`: the search script's reading of every
    real page matches the index.

  The first two: `env -u VIRTUAL_ENV uv run --frozen pytest
  tests/unit/test_manual_release_pages.py tests/unit/test_manual_search_index.py -q`.
  The third: `cd frontend && npx vitest run src/test/manual/manualSearch.test.ts` (run
  `make frontend-install` first if `frontend/node_modules` is missing or stale). None of
  them needs a stack.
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
- Visual QA from disk: open the pages as files (`file://` URLs of `docs/manual/*.html`)
  in a headless browser, take screenshots, and read them. The new page, the demoted
  0.7.0 page, `index.html`, and one repointed ordinary page render with the header's
  active state correct; the new page's `#upgrade` list and its two `cmd` blocks, the
  edited modal mockup in `user-reservations.html`, and the About mockup render without
  horizontal overflow at phone width (about 390 px) and at desktop width. No request goes
  to any HERD stack for this.
- Every UI string in Parts C and D is checked once against the source line cited; any
  mismatch is reported in the PR body.
- The PR body lists every page touched, cites the brief part for each change, and states
  which Part E items were verified unchanged.
