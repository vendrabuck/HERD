# The HERD user manual: standing guide

This guide is for anyone about to edit `docs/manual/`: a Claude agent working in this
repository or a person. It applies to every kind of manual change: a release refresh, a
page correction, a figure turned into a real screenshot, and the manual part of a UI
change made elsewhere. It holds the rules that do not change from release to release.
What one release adds goes in a per-release brief written from
[MANUAL_UPDATE_BRIEF_TEMPLATE.md](MANUAL_UPDATE_BRIEF_TEMPLATE.md); a brief never copies
this guide.

The operative detail of the tools lives in the developer guides, and this guide links
there instead of repeating it: [DEVELOPMENT.md](../docs/specs/DEVELOPMENT.md) ("Seeding",
"CI, nightly, and CodeQL", "Branch protection and releases", "Style rules") and
[TESTING.md](../docs/specs/TESTING.md) ("Unit-test harnesses and conventions"). Where
this guide and those documents disagree, they win and this guide is corrected. Where a
brief and this guide disagree, this guide wins unless the brief names the rule it sets
aside and why.

The rules below come from the work of 2026-12-12 and 2026-12-13: PR #2063 (an audit of
every non-release page against the product, 125 findings on 16 pages, 62 of them false
statements or controls that do not exist, because text and figures had been written from
briefs and never checked against the product), PR #2074 (real screenshots captured from a
seeded stack), and PR #2073 (a UI text change that still left its old wording in the
manual and in an e2e test).

## 1. Who does the work, and in what order

The manual is edited in this repository, on a branch from main, by the agent or person
who also checks it. There is no outside handoff. Until 0.8.0 each release's refresh was
written up for Claude Design, then a separate product; the briefs
`process/MANUAL_UPDATE_BRIEF_0.3.0.md` to `process/MANUAL_UPDATE_BRIEF_0.8.0.md` are the
record of what was asked then, and their working rules and conventions are superseded by
this guide.

A Claude agent invokes the `herd-design` skill before it draws or restyles a mock or
changes the manual's CSS: the skill holds HERD's colors, type, and components. The skill
decides how a drawing looks, never what a screen shows; the product decides that.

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
branches, as #2063 did.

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
| What is stored, sent, logged, or kept, and for how long | The service code and the spec rule, including every setting that changes the answer |
| How a screen looks | A real screenshot of it (section 3), or the component's render order for a mock |

A message assembled from parts in the code (a template literal, a formatted string) is
found by searching for a fixed fragment of it, then reading how the rest is filled in.

The kinds of error the #2063 audit found, each with one example and the rule it became:

- A control in the wrong place, or one that does not exist. The equipment page said to go
  to Inventory and open an "Add device" modal; Add Device is an entry of the
  Administration menu (`frontend/src/lib/adminNav.ts`) and opens an inline form. Rule:
  find the control in the component and the route that reaches it before you name it.
- The wrong person. The live-editing page said the reservation owner or an admin can open
  a fork; `canEditFork` in
  `frontend/src/components/reservations/ReservationDetailModal.tsx` is true for the owner
  only. Rule: read the condition that renders the control and the service's check; an
  admin seeing everything is never the default assumption.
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
  the device here"; no such message exists, and the real refusal is the toast built in
  `frontend/src/lib/canvasConnect.ts`, "Cannot connect PHYSICAL and CLOUD devices:
  topology types must match". Rule: copy a quoted message from the code, character for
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
severity, or advisory text goes into the manual or its PR. A page names a stack by the
reader's own address (`https://<your-host>`), never a loopback or private network address.

## 3. Figures

### A real screenshot by default

A figure is a screenshot of the real screen, captured from a running seeded stack by
`scripts/manual_shots.py`. On 2026-12-14 one figure is real,
`user-reservations/detail-modal`; the others are HTML mocks and are converted page by
page. DEVELOPMENT.md, "Seeding" (the `make seed-manual` paragraph) and "Branch protection
and releases" (the "Real screenshots" paragraph) are the reference; the module docstring
of `scripts/manual_shots.py` lists every spec key.

Adding or converting a figure, end to end:

1. A stack. Captures read a running seeded stack (`make seed`); `make seed-manual` then
   writes the manual's sample data to it. Use only a stack the session's lead names for
   the purpose. In a worktree, pass the stack's address as DEVELOPMENT.md says
   (`E2E_HOST_BASE_URL`).
2. The data. If the standard seed lacks the figure's state, add a `Piece` to `STORY` in
   `seedtools/manual.py`, with its own marker, its idempotency, and its tests
   (`tests/unit/seed_fake_stack.py`, `Audited` in `tests/unit/test_seed_failures.py`, and
   tests beside `tests/unit/test_seed_manual.py`). A figure's state is never made by a
   write from the capture: the tool blocks every write request but the sign-in and the
   token refresh.
3. The spec. Write `scripts/manual_shot_specs/<page>/<figure>.toml`, modeled on
   `scripts/manual_shot_specs/user-reservations/detail-modal.toml`: the account, the
   route, read-only steps, the clip, the pins with their legend numbers, the alt text.
   Prefer selectors by role and accessible name; the nightly check then holds them to the
   product. A spec's `css` is for chrome only, never to change what the product shows.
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
account, and every pinned element exists and is visible. What it does not prove: it
compares neither the image nor the pins' positions with what is committed, so a screen
that changed under unchanged selectors passes with a stale image. Recapture a figure when
its screen is meant to change.

Byte stability: two captures close together on the same data give byte-identical images
and blocks; captures hours apart may not, because the Activity table's reserved hours keep
counting and dates and instance ids change whenever `make seed-manual` books a new sample.
So recapture on purpose, never on a schedule, and use `MANUAL_SHOTS_ARGS="--only ..."` so
a PR commits only the images it meant to change.

### When a mock is still allowed

A mock remains for a figure not yet converted, and for a state a seeded stack cannot be
brought to by a `make seed-manual` piece. A mock is `<figure class="shot">` drawn with the
`hd-*` classes of `docs/manual/assets/app.css`; reuse the existing classes. Its labels,
tabs, rows, and buttons are the component's, in the component's order, for the role and
status the caption names.

A mock added from now on, and every mock left on a page when that page is converted, ends
its caption with the sentence "Drawn, not captured: <reason>." naming why the screen could
not be captured. The mocks on pages not yet converted do not carry that sentence yet.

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

This section states only what main draws on 2026-12-14; a change to how pins are drawn
rewrites this section and nothing else in the guide.

`docs/manual/assets/annotate.js` draws a ring around every element inside a `.shot-stage`
that carries `data-anno="N"`, and a numbered pin beside it. The attributes
`data-anno-pin` (the side or corner), `data-anno-color` (`red` or `blue`),
`data-anno-shape` (`rect` or `ellipse`), `data-anno-arrow`, `data-anno-noring`, and
`data-anno-pad` choose where and how. On a mock
the attributes sit on the drawn elements. On a real screenshot `scripts/manual_shots.py`
writes one transparent `<span class="shot-pin">` per pin over the image, at the pinned
element's recorded box, carrying the same attributes from the spec's `[[pins]]` entries
(`side`, `color`, `arrow`, `noring`, `ellipse`, `pad`). The legend's numbers come from a
CSS counter on `<ol class="legend">` in `docs/manual/assets/manual.css`.

## 4. Pages, release pages, and search

- Release pages follow the rule in DEVELOPMENT.md, "Branch protection and releases" (the
  paragraph that starts "Each release also gets a manual page"), enforced by
  `tests/unit/test_manual_release_pages.py`. An old release page is a record: it is not
  audited, the legend guard skips it, and a release edits it only in the three ways that
  paragraph names. A release that adds a page also extends the hard-coded release list in
  `frontend/src/test/manual/manualSearch.test.ts` ("has eight release pages" on
  2026-12-14) in the same PR.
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
   and `cd frontend && npx vitest run src/test/manual/manualSearch.test.ts` (run
   `make frontend-install` first if `frontend/node_modules` is missing or stale). A change
   to the capture tool or the seed also runs `tests/unit/test_manual_shots.py`,
   `tests/unit/test_seed_manual.py`, the whole `tests/unit` suite with
   `--ignore=tests/nos_lab`, and `ruff check .` and `ruff format --check .` for the whole
   repository.
2. The links. No guard checks every `href`: the search index guard checks only its own
   anchors and the sidebar targets. This prints each relative link whose file or `id` is
   missing:

   ```sh
   python3 -I - <<'EOF'
   import pathlib, re
   root = pathlib.Path("docs/manual")
   ids = {f.name: set(re.findall(r'\sid="([^"]+)"', f.read_text())) for f in root.glob("*.html")}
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
   headless Chromium at 1440 and 390 pixels wide and read the images: every pin on its
   element, nothing clipped, no figure or table wider than its frame. The #2063 audit
   also found figures overflowing at 1100 pixels; check that width for a changed figure.
   Playwright is in the repository's Python environment:

   ```sh
   env -u VIRTUAL_ENV uv run --frozen python - <out-dir> <page.html> ... <<'EOF'
   import pathlib, sys
   from playwright.sync_api import sync_playwright
   out = pathlib.Path(sys.argv[1])
   with sync_playwright() as p:
       browser = p.chromium.launch()
       for name in sys.argv[2:]:
           for width in (1440, 390):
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

What runs without you: per pull request, the backend job runs `tests/unit` (the three
manual guards and `tests/unit/test_manual_shots.py` among them) and the frontend job runs
the vitest suite with `frontend/src/test/manual/manualSearch.test.ts`. Not per pull
request: the e2e suite, which holds `tests/e2e/test_manual_search_playwright.py` and
`tests/e2e/test_manual_shots_engine_playwright.py`, runs in the nightly and the gates. The
nightly (`.github/workflows/nightly.yml`) also runs `make seed-manual` then
`make manual-screenshots-check` after its load test and before Config Save and Restart,
in a step that continues on error, and its later step "Fail on the manual screenshots
check" fails the run. A red check names the figure and the selector, or the seed step;
fix the product or the spec, then recapture.

## 6. What a change elsewhere owes the manual

A pull request that changes a user-visible string, label, accessible name, route, or role
condition under `frontend/src/`, or a message a service returns, owes the manual the same
change. #2073 changed the LDAP Sync page's banner; its first push left the old sentence in
`docs/manual/admin-ldap-sync.html` and in `tests/e2e/test_ldap_sync_admin_playwright.py`,
which per-PR CI does not run, and a follow-up commit on the same PR fixed both and
regenerated the index. So:

1. Search for the old text everywhere it can be quoted:
   `git grep -n -F '<old text>' -- docs/manual tests/e2e scripts/manual_shot_specs docs`.
   For a message assembled from parts, search a fixed fragment.
2. Update each hit: the manual sentence (checked as in section 2), the e2e assertion, a
   spec selector, the same sentence in `docs/USER_GUIDE.md` or another reader document.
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
`&rarr;`) in any line you add or rewrite. Older untouched lines still hold some entities;
leave a line you do not change alone. A password input in a mock has the placeholder
`password`. Scan the lines you added:

```sh
git diff origin/main -- docs/manual process | grep '^+' | LC_ALL=C.UTF-8 grep -nP '[\x{2013}\x{2014}\x{2022}\x{2190}-\x{21FF}\x{2500}-\x{257F}\x{2600}-\x{27BF}\x{1F300}-\x{1FAFF}]|&(mdash|ndash|rarr|larr|harr);'
```

It prints nothing when the lines are clean. Stage files by name, and put no
`Co-Authored-By` line or other attribution in a commit or PR.
