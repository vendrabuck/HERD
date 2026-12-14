# Manual update brief template

Copy this file to `process/MANUAL_UPDATE_BRIEF_<X.Y.Z>.md` and fill it for one release.
The standing rules for every manual change (who does the work, the truth rule, real
screenshots, the guards and checks, CI scope, style) live in
[MANUAL_GUIDE.md](MANUAL_GUIDE.md). Do not copy them into the brief, and do not carry
forward the "Working rules" or "Conventions you must keep" sections of an older brief:
they predate the guide. A brief carries only what this release changes. Where a brief
must set a standing rule aside, it names the rule and says why.

Every fact a brief states (a label, a line number, a default, a quoted message) names
the file it was read from, so the person doing the work can recheck it there. The brief
is a lead, not proof: the work follows the product where they differ and says so in the
PR. Delete this introduction and every bracketed instruction when you fill the template.

---

# Bring the HERD manual up to v[X.Y.Z]

Repo: vendrabuck/HERD, main at `[commit]` ([what that commit is: the release commit, or
the commit this brief was drafted against and how it was brought up to the release]). The
manual is the HTML under `docs/manual/` ([N] pages plus `assets/`: [N] ordinary pages and
[N] release pages), published at <https://vendrabuck.github.io/HERD/manual/>. It was last
refreshed to [previous version] by [commits or PR]. [What reached the manual since then
through the code PRs that changed a screen, so this brief lists only what is still
missing or wrong: `git log <last refresh>..<commit> -- docs/manual/`.] v[X.Y.Z] is tagged
at `[commit]`, release date [YYYY-MM-DD], GitHub Release
<https://github.com/vendrabuck/HERD/releases/tag/v[X.Y.Z]>.

Scope: `docs/manual/**`, its changelog fragment, and [anything else this release needs,
for example the release list in `frontend/src/test/manual/manualSearch.test.ts`, or a
`make seed-manual` piece for a new figure]. One branch, `docs/manual-[x-y-z]`, one PR.

[One paragraph: what the release changed that a manual reader sees, and the parts of this
brief that cover it: Part A (new page), Part B (repoint), Part C (fills), Part D
(corrections), Part E (verified, and changes a reader cannot see).]

Sources for this release, in priority order: the code under `frontend/src/` and the
services, the running seeded stack named here for captures ([the stack, or "none: no
figure changes"]), `CHANGELOG.md` section `## [X.Y.Z] - [date]`, [other documents].

## Filled at release

[Which facts were read from the release gate's log on the tagged commit (the quality
figures), and which pull requests merged after the first draft are folded in. State that
nothing is left for the reader to fill, or list what is.]

## A. New page: `release-[x-y-z].html`

[Copy the structure of the previous release page: name it and its line ranges. Give the
title, the h1, the sidebar lists, the relmeta values (version, release date, tagged
commit), the dek, the `#what`, `#highlights`, `#upgrade`, `#quality`, `#boundaries`, and
`#manual` content, each fact with its source. The quality bar's numbers come from the gate
log, never from the previous page.]

## B. Repoint the existing pages ([N] files)

[The three edits the rule in `docs/specs/DEVELOPMENT.md` allows, "Branch protection and
releases": the header link on every page, the sidebar entry on every release page, and
the demotion of the previous release page. A table of file, line, today's text, and the
new text. Then any other version text on ordinary pages that is stale on release day,
with file and line. Add the new release to the hard-coded list in
`frontend/src/test/manual/manualSearch.test.ts`.]

## C. Content that is missing

[Numbered fills, C1, C2, and so on. Each one: the page and anchor, the place (after which
element, with its line), the facts to write, and the source file and line or the
specification rule for each fact. Say for each figure it touches whether it is captured
(name the spec and any new seed piece) or stays a mock, and why.]

## D. Corrections to existing text

[Numbered corrections, D1, D2, and so on. Each one: the page and line, the words as they
stand, what the code says (file and line), and the replacement.]

## E. Verified as already correct, and changes a reader cannot see

[E1: pages and lines checked against the source named and found correct, so they are not
redone. E2 onward: changes in this release that a manual reader cannot see, so the review
does not look for them on a page.]

## Could not verify

[What the person drafting this brief could not settle, and what would settle it. Write
"Nothing" only if that is true.]

## F. Definition of done

- Every check in `process/MANUAL_GUIDE.md`, section 5, passes, with its real output in the
  PR body.
- [Release-specific searches, for example: `grep -l "release-[previous]" docs/manual/*.html`
  lists only the release pages; `grep -n "[previous version]" docs/manual/*.html` outside
  the release pages finds only the deliberate hits, listed here with their lines.]
- [The pages and figures to render and look at for this release, at 1440 and 390 pixels
  wide.]
- Every UI string in Parts C and D was checked once against the source line cited; every
  mismatch is in the PR body.
- The PR body lists every page touched, cites the brief part for each change, and states
  which Part E items were verified unchanged.
