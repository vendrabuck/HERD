# The HERD user manual: standing guide

This guide is for anyone about to edit `docs/manual/`: a Claude agent working in this
repository or a person. It applies to every kind of manual change: a release refresh, a
page correction, a figure turned into a real screenshot, and the manual part of a UI
change made elsewhere. It holds the rules that do not change from release to release.
What one release adds goes in a per-release brief written from
[MANUAL_UPDATE_BRIEF_TEMPLATE.md](MANUAL_UPDATE_BRIEF_TEMPLATE.md); a brief never copies
this guide.

The operative detail of the tools lives in the developer guides; this guide gives the
steps and repeats only what a step cannot be followed without:
[DEVELOPMENT.md](../docs/specs/DEVELOPMENT.md) ("Seeding", "CI, nightly, and CodeQL",
"Branch protection and releases", "Style rules") and
[TESTING.md](../docs/specs/TESTING.md) ("Unit-test harnesses and conventions"). Where
this guide and those documents disagree, they win and this guide is corrected. No guard
reads this guide or the brief template: `tests/unit/test_spec_references.py` checks the
documents under `docs/specs/` only, so a path, target, or command named in either can go
stale without a test failing. Check a command before you trust it; a reviewer checks each
path and target. Where a brief and this guide disagree, this guide wins unless the brief
names the rule it sets aside and why.

The rules below come from the work of 2026-12-12 and 2026-12-13: PR #2063 (an audit of
every non-release page against the product, 125 findings on 16 pages, 62 of them false
statements or controls that do not exist, because text and figures had been written from
briefs and never checked against the product), PR #2074 (real screenshots captured from a
seeded stack), and PR #2073 (a UI text change that still left its old wording in the
manual and in an e2e test).

## 1. Who does the work, and in what order

The manual is edited in this repository, on a branch from main, by the agent or person
who also checks it. There is no outside handoff. Until 0.7.0 each release's refresh was
written up for Claude Design. The 0.8.0 brief kept that title, but an agent in this
repository carried it out (PR #2051). The briefs `process/MANUAL_UPDATE_BRIEF_0.3.0.md` to
`process/MANUAL_UPDATE_BRIEF_0.8.0.md` are the record of what was asked then, and this
guide supersedes their working rules and conventions.

If the `herd-design` skill is available to you (it is not part of this repository),
invoke it before you draw or restyle a mock or change the manual's CSS: it holds HERD's
colors, type, and components. Without it, reuse the existing `hd-*` classes of
`docs/manual/assets/app.css` and copy the nearest existing mock. Either way, the skill or
the existing mocks decide how a drawing looks, never what a screen shows; the product
decides that.

The order of work:

1. Read this guide, the brief if there is one, and every page you will touch, end to end.
2. Check each claim you will write, or keep, against the product (section 2).
3. Make or convert the figures (section 3).
4. Run the checks (section 5); `make manual-index` comes after the last page edit.
5. Open one pull request against main. Its body lists every page touched, what each
   change was checked against, what could not be verified (section 2), and the real
   output of the checks. The author does not merge it; the merge policy is in
   DEVELOPMENT.md, "Branch protection and releases".

When several writers work at once, each owns a disjoint set of pages, and each shared
file (`docs/manual/glossary.html`, `docs/manual/assets/app.css`,
`docs/manual/assets/manual.css`) has one owner. Only the person who integrates the
branches regenerates `docs/manual/assets/search-index.js`, once, after the merge of the
branches, as #2063 did. Until then, `tests/unit/test_manual_search_index.py` fails on each
writer's branch for the stale index only; that one failure is expected there.

An agent-authored manual PR gets an adversarial review before merge. The reviewer gets
the pages and the code, treats the brief as unverified, attacks every line the author
added or rewrote first, and renders the changed figures.

## 2. The truth rule

Every sentence, label, button name, tab, column, status, count, default, limit, and quoted
message in the manual is checked against the code or the running product before it is
written. A brief, the changelog, `FEATURES.md`, and an older page are leads, not proof.
When a specification and the code disagree, the code decides what the manual says, and
the disagreement is reported.

How to check each kind:

| The page says | Check it against |
|---|---|
| A label, button, tab, column, menu entry, toast, or inline message | The string in the component under `frontend/src/`, with its file and line |
| Where a control lives and how a reader reaches it | The route and the navigation entry (Administration entries are in `frontend/src/lib/adminNav.ts`), then the page component |
| Who may do it: role, owner, reservation status, setting | The condition that renders the control in the component, and the service's own check; `docs/ROLES.md`; the rule in `docs/specs/<area>.md` |
| A server message or status code | The service source that produces it; quote the code's string |
| A default, a limit, an interval | The service's Settings field, its row in `docs/ENV_VARS.md`, and the spec rule |
| What is stored, sent, logged, or kept, and for how long | The service code of the route the UI actually calls (find the call in the component first; a service can have two routes for one feature), the spec rule, and every setting that changes the answer |
| How a screen looks | A real screenshot of it (section 3), or the component's render order for a mock |

A message assembled from parts in the code (a template literal, a formatted string) is
found by searching for a fixed fragment of it, then reading how the rest is filled in.

The kinds of error the #2063 audit found, each with one example and the rule it became:

- A control in the wrong place, or one that does not exist. The equipment page said to go
  to Inventory and open an "Add device" modal; Add Device is an entry of the
  Administration menu (`frontend/src/lib/adminNav.ts`) and opens an inline form. Rule:
  find the control in the component and the route that reaches it before you name it.
- The wrong person. The live-editing page said the reservation owner or an admin can open
  a fork from the detail modal. The Edit topology button renders only for the owner of an
  ACTIVE reservation with a topology (`canEditFork` in
  `frontend/src/components/reservations/ReservationDetailModal.tsx`), while the service
  still lets an admin read the fork and change its draft (RES-FORK-4), and the page now
  says both. Rule: read the condition that renders the control and the service's own
  check, and write what each allows when they differ.
- A figure that is not the real screen. The reservation detail modal had pins 1 to 7 over a
  legend of 10 items, and the utilization report mock was headed "Utilization" where the
  product says "Utilization Report" (`frontend/src/pages/ReportingPage.tsx`). Rule: a real
  screenshot (section 3); a mock keeps the component's labels and order.
- A wrong default or limit. The reporting page said cancelled and failed bookings are
  excluded by default; without a status filter the user, device, topology type, day,
  group, and purpose sections count only completed reservations, and the fleet section
  counts active ones too (OPS-REPORT-3 in `docs/specs/operations-and-observability.md`). Rule: read the default
  in the code and say what is included, not only what is left out.
- What is stored, sent, or kept. The assistant page said an idle conversation is deleted
  after its expiry window; while `AI_PURPOSE_CLASSIFICATION_ENABLED` and
  `AI_PURPOSE_INCLUDE_TRANSCRIPTS` are both on, it is kept while its reservation is live
  or awaiting classification (AI-CONV-13 in `docs/specs/ai-features.md`). Rule: name every
  setting that changes the answer.
- A quoted message the product never shows. A troubleshooting entry was titled "Can't drop
  the device here"; no such message exists, and the real refusal is the toast built from a template in
  `frontend/src/lib/canvasConnect.ts`, which reads "Cannot connect PHYSICAL and CLOUD
  devices: topology types must match" when the drag starts on a physical device. Rule: copy a quoted message from the code, character for
  character, and search the code for it before you write it.
- A stale statement, true in an earlier release. Rule: when you touch a section, check the
  whole section, not only the sentence you came for.
- A fix that swaps one false sentence for another. In the review of #2063 a rewritten
  status-table cell said a FAILED reservation never held devices, which is false for one
  that failed while provisioning. Rule: a rewritten line gets the same check as the line
  it replaces, and the reviewer reads rewritten lines first.
- The same false sentence elsewhere. #2063 corrected the same sentences in
  `docs/USER_GUIDE.md`, `docs/ADMIN_HANDBOOK.md`, and `docs/TROUBLESHOOTING.md`. Rule:
  search the repository's documents for a sentence you correct.
- A user page that presents an admin-only control as the reader's. Rule: mark it with
  `<span class="badge admin-only">admin only</span>`, as the existing pages do.

When something cannot be verified (a state you cannot reach, a branch of the code you
cannot settle), do not write it and do not guess. Leave an existing sentence as it is,
and list the item in the PR body under "Could not verify" with what would settle it.

When the product itself is wrong (a misleading message, a missing control), the manual
describes the product as it is, the product code stays unchanged in a manual PR, and the
defect is filed as a bug with a priority label (DEVELOPMENT.md, "Issue triage and bug
priority"). #2074 found and filed #2075 that way.

Two wording rules carried over from the release briefs. Hardening is described by what
the product does now, never by what a fixed defect allowed, and no advisory identifier,
severity, or advisory text goes into the manual or its PR. A line you add names a stack by the
reader's own address (`https://<your-host>`), never a loopback or private network address.

## 3. Figures

### A real screenshot by default

A figure is a screenshot of the real screen, captured from a running seeded stack by
`scripts/manual_shots.py`. On 2026-12-14 one figure is real,
`user-reservations/detail-modal`; the others are HTML mocks, turned into real screenshots
one figure at a time. DEVELOPMENT.md, "Seeding" (the `make seed-manual` paragraph) and "Branch protection
and releases" (the "Real screenshots" paragraph) are the reference; the module docstring
of `scripts/manual_shots.py` lists every spec key.

Adding or converting a figure, end to end:

1. A stack. Captures read a running seeded stack (`make seed`); `make seed-manual` then
   writes the manual's sample data to it. Use only a stack the session's lead names for
   the purpose. A worktree has no `.env`, so pass that stack and its superadmin in the
   environment. `make seed-manual` reads the API address from `SEED_BASE_URL` or
   `HERD_BASE_URL` (the stack's address followed by `/api`) and the superadmin from
   `SEED_EMAIL` and `SEED_PASSWORD` or `SUPERADMIN_EMAIL` and `SUPERADMIN_PASSWORD`
   (DEVELOPMENT.md, "Seeding"); without them it seeds `https://localhost/api` as
   `admin@example.com`. `make manual-screenshots` and `make manual-screenshots-check` read
   the stack's address from `E2E_HOST_BASE_URL`, and a figure whose `user` is `superadmin`
   reads `SUPERADMIN_EMAIL` and `SUPERADMIN_PASSWORD`. All three targets run
   under `STACK=` (below). `make seed-manual` changes the stack it runs on and never undoes it:
   user2 holds an ACTIVE reservation on four devices for 7 days, and a driver, a
   hypervisor, a secret, and a template stay behind (DEVELOPMENT.md, "Seeding"). Do not
   run it on a stack whose seeded e2e or load tests will run afterwards. The nightly runs
   it after both for that reason.
   The figures are captured from a dedicated capture stack, never from the live demo: an
   extra stack (DEVELOPMENT.md, "A second stack") brought up with
   `make stack-up STACK=<name> STACK_PORT_BASE=<base>` from a checkout with a fresh
   `.env` (`make init`), then `make seed` and `make seed-manual` with the same `STACK`
   and `STACK_PORT_BASE`. Under `STACK` the three targets read that stack's own URL
   whatever the environment holds, and `SEED_MANUAL_ARGS` and `MANUAL_SHOTS_ARGS` may
   carry only `--only` options; the superadmin is read as above, the environment
   first, then the `.env` of the checkout make runs in.
   From a worktree (no `.env`), never copy the stack's `.env` in: give its bind address
   on the command line and its superadmin in the environment, read from the `.env` of
   the checkout that brought it up. For the capture stack `herd-capture` on base 20000:

   ```
   E=<the checkout that brought the stack up>/.env
   export SUPERADMIN_EMAIL="$(sed -n 's/^SUPERADMIN_EMAIL=//p' "$E")"
   export SUPERADMIN_PASSWORD="$(sed -n 's/^SUPERADMIN_PASSWORD=//p' "$E")"
   make gateway-url STACK=herd-capture STACK_PORT_BASE=20000 HERD_GATEWAY_BIND=192.168.1.27
   make seed-manual STACK=herd-capture STACK_PORT_BASE=20000 HERD_GATEWAY_BIND=192.168.1.27
   make manual-screenshots-check STACK=herd-capture STACK_PORT_BASE=20000 HERD_GATEWAY_BIND=192.168.1.27
   ```

   `make gateway-url` must print `https://192.168.1.27:20443` before anything else runs;
   without `HERD_GATEWAY_BIND` it prints `https://localhost:20443`, an address that stack
   never answers.
   Since the story grew to nine pieces, a capture stack also keeps the story's sample
   gear with its shared trunk, user2's five topologies, the live-edited, finished, and
   future bookings, user5's booking, three Purpose Review rows, the `newcomer` account,
   and saved list settings for user2 and admin2 to admin4 (DEVELOPMENT.md, "Seeding"),
   and the `held-port` piece's transit switches, six hosts, three topologies, and
   three week-long bookings of user8 and user5, one of them refused its wiring. The tenth
   piece, `device-plans`, adds a template, three devices in `No Pool`, and admin1's three
   plans on the Create with AI page. It needs a stack that answers AI requests from the
   scripted mock, as `make stack-up` starts one, and runs last, so on any other stack the
   target stops there with every other piece in place. Its two open plans live 24 hours: run
   `make seed-manual` again before a capture on a later day.
2. The data. If the standard seed lacks the figure's state, add a `Piece` to `STORY` in
   `seedtools/manual.py`, with its own marker, its idempotency, and its tests
   (`tests/unit/seed_fake_stack.py`, `Audited` in `tests/unit/test_seed_failures.py`, and
   tests beside `tests/unit/test_seed_manual.py`). A figure's state is never made by a
   write from the capture: the tool blocks every request that is not GET, HEAD, or
   OPTIONS, save the sign-in, the token refresh, four POSTs that only read (the
   topology editor's device and path loads, the new-reservation form's availability,
   the columns of a table on Create with AI),
   and the device import as a dry run (DEVELOPMENT.md, "Real screenshots", lists them
   exactly). A step that types into a list's search box fails the figure, since the box
   saves the search as a preference; a filtered list comes from the seed.
   One request that writes may be sent, under a separate rule (since the 0.9.0 manual):
   a POST the tool lists in `REFUSED_POSTS` with the status that refuses it, sent only
   for a spec that names it in `expect_refused`, once a figure. Today that is only the
   fork save, `POST /api/reservations/{id}/fork/save`, refused 409, for the
   port-conflict dialog: the `held-port` seed piece draws a line on a booking's draft
   whose only path runs over a trunk another booking holds. A spec that uses
   `expect_refused` must first prove by a read that the refusal's cause is present, so
   a stack where the cause is gone fails the figure before anything is sent: for the
   port-conflict dialog, the "Failover rehearsal" booking's Wiring tab saying its ports
   are in use by other active bookings, which means an ACTIVE fork holds the trunk. The
   tool enforces the order: the spec marks that read `proves_refusal = true` on an
   `expect` step (a spec with `expect_refused` and no such step is refused when read),
   and the guard aborts the request unsent until that step has passed. Whether the read
   really shows the cause, the tool cannot know; the reviewer of the spec checks it.
   What the read cannot catch is the cause going in the seconds between it and the
   request. The answer reaches the page only when it is that refusal; any other answer
   fails the figure, and since the tool cannot unsend a write the stack accepted, the
   stack is then reseeded (`make seed-manual`, which books such a booking again) before
   the next capture. A route joins the list only with, in its comment, where the
   service code shows that the refusal path writes nothing (no row, outbox event, usage
   or quota count, audit entry, or notification), and with a seed piece that makes the
   refusal certain. A request that writes on the path a figure takes never joins it:
   `POST /api/ai/generate` records AI usage and the assistant stores its conversation,
   so the AI proposal, the Commit AI proposal dialog, and the assistant figures stay
   drawn. (A Create with AI plan is stored by the service, so its figures are real: the
   seed drafts the plan and the capture only opens it.) Tests in `tests/unit/test_manual_shots.py` pin both directions: the save is
   blocked for every other spec, every near miss of its path, and before the proving
   read, and the expected refusal reaches the page.
3. The spec. Write `scripts/manual_shot_specs/<page>/<figure>.toml`, modeled on
   `scripts/manual_shot_specs/user-reservations/detail-modal.toml`: the account (a
   seeded one, one the story creates such as `newcomer`, or `none` for a figure taken
   signed out, such as the sign-in page), the route, steps that save
   nothing (`click`, with `modifiers` for a multi-select; `hover`, `expect`, `goto`,
   `press`, `fill`, `select`, `drag`, and `upload`, whose file sits beside the spec and
   is never a `.toml` file, since the tool takes every `.toml` file there for a spec;
   the module docstring has each step's keys), the clip, the pins with their legend
   numbers, the alt text.
   A pin entry takes only `n`, `selector`, `mark`, `side`, and `pad`; leave `mark` out
   and the tool chooses it by the rule in "How figures are marked" below.
   Prefer selectors by role and accessible name; each must match exactly one element on a
   stack where `make seed-manual` has run many times, which leaves ended rows with the
   same purpose (the detail-modal spec opens only the `ACTIVE` row for that reason); the
   nightly check then holds them to the product. A figure of a list that rows of other
   accounts or suites can join is taken with the page's own filter on a value only the
   story's rows have (`select`, which saves nothing where the filter is not a saved
   setting, as in `scripts/manual_shot_specs/admin-purpose-review/queue.toml`), or with a
   clip around one row. When such a figure outgrows its viewport, find out which rows came
   and from where; a taller viewport only hides them. A spec's `css` is for chrome only, never to change what the product shows.
4. The markup. Inside the figure's `<div class="shot-frame">`, replace the mock's
   `<div class="shot-stage">` with the two markers
   `<!-- shot:<page>/<figure>:start -->` and `<!-- shot:<page>/<figure>:end -->`.
5. Capture and check: `make seed-manual`, then
   `make manual-screenshots MANUAL_SHOTS_ARGS="--only <page>/<figure>"`, then
   `make manual-screenshots-check`.
6. The words. The caption and the legend stay hand-written: rewrite them against the
   image, then look at the rendered page (section 5) and confirm every pin sits on the
   element its legend item describes.
7. Run `make manual-index` and commit the spec, the page, the image under
   `docs/manual/assets/shots/`, the index, and any seed piece with its tests.

What `make manual-screenshots-check` proves: each figure's state is reachable as its
account, every pinned element exists and is visible, and every pin's mark fits inside
the clip. What it does not prove: it
compares neither the image nor the pins' positions with what is committed, so a screen
that changed under unchanged selectors passes with a stale image. Recapture a figure when
its screen is meant to change.

A screen that sends a blocked request by itself only where a deployment option is on
(the new-reservation form opened from the editor asks for a purpose suggestion,
`POST /api/ai/classify-purpose/preview`, where purpose classification is on) would fail
the nightly's check, whose stack has that option on, while the capture stack has it off.
Name such a request in the spec, `tolerate_blocked = ["POST /api/ai/classify-purpose/preview"]`
(one `"<METHOD> <path>"` string per request, the path under the stack's address with no
query): the guard still aborts it, check mode passes the figure and names the request
in its `ok` line, and a capture still fails, so the image is always taken where the
request is not sent. The match is exact on the method, the stack's origin, the path, and
an empty query; a read, a path on the guard's allowlists, or a malformed entry is
refused when the spec is read. Use it only for a request the screen sends on its own,
never for one a step causes, and say in the spec's comment and the caption which
deployment the image shows.

Recapture on purpose, never on a schedule, and use `MANUAL_SHOTS_ARGS="--only ..."` so a
PR commits only the images it meant to change; why captures hours apart differ is in
DEVELOPMENT.md, "Real screenshots".

### When a mock is still allowed

A mock remains for a figure not yet converted, and for a state a seeded stack cannot be
brought to by a `make seed-manual` piece. A mock is `<figure class="shot">` drawn with the
`hd-*` classes of `docs/manual/assets/app.css`; reuse the existing classes. Its labels,
tabs, rows, and buttons are the component's, in the component's order, for the role and
status the caption names.

A mock that is added from now on, and a mock that a PR looks at while it converts figures
on the same page and deliberately keeps, ends its caption with the sentence "Drawn, not
captured: <reason>.", naming in the reader's terms why the screen could not be captured.
No test checks this sentence; the reviewer does. Mocks on a page where no PR has
converted a figure yet lack it; the PR that converts a figure on such a page adds the
sentence to the mocks it keeps.

### Pins and legends

The rule is DEVELOPMENT.md, "Branch protection and releases" (the "Manual figures and
legends" paragraph), and `tests/unit/test_manual_figure_legends.py` enforces it on every
page except the release pages: the pin numbers in a figure equal the positions of the
legend items that are pictured, the `<ol class="legend">` directly follows its figure,
and no legend item holds a nested list. A legend item the figure cannot show keeps its
number and is marked:

```html
<li data-not-pictured="admin only, on a finished reservation"><span class="badge not-pictured">not pictured</span> <b>Classify now</b> ...</li>
```

Prefer adding the pin when the thing is on that screen for the figure's role and status.
The guard counts pins as numbers, not places: it cannot tell that a pin sits on the wrong
element, so look (section 5).

### How figures are marked

This section states what main draws since PR #2079. A change to how pins are
drawn rewrites this section and rechecks section 3's figure steps and its "What
`make manual-screenshots-check` proves" paragraph, which describe the same tool.

`docs/manual/assets/annotate.js` draws a numbered pin beside every element inside a
`.shot-stage` that carries `data-anno="N"`. Every pin and mark is one colour, the
manual's `--anno` red (`#dc2626`); `data-anno-color` is not read, and no page carries it.
On a mock the attributes sit on the drawn elements, and the mock keeps the marks its
author wrote: a ring by default, a plain pin with `data-anno-noring`, an ellipse with
`data-anno-shape="ellipse"`, an arrow with `data-anno-arrow`, the pin's side or corner in
`data-anno-pin`, and `data-anno-pad`.

On a real screenshot `scripts/manual_shots.py` writes one transparent
`<span class="shot-pin">` per pin over the image, at the pinned element's recorded box,
with `data-anno-pin` and either `data-anno-shape="bracket"` or `data-anno-noring` (and
`data-anno-pad` when the spec sets `pad`). A spec's `[[pins]]` entry takes exactly
`n`, `selector`, `mark`, `side`, and `pad`. The mark is the spec's `mark` (`bracket` or
`pin`), or, when it is left out, the measured size decides:

- An element at least 240 CSS px wide and 36 tall is a block and gets a bracket: a thin
  line `pad` px out from one edge (`side`: `t`, `b`, `l`, or `r`, default `r`), as long
  as that edge, with the pin on its middle. A block whose `side` is a corner fails the
  figure, unless the rule below gives it a plain pin first.
- A bracket is never shorter than its own pin: when the edge it would run along (the
  height for `l` or `r`, or for a corner side, the width for `t` or `b`) is under 64 CSS
  px, the block gets a plain pin instead, on the spec's `side` (default `tr`), and a spec
  that sets `mark = "bracket"` there fails the figure.
- A bracket's `pad` is 14 by default and never less, so its pin and white ring stay
  1 px clear of the element; a smaller `pad` with `mark = "bracket"` is refused when the
  spec is read, and a block that would get a bracket with it fails the figure.
- Anything smaller gets a plain pin with no ring, its centre `pad` (default 7) plus
  17 px out from the element on its `side` (default `tr`; both ways for a corner).

The whole mark, pin and white ring included, must fit inside the clip, or the figure
fails naming the edge it crosses. A spec that still uses an old key, `color`, `arrow`,
`noring`, or `ellipse`, is refused when it is read: `unknown key "<key>"; known keys:
mark, n, pad, selector, side`.

Pins and legend items are linked both ways, on every figure, by annotate.js alone. A
pin whose legend item is pictured is a link named "Pin N: <lead>, go to its legend
item", the lead being the item's first bold text (its text up to the first colon or full
stop when it has none) without trailing punctuation; the item gets a button over its
number, "Show pin N, <lead>, in the figure". A pin with no item, or on a not-pictured
item, is drawn but not linked or focusable. Hovering or focusing a pin, hovering its
item, or focusing inside the item from the keyboard highlights the pair and dims the
rest; a mouse press inside an item does not hold the highlight. The keyboard model: a
figure's pins are one tab stop, a group (role `toolbar`) named "Pins: <the caption's
bold lead>", or "Figure pins" when the caption has no bold text, so give every caption a
bold lead that differs from the others on its page; the pins come in pin order whatever
the order of the annotated elements, and Right or Down moves to the next pin
and Left or Up to the previous one, wrapping at the ends, Home and End go to the first
and last, and Enter follows the pin to its item. A legend's buttons are one tab stop the
same way, and Tab from an item a pin led to reaches that item's button. A key press drops
a mouse hover's highlight, so focus wins.

The legend's numbers come from a CSS counter on `<ol class="legend">` in
`docs/manual/assets/manual.css`. DEVELOPMENT.md, "Branch protection and releases" (the
"Manual figures and legends" and "Real screenshots" paragraphs) is the reference.

## 4. Pages, release pages, and search

- Release pages follow the rule in DEVELOPMENT.md, "Branch protection and releases" (the
  paragraph that starts "Each release also gets a manual page"), enforced by
  `tests/unit/test_manual_release_pages.py`. An old release page is a record: it is not
  audited, the legend guard skips it, and a release edits it only in the three ways that
  paragraph names. A release that adds a page also extends both hard-coded release lists in
  `frontend/src/test/manual/manualSearch.test.ts` (the "has eight release pages" test and
  the `ranks release-0-%i-0.html first for its version` table on 2026-12-14), whose file
  pattern covers only `0.N.0` releases, in the same PR.
- Search: the same paragraph sets the markup rules (every section boundary has an `id`,
  every page loads `assets/manual.js` once). After the last page edit run
  `make manual-index` and commit `docs/manual/assets/search-index.js` with the pages;
  `tests/unit/test_manual_search_index.py` fails until you do.
- A long shell command goes in a `<div class="cmd"><code>...</code></div>` block, which
  scrolls sideways; an inline `<code>` does not wrap.
- Voice: second person, plain, task-first, the same as the existing pages. A page says
  nothing about Claude, AI authorship, or an audit.
- Links to the repository use `https://github.com/vendrabuck/HERD/...`; links between
  pages stay relative.
- A manual PR adds a changelog fragment of `- Manual:` lines (DEVELOPMENT.md, "Branch
  protection and releases", the "Changelog fragments" paragraph), as #2063 and #2074 did.

## 5. Checks before the pull request

Run each from the checkout's root (in a worktree, `env -u VIRTUAL_ENV uv sync --all-extras
--frozen` first):

1. The guards:
   `env -u VIRTUAL_ENV uv run --frozen pytest tests/unit/test_manual_figure_legends.py tests/unit/test_manual_release_pages.py tests/unit/test_manual_search_index.py -q`,
   and `(cd frontend && npx vitest run src/test/manual)` (run
   `make frontend-install` first if `frontend/node_modules` is missing or stale). A change
   to the capture tool or the seed also runs `tests/unit/test_manual_shots.py`,
   `tests/unit/test_seed_manual.py`, the whole `tests/unit` suite with
   `--ignore=tests/nos_lab`, and `ruff check .` and `ruff format --check .` for the whole
   repository. A change to `docs/manual/assets/annotate.js`,
   `docs/manual/assets/manual.js`, `docs/manual/assets/manual.css`, or
   `scripts/manual_shots.py` also runs
   `env -u VIRTUAL_ENV uv run --frozen pytest tests/e2e/test_manual_shots_engine_playwright.py tests/e2e/test_manual_search_playwright.py -q`,
   which needs no stack and which per-PR CI does not run.
2. The links. No guard checks every `href`: the search index guard checks only its own
   anchors and the sidebar targets. This prints each relative link whose file or `id` is
   missing:

   ```sh
   python3 -I - <<'EOF'
   import pathlib, re
   root = pathlib.Path("docs/manual")
   ids = {f.name: set(re.findall(r'\sid="([^"]+)"', f.read_text())) for f in root.glob("*.html")}
   assert ids, "no pages under docs/manual: run this from the repository root"
   bad = 0
   for f in sorted(root.glob("*.html")):
       for href in re.findall(r'\shref="([^"]+)"', f.read_text()):
           if re.match(r"[a-z]+:", href):
               continue
           path, _, anchor = href.partition("#")
           target = (f.parent / path.split("?")[0]) if path else f
           if not target.exists():
               bad += 1; print(f"{f.name}: {href}: no such file")
           elif anchor and target.suffix == ".html" and anchor not in ids.get(target.name, set()):
               bad += 1; print(f"{f.name}: {href}: no id {anchor!r}")
   print(f"{bad} broken")
   EOF
   ```

3. Look at the pages. Render every changed page from disk (`file://` URLs, no stack) in
   headless Chromium at 1440, 1100, and 390 pixels wide and read the images: every pin on
   its element, nothing clipped, no figure or table wider than its frame (the #2063 audit
   left figures overflowing at 1100). Playwright is in the repository's Python
   environment:

   ```sh
   env -u VIRTUAL_ENV uv run --frozen python - <out-dir> <page.html> ... <<'EOF'
   import pathlib, sys
   from playwright.sync_api import sync_playwright
   out = pathlib.Path(sys.argv[1])
   with sync_playwright() as p:
       browser = p.chromium.launch()
       for name in sys.argv[2:]:
           for width in (1440, 1100, 390):
               page = browser.new_page(viewport={"width": width, "height": 900})
               page.goto(pathlib.Path("docs/manual", name).resolve().as_uri())
               page.screenshot(path=out / f"{name}-{width}.png", full_page=True)
               page.close()
       browser.close()
   EOF
   ```

   Write the images outside the repository.
4. The style scan of the lines you added (section 7).
5. For a changed figure, `make manual-screenshots-check` against the stack you captured
   from.
6. `make change-scope BASE=origin/main` (section 6).

What runs without you: per pull request, the `backend-guards` job runs `tests/unit` (the three
manual guards and `tests/unit/test_manual_shots.py` among them) and the frontend job runs
the vitest suite with `frontend/src/test/manual/manualSearch.test.ts` and
`frontend/src/test/manual/manualAnnotate.test.ts`, which runs annotate.js on every
manual page except the release pages and fails when a figure's pins are out of pin
order or are not one tab stop, or when a pin group's name does not come from its
caption's bold lead or repeats another on the page. Not per pull
request: the e2e suite, which holds `tests/e2e/test_manual_search_playwright.py` and
`tests/e2e/test_manual_shots_engine_playwright.py`, runs in the nightly and the gates. The
nightly (`.github/workflows/nightly.yml`) also runs `make seed-manual` then
`make manual-screenshots-check` and fails the run when the check fails (where and why:
DEVELOPMENT.md, "Real screenshots"). A red check names the figure and the selector, or
the seed step; fix the product or the spec, then recapture.

## 6. What a change elsewhere owes the manual

A pull request that changes a user-visible string, label, accessible name, route, or role
condition under `frontend/src/`, or a message a service returns, owes the manual the same
change. #2073 changed the LDAP Sync page's banner; its first push left the old sentence in
`docs/manual/admin-ldap-sync.html` and in `tests/e2e/test_ldap_sync_admin_playwright.py`,
which per-PR CI does not run, and a follow-up commit on the same PR fixed both and
regenerated the index. So:

1. Search the whole repository for the old text: `git grep -n -F '<fragment>'`, where the
   fragment is a few words that sit on one line in the source. JSX and the manual's HTML
   wrap long text across lines, so a whole-sentence search can miss them. For a message
   assembled from parts, search a fixed fragment of it.
2. Update each hit except `docs/manual/assets/search-index.js`, which `make manual-index`
   regenerates: the manual sentence (checked as in section 2), the e2e assertion, a spec
   selector, the same sentence in `docs/USER_GUIDE.md` or another reader document.
3. Run `make manual-index` if a page changed, and commit the index.
4. If the screen is in a real screenshot, recapture it, or say in the PR that a recapture
   is owed: the check does not compare images.

## 7. CI scope and style

A pull request that touches `docs/manual/` runs the full CI, never the docs-only mode:
the manual's pages are copied into the ai-orchestrator image, mounted by the dev
override, and read by frontend, ai-orchestrator, and e2e tests (DEVELOPMENT.md, "CI,
nightly, and CodeQL"). A pull request that touches only allowlisted documents, such as a
brief in `process/`, runs docs-only. `make change-scope BASE=origin/main` answers which.

Style: the rules in DEVELOPMENT.md, "Style rules", hold for every page. In the manual
that means no em-dash or en-dash, no arrow, no box-drawing character, no bullet glyph, and
no emoji, written either as a character or as an HTML entity (`&mdash;`, `&ndash;`,
`&rarr;`) in any line you add or rewrite. The one exception is a release page's card and
"Also" links, which keep the trailing `&rarr;` of the previous release page so the release
pages match; the scan below flags those, and they are the only hits to keep. Older
untouched lines still hold some entities; leave a line you do not change alone. A password
input in a mock has the placeholder `password`. Scan every line you added, in any file (a
new file is in the diff only after `git add -N <file>`):

```sh
git diff --merge-base origin/main | grep '^+' | LC_ALL=C.UTF-8 grep -nP '[\x{2013}\x{2014}\x{2022}\x{2190}-\x{21FF}\x{2500}-\x{257F}\x{2600}-\x{27BF}\x{1F300}-\x{1FAFF}]|&(mdash|ndash|rarr|larr|harr);'
```

It prints nothing when the lines are clean (a change to this guide shows the lines that
quote the entities above, which are expected). Stage files by name, and put no
`Co-Authored-By` line or other attribution in a commit or PR.
