# Bring the HERD manual up to v0.9.0

Repo: vendrabuck/HERD, main at `b123868cb` (the next-dev bump after the release, 0.10.0.dev0;
it differs from the tagged commit only in version strings, and no commit between the two
touches `docs/manual/`). The manual is the HTML under `docs/manual/` (25 pages plus
`assets/` once this brief's page is added: 16 ordinary pages and nine release pages),
published at <https://vendrabuck.github.io/HERD/manual/>. It was last refreshed to 0.8.0 by
PR #2051. Since then the content of the ordinary pages reached the manual through the code
and manual PRs of the 0.9.0 cycle (`git log v0.8.0..v0.9.0 -- docs/manual/`): the accuracy
audit #2063, the real screenshots #2074 and the figure work #2079, #2093, #2096, #2108,
#2124, and #2126, and the code PRs that changed a screen (#2073, #2091, #2100, #2104,
#2109, #2111, #2113, #2114). So this brief asks only for the release page and the
release repoint. v0.9.0 is tagged at `4b72dac1d0a80e82addbffadc424e07c84acc0c7`, release date
2026-12-18, GitHub Release <https://github.com/vendrabuck/HERD/releases/tag/v0.9.0>.

Scope: `docs/manual/**`, its changelog fragment, the release list in
`frontend/src/test/manual/manualSearch.test.ts`, and this brief. One branch,
`docs/manual-0-9-0`, one PR. No figure changes: #2124 and #2126 retook and added them.

0.9.0 is phase 1 of the lab backbone (shared trunks between Layer 2 switches, protected
backbone ports, the Connections page's Sharing column, wiring paths chosen around held
ports), refused wiring shown to the owner with a notification and retried, first-run
improvements, clearer reservation screens, time limits on the AI calls with the commit
toast's outcomes, a gateway that allows 300 seconds to read a request, and a manual whose
figures are screenshots. Part A writes the release page; Part B repoints the other pages.
Parts C and D are empty, and Part E records what was checked and left alone.

Sources for this release, in priority order: the code under `frontend/src/` and the
services at the tag, the running seeded stack (none: no figure changes), `CHANGELOG.md`
section `## [0.9.0] - 2026-12-18` (its summary, `### Upgrading from 0.8.0`, and
`### Delivery detail`), the release gate's log on the tagged commit, and the issues named
in the known boundaries (#2115, #2122, #2029) with the open pull request #2123.

## Filled at release

The quality figures were read from the release gate's log on the tagged commit (the
`make everything` run of 2026-12-18 that passed), summarized with
`python3 -I scripts/gate_summary.py summarize <log>`. The summary gives the phase table,
the two load lines, and the total: 66,680 passed, 0 failed, 0 errors, 1,142 skipped across
83 pytest sessions and 2 vitest runs. The split of the backend count and the coverage
figures were read from the same log: each suite's pytest summary line and its coverage
`TOTAL` line, and vitest's coverage summary. Nothing is left for the reader to fill.

## A. New page: `release-0-9-0.html`

Copy the structure of `docs/manual/release-0-8-0.html`: the head and the release-page
`.relmeta` style (lines 1 to 18), the header (21 to 33), the sidebar (36 to 59), the dek
and relmeta (63 to 71), the "Read this before you file a bug" box, then the six sections
`#what`, `#highlights` (cards and "Also in this release"), `#upgrade` (a `sectitle` inside
`#highlights`, as on 0.8.0), `#quality`, `#boundaries`, and `#manual`, and the footer.

- Title "HERD Manual: Release 0.9.0", h1 "Release 0.9.0". The header link and the
  sidebar entry for 0.9.0 carry `class="active"`; the sidebar lists 0.9.0 to 0.1.0.
- relmeta: Version `v0.9.0`, Released `2026-12-18`, Tagged commit `4b72dac1` (the tag,
  `git rev-parse v0.9.0^{commit}`).
- `#what` and the cards: from the changelog summary. Each card links the manual section
  that explains it: `admin-equipment.html#sharing` and `user-live-editing.html#conflicts`
  (shared trunks, held ports); `user-live-editing.html#wiring` and
  `user-notifications.html#settings` (refused wiring); `admin-setup.html` and
  `user-ai.html#have` (first run); `user-reservations.html#list` and `#create`
  (reservation screens); `user-ai.html#commit` and `troubleshooting.html#ai` (AI time
  limits and commit outcomes); `quickstart.html` and `user-live-editing.html` (the
  screenshots). Strings to recheck in the code: `WIRING_REFUSED_SHORT_TEXT` in
  `frontend/src/lib/wiringRefusal.ts`; the "Wiring not set up" label in
  `frontend/src/pages/SettingsPage.tsx`; `EMPTY_LAB_TEXT` and `NO_DEVICE_TEMPLATES_TEXT` in
  `frontend/src/lib/firstRun.ts`; `OPEN_RESERVATION_LABEL` in
  `frontend/src/lib/openReservation.ts`; the Sharing column in
  `frontend/src/pages/admin/ConnectionsPage.tsx`; the backbone tag and its title in
  `frontend/src/components/topology-editor/wiring/PortColumn.tsx`; `assistantAvailable`
  in `frontend/src/components/reservations/ReservationDetailModal.tsx`; the 504 text in
  `services/ai-orchestrator/app/services/generator.py`; the AI defaults in
  `services/ai-orchestrator/app/config.py`; the toast's outcomes in
  `frontend/src/lib/aiCommitConfigToast.ts`; the read timeout in `docker-compose.yml`. The
  figure count (39 screenshots, 45 figures) is a count of the `shot:` markers and the
  `<figure class="shot">` elements under `docs/manual/`.
- `#upgrade`: the changelog's `### Upgrading from 0.8.0`, shortened without changing a
  fact, keeping every step that can hurt an operator who skips it (the umask step, the
  execution pool floor and `idle_session_timeout`, `make prod` recreating Postgres with
  its data kept, `DB_MIGRATE_ON_START=false`, the rolling order), and pointing to the
  changelog for the full text. The downgrade paragraph keeps the revisions and the
  shared-chain warning.
- `#quality`: in the 0.8.0 page's shape. The figures, all from the gate log:
  - 45,269 backend unit tests passed (36,725 in the 13 service suites, 8,269 in the
    repo-root suite, 275 in the AI mock's and the restarter's suites), 1,114 skipped;
    line coverage of the 13 service suites 96.9% (38,305 statements, 1,189 missed), the
    lowest service config at 91.6%.
  - 9,653 frontend tests in 293 files, run twice (UTC and `America/Los_Angeles`); coverage
    97.64% lines, 96.32% statements, 93.51% branches, 95.41% functions.
  - 12 contract tests; 483 integration tests (459 passed in the main pass, 21 skipped there:
    7 LDAP, 11 OIDC, 3 that need an unconfigured AI provider; 3 deselected as `ai_model`);
    468 end-to-end tests (11 on the unseeded stack, 461 passed and 7 exempt skips on the
    seeded stack), 32 of the seeded passes being the smoke pass's routed pages; 69 live
    LDAP, 11 live OIDC, 3 OIDC browser tests; 29 NOS lab tests; 57 Postgres-live suites
    with 1,032 tests.
  - Load: 20 users, 60 s, 787 requests, 0 failures, median 13 ms, p95 220 ms, 8 budgeted
    endpoints within budget; OIDC sign-in load: 5 users, 30 s, 1,320 requests, 0
    failures, median 6 ms, p95 69 ms.
  - New in the gate since 0.8.0: the purpose-classification drain and check on the AI
    mock (#2076). The gate answers AI requests from the scripted mock; say so.
- `#boundaries`: the changelog's known boundaries, read against `gh issue view 2115`,
  `2122`, `2029` and `gh pr view 2123`. #2122 is labeled `enhancement`, not `bug`. Link the
  0.8.0 page's boundaries without restating them.
- `#manual`: the 0.8.0 page's paragraph with the versions moved on; the footer links back
  to 0.8.0 and on to Home.
- Model names: neither the 0.8.0 page nor the changelog names a model HERD was tested
  with, so the page names none.

## B. Repoint the existing pages (24 files)

| File | Line | Today | New |
|---|---|---|---|
| Every ordinary page (15 files) and `index.html` | the header nav | `<a href="release-0-8-0.html">Release 0.8.0</a>` | the same for 0.9.0 |
| `release-0-1-0.html` to `release-0-8-0.html` | the header nav | the 0.8.0 link with `class="active"` | the 0.9.0 link with `class="active"` |
| `release-0-1-0.html` to `release-0-8-0.html` | the sidebar list | starts at 0.8.0 | gains `<li><a href="release-0-9-0.html">Release 0.9.0</a></li>` at the top |
| `release-0-8-0.html` | 64, the dek | "0.8.0 adds single sign-on ..." | starts "The eighth tagged release of HERD, kept as the record of what 0.8.0 shipped." and ends with the link to 0.9.0 and "The rest of this manual documents the current release, named in the header of every page." |
| `release-0-8-0.html` | 219, the closing paragraph | "describes the current release ... The 0.7.0 page remains as the record of the release before 0.8.0 ..." | the record wording of the 0.7.0 page's demotion (commit a5f59ca85) |
| `release-0-8-0.html` | 229, the footer | the Home link | a link to Release 0.9.0 |
| `index.html` | 190 to 193, the release card | links and describes 0.8.0 | links and describes 0.9.0 |
| `glossary.html` | 121, "Release / version" | `v0.8.0`, "This manual documents 0.8.0", the 0.8.0 link | 0.9.0 |

Other version text on ordinary pages: `admin-setup.html` line 310 uses `0.8.0.dev0`,
`0.8.0-dev`, `0.8.0rc1`, and `0.8.0-rc.1` as examples of the About page's version
comparison. The examples stay true of the code, so they are left as they are.

## C. Content that is missing

Nothing for this release: the ordinary pages were brought up to 0.9.0 by the PRs named
above.

## D. Corrections to existing text

None.

## E. Verified as already correct, and changes a reader cannot see

E1. The link targets of the new page were checked to exist (the link check in
`process/MANUAL_GUIDE.md`, section 5). The sections it links were read for the facts the
cards repeat: `admin-equipment.html#sharing`, `user-live-editing.html#conflicts` and
`#wiring`, `user-notifications.html#events` and `#settings`, `user-reservations.html#list`
and `#create`, `user-ai.html#have` and `#commit`, the dek of `admin-setup.html`.

E2. Changes in 0.9.0 a manual reader cannot see on a page: the wiring pass lock and the
lag sweep in execution (#2107, #2112), the L1 connect and VLAN teardown repairs (#2081,
#2092, #2026), the Postgres health check, and the seed targets' icons and layout. The
release page mentions them; no other page needs to.

## Could not verify

- Whether the 0.8.0 page's known boundaries all still hold at 0.9.0: not rechecked one by
  one, so the new page links them as the boundaries of 0.8.0 and does not claim they
  still hold.
- The upgrade steps were shortened from the changelog, which the release PR reviewed
  against the code; the steps were spot-checked (the Postgres health check, the migration
  heads cabling 0017 and reservations 0025, the AI defaults, the gateway read timeout),
  not each re-derived from the code. No upgrade was run.

## F. Definition of done

- Every check in `process/MANUAL_GUIDE.md`, section 5, passes, with its real output in the
  PR body.
- `grep -l "release-0-8-0" docs/manual/*.html` lists only the nine release pages: the
  eight older pages' sidebars and the 0.9.0 page's sidebar, footer, and links back.
- The new page, `release-0-8-0.html`, `index.html`, and `glossary.html` are rendered at
  1440, 1100, and 390 pixels wide and looked at; every other page is rendered at the three
  widths to confirm that its header link reads 0.9.0.
- Every UI string on the new page: all, against the files in Part A.
- The PR body lists every page touched, cites the brief part for each change, and states
  which Part E items were verified unchanged.
