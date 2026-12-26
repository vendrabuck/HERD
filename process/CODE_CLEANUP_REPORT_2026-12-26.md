# Code cleanup report, 2026-12-26

A review of HERD for dead and repeated code, and the cleanup that followed. It is written
for the Claude session that reviews this branch: it says what was done in order, why each
change is believed safe, what was run, what was not, and where the author got it wrong on
the way. Treat every claim here as something to check. Section 7 has the commands.

- Branch: `claude/brave-rubin-mmvnde`, from `main` at `0343865`.
- Author: one Claude Opus 5.6 session in a cloud container. **No sub-agent was used**, so
  there was no sub-agent work to review. Nobody but the author has reviewed this.
- Size without this report: 73 files, about 1,120 lines out and 290 in.
- Intended behaviour change: one warning line printed by `make seed` (2.6). Nothing else.

## 1. What was done, in order

1. Read `CONTRIBUTING.md`, `docs/specs/CONVENTIONS.md`, and the changelog and spec rules.
2. Scanned the tree: vulture (Python dead code), a count of every top-level Python name
   across the repo, an AST-hash search for identical functions, ruff's unused-argument and
   commented-code rules, knip (frontend dead exports), and jscpd (copied blocks in both).
   jscpd found 1.55% of Python lines (62 clones) and 0.93% of TypeScript lines (41 clones)
   repeated. The repo was already tidy; there was no orphan module.
3. Checked each candidate by hand: product callers, test callers, mentions in specs, and
   comments saying the duplication is deliberate. Most candidates were left (section 5).
4. Made the backend edits, then the test, comment, and spec edits they needed, then the
   frontend edits. The edits were scripted with exact-match replacements that stop when
   the text is not found exactly once.
5. Ran the checks in section 4, fixed what they found (section 3), and ran again.

## 2. What changed

### 2.1 Dead Python code removed

| Removed | Where | Evidence |
| --- | --- | --- |
| `compute_backfill_assignments`, `compute_backfill_intended`, `_row_get` | execution `l1_assignment_service.py` | Only tests called them. Migrations 0014 and 0016 hold their own copies. |
| `compute_backfill_l2_memberships`, `_row_get`, `_strictly_after` | execution `l2_membership_service.py` | The same, with migration 0019. |
| `action_already_succeeded` | execution `execution_service.py` | Its own docstring said no product code calls it. Its two tests went with it. |
| `ProtectedPorts.covers` | execution `protected_ports.py` | Only a test called it. |
| `Keyring.active_dek` | secrets `keyring.py` | Only tests used it. |
| `GenerateRequest` | ai-orchestrator `schemas/generate.py` | No reference; the route takes form fields. |
| `NUM_L1_SWITCHES`, `SEED_NAMES` | `seedtools/catalog.py`, `scripts/init_env.py` | No reference. |
| Four unused `request: Request` parameters | reservations `routers/reservations.py` (create, update, cancel, early release) | Never read; the OpenAPI document is unchanged. |

`execution_runs.dedupe_key` and its index `ix_execution_runs_dedupe_device_action` stay.
No query uses the index now, and none did before, but dropping it is a schema change that
deserves its own decision.

### 2.2 The backfill tests now test the migrations

This is the finding most worth a look. The tests of the L1 and L2 ledger backfills ran the
app's copy of the functions, which no upgrade executes. The migrations' own copies, the
code that does run, had no direct unit test, so a fault there would have passed. The dead
copies are gone, and the tests load the functions from the revision files through a new
helper, `services/execution/tests/_migration_module.py`.

`compute_backfill_intended` is called `compute_intended_for_failed_rows` in migration 0016;
the tests use that name. Before the removal, both copies were read side by side and the
logic matched.

The three revision files changed in comments and docstrings only, because their comments
said the app keeps a copy. With docstrings removed, their syntax trees equal the originals.

Mutation proof: five faults were put, one at a time, into a scratch copy of the migrations.
The clean copy passed 44 selected tests. Every fault failed some:

| Fault | Failed tests |
| --- | --- |
| 0014: status test `!= "SUCCESS"` made `!= "FAILED"` | 8 |
| 0014: `not _strictly_after(...)` inverted | 5 |
| 0016: `"RELEASED"` made `"ACTIVE"` | 4 |
| 0019: `not _strictly_after(...)` inverted | 6 |
| 0019: allocation status test inverted | 4 |

### 2.3 NATS settings share one type

`NATS_NAK_BACKOFF_SECONDS` and `NATS_ACK_WAIT_SECONDS` were each validated by an identical
`field_validator` in execution, integration, notifications, and reservations (8 copies).
They are now the types `NakBackoffSchedule` and `AckWaitSeconds` in
`herd_common.jetstream`, the pattern `StreamMaxAgeSeconds` already set there. They are
after-validators, as before, so a value of the wrong type is still refused by pydantic
first and located at its field (issue #1872).

### 2.4 Repeated service code written once

- ai-orchestrator: four identical `_bearer_token` dependencies are `bearer_token` in the
  new `app/routes/bearer.py`.
- secrets: the internal reveal route had its own copy of the decrypt-and-read steps; it
  now calls `_decrypt` from `app/routers/secrets.py`. **Security-relevant, please read it.**
  The managed-secret and token checks were not touched.
- inventory: `create_port` and `create_ports_bulk` share `_validate_new_port`. The order of
  the checks and their answers (404, 422, 422, field errors) is unchanged.
- cabling: three identical commit, 409, and refresh blocks are `_commit_template`.

### 2.5 Frontend

- Removed, with the fetchers and tests that only they used: `usePathfind`, `useDriver`,
  `useUpdateDriver`, `useAddMember`, `useRemoveMember`, `useDeviceHealthList`,
  `useUpdatePort`, `useTopologyVersions`, `useTopologyVersion`, and `resetPreferences`. No
  page called any of them. `useTopologyVersions` is not `useAllTopologyVersions`, which the
  History panel uses and which stays.
- Removed three types this orphaned: `PaginatedDeviceHealth`, `DriverUpdate`, `PortUpdate`.
  The API type map now lists the matching schemas, and `auth.AddMemberRequest` and
  `cabling.PathfindRequest`, as ones the UI does not send or read.
- `TransferList.tsx`: its two identical panes are one `Pane` component. The script that
  merged them first asserted that the two blocks were equal apart from their names.

**These are the removals to veto if a page is planned for them.** The backend routes all
stay, so a hook is easy to bring back.

### 2.6 Seed tools

`_make_frr_driver_zip` repeated `_make_driver_zip_from_dir` and now calls it. The zip's
member names, order, and content hashes were compared before and after and are equal. The
warning for a missing package now ends "skipping its seed" for every driver; it said
"skipping FRR seed" or "skipping NOS lab seed".

### 2.7 Documents

- `docs/specs/operations-and-observability.md` (OPS-NATS-9, 10, 17) names the shared types.
- `docs/specs/dynamic-resources.md` no longer names the removed function. ADR 0004 still
  does, on purpose: it is a record of a decision.
- `docs/GAPS.md`: the count of request schemas in the type map is corrected. It said 33 of
  63 when the map held 33 of 65; it is now 31 of 67.
- `changelog.d/dead-and-repeated-code-cleanup.md` is the changelog fragment.

## 3. Mistakes made on the way

- The script that shared `bearer_token` dropped a `Header` import that
  `purpose_classification.py` still needed, and left an unused `status` import in
  `commit.py`. ruff caught both.
- `PaginatedDeviceHealth` was removed without its entry in the API type map. The first
  full frontend run failed one test, `apiTypeDrift.test.ts`. The entry was fixed, the two
  other orphaned types were removed too, and the full suite was run again.
- The first baseline run was started in the tree being edited, so it was thrown away and
  restarted in a separate worktree.

## 4. What was run

All on the final code unless a line says otherwise.

| Check | Result |
| --- | --- |
| `ruff check .`, `ruff format --check .` | clean |
| Every backend unit suite, `tests/unit`, restarter, AI mock | 54,574 passed, 1,733 skipped, 0 failed |
| Live-Postgres suites (`*_live_pg.py`) of 8 services and `common` on a local Postgres 16, required, not skippable | 1,606 passed, 0 failed |
| `alembic upgrade head` from empty for all 11 schemas, same Postgres | all succeeded |
| Frontend `npm run lint`, `npm run build` | clean |
| Frontend vitest | 333 files, 11,510 passed |
| Frontend vitest, `TZ=America/Los_Angeles` | 333 files, 11,510 passed |
| OpenAPI document before and after, for the 8 services with app changes or shared code | identical |

Limits of those results:

- After the backend run, one docstring in `protected_ports.py`, one test comment, the
  count in `docs/GAPS.md`, and this report changed. `tests/unit` was run again after them
  (section 6).
- The baseline on the original code was stopped after 5 chunks of the execution suite, all
  passing, because the changed code had no backend failure to compare.
- The upgrade ran on an empty database, so the backfills ran on no rows there. Their logic
  is covered by the unit tests of 2.2.
- The backend's 1,733 skips are tests that ask for a live service. The Postgres run above
  covers 1,606 tests of that kind; the live LDAP and OIDC ones stay unrun.
- The local Postgres was the distribution's 16, not the pinned image.

**Not run**, because they need the full stack or outside services: `tests/integration`,
`tests/contract`, `tests/e2e`, the smoke pass, the live LDAP and OIDC suites, the load
test, the NOS lab, and `make gate`. No page was looked at in a browser.

## 5. Looked at and left alone

- Deliberate copies: `services/config` (it takes no `herd_common`), the self-contained
  packages under `drivers/`, and frozen copies in migrations.
- `MultiConnectDialog` and `WiringDialog` share a shell; issue #539 covers it.
- Small helpers that specs or many tests name: `find_or_assign_vlan`, `_check_conflicts`,
  `_parse_driver_exception`, `reservationInFlight`, `wiringInFlight`.
- The unused `token` parameter of `cancel_reservation` and `release_reservation` in the
  reservations service layer: real, but about 50 test calls pass it.
- `_principal_id`, `_require_internal_token`, `end_after_start`, and the bulk import
  helpers `_tally`, `_empty_report`, `_read_capped`: small twins across services, where
  sharing would couple services for a few lines.
- `resolve_member` and `user_present_by_email` in the LDAP client: only tests call them,
  but they are documented as its interface.
- `delete_pending`, `wiring_refusal`, `device_added_at`: vulture calls them unused, but
  pydantic reads them through `from_attributes`. They are not dead.
- About 80 constants and 67 types the frontend exports and uses only in their own file, or
  only in tests. Dropping `export` is churn with little gain.

## 6. Final run after the last edits

`tests/unit`: 9,318 passed, 11 skipped, 0 failed, with this report in the tree.
`services/execution/tests/test_protected_ports.py`: 86 passed.
`services/ai-orchestrator/tests/test_reservation_assistant_coverage.py`: 24 passed.
ruff clean. After this run only this report's own text changed.

## 7. How to check this

```
git diff 0343865...claude/brave-rubin-mmvnde --stat
make lint
make test
make test-frontend test-frontend-tz
```

Then, where the stack is available, `make gate`, which covers what section 4 could not.

To look for a wrong removal, search for each name in 2.1 and 2.5. The only hits should be
this report, the changelog and its fragment, ADR 0004, the functions in the three
migrations with the tests that load them, and, for `DriverUpdate` and `PortUpdate`, the
backend classes of the same name.

Read these first, as the places a mistake would cost most:

1. `services/secrets/app/routers/internal.py`
2. `services/common/herd_common/jetstream.py` and the four `app/config.py` files
3. `services/execution/tests/_migration_module.py` and the tests that use it
4. The hooks removed in 2.5, against any page planned for them
