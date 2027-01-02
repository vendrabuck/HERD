# Device configuration specification

| | |
|---|---|
| Area prefix | `CFG` (used in rule identifiers, for example `CFG-VER-1`) |
| Last full review | 2026-10-08 |
| Owning services | inventory (`services/inventory/`: config versions, apply jobs, the apply scheduler, the config-schema proxy); execution (`services/execution/`: driver actions, execution runs and their command transcripts, driver loading and the driver cache, the driver sandbox, the package validator); `services/common/herd_common/` (`device_config.py`, the manage-or-owner checks in `acl.py`); the device page's configuration section in `frontend/` |
| Other services involved | acl (explicit `manage` grants), reservations (active-reservation ownership, reservation status, the restore guard's by-device lookup), ai-orchestrator (calls `POST /execute` and `POST /internal/validate-package`; its assistant tools write versions and schedule dry runs), cabling and execution's wiring consumer (read the latest config version of a Layer 3 switch) |
| Design records | [ADR 0002](../design/0002-driver-published-config-schemas.md), [ADR 0005](../design/0005-ai-recipe-authoring.md), [ADR 0014](../design/0014-first-class-layer-3-routing.md) |
| Related guides | [DRIVERS.md](../DRIVERS.md) (connection-type contracts, dry-run support, the sandbox), [ROLES.md](../ROLES.md) (reservation-owner widening for device-config writes, the execution service), [USER_GUIDE.md](../USER_GUIDE.md), [ADMIN_HANDBOOK.md](../ADMIN_HANDBOOK.md), [ENV_VARS.md](../ENV_VARS.md) |

All inventory paths below are the inventory service's own paths; through the gateway they
are prefixed with `/api/inventory`. All execution paths are prefixed with
`/api/execution`.

This document depends on five others. The device and driver package records, driver
upload, and the device visibility helper itself are in `inventory.md` (rules INV-VIS-1
to INV-VIS-9, INV-DRV-1 to INV-DRV-18). How execution's wiring consumer drives switches,
judges a driver's result, classifies a driver load failure, and builds a driver context
is in `provisioning-and-wiring.md` (rules WIRE-DRIVER-1 to WIRE-DRIVER-7); how it reads
a Layer 3 switch's latest config version is WIRE-L3-4 and WIRE-L3-16 there, and how
cabling validates routing intent against it is TOPO-L3-7 and TOPO-L3-11 in
`topology.md`. The recipe result rules the package validator shares with the dynamic
consumer are DYN-RESULT-1 to DYN-RESULT-3 in `dynamic-resources.md`. The assistant tools
that write versions and schedule dry runs (AI-WRITE-2, AI-WRITE-3), the AI commit's
config push (AI-COMMIT-15 to AI-COMMIT-17), and the recipe-drafting loop that calls the
validator (AI-RECIPE-8) are in `ai-features.md`. The acl service's own check routes are
IAM-ACL-7 to IAM-ACL-12 in `identity-and-access.md`.

## 1. Purpose

A lab device's configuration is kept as a numbered history of snapshots that anyone who
can see the device can read and compare, and that the people who manage the device can
add to, roll back, and push to the device now or at a scheduled time, optionally as a
dry run whose commands are captured for review first. Behind that sits execution's
ability to run any driver method in a separate, resource-limited process and record what
happened. This area does not decide when a reservation's wiring is built
(`provisioning-and-wiring.md`), does not poll device health
(`operations-and-observability.md`), and does not store driver packages
(`inventory.md`).

## 2. Actors and permissions

The endpoint matrix is in [ROLES.md](../ROLES.md). Every user-facing route here reads the
role from the JWT claim alone. Rules beyond role (device visibility, the manage grant,
reservation ownership) are numbered rules in section 8.

| Actor | May | May not |
|---|---|---|
| Unauthenticated caller | Nothing (401) | Anything |
| User | Read the config versions, diffs, and apply jobs of a device visible to them; read any driver's config schema; with a `manage` grant on the device or an active reservation of it, create and restore versions, apply now, schedule, and confirm a dry run; cancel their own pending jobs; with a `manage` grant, run `configure` through `POST /execute`; list the runs of a reservation they own that ran on devices visible to them and read those runs' command transcripts | See a hidden device's history or runs; run any driver action other than `configure`; read a single run's detail; retry a run |
| Admin | Everything on every device; run any driver action; list, read, and retry any run | Apply to a device whose driver contract has no `configure` (CFG-GATE-2, CFG-GATE-4) |
| Superadmin | Same as admin | Same as admin |
| Another service (internal token) | Read a device's latest config version and its apply-job summary; read a driver's published schema; run `configure` through `POST /execute/internal`; validate a package | Anything through the user-facing routes |

## 3. Concepts and data

| Concept | Meaning | Owner | Stored in |
|---|---|---|---|
| Config version | One numbered snapshot of a device's configuration: the config object, the connection type it was validated against, a free-text description, the author, an optional `restored_from_id`, and the id of the last run that applied it | inventory | `device_config_versions` (`DeviceConfigVersion` in `services/inventory/app/models/device_config_version.py`); `last_apply_run_id` is a bare execution id, no foreign key |
| Current config pointer | `devices.current_config_version_id`, the version a successful apply last pushed for real, immediate or scheduled (a dry run never moves it), beside `current_config_applied_at`, when that run started (CFG-APPLY-6); the config-version list answers it (CFG-VER-17) | inventory | `devices` |
| Config schema registry | HERD's own JSON Schema for the `configure` input of three connection types | common | `CONFIG_SCHEMAS` in `services/common/herd_common/device_config.py` |
| Published config schema | A schema a driver returns from its `config_schema()` classmethod, preferred over the registry | execution (captured), inventory (proxied) | `driver_cache.config_schema_json` (`DriverCache` in `services/execution/app/models/driver_cache.py`) |
| Apply job | A scheduled push of one version to its device, optionally a dry run and optionally tied to a reservation | inventory | `device_config_apply_jobs` (`DeviceConfigApplyJob` in `services/inventory/app/models/device_config_apply_job.py`); `reservation_id` and `run_id` are bare ids of other services |
| Execution run | One driver method call: device, driver and its SHA256, action, acting user, optional reservation, input, output, error, timing, status | execution | `execution_runs` (`ExecutionRun`); `device_id`, `driver_id`, `reservation_id`, `user_id` are bare ids |
| Configure lease | The one real `configure` run a device is held for, and until when at most (CFG-EXEC-22) | execution | `configure_leases` (`ConfigureLease`), one row per device while it is held |
| Command transcript | The per-command rows a driver records during one run | execution | `execution_command_log` (`ExecutionCommand`), cascading with its run |
| Driver cache | The extracted package, its metadata, and its published schema, one row per driver, valid for one SHA256 | execution | `driver_cache` plus the directory under `DRIVER_CACHE_PATH` |
| Driver metadata | `driver_metadata.json` capability flags; `supports_dry_run` matters here | execution | `driver_cache.metadata_json` |
| Validation report | The verdict on an unapproved recipe package; nothing is stored | execution | the response only |

## 4. State model

Two lifecycles live here: the apply job's and the execution run's. A config version has
no status.

**Statuses.**

Apply job:

- `pending`: waiting for its time or its turn (CFG-SCHED-2), re-queued by the stale
  sweep, put back because a fire-time check was not answered (CFG-STATE-9), or put back
  because execution did not start its run (CFG-STATE-10).
- `running`: claimed by a scheduler and being fired, or its run may still be going
  (CFG-STATE-10).
- `success`: execution answered a run whose status is `SUCCESS`.
- `failed`: anything else went wrong, or how the run ended will never be known, which its
  `error` then says (CFG-STATE-10).
- `skipped`: the job's reservation was not active, its creator no longer had authority, or
  one of the two could not be checked within the bound (CFG-SCHED-11).
- `cancelled`: cancelled by its creator or an admin while pending.

Execution run (as written by `run_driver_action`; the wiring and dynamic-instance flows
write their own runs, `provisioning-and-wiring.md` and `dynamic-resources.md`):

- `PENDING`: the row exists; the driver is not loaded yet.
- `RUNNING`: the sandbox call has started.
- `SUCCESS`, `FAILED`, `TIMEOUT`: the outcome.

**Transitions.**

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | job `pending` | `POST /devices/{id}/config-versions/{vid}/schedule`; `POST /apply-jobs/{id}/confirm` (a new row) | CFG-JOB-1 to CFG-JOB-7; CFG-JOB-11 | nothing | CFG-STATE-1 |
| job `pending` | job `running` | the apply scheduler (`fire_job`) | conditional update on `pending` and on the job's turn (CFG-SCHED-2) | nothing | CFG-STATE-2 |
| job `pending` | job `cancelled` | `DELETE /apply-jobs/{id}` | creator or admin; conditional update on `pending` | nothing | CFG-STATE-3, CFG-STATE-4 |
| job `running` | job `pending` | the stale sweep | `fired_at` null, the claim (`claimed_at`) stale, and execution has no run of it | nothing | CFG-STATE-5 |
| job `running` | job `pending` | the apply scheduler | execution answered that it did not start the run; conditional update on `running` and this claim's `claimed_at` | nothing | CFG-STATE-10 |
| job `running` | job `pending` | the apply scheduler | a fire-time check was not answered, within the bound; conditional update on `running` and this claim's `claimed_at` | nothing | CFG-STATE-9 |
| job `running` | job `skipped` | the apply scheduler | reservation not active, creator not authorized, or either not answered within the bound; conditional update on `fired_at` null and on `running` with this claim's `claimed_at` | nothing | CFG-STATE-6, CFG-STATE-7 |
| job `running` | job `success` or `failed` | the apply scheduler | the execute outcome; conditional update on `fired_at` null and on `running` with this claim's `claimed_at` | nothing | CFG-STATE-7, CFG-STATE-10 |
| job `pending` (re-queued by the stale sweep while this claim was firing it, held by no claim since) | job `skipped`, `success`, or `failed` | the apply scheduler | the same write as the two rows above; conditional update on `fired_at` null and on `pending` with `claimed_at` null | nothing | CFG-STATE-7 |
| job `running` | job `failed` | the scheduler loop after `fire_job` raised | conditional update on `running` and this claim's `claimed_at` | nothing | CFG-STATE-8 |
| (none) | run `PENDING` | `run_driver_action` | the action gate passed | nothing | CFG-RUNSTATE-1 |
| run `PENDING` | run `FAILED` | `run_driver_action` | driver load failed, or `configure` input refused | nothing | CFG-RUNSTATE-2 |
| run `PENDING` | run `RUNNING` | `run_driver_action` | conditional update on `PENDING` or `RUNNING` | nothing | CFG-RUNSTATE-3 |
| run `RUNNING` | run `FAILED` | `run_driver_action` | dry run refused | nothing | CFG-RUNSTATE-3 |
| run `RUNNING` | run `SUCCESS`, `FAILED`, or `TIMEOUT` | `run_driver_action` | the sandbox result; conditional update on `PENDING` or `RUNNING` | nothing | CFG-RUNSTATE-4, CFG-EXEC-25 |
| run `PENDING` or `RUNNING` | run `FAILED` | `run_driver_action` (`_fail_run_unexpected`) | an unexpected exception; conditional update on `PENDING` or `RUNNING` | nothing | CFG-RUNSTATE-5 |

**Concurrency.** Every write of a job's status is a compare-and-swap on the status it
moves from. The scheduler's claim and the cancel are conditional on `pending`, so
exactly one of them wins a pending job. The stale sweep is conditional on `running`.
The crash write, and the write that puts a job back (CFG-STATE-9), are conditional on
`running` and on the `claimed_at` the claim wrote.
The terminal write is conditional on `fired_at` null and either on that same `running`
claim or on `pending` with `claimed_at` null, which is exactly the row the stale sweep
leaves when it re-queues a job whose fire is still out: that claim's outcome is then
stored, and the job is not fired again. So a claim never writes a job another scheduler
claimed since, or one that already has an outcome (issue #1834). `_due_jobs` also selects with `FOR UPDATE SKIP LOCKED` on Postgres, but
the listing's session ends before any claim, so the claim is what keeps two schedulers
off one job. Every write of a run's status is a compare-and-swap on `PENDING` or
`RUNNING`, so a run that ended keeps its outcome (CFG-EXEC-25).

**Rules.**

- **CFG-STATE-1.** A job is created `pending` by a schedule, and by a confirm, which
  writes a new row and leaves its source job unchanged. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`schedule_apply_job`, `confirm_dry_run_apply`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_schedule_apply_job`); `services/inventory/tests/test_confirm_dry_run.py` (`test_confirm_promotes_dry_run_to_real_apply`, `test_confirm_leaves_source_dry_run_intact`); `tests/e2e/test_device_config_apply_playwright.py` (`test_schedule_from_the_dialog_queues_a_job_the_scheduler_fires`, `test_dry_run_review_shows_the_transcript_and_confirm_queues_the_real_apply`)
- **CFG-STATE-2.** The scheduler claims a due job with an update guarded on
  `status = 'pending'` and on the job's turn among the applies of its device
  (CFG-SCHED-2); when it changes no row, another scheduler or a cancel won, or the turn
  has not come, and this one fires nothing. After the claim's commit the job is read back (`db_refusal.read_committed`):
  a job another request's device delete took with it (ON DELETE CASCADE) since the
  claim is not fired, and no outcome is written, nothing raised (issue #1829). \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`fire_job`, `_due_jobs`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_fire_job_bails_when_already_claimed`, `test_due_jobs_returns_only_pending_and_due`, `test_claim_takes_only_the_job_being_fired`, `test_each_job_status_write_moves_only_the_status_it_moves_from`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_job_deleted_between_its_claim_and_the_read_back_is_not_fired`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_job_deleted_between_its_claim_and_the_read_back_is_not_fired`)
- **CFG-STATE-3.** A cancel sets a job read as `pending` to `cancelled`; any other status
  is refused (CFG-JOB-10). \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`cancel_apply_job`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_cancel_pending_job`, `test_cancel_already_cancelled_job`, `test_cancel_changes_only_the_named_job`); `tests/e2e/test_device_config_apply_playwright.py` (`test_cancel_a_pending_scheduled_apply_from_the_panel`)
- **CFG-STATE-4.** The cancel is a compare-and-swap on `status = 'pending'`, the same
  guard as the claim (CFG-STATE-2), so exactly one of the two wins. A cancel that loses
  (the claim committed after the cancel read the row) changes nothing and answers 409
  `Job is '<status>', not cancellable` with the status it finds; a claim that loses
  fires nothing. A 204 therefore means the job's configuration is not sent after it, by a
  scheduler that was paused under an earlier claim either: such a claim checks that it
  still holds the job before it sends (CFG-STATE-7), and a send that leaves after that
  check is one execution no longer starts (CFG-EXEC-23, issue #2301). \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`cancel_apply_job`); `services/inventory/app/services/apply_scheduler.py` (`fire_job`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_cancel_loses_to_a_claim_that_committed_after_its_read`, `test_cancelled_job_is_never_fired_by_a_later_claim`); `services/inventory/tests/test_config_apply_races_live_pg.py` (`test_cancel_holds_the_row_first_claim_fires_nothing`, `test_claim_holds_the_row_first_cancel_answers_409`)
- **CFG-STATE-5.** The claim writes `claimed_at`. Each scheduler tick first returns to
  `pending`, with `claimed_at` cleared, every `running` job whose `fired_at` is null and
  whose claim is stale, unless execution knows its run or could not be asked about it
  (CFG-STATE-10). A claim is stale after `stale_running_after()` seconds: the 60 a claim
  may start its run in (`START_WITHIN_SECONDS`, CFG-SCHED-8), the longest a configure run
  may take (`herd_common.configure_runs.configure_run_bound_seconds`:
  `EXECUTION_TIMEOUT_SECONDS` plus 260), and 30 for the difference between the clocks of
  inventory and execution, 380 by default. So nothing a stale claim sent can still start
  or still be running, and a job re-queued here was never run (one claimed by an inventory,
  or sent to an execution, of a release before this rule may have been: its run has an id
  of its own, so it is not found and the configuration is sent again). The
  age is measured from the claim, so a job claimed late (a backlog or an outage) is not
  re-queued while its claimer is still firing it; a job claimed before the column
  existed (inventory migration 0024) has it null and is measured from `scheduled_for`. \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`_resweep_stale_running`, `stale_running_after`, `START_WITHIN_SECONDS`, `fire_job`); `services/inventory/app/services/apply_outcome.py` (`CLOCK_ALLOWANCE_SECONDS`); `services/inventory/app/models/device_config_apply_job.py` (`DeviceConfigApplyJob`); `services/inventory/migrations/versions/0024_apply_job_claimed_at.py` (`upgrade`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_resweep_stale_running_requeues`, `test_resweep_leaves_fresh_running_alone`, `test_resweep_leaves_terminal_jobs_alone`, `test_claim_records_claimed_at`, `test_sweep_does_not_requeue_a_late_claimed_job_still_firing`, `test_sweep_requeues_a_job_claimed_past_the_threshold_and_clears_the_claim`, `test_sweep_leaves_a_recent_claim_alone_whatever_its_scheduled_time`, `test_sweep_requeues_only_running_jobs_that_never_finished`); `services/inventory/tests/test_apply_outcome_settled.py` (`test_the_wait_and_the_stale_threshold_follow_executions_own_bound`, `test_a_send_that_never_arrived_is_sent_again_once_it_can_no_longer_start`)
- **CFG-STATE-6.** A claimed job becomes `skipped`, with its reason in `error` and
  `fired_at` set, when its reservation is not active (CFG-SCHED-5), when its creator
  fails the fire-time authority check (CFG-SCHED-6), or when either was not answered
  within the bound (CFG-SCHED-11). \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`fire_job`, `_finish`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_fire_job_skipped_when_reservation_not_active`, `test_fire_job_skips_when_creator_no_longer_authorized`, `test_a_terminal_write_for_a_job_no_longer_this_claims_stores_nothing`)
- **CFG-STATE-7.** Otherwise a claimed job becomes `failed` (version gone, its config
  stored past the depth bound, driver cannot configure, or any non-success execute
  outcome) or `success`, with `run_id`, `error`,
  and `fired_at` written together. This write, and the `skipped` write of CFG-STATE-6,
  is one update conditional on `fired_at` being null and on either `status =
  'running'` with the `claimed_at` the claim wrote, or `status = 'pending'` with
  `claimed_at` null. The second is the row of a job the stale sweep (CFG-STATE-5)
  re-queued and no claim holds since (nobody claimed it, or a claim that did put it back
  without sending anything, CFG-STATE-9): the outcome is stored in full (the job row, the
  version's `last_apply_run_id`, the device's current config pointer, CFG-SCHED-10), so
  the next tick finds the job finished and does not fire it again. When the write changes
  no row (another scheduler claimed the job since, or it already has an outcome), nothing
  of the outcome is stored: the job row, the run id, and the pointer are left to the claim
  that holds the job. Immediately before the send, after every check of CFG-SCHED-4, the
  claim reads that it still holds its job (`running` under its `claimed_at`); when it does
  not, it sends nothing and writes nothing (issue #2301). So a scheduler paused for longer
  than a claim lasts does not send a configuration that was sent, or cancelled, since. A
  pause between that read and the send is not seen by it; execution then refuses the send
  as too late (CFG-EXEC-23). The "version gone"
  exit leaves no job row to write on a database that enforces the foreign key: a
  version's apply jobs are deleted with it (`ON DELETE CASCADE`). \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`fire_job`, `_finish`, `_finishable_by_this_claim`, `_post_internal_execute`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_fire_job_success`, `test_fire_job_failed_when_execution_returns_500`, `test_fire_job_fails_when_version_was_deleted`, `test_fire_job_fails_when_driver_cannot_configure`, `test_each_job_status_write_moves_only_the_status_it_moves_from`, `test_a_terminal_write_for_a_job_no_longer_this_claims_stores_nothing`, `test_each_exit_without_a_reclaim_stores_its_outcome`, `test_a_job_the_sweep_requeued_during_its_execute_keeps_this_claims_outcome`); `services/inventory/tests/test_apply_job_put_back_live_pg.py` (`test_a_scheduler_that_paused_before_its_send_sends_only_under_its_claim`); `services/inventory/tests/test_config_apply_races_live_pg.py` (`test_a_job_the_sweep_requeued_during_its_execute_stores_the_outcome_once`, `test_a_job_reclaimed_during_its_execute_stores_nothing_of_the_first_outcome`)
- **CFG-STATE-8.** When `fire_job` raises, the loop closes that job's session (which
  rolls it back), then marks the job `failed` with `scheduler crash` and `fired_at` from
  a fresh session, with one update conditional on `status = 'running'` and on the
  `claimed_at` this claim wrote; the job id and the claim time are fixed before
  anything that can raise, so a crash inside a flush is recorded like any other. Then
  it moves on to the next job; a failure of that write is only logged (issue #1834).
  So the crash write changes a job only while this claim holds it, stricter than the
  terminal write (CFG-STATE-7): a job whose claim raised stays as it is (`pending` is tried at the next tick
  and holds back the later applies of its device meanwhile (CFG-SCHED-2); `cancelled`, `success`,
  `failed`, and `skipped` are never changed, so a cancel answered 204 stays
  `cancelled`, CFG-STATE-4), and a job another scheduler claimed since is not touched.
  A crash after execution answered is not recorded this way (issue #2296): execution knows
  how the run ended, or that it started none, so when that cannot be stored (the terminal
  write, a pointer move, the return to `pending`, or their commit failed) the error is logged, the job stays `running`, and CFG-STATE-10 reads the outcome
  from the run again. A commit whose acknowledgement was lost keeps what it stored. \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`_fire_jobs`, `_mark_failed_in_fresh_session`, `_held_by_this_claim`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_run_scheduler_loop_recovers_when_fire_job_crashes`, `test_mark_failed_in_fresh_session_records_failure`, `test_mark_failed_in_fresh_session_swallows_session_error`, `test_mark_failed_in_fresh_session_writes_only_the_named_job`, `test_each_job_status_write_moves_only_the_status_it_moves_from`, `test_a_job_cancelled_between_the_listing_and_a_claim_that_raises_stays_cancelled`, `test_a_batch_whose_first_job_raises_still_claims_and_fires_the_next`, `test_a_terminal_write_refused_at_its_flush_leaves_the_job_to_be_settled`); `services/inventory/tests/test_device_configs.py` (`test_a_cancel_answered_204_stays_cancelled_when_the_claim_then_raises`); `services/inventory/tests/test_config_apply_races_live_pg.py` (`test_a_claim_that_fails_mid_batch_leaves_the_other_jobs_fired`, `test_a_first_claim_that_fails_holding_the_row_locks_stalls_nothing`); `services/inventory/tests/test_apply_job_put_back_live_pg.py` (`test_a_later_apply_waits_for_one_whose_claim_the_database_refused`)
- **CFG-STATE-9.** A claimed job whose reservation or creator could not be checked goes
  back to `pending` while the bound of CFG-SCHED-11 lasts: one update conditional on
  `status = 'running'` and on this claim's `claimed_at` clears `claimed_at` and writes
  `check_unanswered_at` (this claim's time) and, the first time, `check_unanswered_since`
  (inventory migration 0027; both null for a job whose checks were always answered). It
  writes no `error` and no `fired_at`. Only the two checks before the call to execution
  lead here, so this claim has sent nothing, and the next claim is an ordinary one (CFG-STATE-2). A job put back can be cancelled like any `pending` job; a cancel that
  arrives during a try finds it `running` and answers its 409 (CFG-STATE-4). When the
  update changes no row (the stale sweep re-queued the job, and perhaps another
  scheduler claimed it), the job is left as it is. \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`_put_back`, `fire_job`); `services/inventory/app/models/device_config_apply_job.py` (`DeviceConfigApplyJob`); `services/inventory/migrations/versions/0027_apply_job_check_unanswered.py` (`upgrade`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler_unanswered_checks.py` (`test_a_job_whose_check_is_not_answered_waits_and_then_fires_once`, `test_a_waiting_job_can_be_cancelled_and_then_never_fires`); `services/inventory/tests/test_apply_scheduler.py` (`test_each_job_status_write_moves_only_the_status_it_moves_from`, `test_fire_job_puts_the_job_back_when_the_authority_check_is_unreachable`); `services/inventory/tests/test_apply_job_put_back_live_pg.py` (`test_two_schedulers_put_a_job_back_and_then_fire_it_once`, `test_a_cancel_that_spans_a_claim_and_its_put_back_tells_the_truth`, `test_a_claim_another_scheduler_took_over_puts_nothing_back`)
- **CFG-STATE-10.** A job whose run may still be going, or ended unheard, stays `running`
  and is never recorded by a guess (issue #2296). That is a send with no answer (a read
  timeout, a dropped connection; not one that never left inventory, CFG-APPLY-7), and an
  answer of 500 or more for which execution does not say how the run ended when asked at
  once. The run's id is one the claim chose (CFG-SCHED-8), so each tick, before the stale
  sweep, asks execution how the run of every `running` job ended (`GET
  /runs/{id}/internal`, internal token, 5 seconds; CFG-RUN-12):
  a finished run is recorded as an answer would have been (CFG-STATE-7, CFG-SCHED-9,
  CFG-SCHED-10); one still `PENDING` or `RUNNING` leaves the job as it is, until the claim
  is stale, and then ends it `failed` with `it is not known whether the configuration was
  applied (execution never finished the run); check the device before applying again`; a
  404 (execution never had the run) leaves the job to the stale sweep, which sends it
  again; an answer that is none of these leaves this job as it is, however old, and no
  answer at all leaves every job not asked about yet as well. A stale job whose outcome is known and cannot be stored ends `failed` with
  the same sentence and `its outcome could not be stored`. Until then the later applies of
  the device wait (CFG-SCHED-2), and a cancel answers its 409. Another scheduler's job is
  asked about like any other: both would record the same outcome, and one write stores it.
  When execution answers that it did not start the run (`device_configure_in_progress`,
  `configure_sent_too_late`), the job goes back to `pending`, if this claim still holds
  it, with `claimed_at` cleared and nothing else written; it is tried at the next tick in
  its turn, for as long as the device is busy, which one other configure can make it for
  at most the bound of CFG-EXEC-22. \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`_settle_sent_jobs`, `_read_run`, `_record_outcome`, `_requeue_not_started`, `_post_internal_execute`, `fire_job`); `services/inventory/app/services/apply_outcome.py` (`OUTCOME_NOT_KNOWN_ERROR`, `not_started`) \
  Pinned by: `services/inventory/tests/test_apply_outcome_settled.py` (`test_a_job_ends_as_its_run_did_and_the_next_apply_waits_for_it`, `test_a_run_still_going_keeps_its_job_running_and_the_next_one_waiting`, `test_a_send_that_never_arrived_is_sent_again_once_it_can_no_longer_start`, `test_a_run_execution_never_finished_ends_its_job_as_not_known`, `test_a_job_waits_as_long_as_execution_does_not_say_how_its_run_ended`, `test_a_busy_device_keeps_the_job_in_its_turn`, `test_a_send_past_its_start_by_is_refused_and_tried_again`, `test_an_outcome_the_database_refused_is_read_from_the_run_again`, `test_a_refusal_the_database_would_not_record_is_never_a_failure`, `test_a_refusal_puts_back_only_the_job_its_own_claim_holds`, `test_a_run_that_cannot_be_read_holds_back_no_other_job`, `test_a_dry_run_is_settled_and_moves_no_pointer`); `services/inventory/tests/test_apply_scheduler_unanswered_checks.py` (`test_an_apply_execution_did_not_answer_is_never_repeated`)
- **CFG-RUNSTATE-1.** `run_driver_action` writes the run row as `PENDING` only after the
  action gate (CFG-GATE-4) passed, and before it loads the driver. \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`, `create_execution_run`) \
  Pinned by: `services/execution/tests/test_configure_capability_gate.py` (`test_run_driver_action_refuses_before_create_execution_run`); `services/execution/tests/test_execution_crud.py` (`test_create_execution_run`)
- **CFG-RUNSTATE-2.** A driver load failure (CFG-EXEC-9) or a refused `configure` input
  (CFG-EXEC-10) moves the run from `PENDING` straight to `FAILED`. \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`, `update_execution_run`) \
  Pinned by: `services/execution/tests/test_execution_service_edges.py` (`test_run_driver_action_driver_package_error_records_failed`); `services/execution/tests/test_router_endpoints.py` (`test_manual_execute_validates_configure_kwargs`, `test_run_driver_action_driver_load_failure`)
- **CFG-RUNSTATE-3.** The run is set `RUNNING` with `started_at` before the sandbox
  call, which receives the loaded driver path, the context unredacted, the ports, the
  keyword arguments, the dry-run flag (false unless the caller asks), the driver's
  cached metadata, and the template's password keys, and nothing else (no timeout of
  its own, the sandbox's dependency install left on); a dry run the sandbox refuses
  (CFG-DRY-1) ends `FAILED` with `dry-run refused: <reason>` and `completed_at`. A run
  another writer finished before that write is answered as it is stored and one whose row
  is gone raises, with no driver call either way. \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`, `_drive_run`) \
  Pinned by: `services/execution/tests/test_execution_service_edges.py` (`test_run_driver_action_dry_run_refused_records_failed`, `test_manual_run_row_is_the_sandbox_answer_and_the_call_is_exact`, `test_dry_run_refused_run_carries_both_timestamps`); `services/execution/tests/test_run_result_write.py` (`test_a_run_that_is_no_longer_there_to_run_starts_no_driver`)
- **CFG-RUNSTATE-4.** When the child exited cleanly the run is `SUCCESS`, or `FAILED`
  when the driver's own result reports failure (the rule of WIRE-DRIVER-3 in
  `provisioning-and-wiring.md`), with the output stored either way (a Hypervisor
  recipe's `field_data` by its template's field types, DYN-CTX-6 in
  `dynamic-resources.md`); when the child did not, the run is `TIMEOUT` if the sandbox error contains `timed out`, else `FAILED`,
  with the sandbox's error. Either way the run records `completed_at` and the sandbox's
  `duration_ms`. A `status` answer that says the device is unreachable
  (`{"reachable": false}`, with no falsy `success`) is not a failure by this rule: a
  `status` run through `POST /execute`, or a retry of one, is `SUCCESS` with that answer
  as its output and no error. The health poll and the device check read that answer as
  a verdict on the device, not on the run (`operations-and-observability.md`,
  OPS-POLL-7 and OPS-HEALTH-9; #1702). \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`, `_drive_run`, `driver_result_failed`) \
  Pinned by: `services/execution/tests/test_router_endpoints.py` (`test_run_driver_action_success`, `test_run_driver_action_execution_timeout`, `test_run_driver_action_execution_failure`); `services/execution/tests/test_execution_service_edges.py` (`test_run_driver_action_driver_result_failure_records_failed`, `test_run_driver_action_bare_data_output_stays_success`, `test_run_driver_action_falsy_success_value_records_failed`, `test_manual_run_row_is_the_sandbox_answer_and_the_call_is_exact`); `services/execution/tests/test_api_endpoints.py` (`test_manual_status_run_with_unreachable_answer_stays_success`, `test_retry_of_status_run_with_unreachable_answer_stays_success`, `test_manual_non_status_action_with_unreachable_answer_stays_success`); `services/execution/tests/test_health_poll_audit.py` (`test_poll_runs_are_audited_as_the_nil_user`)
- **CFG-RUNSTATE-5.** An exception nothing else handles that escapes the work after
  the row is written (a database error before the driver call, a sandbox call that raises;
  never a failure to store the result of a call that returned, CFG-EXEC-25) ends the run
  `FAILED` with `execution failed: <ClassName>` and `completed_at`, through a
  compare-and-swap on `PENDING` or `RUNNING` after a session rollback, so a run already
  in a final status keeps it; the exception's text, the service's own (CFG-SBX-13), goes
  to the log message only, and the
  call answers as any other finished run (CFG-EXEC-5). If that write fails, or the row
  is gone after it, the original exception is raised. The 422 of a refused `configure` input (CFG-EXEC-10)
  passes through unchanged. \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`, `_fail_run_unexpected`) \
  Pinned by: `services/execution/tests/test_execution_service_edges.py` (`test_run_driver_action_unexpected_load_error_records_failed`, `test_run_driver_action_unexpected_sandbox_error_records_failed`, `test_fail_run_unexpected_keeps_a_final_status`, `test_fail_run_unexpected_reraises_original_when_the_write_fails`, `test_fail_run_unexpected_reraises_original_when_the_run_is_gone`, `test_manual_run_row_is_the_sandbox_answer_and_the_call_is_exact`); `services/execution/tests/test_router_endpoints.py` (`test_execute_unexpected_load_error_answers_201_with_failed_run`); `services/execution/tests/test_api_endpoints.py` (`test_a_raised_sandbox_call_is_answered_by_class_name_only`); `services/execution/tests/test_health_poll_audit.py` (`test_poll_runs_are_audited_as_the_nil_user`); `services/execution/tests/test_run_result_write.py` (`test_a_write_the_database_refused_before_the_call_ends_the_run`)

## 5. API surface

Inventory routes:

| Method | Path | Who may call | Success | Rules |
|---|---|---|---|---|
| GET | `/devices/{id}/config-versions` | any signed-in user (non-admins: visible devices only) | 200 | CFG-AUTH-1, CFG-AUTH-5, CFG-VER-6, CFG-VER-17 |
| GET | `/devices/{id}/config-versions/diff?from&to` | any signed-in user (non-admins: visible devices only) | 200 | CFG-AUTH-1, CFG-AUTH-5, CFG-VER-3, CFG-VER-8 |
| GET | `/devices/{id}/config-versions/{vid}` | any signed-in user (non-admins: visible devices only) | 200 | CFG-AUTH-1, CFG-AUTH-5, CFG-VER-7 |
| POST | `/devices/{id}/config-versions` | admin, or a user with `manage` or an active reservation of the device | 201 | CFG-AUTH-3, CFG-AUTH-8, CFG-VER-1 to CFG-VER-5, CFG-VER-16, CFG-GATE-3 |
| POST | `/devices/{id}/config-versions/{vid}/restore` | as create | 201 | CFG-AUTH-3, CFG-AUTH-8, CFG-VER-4, CFG-VER-9 to CFG-VER-13, CFG-VER-16 |
| POST | `/devices/{id}/config-versions/{vid}/apply` | as create | 200 | CFG-AUTH-3, CFG-AUTH-8, CFG-GATE-2, CFG-APPLY-1 to CFG-APPLY-7 |
| POST | `/devices/{id}/config-versions/{vid}/schedule` | as create | 201 | CFG-AUTH-3, CFG-AUTH-8, CFG-GATE-2, CFG-JOB-1 to CFG-JOB-7 |
| GET | `/devices/{id}/apply-jobs` | any signed-in user (non-admins: visible devices only) | 200 | CFG-AUTH-5, CFG-JOB-8 |
| GET | `/apply-jobs/{id}` | any signed-in user (non-admins: jobs of visible devices only) | 200 | CFG-AUTH-5, CFG-JOB-9 |
| POST | `/apply-jobs/{id}/confirm` | as create, on the job's device | 201 | CFG-AUTH-3, CFG-JOB-11 to CFG-JOB-13 |
| DELETE | `/apply-jobs/{id}` | the job's creator, or an admin | 204 | CFG-STATE-3, CFG-JOB-10 |
| GET | `/drivers/{id}/config-schema` | any signed-in user | 200 | CFG-SCHEMA-9 |

Execution routes:

| Method | Path | Who may call | Success | Rules |
|---|---|---|---|---|
| POST | `/execute` | admin (any action); a user with a `manage` grant (`configure` only) | 201 | CFG-EXEC-1 to CFG-EXEC-5, CFG-EXEC-7 to CFG-EXEC-22, CFG-GATE-4, CFG-RUN-9 to CFG-RUN-11 |
| GET | `/runs` | admin; a user, with the `reservation_id` of a reservation they own (runs on devices they may see) | 200 | CFG-RUN-1 to CFG-RUN-3, CFG-RUN-9, CFG-RUN-10 |
| GET | `/runs/{id}` | admin | 200 | CFG-RUN-4, CFG-RUN-9, CFG-RUN-10 |
| GET | `/runs/{id}/commands` | admin; a user who owns the run's reservation and may see the run's device | 200 | CFG-TX-5 |
| POST | `/runs/{id}/retry` | admin | 200 | CFG-RUN-5 to CFG-RUN-7, CFG-RUN-9 to CFG-RUN-11, CFG-RUN-13, CFG-EXEC-19 to CFG-EXEC-22 |

`GET /runs` takes `device_id`, `reservation_id`, `status`, `created_after`,
`created_before`, `initiator` and `exclude_initiator` (each repeatable), `skip`
(default 0), and `limit` (1 to 500, default 50) and answers
`{items, total, skip, limit}`. The config-version and apply-job lists take `skip` and
`limit` with the same bounds. A run carries `id`, `device_id`, `driver_id`,
`driver_sha256`, `action`, `status`, `reservation_id`, `user_id`, `initiator`,
`retried_by`, `input_params`,
`output` (a JSON string), `error`, `port_a`, `port_b`, `started_at`, `completed_at`,
`duration_ms`, and `created_at`. A config version carries `id`, `device_id`,
`version_number`, `connection_type`, `description`, `created_by`, `author_name`,
`created_at`, `restored_from_id`, and `last_apply_run_id`, plus `config` on the detail
and on a create or restore answer.

## 6. Events

No route of this area publishes to NATS directly. A run whose initiator is counted
stages one `device.activity` event in execution's outbox, in the run row's transaction
(CFG-RUN-11), and a committed config version stages one in inventory's outbox, in the
version row's transaction (CFG-VER-16, issue #1945); each producer's relay publishes
it (`operations-and-observability.md`, OPS-NATS-18 and OPS-NATS-19).

| Subject | Producer | Staged when | Consumers | Payload keys | Rules |
|---|---|---|---|---|---|
| `herd.execution.activity` (stream `HERD_EXECUTION`) | execution | `create_execution_run` writes a run whose initiator is `user`, `api_token`, `scheduled_apply`, or `retry` | reservations, its activity consumer (`reservations.md`, section 8.19) | `event` (`device.activity`), `device_id`, `reservation_id`, `kind`, `occurred_at`, `event_id` | CFG-RUN-11 |
| `herd.inventory.activity` (stream `HERD_INVENTORY`) | inventory | a config version commits: a create or a restore (`_commit_new_version`) | reservations, its activity consumer (`reservations.md`, section 8.19) | `event` (`device.activity`), `device_id`, `reservation_id` (always null), `kind` (`config_version`), `occurred_at` (the version's `created_at`), `event_id` | CFG-VER-16 |

## 7. Internal API

| Method | Path | Auth | Caller | Answers | Rules |
|---|---|---|---|---|---|
| GET | `/devices/{id}/config-versions/latest/internal` (inventory) | `X-Internal-Token` | execution's wiring consumer, cabling's routing-intent validation | the highest-numbered version, `config` included | CFG-VER-14 |
| GET | `/devices/{id}/apply-jobs/internal` (inventory) | `X-Internal-Token` | ai-orchestrator (purpose classification) | `{count, names}` | CFG-JOB-14 |
| GET | `/drivers/{id}/config-schema?sha256&filename&connection_type` (execution) | `X-Internal-Token` | inventory (the schema proxy and config validation) | `{driver_id, sha256, has_schema, schema, source}` | CFG-SCHEMA-10, CFG-SCHEMA-14 |
| POST | `/execute/internal` (execution) | `X-Internal-Token` | inventory's apply scheduler | the run | CFG-EXEC-6, CFG-EXEC-16, CFG-EXEC-18, CFG-EXEC-22, CFG-EXEC-23, CFG-GATE-4, CFG-RUN-9, CFG-RUN-11 |
| GET | `/runs/{id}/internal` (execution) | `X-Internal-Token` | inventory's apply scheduler | `{id, status, error, started_at}` | CFG-RUN-12 |
| POST | `/internal/validate-package` (execution) | `X-Internal-Token` | ai-orchestrator (recipe drafting) | the validation report | CFG-VAL-1 to CFG-VAL-9 |

Execution's `POST /device-check` (an on-demand login, status, and logout of one device)
is specified in `operations-and-observability.md`, rules OPS-HEALTH-6 to OPS-HEALTH-10.

The inventory routes require the `X-Internal-Token` header: a missing header is a 422
and a wrong one 403 `Invalid internal token`. The execution routes answer 500
`Internal API token not configured` when execution has no token and 403
`Invalid internal token` when the header is missing or wrong (CFG-EXEC-6).

## 8. Features

### 8.1 Who may read and change a device's configuration

**What it does.** Anyone who can see a device can read its configuration history.
Changing it takes an admin, a user an admin granted `manage` on the device, or the owner
of an active reservation that holds the device.

**Surfaces.** The inventory routes of section 5; `services/inventory/app/services/manage_guard.py`
and `user_has_manage_or_owns_active_reservation` in
`services/common/herd_common/acl.py`. The visibility helper is INV-VIS-6 in
`inventory.md`.

**Rules.**

- **CFG-AUTH-1.** Every inventory route of this area answers 401 to a request with no
  bearer token or one that does not verify. \
  Enforced in: `services/inventory/app/dependencies/auth.py` (`get_current_user_payload`) \
  Pinned by: `services/inventory/tests/test_device_configs_rbac.py` (`test_anonymous_denied`)
- **CFG-AUTH-2.** A role claim of `admin` or `superadmin` passes every write check of
  this area without asking acl or reservations. \
  Enforced in: `services/inventory/app/services/manage_guard.py` (`_is_admin`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_create_config_version_happy_path`, `test_schedule_apply_job`); `services/inventory/tests/test_confirm_dry_run.py` (`test_confirm_promotes_dry_run_to_real_apply`)
- **CFG-AUTH-3.** Any other caller passes create, restore, schedule, and confirm
  (the immediate apply is narrower, CFG-APPLY-5) only when it holds an explicit `manage` grant on the device (acl `POST /check` with
  the caller's own token) or owns an `ACTIVE` reservation that holds the device
  (reservations `GET /internal/active?user_id&device_id` with the internal token);
  otherwise 403
  `manage permission required on this device (or active reservation ownership)`. \
  Enforced in: `services/inventory/app/services/manage_guard.py` (`_user_can_manage_device`); `services/common/herd_common/acl.py` (`user_has_manage_or_owns_active_reservation`, `_explicit_acl_manage`, `_owns_active_reservation`) \
  Pinned by: `services/inventory/tests/test_device_configs_rbac.py` (`test_non_admin_create_version_denied_without_acl_grant`, `test_non_admin_create_version_succeeds_with_acl_grant`, `test_non_admin_restore_denied_without_acl_grant`, `test_non_admin_schedule_denied_without_acl_grant`, `test_non_admin_schedule_succeeds_with_acl_grant`); `services/inventory/tests/test_apply_jobs_reservation_owner.py` (`test_reservation_owner_can_schedule_without_explicit_grant`, `test_reservation_owner_can_create_config_version`, `test_non_owner_without_grant_still_rejected`); `services/inventory/tests/test_confirm_dry_run.py` (`test_confirm_non_admin_without_grant_rejected`, `test_confirm_non_admin_owner_allowed`); `services/common/tests/test_acl.py` (`test_explicit_grant_returns_true`, `test_no_explicit_grant_falls_through_to_reservation_check`, `test_no_grant_no_reservation_returns_false`); `services/inventory/tests/test_refusal_wording.py` (`test_restore_without_manage_answers_403_with_its_detail`)
- **CFG-AUTH-4.** The check fails closed: a person is waiting for the answer and can ask
  again. With no bearer token, or when acl is
  unreachable, answers non-200 (its 503 when it could not read the user's groups
  included, IAM-ACL-9), or answers a body that cannot be used, the grant counts as
  absent and the reservation check still runs; that check answers no when no internal token
  is configured or reservations is unreachable, non-200, or answers such a body. On both
  legs the body goes through `read_json_body` and
  the flag is taken only when it is a JSON boolean: a body that is not JSON, is nested past
  the decoder's recursion limit, or is not an object, and an `allowed` or `owns_active`
  that is missing or of another type, count as no and are logged by the fixed reason
  (`acl_answer_unusable`, issue #2032). \
  Enforced in: `services/common/herd_common/acl.py` (`user_has_grant`, `user_has_manage_or_owns_active_reservation`, `_owns_active_reservation`, `_json_flag`) \
  Pinned by: `services/common/tests/test_acl.py` (`test_no_bearer_token_skips_acl_check_and_tries_reservations`, `test_acl_service_unreachable_still_tries_reservations`, `test_acl_5xx_falls_through_to_reservations`, `test_malformed_acl_response_falls_through_to_reservations`, `test_reservations_service_unreachable_returns_false`, `test_reservations_non_200_returns_false`, `test_malformed_reservation_response_returns_false`, `test_no_internal_token_skips_reservation_lookup`, `test_acl_answer_not_an_object_is_no_grant`, `test_reservations_answer_not_an_object_is_not_owner`, `test_a_person_s_request_reads_an_unanswered_question_as_no`, `test_a_json_boolean_is_the_answer`, `test_any_other_answer_is_never_a_yes_and_is_logged_by_its_reason`); `services/inventory/tests/test_peer_body_reads.py` (`test_every_config_write_answers_its_403_on_an_unusable_flag_answer`, `test_a_json_boolean_decides_each_grant_check`)
- **CFG-AUTH-5.** The version list, detail, and diff, the device's apply-job list, and the
  apply-job read are gated by device visibility, not by `manage`: a non-admin outside the
  device's groups gets the same 404 as an unknown id (`Device not found`, or
  `Apply job not found` on the job read, judged on the job's own device), an
  unanswerable visibility lookup is 503, and admins are not filtered. The device's
  existence is checked first. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`list_config_versions`, `diff_config_versions`, `get_config_version`); `services/inventory/app/routers/apply_jobs.py` (`list_apply_jobs`, `get_apply_job`); `services/inventory/app/services/device_visibility.py` (`check_device_read_visibility`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_list_config_versions_non_admin_denied_when_not_visible`, `test_list_config_versions_non_admin_allowed_when_visible`, `test_list_config_versions_admin_unfiltered`, `test_get_config_version_non_admin_denied_when_not_visible`, `test_diff_config_versions_non_admin_denied_when_not_visible`, `test_config_version_reads_404_detail_matches_device_read`); `services/inventory/tests/test_device_read_visibility_gate.py` (`test_hidden_device_404_matches_unknown_id_404`, `test_non_admin_inside_groups_sees_same_body_as_admin`, `test_visibility_unavailable_fails_closed_503`, `test_admin_never_consults_visibility`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`)
- **CFG-AUTH-6.** The write routes do not check visibility: a `manage` grant or an active
  reservation is enough, whatever the caller's device groups. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`create_config_version`, `restore_config_version`, `apply_config_version`); `services/inventory/app/routers/apply_jobs.py` (`schedule_apply_job`, `confirm_dry_run_apply`) \
  Pinned by: `services/inventory/tests/test_device_config_write_rules.py` (`test_write_routes_do_not_check_device_visibility`)
- **CFG-AUTH-7.** The fire-time check of a scheduled job is made with no user token: it
  asks auth whether the creator's account is active, then the two questions of
  CFG-AUTH-3, acl `POST /internal/check` and reservations `GET /internal/active`, each
  with the internal token and a 5 second timeout. It has three answers (issue #2254),
  because the scheduler can ask again.
  - The account decides first. Auth's `GET /internal/users/{user_id}/groups` answers 200
    with a list of groups, possibly empty, for an active account, and 404 for one that is
    inactive or unknown (IAM-INTERNAL-5). A 404 is no, and acl and reservations are not
    asked. No internal token, a transport error, any other status, or a body that is not
    a list of objects with a UUID `id` is not known, and they are not asked either.
  - For an active account the answer is yes when either service says yes, whatever the
    other did; no only when both answered no; otherwise not known, when a service that
    did not say yes was unreachable, answered another status than 200, or answered a body
    CFG-AUTH-4 calls unusable.

  Not known is raised as `AuthorityNotKnown`; an outage of auth is always that. \
  Enforced in: `services/common/herd_common/acl.py` (`user_has_manage_or_owns_active_reservation_internal`, `_account_is_active`, `_explicit_acl_manage_internal`, `_owns_active_reservation`, `AuthorityNotKnown`) \
  Pinned by: `services/common/tests/test_acl.py` (`test_the_internal_check_is_yes_no_or_not_known`, `test_the_internal_check_is_yes_only_for_an_active_account`, `test_an_unusable_answer_about_the_account_is_logged_by_its_reason`, `test_the_internal_check_without_a_token_is_not_known_and_calls_nobody`, `test_any_other_answer_is_never_a_yes_and_is_logged_by_its_reason`); `services/inventory/tests/test_apply_scheduler_unanswered_checks.py` (`test_an_account_that_is_not_active_has_no_authority_at_the_due_time`, `test_an_active_accounts_job_follows_its_grant_and_its_reservation`, `test_the_state_of_the_account_when_auth_answers_again_decides_a_kept_job`, `test_each_creators_own_account_decides_their_job`); `services/inventory/tests/test_apply_job_put_back_live_pg.py` (`test_two_schedulers_keep_a_job_until_auth_says_whether_its_account_is_active`); `services/inventory/tests/test_peer_body_reads.py` (`test_a_due_jobs_creator_check_is_not_known_on_an_unusable_account_answer`); `tests/integration/test_config_apply_flow.py` (`test_a_scheduled_apply_fires_only_for_an_active_account`)
- **CFG-AUTH-8.** The write routes answer an unknown device with 404 `Device not found`
  and an unknown version, or one of another device, with 404 `Config version not found`.
  Create looks up the device, and apply and schedule the device and the version, before
  the authorization check; restore checks authorization between the two lookups. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`_load_device`, `_load_version`, `create_config_version`, `restore_config_version`, `apply_config_version`); `services/inventory/app/routers/apply_jobs.py` (`schedule_apply_job`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_create_config_for_unknown_device`, `test_restore_not_found`, `test_schedule_apply_job_unknown_version`, `test_a_version_of_another_device_answers_as_an_unknown_version`); `services/inventory/tests/test_router_edge_cases.py` (`test_schedule_unknown_device_404`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`)

**Out of scope.** The acl grant model and its check routes (`identity-and-access.md`);
how reservations answers `GET /internal/active` (`reservations.md`). The assistant's
write tools reach these routes with the user's own token, so the same rules apply to
them (`ai-features.md`, AI-WRITE-2, AI-WRITE-3).

### 8.2 Per-device config versioning

**What it does.** A device keeps a numbered history of configuration snapshots. A user
can add one, read any of them, compare two as a text diff, and restore an old one, which
adds a new snapshot carrying the old configuration.

**Surfaces.** User interface `frontend/src/components/device-config/DeviceConfigSection.tsx`
on the device page (8.12); the version routes of section 5 and the latest-version
internal route of section 7.

**Rules.**

- **CFG-VER-1.** A create stores the request's `config` and `description`, the
  connection type of the device's driver, `created_by` (the token's `sub`), and
  `author_name` (the token's `username`, empty when absent), numbers the version one
  more than the device's highest (1 for the first), and answers 201 with the version and
  its config. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`create_config_version`, `_next_version_number`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_create_config_version_happy_path`, `test_latest_internal_returns_highest_version`, `test_versions_are_numbered_listed_and_read_per_device`); `services/inventory/tests/test_device_audit.py` (`test_config_version_restore_and_schedule_stamp_the_acting_user`)
- **CFG-VER-2.** A device whose template has no driver, or whose driver has no
  connection type, cannot take a version: 422
  `Device has no driver-defined connection_type; cannot validate config`. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`_connection_type_for`) \
  Pinned by: `services/inventory/tests/test_router_edge_cases.py` (`test_create_config_version_without_driver_connection_type_422`)
- **CFG-VER-3.** The config is validated as 8.3 says, and a refusal is a 422 whose
  `detail` is the validator's message. Before that, the request model refuses a
  `config` holding a NUL character (INV-COL-6) or nested deeper than 63 levels
  (INV-COL-7, issue #1842), whatever schema the driver publishes. A restore copies a
  stored config and is not judged by the NUL rule. A stored config nested deeper than
  63 levels, which only a version stored before issue #1842 can hold, is refused with
  409 `Stored configuration is nested deeper than 63 levels and cannot be read or
  restored; create a new version to replace it` by every route that answers,
  compares, copies, or applies the config body: the detail read
  `GET /devices/{id}/config-versions/{version_id}`, the diff
  `GET /devices/{id}/config-versions/diff`, which refuses after both of its 404s and
  judges `from` before `to` (issue #1857), the internal latest read
  `GET /devices/{id}/config-versions/latest/internal`, the restore, which refuses after
  its 403 and 404 and before the reservations check (CFG-VER-12) and any write, and the
  immediate apply, which refuses after its 404s and 403 and before the driver gate
  (CFG-GATE-2), so it calls execution zero times and writes nothing (CFG-APPLY-2). A
  scheduled job whose version stores such a config is `failed` with the same text and
  calls execution zero times (CFG-SCHED-7). A config is one object a driver is given
  whole, so it is never answered or applied with keys left out (as INV-DEV-19 does
  for a device's `field_data`); past 255 levels no answer could serialize it, and the
  restore committed its new version and then answered 500; past the interpreter's
  recursion limit (about 1,000 levels on Python 3.12) the diff's render raised and
  answered 500, and below it the diff answered text holding the whole config. Each
  refusal, the scheduler's included, logs one WARNING with `action`
  `config_version_too_deep`, `version_id`, and `device_id`, never the content; a diff
  with both sides too deep logs only `from`'s. The version list and the device reads
  do not carry the config and are not affected. Execution's retry reads this 409 as a
  version it cannot read back (CFG-RUN-7); its L3 drive reads the internal latest
  read's 409 as an outcome of its own, never as no config:
  the switch is refused `l3_switch_unconfigured` with no driver loaded, recorded FAILED
  rather than skipped or released as having no routes, and nothing already applied is
  removed (WIRE-ORDER-14). \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`_validate_config_for_device`, `create_config_version`, `_refuse_too_deep_config`, `STORED_CONFIG_TOO_DEEP_DETAIL`, `get_config_version`, `diff_config_versions`, `get_latest_config_version_internal`, `restore_config_version`, `apply_config_version`); `services/inventory/app/services/apply_outcome.py` (`stored_config_too_deep`, `STORED_CONFIG_TOO_DEEP_DETAIL`); `services/inventory/app/services/apply_scheduler.py` (`fire_job`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_create_config_version_validates`, `test_create_config_version_unsupported_connection_type`, `test_layer2_switch_vlan_assignments_validated`, `test_create_refusal_never_quotes_the_config`, `test_restore_refusal_never_quotes_the_stored_config`); `services/inventory/tests/test_field_data_depth.py` (`test_a_config_version_stored_past_the_bound_is_refused_with_a_fixed_409`, `test_a_config_version_stored_at_the_bound_is_read_and_restored`, `test_an_immediate_apply_of_a_version_stored_past_the_bound_is_the_fixed_409`, `test_a_diff_with_a_version_stored_past_the_bound_is_the_fixed_409`, `test_a_diff_with_a_version_stored_at_the_bound_is_answered`); `services/inventory/tests/test_apply_scheduler.py` (`test_fire_job_fails_a_version_stored_past_the_bound_without_calling_execution`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_a_row_stored_2000_levels_deep_is_left_out_of_the_export_and_refused_by_the_diff`)
- **CFG-VER-4.** Creating or restoring a version never moves the device's current
  config pointer; only a successful apply does (CFG-APPLY-4, CFG-SCHED-10). \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`create_config_version`, `restore_config_version`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_create_version_does_not_flip_current_pointer`, `test_restore_does_not_flip_current_pointer`)
- **CFG-VER-5.** The next number is the device's current maximum plus one, and the
  unique index `ix_device_config_versions_device_version` on device and version number
  is the arbiter: the model declares it, so a schema built by `create_all` has it, and
  inventory migration 0023 adds it (renumbering any duplicates above the device's
  maximum, earliest row kept) to a schema built before the declaration. A create or
  restore whose number collides rolls back, recomputes, and tries again, at most five
  times; then it answers 409
  `Could not allocate a config version number under concurrent writes; retry the request`.
  Only a unique violation is retried. A foreign-key refusal (SQLSTATE 23503, through
  `db_refusal.sqlstate_of`) means the device was deleted by another request after the
  create or restore read it (a version references only its device and a version of
  the same device, which goes with it): the write is rolled back and answers the
  route's own 404 `Device not found`, never a 500 (issue #1829, a decision: the route's
  unknown-device refusal). Any other refusal propagates, a 500. A device deleted
  between the commit and the answer's read-back (`db_refusal.read_committed`) takes the
  new version with it (ON DELETE CASCADE; no route deletes a version on its own), and
  the read-back answers the same 404 `Device not found`. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`_commit_new_version`, `_next_version_number`, `_read_back_version`, `VERSION_ALLOCATION_CONFLICT_DETAIL`); `services/inventory/app/services/db_refusal.py` (`read_committed`); `services/inventory/app/services/template_service.py` (`_integrity_kind`); `services/inventory/app/models/device_config_version.py` (`DeviceConfigVersion`); `services/inventory/migrations/versions/0023_config_version_unique_index.py` (`upgrade`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_model_declares_unique_device_version_index`, `test_create_all_schema_refuses_duplicate_version_number`, `test_create_retries_after_version_number_collision`, `test_restore_retries_after_version_number_collision`, `test_create_answers_409_when_version_allocation_keeps_colliding`, `test_versions_are_numbered_listed_and_read_per_device`); `services/inventory/tests/test_config_apply_races_live_pg.py` (`test_concurrent_creates_get_distinct_numbers`); `services/inventory/tests/test_config_diff.py` (`test_a_refusal_that_is_not_a_unique_violation_propagates_without_a_retry`, `test_a_foreign_key_refusal_answers_the_unknown_device_404_without_a_retry`, `test_a_unique_violation_is_retried`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_device_deleted_before_a_config_write_commits_answers_its_not_found`, `test_a_config_write_refused_for_another_reason_propagates`, `test_a_device_deleted_between_a_config_write_commit_and_its_read_back_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_device_deleted_before_a_config_write_commits_answers_its_not_found`, `test_a_device_deleted_between_a_config_write_commit_and_its_read_back_answers_404`)
- **CFG-VER-6.** The list answers the device's versions newest number first, without
  their `config`, as `{items, total, skip, limit, current_config_version_id}`
  (CFG-VER-17). \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`list_config_versions`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_versions_list_paginated`, `test_versions_are_numbered_listed_and_read_per_device`); `services/inventory/tests/test_list_bounds.py` (`test_a_skip_and_limit_walk_returns_every_row_once_in_order`, `test_a_call_without_skip_or_limit_answers_the_first_fifty_rows`)
- **CFG-VER-7.** The detail answers one version with its `config`; a version id that is
  unknown or belongs to another device is 404 `Config version not found`. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`get_config_version`, `_load_version`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_get_config_version_detail`, `test_get_config_version_not_found`, `test_a_version_of_another_device_answers_as_an_unknown_version`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`)
- **CFG-VER-8.** The diff needs both `from` and `to`, each a version of this device
  (404 otherwise), and answers `{version_a, version_b, diff}`, a unified diff of the two
  configs written as JSON with sorted keys and two-space indent, labelled `v<N>`; two
  identical configs give an empty string. A version stored past the depth bound is
  CFG-VER-3's 409 instead. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`diff_config_versions`, `_load_version`); `services/inventory/app/services/config_diff.py` (`render_unified_diff`, `_canonicalize`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_diff_config_versions`, `test_diff_with_same_versions`, `test_a_version_of_another_device_answers_as_an_unknown_version`); `services/inventory/tests/test_config_diff.py` (`test_the_diff_is_the_unified_diff_of_sorted_two_space_json`, `test_the_labels_head_the_diff_in_order`, `test_configs_that_differ_only_in_key_order_have_an_empty_diff`, `test_no_line_of_the_diff_carries_its_own_line_ending`, `test_the_route_labels_each_side_with_its_version_number`, `test_the_route_answers_an_empty_diff_for_versions_that_differ_in_key_order`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`)
- **CFG-VER-9.** A restore writes a new version that copies the source's `config` and
  `connection_type`, records `restored_from_id`, and records the restoring caller as
  `created_by` and `author_name` the way a create does (CFG-VER-1), and answers 201. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`restore_config_version`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_restore_creates_new_version`); `tests/e2e/test_flows_effects_playwright.py` (`test_device_config_version_cycle`); `services/inventory/tests/test_device_audit.py` (`test_config_version_restore_and_schedule_stamp_the_acting_user`)
- **CFG-VER-10.** A restore without a `description` gets `Restored from v<N>`, N being
  the source's number; a given `description` is kept as sent. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`restore_config_version`) \
  Pinned by: `services/inventory/tests/test_device_config_write_rules.py` (`test_restore_without_description_is_labelled_with_the_source_number`)
- **CFG-VER-11.** A restore validates the stored config again before writing: against
  the device's current published schema when there is one, else the registry entry for
  the source version's connection type. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`restore_config_version`, `_validate_config_for_device`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_restore_re_validates_against_published_schema`)
- **CFG-VER-12.** A restore is refused with 409
  `{"message": "Device has active reservations; restore blocked", "reservations": [...]}`
  while a reservation of another user in `PENDING`, `PENDING_PROVISION`, or `ACTIVE`
  holds the device (reservations `GET /internal/by-device/{id}`); the caller's own
  reservations neither block nor appear in the list. The entry of a reservation the caller
  may see is `{id, status, end_time, purpose, owner_name}`, the purpose one line of at most
  120 characters or null (issue #2153): every one for an admin, and for anyone else a
  reservation all of whose devices are visible to them, the calendar's rule
  (`may_see_reservation`, `reservations.md` RES-CAL-3), since a `manage` grant on one
  device shows its holder no other. A holder the caller may not see is described by its
  status only: its entry is `{status}`. The names are read through `POST /internal/names`
  (RES-INTERNAL-9) after the refusal is decided. When they, or the caller's visibility,
  cannot be read, every entry of a non-admin is `{status}`; when the names cannot be read
  an admin's are `{id, status, end_time}`; and the restore is refused all the same. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`restore_config_version`); `services/inventory/app/services/reservation_guard.py` (`find_blocking_reservations_for_device`); `services/common/herd_common/reservation_names.py` (`name_blocking_reservations`, `may_see_reservation`) \
  Pinned by: `services/inventory/tests/test_device_config_restore_reservation_guard.py` (`test_restore_blocked_by_active_reservation_of_another_user`, `test_restore_allowed_when_caller_owns_the_blocking_reservation`, `test_restore_blocked_mixed_owned_and_unowned_reservations_lists_only_others`, `test_restore_proceeds_and_calls_the_guard_when_no_blocking_reservations`, `test_find_blocking_reservations_filters_non_blocking_statuses`, `test_an_admins_restore_refusal_names_every_blocking_reservation`, `test_a_grant_holder_reads_only_the_reservations_the_calendar_shows_them`, `test_a_grant_holder_who_sees_no_device_reads_statuses_only`, `test_a_grant_holder_who_sees_every_device_reads_both_names`, `test_a_grant_holder_whose_visibility_cannot_be_read_is_told_no_name`, `test_a_grant_holder_reads_statuses_only_when_no_name_can_be_read`, `test_a_failed_name_read_leaves_an_admins_refusal_as_it_was`); `tests/integration/test_restore_refusals_name_reservations.py` (`test_a_refusal_names_only_the_bookings_the_reader_may_see`)
- **CFG-VER-13.** The restore guard fails closed with 503: a transport error is
  `reservations service unreachable while checking active reservations`, a non-200
  `reservations service returned an error while checking active reservations`, and a
  body that `read_json_body` refuses (nested past the decoder's recursion limit included)
  or that is not a JSON list of objects with a UUID `id` and a string `status` each
  (issue #2032)
  `reservations service returned an unparseable body while checking active reservations`. \
  Enforced in: `services/inventory/app/services/reservation_guard.py` (`find_blocking_reservations_for_device`) \
  Pinned by: `services/inventory/tests/test_device_config_restore_reservation_guard.py` (`test_restore_blocked_by_reservation_upstream_unreachable_503`, `test_find_blocking_reservations_transport_error_raises_503`, `test_find_blocking_reservations_non_200_raises_503`, `test_find_blocking_reservations_unparseable_body_raises_503`); `services/inventory/tests/test_refusal_wording.py` (`test_restore_answers_503_naming_how_reservations_failed`); `services/inventory/tests/test_peer_body_reads.py` (`test_a_device_delete_and_a_restore_answer_503_on_an_unusable_reservations_body`)
- **CFG-VER-14.** The internal latest-version read answers the device's highest
  version number with its config, which is not necessarily the applied one; an unknown
  device is 404 `Device not found` and a device with no versions 404
  `No config versions for device`. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`get_latest_config_version_internal`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_latest_internal_returns_highest_version`, `test_latest_internal_bad_token`, `test_latest_internal_missing_token`, `test_latest_internal_no_versions_404`, `test_latest_internal_unknown_device_404`, `test_versions_are_numbered_listed_and_read_per_device`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`)
- **CFG-VER-15.** No route deletes or edits a version; deleting the device deletes its
  versions and its apply jobs through the foreign keys. \
  Enforced in: `services/inventory/app/models/device_config_version.py` (`DeviceConfigVersion`); `services/inventory/app/models/device_config_apply_job.py` (`DeviceConfigApplyJob`) \
  Pinned by: `services/inventory/tests/test_device_config_write_rules.py` (`test_no_route_deletes_or_edits_a_config_version`, `test_version_cannot_be_deleted_or_edited_over_http`, `test_deleting_a_device_deletes_its_versions_and_apply_jobs`)

- **CFG-VER-16.** A config version that commits, by a create or a restore (the
  assistant's `propose_config_change` posts to the create route, so it is a create),
  commits with exactly one `device.activity` outbox row (issue #1945): subject
  `herd.inventory.activity`, the shared contract's payload (`herd_common.activity`):
  the device, `reservation_id` null (reservations attributes it by device and time,
  `reservations.md` RES-ACTIVITY-3), kind `config_version`, and `occurred_at`, which is
  the version's `created_at`, both from one clock read per allocation attempt. Never
  the configuration, its description, or who wrote it. Each attempt of CFG-VER-5
  stages its own row before its commit, and staging comes before the version joins
  the session, so on PostgreSQL the staging's `pg_notify` statement cannot flush the
  version early and a collision is still raised at the commit and retried; the
  rollback after a collision discards the attempt's row with the version, so a version
  committed at a later attempt has one row, not one per attempt. A refused write, a
  403, 404, 409 (the restore guard or the allocation cap), or 422, before or inside the
  retry, leaves none. A version whose device another request deletes between the
  commit and the read-back (CFG-VER-5's 404) has committed, and its row stays. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`_commit_new_version`); `services/inventory/app/services/activity_events.py` (`stage_config_version_activity`, `CONFIG_VERSION_ACTIVITY_SUBJECT`); `services/inventory/app/models/outbox.py` (`OutboxEvent`); `services/common/herd_common/activity.py` (`build_activity_event`) \
  Pinned by: `services/inventory/tests/test_config_version_activity.py` (`test_a_create_commits_with_exactly_one_event_at_the_versions_instant`, `test_a_restore_commits_with_exactly_one_event_of_its_own`, `test_a_retried_allocation_commits_one_event_not_one_per_attempt`, `test_a_collision_is_retried_when_the_staging_runs_a_statement`, `test_a_refused_write_stages_no_event`, `test_every_committed_version_has_one_event_after_any_mix_of_writes`, `test_the_payload_holds_no_configuration_text_description_or_author`, `test_the_helper_stages_in_the_callers_transaction_and_commits_nothing`, `test_the_helper_refuses_a_time_without_an_offset`); `services/inventory/tests/test_config_apply_races_live_pg.py` (`test_concurrent_creates_each_commit_with_exactly_one_activity_event`)
- **CFG-VER-17.** The list answers, on every page whatever `skip` and `limit`, the
  device's `current_config_version_id`: the version the last successful real apply
  pushed (CFG-APPLY-6), or null when no version was ever applied, a device with no
  versions included; never the newest version as such (issue #2070). It is read from
  the device row the list loads, and answered only past the visibility check of
  CFG-AUTH-5, so a non-admin who may not see the device gets the list's 404 and no
  pointer. The assistant's `get_device_current_config` and `list_device_config_history`
  (`ai-features.md`, AI-TOOL-5 and AI-TOOL-6) and the device page's Current mark
  (CFG-UI-8) read it here. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`list_config_versions`); `services/inventory/app/schemas/device_config.py` (`PaginatedDeviceConfigVersions`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_the_listing_answers_null_while_no_version_was_ever_applied`, `test_the_listing_answers_null_for_a_device_with_no_versions`, `test_the_listing_names_the_applied_version_not_the_newest`, `test_a_failed_apply_leaves_the_listed_pointer_where_it_was`, `test_a_scheduled_dry_run_never_moves_the_listed_pointer`, `test_a_user_who_cannot_see_the_device_gets_no_pointer`)

**Out of scope.** What a Layer 3 switch's latest version means for routing (ADR 0014;
`provisioning-and-wiring.md` WIRE-L3-4, `topology.md` TOPO-L3-7). The device delete
guard (`inventory.md`, INV-DEL-1 to INV-DEL-9), which shares the restore guard's lookup
(INV-DEL-6).

### 8.3 Config schemas: the registry and driver-published schemas

**What it does.** Every configuration HERD stores or pushes is checked first. A driver
may describe the configuration it accepts; when it does not, HERD's own schema for the
device's kind of driver applies.

**Surfaces.** `services/common/herd_common/device_config.py`;
`services/inventory/app/services/published_schema.py`; the schema extraction in
`services/execution/app/services/driver_loader.py`; `GET /drivers/{id}/config-schema` on
both services.

**Rules.**

- **CFG-SCHEMA-1.** The registry holds a schema for `Management` (`vlan` 1 to 4094,
  `ip`, `hostname`, `description`), `Layer 2 Switch` (`vlan_assignments` mapping names
  to VLANs 1 to 4094, `description`), and `Layer 3 Switch` (`interfaces`,
  `virtual_routers`, `routes`, `description`), each refusing unknown keys. \
  Enforced in: `services/common/herd_common/device_config.py` (`CONFIG_SCHEMAS`) \
  Pinned by: `services/common/tests/test_device_config.py` (`test_registry_covers_the_three_known_connection_types`, `test_every_schema_rejects_additional_properties`, `test_management_valid_config_passes`, `test_management_vlan_out_of_range_fails`, `test_layer2_valid_vlan_assignments_pass`, `test_layer3_full_valid_config_passes`, `test_layer3_interface_accepts_kind_and_port`, `test_layer3_route_requires_destination_and_interface`)
- **CFG-SCHEMA-2.** An empty or missing config passes without any check, on every
  connection type and against either kind of schema. \
  Enforced in: `services/common/herd_common/device_config.py` (`validate_device_config`, `validate_device_config_with_schema`) \
  Pinned by: `services/common/tests/test_device_config.py` (`test_empty_config_is_always_a_noop`, `test_with_published_schema_empty_is_noop`)
- **CFG-SCHEMA-3.** Against the registry, a non-empty config with no connection type,
  or with one the registry does not hold (`Layer 1 Switch`, `Hypervisor`, any other
  string), is refused. \
  Enforced in: `services/common/herd_common/device_config.py` (`validate_device_config`) \
  Pinned by: `services/common/tests/test_device_config.py` (`test_missing_connection_type_with_config_is_rejected`, `test_unknown_connection_type_with_config_is_rejected`)
- **CFG-SCHEMA-4.** A refusal reads
  `device '<name>': config failed schema validation at <path>: <rule>` (`device:`
  without a name), for the schema library's best match: `<path>` is where the config
  is wrong (`commands[0]`, `interfaces[2].zone`, `vlan_assignments['ge-0/0/1']`, or
  `the top level`) and `<rule>` is the failed keyword in fixed words
  (`must be at most 512 characters long`, `must be of type string`,
  `needs the field 'name'`, `does not allow the field 'bogus'`). The text holds no
  value taken from the config, and the error is raised with no cause or context, so a
  logged traceback cannot carry the library's own message, which quotes the value. \
  Enforced in: `services/common/herd_common/device_config.py` (`validate_device_config`, `validate_device_config_with_schema`, `_refusal`, `schema_error_text`) \
  Pinned by: `services/common/tests/test_device_config.py` (`test_role_prefixes_error_message_when_provided`, `test_no_role_uses_bare_device_prefix`, `test_with_published_schema_rejects_with_role_prefix`, `test_schema_failure_does_not_chain_the_validation_error`); `services/common/tests/test_device_config_refusal_text.py` (`test_every_validator_keyword_has_a_case`, `test_refusal_names_path_and_rule_never_the_value`, `test_frr_schema_refusal_never_quotes_a_line`, `test_registry_refusal_never_quotes_a_value`, `test_no_role_keeps_the_bare_device_prefix`, `test_refusal_carries_no_jsonschema_error`, `test_deep_path_through_arrays_and_objects`, `test_every_error_in_a_combinator_context_renders_without_its_value`)
- **CFG-SCHEMA-5.** A published schema is used only after cleaning: it must be a JSON
  object within the structural bounds of CFG-SCHEMA-16 (checked first), any `$ref`
  that is not a local `#` pointer rejects it whole, every `$id`,
  `$anchor`, `$dynamicAnchor`, `$dynamicRef`, and `$schema` key is removed, and the
  result must be a valid draft 2020-12 schema. Cleaning goes by position: it acts in
  every schema the library can enter, which is the root, each subschema of a keyword
  that holds one, a list of them, or an object of them (the keywords the `referencing`
  library walks as draft 2020-12 subresources), and each value a `$ref` of one of those
  points at, wherever it sits (under `$defs` or a key HERD does not know), and so on
  from there; a key that is a property name (a property called `$id` or `$ref`) and a
  value that is data (`const`, `enum`, `default`, `examples`) are kept as they are.
  Every pattern of those schemas is then compiled with RE2 (CFG-SCHEMA-15), and only
  after that is the validity check run, which tests every pattern it reads (also under
  `dependencies`, which the judgment never enters) with RE2, never with Python's `re`:
  a pattern RE2 refuses, wherever either reads it, is refused as outside the supported
  syntax, and a pattern only Python's `re` refuses is read with RE2's meaning
  (`a{4294967296}`, a count too large to hold, is literal text to RE2). The check
  reads a copy in which every array the draft 2020-12 meta-schema requires to hold
  distinct strings (the value of `type` and of `required`, and each member value of
  `dependentRequired` and of `dependencies` that is an array, in every schema the
  check reads) and that holds an item other than a string is `[null]`, which the
  meta-schema refuses at the same keyword; so the check answers as it would answer
  the schema itself without comparing that array's items, and the schema kept is the
  cleaned one. A schema that cannot be read at all is unusable for every config: one
  whose cleaning or validity check raises anything but the library's own refusal
  (`published schema could not be read (<ClassName>)`). A schema the schema library cannot judge a
  config with is unusable for that config: one whose `$ref`s recurse without end (a
  `$ref` to `#` at the top or under `allOf`, `anyOf`, `oneOf`, `not`, `if`, `then`,
  `else`, or `dependentSchemas`, a `$defs` cycle) or through a chain long enough to
  pass the interpreter's recursion limit, one whose `$ref` the library cannot follow (a
  missing target, an anchor, which cleaning removed, a malformed pointer) or lands on a
  list, a string, a number, or null, and one whose `multipleOf` the library cannot
  divide a config's number by. Each raises `PublishedSchemaError`, and every caller
  then validates against the registry instead. This fallback is decided PER CONFIG:
  the library runs only the parts of the schema a config reaches, so one published
  schema can judge one config and be unusable for another (a `$ref` to a missing
  target under a property is never followed for a config without that property), and a
  config that reaches a broken part is judged by the registry, the schema that judges
  every config of a driver publishing none (ADR 0002). That is the accepted behavior.
  So the validator either judges the config or raises `PublishedSchemaError`, with one
  exception: for a config nested deeper than 63 levels (`JSON_OBJECT_MAX_DEPTH`, the
  bound of CFG-VER-3 and CFG-EXEC-18; only a retry of a run stored before that bound
  can bring one, since a retry is not bounded there), a `RecursionError` while judging
  it is re-raised unchanged, whatever caused it, a cyclic schema included. Within the
  bound a `RecursionError` is read as the schema's: a self-referencing schema judges as
  it always did (`properties` holding a `$ref` to `#` judges a config 63 levels deep),
  while a schema with a long `$ref` chain at every level of the config can pass the
  limit on a config within the bound, which then falls back. The error's text is fixed:
  `published schema is not a JSON object`,
  `published schema uses a non-local $ref; remote references are forbidden`,
  `published schema is not a valid JSON Schema (draft 2020-12)`,
  `published schema could not be read (<ClassName>)`,
  `published schema could not judge the config (<ClassName>)`, each class the one
  that was raised, or one of the texts of CFG-SCHEMA-15 and CFG-SCHEMA-16; it holds nothing the driver
  wrote and has no cause or context, and both callers log it in one WARNING, after
  which the registry validation runs outside the handling of that error, so a
  registry refusal carries no context either. No schema causes a fetch: the library
  judges with a registry that retrieves nothing, so a `$ref` the schema does not hold
  is one the library cannot follow. Before issue #1923 a cyclic `$ref` made inventory's create and restore answer 500 and every `configure` on
  the driver end `FAILED` with `execution failed: RecursionError` (an uncompilable
  pattern the same with `OverflowError`), and the error's text
  quoted the refused `$ref` or the library's message about the schema. \
  Enforced in: `services/common/herd_common/device_config.py` (`_sanitize_published_schema`, `_clean_published_schema`, `_is_local_ref`, `_published_best_match`, `validate_device_config_with_schema`); `services/common/herd_common/json_depth.py` (`nested_deeper_than`); `services/inventory/app/routers/device_configs.py` (`_validate_config_for_device`); `services/execution/app/services/execution_service.py` (`run_driver_action`) \
  Pinned by: `services/common/tests/test_device_config.py` (`test_published_schema_with_remote_ref_is_rejected`, `test_published_schema_local_ref_is_allowed`, `test_published_schema_id_is_stripped`, `test_published_schema_invalid_schema_is_rejected`); `services/common/tests/test_published_schema_budget.py` (`test_a_property_named_like_a_keyword_is_kept_and_judged`, `test_keywords_inside_data_are_kept_as_data`, `test_the_subschema_keywords_are_the_ones_referencing_walks`, `test_a_remote_ref_in_every_subschema_position_is_refused`, `test_a_base_uri_keyword_in_every_subschema_position_is_dropped`, `test_a_ref_target_outside_the_subschema_positions_is_cleaned_as_a_schema`, `test_a_pointer_is_read_the_way_the_referencing_library_reads_it`, `test_judging_retrieves_nothing_even_for_a_ref_cleaning_never_saw`); `services/common/tests/test_published_schema_unusable.py` (`test_a_cyclic_published_schema_is_unusable`, `test_every_other_schema_that_recurses_without_the_config_is_unusable`, `test_an_acyclic_chain_the_library_can_follow_is_judged`, `test_a_self_reference_under_properties_still_judges_both_ways`, `test_a_self_reference_judges_a_config_at_the_bound`, `test_a_config_past_the_bound_keeps_its_recursion_error_against_a_healthy_schema`, `test_the_bound_decides_whose_recursion_it_is_on_both_sides`, `test_a_ref_the_library_cannot_follow_is_unusable`, `test_a_number_the_library_cannot_divide_is_an_unusable_schema`, `test_a_pattern_only_python_re_refuses_is_read_and_judged_with_re2`, `test_the_fallback_is_decided_per_config`, `test_a_pointer_to_a_boolean_schema_is_followed`, `test_a_remote_ref_is_refused_with_fixed_text_and_nothing_is_fetched`, `test_judging_a_local_ref_fetches_nothing`, `test_an_invalid_schema_is_refused_with_fixed_text`, `test_an_unknown_dialect_is_stripped_and_the_schema_judges`, `test_a_schema_that_is_not_an_object_is_refused_with_fixed_text`); `services/inventory/tests/test_device_configs.py` (`test_create_unsafe_published_schema_falls_back_to_registry`, `test_create_with_an_unjudgeable_published_schema_is_judged_by_the_registry`, `test_restore_with_a_cyclic_published_schema_is_judged_by_the_registry`, `test_a_self_referencing_published_schema_judges_a_config_at_the_bound`, `test_the_published_schema_fallback_is_decided_per_config`); `services/execution/tests/test_execution_service_edges.py` (`test_configure_unsafe_published_schema_falls_back_to_registry`); `services/execution/tests/test_config_schema_unjudgeable.py` (`test_a_configure_on_an_unjudgeable_published_schema_is_judged_by_the_registry`, `test_a_configure_on_a_self_referencing_published_schema_is_judged_by_it`, `test_the_registry_judges_a_fallback_outside_the_published_schema_error`); `tests/integration/test_unjudgeable_published_schema.py` (`test_an_unusable_published_schema_is_answered_by_the_registry`)
- **CFG-SCHEMA-6.** A usable published schema replaces the registry entirely: it can
  accept a config the registry refuses and refuse one the registry accepts. \
  Enforced in: `services/common/herd_common/device_config.py` (`validate_device_config_with_schema`) \
  Pinned by: `services/common/tests/test_device_config.py` (`test_with_published_schema_overrides_registry`); `services/inventory/tests/test_device_configs.py` (`test_create_uses_published_schema_accept`, `test_create_published_schema_overrides_registry_reject`); `services/execution/tests/test_execution_service_edges.py` (`test_configure_accepts_commands_when_driver_publishes_schema`)
- **CFG-SCHEMA-7.** Inventory reads a driver's published schema from execution's
  internal config-schema route (CFG-SCHEMA-10) with the driver's SHA256, file name, and
  connection type and a 10 second timeout, and fails open: a transport error, a non-200,
  a body `read_json_body` refuses, `has_schema` false or not a boolean, or a
  non-object `schema` all mean no published schema, and the registry applies. \
  Enforced in: `services/inventory/app/services/published_schema.py` (`_fetch_published_schema`, `published_schema_for_device`) \
  Pinned by: `services/inventory/tests/test_published_schema.py` (`test_valid_200_parses_and_returns_schema`, `test_200_malformed_body_falls_back_to_none`, `test_200_has_schema_false_falls_back_to_none`, `test_non_200_falls_back_to_none_with_warning`, `test_transport_error_falls_back_to_none`, `test_published_schema_for_device_returns_none_when_no_driver`, `test_200_body_not_an_object_falls_back_to_none`); `services/inventory/tests/test_device_configs.py` (`test_create_falls_back_to_registry_when_no_published_schema`, `test_create_fails_open_to_registry_when_execution_unreachable`); `services/inventory/tests/test_peer_body_reads.py` (`test_an_unusable_schema_answer_falls_back_to_the_registry`)
- **CFG-SCHEMA-8.** Inventory keeps each answer in process for 30 seconds, keyed by
  driver id and SHA256, so replacing a driver's file never serves the old schema. It
  keeps at most 256 answers: each store first drops the expired ones, then the oldest
  while 256 are kept, and storing an answer again makes it the newest. \
  Enforced in: `services/inventory/app/services/published_schema.py` (`_fetch_published_schema`, `_remember`, `_MEMO_TTL_SECONDS`, `_MEMO_MAX_ENTRIES`) \
  Pinned by: `services/inventory/tests/test_published_schema.py` (`test_memo_hit_within_ttl_skips_second_http_call`, `test_memo_is_keyed_per_driver_sha256`, `test_invalidate_memo_forces_a_fresh_fetch`, `test_the_memo_holds_at_most_256_answers_dropping_the_oldest`, `test_a_store_drops_the_expired_answers`, `test_storing_an_answer_again_makes_it_the_newest`)
- **CFG-SCHEMA-9.** `GET /drivers/{id}/config-schema` (inventory, any signed-in user)
  answers `{driver_id, connection_type, schema, source}`: the published schema as the
  driver returned it with `source` `driver`, else the registry entry with `source`
  `registry`, else `schema` null with `source` `none`; an unknown driver is 404
  `Driver package not found`. \
  Enforced in: `services/inventory/app/routers/drivers.py` (`get_driver_config_schema_proxy`); `services/inventory/app/services/published_schema.py` (`published_schema_for_driver`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_config_schema_proxy_returns_published`, `test_config_schema_proxy_falls_back_to_registry`, `test_config_schema_proxy_unknown_driver_404`)
- **CFG-SCHEMA-10.** Execution's internal config-schema route loads the driver (a cache
  hit for a known SHA256) and answers the cached schema with `has_schema` true and
  `source` `driver`, or `has_schema` false, `schema` null, `source` `none`; a load that
  fails with `DriverPackageError`, `ValueError`, or `RuntimeError` answers the same
  `has_schema` false with 200, and so does a stored schema nested deeper than 64 levels
  (CFG-SCHEMA-14). \
  Enforced in: `services/execution/app/routers/executions.py` (`get_driver_config_schema_endpoint`) \
  Pinned by: `services/execution/tests/test_config_schema_endpoint.py` (`test_config_schema_requires_internal_token`, `test_config_schema_returns_published_schema`, `test_config_schema_no_published_schema`, `test_config_schema_fail_open_on_load_error`)
- **CFG-SCHEMA-11.** At load, execution reads `Driver.config_schema()` in the sandbox
  through the `__config_schema__` action, on the class without instantiating it and
  under the status timeout; no such method, a raise, a timeout, a non-object answer, or
  an object nested deeper than 64 levels (CFG-SCHEMA-14) stores no schema, and the load
  still succeeds. The extraction (and the optional
  `pip install` before it) runs on a worker thread, never on the event loop (issue
  #1498). A load cancelled while the worker runs leaves the attempt's directory to the
  worker, which removes it when it finishes; a load cancelled before the worker starts,
  or whose extraction raises, removes it at once, and the exception reaches the caller
  unchanged. \
  Enforced in: `services/execution/app/services/driver_loader.py` (`extract_config_schema_json`, `_SchemaExtraction`, `load_driver`); `services/execution/app/services/driver_sandbox.py` (`extract_config_schema`); `services/execution/app/services/_runner.py` (`main`) \
  Pinned by: `services/execution/tests/test_config_schema_extraction.py` (`test_extract_valid_schema_from_fixture`, `test_extract_no_schema_from_fixture`, `test_extract_schema_returning_non_dict`, `test_extract_schema_that_raises_is_failed_run`, `test_extract_does_not_instantiate_credential_dependent_init`, `test_extract_schema_timeout_surfaces_as_failed_run`); `services/execution/tests/test_driver_loader_load.py` (`test_load_driver_persists_published_config_schema`, `test_load_driver_no_schema_leaves_column_null`, `test_load_driver_broken_config_schema_loads_and_stores_null`); `services/execution/tests/test_driver_load_off_loop.py` (`test_load_driver_keeps_the_event_loop_running_during_schema_extraction`, `test_cancel_while_the_worker_runs_removes_the_directory_after_the_worker`, `test_cancel_while_queued_removes_the_directory_and_never_runs_the_extraction`, `test_an_extraction_that_raises_removes_the_directory_and_reraises`, `test_handoff_completed_unabandoned_keeps_the_directory`, `test_handoff_abandon_after_the_worker_finished_removes_the_directory`, `test_handoff_abandon_before_the_worker_starts_removes_it_and_skips_the_extraction`, `test_handoff_abandon_while_the_worker_runs_leaves_removal_to_the_worker`, `test_handoff_worker_exception_still_marks_it_done`, `test_abandon_between_runs_check_and_start_waits_for_the_lock`)
- **CFG-SCHEMA-12.** Execution validates a `configure` call's keyword arguments after
  the driver load, so the schema of the SHA256 being run applies, with the same
  fallback to the registry. \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`); `services/execution/app/services/driver_loader.py` (`get_driver_config_schema`) \
  Pinned by: `services/execution/tests/test_execution_service_edges.py` (`test_configure_validation_runs_after_load_driver`, `test_configure_registry_fallback_when_no_published_schema`)
- **CFG-SCHEMA-13.** A refusal names, besides the path and the keyword, only the
  schema's numbers (bounds and counts), JSON type names, and field names. A field name
  taken from the config (the path, or a field `additionalProperties` refuses) is masked
  as CFG-EXEC-8 masks a string, cut to 64 characters, and quoted with `repr` (so a
  control character or a lone surrogate is written as its escape) unless it is a plain
  identifier, which is written bare; a path part that is a credential keyword token,
  wherever it sits, is written quoted (`at ['password']: ...`,
  `at bgp['auth_password']: ...`), because bare (`bgp.auth_password: ...`) it reads to
  CFG-EXEC-8's line rule as a credential; the test is the mask's own `is_keyword_token`,
  so the two cannot drift (issue #1464). A field name the schema defines (`required`,
  `dependentRequired`) is shown in full from the registry; from a driver-published
  schema only when it is a plain name of at most 64 characters (a letter or `_`, then
  letters, digits, `_`, `-`, or `.`), and otherwise counted (`needs a required field`,
  `needs the field 'address' and 2 other required fields`, `a field needs ...`). A
  schema's free text (an `enum` or `const` value, a `pattern`) is quoted only from the
  registry, at most ten scalar values or a pattern of at most 128 characters; a
  driver-published schema's free text is never quoted
  (`must be one of the values the schema allows`, `must match the schema's pattern`).
  The `format` keyword is not enforced: neither validator is built with a format
  checker, so no refusal names a format today; the rule text for it
  (`must be a valid <format>`) is there for when one is. The refusal's text is a
  prefix (`device` or `device '<name>'`, the name quoted with `repr`) and a reason,
  kept apart on the error (`prefix`, `reason`); the reason's rule words never use a
  credential keyword, so CFG-EXEC-10's mask, which covers the reason only, leaves a
  clean refusal unchanged, and no device name changes it. \
  Enforced in: `services/common/herd_common/device_config.py` (`ConfigValidationError`, `schema_error_text`, `_rule_text`, `_schema_names_text`, `_is_schema_name`, `_path_text`, `_name_text`); `services/common/herd_common/config_redaction.py` (`is_keyword_token`) \
  Pinned by: `services/common/tests/test_device_config_refusal_text.py` (`test_refusal_names_path_and_rule_never_the_value`, `test_a_keyword_path_part_is_quoted_wherever_it_sits`, `test_published_schema_free_text_is_not_quoted`, `test_schema_values_are_shown_when_the_caller_allows_them`, `test_a_long_or_structured_schema_value_is_never_quoted`, `test_format_rule_names_the_format_only`, `test_plain_key_is_written_bare_and_other_keys_are_quoted`, `test_a_key_that_reads_like_a_credential_line_is_masked`, `test_a_long_key_is_cut`, `test_a_key_with_a_control_character_or_lone_surrogate_is_escaped`, `test_a_path_deeper_than_the_cap_is_cut`, `test_refusal_words_survive_the_stored_error_mask_unchanged`, `test_published_schema_names_are_shown_only_when_plain`, `test_registry_path_shows_every_required_name`, `test_the_prefix_holds_the_device_name_and_the_reason_the_rest`, `test_the_non_schema_refusals_split_the_same_way`); `services/common/tests/test_config_redaction.py` (`test_is_keyword_token_is_the_line_rules_token`)
- **CFG-SCHEMA-14.** A published schema nests at most 64 levels
  (`CONFIG_SCHEMA_MAX_DEPTH`, the schema itself level 1), the bound the package
  validation report shows a published schema to (`REPORT_MAX_DEPTH`, CFG-VAL-9), so a
  schema that report shows as present is the one a load captures. At load, a deeper
  schema is treated as one that is not an object: no schema is stored, the load
  succeeds, and one WARNING `Driver <id> published a config schema nested deeper than
  64 levels; stored no schema` is logged with `action` `driver_config_schema_too_deep`
  and `driver_id`. A cache row captured before the bound can hold a deeper schema, and a
  row can hold one too deep for the JSON reader itself (which raises `RecursionError`): the one
  reader, `get_driver_config_schema`, reads either as no schema with one WARNING
  `Driver <id> has a stored config schema nested deeper than 64 levels; read as no
  schema` (`action` `stored_driver_config_schema_too_deep`, `driver_id`) and leaves the
  row as it is, so the internal config-schema route answers `has_schema` false
  (CFG-SCHEMA-10) and a configure validates against the registry (CFG-SCHEMA-12).
  Neither record carries the schema. The deepest schema HERD ships nests 7 levels (the
  `Layer 3 Switch` registry entry). Before issue #1905 the route answered 500 for a
  stored schema nested 255 levels or more, which the serializer of its answer refuses. \
  Enforced in: `services/execution/app/services/driver_loader.py` (`CONFIG_SCHEMA_MAX_DEPTH`, `extract_config_schema_json`, `get_driver_config_schema`); `services/common/herd_common/json_depth.py` (`nested_deeper_than`) \
  Pinned by: `services/execution/tests/test_config_schema_depth.py` (`test_the_capture_bound_is_the_bound_the_validation_report_shows_a_schema_to`, `test_a_schema_at_the_bound_is_captured_whole`, `test_a_schema_past_the_bound_is_not_captured_and_logs_one_warning`, `test_the_reader_answers_a_stored_schema_at_the_bound_whole`, `test_the_reader_answers_a_stored_schema_past_the_bound_as_none_with_one_warning`, `test_the_route_answers_a_stored_schema_at_the_bound`, `test_the_route_answers_a_stored_schema_past_the_bound_as_no_schema`, `test_a_load_through_the_real_sandbox_captures_a_schema_only_within_the_bound`, `test_a_configure_on_a_driver_whose_stored_schema_is_too_deep_is_judged_by_the_registry`); `tests/integration/test_deep_values.py` (`test_a_driver_publishing_a_schema_past_the_bound_is_answered_the_registry`)
- **CFG-SCHEMA-15.** One call of `validate_device_config_with_schema` with a published
  schema is a read of the schema, a judgment of the config, the release of the errors
  the judgment made, and the refusal text, and each is bounded in processor time and
  in memory, for every schema the read accepts and every config the routes accept.
  The read is bounded by the structural bounds of CFG-SCHEMA-16, by one count of the
  RE2 instructions of every pattern it compiles (below), and by its own ceiling,
  `PUBLISHED_SCHEMA_READ_CPU_SECONDS` (1 second) of the processor time of its thread:
  it reads that clock after cleaning the schema, after each pattern it compiles, and
  after the schema check, and at the first reading past the ceiling the schema is
  unusable for every config with `published schema could not be read within 1000
  milliseconds of processor time` (a step that fails on its own answers with its own
  text); it is done once per schema text, a refusal included (memoized,
  CFG-SCHEMA-16), so a text read again after the memo has dropped it is read, and
  timed, again. The library's check of the schema against the draft 2020-12
  meta-schemas runs once per read, after the cleaning and the compiles: the read's
  clock is read before it and, when it passes, after it, and inside it only after each pattern it
  compiles that the read had not compiled already (a reading there past the ceiling
  ends the check and the read with the ceiling's text); between two of those
  readings the check is not
  interrupted, and its work is bounded by the structural bounds of CFG-SCHEMA-16 (the
  JSON text, objects, values, array, string, nesting, and pattern bounds). The
  judgment is held by three lines: the structural bounds, so every keyword value, pattern,
  reference, number, and string in the schema is small; a count of its work in steps
  that stops at `PUBLISHED_SCHEMA_STEP_BUDGET` (400,000 steps), in which every pattern
  match is priced before it runs and one priced over `PATTERN_MATCH_STEP_CAP` (32,768
  steps) ends the judgment without running, and in which the errors it makes are
  counted and it stops past `PUBLISHED_SCHEMA_MAX_ERRORS` (16,384 errors); and,
  whatever the count, a read of the processor time of its own thread every 256 steps
  that stops it once `PUBLISHED_SCHEMA_CPU_SECONDS` (2 seconds) have passed since it
  began, also read, counting no step, after each pattern's first use in the judgment
  (which compiles it again when the compiled-pattern cache has dropped it) and in the
  judgment's walks over a config value: every 256 `true` subschemas entered; every 256
  entries of a loop over members; every 4,096 values and keys of a value being
  weighed; and, for `uniqueItems`, every 4,096 members walked while it orders lists (an
  object in one being one member) or compares two items, and every 4,096 units of work
  while it compares items that do not sort (a comparison being the weight of the later
  item). Either clock is read only between
  pieces of work, so it cannot stop one already running: the judgment ends by its
  ceiling plus the longest stretch between two of its readings, and the read by the
  work before its first reading plus its ceiling plus the longest stretch between two
  of its readings plus the work after its last. A config that
  needs more than the budget, either cap, or the ceiling makes the schema unusable for
  that config (CFG-SCHEMA-5's per-config rule), with
  `published schema could not judge the config within 400000 steps`,
  `published schema could not judge the config within 32768 steps for one pattern
  match`, `published schema could not judge the config within 16384 errors`, or
  `published schema could not judge the config within 2000 milliseconds of
  processor time`, and the registry judges it, within the same bounds (CFG-SCHEMA-17).
  The step count is deterministic (the
  same schema and config spend the same steps on any host): entering a subschema
  costs 1 step, wherever the library enters one, `true` none and `false` 1, whose
  error has a fixed message; every keyword the library evaluates costs 1 step plus 1
  per entry of its value and of the config value it judges when either is a list or
  an object (`const`, `enum`, and `dependentRequired` the weight of their value
  instead, and `uniqueItems: true` the list's length times its weight, before its
  comparisons run); a `$ref` costs
  1 step, plus 1 per 64 characters of the reference, plus 1 per pointer segment once
  percent-decoded (`%2F` separates segments too), plus 1 per 128 of the segment count
  squared, where the validator follows it and where the `unevaluated*` walks do; every
  error costs 1 step each time it passes a keyword on its way up, and where a keyword
  makes it, the weight of the config value it judged plus the weight of the keyword's
  value in the schema, and where `properties`, `patternProperties`, or
  `additionalProperties` passes it up from a member of the config object, 1 more per
  64 characters of that member's key; each pattern match costs 4 steps plus 1 per 256
  units, a match being (1 + the text's UTF-8 bytes) times the pattern's RE2 program
  size units, so an empty text still pays for its program; and the
  `unevaluatedProperties` and `unevaluatedItems` walks cost 1 step per schema they
  visit plus the entries they iterate there, `prefixItems` included. A value's weight
  is 1 per JSON value in it, plus 1 per 64 characters of each string and each object
  key in it, plus, for each integer, 1 per 256 bits and 1 per 1,048,576 of its bit
  length squared (a message writes an integer in decimal). Each error's message and
  arguments are dropped as the error is counted, so a judgment keeps its error
  objects, at most 16,384, and no written-out config value. The errors counted
  toward that cap are every error a keyword makes, every `false` subschema's, and
  every error `contains` yields (its `minContains` and `maxContains` errors
  included), those the library drops at once included. Before the call returns or
  raises, the links between each `anyOf` or `oneOf` error and the errors it holds are
  undone, the error the refusal text reads keeping its whole path, so nothing the
  judgment made is held after the call. Not counted in steps: the read; the scan
  of a schema's keys once per schema per judgment; compiling a pattern again in a
  judgment when the compiled-pattern cache has dropped it, at most once per pattern
  per judgment, a reading of the clock following; the message a keyword left to the
  library writes before its error is counted (one number of the config at most, or a
  part of the schema; the keywords of HERD's own write none); the
  release of the errors, at most 16,384; and the refusal text, which matches no
  pattern (the fields `additionalProperties` refused are carried on the judgment's
  error), shows at most 16 path parts and 10 field names, and masks each name it
  shows (CFG-SCHEMA-13) in time linear in the name. The bounds of one call follow
  from what holds, not from a price per step (the processor time of a step varies;
  the time bounds are the two ceilings): the read ends by the work before its first
  reading (the structural walk and the JSON text) plus its ceiling plus the longest
  stretch between two of its readings plus the work after its last (the cleaned text
  read back); the judgment ends by its ceiling plus the longest stretch between two
  of its readings; then come the release of the errors and the refusal text, which
  read no clock. Measured on 2026-12-11 on the development host (processor time of
  the calling thread, pinned to one core, quiet and with the other thread of that
  core busy, within the structural bounds; measurements with their conditions, not
  guarantees): the read's three parts outside its ceiling (the work before its first
  reading, its longest stretch, and the work after its last) together under 1
  second, stated at six times the most measured or more, so a read ends within 2
  seconds; and, each stated at one and a half times the most any measurement found or
  more, the judgment's longest stretch under 0.25 seconds, so a judgment ends within
  2.25 seconds, the release of up to 16,384 errors under 0.05 seconds, and the
  refusal text under 0.2 seconds; so one call ends within 4.5 seconds of processor
  time, the sum of these. Typical for
  the measured schemas, not bounds: the
  FRR management driver's largest config, 100 commands of 512 characters, costs 819
  steps (its refusal of 100 commands of 513 characters, 2,119); the registry's own
  schemas, judged the same way (CFG-SCHEMA-17), cost 35 steps (Management, every field
  at its
  longest), 3,020 (Layer 2, 200 assignments and a 500-character description), and
  4,778 (Layer 3, 50 interfaces and 50 routes with every field set), each on the
  config `test_the_stated_step_counts_of_the_driver_and_registry_schemas` holds;
  five vendor-style switch schemas of under 1 to 7 KB judged configs near the 256 KiB
  body (step counts, the same on any host): three judge their largest configs in
  227,617 to 308,571 steps, at least 1.29 times inside the budget, making at most
  3,834 errors, a command-list schema judges a 56 KB config in 247,966 steps and its
  configs past about 90 KB are judged by the registry, and so is the largest config
  (527,419 steps) of a schema choosing among interface kinds with `oneOf`. A long
  line is better bounded by `maxLength` than by a counted repetition. `const` and `enum`
  compare a config value with the library's `equal`, and an `enum` of the most items
  the values bound leaves is charged its weight, about 2,000 steps, each time it
  judges a value, before the comparison runs. Memory, measured and stated as the
  times above: one judgment's peak (the error objects it keeps) under 80 MiB, and none
  of those objects is held after the call; the compiled-pattern cache holds at most
  64 programs, each with up to 1 MiB of RE2's working memory (`_RE2_MAX_MEM`) plus
  the program itself; and the read memo holds at most 64 schema texts and their
  cleaned forms. Patterns of a published schema (`pattern` values,
  `patternProperties` names) are compiled with RE2 when the schema is read and matched
  with RE2, never with Python's `re`; the schema check compiles every pattern it reads
  with RE2 too, through the same count, so Python's `re` compiles no published
  pattern; the registry's own pattern stays on Python's `re` (CFG-SCHEMA-17). RE2 is
  asked only
  whether a pattern matches (no capture groups), each compiled program may use at
  most 1 MiB, and programs are held only in HERD's own cache of 64 (never in the RE2
  module's). A pattern RE2 cannot compile (a backreference, lookahead or lookbehind,
  an atomic group, a possessive quantifier, `\Z`, a `(?#...)` comment, a `\uXXXX`
  escape, a repetition count above 1000), wherever the judgment or the schema check
  reads it, makes the schema unusable for every config with `published schema uses a
  pattern outside the supported syntax`, and so do patterns that the read compiles,
  wherever they sit (the judgment's and the check's, also under `dependencies`),
  whose RE2 programs come to more than `PATTERN_INSTRUCTION_LIMIT` (20,000)
  instructions together, each distinct pattern counted once, with
  `published schema's patterns compile to more than 20000 instructions`; the read
  compiles no pattern after the one that passes the limit. A pattern under a key HERD
  does not know is data: nothing compiles it unless a `$ref` points at the schema
  holding it. RE2 takes some patterns Python's `re` refuses (`\p{Greek}`; a
  repetition count too large to hold, which RE2 reads as literal text), and where
  both engines accept a pattern, RE2's meaning applies, and it differs from Python's
  `re` and from the ECMA-262 regular expressions JSON Schema is written for: `$`
  matches only at the end of the text; `\d`, `\w`, and `\b` are ASCII only (as in
  ECMA-262, not as in Python's `re`); `\s` is only tab, newline, form feed, carriage
  return, and space (ECMA-262's and Python's also take the vertical tab, the no-break
  space, and the other Unicode spaces), so a negated class such as `\S` or `[^\s]`
  matches more text than in either; `[[:alnum:]]` is a POSIX class in RE2 and in
  Python's `re` a set of literal characters followed by a literal `]`; and `{,n}` is
  literal text in RE2 and a repetition in Python's `re`. A config string holding a
  lone surrogate cannot be matched by RE2, so the schema cannot judge that config
  (`... (UnicodeEncodeError)`). Which schemas a load stores is decided by
  CFG-SCHEMA-11, CFG-SCHEMA-14, and CFG-SCHEMA-16. \
  Enforced in: `services/common/herd_common/device_config.py` (`PUBLISHED_SCHEMA_STEP_BUDGET`, `PATTERN_INSTRUCTION_LIMIT`, `_MATCH_UNITS_PER_STEP`, `_RE2_OPTIONS`, `PUBLISHED_SCHEMA_CPU_SECONDS`, `PUBLISHED_SCHEMA_READ_CPU_SECONDS`, `READ_CEILING_TEXT`, `_read_cpu_clock`, `_read_published_uncached`, `_schema_to_check`, `_string_sets_not_of_strings`, `_STRING_SET_KEYWORDS`, `_STRING_SET_MAP_KEYWORDS`, `_release_check_errors`, `_CLOCK_CHECK_STEPS`, `_cpu_clock`, `_spend`, `_read_clock`, `_clocked`, `_enter_true`, `_equal`, `_order`, `_in_order`, `_unique`, `_WORK_PER_CLOCK_READ`, `_published_judgment`, `_published_best_match`, `_PublishedValidator`, `_false_error`, `_iter_errors`, `_descend`, `PATTERN_MATCH_STEP_CAP`, `_MATCH_BASE_STEPS`, `_counted_match`, `_weight`, `_errors_counted`, `PUBLISHED_SCHEMA_MAX_ERRORS`, `_made`, `_release_errors`, `_detached`, `_ref_steps`, `_ReadPatterns`, `_schema_check_formats`, `_RE2_PATTERN_CLASS`, `_published_pattern`, `_sanitize_published_schema`, `_FieldsRefused`, `_disallowed_keys`, `validate_device_config_with_schema`); `services/common/pyproject.toml` (`google-re2`, `jsonschema`) \
  Pinned by: `services/common/tests/test_published_schema_budget.py` (`test_the_budget_and_its_texts_are_the_documented_ones`, `test_a_schema_that_costs_exactly_the_budget_judges_and_one_step_more_is_unusable`, `test_the_judgment_stops_at_its_budget_on_both_sides`, `test_the_published_validator_refuses_to_run_outside_a_judgment`, `test_the_clock_is_read_every_256_steps`, `test_a_judgment_judges_until_the_clock_passes_the_ceiling_and_stops_after`, `test_a_judgment_past_the_ceiling_is_unusable_and_one_under_it_judges`, `test_a_judgment_making_the_most_errors_judges_and_one_more_is_unusable`, `test_the_cap_on_errors_ends_a_judgment_inside_its_budget`, `test_a_judgment_shorter_than_one_check_never_reads_the_clock_again`, `test_the_clock_is_read_after_each_patterns_first_use_in_a_judgment`, `test_a_judgment_stops_at_the_reading_after_a_compile_past_the_ceiling`, `test_a_schema_past_the_budget_for_one_config_still_judges_another`, `test_the_fan_out_family_costs_its_derived_step_count`, `test_the_fan_out_family_judges_below_the_budget_and_is_unusable_above_it`, `test_entering_a_false_subschema_costs_the_same_whatever_the_value`, `test_a_false_subschema_error_has_a_fixed_message_and_the_librarys_fields`, `test_entering_a_subschema_costs_one_step_and_true_none`, `test_a_ref_costs_its_pointer_segments_and_their_square`, `test_a_match_costs_steps_linear_in_the_text_and_the_program`, `test_the_match_charge_grows_with_the_program_on_the_same_text`, `test_a_match_is_charged_by_the_texts_utf8_bytes`, `test_a_match_costs_at_least_four_steps`, `test_an_empty_text_pays_for_the_program`, `test_capture_groups_add_nothing_to_a_program`, `test_a_repeated_group_judges_long_texts_both_ways`, `test_a_match_priced_at_the_cap_runs_and_one_priced_above_it_ends_the_judgment`, `test_a_match_is_charged_before_it_runs`, `test_realistic_patterns_stay_far_under_the_cap`, `test_every_pattern_keyword_matches_with_re2_and_never_with_python_re`, `test_no_published_pattern_is_compiled_by_python_re`, `test_every_pattern_a_key_matches_applies_and_any_one_covers_it`, `test_the_refusal_text_names_the_keys_re2_refuses_and_the_registry_keeps_re`, `test_the_refusal_text_names_the_refused_fields_without_matching_again`, `test_a_pattern_outside_the_supported_syntax_makes_the_schema_unusable`, `test_patterns_up_to_the_instruction_limit_judge_and_one_more_is_unusable`, `test_a_pattern_whose_program_needs_more_than_a_mebibyte_is_outside_the_syntax`, `test_the_compiled_pattern_cache_keeps_the_64_most_recent_patterns`, `test_no_other_cache_holds_a_published_pattern`, `test_one_instruction_count_covers_every_pattern_the_read_compiles`, `test_one_instruction_count_covers_patterns_behind_a_ref_and_under_dependencies`, `test_reading_a_pattern_re2_refuses_writes_nothing_to_stderr`, `test_the_read_compiles_nothing_past_the_count`, `test_a_read_past_its_ceiling_is_unusable_and_compiles_nothing_after`, `test_the_read_ceiling_counts_from_the_reads_start`, `test_the_read_reads_its_clock_after_the_cleaning_and_after_the_schema_check`, `test_a_read_refused_on_its_own_step_keeps_that_steps_text`, `test_nothing_a_read_past_its_ceiling_makes_is_held_after_the_call`, `test_one_compile_past_the_ceiling_is_refused_before_the_schema_check`, `test_a_pattern_free_schema_is_held_to_the_read_ceiling`, `test_a_cleaning_refusal_past_the_ceiling_keeps_its_own_text`, `test_the_places_the_check_reads_are_the_meta_schemas_own`, `test_the_check_never_compares_an_array_holding_a_non_string`, `test_the_check_answers_as_it_answers_the_schema_itself`, `test_the_cleaned_schema_keeps_its_own_arrays`, `test_nothing_a_refusal_of_the_copy_makes_is_held_after_the_call`, `test_a_config_string_re2_cannot_read_makes_the_schema_unusable_for_that_config`, `test_work_that_grows_with_a_value_is_counted`, `test_a_longer_text_costs_one_step_per_64_characters_where_it_is_counted`, `test_an_enum_at_the_values_bound_costs_its_weight_each_time_it_is_judged`, `test_an_integer_in_the_config_weighs_by_its_bit_length_and_its_square`, `test_unique_items_costs_the_list_times_its_weight_only_when_true`, `test_unique_items_reads_the_clock_while_it_compares_items_that_do_not_sort`, `test_unique_items_stops_at_the_ceiling_while_it_compares`, `test_unique_items_answers_as_the_library_does`, `test_unique_items_judges_only_a_list_and_only_when_true`, `test_a_comparison_weighs_the_later_item`, `test_unique_items_reads_the_clock_at_exactly_4096_units`, `test_a_comparison_reading_must_pass_the_ceiling_not_reach_it`, `test_unique_items_compares_only_inside_a_judgment`, `test_the_keywords_below_are_every_keyword_the_published_validator_evaluates`, `test_loop_turns_between_two_clock_readings`, `test_the_count_of_turns_counts_every_turn`, `test_a_loop_reads_the_clock_every_256_members`, `test_weighing_a_value_reads_the_clock_every_4096_values_and_keys`, `test_comparing_two_values_reads_the_clock_every_4096_members`, `test_ordering_two_lists_reads_the_clock_every_4096_members`, `test_unique_items_reads_the_clock_as_it_weighs_sorts_and_compares`, `test_unique_items_counts_the_members_of_all_its_comparisons_together`, `test_two_values_compare_and_order_as_the_library_and_python_have_them`, `test_every_error_under_an_unevaluated_key_is_counted`, `test_no_keyword_writes_out_a_list_an_object_or_a_string_of_the_config`, `test_the_replaced_keywords_make_the_errors_the_library_makes`, `test_a_judgment_of_a_long_list_stops_at_the_ceiling`, `test_an_ordinary_line_pattern_judges_100_lines_of_199_characters`, `test_a_counted_repetition_judges_a_field_at_the_registrys_length`, `test_each_schema_the_unevaluated_walks_visit_costs_steps`, `test_the_unevaluated_walks_charge_each_boolean_subschema_they_visit`, `test_the_unevaluated_walks_are_counted`, `test_the_counted_unevaluated_walks_answer_as_the_library_does`, `test_ordinary_schemas_judge_exactly_as_the_library_does`, `test_the_stated_step_counts_of_the_driver_and_registry_schemas`, `test_a_judgment_keeps_no_message_that_writes_the_value_out`, `test_nothing_a_judgment_makes_outlives_the_call`, `test_the_combinator_error_at_the_cap_on_errors_is_released`, `test_a_refusal_reads_the_same_path_once_the_errors_are_released`, `test_every_error_a_judgment_keeps_has_an_empty_message`, `test_two_reference_shapes_end_at_a_counted_bound_or_a_verdict`); `services/common/tests/test_published_schema_bounds.py` (`test_the_installed_jsonschema_is_the_minor_the_copied_walks_follow`, `test_the_installed_google_re2_is_the_minor_herd_reads_its_pattern_class_from`, `test_a_google_re2_without_its_pattern_class_fails_at_import`); `services/common/tests/test_published_schema_unusable.py` (`test_a_pattern_only_python_re_refuses_is_read_and_judged_with_re2`); `services/inventory/tests/test_device_configs.py` (`test_create_with_an_unjudgeable_published_schema_is_judged_by_the_registry`, `test_restore_with_a_published_schema_past_the_step_budget_is_judged_by_the_registry`, `test_create_past_the_processor_time_ceiling_is_judged_by_the_registry`, `test_create_past_the_read_ceiling_is_judged_by_the_registry`, `test_create_with_a_match_past_the_cap_is_judged_by_the_registry`); `services/execution/tests/test_config_schema_unjudgeable.py` (`test_a_configure_on_an_unjudgeable_published_schema_is_judged_by_the_registry`, `test_a_configure_past_the_processor_time_ceiling_is_judged_by_the_registry`, `test_a_configure_past_the_read_ceiling_is_judged_by_the_registry`, `test_a_configure_with_a_match_past_the_cap_is_judged_by_the_registry`); `tests/integration/test_unjudgeable_published_schema.py` (`test_an_unusable_published_schema_is_answered_by_the_registry`)
- **CFG-SCHEMA-16.** A published schema is within its structural bounds when its JSON
  text, as `json.dumps` writes it (the form execution stores), is at most 65,536 bytes
  (`PUBLISHED_SCHEMA_MAX_BYTES`); it holds at most 200 JSON objects
  (`PUBLISHED_SCHEMA_MAX_OBJECTS`, every object wherever it sits, since a `$ref` can
  make any of them a schema, and every `true`, `false`, or list the schema check reads
  as a schema (`_checked_place`): from the root, and from each schema so read, the
  value of a keyword holding one subschema, an item of `allOf`, `anyOf`, `oneOf`, or
  `prefixItems`, and a member value of `$defs`, `definitions`, `dependentSchemas`,
  `patternProperties`, `properties`, or `dependencies`; the items of such a list count
  as values. A `true`, `false`, or list inside data counts as a value only, whatever
  its key is named, also where a `$ref` makes that data a schema for the judgment,
  whose steps and errors CFG-SCHEMA-15 holds. The count is of the schema as published,
  before the cleaning, which can delete a counted member, such as one named `$id` in a
  map a `$ref` lands on, and moves none, so it can be higher than what the check then
  reads, never lower) and at
  most 2,000 JSON values in all, data inside
  `enum`, `const`, `default`, and `examples` included (`PUBLISHED_SCHEMA_MAX_VALUES`);
  every array in it, data included, holds at most 256 items
  (`PUBLISHED_SCHEMA_MAX_ARRAY_ITEMS`), except the value of an `enum` keyword of a
  schema the library can enter by its position (the root, the value of a keyword
  holding one subschema, an item of `allOf`, `anyOf`, `oneOf`, or `prefixItems`, a
  member value of `$defs`, `definitions`, `dependentSchemas`, `patternProperties`,
  or `properties`, and so on down from each), which the values bound and every
  other bound hold instead (`_member_place`); an array inside an item of such a
  value, and the value of an `enum` key that is data (a property named `enum`, a
  key of a `const`, `default`, or `examples` value or of an `enum` item, of an
  object under a key HERD does not know, or of a `dependencies` member, which the
  judgment never enters), keep the 256-item bound; every string in it, object keys included, is at most 1,024 characters
  (`PUBLISHED_SCHEMA_MAX_STRING_CHARS`); every integer is at most 64 bits in magnitude
  and every float finite; its objects and arrays nest at most 64 levels, the schema
  itself level 1 (`PUBLISHED_SCHEMA_MAX_DEPTH`, the bound execution's capture holds a
  schema to, CFG-SCHEMA-14); and it holds at most 64 patterns
  (`PUBLISHED_SCHEMA_MAX_PATTERNS`), a pattern being every string value of a `pattern`
  key and every key of an object under a `patternProperties` key, in any object of
  the schema, each at most 256 characters (`PUBLISHED_SCHEMA_MAX_PATTERN_CHARS`), so the
  count and the length bound cover every pattern the read compiles, wherever it sits.
  The bounds are checked in one walk (`published_schema_text`) that stops at the first
  bound exceeded, holding each array to its bound and counting each container's
  values by its length before it reads them, before the schema is cleaned, before any pattern is compiled by any engine,
  and before the schema check; the JSON text is written only for a schema that walk
  has passed. A schema past a bound is unusable for every config with that bound's
  fixed text: `published schema is larger than 65536 bytes of JSON`,
  `published schema holds more than 200 JSON objects`,
  `published schema holds more than 2000 JSON values`,
  `published schema holds an array of more than 256 items`,
  `published schema holds a string longer than 1024 characters`,
  `published schema holds an integer of more than 64 bits`,
  `published schema holds a number that is not finite`,
  `published schema nests deeper than 64 levels`,
  `published schema holds more than 64 patterns`, or
  `published schema holds a pattern longer than 256 characters`. What reading a
  schema within the bounds comes to (the cleaned schema, or the fixed text of its
  refusal) is memoized per process by the schema's JSON text, at most 64 texts, the
  least recently used dropped first, and is computed from the schema read back from
  that text, so equal texts share one answer and each read returns a schema of its
  own. The same bounds are applied where a schema arrives: execution's capture stores
  no schema past one, with one WARNING `Driver <id> published a config schema past a
  published schema's bounds (<bound's text>); stored no schema` (`action`
  `driver_config_schema_too_large`, `driver_id`), after CFG-SCHEMA-14's depth bound;
  the one reader of stored schemas reads a row past one as no schema with one WARNING
  `Driver <id> has a stored config schema past a published schema's bounds (<bound's
  text>); read as no schema` (`action` `stored_driver_config_schema_too_large`,
  `driver_id`), a text longer than 65,536 bytes before it is parsed, and leaves the
  row as it is, so the config-schema route answers `has_schema` false; and inventory,
  receiving a schema past one from that route, logs one WARNING `published schema for
  driver <id> is past a published schema's bounds (<bound's text>); using registry`
  and uses the registry, remembering that answer as CFG-SCHEMA-8 says. The package
  validation report leaves a schema past one out of its schema section (`present`
  false), with that bound's fixed text as the error (CFG-VAL-9), so the report shows
  exactly the schemas a load stores. No record carries the schema. On 2026-12-09 the FRR management driver's schema was 424 bytes
  with 5 objects (6 with its one `false` subschema) and 19 values, and the registry's
  largest (`Layer 3 Switch`) 1,216 bytes with 23 objects (27 with its `false`
  subschemas) and 79 values, more than fifty times inside the size bound;
  the longest string in any of them is 64 characters and the one pattern 4, and the
  longest array 3 items, so the array bound leaves more than eight times room over
  it. The array bound keeps the schema check's own uniqueness checks small. The
  draft 2020-12 meta-schema checks no uniqueness of an `enum`'s items, so an `enum`
  keyword's value is held by the values bound instead, and a list of the IANA time
  zones (about 600 values) or of interface types (about 290) can be one. The object
  bound counts every subschema the schema check reads, `true` and `false` included.
  Within these bounds a read is held to its processor-time ceiling and a judgment to
  its own (CFG-SCHEMA-15). \
  Enforced in: `services/common/herd_common/device_config.py` (`PUBLISHED_SCHEMA_MAX_BYTES`, `PUBLISHED_SCHEMA_MAX_OBJECTS`, `PUBLISHED_SCHEMA_MAX_VALUES`, `PUBLISHED_SCHEMA_MAX_ARRAY_ITEMS`, `PUBLISHED_SCHEMA_MAX_STRING_CHARS`, `PUBLISHED_SCHEMA_MAX_INTEGER_BITS`, `PUBLISHED_SCHEMA_MAX_PATTERNS`, `PUBLISHED_SCHEMA_MAX_PATTERN_CHARS`, `PUBLISHED_SCHEMA_MAX_DEPTH`, `_structural_problem`, `_member_place`, `_checked_place`, `published_schema_text`, `_read_published_text`, `_read_published_uncached`, `_sanitize_published_schema`); `services/execution/app/services/driver_loader.py` (`extract_config_schema_json`, `get_driver_config_schema`); `services/execution/app/services/package_validator.py` (`_extract_schema_section`); `services/inventory/app/services/published_schema.py` (`_fetch_published_schema`) \
  Pinned by: `services/common/tests/test_published_schema_bounds.py` (`test_the_bounds_and_their_texts_are_the_documented_ones`, `test_a_schema_of_the_largest_size_reads_and_one_byte_more_is_unusable`, `test_the_size_counts_the_json_text_with_its_escapes`, `test_a_schema_nested_to_the_bound_reads_and_one_level_more_is_unusable`, `test_the_nesting_bound_counts_containers_only`, `test_the_most_objects_read_and_one_more_is_unusable`, `test_every_object_counts_wherever_it_sits`, `test_a_boolean_subschema_counts_as_an_object`, `test_a_boolean_that_is_data_is_not_a_subschema`, `test_a_list_where_a_subschema_map_member_sits_counts_as_an_object`, `test_a_list_anywhere_else_counts_as_values_only`, `test_lists_under_dependencies_below_deep_nesting_count_toward_the_object_bound`, `test_data_under_a_subschema_keywords_name_counts_as_values_only`, `test_a_boolean_or_a_list_counts_at_every_place_the_check_reads`, `test_the_places_that_count_are_the_ones_the_schema_check_enters`, `test_a_tuple_of_subschemas_counts_as_the_list_its_json_text_holds`, `test_the_count_equals_a_plain_recursion_over_generated_schemas`, `test_booleans_a_ref_makes_subschemas_are_held_by_the_judgments_bounds`, `test_a_ref_to_a_boolean_or_a_list_in_data`, `test_the_most_values_read_and_one_more_is_unusable`, `test_the_walk_stops_at_a_container_past_the_bound_without_reading_it`, `test_the_longest_array_reads_and_one_item_more_is_unusable`, `test_an_array_past_its_bound_is_refused_for_its_length_whatever_it_holds`, `test_an_enum_keyword_holds_up_to_the_values_bound`, `test_an_enum_of_the_most_items_judges_its_config`, `test_an_array_inside_an_enum_value_keeps_the_array_bound`, `test_an_enum_key_that_is_data_keeps_the_array_bound`, `test_the_longest_string_reads_and_one_character_more_is_unusable`, `test_the_largest_integer_reads_and_one_bit_more_is_unusable`, `test_a_number_that_is_not_finite_is_unusable`, `test_the_most_patterns_read_and_one_more_is_unusable`, `test_the_longest_pattern_reads_and_one_character_more_is_unusable`, `test_the_real_schemas_are_far_inside_every_bound`, `test_a_schema_past_a_bound_is_refused_before_any_other_work`, `test_the_json_text_is_written_only_for_a_schema_the_walk_passed`, `test_a_schema_text_is_read_once`, `test_texts_of_the_same_length_are_read_apart`, `test_a_refusal_is_read_once`, `test_the_memo_holds_the_most_recent_texts`, `test_each_read_returns_a_schema_of_its_own`); `services/common/tests/test_published_schema_unusable.py` (`test_a_pattern_only_python_re_refuses_is_read_and_judged_with_re2`, `test_an_invalid_schema_is_refused_with_fixed_text`, `test_a_schema_too_deep_to_read_is_unusable`); `services/execution/tests/test_config_schema_bounds.py` (`test_a_schema_at_the_bounds_is_captured_whole`, `test_a_schema_past_a_bound_is_not_captured_and_logs_one_warning`, `test_the_reader_answers_a_stored_schema_at_the_bounds_whole`, `test_the_reader_answers_a_stored_schema_past_a_bound_as_none_with_one_warning`, `test_a_stored_text_past_the_size_bound_is_not_parsed`, `test_the_route_answers_a_stored_schema_at_the_bounds_whole`, `test_the_route_answers_a_stored_schema_past_a_bound_as_no_schema`); `services/execution/tests/test_package_validator.py` (`test_a_config_schema_is_reported_only_within_the_structural_bounds`); `services/execution/tests/test_config_schema_depth.py` (`test_the_capture_bound_is_the_published_schemas_nesting_bound`); `services/inventory/tests/test_published_schema.py` (`test_a_schema_past_a_bound_is_refused_once_where_it_is_received`, `test_a_schema_at_the_bounds_is_received_whole`); `services/inventory/tests/test_device_configs.py` (`test_create_is_judged_by_a_schema_at_the_object_bound_with_keyword_named_data`)
- **CFG-SCHEMA-17.** A registry schema is judged by the judgment of a published schema
  (CFG-SCHEMA-15): the same count of steps, the same caps on one match and on errors, and
  the same processor-time ceiling. It answers what the schema library answers for the
  registry's schemas, the refusal's text and the choice among several errors included,
  with these particulars: the refusal shows the registry's own values (CFG-SCHEMA-13), and
  the registry's one pattern (`^.+$`, the port names of `vlan_assignments`) is matched by
  Python's `re`, not RE2, so a name ending in one newline or holding a lone surrogate is
  matched, and a match is priced by the size of the pattern's RE2 program as any other is.
  The registry's schemas are within the structural bounds of CFG-SCHEMA-16 and unchanged
  by the cleaning of CFG-SCHEMA-5. A config the judgment cannot finish within the step
  budget, either cap, or the ceiling is refused, since there is no other schema to go on
  to, with one text whichever bound it was: `device '<name>': config holds more than one
  schema check covers; send one with fewer or shorter values`. That holds too for a config
  the published schema could not judge and the registry then cannot either. It is a
  refusal like any other: 422 from inventory's create and restore (CFG-VER-3), from a
  `configure` run (CFG-EXEC-10), and from the AI commit (AI-COMMIT-3). By the step count,
  the budget holds about 11,000 routes with all three fields, about 6,700 interfaces with
  all five, or about 26,000 VLAN assignments; a config of 1,000 interfaces, 1,000 virtual
  router members, and 1,000 routes (WIRE-L3-20's limit) costs under a third of it. A
  version already stored is judged when it is restored or applied, not when it is read: one
  past these bounds still reads, compares, and is read for a provision's routes, its restore
  answers the 422, and its apply is a `configure` run that ends FAILED with this text, which
  inventory reports as `execution answered HTTP 422` (CFG-APPLY-2), unless the driver
  publishes a schema that takes it. \
  Every caller in a service judges, against either kind of schema, through
  `judge_on_a_worker`: on a worker thread, one judgment at a time in a process, the others
  waiting in turn. A create, a restore, and a `configure` run give their database
  connection back before they judge. A caller judges only once the checks that need no
  judgment have passed: inventory after the device, the caller's right to configure it,
  and its connection type (and, on a restore, the version and the reservations);
  execution after the caller's right, the reservation, the device, and the driver's load;
  the AI commit as AI-COMMIT-22 says. \
  Enforced in: `services/common/herd_common/device_config.py` (`_registry_best_match`, `_registry_pattern`, `_published_judgment`, `_refusal`, `CONFIG_NOT_JUDGED_TEXT`, `registry_schema_for`, `validate_device_config`, `judge_on_a_worker`); `services/inventory/app/routers/device_configs.py` (`_validate_config_for_device`, `create_config_version`, `restore_config_version`); `services/execution/app/services/execution_service.py` (`_drive_run`); `services/ai-orchestrator/app/services/committer.py` (`commit_proposal`) \
  Pinned by: `services/common/tests/test_registry_judgment.py` (`test_the_text_of_a_config_not_judged_is_the_documented_one`, `test_a_config_that_costs_exactly_the_budget_is_judged_and_one_step_less_is_not`, `test_a_config_with_more_items_than_a_judgment_covers_is_refused`, `test_a_judgment_ends_within_one_charge_of_the_budget`, `test_a_config_past_the_cap_on_errors_is_refused`, `test_a_name_past_the_cap_on_one_match_is_refused_before_it_is_matched`, `test_a_config_past_the_processor_time_ceiling_is_refused`, `test_the_registry_after_a_published_schema_is_held_to_its_own_bounds`, `test_a_large_switch_is_judged_well_inside_the_budget`, `test_a_registry_schema_answers_as_the_library_does`, `test_the_registrys_patterns_are_the_ones_known_to_be_linear`, `test_a_port_name_is_matched_as_pythons_re_matches_it`, `test_a_registry_schema_is_within_a_published_schemas_bounds`, `test_a_config_is_judged_on_a_worker_thread`, `test_one_config_is_judged_at_a_time`); `services/inventory/tests/test_config_not_judged.py` (`test_a_create_past_the_budget_is_a_422_that_quotes_nothing`, `test_a_restore_past_the_budget_is_a_422_and_writes_no_version`, `test_a_config_neither_schema_can_judge_is_refused_by_the_registry`, `test_a_device_the_caller_may_not_configure_is_refused_with_nothing_judged`, `test_a_create_judges_its_config_on_a_worker_thread`, `test_a_config_being_judged_holds_no_database_connection`); `services/execution/tests/test_config_not_judged.py` (`test_a_configure_past_the_budget_ends_failed_with_the_fixed_text`, `test_a_configure_with_more_fields_than_a_judgment_covers_is_refused`, `test_a_configure_is_judged_on_a_worker_thread`, `test_a_configure_being_judged_holds_no_database_connection`); `services/ai-orchestrator/tests/test_commit_judgment.py` (`test_a_config_past_the_budget_is_a_422_that_quotes_nothing_and_writes_nothing`, `test_a_commit_judges_its_config_on_a_worker_thread`); `tests/unit/test_config_judgment_wiring.py` (`test_a_service_judges_a_configuration_only_on_a_worker`, `test_the_services_that_judge_hand_a_validator_to_the_worker`)

**Out of scope.** The assistant's schema tool (`ai-features.md`, AI-TOOL-7) and the AI
commit's own config check (AI-COMMIT-3), both built on the registry here. What the
Layer 3 fields mean for routing intent (ADR 0014, `topology.md`).

### 8.4 Applying a version now

**What it does.** A user who may change a device's configuration can push one of its
versions to the device immediately and sees whether the push worked.

**Surfaces.** The Apply dialog of the configuration section (8.12);
`POST /devices/{id}/config-versions/{vid}/apply`.

**Rules.**

- **CFG-APPLY-1.** After the checks of CFG-AUTH-3 and CFG-GATE-2, inventory calls
  execution `POST /execute` with the caller's own `Authorization` header and the wait of
  CFG-APPLY-7, sending `device_id`, `action` `configure`, `user_id` (the caller), the
  version's config as `method_kwargs`, and the version's id as `config_version_id` (the
  reference a retry reads the configuration back from, CFG-RUN-7); it sends no
  `dry_run` and no `reservation_id`. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`apply_config_version`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_apply_calls_execution_with_method_kwargs`); `tests/e2e/test_device_config_apply_playwright.py` (`test_apply_now_answers_the_failed_run_and_records_it_on_the_version`)
- **CFG-APPLY-2.** Every execution outcome answers 200
  `{version_id, run_id, status, error}`: a transport error before the request was sent is
  `failed` with `execution service unreachable (<ClassName>)`, any other one and a status of
  500 are `unknown` (CFG-APPLY-7), and any other execution status of 400 or more
  is `failed` with `execution answered HTTP <status>`, followed by `: <message>` only
  when the detail is an object carrying a non-empty string `message` (the structured
  `driver_cannot_configure`, `device_has_no_driver`, `device_field_data_withheld`, and
  `device_configure_in_progress` refusals). A plain string detail,
  a validation list, and a body that cannot be read (not JSON, nested past the decoder's
  recursion limit, or holding `NaN`, `Infinity`, or a lone surrogate, which no response
  can render again; issue #2033) are never relayed; the exception text
  and the raw body go to the log message only. A version whose stored config nests
  deeper than 63 levels never reaches execution: the apply answers the fixed 409 of
  CFG-VER-3 before the driver gate, calls execution zero times, and changes neither the
  version's `last_apply_run_id` nor the device's pointer; a version at the bound applies
  as any other. An apply whose device, and its versions with it, another request deletes
  after the apply has read them is answered by the same rule: the device may have the
  configuration, so the run and its outcome are named although no version is left to
  record the run on (CFG-APPLY-4, issue #2629). One whose device was gone at that read
  answers 404 `Device not found` and asks execution nothing. When the database refuses the
  record of an outcome, the answer is the bare 500 of `inventory.md`, INV-ERR-1. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`apply_config_version`, `_refuse_too_deep_config`); `services/inventory/app/services/apply_outcome.py` (`unreachable_error`, `refusal_error`, `record_run_on_version`) \
  Pinned by: `services/inventory/tests/test_router_edge_cases.py` (`test_apply_handles_execution_transport_error`, `test_apply_handles_non_json_error_body`); `services/inventory/tests/test_device_configs.py` (`test_apply_reports_execution_403_by_status_only`); `services/inventory/tests/test_apply_outcome_errors.py` (`test_unreachable_error_is_the_class_name_only`, `test_unreachable_error_names_each_transport_class`, `test_refusal_error_carries_status_and_structured_message_only`, `test_refusal_error_non_json_body_is_status_only_and_logged`, `test_an_answer_that_cannot_be_rendered_again_gives_no_text`); `services/inventory/tests/test_field_data_depth.py` (`test_an_immediate_apply_of_a_version_stored_past_the_bound_is_the_fixed_409`); `services/inventory/tests/test_device_config_write_rules.py` (`test_an_apply_whose_device_is_deleted_meanwhile_names_its_run`); `services/inventory/tests/test_deadlock_answer.py` (`test_an_apply_the_device_took_is_not_answered_as_undone`); `services/inventory/tests/test_config_apply_races_live_pg.py` (`test_an_apply_whose_device_is_deleted_before_its_last_write_names_its_run`, `test_an_apply_that_waits_for_the_delete_of_its_device_names_its_run`, `test_an_apply_and_a_delete_at_the_same_moment_both_end`); `tests/integration/test_config_apply_flow.py` (`test_an_apply_whose_device_is_deleted_while_it_runs_names_its_run`)
- **CFG-APPLY-3.** Both apply paths judge a 2xx answer by one rule: only a JSON object
  whose run `status` is `SUCCESS` (any case) is a success. A missing status, or one that is not a string, is
  `failed` with `execution returned non-success status`, and a body that cannot be read
  (as in CFG-APPLY-2), or JSON that is not an object, is `failed` with `execution returned malformed JSON`. For
  the immediate apply `status` is otherwise the run's status in lower case and `error`
  the run's (`execution returned non-success status` when it has none); a scheduled job
  records the same verdict as `success` or `failed` (CFG-SCHED-9). \
  Enforced in: `services/inventory/app/services/apply_outcome.py` (`judge_success_answer`, `ApplyOutcome`, `MALFORMED_ANSWER_ERROR`, `NON_SUCCESS_ERROR`); `services/inventory/app/routers/device_configs.py` (`apply_config_version`) \
  Pinned by: `services/inventory/tests/test_router_edge_cases.py` (`test_apply_handles_non_json_success_body`); `services/inventory/tests/test_device_configs.py` (`test_apply_success_flips_current_pointer`, `test_immediate_apply_without_a_success_status_is_failed`, `test_immediate_apply_relays_a_timeout_run_status`); `tests/e2e/test_device_config_apply_playwright.py` (`test_apply_now_answers_the_failed_run_and_records_it_on_the_version`); `services/inventory/tests/test_peer_body_reads.py` (`test_an_apply_answer_that_cannot_be_read_is_a_failure`, `test_an_apply_status_that_is_not_a_string_is_never_a_success`)
- **CFG-APPLY-4.** When the answer names a run, the version's `last_apply_run_id` is set
  (null when the id is not a UUID) and, only when the status is `success`, the device's
  current config pointer moves to the version; both are committed before the answer. When
  the version is gone, neither is written, and one `apply_run_not_recorded` INFO line
  names the version and the run. The pointer is written before the version, by both apply
  paths (CFG-SCHED-10): a delete of the device takes the device's row before its versions,
  so it and an immediate apply do not deadlock, nor do the two paths with each other. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`apply_config_version`); `services/inventory/app/services/apply_outcome.py` (`record_run_on_version`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_apply_success_flips_current_pointer`, `test_apply_failure_does_not_flip_current_pointer`); `services/inventory/tests/test_device_configs_rbac.py` (`test_apply_with_malformed_run_id_returns_200_and_persists_pointer`); `services/inventory/tests/test_device_config_write_rules.py` (`test_an_apply_whose_device_is_deleted_meanwhile_names_its_run`, `test_an_apply_records_its_run_on_its_own_version_alone`); `services/inventory/tests/test_deadlock_answer.py` (`test_an_apply_the_device_took_is_not_answered_as_undone`); `services/inventory/tests/test_config_apply_races_live_pg.py` (`test_an_apply_that_waits_for_the_delete_of_its_device_names_its_run`, `test_an_apply_and_a_delete_at_the_same_moment_both_end`, `test_the_two_apply_paths_record_one_version_without_a_deadlock`); `tests/e2e/test_device_config_apply_playwright.py` (`test_apply_now_answers_the_failed_run_and_records_it_on_the_version`)
- **CFG-APPLY-5.** The immediate apply forwards the caller's token to execution, which
  admits a non-admin's `configure` only with an explicit `manage` grant (CFG-EXEC-1), so
  inventory asks the same question up front with no reservation widening: a non-admin
  passes only with an explicit acl `manage` grant on the device (no bearer token, or any
  acl failure, counts as no grant), otherwise 403
  `manage grant required on this device for an immediate apply (a reservation owner can schedule the apply instead)`
  before any execution call. A reservation owner without a grant schedules the apply
  instead (CFG-AUTH-3), which runs through execution's internal route. \
  Enforced in: `services/inventory/app/services/manage_guard.py` (`_user_has_explicit_manage`, `IMMEDIATE_APPLY_FORBIDDEN_DETAIL`); `services/inventory/app/routers/device_configs.py` (`apply_config_version`); `services/execution/app/routers/executions.py` (`manual_execute`, `_user_has_acl_manage`) \
  Pinned by: `services/inventory/tests/test_apply_jobs_reservation_owner.py` (`test_reservation_owner_without_grant_is_refused_immediate_apply`, `test_explicit_manage_check_without_token_is_false_and_asks_nobody`, `test_explicit_manage_check_relays_the_acl_answer`); `services/inventory/tests/test_device_configs_rbac.py` (`test_non_admin_apply_denied_without_acl_grant`); `services/execution/tests/test_router_endpoints.py` (`test_execute_non_admin_configure_without_grant_forbidden`)
- **CFG-APPLY-6.** The device's current config pointer is written through one helper by
  both paths: an immediate apply that succeeded and a scheduled job that succeeded and
  was not a dry run (CFG-SCHED-10). The config-version list answers it (CFG-VER-17);
  the latest-version internal read deliberately uses the highest number instead
  (CFG-VER-7). The pointer follows the order of the runs, not of the writes: it moves only
  when the run started at or after the one that set it (`devices.current_config_applied_at`,
  execution's `started_at`, inventory's clock when an answer gives none; null, as on every
  row from before inventory migration 0028, always moves). Both times are execution's, so
  the order holds however its clock stands to inventory's within the 30 seconds they may
  differ by (CFG-STATE-5), also for an outcome recorded late (issue #2296), as long as that
  clock is not set back between the two (section 13). A time further ahead than those 30
  seconds is stored as 30 seconds from now. So a clock that was ahead and is set back holds
  the pointer for 30 seconds at most when it is then right, and for 60 when it is then 30
  behind. \
  Enforced in: `services/inventory/app/services/apply_outcome.py` (`move_current_config_pointer`, `CLOCK_ALLOWANCE_SECONDS`); `services/inventory/app/routers/device_configs.py` (`apply_config_version`); `services/inventory/app/services/apply_scheduler.py` (`fire_job`, `_record_outcome`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_apply_success_flips_current_pointer`, `test_apply_failure_does_not_flip_current_pointer`); `services/inventory/tests/test_apply_scheduler.py` (`test_scheduled_apply_moves_pointer_only_on_a_real_success`); `services/inventory/tests/test_apply_outcome_settled.py` (`test_an_outcome_learned_late_leaves_the_pointer_of_a_newer_apply`, `test_an_outcome_learned_late_is_ordered_whatever_executions_clock_says`, `test_a_start_time_ahead_of_the_clock_does_not_hold_the_pointer`)
- **CFG-APPLY-7.** Both apply paths wait `EXECUTION_TIMEOUT_SECONDS`, the variable
  execution bounds the driver call by, plus `EXECUTE_ANSWER_MARGIN_SECONDS` (90, which
  covers execution's reads and an install of the driver's dependencies) for the answer,
  120 seconds by default, and 15 to connect and to send (issue #2296). `failed` is said only when it
  is known that nothing was applied or how the run ended, with one exception: a 2xx answer
  that cannot be read is `failed` too (CFG-APPLY-3, CFG-SCHED-9). A connection that was refused or
  not made in time (`NOT_SENT_ERRORS`) sent nothing. After any other transport error, and
  after a 500, which says nothing about the run, the configuration may have been
  applied: the immediate apply answers `status` `unknown`, `run_id` null, and `it is not
  known whether the configuration was applied (<why>); check the device before applying
  again`, moves no pointer, and nothing settles it later, since no row records an immediate
  apply; a scheduled one is settled by CFG-STATE-10. \
  Enforced in: `services/inventory/app/services/apply_outcome.py` (`execute_timeout`, `EXECUTE_ANSWER_MARGIN_SECONDS`, `NOT_SENT_ERRORS`, `OUTCOME_NOT_KNOWN_ERROR`); `services/inventory/app/routers/device_configs.py` (`apply_config_version`); `services/inventory/app/config.py` (`Settings`) \
  Pinned by: `services/inventory/tests/test_router_edge_cases.py` (`test_an_apply_is_failed_only_when_nothing_was_applied`); `services/inventory/tests/test_apply_outcome_settled.py` (`test_the_wait_and_the_stale_threshold_follow_executions_own_bound`); `tests/unit/test_execution_timeout_parity.py` (`test_every_service_defaults_the_configure_bound_alike`, `test_every_service_reads_the_same_variable_with_the_same_compose_default`)

**Out of scope.** What execution does with the call (8.8); the AI commit's own push to
`POST /execute` (`ai-features.md`, AI-COMMIT-15).

### 8.5 The configure capability gate

**What it does.** A configuration can be pushed only to a device whose driver kind
includes a configure step. Versions can still be stored for any device, because a switch
version records intent that other features read.

**Surfaces.** `_assert_driver_can_configure` in inventory, `_assert_action_permitted` in
execution, the fire-time check in the apply scheduler.

**Rules.**

- **CFG-GATE-1.** Only `Management` drivers can configure: `CONFIGURE_CONNECTION_TYPES`
  is exactly the set of connection types whose required driver methods include
  `configure`. \
  Enforced in: `services/common/herd_common/device_config.py` (`CONFIGURE_CONNECTION_TYPES`, `connection_type_supports_configure`); `services/execution/app/services/driver_loader.py` (`REQUIRED_METHODS`) \
  Pinned by: `services/common/tests/test_device_config.py` (`test_configure_connection_types_is_management_only`, `test_connection_type_supports_configure_true_for_management`, `test_connection_type_supports_configure_false_for_other_known_types`, `test_connection_type_supports_configure_false_for_none`, `test_connection_type_supports_configure_false_for_unknown_string`); `services/execution/tests/test_configure_capability_parity.py` (`test_configure_connection_types_matches_required_methods_contract`, `test_configure_connection_types_matches_required_methods_is_management_only`)
- **CFG-GATE-2.** Inventory's apply and schedule, after the 404s and the 403 and before
  any execution call or job row, refuse a device whose template's driver cannot
  configure with 409
  `{"error": "driver_cannot_configure", "connection_type", "driver", "message"}`; a
  device with no driver passes this gate. \
  Enforced in: `services/inventory/app/services/manage_guard.py` (`_assert_driver_can_configure`); `services/inventory/app/services/published_schema.py` (`driver_for_device`) \
  Pinned by: `services/inventory/tests/test_configure_capability_gate.py` (`test_schedule_layer3_driver_409_structured_detail_and_no_job_created`, `test_apply_layer3_driver_409_and_execution_not_called`, `test_schedule_non_manager_gets_403_not_409`, `test_apply_non_manager_gets_403_not_409`, `test_schedule_management_driver_still_succeeds`, `test_apply_management_driver_still_succeeds`, `test_schedule_no_driver_resolvable_pins_todays_behavior`, `test_apply_no_driver_resolvable_pins_todays_behavior`)
- **CFG-GATE-3.** Versions are created, read, and restored on every connection type the
  registry or a published schema covers; the gate applies to pushes only. \
  Enforced in: `services/inventory/app/routers/device_configs.py` (`create_config_version`) \
  Pinned by: `services/inventory/tests/test_configure_capability_gate.py` (`test_create_config_version_on_layer3_device_still_201`)
- **CFG-GATE-4.** Execution, before writing any run row, refuses every action on a
  device with no driver with 409 `{"error": "device_has_no_driver", "message"}`, and a
  `configure` on a driver that cannot configure with the 409 `driver_cannot_configure`
  shape of CFG-GATE-2 (`driver` being the device's driver name), on `POST /execute` and
  `POST /execute/internal` alike. \
  Enforced in: `services/execution/app/services/execution_service.py` (`_assert_action_permitted`, `run_driver_action`) \
  Pinned by: `services/execution/tests/test_configure_capability_gate.py` (`test_execute_admin_configure_by_connection_type`, `test_internal_execute_configure_by_connection_type`, `test_execute_non_admin_configure_by_connection_type`, `test_execute_admin_no_driver_refused_for_configure`, `test_execute_admin_no_driver_refused_for_non_configure_action`, `test_internal_execute_no_driver_refused`, `test_execute_non_admin_no_driver_refused`, `test_assert_action_permitted_allows_management_configure`, `test_assert_action_permitted_raises_409_for_every_non_configurable_type`, `test_assert_action_permitted_ignores_non_configure_actions`, `test_assert_action_permitted_raises_409_for_no_driver_regardless_of_action`, `test_run_driver_action_refuses_before_create_execution_run`); `tests/integration/test_execution_configure_gate.py` (`test_ai_commit_apply_configs_refuses_l3_device_via_execution_gate`)
- **CFG-GATE-5.** The scheduler checks the device's current driver again when it fires
  a job and marks the job `failed` with `DRIVER_CANNOT_CONFIGURE_ERROR` when it cannot
  configure; a device or driver it cannot resolve passes. \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`fire_job`, `DRIVER_CANNOT_CONFIGURE_ERROR`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_fire_job_fails_when_driver_cannot_configure`, `test_fire_job_proceeds_when_driver_can_configure`, `test_fire_job_unresolvable_device_is_left_to_existing_behavior`)

**Out of scope.** Pairing a layer driver with a Management driver on one box
([DRIVERS.md](../DRIVERS.md), "Apply versus config versions").

### 8.6 Scheduled config apply

**What it does.** A user can schedule a version to be pushed at a later time, optionally
only while one of their reservations is active, and optionally as a dry run whose
captured commands they review before confirming a real push. A pending job can be
cancelled.

**Surfaces.** The Apply dialog's time field and the Scheduled applies panel (8.12); the
review dialog `frontend/src/components/reservations/AIApplyConfirmModal.tsx` (8.12); the
apply-job routes of sections 5 and 7.

**Rules.**

- **CFG-JOB-1.** `scheduled_for` must be later than now, a time without a zone being
  read as UTC; otherwise 422 `scheduled_for must be in the future`. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`schedule_apply_job`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_schedule_apply_job_rejects_past_timestamp`, `test_schedule_apply_job_rejects_exactly_now`); `services/inventory/tests/test_router_edge_cases.py` (`test_schedule_accepts_naive_future_timestamp`)
- **CFG-JOB-2.** `scheduled_for` must be at most `APPLY_JOB_MAX_HORIZON_DAYS` (30) days
  ahead; otherwise 422 `scheduled_for must be within <N> days from now`. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`schedule_apply_job`) \
  Pinned by: `services/inventory/tests/test_apply_jobs_reservation_owner.py` (`test_scheduled_for_beyond_horizon_returns_422`, `test_scheduled_for_just_within_horizon_returns_201`)
- **CFG-JOB-3.** The two time checks run before the device and version lookups, so a
  bad time on an unknown device is a 422, and before the authorization and reservation
  checks, which then ask nobody. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`schedule_apply_job`) \
  Pinned by: `services/inventory/tests/test_device_config_write_rules.py` (`test_schedule_time_checks_run_before_the_device_and_version_lookups`); `services/inventory/tests/test_apply_jobs_reservation_scope.py` (`test_reservation_check_runs_after_the_time_checks_404s_and_403`)
- **CFG-JOB-4.** A `reservation_id`, when given, is checked after the authorization
  check and the driver gate and before the dry-run gate, with two reads of reservations,
  both with the internal token and 5 seconds: `GET /internal/{id}` must answer 200 with
  `is_active` true (status `ACTIVE` inside its window, the judgement the scheduler
  repeats at fire time, CFG-SCHED-5), and `GET /internal/by-device/{device_id}`, which
  lists every reservation of any status and any owner that holds the device, must list
  the id. A 404 or an inactive reservation is 422 without the second read; an id the
  by-device list does not hold is 422. The 422 detail is `RESERVATION_MISMATCH_ERROR`
  (`reservation_id must reference an active reservation you own that includes this device`)
  for a non-admin and `RESERVATION_MISMATCH_ADMIN_ERROR`
  (`reservation_id must reference an active reservation that includes this device`) for an
  admin. No internal token, a transport error, any other status, a body `read_json_body`
  refuses, a status body that is not an object with a boolean `is_active`, or a by-device body that is not a list of objects
  with string `id` and `user_id` is 503 `RESERVATION_UNAVAILABLE_ERROR`
  (`Could not verify the reservation; nothing was scheduled. Retry the request.`); the
  reason goes to the log only. Nothing is written on any refusal. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`_validate_reservation_for_job`, `_reservation_unavailable`, `RESERVATION_MISMATCH_ERROR`, `RESERVATION_MISMATCH_ADMIN_ERROR`, `RESERVATION_UNAVAILABLE_ERROR`) \
  Pinned by: `services/inventory/tests/test_apply_jobs_reservation_scope.py` (`test_reservation_id_valid_and_owned_schedules_successfully`, `test_foreign_reservation_id_returns_422_and_writes_no_row`, `test_reservation_id_inactive_returns_422_and_writes_no_row`, `test_reservation_id_validation_fails_closed_when_unreachable`, `test_reservation_id_answer_not_an_object_fails_closed_503`, `test_reservation_check_without_an_internal_token_fails_closed`, `test_schedule_without_a_reservation_asks_nothing`); `tests/integration/test_config_apply_flow.py` (`test_scheduled_dry_run_fires_and_its_confirm_queues_a_real_apply`, `test_schedule_refuses_a_reservation_that_does_not_hold_the_device`); `services/inventory/tests/test_peer_body_reads.py` (`test_scheduling_and_firing_fail_closed_on_an_unusable_status_body`, `test_scheduling_fails_closed_on_an_unusable_by_device_body`)
- **CFG-JOB-5.** The named reservation itself must hold the device and, for a non-admin,
  belong to the caller (its `user_id` in the by-device list); an admin is exempt from
  ownership only, not from activeness or the device. A non-admin who owns one active
  reservation holding the device cannot name another of theirs that does not hold it, or
  another user's that does (issue #1104). The check does not ask reservations
  `GET /internal/active`: the named reservation being active, holding the device, and the
  caller's implies that answer. The reservation-owner widening of CFG-AUTH-3 is a separate
  check and is unchanged. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`_validate_reservation_for_job`) \
  Pinned by: `services/inventory/tests/test_apply_jobs_reservation_scope.py` (`test_non_admin_cannot_name_their_own_reservation_without_the_device`, `test_reservation_id_active_but_not_owned_by_caller_returns_422`, `test_admin_may_name_another_users_active_reservation_holding_the_device`, `test_admin_cannot_name_an_active_reservation_without_the_device`)
- **CFG-JOB-6.** A dry-run job needs the device's driver to declare `supports_dry_run`;
  otherwise 422
  `this driver does not advertise dry-run support; refuse to fire a dry-run that would hit the wire`. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`schedule_apply_job`) \
  Pinned by: `services/inventory/tests/test_dry_run_gate.py` (`test_schedule_dry_run_rejected_against_non_supporting_driver`, `test_schedule_dry_run_rejected_when_metadata_absent`, `test_schedule_dry_run_succeeds_against_supporting_driver`)
- **CFG-JOB-7.** A schedule stores the device, the version, `scheduled_for` as sent,
  the `reservation_id`, `dry_run`, status `pending`, the caller as `created_by`, and the
  token's `username` as `author_name`, and answers 201 with the job. A device deleted
  by another request after the schedule read it makes the foreign key refuse the job
  at the commit (SQLSTATE 23503, through `db_refusal.sqlstate_of`; a version goes only
  with its device, so 23503 always means the device): the write is rolled back and
  answers the route's own 404 `Device not found` (issue #1829, a decision). Any other
  refusal propagates, a 500. A device deleted between the commit and the answer's
  read-back (`db_refusal.read_committed`) takes the job with it (ON DELETE CASCADE; no
  route deletes a job on its own, a cancel only sets its status), and the read-back
  answers the same 404. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`schedule_apply_job`, `_commit_new_job`, `_read_back_job`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_schedule_apply_job`); `tests/e2e/test_device_config_apply_playwright.py` (`test_schedule_from_the_dialog_queues_a_job_the_scheduler_fires`); `services/inventory/tests/test_device_audit.py` (`test_config_version_restore_and_schedule_stamp_the_acting_user`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_device_deleted_before_a_config_write_commits_answers_its_not_found`, `test_a_config_write_refused_for_another_reason_propagates`, `test_a_device_deleted_between_a_config_write_commit_and_its_read_back_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_device_deleted_before_a_config_write_commits_answers_its_not_found`, `test_a_device_deleted_between_a_config_write_commit_and_its_read_back_answers_404`)
- **CFG-JOB-8.** A device's job list is ordered by `scheduled_for`, latest first, and
  jobs scheduled for the same instant by id ascending, so `skip` and `limit` pages never
  overlap or skip (issue #1589); an unknown device is 404 `Device not found`. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`list_apply_jobs`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_list_apply_jobs`); `services/inventory/tests/test_router_edge_cases.py` (`test_list_apply_jobs_unknown_device_404`); `services/inventory/tests/test_list_order_tiebreak.py` (`test_apply_jobs_list_breaks_scheduled_for_ties_by_id`); `services/inventory/tests/test_list_bounds.py` (`test_a_skip_and_limit_walk_returns_every_row_once_in_order`, `test_a_call_without_skip_or_limit_answers_the_first_fifty_rows`)
- **CFG-JOB-9.** A single job read answers the job, or 404 `Apply job not found`. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`get_apply_job`) \
  Pinned by: `services/inventory/tests/test_router_edge_cases.py` (`test_get_apply_job_returns_job`, `test_get_apply_job_not_found_404`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`)
- **CFG-JOB-10.** Only the job's creator or an admin may cancel (403
  `Not authorized to cancel this job`), only a `pending` job (409
  `Job is '<status>', not cancellable`); an unknown job is 404 `Apply job not found`. The
  cancel does not check device visibility. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`cancel_apply_job`) \
  Pinned by: `services/inventory/tests/test_device_configs.py` (`test_cancel_pending_job`, `test_cancel_other_users_job_forbidden`, `test_cancel_already_cancelled_job`); `services/inventory/tests/test_device_configs_rbac.py` (`test_admin_can_cancel_other_users_pending_job`); `services/inventory/tests/test_router_edge_cases.py` (`test_cancel_unknown_job_404`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`, `test_a_job_gone_before_the_cancel_swap_answers_404`, `test_cancel_of_another_users_job_answers_403_with_its_detail`, `test_cancel_of_a_job_that_is_not_pending_answers_409_naming_its_status`)
- **CFG-JOB-11.** A confirm needs a source job that is a dry run (409
  `Source job is not a dry-run; nothing to promote`) and `success` (409
  `Source dry-run is '<status>'; only successful dry-runs can be promoted`). The order
  is 404 `Apply job not found` for an unknown job (no authority lookup runs), then the
  caller's authority (CFG-AUTH-3) on the job's device, then the two 409s, so a caller
  without authority gets the 403 in every state and learns only that the job exists. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`confirm_dry_run_apply`) \
  Pinned by: `services/inventory/tests/test_confirm_dry_run.py` (`test_confirm_404_when_job_missing`, `test_confirm_409_when_source_is_not_dry_run`, `test_confirm_409_when_dry_run_pending`, `test_confirm_409_when_dry_run_failed`, `test_confirm_non_owner_gets_403_not_409_in_every_refusing_state`, `test_confirm_authorized_non_admin_still_gets_409`, `test_confirm_unknown_job_is_404_before_authority`)
- **CFG-JOB-12.** A confirm writes a new `pending` real job (not a dry run) for the same
  device and version, due 10 seconds from now, carrying the source's `reservation_id`
  and the confirming user as `created_by`, answers 201 with it, leaves the source
  unchanged, and logs `apply_job_promoted_from_dry_run`. A device deleted by another
  request after the confirm read the source makes the foreign key refuse the new job
  at the commit; the source job went with the device (ON DELETE CASCADE), so the write
  is rolled back and answers this route's own 404 `Apply job not found` (issue #1829,
  a decision: the route has no unknown-device refusal of its own). Any other refusal
  propagates, a 500. A device deleted between the commit and the answer's read-back
  (`db_refusal.read_committed`) takes both jobs with it, and the read-back answers the
  same 404. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`confirm_dry_run_apply`, `_commit_new_job`, `_read_back_job`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_confirm_dry_run.py` (`test_confirm_promotes_dry_run_to_real_apply`, `test_confirm_leaves_source_dry_run_intact`, `test_confirm_non_admin_owner_allowed`); `tests/e2e/test_device_config_apply_playwright.py` (`test_dry_run_review_shows_the_transcript_and_confirm_queues_the_real_apply`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_device_deleted_before_a_config_write_commits_answers_its_not_found`, `test_a_device_deleted_between_a_config_write_commit_and_its_read_back_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_device_deleted_before_a_config_write_commits_answers_its_not_found`, `test_a_device_deleted_between_a_config_write_commit_and_its_read_back_answers_404`)
- **CFG-JOB-13.** A confirm repeats none of the schedule-time checks (horizon,
  reservation, driver gate, dry-run support) and does not check device visibility; the
  scheduler's fire-time checks still apply to the new job. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`confirm_dry_run_apply`) \
  Pinned by: `services/inventory/tests/test_device_config_write_rules.py` (`test_confirm_repeats_no_schedule_time_check`)
- **CFG-JOB-14.** The internal summary answers `count`, every job ever scheduled for
  the device, and `names`, the distinct non-empty `description` values of their
  versions, at most `APPLY_JOBS_SUMMARY_NAME_CAP` (20), never a config; an unknown
  device answers `{"count": 0, "names": []}`. \
  Enforced in: `services/inventory/app/routers/apply_jobs.py` (`get_apply_jobs_summary_internal`, `APPLY_JOBS_SUMMARY_NAME_CAP`) \
  Pinned by: `services/inventory/tests/test_apply_jobs_internal_summary.py` (`test_summary_returns_count_and_deduplicated_names`, `test_summary_omits_null_descriptions_but_still_counts_them`, `test_summary_never_leaks_config_contents`, `test_summary_empty_for_unknown_device`, `test_summary_requires_internal_token`, `test_summary_reads_only_this_devices_jobs_and_their_own_versions`, `test_summary_null_description_takes_no_slot_under_the_cap`)

**Out of scope.** The assistant's `schedule_config_apply` tool, which always schedules a
dry run tagged with its reservation (`ai-features.md`, AI-WRITE-3), and how the
classifier uses the summary (`ai-features.md`).

### 8.7 The apply scheduler

**What it does.** A background task in inventory fires due jobs against execution,
re-checking at fire time that the job may still run.

**Surfaces.** `run_scheduler_loop` in
`services/inventory/app/services/apply_scheduler.py`, started by inventory's
`services/inventory/app/main.py`; interval `APPLY_SCHEDULER_INTERVAL_SECONDS`.

**Rules.**

- **CFG-SCHED-1.** The scheduler runs inside every inventory process whose
  `APPLY_SCHEDULER_ENABLED` is true (the default), ticking every
  `APPLY_SCHEDULER_INTERVAL_SECONDS` (30). \
  Enforced in: `services/inventory/app/main.py` (`run_scheduler_loop`); `services/inventory/app/services/apply_scheduler.py` (`run_scheduler_loop`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_run_scheduler_loop_fires_due_jobs`)
- **CFG-SCHED-2.** Each tick runs the stale sweep (CFG-STATE-5), then takes at most 10
  `pending` jobs whose time has come. The ones whose turn has come (below) go first:
  those never put back, oldest `scheduled_for` first, then those put back because a
  check was not answered (CFG-STATE-9), the one tried longest ago first, so waiting jobs
  take turns and take only the places a tick has left (issue #2254). After all of them
  come the jobs behind an untried earlier apply of their device, so a job the claim
  would refuse takes no place from one whose turn has come. The cost: when nine or more
  other jobs whose turn has come are due, the second of two applies of one device due in
  one tick is fired at a later tick. The applies of one device go in the order they were
  due (`scheduled_for`, and at the same instant by id ascending, as in CFG-JOB-8),
  whatever their checks answer: a job is not claimed while an apply of the same device
  due before it is `pending` or `running`, and it is not listed while that one is
  `running` or was put back, so two whose checks are answered can still fire in one
  tick. A job that is not claimed stays as it is and is tried at a later tick. A dry run
  sends nothing to the device, so it neither waits for its turn nor is waited for. The
  order covers the jobs recorded at the claim: a schedule request whose own checks
  outlast its `scheduled_for` can store a job after a later one was sent. An immediate
  apply has no turn: a scheduled apply that is still waiting is sent after it. Cancel
  the waiting job first. The order of sending is the order on the device: a job whose run
  may still be going is `running` (CFG-STATE-10), and execution starts no configure of a
  device while another one runs (CFG-EXEC-22). A tick lists its jobs in a session that ends before any claim, and
  fires them one after another, each in a session of its own, so a job that raises (an
  aborted transaction, a dropped connection, row locks) never fails the claim of the
  next, or holds it up with a lock (issue #1834). \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`run_scheduler_loop`, `_list_due_job_ids`, `_due_jobs`, `_in_turn`, `fire_job`, `_fire_jobs`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_due_jobs_returns_only_pending_and_due`, `test_run_scheduler_loop_fires_due_jobs`, `test_a_batch_whose_first_job_raises_still_claims_and_fires_the_next`); `services/inventory/tests/test_apply_scheduler_unanswered_checks.py` (`test_waiting_jobs_take_turns_and_never_hold_up_one_that_can_be_checked`, `test_a_later_apply_first_tried_when_acl_is_back_waits_for_the_earlier`, `test_a_later_apply_whose_own_check_is_answered_waits_for_the_earlier`, `test_one_missed_answer_does_not_turn_two_applies_of_one_tick_around`, `test_two_applies_of_one_device_due_in_one_tick_both_fire_in_it`, `test_applies_that_wait_their_turn_leave_the_places_of_a_tick`, `test_applies_behind_an_untried_one_leave_a_place_to_another_device`, `test_applies_behind_one_whose_claim_always_raises_leave_a_place_to_a_waiting_job`, `test_the_second_apply_of_a_device_slips_a_tick_when_jobs_in_turn_fill_it`, `test_a_dry_run_has_no_turn_to_wait_for_or_to_give`); `services/inventory/tests/test_apply_job_put_back_live_pg.py` (`test_the_listing_takes_untried_jobs_first_then_the_longest_waiting`, `test_a_job_goes_unless_an_apply_of_its_device_due_earlier_is_not_finished`, `test_two_schedulers_send_the_applies_of_a_device_in_the_order_they_were_due`, `test_a_later_apply_waits_while_another_scheduler_checks_the_earlier`, `test_a_later_apply_waits_for_a_claim_the_sweep_took_back`, `test_a_later_apply_waits_for_one_whose_claim_raised_and_not_for_a_crash`, `test_a_later_apply_waits_for_one_whose_claim_the_database_refused`, `test_applies_that_wait_their_turn_take_no_place_in_a_tick`, `test_applies_behind_an_untried_one_are_listed_after_another_devices_job`, `test_applies_behind_a_refused_claim_are_listed_after_a_waiting_job`); `services/inventory/tests/test_config_apply_races_live_pg.py` (`test_a_claim_that_fails_mid_batch_leaves_the_other_jobs_fired`, `test_a_first_claim_that_fails_holding_the_row_locks_stalls_nothing`)
- **CFG-SCHED-3.** A tick that fails waits twice as long as the last, up to ten
  intervals or 300 seconds, whichever is larger; a good tick resets the wait. \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`run_scheduler_loop`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_run_scheduler_loop_backs_off_on_db_failure_then_recovers`)
- **CFG-SCHED-4.** After its claim a job is checked in this order: its reservation is
  active (when it names one), its creator is still authorized, its version exists, its
  version's stored config nests at most 63 levels (CFG-SCHED-7), its driver can
  configure (CFG-GATE-5); then it is fired. \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`fire_job`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_fire_job_proceeds_when_reservation_active`, `test_fire_job_skips_when_reservation_active_but_creator_unauthorized`)
- **CFG-SCHED-5.** The reservation check reads reservations `GET /internal/{id}` with the
  internal token and 5 seconds and lets the job on only on 200 with `is_active` true. An
  `is_active` of false, or a 404 (no such reservation, as at schedule time, CFG-JOB-4),
  is a no and skips the job with `reservation not currently active`. No token, a
  transport error, another status, a body `read_json_body` refuses, or an `is_active`
  that is not a JSON boolean is not an answer: nothing is fired, and CFG-SCHED-11
  decides (issue #2254). \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`_reservation_active`, `fire_job`, `RESERVATION_INACTIVE_ERROR`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_fire_job_skipped_when_reservation_not_active`, `test_reservation_gate_hits_internal_url`, `test_reservation_gate_lets_no_job_through_when_token_missing`, `test_reservation_gate_lets_no_job_through_on_403`, `test_reservation_active_http_error_is_not_known`, `test_reservation_active_malformed_json_is_not_known`, `test_reservation_active_answer_not_an_object_is_not_known`); `services/inventory/tests/test_apply_scheduler_unanswered_checks.py` (`test_a_no_at_the_first_tick_skips_the_job_at_once`, `test_a_reservation_that_does_not_exist_is_a_no`); `services/inventory/tests/test_peer_body_reads.py` (`test_scheduling_and_firing_fail_closed_on_an_unusable_status_body`)
- **CFG-SCHED-6.** The creator check (CFG-AUTH-7) runs for every job, with or without a
  reservation, and a no, an account that is not active included, skips the job at once
  with `CREATOR_UNAUTHORIZED_ERROR` (`creator no longer authorized for this device`); not
  known fires nothing, and CFG-SCHED-11 decides (issue #2254). \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`_creator_still_authorized`, `fire_job`, `CREATOR_UNAUTHORIZED_ERROR`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_fire_job_skips_when_creator_no_longer_authorized`, `test_fire_job_puts_the_job_back_when_the_authority_check_is_unreachable`, `test_fire_job_positive_control_authorized_creator_fires`); `services/inventory/tests/test_apply_scheduler_unanswered_checks.py` (`test_a_no_at_the_first_tick_skips_the_job_at_once`, `test_a_yes_from_one_service_fires_the_job_while_the_other_is_out`, `test_an_account_that_is_not_active_has_no_authority_at_the_due_time`); `services/inventory/tests/test_peer_body_reads.py` (`test_a_due_jobs_creator_check_is_not_known_on_an_unusable_flag_answer`); `tests/integration/test_config_apply_flow.py` (`test_a_scheduled_apply_follows_its_creators_grant_at_the_due_time`, `test_a_scheduled_apply_fires_only_for_an_active_account`)
- **CFG-SCHED-7.** A job whose version no longer exists fails with
  `config version no longer exists`. A job whose version stores a config nested
  deeper than 63 levels (CFG-VER-3) fails with the immediate apply's fixed text,
  `Stored configuration is nested deeper than 63 levels and cannot be read or
  restored; create a new version to replace it`, through the claim's terminal write
  (CFG-STATE-7), with one `config_version_too_deep` WARNING, and execution is called
  zero times; a version at the bound fires as any other. \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`fire_job`, `_finish`); `services/inventory/app/services/apply_outcome.py` (`stored_config_too_deep`, `STORED_CONFIG_TOO_DEEP_DETAIL`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_fire_job_fails_when_version_was_deleted`, `test_fire_job_fails_a_version_stored_past_the_bound_without_calling_execution`)
- **CFG-SCHED-8.** A job is fired with execution `POST /execute/internal`, the internal
  token, and the wait of CFG-APPLY-7, sending `device_id`, `action` `configure`, `user_id` (the job's
  creator), the version's config as `method_kwargs`, `dry_run`, the job's
  `reservation_id` (null for a job tied to none), so the run carries the reservation and
  its owner can read the transcript (CFG-TX-5) and find the run in the reservation's run
  list, and the job's version id as `config_version_id` (CFG-RUN-7). It also sends `run_id`, the
  id the run is written under, derived from the job and the claim's `claimed_at` so that the
  run can be asked for without a stored id (CFG-STATE-10), and `start_by`, 60 seconds after
  the claim, past which execution does not start the run (CFG-EXEC-23). \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`_post_internal_execute`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_post_internal_execute_sends_the_job_reservation_id`); `services/inventory/tests/test_apply_outcome_settled.py` (`test_each_claim_names_a_run_of_its_own`); `tests/e2e/test_device_config_apply_playwright.py` (`test_schedule_from_the_dialog_queues_a_job_the_scheduler_fires`, `test_dry_run_review_shows_the_transcript_and_confirm_queues_the_real_apply`)
- **CFG-SCHED-9.** The job is `success` only for a 2xx JSON answer whose `status` is
  `SUCCESS` in any case. When how the run ended is not known, or execution did not start it, CFG-STATE-10 decides.
  Otherwise it is `failed` with
  `execution service unreachable (<ClassName>)` (the request was never sent, CFG-APPLY-7), the immediate
  apply's refusal text (400 or more, CFG-APPLY-2),
  `execution returned malformed JSON`, or the run's `error`, else
  `execution returned non-success status` (a missing or null status included). A run id
  that is not a UUID is stored as null. \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`_post_internal_execute`); `services/inventory/app/services/apply_outcome.py` (`unreachable_error`, `refusal_error`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_post_internal_execute_http_error`, `test_post_internal_execute_error_body_not_json`, `test_post_internal_execute_refusal_stores_herd_text_only`, `test_post_internal_execute_success_body_not_json`, `test_post_internal_execute_malformed_run_id_degrades_to_none`, `test_post_internal_execute_non_success_status`, `test_post_internal_execute_missing_status_records_failed`, `test_post_internal_execute_null_status_records_failed`); `tests/e2e/test_device_config_apply_playwright.py` (`test_schedule_from_the_dialog_queues_a_job_the_scheduler_fires`)
- **CFG-SCHED-10.** A successful job sets its version's `last_apply_run_id` when the
  answer named a run, and, unless it was a dry run, moves the device's current config
  pointer to the version, the same record an immediate apply writes (CFG-APPLY-6). A
  failed job, and a successful dry run, leave the pointer where it was. \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`fire_job`, `_record_outcome`); `services/inventory/app/services/apply_outcome.py` (`move_current_config_pointer`, `record_run_on_version`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler.py` (`test_scheduled_apply_moves_pointer_only_on_a_real_success`, `test_a_scheduled_success_that_names_no_run_leaves_the_versions_last_run`); `services/inventory/tests/test_config_apply_races_live_pg.py` (`test_the_two_apply_paths_record_one_version_without_a_deadlock`)

- **CFG-SCHED-11.** A job whose reservation (CFG-SCHED-5) or creator (CFG-SCHED-6) could
  not be checked stays scheduled and is tried again at later ticks (CFG-STATE-9, issue
  #2254), until a try `APPLY_JOB_CHECK_RETRY_SECONDS` (600; 0 to 86400) or more after the
  first unanswered one. The wait is measured from the claim of that first try, not from
  `scheduled_for`, so a job first tried late is kept as long. It ends at a try, not at a
  moment: with a slow peer, or more waiting jobs than a tick takes, the tries lie further
  apart and a job is kept longer than the bound. A later apply of the same device waits
  meanwhile (CFG-SCHED-2). Waiting for a turn is not a try: it marks nothing unanswered,
  and the later job's own wait starts at its own first unanswered try. Each try makes
  every check of CFG-SCHED-4 anew, and its answer decides: a yes fires the job, a no skips
  it with the reason of CFG-SCHED-5 or CFG-SCHED-6, also at a try that comes after the
  bound. A try claimed that long after the first, still without an answer, ends the job
  `skipped` with `could not check in time whether the reservation is active` or `could not
  check in time whether the creator is authorized for this device` (the check that was not
  answered at that try), with `fired_at` set. With 0 the first unanswered try ends it. A
  job that fired late keeps its `scheduled_for` beside its `fired_at`, and while it waits
  it reads `pending`. No dry run or confirmation expires: a job fires the version it names
  whenever its turn comes and its checks pass. A call to execution that may have started a
  run is never repeated: only a job execution says it did not start, or has no run of once
  the claim is stale, is sent again (CFG-STATE-10). A job `skipped` before this rule keeps its row as it is. \
  Enforced in: `services/inventory/app/services/apply_scheduler.py` (`_put_back`, `fire_job`, `RESERVATION_UNCHECKED_ERROR`, `CREATOR_UNCHECKED_ERROR`); `services/inventory/app/config.py` (`Settings`) \
  Pinned by: `services/inventory/tests/test_apply_scheduler_unanswered_checks.py` (`test_the_reasons_are_fixed_and_say_what_was_established`, `test_a_job_whose_check_is_not_answered_waits_and_then_fires_once`, `test_a_no_after_the_wait_skips_the_job_with_the_reason_the_service_gave`, `test_a_check_not_answered_within_the_bound_ends_the_job_with_that_reason`, `test_a_yes_after_the_bound_still_fires_the_job`, `test_a_bound_of_zero_keeps_no_job`, `test_without_an_internal_token_nobody_is_asked_and_the_job_waits`, `test_an_apply_execution_did_not_answer_is_never_repeated`, `test_an_apply_behind_one_that_ends_at_its_bound_has_its_own_wait`, `test_a_wait_outside_its_range_is_refused`, `test_a_wait_inside_its_range_is_taken`); `services/inventory/tests/test_apply_job_put_back_live_pg.py` (`test_two_schedulers_end_a_job_kept_past_the_bound_once`)

**Out of scope.** A limit on how late a job may fire when the scheduler itself was not
running: a due job is tried at the first tick that has a place for it once its turn has
come (CFG-SCHED-2), however late that is.

### 8.8 Running a driver action

**What it does.** An admin can run any method of a device's driver; a user with a
`manage` grant can push a configuration; inventory's scheduler pushes scheduled ones.
Every call is recorded as an execution run.

**Surfaces.** `POST /execute`, `POST /execute/internal`, and `run_driver_action` in
`services/execution/app/services/execution_service.py`. How the driver context is built
is WIRE-DRIVER-6 in `provisioning-and-wiring.md`.

**Rules.**

- **CFG-EXEC-1.** `POST /execute` lets an admin run any action. Any other caller may run
  only `configure` (403 `Admin access required` otherwise) and only with an explicit
  `manage` grant on the device, asked of acl `POST /check` with the caller's own token
  and 5 seconds through the shared closed-by-default reader (CFG-AUTH-4); no token, a
  transport error, a non-200, a body without a JSON boolean `allowed`, or no grant is 403
  `Admin access or device manage grant required`. Owning a reservation does not count. \
  Enforced in: `services/execution/app/routers/executions.py` (`manual_execute`, `_user_has_acl_manage`); `services/common/herd_common/acl.py` (`user_has_grant`) \
  Pinned by: `services/execution/tests/test_router_endpoints.py` (`test_execute_non_admin_status_action_forbidden`, `test_execute_non_admin_configure_without_grant_forbidden`, `test_execute_non_admin_configure_with_grant_succeeds`, `test_execute_non_admin_configure_acl_answer_not_an_object_forbidden`); `services/execution/tests/test_router_direct.py` (`test_acl_manage_false_without_authorization`, `test_acl_manage_false_on_httpx_error`, `test_acl_manage_false_on_non_200`, `test_acl_manage_false_on_malformed_json`, `test_acl_manage_true_when_allowed`, `test_acl_manage_false_when_not_allowed`, `test_acl_manage_false_when_answer_not_an_object`); `services/execution/tests/test_peer_body_reads.py` (`test_an_unusable_flag_answer_is_no_grant_for_a_manual_configure`, `test_a_json_boolean_decides_the_manual_configure_grant`)
- **CFG-EXEC-2.** On `POST /execute` the run is attributed to the token's `sub`; the
  body's required `user_id` is ignored. \
  Enforced in: `services/execution/app/routers/executions.py` (`manual_execute`) \
  Pinned by: `services/execution/tests/test_router_endpoints.py` (`test_manual_execute_overrides_user_id_with_jwt_subject`)
- **CFG-EXEC-3.** On `POST /execute`, after the checks of CFG-EXEC-1 and before any
  device read, run row, or driver call, a `reservation_id` must name a reservation whose
  device set holds the device (any status) and, for a non-admin, one the caller owns;
  admins are exempt from ownership only. It is read from reservations
  `GET /internal/by-device/{device_id}` with the internal token and 5 seconds, which lists
  every holder of the device with its owner (the caller-token `GET /{id}` answers only
  the caller's own reservations, admins included, so it cannot confirm an admin's id).
  A reservation that is not listed, or a non-admin's reservation owned by someone else,
  is 422 `reservation_id must reference a reservation you own that includes this device`
  (an admin's: `reservation_id must reference a reservation that includes this device`);
  no internal token, a transport error, a non-200, a body `read_json_body` refuses, or a body that
  is not a list of objects with string `id` and `user_id` is 503
  `Could not verify the reservation; nothing was run. Retry the request.` An omitted
  `reservation_id` asks nothing. `POST /execute/internal` does not check it (its caller is
  trusted through the internal token). `port_a`, `port_b`, `method_kwargs`, `dry_run`, and
  `config_version_id` are used as sent; the `config_version_id` is only recorded (a retry
  checks it, CFG-RUN-7). \
  Enforced in: `services/execution/app/routers/executions.py` (`manual_execute`, `_assert_execute_reservation`) \
  Pinned by: `services/execution/tests/test_manual_execute_reservation_scope.py` (`test_owner_runs_configure_under_their_own_reservation`, `test_non_admin_cannot_tag_a_run_with_another_users_reservation`, `test_non_admin_cannot_tag_a_run_with_a_reservation_without_the_device`, `test_admin_may_tag_a_run_with_another_users_reservation_holding_the_device`, `test_admin_cannot_tag_a_run_with_a_reservation_without_the_device`, `test_execute_without_a_reservation_asks_nothing`, `test_reservation_check_fails_closed`, `test_reservation_check_without_an_internal_token_fails_closed`, `test_non_admin_without_a_grant_is_refused_before_the_reservation_check`, `test_internal_execute_reservation_is_not_checked`, `test_execute_uses_ports_arguments_and_dry_run_as_sent`); `tests/integration/test_execution_device_scope.py` (`test_execute_refuses_a_reservation_that_does_not_hold_the_device`, `test_execute_accepts_the_callers_reservation_holding_the_device`); `services/execution/tests/test_peer_body_reads.py` (`test_the_execute_reservation_check_fails_closed`)
- **CFG-EXEC-4.** The device and its template are read through inventory's internal
  routes with the internal token and 10 seconds; a 404 is 404 `Device <id> not found` or
  `Template <id> not found`, and any other failure is 503 `Failed to fetch device: <reason>`
  (or template), where the reason is HERD-authored: `upstream service answered HTTP <status>`,
  `upstream service unreachable (<ClassName>)`, `upstream service answered with a malformed body`
  (a body that is not JSON, is nested past the decoder's recursion limit, or is not a
  JSON object), or the exception's class name. The
  exception text goes to the log message only. \
  Enforced in: `services/execution/app/services/execution_service.py` (`fetch_device`, `fetch_template`, `_fetch_inventory_internal`, `_inventory_failure_text`) \
  Pinned by: `services/execution/tests/test_router_endpoints.py` (`test_fetch_device_returns_payload`, `test_fetch_device_404_raises_404`, `test_fetch_device_other_error_raises_503`, `test_fetch_template_404_raises_404`, `test_fetch_template_other_error_raises_503`, `test_fetch_failure_detail_never_carries_foreign_text`); `services/execution/tests/test_peer_body_reads.py` (`test_the_on_demand_reads_answer_503_malformed`)
- **CFG-EXEC-5.** Once the gate (CFG-GATE-4) passes, a call answers 201 with the run
  whatever its outcome; only a refused `configure` input (CFG-EXEC-10) changes the HTTP
  status. A 503 of `POST /execute` is always answered before a run is written or a driver
  called (CFG-EXEC-3, CFG-EXEC-4, CFG-EXEC-21), so it says that nothing was run, which the
  AI commit builds on (AI-COMMIT-16 in `ai-features.md`); a 500 does not say so. Two scans
  hold it: every function of the service that writes a 503 is a named one, and none of those
  is used from the write of the run on, directly or through other functions of the service,
  or by the lease that ends after it. They do not see a status that is not written out (one
  relayed from another service's answer, or worked out), a 503 made outside the service's own
  code (`herd_common`, a library, a proxy), a 503 or a named function under another name (an
  import `as`, a value set outside a function, `getattr`), or a use on an earlier line that
  runs after the run, as in a loop, a lambda, or the end of another context manager. \
  Enforced in: `services/execution/app/routers/executions.py` (`manual_execute`, `internal_execute`) \
  Pinned by: `services/execution/tests/test_api_endpoints.py` (`test_execute_success`, `test_execute_driver_failure`, `test_execute_driver_load_failure`, `test_execute_timeout`); `services/execution/tests/test_execute_503_is_before_the_run.py` (`test_the_functions_of_the_service_that_write_a_503_are_the_ones_named_here`, `test_each_503_of_a_push_comes_before_the_run_is_written`, `test_a_503_is_seen_however_it_is_written`, `test_what_answers_no_503_is_left_alone`)
- **CFG-EXEC-6.** `POST /execute/internal` needs the internal token (500
  `Internal API token not configured` when execution has none, 403
  `Invalid internal token` when the header is missing or wrong), runs only `configure`
  (422 `internal execute is restricted to action='configure'`, fixed text that never
  holds the submitted action; issue #1458: it ended `; got '<action>'`, and a lone
  surrogate in the action made the 422 a 500), and attributes the run to the body's
  `user_id`. A body holding a lone surrogate anywhere is the shared 422, one
  `string_unicode` item at `["body"]` (OPS-VALID-6 in `operations-and-observability.md`), answered when the
  body is read, before the token check, and nothing runs. \
  Enforced in: `services/execution/app/routers/executions.py` (`internal_execute`, `_require_internal_token`, `INTERNAL_EXECUTE_ACTION_DETAIL`) \
  Pinned by: `services/execution/tests/test_router_endpoints.py` (`test_internal_execute_uses_internal_token`, `test_internal_execute_rejects_non_configure_action`, `test_internal_execute_with_a_lone_surrogate_action_is_422_and_runs_nothing`, `test_require_internal_token_rejects_missing`, `test_require_internal_token_errors_when_not_configured`)
- **CFG-EXEC-7.** The run's `input_params` is the driver context with every entry the
  password exclusion withholds replaced by `***REDACTED***`, plus the keys CFG-EXEC-8
  and CFG-RUN-6 add. The exclusion never removes a value the context builder wrote
  (`build_context` reports the keys it wrote on that call, issue #1785).
  `extract_password_keys(template, context)` names two kinds of key, as a
  `driver_sandbox.PasswordKeys`. The key of every template field that counts as
  `password` (type `password`, or a type that is missing or outside `string`, `number`,
  `boolean`, `dropdown`) withholds every entry whose key matches it in any case, as
  `herd_common.field_masking.any_case_match` compares keys (the same form under
  `str.upper`, the environment's naming, or under `str.casefold`), a field the template
  types otherwise under that other spelling included. Every field entry of that context whose stored key the template does not
  define as a field and that `herd_common.field_masking.keys_treated_as_password`
  treats as password-typed (INV-RED-4 in `inventory.md`) withholds that entry by its own
  key only (`PasswordKeys.exact`): on a device template, every such key (a field
  renamed, re-cased, or removed after the value was stored, or a key never in any
  template); on a dynamic template, only such a key that equals a password field's key
  in another case, since a recipe's returned instance attributes are stored without a
  template field. When the template does not name its fields (INV-TPL-34, the rule's
  `FIELDS_UNKNOWN`), every field entry is withheld, on every template type; the driver
  still receives every value in its context (CFG-SBX-3). So a field the template defines as a known non-password type keeps
  its value in the stored input and in its environment variable beside a stored key
  that differs from it only in case, while a `password` field's every spelling is
  withheld (issue #1796). Every site that builds a context passes that context to
  `extract_password_keys` and keeps its result (the guard's limits are in its
  docstring). The run's log record carries the context's key names only (issue #905). \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`, `redact_context_for_logging`, `extract_password_keys`, `build_context`); `services/execution/app/services/driver_sandbox.py` (`withheld_context_keys`, `PasswordKeys`, `DriverContext`); `services/common/herd_common/field_masking.py` (`keys_treated_as_password`, `password_field_keys`, `any_case_match`) \
  Pinned by: `services/execution/tests/test_api_endpoints.py` (`test_execute_success`); `services/execution/tests/test_execution_service.py` (`test_redact_context`, `test_extract_password_keys`, `test_extract_password_keys_names_every_field_entry_the_template_does_not_type`); `services/execution/tests/test_field_data_exclusion_guard.py` (`test_the_exclusion_takes_the_context_it_judges_as_a_required_argument`, `test_every_built_context_is_judged_by_the_exclusion_and_field_data_is_read_where_listed`, `test_the_scan_fails_on_a_site_that_judges_another_context_or_reads_field_data`, `test_a_union_with_the_secret_keys_and_a_later_union_are_kept`, `test_the_scan_accepts_the_context_passed_by_keyword`); `services/execution/tests/test_untyped_field_entries.py` (`test_a_typed_field_beside_a_stored_key_the_template_does_not_define`, `test_a_text_field_beside_its_key_upper_cased_keeps_its_variable`, `test_on_a_dynamic_template_only_a_password_fields_other_spelling_is_withheld`, `test_a_password_field_still_withholds_every_spelling_of_its_key`, `test_a_recipe_attribute_either_fold_joins_to_a_password_key_is_withheld`, `test_a_password_fields_key_matches_a_typed_field_either_fold_joins_to_it`, `test_a_field_with_no_type_withholds_a_typed_field_spelled_like_it_in_another_case`, `test_password_keys_keeps_exact_through_a_union_with_it_on_the_left_or_a_frozenset`, `test_a_union_assignment_rebinds_to_a_union_that_matches_the_added_keys_in_any_case`, `test_password_keys_has_no_method_that_changes_it_in_place`, `test_a_key_given_both_ways_is_matched_in_any_case`, `test_any_other_set_operation_matches_every_member_in_any_case`, `test_every_field_entry_is_withheld_when_the_template_does_not_name_its_fields`, `test_a_dynamic_template_with_no_password_field_withholds_no_entry`); `services/execution/tests/test_driver_context_metadata_keys.py` (`test_a_password_field_named_like_device_metadata_keeps_the_metadata_in_the_child`, `test_a_device_field_spelled_otherwise_than_its_password_template_field_stays_out_of_the_child`, `test_the_device_builders_exclusion_only_adds_protection_to_main`, `test_the_device_builders_exclusion_only_adds_protection_to_main_for_odd_inputs`, `test_a_builder_without_its_optional_inputs_excludes_every_name_it_did_not_write`); `services/execution/tests/test_password_exclusion_call_sites.py` (`test_run_driver_action_keeps_password_fields_named_like_recipe_keys_out`, `test_the_l1_wiring_apply_keeps_password_fields_named_like_recipe_keys_out`, `test_the_vlan_definition_op_keeps_password_fields_named_like_recipe_keys_out`, `test_the_l2_membership_apply_keeps_password_fields_named_like_recipe_keys_out`, `test_the_l3_route_apply_keeps_password_fields_named_like_recipe_keys_out`, `test_run_driver_action_carries_a_text_field_beside_its_key_upper_cased`, `test_run_driver_action_on_a_dynamic_instance_carries_its_recipe_attributes`)
- **CFG-EXEC-8.** A non-empty `method_kwargs` is stored in `input_params` under
  `method_kwargs` only as a masked copy, for every action, and the copy holds no value
  the mask recognizes; a value it does not recognize is stored as sent (the limits are
  in section 13). The mask (`config_redaction.py`, whose module docstring states each
  rule exactly) has three rules. A value under a key is `[redacted]` when the key's name
  matches the log formatter's credential key pattern or any part of the normalized key
  (split at case changes and at every character other than a letter or digit,
  lowercased) is one of `password`, `passwd`, `passphrase`, `secret`, `community`, `key`,
  `md5`, `authentication`, `auth`, `phash`, `psk`, `token`, `bearer` (so
  `authentication-key`, `key_string`, `pre_shared_key`, and `tacacsKey` are masked). A
  string of at most 256 KiB that is a JSON object, array, or string (a run's `output`
  is JSON text) is masked as that value and written back as JSON. Any other string is
  cut into lines and JSON-escaped lines (at a newline and at the two-character `\n`,
  `\r`, `\r\n`, so an oversized or cut JSON document is still read), and in each a
  `scheme://user:x@` password is masked (every quantifier bounded) and then everything
  after the first credential keyword token becomes `[redacted]`: one of those words or
  `key-string`, alone or after a prefix ending in `-` or `_` (`hashed-password`,
  `pre-shared-key`, `wpa-psk`, `tcp-md5-auth`), starting the line or after white space,
  one of `"{[(,;?&<>`, or a JSON escape (`\n`, `\r`, `\t`, `\"`), and followed by white
  space, `:`, `=`, a quote, `<`, `>`, a backslash, or the end of the line (`Password: x`,
  `PASSWORD=x`, `key:x`, `\"password\": \"x\"` are masked). After a single quote a
  keyword counts only when the quote closes before `:` or `=` (Python's
  `{'password': 'x'}` is masked; a refusal's `['password']:` or `field 'password'` is
  not). An XML element named by a keyword (`<password>x</password>`, PAN-OS
  `<phash>`, NETCONF `<password>`) has only its text masked and the line is searched on.
  Issue #1464 added `authentication`, `auth`, `phash`, `psk`, `token`, and `bearer`, the
  key-part rule, the punctuation, escape, XML, and repr forms, embedded JSON, and URL
  passwords; `authentication` and `auth` also mask the mode word after
  `ip ospf authentication`. The cost is linear in the text's length (section 13).
  The assistant's tools that relay a stored config version or a run row apply the same
  mask before the text reaches a model provider (`ai-features.md`, AI-TOOL-12).
  `method_kwargs_redacted` records whether anything was masked, and a
  `config_version_id` the caller sent is stored beside it. The driver receives the
  arguments as sent. \
  Enforced in: `services/execution/app/services/execution_service.py` (`create_execution_run`); `services/common/herd_common/config_redaction.py` (`redact_config`, `redact_command_text`, `key_is_credential`, `_KEY_PARTS`, `_KEYWORD_IN_LINE`, `_URL_USERINFO`, `_SEGMENT_BREAK`, `_redact_segment`, `_embedded_json`, `_MAX_EMBEDDED_JSON_CHARS`) \
  Pinned by: `services/execution/tests/test_run_arguments_storage.py` (`test_configure_run_stores_no_credential_value_from_an_frr_config`, `test_run_without_credentials_stores_its_arguments_as_sent`, `test_internal_execute_records_the_config_version`, `test_create_execution_run_masks_any_action_arguments`); `services/common/tests/test_config_redaction.py` (`test_frr_config_keeps_no_credential_value`, `test_value_under_a_credential_named_key_is_masked_whole`, `test_configuration_without_credentials_is_unchanged`, `test_words_that_only_contain_a_keyword_are_not_keywords`, `test_frr_lines_whose_secret_follows_an_authentication_keyword_are_masked`, `test_a_line_that_ends_at_an_authentication_keyword_is_unchanged`, `test_words_that_only_contain_auth_are_not_keywords`, `test_known_limits_are_left_as_written`, `test_keys_the_line_keywords_name_are_masked_as_keys`, `test_keys_whose_parts_are_not_keywords_are_left_alone`, `test_a_keyword_with_punctuation_attached_masks_its_value`, `test_ordinary_colons_and_equals_are_left_alone`, `test_new_keywords_mask_the_rest_of_their_line`, `test_a_url_password_is_masked`, `test_json_inside_a_string_is_masked_as_a_structure`, `test_json_without_credentials_is_kept_byte_for_byte`, `test_text_that_only_looks_like_json_is_line_masked`, `test_embedded_json_is_bounded_in_size_and_depth`, `test_json_escaped_text_is_masked_like_raw_text`, `test_escaped_text_the_parser_cannot_read_is_masked_per_escaped_line`, `test_an_escaped_line_break_ends_the_masked_value`, `test_json_over_the_parse_bound_is_still_masked_line_by_line`, `test_xml_elements_named_by_a_keyword_have_their_text_masked`, `test_xml_elements_without_text_or_closing_tags_are_left_alone`, `test_a_python_repr_is_masked_but_a_quoted_field_name_is_not`); `services/common/tests/test_config_redaction_cost.py` (`test_masking_cost_grows_linearly`)
- **CFG-EXEC-9.** A driver load failure ends the run `FAILED` with
  `driver load failed: <ClassName>` (the class of what reading the archive or the
  download raised when there is one, `load_failure_class`); the log line names the same
  class and holds the load error's own text, which the service writes (CFG-SBX-13). \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`); `services/execution/app/services/driver_loader.py` (`driver_load_failure_text`) \
  Pinned by: `services/execution/tests/test_driver_load_sanitize_run.py` (`test_run_driver_action_download_failure_stores_class_name_only`, `test_run_driver_action_extraction_failure_stores_class_name_only`, `test_run_driver_action_validate_parse_failure_stores_class_name_only`); `services/execution/tests/test_api_endpoints.py` (`test_execute_driver_load_failure_never_returns_foreign_text`); `services/execution/tests/test_execution_service_edges.py` (`test_driver_load_failure_log_names_the_cause_class`)
- **CFG-EXEC-10.** A `configure` call's `method_kwargs` is validated as 8.3 says; a
  refusal ends the run `FAILED` with the validator's message and answers 422 with the
  same text, which holds no value from the configuration (CFG-SCHEMA-4, and CFG-SCHEMA-17
  for one the schema check does not cover), in the row,
  the answer, the run list, or a log line. Before it is stored, the message's reason
  is masked as CFG-EXEC-8 masks a string (`redact_command_text`); its prefix, which
  holds the device's name, is kept as written, so a name such as `core key switch`
  never cuts the refusal short and execution's text equals inventory's for the same
  refusal. Other actions are not validated. \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`, `_drive_run`) \
  Pinned by: `services/execution/tests/test_router_endpoints.py` (`test_manual_execute_validates_configure_kwargs`, `test_internal_execute_validates_configure_kwargs`, `test_manual_execute_skips_validation_for_non_configure_actions`); `services/execution/tests/test_config_refusal_text.py` (`test_refused_configure_never_carries_a_config_value`, `test_a_refusal_text_that_holds_a_credential_line_is_masked_before_it_is_stored`, `test_a_device_name_with_a_credential_keyword_keeps_the_whole_refusal`); `services/execution/tests/test_execution_service_edges.py` (`test_configure_refusal_names_the_device_on_both_validation_paths`); `services/inventory/tests/test_device_configs.py` (`test_refusal_for_a_device_name_with_a_credential_keyword_is_the_shared_text`)
- **CFG-EXEC-11.** A driver that raised is recorded as `driver raised <ClassName>`, its
  message logged by its length (CFG-SBX-13); a failure the driver returned keeps the driver's own `error`, or
  `driver reported failure` when it gave none. \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`, `driver_result_failed`); `services/execution/app/services/driver_sandbox.py` (`execute_driver_method`, `driver_raised_text`) \
  Pinned by: `services/execution/tests/test_execution_service_edges.py` (`test_run_driver_action_raised_exception_stores_class_name_only`, `test_a_raise_is_logged_by_class_and_length_with_the_run_id`, `test_run_driver_action_returned_failure_keeps_driver_message`, `test_run_driver_action_driver_result_failure_without_error_message`)
- **CFG-EXEC-12.** A failure to store the command transcript is logged and does not
  change the run's outcome, and a transcript row the database refuses costs only that
  row. The rows are flushed together in a savepoint; when the database refuses that
  flush, the savepoint alone is rolled back and each row is flushed again in a savepoint
  of its own, so every row that can be stored is kept, a refused row's `seq` is left as
  a gap, and the session still records the run's outcome, never leaving the run
  `RUNNING`. The retry is logged at INFO (`Command-log batch the database refused is
  retried row by row`, with `row_count` and the batch error's class, `error_class`);
  when at least one row is then refused, and only then, a WARNING
  (`Command-log rows the database refused were not stored`) gives the counts
  (`row_count`, `refused_count`) and the refused rows' error class names
  (`error_classes`), never a value; a
  failure that still escapes the insert is logged by the run with the error's class
  only (`error_class`), never its text, which can quote a value of the row. The transcript
  is written before the run's result, so a write of it still going after 20 seconds, on a
  connection that went silent for one, is cut and the transcript is lost (issue #2386). A row
  that is not an object, or whose `command` is missing or falsy, is skipped with a
  warning naming the row's type, never its content; a transcript line that is not one
  JSON document (a decode error, an integer past the digit limit, nesting past the
  recursion limit) is skipped with a warning naming its line number and the error's
  class; a byte that is not UTF-8 is read as a surrogate code point, which CFG-EXEC-15
  escapes. Before issue #1764 a failed flush left the session unusable and the run
  ended `FAILED` with `execution failed: PendingRollbackError`; before issue #1804 one
  refused row took the whole transcript back, and a transcript file that was not UTF-8
  or held a line nested past the recursion limit failed the run. \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`, `_store_transcript`, `insert_command_log`); `services/execution/app/services/driver_sandbox.py` (`_read_transcript`) \
  Pinned by: `services/execution/tests/test_run_result_write.py` (`test_a_transcript_write_that_hangs_is_cut_after_twenty_seconds`); `services/execution/tests/test_driver_call_connection_live_pg.py` (`test_a_write_after_the_call_that_hangs_costs_the_result_nothing`); `services/execution/tests/test_execution_service_edges.py` (`test_run_driver_action_command_log_failure_swallowed`); `services/execution/tests/test_driver_values_storable.py` (`test_a_row_the_database_refuses_costs_only_itself`, `test_a_refused_batch_whose_rows_all_store_logs_the_retry_and_no_refusal`, `test_a_row_with_no_command_or_that_is_not_an_object_is_skipped`, `test_a_transcript_file_that_is_not_utf8_or_not_json_costs_only_its_own_lines`, `test_a_transcript_of_every_value_class_keeps_every_row_it_can`); `services/execution/tests/test_driver_text_nul_live_pg.py` (`test_a_row_postgres_refuses_costs_only_itself`, `test_a_transcript_of_every_value_class_keeps_every_row_on_postgres`)
- **CFG-EXEC-13.** The start-of-run log line carries the context's key names and the
  keyword arguments' key names, never their values. \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`) \
  Pinned by: `services/execution/tests/test_execution_service_edges.py` (`test_run_driver_action_start_log_omits_method_kwargs_values`, `test_run_driver_action_start_log_emits_context_keys_not_values`)
- **CFG-EXEC-14.** `POST /execute` and `POST /execute/internal` whose `action`,
  `port_a`, or `port_b` holds a NUL character answer 422 with one item `{"type":
  "text_holds_nul", "loc": ["body", "<field>"], "msg": "Value holds a NUL character,
  which no database column takes"}` before any device read, run row, or driver call;
  so do the run list's `status` filter and the config-schema read's `sha256`, at
  `["query", "<name>"]`, before any query. Each is written to, or compared with, a
  text column of the run or the driver cache, which PostgreSQL refuses a NUL in
  (SQLSTATE 22021); before issue #1764 each answered 500. So does a `method_kwargs`
  in which any string or key, at any depth, holds a NUL (`loc` `["body",
  "method_kwargs"]`), before any device read: it is stored in a `json` column, which
  holds a NUL escape, but the driver turns its arguments into the command lines its
  transcript stores in `execution_command_log.command`, a text column. The fields
  forwarded as `method_kwargs` refuse it at their own request: a device configuration
  version's `config` (INV-COL-6) and a commit device's `config` (AI-TEXT-1). \
  Enforced in: `services/execution/app/schemas/execution.py` (`ManualExecuteRequest`); `services/execution/app/routers/executions.py` (`list_runs`, `get_driver_config_schema_endpoint`); `services/common/herd_common/column_text.py` (`ColumnText`, `refuse_nul_deep`, `NUL_TEXT_TYPE`, `NUL_TEXT_MESSAGE`) \
  Pinned by: `services/execution/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_an_execute_with_a_nul_is_a_422_before_any_run`, `test_a_filter_holding_a_nul_is_a_422_naming_it`, `test_method_kwargs_holding_a_nul_anywhere_is_a_422_before_any_run`)
- **CFG-EXEC-15.** Every value a driver produces that a column stores is made storable
  there by one conversion, `driver_sandbox.storable_driver_value(value, column)`,
  whatever its type (issue #1804): in a text column a string is kept, any other value
  is stored as its JSON text (`json.dumps` with its ASCII escapes, as the run's
  `output` is stored), each NUL character becomes the six characters `\u0000`
  (`NUL_MARKER`, its JSON escape) and each surrogate code point its six-character JSON
  escape (`\ud800`), and a value longer than a `varchar` column's width n is then cut
  after the last whole piece that fits in n, a piece being one character or one escape
  (the helper's own or one `json.dumps` wrote), so the cut never splits an escape and
  the value may be shorter than n: in `exit_status` (`varchar(20)`) `"x" * 14` and a NUL
  is stored whole, 20 characters, and `"x" * 15` and a NUL, or `"x" * 19` and a NUL or
  a surrogate, is stored as its x characters alone. The escape comes before the cut,
  since an escape after it would make a value at the width longer than the column; in an
  `integer` column an int within PostgreSQL's `integer` range is kept, a finite float is
  rounded and kept when the result is in that range, and every other value (a bool,
  text, an object, a number past the range) is stored as null. The values are the
  `error` a driver returned with a falsy `success`, which a run, a recipe step's run,
  and a wiring row's `last_error` store (a missing or falsy one, None, an empty string,
  0, false, or an empty list or object, is `driver reported failure`), and each field of
  a transcript row: `command`, `response`, `exit_status` (a missing or falsy one is
  `ok`), and `duration_ms`. A driver builds that text itself (a
  command from its arguments, a device's own answer), so no request refusal can stop
  it, and PostgreSQL refuses a NUL in a text value (SQLSTATE 22021) while asyncpg
  refuses a lone surrogate, an object, a list, and a number for a text column and a
  number past the range for an `integer` one; before issue #1764 such a run ended
  `FAILED` with `execution failed: <ClassName>` in place of its outcome and its text,
  and before issue #1804 so did a driver error that was not a string or held a lone
  surrogate. The run's `output` is stored as JSON, whose escapes store every value. A
  driver-produced value the package validation report sends gets the same escapes and
  no cut (CFG-VAL-9). An
  `instance_ref` is an identity and is never converted: one the column cannot store
  unchanged is no ref (DYN-RESULT-2). A dynamic instance's `error` is never written
  with a driver value. \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`NUL_MARKER`, `INTEGER_COLUMN_MIN`, `INTEGER_COLUMN_MAX`, `storable_driver_value`); `services/execution/app/services/execution_service.py` (`driver_result_failed`, `insert_command_log`) \
  Pinned by: `services/execution/tests/test_driver_text_nul.py` (`test_the_marker_is_the_json_escape_of_a_nul`, `test_driver_text_has_each_nul_replaced_and_nothing_else`, `test_a_transcript_row_is_read_as_parsed`, `test_the_error_a_driver_returned_comes_back_with_each_nul_replaced`, `test_a_dry_run_whose_driver_builds_a_nul_ends_success_with_the_marker_stored`, `test_a_failure_whose_driver_error_holds_a_nul_ends_failed_with_the_marker`, `test_a_response_that_is_not_text_is_stored_as_its_json_text`); `services/execution/tests/test_driver_values_storable.py` (`test_every_sink_gets_a_storable_value_of_every_class`, `test_the_sinks_are_every_text_and_integer_column_a_driver_value_reaches`, `test_the_error_a_driver_returned_is_storable_text_of_every_class`, `test_a_falsy_driver_error_is_the_fixed_text`, `test_insert_command_log_stores_a_row_of_every_value_class`, `test_a_driver_error_of_any_class_fails_the_run_with_the_drivers_text`); `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_a_driver_error_that_is_not_storable_text_lands_as_text_on_the_failed_row`); `services/execution/tests/test_driver_text_nul_live_pg.py` (`test_postgres_refuses_a_nul_in_a_transcript_command`, `test_a_dry_run_whose_driver_builds_a_nul_ends_success_with_the_marker_stored`, `test_a_driver_error_holding_a_nul_is_stored_with_the_marker`, `test_a_driver_error_of_any_class_is_stored_as_text_on_postgres`, `test_each_sink_refuses_the_raw_value_and_takes_the_converted_one`)
- **CFG-EXEC-16.** `POST /execute` and `POST /execute/internal` whose `action` is longer
  than 50 characters, or whose `port_a` or `port_b` is longer than 255, answer 422 with
  one item `{"type": "string_too_long", "loc": ["body", "<field>"], "msg": "String
  should have at most <n> characters"}` before any device read, run row, or driver
  call. Each is written to its column of the run (`execution_runs.action`
  `varchar(50)`, `port_a` and `port_b` `varchar(255)`), which PostgreSQL holds to its
  width (SQLSTATE 22001); before issue #1803 such a value answered 500 when the run row
  was written. A value of exactly the column's width, counted in characters, is taken.
  The run list's `status` filter is only compared with `execution_runs.status` and is
  not bounded: an over-long value matches no run. \
  Enforced in: `services/execution/app/schemas/execution.py` (`ManualExecuteRequest`); `services/execution/app/models/execution_run.py` (`ACTION_MAX_LENGTH`, `PORT_MAX_LENGTH`); `services/common/herd_common/column_text.py` (`column_text`, `written_to`, `classification_problems`) \
  Pinned by: `services/execution/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_a_field_at_its_column_length_passes_and_one_more_is_the_one_item`, `test_an_execute_one_past_a_column_is_a_422_before_any_run`, `test_an_execute_at_each_column_length_reaches_the_run_unchanged`); `services/execution/tests/test_request_column_bounds_live_pg.py` (`test_an_execute_one_past_a_column_is_a_422_with_no_statement`, `test_postgres_takes_a_run_at_the_column_length_and_refuses_one_more`, `test_an_over_long_status_filter_matches_no_run`)
- **CFG-EXEC-17.** Every on-demand path that drives a device reads it through
  `fetch_device` (`POST /execute`, `POST /execute/internal`, `POST /runs/{id}/retry`,
  the device check of OPS-HEALTH-7, and the health poll of OPS-POLL-7), which refuses a
  device inventory answered with `field_data_withheld` true (INV-DEV-19) with 409
  `{"error": "device_field_data_withheld", "message": "Inventory answered this device
  without part of its stored field_data, which is nested too deeply to answer, so no
  action can run against it until an admin replaces its field_data."}`, after the
  device read and before the template read, any run row, any driver load, and any
  driver call; a driver given that device's context would run with fields missing. It
  logs one WARNING with `action` `device_field_data_withheld_refused` and `device_id`.
  The refusal is permanent for the row, like `device_has_no_driver` (CFG-GATE-4): the
  routes answer it as a 409, inventory's apply paths record it as a failed apply with
  the message (CFG-APPLY-2, CFG-SCHED-9), and the health poll records the read as failed,
  `UNREACHABLE` (OPS-POLL-7), never `HEALTHY`. An answer with no `field_data_withheld`
  key reads as false and any value but a missing key or `false` reads as withheld.
  Upgrade execution with or before inventory: a new inventory beside an execution from
  before issue #1842 has its key ignored, so a withheld device is driven with fields
  missing, while a new execution beside an inventory from before the field gets no key
  and drives every device as before. The one check is
  `device_field_data_withheld`, which the wiring applies use too (WIRE-DRIVER-9). \
  Enforced in: `services/execution/app/services/execution_service.py` (`fetch_device`, `device_field_data_withheld`, `FIELD_DATA_WITHHELD_KEY`, `DEVICE_FIELD_DATA_WITHHELD_MESSAGE`) \
  Pinned by: `services/execution/tests/test_device_field_data_withheld.py` (`test_the_one_check_reads_a_missing_key_and_false_as_not_withheld`, `test_a_route_refuses_a_withheld_device_before_any_run_or_driver`, `test_a_route_drives_the_same_device_when_nothing_is_withheld`, `test_the_health_poll_records_a_withheld_device_unreachable_and_drives_nothing`, `test_the_health_poll_drives_the_same_device_when_nothing_is_withheld`)
- **CFG-EXEC-18.** `POST /execute` and `POST /execute/internal` whose `method_kwargs`
  nests deeper than 63 levels (`JSON_OBJECT_MAX_DEPTH`, the object itself level 1)
  answer 422 with one item `{"type": "json_too_deep", "loc": ["body",
  "method_kwargs"], "msg": "Value is nested deeper than 63 levels"}` before any device
  read, run row, or driver call; arguments of 63 levels are taken and handed to the
  driver whole. It is the bound every stored JSON object takes (`refuse_too_deep`) and
  the bound inventory holds a configuration version's `config` to (INV-COL-7), which
  its apply paths forward as `method_kwargs`, so every configuration inventory forwards
  is taken. A commit device's `config` (AI-TEXT-1) is judged against the registry before anything
  is booked (AI-COMMIT-3), which refuses any config nested that deep. The NUL refusal of
  CFG-EXEC-14 comes first: arguments both too deep and holding a NUL answer its item
  alone. The sandbox writes the arguments to a JSON file for the driver child, and that
  `json.dump` raises `RecursionError` past about 990 levels; before issue #1915
  arguments nested 300 levels answered 201, and past that limit the run ended `FAILED`
  with `execution failed: RecursionError`. A retry is not a request for arguments: it
  hands the driver the arguments it recovers (CFG-RUN-7) and is not bounded here
  (CFG-RUN-9). \
  Enforced in: `services/execution/app/schemas/execution.py` (`ManualExecuteRequest`); `services/common/herd_common/json_depth.py` (`refuse_too_deep`, `nested_deeper_than`) \
  Pinned by: `services/execution/tests/test_method_kwargs_depth.py` (`test_every_request_object_field_is_guarded_by_the_depth_bound`, `test_arguments_at_the_bound_are_taken_and_reach_the_driver_whole`, `test_arguments_past_the_bound_are_the_one_422_before_any_device_read_or_run`, `test_a_nul_in_arguments_past_the_bound_is_still_the_nul_refusal`); `tests/integration/test_deep_values.py` (`test_an_execute_with_arguments_past_the_bound_is_refused_and_writes_no_run`)
- **CFG-EXEC-19.** A port action (`connect_ports`, `disconnect_ports`, `add_to_vlan`,
  `remove_from_vlan`) run through `POST /execute` or a run retry (`POST /runs/{id}/retry`)
  that names a protected port, an end of a shared connection as cabling reports it (ADR
  0019, BB-PROT-3 and BB-PROT-4), is refused 409 before any run row is written or driver
  loaded: a connect or a VLAN add with
  `{"error": "port_protected", "message": "A port this action names is protected: it is an end of a shared connection, and HERD never connects it or adds it to a VLAN."}`,
  a disconnect or a VLAN removal with the same key and the message `A port this action
  names is protected: it is an end of a shared connection, and HERD removes it from a
  cross-connect or a VLAN only to undo its own wiring, never from a manual run or a run
  retry.` The device's protected ports are read first (CFG-EXEC-21), then the ports
  judged: every `port`, `port_a`, and `port_b` the driver would receive, the body's
  `port_a` and `port_b` merged under `method_kwargs`. A name matches a protected port
  when the two are equal once surrounding spaces are dropped and case is folded, so
  `ETH1` and ` eth1` match `eth1`; a vendor alias (`Et1` for `eth1`), a range
  (`eth1-2`), or a list inside one string is not recognized, and such a call runs. This
  comparison is the manual paths' alone: wiring compares names exactly (WIRE-PROT-10), so
  on a device that holds both `ETH1` and `eth1` a manual call on `eth1` is refused while
  `ETH1` is protected, and wiring still drives `eth1`. A dry run is judged the same way. The answers are fixed text, never a port name or an
  action the caller sent. A port action naming no protected port runs as before, and an
  action that is not a port action reads nothing from cabling. \
  Enforced in: `services/execution/app/services/execution_service.py` (`run_driver_action`, `_assert_ports_unprotected`, `PROTECTED_PORT_BUILD_DETAIL`, `PROTECTED_PORT_UNDO_DETAIL`); `services/execution/app/services/protected_ports.py` (`clear_port_operation`, `named_ports`, `port_name_key`) \
  Pinned by: `services/execution/tests/test_protected_ports.py` (`test_a_protected_port_is_matched_without_regard_to_case_or_spaces`, `test_the_protected_set_is_matched_without_regard_to_case_too`, `test_folded_names_refuse_a_case_cousin_of_a_protected_port`, `test_an_alias_a_range_or_a_list_is_not_recognized`); `services/execution/tests/test_protected_port_manual.py` (`test_a_build_on_a_protected_port_is_refused_409`, `test_a_case_cousin_of_a_protected_port_is_refused_on_the_manual_path`, `test_a_removal_on_a_protected_port_is_refused_409`, `test_a_protected_port_is_matched_without_regard_to_case_or_spaces`, `test_a_vendor_alias_of_a_protected_port_is_not_recognized`, `test_a_dry_run_on_a_protected_port_is_refused_409`, `test_an_ordinary_port_runs_as_before`, `test_an_action_that_is_not_a_port_action_reads_nothing`, `test_a_run_retry_on_a_protected_port_is_refused_409`, `test_a_run_retry_on_an_ordinary_port_runs`); `services/execution/tests/test_protected_port_call_sites.py` (`test_the_manual_choke_writes_no_run_and_loads_no_driver_for_a_protected_port`, `test_run_driver_action_asks_for_the_decision_before_the_run_row`, `test_drive_run_is_reached_only_from_run_driver_action`)
- **CFG-EXEC-20.** A port action whose arguments name a port other than as a string under
  `port`, `port_a`, or `port_b`, or hold a key other than those three, `vlan_id`, and
  `tag`, cannot be checked: on a device with at least one protected port it is refused
  422 `This device has a protected port, so a port action on it must name its ports only
  as port, port_a, or port_b, each a string, beside vlan_id and tag; these arguments
  cannot be checked for protected ports, so nothing was run` after the read and before a
  run row is written or a driver is loaded. On a device with no protected port it runs
  with its arguments as they are, as it did before the check existed, since no naming
  can reach a protected port the device does not have. \
  Enforced in: `services/execution/app/services/execution_service.py` (`_assert_ports_unprotected`, `PORT_ARGUMENTS_UNJUDGEABLE_DETAIL`); `services/execution/app/services/protected_ports.py` (`named_ports`, `OTHER_PORT_ACTION_KEYS`, `clear_port_operation`, `PortClearance`) \
  Pinned by: `services/execution/tests/test_protected_port_manual.py` (`test_arguments_the_check_cannot_read_are_422_on_a_device_with_a_protected_port`, `test_any_arguments_pass_on_a_device_with_no_protected_port`, `test_arguments_the_check_cannot_read_are_503_when_cabling_gives_no_answer`); `services/execution/tests/test_protected_ports.py` (`test_named_ports_cannot_judge_a_port_outside_the_contract`, `test_ports_that_cannot_be_judged_are_refused_on_a_device_with_a_protected_port`, `test_ports_that_cannot_be_judged_are_cleared_on_a_device_with_none`, `test_ports_that_cannot_be_judged_need_the_read`)
- **CFG-EXEC-21.** The protected-port read of CFG-EXEC-19 is one
  `GET /internal/protected-ports` to cabling for the device and fails closed: a
  transport error, any status but 200 (a 404 included), or a body that does not hold
  exactly one entry for the device answers 503 `Could not read the device's protected
  ports from cabling; nothing was run. Retry the request.`, a removal and a call whose
  arguments cannot be checked too, with no run row and no driver load (ADR 0019,
  BB-PROT-5). \
  Enforced in: `services/execution/app/services/execution_service.py` (`_assert_ports_unprotected`, `PROTECTED_PORTS_UNAVAILABLE_DETAIL`); `services/execution/app/services/wiring/upstream.py` (`fetch_protected_ports`, `ProtectedPortsUnavailable`) \
  Pinned by: `services/execution/tests/test_protected_port_manual.py` (`test_no_answer_from_cabling_is_503_with_nothing_run`, `test_a_removal_is_503_too_when_cabling_gives_no_answer`, `test_arguments_the_check_cannot_read_are_503_when_cabling_gives_no_answer`, `test_a_run_retry_is_503_when_cabling_gives_no_answer`)
- **CFG-EXEC-22.** A device runs at most one real `configure` at a time, whoever sends it
  (inventory's two apply paths, an AI commit, a manual execute, a run retry) and on
  however many execution replicas (issue #2296). After the action gate and before the run
  row, a `configure` that is not a dry run takes the device's row in `configure_leases`
  (one upsert that takes a free or expired row; the holder is the run's id) or is refused
  with 409 `{"error": "device_configure_in_progress", "message"}`, with no run row and no
  driver load. The lease is removed when the run ends, however it ends, and when its row
  could not be written. When the process dies, the request is cancelled (a driver call that
  had begun runs on in its worker thread), the connection is lost while the lease is being
  committed, or the database refuses the removal, the lease
  ends at `held_until` and until then the refusal says another configuration is being
  applied although none may be; nothing frees it sooner. `held_until` is
  `configure_run_bound_seconds` after the lease was taken, `EXECUTION_TIMEOUT_SECONDS`
  plus 260 (the download 120, the schema read 10, two installs 60 each, the child's start and kill 5, and 5 to spare), 290 seconds by default, never
  extended. The driver call starts only while a whole call still ends inside the lease,
  checked in the worker thread, and no database connection is held for its length;
  otherwise the run is `FAILED` with `not sent to the device: preparing the driver took too long; apply the configuration again`. Nothing else reads
  the table: a health poll, a device check, a wiring pass, a teardown, any other action,
  and a dry run neither wait for a lease nor are refused by one. Not covered: an execution
  process that stops between that last check and the start of the child, and what a device
  still does after its driver call was killed at its timeout. \
  Enforced in: `services/execution/app/services/configure_lease.py` (`device_lease`, `latest_start`, `start_by`, `CONFIGURE_IN_PROGRESS_DETAIL`, `CONFIGURE_LEASE_SPENT_ERROR`); `services/execution/app/services/execution_service.py` (`run_driver_action`, `_drive_run`); `services/execution/app/models/configure_lease.py` (`ConfigureLease`); `services/execution/migrations/versions/0034_configure_leases.py` (`upgrade`); `services/common/herd_common/configure_runs.py` (`configure_run_bound_seconds`, `CONFIGURE_PREPARATION_SECONDS`) \
  Pinned by: `services/execution/tests/test_configure_lease.py` (`test_a_second_configure_of_a_busy_device_is_refused_before_anything`, `test_nothing_but_a_real_configure_meets_the_lease`, `test_the_device_is_free_when_the_run_ends`, `test_a_run_row_the_database_refused_leaves_the_device_free`, `test_a_cancelled_request_keeps_the_device_while_its_driver_call_runs`, `test_a_cancelled_holder_releases_nothing`, `test_a_lease_nobody_released_ends_at_its_bound`, `test_no_driver_call_starts_that_its_lease_could_not_cover`, `test_a_lease_covers_the_whole_bound_of_a_run`, `test_the_preparation_allowance_covers_its_parts`); `services/execution/tests/test_configure_lease_live_pg.py` (`test_of_many_contenders_exactly_one_configures_the_device`, `test_a_contender_that_meets_an_uncommitted_lease_waits_and_is_refused`, `test_a_release_frees_only_the_lease_of_its_own_run`, `test_no_connection_is_held_while_the_driver_call_runs`); `tests/integration/test_config_apply_flow.py` (`test_a_second_configure_of_a_busy_device_is_refused`)
- **CFG-EXEC-23.** `POST /execute/internal` takes an optional `start_by`, a time with a
  zone: a call decided after it, by execution's clock, is 409 `{"error":
  "configure_sent_too_late", "message"}` with no run row, no lease, and no driver load, a
  dry run too (issue #2301). It is judged after the device and template reads, and again by
  the clock read that sets the lease's end. So a sender paused after its last look at its
  claim, or an execution process paused before it took the lease, for however long, starts
  nothing once that claim can be another's; a dry run, which takes no lease and changes no
  device, is judged once. The clocks of inventory and execution
  may differ by 30 seconds (CFG-STATE-5). `POST /execute` has no such field. \
  Enforced in: `services/execution/app/schemas/execution.py` (`InternalExecuteRequest`); `services/execution/app/services/configure_lease.py` (`refuse_late`, `CONFIGURE_SENT_TOO_LATE_DETAIL`); `services/execution/app/services/execution_service.py` (`run_driver_action`) \
  Pinned by: `services/execution/tests/test_configure_lease.py` (`test_a_send_past_its_start_by_starts_nothing`, `test_a_process_that_stopped_before_its_driver_call_starts_nothing`, `test_a_manual_execute_names_no_run_id`); `services/inventory/tests/test_apply_scheduler.py` (`test_post_internal_execute_sends_the_job_reservation_id`)
- **CFG-EXEC-24.** No connection of execution's pool is held while a driver runs, while a
  driver's child runs for execution (a dependency install, the read of a package's config
  schema), while such a call waits for a worker thread or between two attempts of one, or
  while a package is downloaded, whatever the action and whoever started it (issue #2386):
  an on-demand action, real or a dry run, and a retry of one; the health poll's and the
  device check's three calls; every wiring call of the Layer 1, 2, and 3 reconciles, the
  teardown, and both retry channels; every recipe call. So the calls that are out at once
  are not bounded by `DB_POOL_SIZE` and `DB_MAX_OVERFLOW`, and slow devices leave the pool
  to the service's other requests. The two writers of a run's row,
  `create_execution_run` and `update_execution_run`, commit and read nothing after it, so
  they leave their session in no transaction, and each driver call follows one of them;
  any other read before a wait is ended by the ONE helper `herd_common.read_transaction.end_read_transaction` (the
  configure lease's read, the judgment of a configuration, a driver cache miss, a run
  retry before it reads other services). What is meant to be held across a driver call is in no such
  transaction and is held as before: the configure lease (CFG-EXEC-22), a wiring row's
  drive claim, and a health row's claim are rows, committed before the call, and the wiring
  pass slot is a lock on a connection of its own outside the pool. Limits: a session may
  still hold its connection while execution waits on another service and no driver runs
  (the read of who may see a run whose commands are asked for, and of a switch's fabric
  when a VLAN allocation's scope is refreshed or its release is judged);
  and how many driver calls run at once is bounded only by the worker threads, which also
  look up host names (CFG-SBX-12), so while slow calls hold them all, a request that must
  open a new connection or call another service waits for one of them.
  `calls_made_in_a_transaction` in `services/execution/tests/conftest.py` judges every
  driver call of that suite that reaches `asyncio.to_thread`. \
  Enforced in: `services/common/herd_common/read_transaction.py` (`end_read_transaction`); `services/execution/app/services/execution_service.py` (`create_execution_run`, `update_execution_run`, `_drive_run`); `services/execution/app/services/driver_loader.py` (`load_driver`); `services/execution/app/services/configure_lease.py` (`latest_start`); `services/execution/app/routers/executions.py` (`retry_run`) \
  Pinned by: `services/common/tests/test_read_transaction.py` (`test_the_connection_is_back_and_the_session_and_its_rows_go_on`, `test_a_commit_that_fails_reaches_the_caller`); `services/execution/tests/test_no_connection_held_while_a_driver_runs.py` (`test_the_pools_one_connection_is_free_while_a_driver_call_is_out`, `test_no_driver_call_in_the_source_follows_an_open_transaction`, `test_the_scan_sees_a_call_after_an_open_transaction_and_no_other`); `services/execution/tests/test_run_result_write.py` (`test_a_new_run_is_whole_with_no_read_after_its_commit`, `test_an_unfinished_run_moves_and_the_session_is_free`, `test_a_connection_lost_right_before_the_call_starts_no_driver`, `test_a_run_an_exception_ended_leaves_its_session_free`); `services/execution/tests/test_driver_call_connection_live_pg.py` (`test_a_connection_lost_during_the_call_changes_nothing`, `test_more_slow_calls_than_connections_leave_the_pool_free`); `tests/integration/test_slow_driver_calls.py` (`test_a_run_list_answers_while_more_calls_are_out_than_the_pool_holds`)
- **CFG-EXEC-25.** The result of a driver call that returned is stored by the ONE writer
  `store_run_result`, on a connection taken after the call, so a connection lost during the
  call changes nothing (issue #2386). A write that fails is made again, on a connection
  taken from the pool again: at once, then after 0.5, 1, 2, and 4 seconds, then after 8
  seconds each time, as long as the try begins within 60 seconds of the first. Tries that
  fail at once, as they do while the database restarts, so go on until 55.5 seconds have
  passed. A try that hangs, in its write or in the rollback after it, is cut after 20
  seconds, and any try at the 60th second; dropping a silent connection takes about 2
  seconds more. The caller waits meanwhile, a request, a poll, or a wiring pass; a consumed
  message is kept from a second delivery by its heartbeat, and an L1 or L2 row that a retry
  drives is kept from another pass by its claim (WIRE-CLAIM-3, which names the limit for an
  L3 pin). The write moves only a run that is `PENDING` or `RUNNING`: a run another writer
  finished meanwhile keeps what is stored, logged at WARNING (`run_already_finished`), and
  an on-demand call answers that stored run.
  When every try failed, or the row is gone, the result is logged at ERROR
  (`run_result_not_stored`, with `run_id` and `error_class`, the class name alone) and the
  caller goes on with the driver's own answer: `POST /execute` answers 201 with it, a poll
  judges the device by it, and a wiring or recipe step does its next write by it. The row is
  then left as it was, `RUNNING` for an on-demand action or a poll and `PENDING` for a
  wiring or recipe call, and is never recorded as failed for the database's sake. Limits:
  three tries that hang use the whole time, and a cut try drops only its own connection, so
  when three or more idle connections of the pool went silent at once the result can be lost
  though a new connection would work; when the line goes silent between the write and its
  commit, the server may keep that transaction, and its lock on the row, until it gives the
  connection up, and no try gets past the lock before that; when a try's commit landed, only
  its answer was lost, and no later try reached the row, the result is logged as not stored
  although the row holds it; nothing settles an unfinished row later (issue #2390), and a
  run retry refuses it (CFG-RUN-5); the same holds for a run whose process died or whose
  request was cancelled during its call; its command transcript is not tried again
  (CFG-EXEC-12); and a wiring row or an instance row is written once, after the run, so a
  database still gone then fails the event, which is delivered again and drives its
  idempotent action again. \
  Enforced in: `services/execution/app/services/execution_service.py` (`store_run_result`, `update_execution_run`, `RESULT_WRITE_DELAYS_SECONDS`, `RESULT_WRITE_TRY_SECONDS`, `RESULT_WRITE_WINDOW_SECONDS`, `_drive_run`); `services/execution/app/services/nats_consumer.py` (`_run_recipe_step`, `_apply_one_port_action`, `_apply_one_vlan_action`, `_drive_l3_route`, `_run_vlan_definition_op`) \
  Pinned by: `services/execution/tests/test_run_result_write.py` (`test_a_run_that_ended_keeps_its_outcome`, `test_a_status_write_changes_no_other_run`, `test_a_result_write_that_fails_is_made_again`, `test_a_result_is_tried_for_the_whole_window_and_no_longer`, `test_a_rollback_that_hangs_is_cut_with_its_try`, `test_a_message_stays_claimed_while_its_result_is_tried_for`, `test_a_result_that_cannot_be_stored_is_answered_and_the_row_stays_unfinished`, `test_a_result_whose_row_is_gone_is_answered_at_once`, `test_a_write_that_landed_and_lost_its_answer_is_not_made_twice`, `test_a_session_that_cannot_be_rolled_back_drops_its_connection`, `test_a_cancelled_result_write_stays_cancelled`, `test_a_database_lost_for_good_during_the_call_never_changes_what_the_driver_did`, `test_a_transcript_that_cannot_be_stored_costs_the_result_nothing`); `services/execution/tests/test_no_connection_held_while_a_driver_runs.py` (`test_every_result_of_a_driver_call_goes_through_the_one_writer`); `services/execution/tests/test_driver_call_connection_live_pg.py` (`test_a_connection_lost_during_the_call_changes_nothing`, `test_a_write_after_the_call_that_hangs_costs_the_result_nothing`, `test_a_run_another_writer_finished_during_the_call_keeps_its_outcome`, `test_a_run_removed_during_the_call_is_answered_with_what_the_driver_did`)

**Out of scope.** The wiring consumer's driver calls (`provisioning-and-wiring.md`,
WIRE-DRIVER-1 to WIRE-DRIVER-7) and the recipe calls (`dynamic-resources.md`),
beyond CFG-EXEC-24 and CFG-EXEC-25; device health checks
(`operations-and-observability.md`).

### 8.9 Execution run history

**What it does.** Admins can list, read, and retry every driver run. The owner of a
reservation can list the runs tagged with it.

**Surfaces.** `GET /runs`, `GET /runs/{id}`, `POST /runs/{id}/retry`; the assistant's
`list_executions_for_reservation` tool reads the list with the user's token
(`ai-features.md`).

**Rules.**

- **CFG-RUN-1.** An admin may list with any filters. Anyone else must pass a
  `reservation_id` (403 `Admin access required` otherwise) that reservations
  `GET /{id}` answers with 200 for the caller's own token in 5 seconds; any other answer,
  a transport error, or no token is 403 `Reservation not owned by caller`. \
  Enforced in: `services/execution/app/routers/executions.py` (`_authorize_runs_list`, `_user_owns_reservation`) \
  Pinned by: `services/execution/tests/test_router_endpoints.py` (`test_list_runs_admin_unchanged`, `test_list_runs_non_admin_without_reservation_id_403`, `test_list_runs_non_owner_with_reservation_id_403`, `test_list_runs_owner_with_reservation_id_allowed`, `test_user_owns_reservation_returns_false_without_authorization`, `test_user_owns_reservation_returns_false_on_httpx_error`); `services/execution/tests/test_router_direct.py` (`test_user_owns_reservation_true_on_200`)
- **CFG-RUN-2.** The list filters by exact `device_id`, `reservation_id`, and `status`,
  by `created_after` (inclusive) and `created_before` (exclusive), by `initiator`
  (repeatable: runs whose initiator is any of the values given) and
  `exclude_initiator` (repeatable: runs whose initiator is none of them), orders newest
  first (runs created at the same instant by id ascending, so pages never overlap or
  skip, issue #1589), and pages with `skip` and `limit`. Every filter is ANDed with the
  others and with a non-admin's visibility filter (CFG-RUN-3), so it can only narrow
  the list; `total` counts the same runs the pages hold. An `initiator` or
  `exclude_initiator` value outside the nine of CFG-RUN-10 is 422 (issue #1937). \
  Enforced in: `services/execution/app/services/execution_service.py` (`list_execution_runs`); `services/execution/app/routers/executions.py` (`list_runs`) \
  Pinned by: `services/execution/tests/test_execution_crud.py` (`test_list_filter_by_device_id`, `test_list_filter_by_reservation_id`, `test_list_filter_by_status`, `test_list_pagination`, `test_list_combined_filters`); `services/execution/tests/test_execution_service_edges.py` (`test_list_execution_runs_created_after_and_before`); `services/execution/tests/test_list_order_tiebreak.py` (`test_runs_list_breaks_created_at_ties_by_id`); `services/execution/tests/test_run_initiator.py` (`test_the_initiator_filters_alone_and_with_every_other_filter`, `test_an_initiator_outside_the_set_is_422`, `test_a_non_admins_initiator_filter_only_narrows_the_visible_runs`)
- **CFG-RUN-3.** A non-admin's list holds only the runs whose device the caller may see
  under device-group visibility, asked once per request of inventory
  `GET /device-groups/visible-devices` with the caller's own token and 10 seconds,
  after the ownership check of CFG-RUN-1. The filter is part of the query, so `total`
  and paging count only those runs; a wiring consumer's run on a switch outside the
  caller's visibility (WIRE-DRIVER-5), or a recipe run filed under a hypervisor id,
  is not listed. No token, a transport error, a non-200, a body `read_json_body`
  refuses, or a body that is not `{"device_ids": [<UUID string>, ...]}` is 503
  `Could not verify device visibility; nothing was returned. Retry the request.` with
  no rows. An admin's list is not filtered and asks nothing. \
  Enforced in: `services/execution/app/routers/executions.py` (`_authorize_runs_list`, `list_runs`); `services/execution/app/services/device_visibility.py` (`fetch_visible_device_ids`, `resolve_caller_visibility`); `services/execution/app/services/execution_service.py` (`list_execution_runs`) \
  Pinned by: `services/execution/tests/test_run_reads_device_visibility.py` (`test_owner_run_list_holds_only_visible_devices`, `test_owner_run_list_empty_when_no_device_is_visible`, `test_owner_run_list_device_filter_on_hidden_device_is_empty`, `test_owner_run_list_fails_closed_when_visibility_unanswerable`, `test_owner_run_list_ownership_is_still_the_first_gate`, `test_admin_run_list_is_unfiltered_and_asks_nothing`, `test_fetch_visible_device_ids_without_a_token_is_unanswerable`, `test_resolve_caller_visibility_is_none_for_admins`); `services/execution/tests/test_peer_body_reads.py` (`test_the_visibility_read_fails_closed`)
- **CFG-RUN-4.** `GET /runs/{id}` is for admins (403
  `Admin or superadmin role required`); an unknown run is 404 `Execution run not found`. \
  Enforced in: `services/execution/app/routers/executions.py` (`get_run`) \
  Pinned by: `services/execution/tests/test_router_direct.py` (`test_get_run_404_when_missing`, `test_get_run_returns_persisted`); `services/execution/tests/test_api_endpoints.py` (`test_get_run_detail`)
- **CFG-RUN-5.** An admin's retry of a `FAILED` or `TIMEOUT` run runs the same action
  again as a new run, with the original run's user, reservation, ports, and
  `method_kwargs` (read back as CFG-RUN-7 says when the stored copy is masked), and
  answers 200 with the new run; any other status is 400
  `Only failed or timed-out runs can be retried`, an unknown run 404. The new run's
  initiator is `retry` and its `retried_by` is the retrying admin's id (the JWT
  subject), so the run keeps the original's user and still names who retried it; every
  other run's `retried_by` is null (issue #1937). \
  Enforced in: `services/execution/app/routers/executions.py` (`retry_run`) \
  Pinned by: `services/execution/tests/test_router_endpoints.py` (`test_retry_rejects_successful_run`, `test_retry_failed_run_rebuilds_and_runs`); `services/execution/tests/test_api_endpoints.py` (`test_retry_failed_run`, `test_retry_success_run_rejected`); `services/execution/tests/test_router_direct.py` (`test_retry_run_404_when_missing`); `services/execution/tests/test_run_initiator.py` (`test_a_retry_keeps_the_user_and_records_the_admin`)
- **CFG-RUN-6.** Every run records whether it was a dry run as a boolean `dry_run` in
  its `input_params` (False on runs that never dry-run, such as the wiring consumer's),
  and a retry passes the recorded value on, so a retried dry run stays a dry run. A run
  whose `input_params` carries no boolean `dry_run` (one written before the record
  existed) is refused with 409
  `This run does not record whether it was a dry run, so it cannot be retried; start a new run instead`
  before any device read or driver call. \
  Enforced in: `services/execution/app/routers/executions.py` (`retry_run`); `services/execution/app/services/execution_service.py` (`create_execution_run`, `run_driver_action`) \
  Pinned by: `services/execution/tests/test_router_endpoints.py` (`test_retry_failed_dry_run_stays_a_dry_run`, `test_retry_failed_real_run_stays_real`, `test_retry_refuses_run_without_dry_run_record`, `test_execute_records_dry_run_on_the_run`); `services/execution/tests/test_execution_service_edges.py` (`test_manual_run_row_is_the_sandbox_answer_and_the_call_is_exact`)
- **CFG-RUN-7.** A retry of a run whose `method_kwargs_redacted` is true reads the
  configuration back from the run's `config_version_id` through inventory
  `GET /devices/{device_id}/config-versions/{version_id}` (the run's device) with the
  retrying admin's own token and 10 seconds, and uses it only when masking it (CFG-EXEC-8)
  gives exactly the stored copy; the new run records the same `config_version_id`. A run
  with no `config_version_id` is 409
  `This run stores its configuration masked and names no config version to read it back from, so it cannot be retried; start a new run instead`;
  a 404, inventory's 409 for a version whose stored config it refuses to answer
  (CFG-VER-3), or a configuration that does not match is 409
  `The configuration this run pushed could not be read back from its config version, so it cannot be retried; start a new run instead`;
  no token, a transport error, another non-200, or a body without a JSON object `config`
  is 503 `Could not read the run's config version; nothing was retried. Retry the request.`
  Each refusal comes after the check of CFG-RUN-6 and before any device read or driver
  call. A run whose arguments needed no masking, or one written before masking (no
  `method_kwargs_redacted`), is retried with its stored arguments. \
  Enforced in: `services/execution/app/routers/executions.py` (`retry_run`, `_recover_masked_kwargs`) \
  Pinned by: `services/execution/tests/test_run_arguments_storage.py` (`test_retry_reads_a_masked_configuration_back_from_its_config_version`, `test_retry_of_a_masked_run_without_a_config_version_is_refused`, `test_retry_refuses_a_version_that_does_not_match_the_run`, `test_retry_fails_closed_when_the_config_version_cannot_be_read`, `test_retry_of_an_unmasked_run_reuses_its_stored_arguments`); `services/execution/tests/test_peer_body_reads.py` (`test_the_retrys_config_read_fails_closed`)
- **CFG-RUN-8.** Every run execution answers (the list, the detail, an execute, a
  retry) shows a configure refusal stored before issue #1457, whose message could quote
  the refused configuration, as its prefix followed by
  `config failed schema validation (details withheld; recorded before values were removed from these messages)`.
  Such text is `device` or `device` and a `repr`-quoted name, then
  `: config failed schema validation: ` (today's text has ` at ` after `validation`);
  any other `error` is answered as stored. The row itself is not changed. \
  Enforced in: `services/execution/app/schemas/execution.py` (`ExecutionRunResponse`); `services/common/herd_common/device_config.py` (`withhold_legacy_refusal_text`, `LEGACY_REFUSAL_WITHHELD`) \
  Pinned by: `services/execution/tests/test_config_refusal_text.py` (`test_a_refusal_stored_before_the_fix_is_withheld_by_every_run_read`); `services/common/tests/test_device_config_refusal_text.py` (`test_an_old_refusal_keeps_its_prefix_and_loses_its_message`, `test_any_other_text_is_returned_unchanged`, `test_every_refusal_the_builder_writes_is_left_alone_on_read`)
- **CFG-RUN-9.** Every run execution answers (the list, the detail, an execute, an
  internal execute, a retry) whose stored `input_params` is nested deeper than 63
  levels (`JSON_OBJECT_MAX_DEPTH`) is answered by inventory's INV-DEV-19 rule, through
  the same helper: `input_params` without the top-level keys whose values make it too
  deep, every other key as stored and in the stored order, and `input_params_withheld`
  true; every other run answers it false. Each answer of such a run logs one WARNING,
  `Run <id> has a stored input_params nested deeper than 63 levels; answered without
  the keys that nest past it`, with `action` `run_input_params_withheld` and `run_id`,
  naming no key and no content. The list's `total` and paging, and every other run in
  it, are unaffected, and the row is not changed. A run written today cannot be one:
  its `method_kwargs` are stored masked, which cuts them at 32 levels (CFG-EXEC-8), and
  its context copies a device's `field_data`, bounded at 63 (INV-COL-7); only a run
  stored before those can, and past 255 levels the list and the detail answered 500
  for it (issue #1861). No route writes a run's `input_params` from an answer: a retry
  of a run answered withheld hands the driver the arguments the row stores (CFG-RUN-7),
  up to what the sandbox can write to its arguments file. Its `json.dump` of the
  arguments raises `RecursionError` past about 990 levels (the interpreter's recursion
  limit), before any child starts, so a retry of a row stored deeper than that answers
  its new run FAILED with `execution failed: RecursionError` (CFG-RUNSTATE-5), never
  a 500. Only a row stored before issue #1915 can hand a retry arguments that deep: an
  execute whose `method_kwargs` nests deeper than 63 levels is refused at the request
  since then (CFG-EXEC-18), and a retry is not, so no stored run is stranded. The
  rule's model validator runs once per answer, when the answer is built from the row;
  validating an answer, or a dump of one, once more keeps the flag and
  logs nothing. It sits beside CFG-RUN-8's in the one response model every run answer
  goes through. \
  Enforced in: `services/execution/app/schemas/execution.py` (`ExecutionRunResponse`); `services/common/herd_common/json_depth.py` (`answer_stored_object`, `answerable_object`) \
  Pinned by: `services/execution/tests/test_run_input_params_depth.py` (`test_the_detail_answers_a_run_stored_past_the_bound_with_input_params_withheld`, `test_the_list_answers_a_run_stored_past_the_bound_beside_a_shallow_one`, `test_a_run_with_two_keys_past_the_bound_is_answered_with_one_warning`, `test_a_run_stored_at_the_bound_is_answered_whole_with_no_warning`, `test_an_answer_validated_once_more_keeps_the_flag_and_logs_nothing`, `test_an_execute_answers_its_new_run_whole_with_the_flag_false`, `test_a_retry_of_a_run_answered_withheld_pushes_the_stored_arguments`, `test_a_retry_of_arguments_past_the_json_writers_limit_fails_the_new_run`); `services/execution/tests/test_driver_text_nul_live_pg.py` (`test_a_run_stored_2000_levels_deep_reads_withheld_beside_a_shallow_one`); `services/common/tests/test_json_depth.py` (`test_a_stored_object_within_the_bound_is_answered_whole_with_no_warning`, `test_a_stored_object_past_the_bound_is_answered_withheld_with_one_warning`)

- **CFG-RUN-10.** Every run records what started it in `initiator`, one of nine values,
  written by `create_execution_run` in the same INSERT as the row (issue #1937):

  | Writer | `initiator` | The run's `user_id` |
  |---|---|---|
  | `POST /execute` with a token whose `auth_source` claim is not exactly the string `api_token` (a login session's has none; inventory's immediate apply and the AI commit forward the caller's) | `user` | the token's subject |
  | `POST /execute` with a token whose `auth_source` is `api_token` (the token an API token is exchanged for, IAM) | `api_token` | the token's subject |
  | `POST /execute/internal` (inventory's apply scheduler) | `scheduled_apply` | the body's `user_id`, the job's creator |
  | `POST /runs/{id}/retry` | `retry` | the original run's (CFG-RUN-5) |
  | the health poll's `login`, `status`, and `logout` (OPS-POLL-7) | `health_poll` | the nil UUID |
  | `POST /device-check`'s three runs | `device_check` | the body's `user_id` |
  | every wiring consumer run (WIRE-DRIVER-5), whether a reservation event, the retry loop, a person's retry, or the admin re-drive started the pass | `wiring` | the nil UUID |
  | every dynamic-instance recipe step: provision, teardown, and orphan destroy | `dynamic_instance` | the event's user, the reservation owner |
  | a run written before this record existed whose writer execution's tables cannot show | `unknown` | as stored |

  The column is NOT NULL with no default and a CHECK constraint over the nine values
  (`ck_execution_runs_initiator`), so a row that names none or another is refused.
  `create_execution_run` and `run_driver_action` take `initiator` as a required
  keyword-only argument with no default, so a call without it is a TypeError, and
  `create_execution_run` raises ValueError, writing nothing, for a value outside the
  nine and for `unknown`, which no code writes. `retried_by` is given exactly with
  `retry` (CFG-RUN-5); otherwise it raises ValueError. Every run answer (the list, the
  detail, an execute, an internal execute, a retry) carries `initiator` and
  `retried_by`. Migration 0027 gives an earlier row a specific value only where
  execution's own tables show which writer wrote it, and `unknown` everywhere else, the
  first case that matches winning: the nil user with no reservation `health_poll`, the
  nil user with a reservation `wiring`, a run on the hypervisor of a
  `dynamic_instances` row of its own reservation `dynamic_instance` (create, teardown,
  and orphan destroy steps; no product code deletes a ledger row), a `dedupe_key` with an
  action that is none of the recipe's `login`, `logout`, `create_instance`,
  `destroy_instance` `wiring` (the consumer's provisioning runs from #190 to #447),
  and every other row `unknown`. One exception the tables cannot show: a run an admin
  retried before the upgrade, whose original was a health poll or a wiring run written
  under the nil user, kept the original's user and reservation, so it is recorded as
  its original (`health_poll` or `wiring`), not `retry`; the nil-user cases also take
  a device check whose caller named the nil UUID as its user (no product code calls
  the device check). `retried_by` stays null on
  every earlier row. The migration's docstring holds the history each case rests on.
  `services/execution/tests/test_run_initiator.py` scans every file under
  `services/execution/app`: it lists every call of the two writers, by name or as
  `module.name`, with its `initiator` text against a table, and fails on any other
  reference to them (an import under another name, the name assigned, passed, or
  wrapped, a call outside a function) and on any reference to `ExecutionRun` outside
  its model module but an import under its own name, an annotation, a column read, or
  the first argument of `select`, `update`, or a session's `get`; the one
  `ExecutionRun(...)` call it allows is in `create_execution_run`. It sees names only,
  so a call through `getattr` or a string is not seen, and it reads nothing outside
  `services/execution/app` (the migrations, tests, `scripts/`, and SQL text). It
  checks who creates a run, not a later `update` of the column or an assignment to a
  fetched row's `initiator`. \
  Enforced in: `services/execution/app/models/execution_run.py` (`RunInitiator`, `ExecutionRun`); `services/execution/app/services/execution_service.py` (`create_execution_run`, `run_driver_action`); `services/execution/app/routers/executions.py` (`execute_initiator`, `device_check`, `manual_execute`, `internal_execute`, `retry_run`); `services/execution/app/services/health_scheduler.py` (`fire_poll`); `services/execution/app/services/nats_consumer.py` (`_run_recipe_step`, `WIRING_SYSTEM_USER`); `services/execution/app/schemas/execution.py` (`ExecutionRunResponse`); `services/execution/migrations/versions/0027_execution_run_initiator.py` (`upgrade`, `downgrade`) \
  Pinned by: `services/execution/tests/test_run_initiator.py` (`test_every_run_writer_names_its_initiator`, `test_the_scan_sees_a_writer_without_an_initiator`, `test_the_scan_takes_every_form_the_app_uses`, `test_the_scan_fails_on_each_way_around_it`, `test_the_enum_holds_exactly_the_nine_values`, `test_the_migration_writes_the_values_of_the_model`, `test_initiator_is_a_required_keyword_with_no_default`, `test_a_run_written_without_an_initiator_is_refused`, `test_an_initiator_outside_the_set_or_unknown_is_refused_before_any_write`, `test_retried_by_goes_with_the_retry_initiator_only`, `test_run_driver_action_passes_retried_by_through`, `test_every_value_a_writer_names_is_stored_and_answered`, `test_the_column_takes_each_of_the_nine_values`, `test_the_column_refuses_a_row_without_a_value_of_the_set`, `test_the_device_check_records_device_check`, `test_an_execute_records_a_user_or_an_api_token`, `test_the_internal_execute_records_a_scheduled_apply`, `test_a_retry_keeps_the_user_and_records_the_admin`, `test_every_run_answer_carries_the_initiator`); `services/execution/tests/test_health_poll_audit.py` (`test_poll_runs_are_audited_as_the_nil_user`); `services/execution/tests/test_nats_consumer_wiring_changed.py` (`test_every_l1_driver_action_writes_one_run_matching_its_sandbox_call`); `services/execution/tests/test_nats_consumer_l2_reconcile.py` (`test_every_l2_driver_action_writes_one_run_matching_its_sandbox_call`, `test_lost_join_undo_writes_one_run_matching_its_sandbox_call`); `services/execution/tests/test_nats_consumer_vlan_definitions.py` (`test_vlan_definition_op_writes_one_run_matching_its_sandbox_call`); `services/execution/tests/test_nats_consumer_l3_reconcile.py` (`test_every_l3_driver_action_writes_one_run_matching_its_sandbox_call`); `services/execution/tests/test_recipe_step_audit.py` (`test_recipe_step_writes_one_run_matching_its_sandbox_call`); `services/execution/tests/test_run_initiator_migration_live_pg.py` (`test_migration_0027_backfills_every_shape_and_round_trips`); `services/execution/tests/test_router_direct.py` (`test_retry_run_failed_rebuilds`)

- **CFG-RUN-11.** A run whose initiator is counted stages exactly one `device.activity`
  event, and no other run stages one (issue #1944). `create_execution_run` reads the
  clock once, writes it as the row's `created_at`, and, before its commit, stages the
  event through execution's outbox on `herd.execution.activity` in the same transaction
  as the row, so a commit that fails leaves neither. The one table `INITIATOR_KINDS`
  classifies every `RunInitiator` value: `user` is counted as `run_user`, `api_token`
  as `run_api_token`, `scheduled_apply` as `run_scheduled_apply`, and `retry` as
  `run_retry`; `health_poll`, `device_check`, `wiring`, `dynamic_instance`, and
  `unknown` are not counted. A retry counts as `run_retry` whatever the retried run's
  own initiator was: a retried wiring or health-poll run counts, though the run it
  retries did not. A value the table does not name raises KeyError in `activity_kind`,
  which `create_execution_run` calls before it adds the row to the session, so it
  writes no run and leaves none pending in the caller's session. A failed run and a
  dry run count. The payload
  holds exactly the contract's keys (`herd_common.activity`: `event`, `device_id`,
  `reservation_id`, `kind`, `occurred_at`) plus the outbox's `event_id`: the device, the
  run's reservation or null when it names none, the kind, and the row's `created_at` as
  an ISO 8601 UTC time; never the configuration, the run's arguments, output, or
  error, a driver's or a model's text, or a user id. \
  Enforced in: `services/execution/app/services/activity_events.py` (`INITIATOR_KINDS`, `activity_kind`, `stage_run_activity`); `services/execution/app/services/execution_service.py` (`create_execution_run`); `services/common/herd_common/activity.py` (`build_activity_event`, `ActivityKind`, `ACTIVITY_SUBJECT`) \
  Pinned by: `services/execution/tests/test_run_activity_events.py` (`test_every_initiator_of_the_constraint_is_classified`, `test_an_initiator_the_table_does_not_classify_writes_nothing`, `test_an_unclassified_initiator_leaves_no_run_pending_in_the_session`, `test_a_run_stages_one_event_exactly_when_its_initiator_is_counted`, `test_unknown_writes_no_run_and_no_event`, `test_a_configure_run_puts_none_of_its_configuration_in_the_event`, `test_occurred_at_is_the_one_clock_read_of_created_at`, `test_a_failed_commit_leaves_neither_the_run_nor_its_event`, `test_an_execute_stages_one_event`, `test_an_internal_execute_stages_one_scheduled_apply_event`, `test_a_retry_stages_one_retry_event_for_its_reservation`, `test_a_device_check_stages_no_event`); `services/execution/tests/test_health_poll_audit.py` (`test_poll_runs_are_audited_as_the_nil_user`); `services/execution/tests/test_recipe_step_audit.py` (`test_recipe_step_writes_one_run_matching_its_sandbox_call`); `services/execution/tests/test_run_initiator.py` (`test_every_run_writer_names_its_initiator`); `services/common/tests/test_activity.py` (`test_the_builder_writes_exactly_the_contract_keys`)
- **CFG-RUN-12.** `POST /execute/internal` takes an optional `run_id`, the id the run row is
  written under, and `GET /runs/{id}/internal` answers `{id, status, error, started_at}` of
  a run to a caller with the internal token (500 and 403 as CFG-EXEC-6), or 404 `Execution
  run not found` (issue #2296). So a service whose answer was lost asks how its run ended.
  A caller that hangs up does not stop a run: it goes on and is recorded. `POST /execute`
  takes no `run_id`. \
  Enforced in: `services/execution/app/routers/executions.py` (`get_run_outcome_internal`, `internal_execute`); `services/execution/app/schemas/execution.py` (`InternalExecuteRequest`, `RunOutcomeResponse`) \
  Pinned by: `services/execution/tests/test_configure_lease.py` (`test_a_run_is_written_and_found_under_the_id_its_sender_chose`, `test_the_outcome_read_needs_the_internal_token`, `test_a_manual_execute_names_no_run_id`)

- **CFG-RUN-13.** A retry of an `add_to_vlan` run whose user is the wiring system user (the
  nil UUID, a retry of such a run included) is refused with 409 `A port's VLAN join made by a
  reservation's wiring cannot be retried as a run; use Retry failed on the reservation's
  Wiring tab instead`, after the status check of CFG-RUN-5 and before any other check, run
  row, or driver call: wiring joins a port only for a membership row committed first
  (`provisioning-and-wiring.md`, WIRE-L2-9), and a run retry writes none. A retry of a wiring
  `remove_from_vlan`, of any other wiring action, and of an `add_to_vlan` a person ran
  through `POST /execute` is as before. \
  Enforced in: `services/execution/app/routers/executions.py` (`retry_run`, `RETRY_WIRING_JOIN_DETAIL`) \
  Pinned by: `services/execution/tests/test_protected_port_manual.py` (`test_a_retry_of_a_wiring_join_is_refused_409`, `test_every_other_vlan_run_is_retried_as_before`); `tests/integration/test_l2_reconcile.py` (`test_l2_failed_add_surfaces_and_manual_retry_recovers`)

**Out of scope.** The wiring status and wiring retry routes, which are not run history
(`provisioning-and-wiring.md`).

### 8.10 Per-command execution transcripts

**What it does.** A driver can record each command it sends and the device's answer,
real or simulated; the rows are stored with the run and shown in the dry-run review.

**Surfaces.** `record_command` in `services/execution/app/services/driver_transcript.py`,
which drivers import; `GET /runs/{id}/commands`.

**Rules.**

- **CFG-TX-1.** `record_command` appends one JSON line
  `{command, response, duration_ms, exit_status}` (`exit_status` `ok` by default) to the
  file named by `HERD_TRANSCRIPT_PATH`; with the variable unset it does nothing, and a
  write error is swallowed. \
  Enforced in: `services/execution/app/services/driver_transcript.py` (`record_command`) \
  Pinned by: `services/execution/tests/test_driver_transcript.py` (`test_record_command_noop_when_env_unset`, `test_record_command_writes_one_row`, `test_record_command_appends_multiple_rows`, `test_record_command_defaults`, `test_record_command_swallows_write_errors`)
- **CFG-TX-2.** The sandbox gives each call a fresh transcript file, reads it after the
  child ends (on a timeout too), skips lines that are not JSON, and deletes the file. \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`execute_driver_method`, `_read_transcript`) \
  Pinned by: `services/execution/tests/test_command_log.py` (`test_sandbox_captures_transcript`, `test_sandbox_empty_transcript_when_driver_silent`, `test_sandbox_cleans_up_transcript_file`); `services/execution/tests/test_driver_sandbox_edges.py` (`test_read_transcript_parses_and_skips_malformed`, `test_read_transcript_missing_path_returns_empty`, `test_read_transcript_oserror_returns_empty`)
- **CFG-TX-3.** Stored rows skip any entry without a `command`, are numbered from 1 in
  the order recorded, and keep `exit_status` (`ok` when empty) within 20 characters,
  cut after the last whole character or escape that fits (CFG-EXEC-15). \
  Enforced in: `services/execution/app/services/execution_service.py` (`insert_command_log`) \
  Pinned by: `services/execution/tests/test_command_log.py` (`test_insert_command_log_inserts_rows_in_order`, `test_insert_command_log_skips_rows_missing_command`, `test_insert_command_log_empty_rows_is_noop`); `services/execution/tests/test_execution_service_edges.py` (`test_insert_command_log_all_rows_without_command_returns_zero`, `test_manual_run_stores_the_transcript_rows_with_their_exit_status`)
- **CFG-TX-4.** A run's rows are deleted with the run. \
  Enforced in: `services/execution/app/models/execution_command.py` (`ExecutionCommand`) \
  Pinned by: `services/execution/tests/test_command_log.py` (`test_command_rows_cascade_on_run_delete`)
- **CFG-TX-5.** `GET /runs/{id}/commands` answers the rows in order, an empty list when
  the driver recorded none, and 404 `Execution run not found` for an unknown run. An
  admin may read any run; anyone else only a run whose `reservation_id` passes the
  ownership check of CFG-RUN-1 (403 `Reservation not owned by caller`) and whose device
  the caller may see under the visibility answer of CFG-RUN-3; a run on a device
  outside it answers byte for byte as an unknown run (404 `Execution run not found`),
  and an unanswerable lookup is the 503 of CFG-RUN-3. A run with no reservation is 403
  `Admin access required`. \
  Enforced in: `services/execution/app/routers/executions.py` (`list_run_commands`, `_authorize_run_read`); `services/execution/app/services/device_visibility.py` (`resolve_caller_visibility`); `services/execution/app/services/execution_service.py` (`list_command_log`) \
  Pinned by: `services/execution/tests/test_command_log_acl.py` (`test_admin_can_read_any_run`, `test_non_admin_owner_can_read`, `test_non_admin_non_owner_rejected`, `test_non_admin_run_without_reservation_rejected`, `test_reservations_service_error_is_closed_by_default`); `services/execution/tests/test_router_direct.py` (`test_list_run_commands_404_when_run_missing`, `test_list_run_commands_admin_returns_empty`); `services/execution/tests/test_command_log.py` (`test_get_run_commands_admin`, `test_get_run_commands_not_found`); `services/execution/tests/test_run_reads_device_visibility.py` (`test_owner_reads_transcript_of_visible_run`, `test_hidden_run_transcript_answers_exactly_like_an_unknown_run`, `test_transcript_read_fails_closed_when_visibility_unanswerable`, `test_admin_reads_any_transcript_without_a_lookup`)

**Out of scope.** The golden-transcript regression tests of the checked-in drivers
(`services/execution/tests/test_golden_transcripts.py`), which pin driver output rather
than this area's behavior.

### 8.11 Dry run

**What it does.** A configuration push can run as a dry run: the driver is told not to
touch the device and records the commands it would have sent. Only drivers that declare
they support this may be asked.

**Surfaces.** `driver_metadata.json` in a driver package; the dry-run check in
`execute_driver_method`; the schedule-time check of CFG-JOB-6.

**Rules.**

- **CFG-DRY-1.** The sandbox refuses a dry run, before starting any process, unless
  the driver's metadata has `supports_dry_run` true. \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`execute_driver_method`, `DryRunRefused`) \
  Pinned by: `services/execution/tests/test_dry_run.py` (`test_sandbox_refuses_dry_run_when_driver_lacks_metadata`, `test_sandbox_refuses_dry_run_when_metadata_explicitly_false`, `test_sandbox_allows_dry_run_when_metadata_true`); `services/execution/tests/test_driver_sandbox_edges.py` (`test_dry_run_refused_without_support`)
- **CFG-DRY-2.** An admitted dry run gives the driver a copy of the context with the
  unprefixed key `dry_run` set to true and leaves the caller's context unchanged; a real
  run is not checked against the metadata. \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`execute_driver_method`) \
  Pinned by: `services/execution/tests/test_dry_run.py` (`test_sandbox_does_not_mutate_caller_context_on_dry_run`, `test_sandbox_real_run_skips_metadata_check`); `services/execution/tests/test_driver_sandbox_edges.py` (`test_dry_run_injects_context_flag`)
- **CFG-DRY-3.** The metadata is read from `driver_metadata.json` at load and cached
  with the driver; a missing, unreadable, or non-object file, or no cache row, reads as
  `supports_dry_run` false and `supports_vrf` false. Unreadable is every way the file
  can fail to read as JSON: an `OSError`, text that is not UTF-8, text that is not
  JSON, and nesting deep enough that `json.load` raises `RecursionError`. None of them
  escapes the read, so none is classed as a transient load failure and retried; each
  logs one warning naming the exception class only (issue #1189). \
  Enforced in: `services/execution/app/services/driver_loader.py` (`read_driver_metadata`, `get_driver_metadata`, `DEFAULT_DRIVER_METADATA`) \
  Pinned by: `services/execution/tests/test_dry_run.py` (`test_read_metadata_returns_default_when_missing`, `test_read_metadata_returns_parsed_dict`, `test_read_metadata_handles_malformed_json`, `test_read_metadata_handles_non_object`, `test_read_metadata_unreadable_file_yields_defaults_and_one_class_only_warning`, `test_read_metadata_good_file_still_parses_and_logs_nothing`, `test_get_metadata_returns_default_when_no_cache_row`, `test_get_metadata_returns_default_when_column_empty`, `test_get_metadata_returns_parsed_when_set`, `test_load_driver_populates_cached_metadata`)
- **CFG-DRY-4.** HERD does not check that a driver which declares dry-run support keeps
  off the wire; the declaration is binding on the driver's author. By decision; see
  [DRIVERS.md](../DRIVERS.md), "Dry-run support". \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`execute_driver_method`) \
  Pinned by: none

**Out of scope.** How a driver honors the flag ([DRIVERS.md](../DRIVERS.md)).

### 8.12 Device configuration in the browser

**What it does.** The device page shows the configuration history with view, compare,
restore, and apply actions and a list of scheduled pushes. A user who asked the
reservation assistant for a change reviews the dry run's captured commands and confirms
or cancels it.

**Surfaces.** `frontend/src/components/device-config/DeviceConfigSection.tsx` and
`frontend/src/components/device-config/ApplyJobsPanel.tsx`, mounted by
`frontend/src/pages/DevicePage.tsx`; `frontend/src/components/reservations/AIApplyConfirmModal.tsx`,
opened from the reservation assistant; clients `frontend/src/api/deviceConfig.ts` and
`frontend/src/api/deviceConfigJobs.ts`.

**Rules.**

- **CFG-UI-1.** The configuration section shows the version count and a table of every
  version with author and time, read across all pages of the list (500 a page, newest
  first, issue #1590), each version once even when one is saved between two page reads;
  `No config versions yet.` and the count need a successful answer,
  and a failed read of any page shows the shared load error (`Could not load config
  versions.` with Retry) and no rows, never the empty text; a failed refresh while the
  table shows keeps the rows and the count and shows `Could not refresh config versions.`
  with the reason and Retry above the table, with no alert; its buttons are shown to
  every viewer, and the server decides who may use them. \
  Enforced in: `frontend/src/components/device-config/DeviceConfigSection.tsx` (`DeviceConfigSection`, `VersionRow`); `frontend/src/api/deviceConfig.ts` (`useAllDeviceConfigVersions`); `frontend/src/api/paging.ts` (`uniqueById`); `frontend/src/components/ui/LoadError.tsx` (`LoadErrorNotice`); `frontend/src/pages/DevicePage.tsx` (`DeviceConfigSection`) \
  Pinned by: `frontend/src/test/components/DeviceConfigSection.test.tsx` (`shows the empty state when the device has no config versions`, `renders an error message when the versions request fails`, `renders a populated version table with author and singular count`, `lists every version past one page, walking the pages in order (issue #1590)`, `a version saved between two page reads is listed once, not twice`, `a failed second page shows the load error, never the first page alone (issue #1590)`, `a created version refreshes the whole list through the real create hook`, `a failed refresh keeps the rows under a refresh notice, with no alert`); `frontend/src/test/pages/pageLoadFailureFollowUp.test.tsx` (`a failed list read shows no count and no empty text`)
- **CFG-UI-2.** New version parses the text as JSON in the browser, an empty box being
  `{}`; a parse error is shown in the dialog and nothing is sent, and a server refusal
  shows the server's `detail`. \
  Enforced in: `frontend/src/components/device-config/DeviceConfigSection.tsx` (`DeviceConfigSection`) \
  Pinned by: `frontend/src/test/components/DeviceConfigSection.test.tsx` (`surfaces a JSON parse error in the create modal without calling the API`, `creates a new version with parsed JSON and shows a success toast`); `tests/e2e/test_flows_effects_playwright.py` (`test_device_config_version_cycle`)
- **CFG-UI-3.** Compare is enabled only with exactly two versions ticked; ticking a third
  drops the earlier of the two. \
  Enforced in: `frontend/src/components/device-config/DeviceConfigSection.tsx` (`DeviceConfigSection`) \
  Pinned by: `frontend/src/test/components/DeviceConfigSection.test.tsx` (`keeps Compare disabled until exactly two versions are selected`)
- **CFG-UI-4.** The Apply dialog applies now when its time is blank, showing
  `Apply failed: <error>` for an answer that is neither `success` nor `unknown`
  (a run that ended `timeout` included), `Apply not confirmed: <error>` for `unknown`
  (CFG-APPLY-7), and `Applied (run <first 8 characters>)` for `success` alone, and
  schedules at the chosen local time when one is set. A refusal the server
  explains reaches the user in words, through the helpers in `frontend/src/lib/errors.ts`:
  the 409 `driver_cannot_configure` on Apply now or Schedule shows its `message` and the
  driver's name, a restore 409 shows its sentence and up to three blocking reservations,
  each by its purpose and owner, either one alone when the other is blank, with its
  status, then `and N more` (for an admin the first 8 characters of its id follow the
  name, and stand alone when the server sent none; for anyone else one without a name
  reads `another user's reservation`; issue #2153), and any plain-string
  `detail` (a 403, a 422, the fail-closed 503) shows as given and a 422 validation list
  as `field: message` per entry (#1314); anything else shows `Apply request failed`,
  `Schedule failed`, or `Restore failed`. A New version refusal shows a string `detail`
  as given and a validation list as that text, never as an object. A Restore whose
  failure is not a refusal (no answer, an unreadable one, a 500, a gateway 502, 503, or 504;
  the route answers its 4xx and its fail-closed 503 before it writes) may have appended
  the version, so a toast that stays until dismissed reads `No usable answer came back,
  so the version may have been restored. Check the version list before trying again.`;
  after any failed Restore the version list is read again (issue #1813). \
  Enforced in: `frontend/src/components/device-config/DeviceConfigSection.tsx` (`DeviceConfigSection`, `CONFIG_RESTORE_ANSWER_LOST_TEXT`); `frontend/src/api/deviceConfig.ts` (`useRestoreDeviceConfigVersion`); `frontend/src/lib/removalOutcome.ts` (`toastWriteFailure`); `frontend/src/lib/errors.ts` (`configApplyErrorText`, `configRestoreErrorText`, `formatRestoreBlocked`); `frontend/src/lib/connectionSharing.ts` (`refusedByReservationLabel`) \
  Pinned by: `frontend/src/test/components/DeviceConfigSection.test.tsx` (`applies now and shows the run id on success`, `shows the stored error for a failed apply answer`, `never says Applied for an apply that ended %s`, `shows the driver gate's sentence when Apply now is refused with 409`, `shows the server's sentence when Apply now is refused with 403`, `schedules at the chosen time and sends it as ISO`, `shows the driver gate's sentence, not an object, when a schedule is refused`, `lists the blocking reservations when a restore is refused with 409, to a %s`, `shows the guard's sentence when a restore fails closed with 503`, `after %s it says the version may have been restored and reads the list again`, `a refusal (a 403 before the write) shows its text, not the lost-answer text, and reads the list again`, `shows a create refusal's string detail and a validation list as text (#1314)`); `frontend/src/test/lib/errors.test.ts` (`names each blocking reservation by purpose and owner, either one alone, with its short id for an admin only`, `lists an entry that holds only a status as another user's reservation, and skips one with nothing`, `says only another user's reservation for one the reader may not see, and the short id to an admin`, `shows at most three, then the count of the rest`, `falls back for any other shape, never returning an object`); `tests/e2e/test_device_config_apply_playwright.py` (`test_apply_now_answers_the_failed_run_and_records_it_on_the_version`, `test_schedule_from_the_dialog_queues_a_job_the_scheduler_fires`, `test_apply_now_says_when_the_outcome_is_not_known`)
- **CFG-UI-5.** The scheduled-applies panel reads one page of 50 jobs, the latest
  scheduled first, and refreshes it every 10 seconds, one request per poll and never a
  walk of every page; when the server's `total` is larger it says `Showing <rows> of
  <total> scheduled applies, latest scheduled first.` under the table, and a `pending`
  job past that page cannot be cancelled from the panel. The panel is hidden only when
  the list answered empty. A failed read before any list arrived shows the heading and
  the shared load error (`Could not load scheduled applies.` with the reason and Retry)
  in place of the table; a failed poll keeps the rows that already arrived (or, over a
  list that was empty, shows the heading) under `Could not refresh scheduled applies.`
  with the reason and Retry, with no alert, until a poll answers, or until a cancel of a
  job on that page takes (below): writing the job's new status records the page as read
  and clears the notice before any poll answers, and the notice shows again if the read
  that cancel starts fails. Each job shows its status and error, with Cancel only on a
  job shown `pending` (issue #1590), and only to the job's creator or an admin or
  superadmin, exactly the callers the route accepts (CFG-JOB-10: no device grant, no
  visibility check), so a Cancel that could only answer 403 is not offered. While a
  cancel of a job is out, from the panel or from the dry-run review (CFG-UI-6), that
  job's Cancel is held (`aria-disabled`, its click sends nothing, read from the
  mutation cache at the click, so also a second click before the held state is drawn
  and after the panel is left and opened again); a cancel of another job does not hold
  it. A cancel takes on a 204, and also on the route's 409 `Job is 'cancelled', not
  cancellable` (a cancel that committed behind a lost answer, or one from another tab):
  either means the job is `cancelled` now, a status that offers no Cancel, so it shows
  `Cancelled`, never a failure, and shows the job `cancelled` before the cancel settles
  in every cached copy that holds it (its own read and every device's job list page),
  so its Cancel is gone whether or not the read after it lands, and a read of those
  copies that was out before is dropped. A 409 for any other status, and every other
  refusal (a 4xx or a 503), shows the server's string `detail`, else `Cancel failed`;
  any other failure (no answer, an unreadable one, a 500, a gateway 502, 503, or 504) shows
  `No usable answer came back, so the scheduled apply may have been cancelled. Check
  the list before trying again.` in a toast that stays until dismissed. Every read that
  can hold the job is read again at once after any outcome,
  and the message does not wait for that read (issue #1812). \
  Enforced in: `frontend/src/components/device-config/ApplyJobsPanel.tsx` (`ApplyJobsPanel`); `frontend/src/api/deviceConfigJobs.ts` (`useApplyJobs`, `APPLY_JOBS_PAGE_SIZE`, `useCancelApplyJob`, `useCancelsOut`, `isCancelOut`, `isAlreadyCancelled`, `ALREADY_CANCELLED_DETAIL`); `frontend/src/components/ui/PageCapNotice.tsx` (`PageCapNotice`); `frontend/src/components/ui/LoadError.tsx` (`LoadError`, `LoadErrorNotice`); `frontend/src/lib/removalOutcome.ts` (`toastWriteFailure`) \
  Pinned by: `frontend/src/test/components/ApplyJobsPanel.test.tsx` (`renders nothing when the device has no scheduled applies`, `shows each job's status, error, author, and run, with Cancel only on pending`, `cancels a pending job through the API and confirms with a toast`, `shows the server's sentence when a cancel loses the race (409)`, `never toasts an object detail; a non-string refusal falls back`, `refreshes the job list every 10 seconds`, `a %s failure shows the load error under the heading, and Retry loads the rows`, `a failed poll keeps the rows under a refresh notice, and the next good poll clears it`, `no jobs, then a failed poll, shows the heading and the refresh notice; a good empty poll hides the panel`, `50 jobs of 73 show the cap line, one page per poll and no page walk`, `%s shows no cap line`, `names the page, the total, and the order`, `renders nothing for %s`, `a job shown %s offers Cancel only when pending, usable while no cancel of it is out`, `a second click while the first cancel is out sends nothing, and the 204 shows no failure`, `a double click, its second click before the panel has drawn the first as out, sends one cancel`, `a cancel out for one job holds only that job's Cancel`, `after a 204, while the read after it %s, the row shows cancelled and offers no Cancel, so no repeat can be sent`, `a read that was out when the cancel committed cannot land over the cancelled status, also when the panel was left meanwhile`, `a panel left and opened again while its cancel is out still holds that job's Cancel`, `a 204 records the page as read, so the refresh notice clears before any poll answers and shows again when the read after it fails`, `a cancel that committed behind a lost answer, clicked again before the read lands, reads as done`, `a first cancel answered 409 because the job is already cancelled (another tab) reads as done`, `a 204 shows the job cancelled in every cached copy that holds it: its own read and every device list page, and no other`, `a cancel sent from the dry-run review holds the panel's Cancel for that job, and only that job`, `a %s sees Cancel on a pending job that is %s: %s`, `with no signed-in user, no Cancel is offered`, `%s shows the server's detail, reads the list again at once, and the row acts again`, `%s says the cancel may have happened, until dismissed, and reads the list again at once`); `frontend/src/test/api/deviceConfigJobs.test.tsx` (`is the route's 409 for a cancelled job, word for word`, `is not %s`, `%s cancel resolves on the 409 for a cancelled job and rejects on the 409 for a running one`); `tests/unit/test_apply_job_cancel_wording_parity.py` (`test_the_route_refuses_a_job_that_is_not_pending_at_both_sites`, `test_the_frontend_reads_the_routes_409_for_a_cancelled_job_word_for_word`, `test_the_backends_wording_test_pins_the_same_text`, `test_the_text_differs_for_every_other_status`); `frontend/src/test/removal/removalPages.test.tsx` (`a removal the server takes shows no error and reads the list again`, `after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`, `%s shows its text while the read it starts is held, then the list is read again`); `frontend/src/test/pages/pageLoadFailureFollowUp.test.tsx` (`a %s failure shows the load error with its reason, never the empty text`, `Retry after a failure loads the rows and clears the alert`); `tests/e2e/test_device_config_apply_playwright.py` (`test_schedule_from_the_dialog_queues_a_job_the_scheduler_fires`, `test_cancel_a_pending_scheduled_apply_from_the_panel`)
- **CFG-UI-6.** The dry-run review polls the job every 2 seconds until it is `success`,
  `failed`, `skipped`, or `cancelled`, then shows the run's transcript with simulated
  rows marked; Confirm is enabled only on `success` with the run's commands read, and a
  refused confirm shows the server's `detail`. Until a read of the job answers, the review shows `Loading...`; when it
  fails, it shows `Its status is not known.` under `Could not load the dry-run job.` with
  the reason and Retry, which stay through every poll until one reads the job, and never
  `Waiting for dry-run to complete...` or `No run yet.` A failed poll after a good one
  keeps the status under `Could not refresh the dry-run job.` Commands that could not be
  read show `Could not load the captured commands.` with Retry, never `No commands
  recorded.` (issue #2398). Confirm is disabled until a read of the commands
  has succeeded (so while the first read is out, and after it failed), and its hover text
  says `Available once the captured commands have been read`; an answer that none were recorded enables it as commands do, and a later
  refresh, on its way or failed, leaves it enabled. A dry-run that succeeded and names no
  run has no commands to read, so Confirm stays disabled. Cancel
  dry-run is disabled unless the job reads `pending` or no read of the job has answered
  (the route judges the job itself, and this is the only way here to stop it): the route cancels only a `pending` job
  (CFG-JOB-10), so `running`, `success`, `failed`, `skipped`, `cancelled`, and any
  other status would answer 409. The review opens only on the job its own assistant
  turn scheduled with the user's token, so the user is the job's creator and the
  route's creator-or-admin rule always holds. While a cancel of the job is out, from
  the review or the scheduled-applies panel (CFG-UI-5), Cancel dry-run is held
  (`aria-disabled`, never `disabled`, so it keeps focus) and reads `Cancelling...`, a
  click sends nothing (read from the mutation cache at the click, so also a second
  click before the held state is drawn), and Confirm is disabled, also in a review
  closed and opened again meanwhile. A cancel takes on a 204, and also on the route's
  409 `Job is 'cancelled', not cancellable` (a cancel that committed behind a lost
  answer, or one from another tab): either shows `Dry-run cancelled.`, never a
  failure, shows the job `cancelled` before the cancel settles in every cached copy
  that holds it (as CFG-UI-5), and closes the review. A 409 for any other status, and
  every other refusal (a 4xx or a 503), shows the server's string `detail`, else
  `Failed to cancel dry-run`; any other failure (no answer, an unreadable one, a 500,
  a gateway 502, 503, or 504) shows `No usable answer came back, so the dry-run may have
  been cancelled. Check its status here before trying again.` in a toast that stays
  until dismissed. After a failure the review stays open; the job and the device
  lists are read again at once after any outcome, and the message does not wait for
  that read (issue #1812). \
  Enforced in: `frontend/src/components/reservations/AIApplyConfirmModal.tsx` (`AIApplyConfirmModal`); `frontend/src/api/deviceConfigJobs.ts` (`useApplyJob`, `TERMINAL_STATUSES`, `useCancelApplyJobById`, `useCancelsOut`, `isCancelOut`, `isAlreadyCancelled`); `frontend/src/lib/removalOutcome.ts` (`toastWriteFailure`); `frontend/src/hooks/useHeldFailure.ts` (`useHeldFailure`); `frontend/src/components/ui/ReadFailure.tsx` (`ReadFailure`); `frontend/src/components/reservations/CapturedCommands.tsx` (`CapturedCommands`) \
  Pinned by: `frontend/src/test/components/AIApplyConfirmModal.test.tsx` (`renders the plan text`, `shows the transcript with simulated badges once the dry-run succeeds`, `disables Confirm until the dry-run succeeds`, `Confirm POSTs to the confirm endpoint and closes`, `Cancel button cancels the dry-run job and closes`, `Confirm endpoint 409 (failed dry-run) surfaces detail as toast`, `a job that reads %s: Cancel dry-run enabled is %s`, `while no read of the job has answered with it (the first %s), Cancel dry-run is enabled and Confirm is not`, `a job that cannot be read says so through every poll, without a blink, until a poll reads it`, `a poll that fails after a good one keeps the status read and says it is not new`, `another job's review starts as loading, never with the failure of the job before it`, `with the read of the commands %s, Confirm waits unless they were read`, `Confirm waits through a Retry of the commands, can be pressed once it answers, and stays so when a later refresh fails`, `the commands of the job before, answered %s, do not enable the review of another job opened %s`, `a dry-run that succeeded and names no run has no commands to read, so Confirm stays disabled`, `a double click, its second click before the review has drawn the first as out, sends one cancel`, `while the cancel is out, Cancel dry-run is held (aria-disabled, never disabled, focus kept) and reads Cancelling..., also in a review closed and opened again`, `a cancel that committed behind a lost answer, clicked again before the read lands, reads as done`, `a first cancel answered 409 because the job is already cancelled (another tab) reads as done`, `while the cancel is out, Confirm stays disabled even when the job reads success`, `after a 204, while the read after it %s, the job shows cancelled and Cancel dry-run stays disabled`, `%s shows the server's detail, keeps the review open, and reads the job again at once`, `a refusal with no text of its own shows the fallback`, `%s says the cancel may have happened, until dismissed, keeps the review open, and reads the job again at once`); `frontend/src/test/api/deviceConfigJobs.test.tsx` (`is the route's 409 for a cancelled job, word for word`, `is not %s`, `%s cancel resolves on the 409 for a cancelled job and rejects on the 409 for a running one`); `tests/unit/test_apply_job_cancel_wording_parity.py` (`test_the_frontend_reads_the_routes_409_for_a_cancelled_job_word_for_word`); `frontend/src/test/removal/removalPages.test.tsx` (`a removal the server takes shows no error and reads the list again`, `after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`, `%s shows its text while the read it starts is held, then the list is read again`); `frontend/src/test/components/ApplyJobsPanel.test.tsx` (`a cancel sent from the dry-run review holds the panel's Cancel for that job, and only that job`); `tests/e2e/test_device_config_apply_playwright.py` (`test_dry_run_review_shows_the_transcript_and_confirm_queues_the_real_apply`)
- **CFG-UI-7.** A failed read behind View (`Could not load this config version.`) or
  Compare (`Could not load the config diff.`), or an answer that is not a JSON object,
  shows the shared load error with Retry as the dialog's body, never an empty dialog;
  while a Retry's read is on its way the button reads `Retrying...` (issue #1590). \
  Enforced in: `frontend/src/components/device-config/DeviceConfigSection.tsx` (`ViewVersionModal`, `DiffModal`) \
  Pinned by: `frontend/src/test/pages/pageLoadFailureFollowUp.test.tsx` (`a %s failure shows the load error with its reason, never the empty text`, `Retry after a failure loads the rows and clears the alert`, `a 200 JSON list shows the load error, never an empty dialog`, `the Retry button reads Retrying... until the read answers`)
- **CFG-UI-8.** The version table marks `Current`, with the title `The version the last
  successful apply pushed to the device`, on the one version whose id the list's
  `current_config_version_id` names (CFG-VER-17), read from the first page of the walk
  of CFG-UI-1, and marks none when it is null, names no listed version, or is not text
  (an inventory that does not send it). Apply now reads the list again when it settles,
  a success or a failure, without making the outcome wait, so the mark moves after a
  real apply that succeeded and after a failure that may have followed one (issue
  #2070). A scheduled apply moves the pointer when it fires, and the table shows that
  at its next read. \
  Enforced in: `frontend/src/components/device-config/DeviceConfigSection.tsx` (`DeviceConfigSection`, `VersionRow`, `CURRENT_VERSION_TITLE`); `frontend/src/api/deviceConfig.ts` (`useAllDeviceConfigVersions`, `useApplyDeviceConfigVersion`) \
  Pinned by: `frontend/src/test/components/DeviceConfigSection.test.tsx` (`marks the version the device runs, not the newest one`, `marks no version when the current id is %s`, `takes the current id from the first page of the walk`, `moves the mark after Apply now succeeds, by reading the list again`, `reads the list again after an apply that failed with no usable answer`)

**Out of scope.** When the assistant opens the review (`ai-features.md`); the rest of
the device page (`inventory.md`).

### 8.13 Driver loading and the driver cache

**What it does.** Before running a driver, execution makes sure it holds an extracted,
checked copy of exactly the package version the device's template names, downloading it
from inventory once per version.

**Surfaces.** `load_driver` in `services/execution/app/services/driver_loader.py`,
called by every driver action, the wiring consumer, the dynamic-instance consumer, and
the internal config-schema route. How a load failure is classified for the wiring rows
is WIRE-DRIVER-7 in `provisioning-and-wiring.md`.

**Rules.**

- **CFG-LOAD-1.** The cache is one row per driver; it is used only when its SHA256
  equals the one the device names and its directory still exists. A row for another
  SHA256 is a miss and is left exactly as it is, directory included, until a load of
  the named version succeeds and replaces it (CFG-LOAD-5), so a load that fails (a
  download that fails or does not hash to the named SHA256, CFG-LOAD-7, or a package
  that cannot load) leaves the entry a device whose template still names that version
  keeps using; before issue #1821 a different SHA256 deleted the row and its directory
  before the download. A row for the named SHA256 whose directory is missing is
  deleted. \
  Enforced in: `services/execution/app/services/driver_loader.py` (`get_cached_driver`) \
  Pinned by: `services/execution/tests/test_driver_loader_advanced.py` (`test_cache_miss`, `test_cache_hit`, `test_cache_entry_for_another_sha256_is_a_miss_and_is_kept`, `test_cache_path_missing`); `services/execution/tests/test_driver_loader_load.py` (`test_load_driver_cache_hit`, `test_a_failed_load_leaves_the_entry_for_another_version_exactly_as_it_was`); `services/execution/tests/test_config_schema_endpoint.py` (`test_config_schema_fails_open_and_never_answers_another_versions_schema`)
- **CFG-LOAD-2.** A miss downloads the archive from inventory's internal download route
  with the internal token, httpx's 30 second timeout per phase, and a 120 second total
  deadline (`DRIVER_DOWNLOAD_DEADLINE_SECONDS`, a constant, issue #1498), so a response
  that keeps dripping under the per-phase timeout still ends; a failure, the deadline
  included, raises a `RuntimeError` naming only the cause's class (`TimeoutError` for
  the deadline), which callers treat as transient. The archive is read into memory, so
  a download cut off leaves nothing on disk and no cache row. A cancellation from
  outside, an outer deadline that expires first included, propagates as itself and is
  never turned into that failure. \
  Enforced in: `services/execution/app/services/driver_loader.py` (`download_driver_package`, `DRIVER_DOWNLOAD_DEADLINE_SECONDS`, `load_driver`) \
  Pinned by: `services/execution/tests/test_driver_loader_load.py` (`test_download_driver_package_success`, `test_download_driver_package_failure`, `test_load_driver_download_failure`, `test_load_driver_download_failure_sanitizes_foreign_text`); `services/execution/tests/test_upstream_total_deadlines.py` (`test_deadlines_are_the_documented_constants`, `test_download_drip_is_cut_at_the_total_deadline`, `test_download_under_the_deadline_returns_the_body`, `test_load_driver_maps_a_download_deadline_to_the_transient_failure`, `test_cancelling_a_download_propagates_and_is_not_a_deadline`, `test_an_outer_timeout_shorter_than_the_download_deadline_is_the_outer_one`)
- **CFG-LOAD-3.** The archive is extracted into a directory of the load's own,
  `DRIVER_CACHE_PATH/<driver id>-<random hex>`, never shared with another load: a
  `.zip`, or a `.tar.gz` or `.tgz` through the tar `data` filter; entries cannot land
  outside the directory. Before anything is written, the directory included, the
  archive's entry count must be at most `MAX_ARCHIVE_ENTRIES` (10,000) and its declared
  uncompressed total (the sum of the zip entries' `file_size`, or of the tar members'
  `size`) at most `MAX_EXTRACTED_BYTES` (100 MiB); fixed constants, no setting. Past
  either, extraction raises `PackageLimitError`
  (`Driver package has more than 10000 entries; nothing was extracted` or
  `Driver package declares more than 104857600 bytes uncompressed; nothing was extracted`),
  and tar headers are read one at a time so a member past a ceiling is never
  decompressed. A tar is opened through `herd_common.bounded_tar.open_bounded_tar`
  (inventory's upload opens it the same way, INV-DRV-7): a pax extended header, a GNU
  long name or long link, or a Solaris extended header whose record, rounded up to the
  512-byte block, is over `MAX_TAR_READ_BYTES` (1 MiB) is refused at its header block by
  `BoundedTarInfo`, from the size it declares and before any of the record is read, and
  no single read from the decompressed stream may exceed that bound (`BoundedTarStream`,
  the second line). Either raises `TarReadLimitError`, which extraction maps to
  `PackageLimitError`
  (`Driver package has a tar header record over 1048576 bytes (a pax extended header or GNU long name); nothing was extracted`)
  before the record is read into memory (issues #1179 and #1279). The header check does
  not depend on how tarfile reads the record: Python 3.13.18 reads it in 1 MiB chunks,
  which the per-read bound alone no longer refused. Since issue #1649 a tar is walked,
  twice, through `herd_common.bounded_tar.BoundedTarWalk` with `DRIVER_PACKAGE_CEILINGS`
  (inventory's upload walks with the same ceilings, INV-DRV-7): the check walks the whole
  archive first and writes nothing, then extraction walks it again from the start and
  hands the walk to `extractall`. Each walk holds one member at a time, except the
  members tarfile reads ahead during a link lookup (a hard or symbolic link that cannot
  be made on disk; at most the entry ceiling, after the check pass) and the directory
  members `extractall` keeps until it sets their attributes at the end (at most the
  entry ceiling). The walk refuses, as
  `PackageLimitError` with a fixed text, the member after 10,000 entries (the same text
  as the entry ceiling above); more than 104,857,600 bytes of decompressed stream,
  header blocks, extended headers, member data, and padding all counted, and a backward
  seek counted as every byte from the start of the stream to its target (a gzip stream
  decompresses those again), so a package whose members declare little but whose
  headers are large is refused
  (`Driver package has more than 104857600 bytes uncompressed, headers and padding included; nothing was extracted`);
  more than 1,048,576 bytes of pax extended headers and GNU long names in front of one
  member
  (`Driver package has more than 1048576 bytes of pax extended headers and GNU long names in front of one member; nothing was extracted`);
  more than 4,096 bytes of pax global headers in the archive
  (`Driver package has more than 4096 bytes of pax global headers; nothing was extracted`);
  a member read while the pax global headers hold a `size` record, at that member's
  header block (tarfile finds the next header from the size in the member's own header
  block and then gives the member the global size, so the two would disagree)
  (`Driver package has a pax global header that sets a member size, which is not supported; nothing was extracted`);
  and a sparse member of any GNU format
  (`Driver package has a sparse member, which is not supported; nothing was extracted`).
  Both header ceilings count each header's declared size rounded up to the 512-byte
  block; a single extended header over `MAX_TAR_READ_BYTES` keeps the refusal above.
  Each refusal comes at the header, read, or seek that passes its ceiling, before the
  stream moves past it; the declared-size sum above is still checked at each member's
  header. The check pass also refuses a member whose declared size is negative
  (`Driver package has a member with a negative size, which is not supported; nothing was extracted`);
  tarfile hands such a size over only on a member that is not a regular file, and
  reads a regular member with one as the end of the archive. A hard link that cannot
  be made on disk (its target file is not there, or the filesystem refuses the link)
  fails the extraction; before #1649, when the target was in the archive, tarfile
  copied it instead. Python's tarfile now looks the target up among members the walk
  no longer holds, so the failure's class is `ValueError` where a missing target was
  `KeyError`. A symbolic link that cannot be made on disk (for example, its name is
  already a directory there) also makes tarfile look its target up in the archive,
  reading the rest of the archive ahead; extraction then goes on, whether or not the
  lookup finds the target (when it does, tarfile extracts the target in the link's
  place), and extracting the data of the members read ahead seeks back to it, which
  the stream ceiling counts as reading again from the start. A refusal in the
  extraction pass, which can only follow such a read-ahead, comes after files were
  written, and its text ends differently
  (`Driver package has more than 104857600 bytes uncompressed, headers and padding included; extraction stopped`);
  `load_driver` removes the directory before it raises, and the package validator
  removes its temporary directory once its report is built. The package validator
  extracts through the same function. Any other name, a corrupt archive, or an archive past a ceiling
  raises `DriverPackageError` naming only the cause's class, and the directory is
  removed. \
  Enforced in: `services/execution/app/services/driver_loader.py` (`extract_driver_package`, `_extract_tar_gz`, `_walk_tar`, `_check_archive_limits`, `_tar_refusal`, `MAX_ARCHIVE_ENTRIES`, `MAX_EXTRACTED_BYTES`, `TAR_READ_REFUSAL`, `NEGATIVE_SIZE_REFUSAL`, `PackageLimitError`, `load_driver`); `services/common/herd_common/bounded_tar.py` (`open_bounded_tar`, `BoundedTarInfo`, `EXTENDED_HEADER_TYPES`, `BoundedTarStream`, `MAX_TAR_READ_BYTES`, `TarReadLimitError`, `BoundedTarWalk`, `DRIVER_PACKAGE_CEILINGS`, `TarCeilings`, `TarCeilingError`, `ceiling_text`) \
  Pinned by: `services/execution/tests/test_driver_archive_ceilings.py` (`test_the_extraction_ceilings_are_herd_commons_driver_ceilings`, `test_a_package_past_a_ceiling_is_refused_before_anything_is_written`, `test_a_global_size_record_is_refused_by_the_check_pass`, `test_header_bytes_count_toward_the_stream_ceiling`, `test_a_refused_package_is_read_no_further_than_its_ceiling`, `test_a_member_declaring_a_terabyte_is_refused_on_its_declared_size`, `test_the_stream_ceiling_counts_from_herd_commons_value_not_max_extracted_bytes`, `test_a_package_at_every_driver_ceiling_extracts`, `test_one_more_entry_than_the_ceiling_is_refused`, `test_a_large_honest_package_extracts_unchanged`, `test_every_checked_in_driver_package_extracts_byte_for_byte`, `test_both_passes_hold_one_member_at_a_time`, `test_a_hard_link_to_a_missing_file_fails_as_the_plain_extraction_did`, `test_a_refusal_in_the_extraction_pass_does_not_say_nothing_was_extracted`, `test_a_refusal_in_the_check_pass_keeps_its_text_under_the_same_ceiling`, `test_a_member_with_a_negative_size_is_refused_by_the_check_pass`, `test_a_regular_member_with_a_negative_size_ends_the_archive_in_tarfile`, `test_load_driver_records_a_refused_package_by_class_name_only`, `test_load_driver_removes_the_directory_after_a_refusal_in_the_extraction_pass`, `test_load_driver_loads_a_package_with_a_large_pax_header`, `test_the_validator_reports_a_refused_package_by_class_name_only`, `test_the_validator_removes_its_directory_after_a_refusal_in_the_extraction_pass`, `test_the_validate_route_answers_a_refused_package_with_its_report`); `services/common/tests/test_bounded_tar_walk.py` (`test_the_driver_package_ceilings_are_the_documented_values`, `test_each_ceiling_has_a_fixed_text_naming_it_and_its_value`, `test_the_entry_ceiling_passes_at_its_value_and_refuses_one_more`, `test_the_driver_entry_ceiling_passes_at_10000_entries`, `test_a_billion_tiny_members_are_refused_after_the_ceiling_plus_one_header`, `test_the_stream_ceiling_passes_at_the_bytes_the_walk_moves_and_refuses_one_less`, `test_header_bytes_count_against_the_stream_ceiling_not_only_member_data`, `test_a_member_declaring_a_terabyte_is_refused_before_the_stream_passes_over_it`, `test_a_stream_of_concatenated_gzip_members_is_bounded_as_one_stream`, `test_a_gzip_inside_the_gzip_is_not_a_tar`, `test_a_truncated_gzip_stream_raises_its_own_error_unchanged`, `test_the_stream_seeks_from_the_start_only`, `test_a_seek_before_the_start_is_refused_before_it_is_counted`, `test_a_long_name_record_at_the_member_header_ceiling_passes_and_one_byte_more_is_refused`, `test_a_run_of_extended_headers_is_counted_together`, `test_a_header_counts_the_block_tarfile_reads_not_the_size_it_declares`, `test_the_run_starts_again_at_each_member`, `test_a_run_of_two_headers_each_under_the_read_bound_is_refused_together`, `test_one_header_over_the_read_bound_is_the_read_bound_refusal_whatever_the_ceilings`, `test_a_pax_header_just_under_the_read_bound_walks_under_the_driver_ceilings`, `test_a_long_run_of_empty_extended_headers_ends_in_recursion_error_unchanged`, `test_global_headers_are_counted_over_the_whole_archive`, `test_the_driver_global_ceiling_passes_4096_bytes_and_refuses_one_byte_more`, `test_a_flood_of_global_headers_is_refused_after_the_ceiling`, `test_a_global_size_record_is_refused`, `test_a_global_record_that_does_not_set_a_size_walks`, `test_a_backward_seek_is_charged_as_a_rewind`, `test_git_archive_global_header_walks_under_the_driver_ceilings`, `test_a_sparse_member_is_refused_before_its_map_is_read`, `test_tarfile_still_has_the_methods_the_walk_overrides`, `test_the_walk_holds_one_member_at_a_time`, `test_members_tarfile_reads_ahead_are_walked_once_in_order_and_counted`, `test_each_walk_keeps_its_own_totals`, `test_a_refusal_at_the_first_header_comes_from_the_constructor`, `test_the_walk_reads_member_data_through_extractfile`); `services/execution/tests/test_driver_loader.py` (`test_extract_zip`, `test_extract_unsupported_format`); `services/execution/tests/test_driver_loader_advanced.py` (`test_extract_tar_gz`, `test_extract_tgz`); `services/execution/tests/test_driver_loader_security.py` (`test_zip_traversal_does_not_escape_destination`, `test_zip_absolute_path_entry_is_contained`, `test_zip_corrupt_archive_raises`, `test_tar_gz_corrupt_archive_raises`, `test_tar_gz_symlink_escape_is_blocked_by_data_filter`, `test_tar_gz_traversal_blocked_by_data_filter`, `test_extraction_ceilings_are_the_documented_constants`, `test_zip_declaring_more_than_the_byte_ceiling_is_refused_before_writing`, `test_tar_gz_declaring_more_than_the_byte_ceiling_is_refused_before_writing`, `test_zip_with_more_than_the_entry_ceiling_is_refused_before_writing`, `test_tar_gz_with_more_than_the_entry_ceiling_is_refused_before_writing`, `test_archive_exactly_at_both_ceilings_extracts`, `test_archive_one_byte_over_the_ceiling_is_refused`, `test_archive_one_entry_over_the_ceiling_is_refused`, `test_tar_read_bound_is_the_documented_constant`, `test_an_oversized_tar_header_record_is_refused_before_it_is_read`, `test_a_pax_header_just_under_the_read_bound_extracts`, `test_a_well_formed_pax_header_just_over_the_read_bound_is_refused`, `test_long_member_names_still_extract`, `test_member_data_larger_than_the_read_bound_extracts`); `services/common/tests/test_bounded_tar.py` (`test_a_read_over_the_bound_or_unbounded_is_refused_without_reading`, `test_member_data_over_the_bound_is_read_in_chunks`, `test_one_whole_read_of_member_data_over_the_bound_is_refused`, `test_an_extended_header_over_the_bound_is_refused_at_its_header_block`, `test_the_header_check_alone_refuses_without_the_read_bound`, `test_control_a_plain_tarinfo_reads_the_whole_record`, `test_a_long_name_record_at_the_bound_is_read_and_one_byte_over_is_refused`, `test_a_3000_byte_path_extracts_through_both_guards`, `test_tarfile_still_has_the_methods_bounded_tar_info_uses`, `test_open_bounded_tar_refuses_a_tarinfo_without_the_header_check`); `services/execution/tests/test_driver_loader_load.py` (`test_load_driver_extraction_failure`, `test_load_driver_extraction_failure_sanitizes_foreign_text`, `test_load_driver_refuses_archive_over_the_entry_ceiling`)
- **CFG-LOAD-4.** The extracted package must hold `driver.py` with a plain top-level
  `class Driver` statement that provides every method `REQUIRED_METHODS` lists for the
  template's connection type (an unknown connection type fails). `load_driver` checks
  this by parsing `driver.py`, never importing it, so no package code runs in the
  execution process; the package validator uses the same check (CFG-VAL-4). A `Driver`
  bound any other way (an assignment, an import, a class statement nested in an `if`,
  `try`, or function) fails with
  `driver.py must define Driver with a plain top-level class statement`; no `Driver` at
  all fails with `driver.py must define a class named Driver`. A method counts only
  when a binding that could be callable provides it: in the class body a `def`, an
  `async def`, a nested class, an import, or an assignment whose value is not a literal;
  an assignment of such a value onto `Driver` at module level; or a base class that is
  itself a top-level class statement in `driver.py` and provides it the same way
  (followed recursively). An annotation with no value and an assignment of a literal
  (`None`, a string, a number, a container, an f-string, a comprehension) provide
  nothing, and a literal hides an inherited method; in the class body and the
  module-level statements after the class, which run in order, a later `del` or literal
  assignment removes an earlier binding (issue #1179). When a method could come from
  code the parser cannot read (a base imported from another module or written as an
  expression, a class decorator, a metaclass or other class keyword,
  `setattr(Driver, ...)` anywhere in the file), the method check passes and a missing
  method fails the sandboxed call that needs it. Top-level code in `driver.py` first
  runs, in the sandbox, at config-schema extraction (CFG-LOAD-5) or the first driver
  call, so an import that raises fails that call rather than the load. Every parse
  failure (`PARSE_FAILURES`: a syntax error, a null byte or decode error, an unreadable
  file, and the parser's own `RecursionError` or `MemoryError`) is the same permanent
  failure (issue #1178). A failure raises `DriverPackageError`
  `Driver validation failed: <reasons>`, a parse error named by class only
  (`Failed to load driver.py: SyntaxError`), and the directory is removed; it is also
  removed when a package check raises instead of returning errors, and that exception
  reaches the caller unchanged. \
  Enforced in: `services/execution/app/services/driver_structure.py` (`driver_structure_errors`, `parse_python_file`, `PARSE_FAILURES`, `REQUIRED_METHODS`, `DriverSourceError`); `services/execution/app/services/driver_loader.py` (`validate_driver`, `load_driver`) \
  Pinned by: `services/execution/tests/test_driver_loader.py` (`test_validate_valid_l1_driver`, `test_validate_missing_driver_py`, `test_validate_missing_driver_class`, `test_validate_missing_methods`, `test_validate_unknown_connection_type`, `test_validate_syntax_error_driver`); `services/execution/tests/test_driver_loader_advanced.py` (`test_validate_management_driver`, `test_validate_l1_driver_against_l2_type`, `test_required_methods_dict_completeness`); `services/execution/tests/test_driver_loader_load.py` (`test_load_driver_validation_failure`, `test_load_driver_validate_parse_failure_sanitizes_foreign_text`, `test_load_driver_never_runs_driver_code_in_process`, `test_load_driver_parser_crash_is_permanent_and_leaves_nothing`, `test_load_driver_three_parser_crash_loads_leave_no_directory`, `test_load_driver_removes_the_directory_when_a_package_check_raises`); `services/execution/tests/test_driver_load_sanitize_run.py` (`test_run_driver_action_parser_crash_stores_the_permanent_load_text`); `services/execution/tests/test_driver_loader_security.py` (`test_validate_never_runs_driver_top_level_code`, `test_validate_reports_syntax_error_in_driver`); `services/execution/tests/test_driver_structure.py` (`test_driver_not_bound_by_a_top_level_class_statement_is_refused`, `test_methods_inherited_from_a_top_level_base_count`, `test_a_followed_base_that_lacks_a_method_still_reports_it`, `test_class_body_bindings_other_than_def_count`, `test_module_level_attribute_assignment_counts`, `test_methods_from_code_a_parser_cannot_read_are_not_refused`, `test_driver_never_runs_top_level_code`, `test_a_parser_crash_is_a_parse_failure`, `test_parse_failures_name_every_class_the_parser_can_raise`, `test_each_parse_failure_class_becomes_a_driver_source_error`, `test_an_unrelated_error_is_not_relabelled_as_a_parse_failure`, `test_a_class_body_binding_that_is_never_callable_does_not_count`, `test_a_class_body_binding_that_could_be_callable_counts`, `test_a_literal_in_the_class_body_hides_an_inherited_method`, `test_a_del_in_the_class_body_exposes_the_inherited_method`, `test_a_module_level_statement_after_the_class_can_remove_a_method`, `test_a_module_level_literal_then_callable_counts`, `test_bindings_in_code_that_may_not_run_pass_by_decision`, `test_a_method_assigned_onto_a_followed_base_is_reported_missing`, `test_a_method_added_by_rebinding_the_class_is_reported_missing`, `test_a_method_assigned_only_inside_an_uncalled_function_counts`, `test_a_driver_py_that_parses_but_does_not_compile_passes`); `tests/unit/test_checked_in_drivers_structure.py` (`test_checked_in_driver_passes_the_shared_structural_check`)
- **CFG-LOAD-5.** A good package's SHA256, directory, metadata, and published schema
  are written to the driver's cache row. With no row, the row is inserted with
  `ON CONFLICT (driver_id) DO NOTHING` and read back. A row for another SHA256, or whose
  directory is gone, is replaced in place (same id) by ONE compare-and-swap UPDATE,
  guarded on the row id and on the `sha256` and `local_path` the load read, that writes
  all four columns, so the row always holds one version's SHA256, directory, metadata,
  and schema together (issue #1821). When it updates the row, the load commits, THEN
  removes the replaced directory, and serves its own; a commit that fails leaves the row
  and the replaced directory as they were and removes the load's own extraction, as
  any exception while the row is written does. When it updates nothing (another load
  changed the row after this load's read), the load reads the row again and starts
  over: it adopts a row now holding its own version with its directory present
  (CFG-LOAD-6), and otherwise tries the compare-and-swap against the row as it is now.
  After `CACHE_ROW_WRITE_ATTEMPTS` (3) reads that each found the row changed before the
  write, the load serves its own extraction for that call without recording it: no row
  names that directory, so no later load removes it, and the loader cannot remove it
  either, because the caller runs the driver from it after `load_driver` returns and
  the loader is not told when that ends; it stays under the cache path until removed
  by hand. The replace is the only place an entry for another SHA256 is removed, and
  it runs only after the download was checked (CFG-LOAD-7) and the package checked
  (CFG-LOAD-4). \
  Enforced in: `services/execution/app/services/driver_loader.py` (`load_driver`, `_record_cache_row`, `CACHE_ROW_WRITE_ATTEMPTS`) \
  Pinned by: `services/execution/tests/test_driver_loader_load.py` (`test_load_driver_download_and_cache`, `test_load_driver_updates_existing_cache`, `test_load_driver_updates_existing_row_under_concurrent_insert`, `test_load_driver_replaces_row_of_another_package_and_removes_its_directory`, `test_a_good_load_of_a_new_version_replaces_the_entry_and_removes_its_directory`, `test_two_versions_racing_leave_a_row_whose_four_columns_belong_to_one_version`, `test_a_failed_commit_on_the_replace_leaves_the_entry_and_its_directory`, `test_a_row_changed_by_other_loads_on_every_try_is_left_to_them`); `services/execution/tests/test_driver_cache_unchecked_entries_live_pg.py` (`test_two_versions_racing_after_the_upgrade_leave_one_versions_row`); `tests/integration/test_driver_flow.py` (`test_a_run_after_a_driver_file_replace_runs_the_new_bytes`)
- **CFG-LOAD-6.** Concurrent first loads of one driver both succeed: each extracts into
  its own directory (CFG-LOAD-3), their schema extractions may run at the same time on
  worker threads (CFG-SCHEMA-11), the insert that loses the unique driver id does
  nothing, and the loser, finding the winner's row for the same SHA256 with its
  directory present, returns the winner's directory and removes its own. The same
  holds for concurrent loads of one version over a row for another (every row right
  after migration 0026, CFG-LOAD-8, and every load after a driver file replace): one
  compare-and-swap replaces the row (CFG-LOAD-5), every other finds its write refused,
  reads the row again, and adopts the winner's directory, so one directory is left and
  every caller gets it (issue #1821). \
  Enforced in: `services/execution/app/services/driver_loader.py` (`load_driver`, `_record_cache_row`); `services/execution/app/models/driver_cache.py` (`DriverCache`) \
  Pinned by: `services/execution/tests/test_driver_loader_load.py` (`test_concurrent_first_loads_of_one_driver_both_succeed`, `test_load_driver_adopts_row_written_after_its_own_read`, `test_concurrent_loads_of_one_version_over_another_versions_entry_share_one_directory`); `services/execution/tests/test_driver_load_off_loop.py` (`test_two_first_loads_extract_concurrently_and_both_succeed`); `services/execution/tests/test_driver_cache_unchecked_entries_live_pg.py` (`test_concurrent_first_loads_after_the_upgrade_share_one_directory`)
- **CFG-LOAD-7.** An entry is used only for the version its SHA256 names, and is
  recorded only for downloaded bytes that hash to that SHA256 (issue #1821), so what
  the loader extracted into an entry's directory is the package version its SHA256
  names. A hit serves the recorded directory without reading it from disk again, so
  a change made to the directory after the extraction is not detected. The SHA256 a load is given must be 64 lowercase hexadecimal
  characters, the form inventory records; any other value (None, the callers'
  `unknown` fallback for a record without the key, an empty, shorter, longer,
  uppercase, or non-hexadecimal string, a value that is not a str) is refused before
  the cache is read and before any download, with `DriverDigestInvalidError`, so it
  never loads and never matches a row. On a miss the downloaded bytes, as held in
  memory, are hashed before anything is extracted or written; a digest that differs
  from the one given raises `DriverDigestMismatchError`: nothing is extracted, no
  cache row is written, and an entry for another SHA256 stays as it was (CFG-LOAD-1).
  The comparison is a plain one: the digest is not secret (inventory returns it in
  every device and template read). Both errors are `RuntimeError`s and transient
  (`is_permanent_load_failure` is false): a replace read across its commit (the device
  read before it, the download after) is the ordinary cause, and the next attempt reads
  the record again. The stored text is `driver load failed: DriverDigestMismatchError`
  or `driver load failed: DriverDigestInvalidError` (the run, CFG-EXEC-9; the wiring
  rows, WIRE-DRIVER-7, one attempt counted, so one that persists stops at
  `WIRING_RETRY_MAX_ATTEMPTS`; a dynamic create is nacked and dead-lettered at the last
  delivery with the class name in the failure callback, DYN-CREATE-13 and DYN-DLQ-1; a
  teardown is nacked, DYN-DESTROY-8; the internal config-schema route answers
  `has_schema: false`; the L3 VRF capability check returns the text as the drive
  gate's reason, which the retry tick records with one attempt counted, so it stops at
  `WIRING_RETRY_MAX_ATTEMPTS` and the downloads with it, and a reconcile records with
  none, WIRE-L3-14). The execution service log line names the digest of the bytes it downloaded; the expected one is on the device's or template's record. A mismatch
  that persists means the stored archive and the driver's recorded SHA256 disagree,
  and a file replace of the right package repairs it. \
  Enforced in: `services/execution/app/services/driver_loader.py` (`load_driver`, `is_sha256_hex`, `DriverDigestInvalidError`, `DriverDigestMismatchError`, `is_permanent_load_failure`) \
  Pinned by: `services/execution/tests/test_driver_loader_load.py` (`test_a_download_whose_bytes_do_not_hash_to_the_expected_sha256_is_refused`, `test_one_changed_byte_anywhere_in_the_download_is_refused`, `test_a_download_one_hex_character_away_from_the_expected_sha256_is_refused`, `test_a_download_whose_bytes_hash_to_the_expected_sha256_loads_and_is_recorded_under_it`, `test_mismatched_bytes_then_the_right_bytes_under_the_same_sha256_load_the_right_bytes`, `test_an_expected_value_that_is_not_a_sha256_never_loads_and_never_hits_a_row`, `test_is_sha256_hex_refuses_every_near_miss`, `test_is_sha256_hex_accepts_every_digest_inventory_records`); `services/execution/tests/test_driver_load_sanitize_run.py` (`test_run_driver_action_records_a_download_that_does_not_hash_to_the_devices_sha256`, `test_run_driver_action_for_a_device_record_without_a_sha256_never_loads`); `services/execution/tests/test_wiring_driver_load_classification.py` (`test_a_digest_failure_is_transient_with_one_attempt_and_its_own_class_name`, `test_a_digest_mismatch_that_persists_ends_at_the_retry_attempts_cap`, `test_a_vrf_gate_digest_mismatch_counts_an_attempt_per_tick_and_stops_at_the_cap`, `test_the_reconcile_records_a_vrf_gate_refusal_over_the_sha256_with_no_attempt`); `services/execution/tests/test_nats_consumer_dynamic.py` (`test_create_recipe_digest_mismatch_naks_and_dead_letters_only_at_the_last_delivery`, `test_teardown_recipe_digest_mismatch_is_transient_and_leaves_the_row`); `services/execution/tests/test_config_schema_endpoint.py` (`test_config_schema_fails_open_and_never_answers_another_versions_schema`)
- **CFG-LOAD-8.** Entries cached before CFG-LOAD-7 load once more: execution migration
  0026 sets every existing row's `sha256` to `unchecked`, which no load can ask for
  (CFG-LOAD-7), so each driver's next load is a miss that downloads, checks, and
  replaces the row in place and removes the old directory (CFG-LOAD-5); until then the
  row and its directory stay as they are. The cost is one extra download per cached
  driver, and one consequence an operator sees: before the upgrade a cached driver kept
  running through an inventory or package storage outage, while a marked row is never
  served, so during such an outage, until one download of a driver has succeeded
  since the upgrade, each load of it fails as a failed download does (CFG-LOAD-2). With `DB_MIGRATE_ON_START=false` the entries are
  checked only once the migration has been run: until then every row keeps the SHA256
  it was recorded under and is a hit for it. While replicas on the previous version and
  this one overlap during a rolling upgrade, a previous-version replica reads a marked
  row as an entry for another SHA256, deletes the row and its directory, and records
  its fresh download under its caller's SHA256 without the check, which this version
  then serves as a hit; the guarantee holds once the rollout is finished. The
  downgrade is a no-op: the original values are not kept, and the previous loader
  reads a marked row the same way and downloads once more. \
  Enforced in: `services/execution/migrations/versions/0026_driver_cache_entries_load_once_more.py` (`upgrade`, `downgrade`, `UNCHECKED_MARKER`) \
  Pinned by: `services/execution/tests/test_driver_loader_load.py` (`test_an_entry_recorded_before_the_check_loads_once_more_and_is_replaced`); `services/execution/tests/test_driver_cache_unchecked_entries_live_pg.py` (`test_migration_0026_makes_every_entry_load_once_more_and_downgrade_keeps_the_rows`, `test_the_execution_schema_records_only_the_marker_or_a_sha256`)

**Out of scope.** Driver upload, replacement, and storage (`inventory.md`, INV-DRV-1 to
INV-DRV-18); the method contract of each connection type ([DRIVERS.md](../DRIVERS.md)).

### 8.14 The driver sandbox

**What it does.** Every driver method runs in its own short-lived process with resource
limits and a timeout, so a slow or broken driver cannot take execution down with it.

**Surfaces.** `execute_driver_method` in `services/execution/app/services/driver_sandbox.py`;
the child entry point `services/execution/app/services/_runner.py`;
`services/execution/app/services/_rlimits.py`.

**Rules.**

- **CFG-SBX-1.** Each call starts `python -I -B _runner.py <driver dir> <action> <context file>`
  plus, when there are keyword arguments, the path of a second temporary JSON file that
  holds them; no argument text is on the child's command line. Both files, and the
  transcript file the child appends to (`HERD_TRANSCRIPT_PATH`), are made with
  owner-only permissions and removed when the call ends, however it ends: each is
  recorded for removal as soon as it exists, before anything is written to it, so a
  context or argument value JSON cannot write (nested past the recursion limit, a type
  it has no form for, a value that contains itself), a later file that cannot be made,
  a raise before or while the child runs (an exception or any other `BaseException`,
  such as a cancellation), and every end of the child leave none of them. The removal
  runs when the call ends, by return, error, timeout or cancellation; a process stopped
  before the call ends does not run it. A file already gone is skipped, and one that
  cannot be removed (any `OSError` but `FileNotFoundError`) does not keep the others:
  every removal is tried, and the error for the first file whose removal was refused is
  raised after the last removal. \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`execute_driver_method`, `_remove_call_files`); `services/execution/app/services/_runner.py` (`main`) \
  Pinned by: `services/execution/tests/test_driver_sandbox.py` (`test_execute_login`, `test_execute_context_passed`, `test_execute_connect_ports_via_method_kwargs`, `test_child_spawn_starts_a_new_session_without_preexec_fn`); `services/execution/tests/test_sandbox_temp_files.py` (`test_a_value_json_cannot_write_leaves_no_file_of_the_call`, `test_a_raise_before_the_child_ends_leaves_no_file_of_the_call`, `test_every_ending_of_a_real_child_leaves_no_file_of_the_call`, `test_a_file_that_cannot_be_made_leaves_none_of_the_ones_before_it`, `test_a_cancelled_awaiting_coroutine_leaves_no_file_once_the_call_ends`, `test_a_file_that_cannot_be_removed_does_not_keep_the_others`, `test_of_two_refused_removals_the_first_is_raised_after_the_last_removal`, `test_a_call_file_replaced_by_a_directory_raises_and_leaves_only_that_directory`, `test_a_retry_of_stored_arguments_that_cannot_be_written_leaves_no_file`); `services/execution/tests/test_runner.py` (`test_runner_login_action`, `test_runner_connect_ports_with_args`, `test_runner_invalid_context_file`); `services/execution/tests/test_run_arguments_storage.py` (`test_driver_arguments_never_on_the_child_command_line`, `test_driver_call_without_arguments_passes_no_arguments_file`); `services/execution/tests/test_sandbox_isolation.py` (`test_child_command_is_isolated_and_env_carries_no_pythonpath`)
- **CFG-SBX-2.** The keyword arguments are `method_kwargs` plus `port_a` and `port_b`
  when given and not already present. \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`execute_driver_method`) \
  Pinned by: `services/execution/tests/test_driver_sandbox.py` (`test_execute_connect_ports_via_method_kwargs`, `test_execute_connect_ports`)
- **CFG-SBX-3.** The child's environment holds `PATH`, `HERD_TRANSCRIPT_PATH`, the
  rlimit policy, and every context key upper-cased as a string (booleans in lower case,
  null as empty, lists and objects as JSON) except the entries the password exclusion
  withholds, which reach the driver through the context file only: an entry whose key
  matches a password key (the key of a field that counts as `password`, or a recipe's
  secret entry) in any case, and an entry whose stored key the template does not define
  as a field, treated as CFG-EXEC-7 states, by its own key only; never an entry the
  context's builder wrote. Every key is upper-cased by
  `herd_common.field_masking.folded_key`; "in any case" is
  `herd_common.field_masking.any_case_match`, which matches two keys with one form under
  that fold or under `str.casefold`. The
  password exclusion never removes a value the context builder wrote: each builder
  returns its context as a `DriverContext` naming the keys it wrote on that call, every
  later write or removal of an entry of that context drops its key from the list (so the
  list names only entries the builder wrote and nothing changed since), the sandbox
  copies those entries after every other entry, so a variable one of them shares with a
  field holds the builder's value, and a copy the sandbox makes for a dry run keeps the
  list (issue #1785). It holds no `PYTHONPATH` and no `PYTHONDONTWRITEBYTECODE`: the
  child runs with `-I`, which ignores every `PYTHON*` variable (issue #1180). The
  sandbox's own variables are set after the context's keys, so a context key never
  replaces a variable the sandbox itself sets for the child; the driver still finds that
  key in its context file (issue #1785). \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`execute_driver_method`, `context_to_env_vars`, `withheld_context_keys`, `PasswordKeys`, `DriverContext`); `services/execution/app/services/execution_service.py` (`build_context`, `extract_password_keys`); `services/execution/app/services/nats_consumer.py` (`_build_recipe_context`); `services/common/herd_common/field_masking.py` (`folded_key`, `any_case_match`) \
  Pinned by: `services/execution/tests/test_driver_sandbox.py` (`test_context_to_env_vars_string`, `test_context_to_env_vars_bool`, `test_context_to_env_vars_none`, `test_context_to_env_vars_dict`, `test_context_to_env_vars_keys_uppercased`, `test_context_to_env_vars_exclude_strips_secrets`, `test_env_vars_visible_in_subprocess`, `test_password_keys_stripped_from_env_but_kept_in_context`, `test_child_spawn_starts_a_new_session_without_preexec_fn`); `services/execution/tests/test_sandbox_isolation.py` (`test_no_secret_key_leaks_into_env`, `test_child_command_is_isolated_and_env_carries_no_pythonpath`); `services/execution/tests/test_driver_context_metadata_keys.py` (`test_a_context_key_named_like_a_sandbox_variable_never_replaces_it`, `test_a_field_keyed_like_a_sandbox_variable_keeps_its_value_in_the_context`, `test_a_password_field_named_like_device_metadata_keeps_the_metadata_in_the_child`, `test_a_password_field_named_like_recipe_metadata_keeps_the_metadata_in_the_child`, `test_a_password_field_the_builder_does_not_write_stays_out_of_the_child`, `test_another_spelling_of_a_secret_entry_is_kept_out_of_the_environment`, `test_the_metadata_holds_the_variable_when_an_exact_field_is_followed_by_another_spelling`, `test_a_device_field_spelled_otherwise_than_its_password_template_field_stays_out_of_the_child`, `test_a_recipe_field_spelled_like_a_password_field_or_a_secret_stays_out_of_the_child`, `test_a_builder_without_its_optional_inputs_excludes_every_name_it_did_not_write`, `test_a_recipe_never_reports_a_secret_entry_as_written`, `test_a_dry_run_copy_keeps_what_the_builder_wrote`, `test_every_method_that_changes_a_dict_is_one_the_context_overrides`, `test_a_write_after_the_builder_returns_drops_the_key_from_written`, `test_a_call_that_writes_nothing_keeps_written`, `test_a_copy_is_plain_or_keeps_written_as_documented`, `test_the_device_builders_exclusion_only_adds_protection_to_main`, `test_the_recipe_builders_exclusion_only_adds_protection_to_main`, `test_the_device_builders_exclusion_only_adds_protection_to_main_for_odd_inputs`, `test_the_recipe_builders_exclusion_only_adds_protection_to_main_for_odd_inputs`); `services/execution/tests/test_password_exclusion_call_sites.py` (`test_the_own_names_are_each_builders_in_another_case`, `test_run_driver_action_keeps_password_fields_named_like_recipe_keys_out`, `test_the_l1_wiring_apply_keeps_password_fields_named_like_recipe_keys_out`, `test_the_vlan_definition_op_keeps_password_fields_named_like_recipe_keys_out`, `test_the_l2_membership_apply_keeps_password_fields_named_like_recipe_keys_out`, `test_the_l3_route_apply_keeps_password_fields_named_like_recipe_keys_out`, `test_a_recipe_provision_keeps_password_fields_named_like_device_keys_out`, `test_a_recipe_teardown_keeps_password_fields_named_like_device_keys_out`, `test_run_driver_action_carries_a_text_field_beside_its_key_upper_cased`, `test_run_driver_action_on_a_dynamic_instance_carries_its_recipe_attributes`); `services/execution/tests/test_untyped_field_entries.py` (`test_a_typed_field_beside_a_stored_key_the_template_does_not_define`, `test_a_text_field_beside_its_key_upper_cased_keeps_its_variable`, `test_on_a_dynamic_template_only_a_password_fields_other_spelling_is_withheld`, `test_a_recipe_attribute_either_fold_joins_to_a_password_key_is_withheld`, `test_a_password_fields_key_matches_a_typed_field_either_fold_joins_to_it`)
- **CFG-SBX-4.** The child applies `RLIMIT_AS`, `RLIMIT_CPU`, `RLIMIT_NOFILE`, and
  `RLIMIT_NPROC` from the `DRIVER_RLIMIT_*` settings as both soft and hard limits before
  it imports the driver; 0 leaves a limit off, and a limit that cannot be set is
  skipped. `RLIMIT_NPROC` is 0, off, by default (issue #1747): the kernel counts it per
  real user id across the whole host (every process and thread of the service's uid, in
  every container that shares the host's user namespace and in any host login with the
  same numeric uid), never per child or per container, so a set value fails every
  driver that starts a thread or a process once load anywhere on the host reaches it.
  The bound on processes and threads is the execution container's cgroup process limit
  instead, compose `pids_limit: ${EXECUTION_PIDS_LIMIT:-1024}` in `docker-compose.yml`,
  which every compose combination the Makefile runs renders on `execution`: the kernel
  counts every process and thread in that one container, the service's own and every
  driver child's, so a driver that starts them without bound is refused at the limit
  and load elsewhere on the host never counts. 0 or -1 removes the limit (compose
  drops the key for 0 and passes -1, Docker's "no limit"). The kernel counts a
  process until it is reaped, a defunct one included, so the execution container also
  runs with `init: true`: Docker's init is PID 1 and reaps every process handed to it,
  the processes a driver started that outlive its child among them (CFG-SBX-5). The
  default's sizing, with the worker pool's size `P = min(32, CPUs + 4)` (CFG-SBX-12;
  32 from 28 CPUs up, 6 on a 2-core host): the service's own (the init, the main
  thread, the pool's `P` threads, anyio's pool of at most 40, and 6 allowed for a
  reloader in development: `P` + 48), the health check and a pip install (8), and `P` driver
  calls at once (every sandbox call holds a pool thread), each its exit watcher
  thread, its child, and 14 threads or processes of its own (16 each). With `P` = 32:
  80 + 8 + 512 = 600, with 424 to spare; on a 2-core host (`P` = 6): 54 + 8 + 96 =
  158, with 866 to spare. Limits: the container's limit binds the service as well, so
  while a runaway driver holds the container at it the service cannot start a thread or
  a process: another sandbox call is refused with `SERVICE_LIMIT_REFUSED_ERROR`
  (CFG-SBX-10), an authenticated request that needs a new thread of anyio's pool fails
  with a 500 before any run is recorded (CFG-SBX-12), and the container's health check
  cannot start its probe, which Docker counts as a failed probe. The slots come back
  when the runaway's call ends and its group is killed and reaped (CFG-SBX-5): when
  the driver's child exits, at the latest
  at the call's timeout, which is `STATUS_CHECK_TIMEOUT_SECONDS` (10) for `status` and
  the config schema read, `VALIDATE_DRY_RUN_TIMEOUT_SECONDS` (10) for the package
  validator's dry run, `EXECUTION_TIMEOUT_SECONDS` (30) for every other action, the
  wiring path's included, and `RECIPE_TIMEOUT_SECONDS` (300) for a recipe step; the
  dependency install has 60 seconds of its own. So one runaway holds the container
  at its limit for up to 300 seconds by default. The health check (every 15 seconds,
  5 retries) marks the container unhealthy after about 75 seconds of that; Traefik's
  Docker provider routes nothing to an unhealthy container, so the gateway answers no
  `/api/execution` request until a probe passes again, while `/health`, which has no
  dependency and needs no thread, keeps answering inside the container; nothing
  restarts an unhealthy container. A process the driver moved to a session of its own
  is not in the killed group and holds its share until the container restarts
  (`docker compose restart execution`, the operator's remedy). The daemon applies the limit only where the
  cgroup `pids` controller is available to it (cgroup v1 or v2, rootless only on
  cgroup v2 with systemd); elsewhere it drops the limit with a warning and
  `DRIVER_RLIMIT_NPROC`, under a uid of the service's own, is the only bound; the
  service says which bound is in force at startup (CFG-SBX-11).
  No package file runs before the limits (issue #1180): the child starts in
  isolated mode (`-I -B`), so the package directory is not on `sys.path` at interpreter
  start and a package `sitecustomize.py` is never imported, and `_runner.py` puts the
  package directory and then `_deps` (when it exists) on `sys.path` only after
  `apply_rlimits`, right after its own directory and ahead of the standard library (the
  order `PYTHONPATH` used to give). A package module named like a standard library
  module the runner imported first (`json`) is never imported, by the runner or the
  driver, because `sys.modules` keeps serving the standard library one; a package
  module that shadows one the runner has not imported still does, under the limits.
  A package `driver_transcript.py` or `_rlimits.py` never replaces the runner's own.
  The order is load-bearing: `_rlimits` imports `resource` lazily, inside
  `apply_rlimits`, so a package `resource.py` on the path before the caps would make
  that import fail and leave every limit off; it never runs. \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`_rlimit_pairs`, `execute_driver_method`); `services/execution/app/services/_rlimits.py` (`apply_rlimits`); `services/execution/app/services/_runner.py` (`main`, `_put_package_on_path`); `services/execution/app/config.py` (`driver_rlimit_nproc`); `docker-compose.yml` (`execution`, `pids_limit`, `init`) \
  Pinned by: `services/execution/tests/test_driver_sandbox_edges.py` (`test_rlimit_pairs_reads_settings_live`, `test_apply_rlimits_applies_each_positive_limit`, `test_apply_rlimits_skips_unknown_limit_name`, `test_apply_rlimits_swallows_setrlimit_error`, `test_execute_passes_rlimit_policy_to_child_env`); `services/execution/tests/test_driver_process_limit.py` (`test_a_driver_that_starts_threads_and_processes_succeeds_under_the_shipped_settings`, `test_with_an_init_no_process_of_the_run_is_left_defunct`, `test_limit_without_an_init_the_killed_processes_stay_defunct`); `tests/unit/test_compose_pids_limit.py` (`test_execution_carries_the_process_limit_knob`, `test_the_services_that_hand_processes_to_pid_1_run_an_init`, `test_no_other_compose_file_sets_a_process_limit`, `test_every_combination_renders_the_default_limit_on_execution_alone`, `test_the_knob_moves_the_rendered_limit`, `test_zero_or_minus_one_removes_the_limit`, `test_the_docs_and_env_example_state_the_compose_default`); `tests/integration/test_driver_process_limit.py` (`test_a_driver_that_forks_without_bound_stops_at_the_container_limit`); `services/execution/tests/test_sandbox_isolation.py` (`test_memory_limit_kills_driver`, `test_cpu_limit_kills_driver`, `test_the_shipped_limits_reach_the_child`, `test_a_set_process_limit_reaches_the_child`, `test_package_sitecustomize_never_runs_in_the_child`, `test_package_json_module_never_replaces_the_standard_library`, `test_package_module_the_driver_imports_runs_under_the_caps`, `test_child_is_isolated_and_resolves_runner_then_package_then_deps`, `test_checked_in_mock_l1_driver_still_runs_in_the_isolated_child`, `test_package_resource_module_cannot_switch_the_caps_off`); `services/execution/tests/test_runner.py` (`test_put_package_on_path_inserts_package_right_after_the_runner_dir`, `test_put_package_on_path_adds_deps_after_the_package`)
- **CFG-SBX-5.** Unless the caller passes a timeout, `status` gets
  `STATUS_CHECK_TIMEOUT_SECONDS` (10) and every other action `EXECUTION_TIMEOUT_SECONDS`
  (30); a child that has not exited, or whose stdout or stderr is still open, then is
  killed with its process group and the call fails with `Execution timed out after <N>s`.
  The child starts in a session of its own, so it leads its own process group, and
  however the call ends (the child exits with any status or is killed by a signal, the
  timeout passes, or an exception is raised in the service between the start and the
  reap) the service sends SIGKILL to that group, never to its own, while the child is
  not yet reaped, and then reaps the child (issue #1407). So a process the driver started
  that stayed in the group does not outlive the call, and one that holds the child's
  stdout or stderr open no longer holds a finished call until the timeout. Killing only
  before the reap keeps the group id from naming a reused pid; this assumes nothing else
  in the service reaps the child (no code in execution or `herd_common` waits for any
  child but its own or installs a SIGCHLD handler). A cancelled caller does not stop the
  call: it runs on a worker thread to one of those ends. stdout is decoded as
  `subprocess.run(text=True)` decoded it, so an answer that is not valid in the
  service's locale encoding raises `UnicodeDecodeError` out of `execute_driver_method`,
  after the group kill and the reap, as it did before. stderr is decoded the same way
  except that a byte that is not valid text becomes U+FFFD, so stray output there never
  fails the call (issue #1701). No descriptor and no thread is left after
  the call. Not covered: a process that leaves the group (it calls setsid or setpgid, as
  a helper that daemonizes itself does) is not killed, and if it holds the child's stdout
  or stderr open, the call waits for it until the timeout; and a second exception raised
  while the service joins the exit watcher or waits for the killed child leaves that
  child unreaped and its two output pipes and the exit pipe's read end open. Killed is
  not reaped: a process of the group still running when the child exits is handed by
  the kernel to the container's PID 1 and killed there, and only PID 1 can reap it;
  until then it is defunct and counts against the container's process limit
  (CFG-SBX-4). Compose runs execution with `init: true`, whose init reaps it at once;
  without one, PID 1 is the service, which reaps no process it did not start, and
  every such process would stay defunct for the container's life. \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`execute_driver_method`, `_run_child`, `_collect`, `_watch_exit`, `_kill_group`); `docker-compose.yml` (`init`) \
  Pinned by: `services/execution/tests/test_driver_sandbox.py` (`test_execute_timeout`, `test_execute_default_timeout_status`, `test_execute_default_timeout_login`, `test_no_process_the_run_started_outlives_it`, `test_child_leads_its_own_session_and_group`, `test_the_child_is_killed_even_if_the_group_kill_does_nothing`, `test_the_exit_watcher_is_joined_before_the_call_returns`, `test_an_exception_in_the_parent_after_the_spawn_still_kills_the_group`, `test_a_cancelled_caller_does_not_leave_the_group_running`, `test_limit_a_grandchild_in_a_session_of_its_own_survives`, `test_an_honest_driver_gets_the_same_result_as_before`, `test_output_that_is_not_valid_text_raises_as_subprocess_run_did`, `test_stray_bytes_that_are_not_valid_text_never_fail_the_call`, `test_the_deadline_is_the_timeout_from_the_spawn`, `test_no_descriptor_or_thread_is_left_after_any_ending`, `test_child_spawn_starts_a_new_session_without_preexec_fn`, `test_kill_group_refuses_this_process_group_and_ids_below_two`); `services/execution/tests/test_driver_process_limit.py` (`test_with_an_init_no_process_of_the_run_is_left_defunct`, `test_limit_without_an_init_the_killed_processes_stay_defunct`)
- **CFG-SBX-6.** Before any driver code or package path loads, the child keeps its real
  stdout on a descriptor of its own, points descriptor 1 at stderr, and rebinds
  `sys.stdout` to the `sys.stderr` object (issue #1701). Whatever the driver, a library,
  a thread, or a process it starts writes to stdout therefore lands on stderr (text
  written through `sys.stdout` and `sys.stderr` in the order written), and the answer
  channel carries only the runner's answer or its failure answer: a returned value is
  one JSON document, and a failure answer is the marker followed by one JSON object,
  never itself a JSON document. The saved descriptor is not inheritable, so
  a program the driver starts never receives it; a process the driver forks without
  starting a program keeps a copy, as it keeps every descriptor. The child instantiates
  `Driver(context)` (the `__config_schema__` sentinel reads the classmethod instead),
  calls the action with the keyword arguments, encodes the result as one JSON document
  and a newline, and only then writes it, whole, to the answer channel, so a value JSON
  cannot encode is a failure and never half an answer. Every ending then leaves the same
  way, never through interpreter shutdown, which joins the driver's non-daemon threads
  (until the timeout) and can abort on a daemon thread that holds a stream's lock
  (signal 6). The child winds down in three steps, each run whatever the one before it
  did. First the exit callbacks, once: the threading exit hooks, newest first, which
  shut down the `concurrent.futures` executors the driver left open (their queued tasks
  still run, and their workers, threads or processes, are joined), then the `atexit`
  handlers, and through them pending `weakref.finalize` callbacks (such as the removal
  of a module-level `tempfile.TemporaryDirectory`), `logging.shutdown`, and
  multiprocessing's join of its children; one that raises is skipped. Then one garbage
  collection, after the runner has let go of everything it held of the driver (the
  exception, its traceback, and the frames and module they keep alive), so the driver
  module's own objects are finalized (a module-level `tempfile.NamedTemporaryFile` is
  removed, a `__del__` runs). Then Python's streams are flushed, one the driver closed
  or broke skipped, so text the first two steps write, with or without a newline, is on
  stderr. The process then ends with `os._exit`. The wind-down is not interpreter
  shutdown: a plain thread is never joined, so one still running is cut off where it is
  and what it would still do (a `record_command` row, a file write, a device command,
  text) never happens; and the modules in `sys.modules` are never torn down, so an
  object held by a module the driver imports (a helper module of its package, a
  library), or by a thread still running, is not freed, and a cleanup that runs only
  when it is freed (its `__del__`) never runs. When the method returned,
  the answer is written before the wind-down, so nothing it runs can lose it, and the
  status is 0; when the answer cannot be written, the wind-down still runs. When it
  raised any `BaseException` but `SystemExit` (`KeyboardInterrupt`,
  `asyncio.CancelledError`, and `GeneratorExit` as well as every `Exception`), the
  failure answer is built, the wind-down runs, then the failure answer is written whole
  to the answer channel, and the status is 1. The failure answer is the marker
  `#driver-raised `, one JSON object `{exception_class, message}`, and a newline: the
  class is the exception's `__name__` as written (the parent decides whether a run
  records it, CFG-SBX-7), every character outside ASCII in the JSON is
  escaped (so a message UTF-8 cannot encode still leaves the answer), and an exception
  whose text cannot be read gets an empty message. No JSON text starts with `#`, so no
  value a driver method returns is ever encoded as a failure answer, and a failure
  answer is never one JSON document. It is written after the wind-down, so an exit
  callback that ends the process itself leaves no failure answer beside a status it
  chose. When it raised
  `SystemExit`, there is no answer and the status is 0 for no code, an integer code's
  low 8 bits, or 1 for any other code, which is written to stderr. When the answer or
  the failure answer cannot be written (the driver closed the answer descriptor), the
  child still ends at once, with status 1 and no answer. Text still in the C
  library's stdio buffer is lost on every path. Covered: stderr carries nothing the
  parent reads for the outcome, so text a thread writes before the exit, or a process
  the driver started writes after it and before the group kill (CFG-SBX-5), never
  changes what is recorded; and a thread that ends the process between the failure
  answer and the runner's exit (`os._exit(0)`) cannot turn the raise into a success
  (CFG-SBX-7). Limits: the exit callbacks, the executor tasks, and the finalizers the
  wind-down runs are driver code, so one that never returns holds the child until the
  timeout, and one that ends the process itself (`os._exit(3)`) sets the status, which
  the parent judges before the answer (CFG-SBX-7). The answer descriptor is not
  private from the driver's own process: a thread can write to it by number, a process
  the driver forks without starting a program keeps a copy, and a driver that writes
  to it, closes it, or puts another file in its place states its own answer, a failure
  answer included, or leaves none. \
  Enforced in: `services/execution/app/services/_runner.py` (`main`, `_claim_answer_channel`, `_encode_answer`, `_write_answer`, `FAILURE_ANSWER_MARKER`, `_failure_answer`, `_flush_streams`, `_run_exit_callbacks`, `_wind_down`, `_exit_status`, `_entry`) \
  Pinned by: `services/execution/tests/test_runner.py` (`test_runner_main_login`, `test_runner_driver_init_exception`, `test_runner_main_guard_prints_error_and_exits_one`, `test_the_runner_and_the_parent_hold_the_same_failure_answer_marker`, `test_a_message_utf8_cannot_encode_still_leaves_the_failure_answer`, `test_the_failure_answer_names_a_nested_exception_class_by_its_own_name`, `test_stray_output_never_reaches_the_answer`, `test_stray_output_then_a_raise_still_answers_the_class_name`, `test_an_exit_callback_runs_once_when_the_method_raises`, `test_an_exit_callback_runs_once_when_the_method_returns`, `test_an_exit_callback_cannot_lose_the_answer`, `test_wind_down_runs_its_steps_in_order_whatever_each_raises`, `test_run_exit_callbacks_runs_the_threading_hooks_newest_first_then_the_atexit_handlers`, `test_the_runner_binds_the_two_lists_of_exit_callbacks_interpreter_shutdown_runs`, `test_text_the_wind_down_leaves_without_a_newline_still_arrives_when_the_method_returns`, `test_text_the_wind_down_leaves_without_a_newline_still_arrives_when_the_method_raises`, `test_a_broken_stream_never_costs_the_answer`, `test_a_broken_stream_never_costs_the_failure_answer`, `test_a_driver_that_rebinds_sys_stderr_cannot_divert_the_failure_answer`, `test_an_exception_whose_text_raises_is_reported_with_an_empty_message`, `test_an_answer_json_cannot_encode_is_a_failure_and_never_half_an_answer`, `test_stray_stdout_and_stderr_text_keep_the_order_written`, `test_the_answer_descriptor_is_held_once_and_never_inherited`, `test_a_driver_that_prints_at_import_still_publishes_its_config_schema`, `test_write_answer_writes_every_byte_in_order_when_writes_are_short`); `services/execution/tests/test_driver_sandbox.py` (`test_stray_output_never_replaces_the_sandbox_answer`, `test_stray_output_then_a_raise_still_reports_the_class_name`, `test_what_is_written_after_the_child_ends_never_changes_what_is_recorded`, `test_a_thread_the_driver_leaves_never_decides_how_the_child_ends`, `test_a_module_level_temporary_directory_is_removed_on_every_ending`, `test_a_module_level_object_only_a_collection_frees_is_finalized_on_every_ending`, `test_limit_an_object_held_by_a_module_the_driver_imports_is_not_finalized`, `test_a_process_pool_left_open_never_turns_the_call_into_a_timeout`, `test_a_thread_pool_left_open_runs_its_queued_tasks_before_the_child_ends`, `test_limit_an_executor_task_that_never_finishes_holds_the_child_to_the_timeout`, `test_an_interpreter_without_a_name_the_runner_binds_fails_every_call_at_start`, `test_what_a_base_exception_out_of_the_method_records`, `test_closing_descriptor_2_then_raising_still_reports_the_class_name_at_once`, `test_an_answer_descriptor_the_driver_closed_ends_at_once_with_status_1`, `test_an_exit_callback_that_raises_does_not_change_what_is_recorded`, `test_limit_an_exit_callback_that_ends_the_process_sets_the_status`, `test_an_exit_callback_that_ends_with_status_0_after_a_raise_is_never_a_success`, `test_a_thread_that_ends_the_process_after_a_raise_never_makes_it_a_success`, `test_limit_an_exit_callback_that_never_returns_holds_the_child_to_the_timeout`); `services/execution/tests/test_driver_answer_channel.py` (`test_a_thread_the_driver_leaves_never_decides_the_runs_status`, `test_limit_an_exit_callback_that_ends_the_process_decides_the_runs_status`)
- **CFG-SBX-7.** An exit 0 or 1 whose stdout is the runner's failure answer (CFG-SBX-6:
  the marker, then one JSON object `{exception_class, message}`, with only JSON
  whitespace, space, tab, carriage return, and newline, around it; any other whitespace
  character there means it is not a failure answer) fails with
  `driver raised <ClassName>`, the message told in the log by its length (CFG-SBX-13):
  a raise is never recorded as a success, and nothing of the failure answer reaches the
  output. The recorded class name is an ASCII Python identifier (letters, digits, and
  underscores, not starting with a digit) of at most 128 characters
  (`is_recordable_class_name`); a failure answer that names any other text, a
  non-ASCII identifier included, fails with
  `driver raised an exception whose class name is not recorded`
  (`UNRECORDED_CLASS_NAME_ERROR`), and the result carries neither the name nor the
  message, so neither is stored, returned, or logged. The parent decides this itself;
  the runner writes the name as the exception class gives it. Stderr is never read for
  a failure answer, so nothing the driver or a process it started
  wrote there can make or unmake it. Any other exit 0 succeeds with stdout parsed as
  one JSON document, of any type,
  as the output, and the child's stderr kept apart on the `stderr` key, which no run
  stores or returns. The output is the value the driver method returned, whatever the
  driver or anything it starts wrote (CFG-SBX-6), so every reader (`driver_result_failed`,
  the health poll, the recipe rules, the config-schema extraction) judges the driver's
  own answer. An exit 0 whose stdout is empty or only JSON whitespace (a driver that called
  `sys.exit(0)` or `os._exit(0)` before the runner answered) fails with
  `driver process exited 0 without an answer`, and one whose stdout is not one JSON
  document (something other than the runner wrote to the answer channel, or a failure
  answer with other text around it; JSON whitespace after the document is allowed), or is
  one the service cannot read (an integer past Python's 4,300-digit limit, which a driver
  can lift for itself, or nesting past the recursion limit), fails with
  `driver process exited 0 with an answer that is not JSON`; neither stores an output,
  one log line names the class of the failure and the length of an answer that cannot be
  read (`Driver child exited 0 with an answer that is not JSON (ValueError, 5049
  characters), from status`, CFG-SBX-13),
  and the child's stderr rides on the `stderr` key (issue #1701; before it, such an exit
  succeeded with `{"raw_output": <stdout>}`, and a driver that printed lost its answer;
  before the review of issue #1836 an answer the service could not read raised out of
  the sandbox: a run stored `execution failed: ValueError`, and the validation route
  answered 500). A failure answer whose object the service cannot read is no failure
  answer, and the exit status decides. One whole JSON document is the answer whoever wrote it: a driver that writes one to the
  answer channel itself has stated its own answer. A negative exit fails with
  `driver killed by signal <N> (likely a resource limit)`, whatever its stdout holds; any other exit fails with
  `driver process exited with status <N>`. On a run, such an exit and an answer that is
  missing or cannot be read write one log line with the run id, the fixed error, and the
  length of the child's stderr, or of its stdout when it exited above 0 and wrote no stderr
  (`Driver process failed on run <id> (<error>); it wrote 12 characters`, or `no text`); the
  package validator's report is the one reader that shows the text, after the error, by the
  same decision as CFG-VAL-8. \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`execute_driver_method`, `_parse_driver_exception`, `_parse_failure_answer`, `is_recordable_class_name`, `FAILURE_ANSWER_MARKER`, `ANSWER_MISSING_ERROR`, `ANSWER_UNPARSABLE_ERROR`, `UNRECORDED_CLASS_NAME_ERROR`, `RECORDED_CLASS_NAME_MAX_CHARS`); `services/execution/app/services/execution_service.py` (`_drive_run`) \
  Pinned by: `services/execution/tests/test_driver_sandbox.py` (`test_execute_non_json_stdout`, `test_execute_failing_driver`, `test_a_method_that_exits_zero_before_the_runner_answers_is_a_failed_run`, `test_an_answer_that_is_not_one_json_document_is_a_failed_run`, `test_a_whole_document_a_driver_writes_to_the_channel_itself_is_its_answer`, `test_one_document_and_trailing_whitespace_is_still_one_document`, `test_a_thread_that_ends_the_process_after_a_raise_never_makes_it_a_success`, `test_sys_exit_with_failure_answer_text_is_an_unstructured_exit`); `services/execution/tests/test_driver_sandbox_edges.py` (`test_exit_zero_with_an_answer_that_is_not_json_is_a_failed_run`, `test_the_line_of_an_answer_not_read_names_the_call_the_class_and_the_length`, `test_exit_zero_with_no_answer_is_a_failed_run`, `test_exit_zero_with_one_json_document_of_any_type_is_its_answer`, `test_success_with_stderr_carries_it_separately_and_leaves_error_none`, `test_negative_returncode_reports_signal`, `test_a_raise_is_read_from_the_failure_answer_whatever_stderr_holds`, `test_what_each_exit_status_and_answer_records`, `test_a_failure_answer_on_stderr_alone_is_an_unstructured_exit`, `test_parser_reads_only_one_whole_failure_answer`, `test_parser_skips_only_json_whitespace_around_a_failure_answer`, `test_exit_zero_with_only_other_whitespace_is_an_answer_that_is_not_json`, `test_the_class_name_a_real_raise_records`, `test_a_nested_class_is_recorded_by_its_own_name`, `test_the_class_name_a_failure_answer_records_at_either_status`, `test_unstructured_failure_never_stores_raw_stderr_as_error`); `services/execution/tests/test_execution_service_edges.py` (`test_a_childs_output_is_told_by_length_only_without_a_failure_answer`); `services/execution/tests/test_driver_answer_channel.py` (`test_a_printing_driver_that_answers_failure_runs_failed`, `test_a_printing_status_that_answers_unreachable_degrades_the_device`, `test_a_printing_create_instance_is_judged_by_its_answer`, `test_a_printing_driver_still_publishes_its_config_schema`, `test_a_config_schema_that_exits_before_answering_publishes_no_schema`, `test_an_exit_zero_without_an_answer_is_stored_failed_with_the_fixed_error`, `test_an_answer_that_is_not_json_is_stored_failed_with_the_fixed_error`, `test_a_class_name_not_recorded_is_stored_and_logged_nowhere`, `test_the_longest_class_name_recorded_is_stored_and_logged`, `test_an_answer_this_process_cannot_read_is_the_fixed_not_json_failure`, `test_a_failure_answer_this_process_cannot_read_is_no_failure_answer`, `test_a_run_whose_answer_cannot_be_read_is_stored_failed_with_the_fixed_error`); `services/execution/tests/test_api_endpoints.py` (`test_execute_a_printing_driver_that_answers_failure_is_failed`, `test_device_check_returns_the_real_answer_of_a_printing_status`); `tests/integration/test_driver_answer_channel.py` (`test_a_driver_that_writes_to_stdout_keeps_its_answer`)
- **CFG-SBX-8.** A package's `requirements.txt` is installed into `_deps` (60 seconds,
  no resource limits, errors only logged) only when `ALLOW_DRIVER_PIP_INSTALL` is true
  and `_deps` does not exist yet, by `python -I -B -m pip install -r <requirements.txt>
  --target <_deps> -q` with `PATH` as its whole environment, so pip, too, imports
  nothing from the package directory or the current directory (issue #1180) and sees
  none of the device context. The install child is started and ended as the driver
  child is (CFG-SBX-5): in a session of its own, its process group killed before it is
  reaped however it ends, its timeout reached when it has not exited or its output is
  still open (issue #1407). An install that raises, times out, or exits non-zero is
  logged and the driver child still runs. Each sandbox call installs before its child
  unless its caller passes `install_dependencies=False`; the wiring path does that on
  every attempt and installs once per action itself (WIRE-DRIVER-8, issue #1495). \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`prepare_driver_dependencies`, `execute_driver_method`, `_run_child`) \
  Pinned by: `services/execution/tests/test_driver_sandbox.py` (`test_requirements_txt_skipped_when_pip_install_disabled`, `test_requirements_txt_installed_when_pip_install_enabled`, `test_prepare_driver_dependencies_answers_every_case`, `test_install_dependencies_false_never_runs_pip`, `test_the_default_still_installs_before_each_call`, `test_execute_with_existing_deps_dir`, `test_run_child_bytes_mode_returns_when_a_helper_holds_the_pipes`, `test_run_child_timeout_kills_the_group_and_raises`); `services/execution/tests/test_driver_sandbox_edges.py` (`test_pip_install_exception_swallowed`)
- **CFG-SBX-9.** The child runs as execution's own user with no namespace, filesystem,
  or network separation; driver packages are trusted code. By decision; see
  [DRIVERS.md](../DRIVERS.md), "Execution sandbox". \
  Enforced in: `services/execution/app/services/driver_sandbox.py` (`execute_driver_method`) \
  Pinned by: none
- **CFG-SBX-10.** A driver call that raised because a limit refused it a thread or a
  process fails with the fixed `driver could not start a thread or process: a limit
  refused it (EXECUTION_PIDS_LIMIT, DRIVER_RLIMIT_NPROC, DRIVER_RLIMIT_AS_BYTES)`
  (`LIMIT_REFUSED_ERROR`) in place of `driver raised <ClassName>` (issue #1747); the
  class and the message still reach the caller, as for any raise
  (CFG-SBX-7), and a class name that is not recorded still records
  `UNRECORDED_CLASS_NAME_ERROR`. The runner decides it while it handles the raise,
  before the wind-down, so the driver's threads and the processes it started still
  run: the raise, or an exception it was raised from or while handling
  (`__cause__`, `__context__`, at most 32 read), is exactly `RuntimeError` (a thread
  start that failed; it carries no errno) or an `OSError` whose errno is EAGAIN (a
  fork or spawn that failed), and the runner then cannot start one thread itself. The
  message is never read. It marks the failure answer `"limit_refused": true`, and the
  parent counts the mark only when it is that JSON `true`. The probe is refused by the
  container's process limit, a set `RLIMIT_NPROC`, and an address space too full for a
  thread's stack (`RLIMIT_AS`), so the text names all three settings. Not recognized:
  a driver that catches the refusal and returns, exits, or raises without chaining it
  (it is recorded by what it did); a refusal whose cause passed before the probe (a
  host-wide `RLIMIT_NPROC` count that dropped in between, or, under the container's
  process limit, short-lived tasks elsewhere in the container that ended in between);
  and an exception group, whose members are not read. A driver that writes its own
  failure answer with the mark records the fixed text, as it states its own answer.
  A start refused in the service itself is recorded with a second fixed text,
  `driver not started: the execution service could not start a thread or process
  (EXECUTION_PIDS_LIMIT)` (`SERVICE_LIMIT_REFUSED_ERROR`): `_run_child` starts the
  thread that watches the child before the child, and raises `ChildStartRefused` (an
  `OSError` with errno EAGAIN, from the original) for exactly two causes, told by class
  and errno, that watcher's start raising `RuntimeError` or `subprocess.Popen` raising
  an `OSError` whose errno is EAGAIN; `execute_driver_method` returns the text for it,
  so every caller records it, and logs the cause's class only. Nothing was started
  then, so no driver code ran. The watcher's cause is told by class alone, and CPython
  also raises `RuntimeError` for a thread start during interpreter shutdown, so a
  sandbox call whose watcher start fell in that window would be recorded with this
  text though no limit refused it. The two texts differ because the second names a
  call that found the container at its limit, which another call can have filled. Any
  other spawn failure still raises out of `execute_driver_method` (CFG-SBX-7's callers
  record its class name). \
  Enforced in: `services/execution/app/services/_runner.py` (`_limit_refusal_candidate`, `_thread_start_refused`, `_refused_by_a_limit`, `_failure_answer`, `_entry`); `services/execution/app/services/driver_sandbox.py` (`LIMIT_REFUSED_ERROR`, `SERVICE_LIMIT_REFUSED_ERROR`, `ChildStartRefused`, `_run_child`, `_parse_failure_answer`, `execute_driver_method`) \
  Pinned by: `services/execution/tests/test_driver_process_limit.py` (`test_a_candidate_is_told_by_class_and_errno_never_by_the_message`, `test_a_candidate_is_found_through_the_chain`, `test_a_chain_that_loops_ends_and_one_past_the_bound_is_not_read`, `test_the_probe_answers_false_when_a_thread_starts`, `test_the_probe_answers_true_only_when_the_start_raises_runtime_error`, `test_the_probe_runs_only_for_a_candidate`, `test_the_failure_answer_is_marked_only_for_a_refusal`, `test_a_marked_failure_answer_records_the_fixed_text`, `test_only_a_true_mark_counts`, `test_a_class_name_not_recorded_wins_over_the_mark`, `test_the_fixed_text_names_every_setting_that_sets_such_a_limit`, `test_a_start_the_process_limit_refuses_records_the_fixed_text`, `test_a_refusal_the_driver_wraps_still_records_the_fixed_text`, `test_another_raise_under_the_limit_keeps_its_class_name`, `test_a_raise_of_the_same_kind_with_room_to_start_is_not_a_refusal`, `test_limit_a_driver_that_swallows_the_refusal_is_recorded_by_its_own_answer`, `test_the_run_stores_the_fixed_text_and_no_driver_text`, `test_a_start_the_service_is_refused_records_the_service_text_and_runs_nothing`, `test_the_same_refusal_with_the_starts_allowed_runs_the_driver`, `test_another_spawn_failure_still_raises_and_leaves_nothing`, `test_run_child_raises_child_start_refused_from_the_cause`, `test_a_run_the_service_could_not_start_stores_the_service_text`, `test_the_service_text_names_the_container_limit_and_differs_from_the_driver_text`); `tests/integration/test_driver_process_limit.py` (`test_a_driver_that_forks_without_bound_stops_at_the_container_limit`)
- **CFG-SBX-13.** No log record of the service, at any level, holds the text of a
  driver's answer, of its process's stdout or stderr, of an exception it raised, or of its
  package's files: a record that tells of such a text holds the class and the length
  (`driver_text.length_told`, `failure_told`, `returned_failure_told`), with the errno of an
  `OSError` by name and the line number of a `SyntaxError`, beside the ids of the run, the
  device, and the method it is about where there is a run. The one exception is the class name a run records
  (CFG-SBX-7). What the service writes itself (a fixed error, an exit status, `driver load
  failed: <ClassName>`) is logged as it is. So is the text and the traceback of an exception
  the service raised, and none of those holds a driver's text, because it is raised without
  it: an answer that does not decode raises a `UnicodeDecodeError` that names the place, the
  reason, and the number of bytes and holds none of them (`_decode`; a run still stores
  `execution failed: UnicodeDecodeError`); a `DriverPackageError` for an archive that cannot
  be extracted names the reader's class (`cause_class`) and chains nothing; a device create
  that cannot be encoded does the same, and a refused `field_data` is told by its kind
  (DYN-CREATE-31). A sandbox line (an answer that cannot be read) names the driver method
  and the ids the context's builder wrote, and no run, which the sandbox does not know: the
  run's own line follows it. Where the text is: a returned failure's `error` is on the run
  and, for wiring, on the row; a command and its response are in the run's transcript; a
  package validation report, which only recipe drafting asks for (AI-RECIPE-8), shows a raised
  message and a child's output (CFG-VAL-8). Inventory's upload, which reads `driver_metadata.json`, logs a failure the
  same way. A warning of Python's parser about a package file, which Python writes to the
  service's stderr and not to its log, is dropped. \
  Enforced in: `services/execution/app/services/driver_text.py` (`length_told`, `failure_told`, `returned_failure_told`); `services/execution/app/services/driver_sandbox.py` (`_decode`, `_read_answer`, `_call_ids`); `services/execution/app/services/execution_service.py` (`_log_failed_call`); `services/execution/app/services/driver_loader.py` (`DriverPackageError`, `load_failure_class`, `extraction_failure_told`, `validate_driver`, `load_driver`); `services/execution/app/services/package_validator.py` (`_parse_python_files`, `_policy_errors`, `validate_package`); `services/execution/app/services/nats_consumer.py` (`_log_definition_failed`, `_run_vlan_definition_op`, `_create_dynamic_device`, `_destroy_orphaned_instance`); `services/execution/app/services/recipe_result.py` (`FieldDataProblem`); `services/execution/app/services/driver_structure.py` (`_parse_source`); `services/inventory/app/services/driver_service.py` (`_parse_driver_metadata`) \
  Pinned by: `tests/unit/test_driver_text_in_logs.py` (`test_every_log_call_of_execution_is_handed_a_class_a_length_or_a_reviewed_value`, `test_a_log_call_handed_driver_text_is_found`, `test_an_honest_log_call_is_left_alone`); `services/execution/tests/test_no_driver_text_in_logs.py` (`test_a_run_is_told_by_class_and_length_and_stored_as_before`, `test_a_recipe_step_is_told_without_its_text`, `test_a_wiring_call_is_told_without_its_text`, `test_a_config_schema_read_is_told_without_its_text`, `test_an_event_whose_recipe_cannot_load_is_told_without_the_packages_text`, `test_a_package_under_validation_is_told_without_its_text`, `test_a_driver_under_validation_is_told_without_its_text`, `test_a_warning_of_the_parser_is_written_nowhere`, `test_a_field_data_that_cannot_be_sent_is_told_by_its_kind`, `test_a_device_create_that_cannot_be_encoded_is_told_by_class`, `test_a_compensating_destroy_is_told_by_its_request`, `test_a_length_is_told_in_characters`, `test_a_failure_is_told_by_class_length_and_the_numbers_it_carries`, `test_a_returned_failure_is_told_by_length_and_the_services_own_text_is_kept`); `services/execution/tests/test_no_driver_text_in_logs_live_pg.py` (`test_a_run_of_each_kind_leaves_no_text_in_the_log_and_reads_as_before`, `test_a_validation_report_keeps_its_text_and_the_log_holds_none`); `services/execution/tests/test_nats_consumer_vlan_definitions.py` (`test_a_failed_create_vlan_is_told_by_its_run_and_the_length_of_its_error`, `test_a_failed_delete_vlan_is_told_by_its_run_and_the_length_of_its_error`, `test_a_definition_that_starts_no_run_is_told_by_the_services_own_reason`); `services/inventory/tests/test_driver_service_unit.py` (`test_an_uploaded_metadata_file_that_cannot_be_read_is_logged_by_class_and_length`); `tests/integration/test_driver_text_in_the_log.py` (`test_the_execution_log_tells_a_drivers_text_by_class_and_length`)
- **CFG-SBX-11.** At startup, before anything else it starts but the worker pool, the
  service reads the container's task limit from the first of
  `/sys/fs/cgroup/pids.max` (cgroup v2) and `/sys/fs/cgroup/pids/pids.max` (cgroup v1)
  that reads as a whole number or `max`, and logs it at INFO with
  `EXECUTION_PIDS_LIMIT` (its `execution_pids_limit` setting, passed by compose from
  the same variable as `pids_limit`) and `DRIVER_RLIMIT_NPROC` (issue #1747). It logs
  one WARNING, `No process bound is in force (<reason>)`, when `DRIVER_RLIMIT_NPROC`
  is 0 and the limit read is not a number at or below a positive
  `EXECUTION_PIDS_LIMIT`: `unreadable` (no file reads as a limit: a bare process run,
  or a cgroup layout it does not know), `no_limit` (the file reads `max`),
  `limit_removed` (`EXECUTION_PIDS_LIMIT` is 0 or below), or `above_setting` (the
  number is above it: under the systemd cgroup driver a container compose gave no
  limit reads systemd's default for a unit, which can be hundreds of thousands). It
  warns and never refuses to start. A deployment that bounds the container some other
  way silences it by setting `EXECUTION_PIDS_LIMIT` to that bound. Not read: a lower
  limit on an ancestor cgroup, which the container cannot see. \
  Enforced in: `services/execution/app/services/process_bound.py` (`TASK_LIMIT_FILES`, `read_task_limit`, `process_bound_gap`, `log_process_bound`); `services/execution/app/main.py` (`lifespan`); `services/execution/app/config.py` (`execution_pids_limit`) \
  Pinned by: `services/execution/tests/test_process_bound.py` (`test_the_files_read_are_cgroup_v2_then_v1`, `test_the_first_file_that_reads_as_a_limit_wins`, `test_no_file_that_reads_as_a_limit_answers_none`, `test_a_bound_is_in_force_only_at_or_below_the_setting_or_with_nproc_set`, `test_the_startup_line_logs_the_limit_and_warns_once_without_a_bound`); `services/execution/tests/test_main.py` (`test_lifespan_starts_the_worker_pool_and_says_the_process_bound_first`)
- **CFG-SBX-12.** Every call the service hands to a thread (`asyncio.to_thread`, so
  every sandbox call, the package extraction, the dependency install, the judgment of a
  `configure` call's arguments (CFG-SCHEMA-17), and the event loop's own `getaddrinfo`)
  runs on one worker pool of `min(32, os.cpu_count() + 4)`
  threads that the lifespan starts first and whole, then installs as the event loop's
  default executor (issue #1747). A `ThreadPoolExecutor` queues a work item before it
  starts the thread for it, so a start the container's process limit refuses raised
  `RuntimeError` to the caller, which recorded its run failed, while the item stayed
  queued and ran later, a driver action included. A pool whose every thread runs never
  starts one again (an idle worker waits on the queue and leaves only at shutdown), so
  a call it accepts is a call its caller awaits: at the limit it waits for a free
  worker instead. The pool is started by submitting one item per thread, each waiting
  at a barrier of that many parties; a start that is refused, or a barrier that does
  not fill within 30 seconds, aborts the barrier (so the threads waiting at it end at
  once rather than holding the interpreter's exit for the barrier's wait), shuts the
  pool down, its queued items cancelled, and fails the startup with
  `WorkerPoolStartFailed`, so the service never serves with a pool that may still
  start threads. Its message is fixed text, never the cause's: for a refused start
  `the worker pool could not start its <P> threads (<class>): a thread start was
  refused, most likely by the container's process limit; set EXECUTION_PIDS_LIMIT to
  about <P + 10> or more`, and for the barrier `the worker pool could not start its
  <P> threads within 30 seconds (BrokenBarrierError)`. Below about `P` + 10 the
  service cannot start, `P` the pool's size: the pool's threads start next to what
  the container already runs, at most the init and the main thread (2), a health
  check probe in flight (its shell and its Python, 2), and the 6 that CFG-SBX-4's
  sizing allows for a reloader in development (`STARTUP_TASKS`, 10). Before it starts
  a thread, `start_worker_pool` reads the container's task limit as CFG-SBX-11 does and
  fails the startup when that limit is a number below `P` plus the Python threads
  this process already runs (`threading.active_count()`), with `the container's
  process limit is <limit> (<file>), below the worker pool's <P> threads plus the <n>
  this process runs; set EXECUTION_PIDS_LIMIT to about <P + 10> or more`. That
  check counts only what certainly runs, so it never refuses a limit the pool's
  start would fit; a limit between that sum and `P` + 10 fails at the refused start
  instead. On the way out the lifespan shuts the pool down without waiting. The health
  scheduler's concurrency warning reads the same size.
  anyio's own pool, which runs the request dependencies written as plain functions
  (the token checks), starts a thread before it queues the work, so it has no such
  window: at the limit a request that finds no idle thread of that pool fails (a
  500) instead of running later. That pool reuses its idle threads and drops those
  idle for 10 seconds or more on its next call, so while a runaway holds the limit
  authenticated requests beyond its idle threads fail until the call ends. \
  Enforced in: `services/execution/app/services/worker_pool.py` (`worker_pool_size`, `start_worker_pool`, `limit_shortfall`, `STARTUP_TASKS`, `WorkerPoolStartFailed`); `services/execution/app/main.py` (`lifespan`); `services/execution/app/services/health_scheduler.py` (`_default_executor_cap`) \
  Pinned by: `services/execution/tests/test_worker_pool.py` (`test_every_thread_runs_before_the_pool_is_installed`, `test_after_startup_the_pool_never_starts_a_thread`, `test_at_a_refused_start_no_work_item_is_left_queued`, `test_limit_a_pool_that_grows_on_demand_runs_a_refused_call_later`, `test_a_pool_that_cannot_start_whole_fails_and_leaves_nothing`, `test_a_pool_whose_threads_are_not_all_running_in_time_fails_with_its_own_text`, `test_the_limit_check_refuses_only_a_limit_below_the_pool_and_the_running_threads`, `test_a_limit_too_low_for_the_pool_fails_before_any_thread_starts`, `test_the_startup_reads_the_container_limit_from_the_cgroup_files`, `test_the_pool_size_is_cpus_plus_4_at_most_32`); `services/execution/tests/test_main.py` (`test_lifespan_starts_the_worker_pool_and_says_the_process_bound_first`)

**Out of scope.** The wiring consumer's in-line retries around the sandbox
(`provisioning-and-wiring.md`, WIRE-DRIVER-2) and the recipe timeout
(`dynamic-resources.md`).

### 8.15 Validating a recipe package

**What it does.** Before an admin sees an AI-drafted Hypervisor recipe, execution checks
the package without installing it: its shape and imports by reading the code, then a
full simulated lifecycle in the sandbox, and answers a report.

**Surfaces.** `POST /internal/validate-package`;
`services/execution/app/services/package_validator.py`. The caller is ai-orchestrator's
drafting loop (`ai-features.md`, AI-RECIPE-8).

**Rules.**

- **CFG-VAL-1.** The route needs the internal token (as CFG-EXEC-6) and accepts only the
  `Hypervisor` connection type (422
  `Only the Hypervisor connection type is supported for package validation`). \
  Enforced in: `services/execution/app/routers/validation.py` (`validate_package_endpoint`); `services/execution/app/services/package_validator.py` (`SUPPORTED_CONNECTION_TYPES`) \
  Pinned by: `services/execution/tests/test_package_validator.py` (`test_route_requires_internal_token`, `test_route_500_when_token_unconfigured`, `test_route_rejects_unsupported_connection_type`); `tests/integration/test_package_validation.py` (`test_validate_package_requires_internal_token`)
- **CFG-VAL-2.** `package_b64` must be strict base64 (422
  `package_b64 is not valid base64`), decode to at most `VALIDATE_PACKAGE_MAX_BYTES`
  (422 `package exceeds the <N> byte validation limit`), and not be empty (422
  `package is empty`). \
  Enforced in: `services/execution/app/services/package_validator.py` (`_decode_package`) \
  Pinned by: `services/execution/tests/test_package_validator.py` (`test_invalid_base64_raises_decode_error`, `test_size_cap_raises_decode_error`, `test_route_rejects_invalid_base64`)
- **CFG-VAL-3.** The package is extracted into a temporary directory that is always
  removed and never cached; an extraction failure answers a failing report with
  `Failed to extract package: <ClassName>`, the class name only (issue #1180); the log
  line adds the text's length, or the text of a `PackageLimitError`, which the service
  writes (CFG-SBX-13). \
  Enforced in: `services/execution/app/services/package_validator.py` (`validate_package`) \
  Pinned by: `services/execution/tests/test_package_validator.py` (`test_corrupt_archive_reports_extraction_failure`, `test_extraction_failure_reports_the_class_name_only`, `test_no_temp_dirs_left_behind`)
- **CFG-VAL-4.** The structural section is checked by parsing, never importing, through
  the load path's own check (CFG-LOAD-4): `driver.py` exists, parses, and holds a plain
  top-level `class Driver` that provides every required Hypervisor method under that
  rule's terms, inherited methods included. A syntax error reports
  `driver.py failed to parse: <parser message>`; any other failure to read or parse it
  reports the exception's class name in place of the message, one log line naming the
  class, the message's length, and the file's place among the `.py` files (CFG-SBX-13),
  and the policy section reports any `.py` file that fails as
  `<file>: failed to parse: ` followed by the same text. Every `.py` file in the package is
  read once, as bytes (a PEP 263 coding cookie is honored), and parsed once through
  the load path's own reader (`parse_python_file`), and the structural and policy
  sections both judge driver.py from that one parse, so they cannot disagree about
  whether it parses (issue #1179). \
  Enforced in: `services/execution/app/services/package_validator.py` (`_parse_python_files`, `_structural_errors`); `services/execution/app/services/driver_structure.py` (`driver_structure_errors`, `parse_python_file`) \
  Pinned by: `services/execution/tests/test_package_validator.py` (`test_missing_driver_py_fails_structural`, `test_missing_required_method_fails_structural`, `test_unparseable_driver_py_fails_structural`, `test_missing_driver_class_fails_structural`, `test_driver_not_bound_by_a_top_level_class_fails_structural`, `test_methods_inherited_from_a_base_in_driver_py_pass_structural`, `test_a_coding_cookie_is_honored_by_both_sections`, `test_a_non_utf8_byte_without_a_cookie_fails_both_sections`, `test_driver_py_is_parsed_once_per_validation`, `test_a_python_file_that_cannot_be_read_is_reported_by_class_name`)
- **CFG-VAL-5.** The policy section requires `driver_metadata.json` to exist, parse to
  an object, and declare `supports_dry_run` true; forbids `_deps/` and
  `requirements.txt`; allows only absolute imports of the standard library, of modules
  shipped in the package, and of `driver_transcript`; and refuses a credential-like name
  (`password`, `passwd`, `secret`, `token`, `api_key`, `apikey`) assigned a non-empty
  string literal. A `driver_metadata.json` the JSON parser refuses reports
  `driver_metadata.json failed to parse: <parser message>`; one that cannot be read, is
  not UTF-8, or nests deeper than the parser allows reports
  `driver_metadata.json failed to parse: <ClassName>`, the log line adding the text's
  length (CFG-SBX-13), and the request answers the failing report (CFG-VAL-9). \
  Enforced in: `services/execution/app/services/package_validator.py` (`_policy_errors`, `_credential_literal_errors`) \
  Pinned by: `services/execution/tests/test_package_validator.py` (`test_missing_metadata_fails_policy`, `test_supports_dry_run_false_fails_policy`, `test_non_stdlib_import_fails_policy`, `test_package_local_import_is_allowed`, `test_deps_dir_and_requirements_fail_policy`, `test_inline_credential_literal_fails_policy`, `test_non_literal_or_empty_credentials_are_allowed`, `test_metadata_the_json_parser_refuses_reports_the_parser_message`, `test_metadata_that_cannot_be_read_is_reported_by_class_name`)
- **CFG-VAL-6.** Nothing runs unless both sections pass. Then the published schema is
  read (optional, never decisive) and the dry-run lifecycle runs in the sandbox with
  `dry_run` true and `VALIDATE_DRY_RUN_TIMEOUT_SECONDS` per step: `login`,
  `create_instance`, `status`, `destroy_instance` with the created `instance_ref`,
  `destroy_instance` with none (reported as `KEYED_DESTROY_STEP`), `logout`, against a
  made-up context whose endpoint is under `.invalid` and whose password is a password
  key. \
  Enforced in: `services/execution/app/services/package_validator.py` (`validate_package`, `_run_dry_run_lifecycle`, `_DRY_RUN_STEPS`, `_synthetic_context`, `_extract_schema_section`) \
  Pinned by: `services/execution/tests/test_package_validator.py` (`test_structural_failure_never_executes_the_package`, `test_good_package_is_valid_across_all_sections`, `test_dry_run_threads_instance_ref_from_create_to_destroy`, `test_schema_is_optional_and_does_not_gate_validity`, `test_keyed_destroy_step_runs_with_request_id_in_context`, `test_import_time_failure_surfaces_in_sandbox_not_in_process`, `test_repo_mock_hypervisor_package_validates`, `test_every_lifecycle_step_runs_as_a_dry_run_with_the_step_timeout_and_password_keys`)
- **CFG-VAL-7.** The package is `valid` exactly when every lifecycle step passed; the
  instance steps and the session steps are judged by the consumer's own rules
  (`dynamic-resources.md`, DYN-RESULT-3), and `status` passes when the call completed
  and did not return `success` false. Any step also fails when what it returned or
  wrote does not have the report's shape (CFG-VAL-9). \
  Enforced in: `services/execution/app/services/package_validator.py` (`_step_verdict`, `_run_dry_run_lifecycle`) \
  Pinned by: `services/execution/tests/test_package_validator.py` (`test_method_exception_fails_dry_run`, `test_driver_level_failure_verdict_fails_dry_run`, `test_recipe_that_cannot_destroy_without_instance_ref_fails_validation`)
- **CFG-VAL-8.** A step that raised reports `<ClassName>: <message>`, unlike a driver
  run, because the message is the drafting loop's repair signal and the context holds
  nothing real. By decision; see the `_validation_error_text` docstring. \
  Enforced in: `services/execution/app/services/package_validator.py` (`_validation_error_text`) \
  Pinned by: `services/execution/tests/test_package_validator.py` (`test_method_exception_fails_dry_run`)
- **CFG-VAL-9.** A broken package answers 200 with a failing report, never an error
  status; the report is `{valid, structural, policy, schema, dry_run}`, each step of
  `dry_run.methods` carrying its action, verdict, output, error, duration, and
  transcript. What a driver produced in it (each step's output, transcript rows, and
  error, the schema, and the schema's error) carries each NUL and surrogate code point
  (a byte that is not UTF-8 is read as one, CFG-EXEC-12) as its six-character JSON
  escape, as a run stores it (CFG-EXEC-15), in every string and key at any depth, never
  cut, so the report can always be sent; before issue #1804 a surrogate answered 500
  and a NUL in an output went out raw. So does the text of the structural and policy
  errors, which can quote a package file's name or a parser message: a tar member name
  holding a byte that is not UTF-8 is read with a surrogate in it, and before issue
  #1836 such a report answered 500. The report carries a step's output as an object or
  null and each transcript row as an object, each nested at most `REPORT_MAX_DEPTH`
  (64) levels deep, the object itself being level 1 (the report's model serializes its
  objects with pydantic-core, which refuses past 255 levels; an empty object or array
  is a level too). A method that returns an array, a string, a number, or a boolean
  fails its step with `<method> returned <type>; a driver method must return an object`
  and no output; one that returns an object nested deeper fails it with
  `<method> returned a value nested deeper than 64 levels; a driver method must return
  an object nested at most 64 levels deep` and no output. A transcript row that is not
  an object, or is nested deeper, is left out and fails its step with
  `transcript row <n> of <method> is <type>, not an object` or
  `transcript row <n> of <method> is an object nested deeper than 64 levels`, naming
  the first such row (`, and <k> more rows cannot be reported`, or `1 more row`, when
  there are others), followed by `; a transcript row must be an object nested at most 64
  levels deep, and rows that are not are left out of this report`, each joined after the
  step's own error with `; `, the value named by its JSON type only
  (`recipe_result.output_shape_problem`, `recipe_result.transcript_object_rows`). A
  published schema nested deeper than 64 levels is left out (`present` false) with the
  error `config_schema() returned a value nested deeper than 64 levels`, and one within
  that depth but past a structural bound of CFG-SCHEMA-16 is left out the same way with
  that bound's fixed text as the error (`published schema holds more than 200 JSON
  objects`), so the report shows exactly the schemas a load stores; neither gates
  validity. Before issue #1836 each of them answered 500, and so, until its
  review, did any of these values nested deeper than 255 levels. A method that returns nothing (null) keeps
  the step's own verdict. An answer the service cannot read (CFG-SBX-7) is the step's
  failure with `driver process exited 0 with an answer that is not JSON`. \
  Enforced in: `services/execution/app/routers/validation.py` (`validate_package_endpoint`, `ValidationReport`); `services/execution/app/services/package_validator.py` (`_validation_error_text`, `_run_dry_run_lifecycle`, `_extract_schema_section`, `_sendable_errors`, `validate_package`); `services/execution/app/services/recipe_result.py` (`output_shape_problem`, `transcript_object_rows`, `json_type_name`, `REPORT_MAX_DEPTH`); `services/common/herd_common/json_depth.py` (`nested_deeper_than`); `services/common/herd_common/device_config.py` (`published_schema_text`); `services/execution/app/services/driver_sandbox.py` (`driver_value_text`, `sendable_driver_value`, `execute_driver_method`) \
  Pinned by: `services/execution/tests/test_package_validator.py` (`test_route_happy_path_report_shape`, `test_route_returns_red_report_not_error_for_broken_package`, `test_route_returns_red_report_for_metadata_that_cannot_be_decoded`, `test_driver_text_in_the_report_carries_the_escapes_a_run_stores`, `test_a_schema_error_carries_the_escapes_a_run_stores`, `test_a_driver_exit_reports_its_stderr_with_the_escapes_a_run_stores`, `test_an_output_that_is_not_an_object_is_named_by_its_json_type`, `test_a_transcript_row_that_is_not_an_object_is_left_out_and_named`, `test_every_row_that_is_not_an_object_is_counted`, `test_any_value_a_method_returns_answers_a_report`, `test_a_create_that_is_not_an_object_reports_both_rules`, `test_any_transcript_row_a_driver_writes_answers_a_report`, `test_a_raise_and_a_row_that_is_not_an_object_report_both`, `test_a_package_file_name_that_is_not_utf8_answers_a_report`, `test_an_output_is_reported_up_to_the_depth_bound`, `test_a_transcript_row_is_reported_up_to_the_depth_bound`, `test_an_output_of_any_depth_answers_a_report`, `test_a_transcript_row_of_any_depth_answers_a_report`, `test_a_config_schema_of_any_depth_answers_a_report`, `test_a_config_schema_is_reported_only_within_the_structural_bounds`, `test_an_integer_the_parent_cannot_read_answers_a_report`); `services/execution/tests/test_recipe_field_data.py` (`test_the_depth_bound_is_under_what_a_dict_field_can_serialize`); `services/execution/tests/test_driver_values_storable.py` (`test_a_sendable_value_keeps_its_structure_at_any_depth`); `tests/integration/test_package_validation.py` (`test_mock_hypervisor_package_validates_live`, `test_recipe_that_needs_instance_ref_to_destroy_fails_live`, `test_broken_package_returns_red_report_live`, `test_wrong_shaped_answers_return_red_report_live`)

**Out of scope.** Uploading a validated draft, which goes through inventory's ordinary
driver upload (`inventory.md`); validating any connection type other than Hypervisor.

## 9. Errors

FastAPI validation errors (422) carry `detail` as a list of `{loc, msg, type}`; every
other error carries `detail` as a string or as the object shown. Inventory's immediate
apply reports execution's refusals inside a 200 body (CFG-APPLY-2), not as its own
status.

| Status | Error key or detail | When | Rule |
|---|---|---|---|
| 401 | `Not authenticated` or `Could not validate credentials` | no bearer token, or one that does not verify | CFG-AUTH-1 |
| 403 | `manage permission required on this device (or active reservation ownership)` | an inventory write by a caller without `manage` or an active reservation | CFG-AUTH-3 |
| 403 | `manage grant required on this device for an immediate apply (a reservation owner can schedule the apply instead)` | a non-admin immediate apply without an explicit `manage` grant | CFG-APPLY-5 |
| 403 | `Not authorized to cancel this job` | a cancel by someone other than the creator or an admin | CFG-JOB-10 |
| 403 | `Admin access required` | a non-admin `POST /execute` of another action; a non-admin `GET /runs` without `reservation_id`; a transcript of a run with no reservation | CFG-EXEC-1, CFG-RUN-1, CFG-TX-5 |
| 403 | `Admin access or device manage grant required` | a non-admin `configure` without a `manage` grant | CFG-EXEC-1 |
| 403 | `Reservation not owned by caller` | a run list or transcript for a reservation the caller does not own | CFG-RUN-1, CFG-TX-5 |
| 403 | `Admin or superadmin role required` | a non-admin run detail or retry | CFG-RUN-4, CFG-RUN-5 |
| 403 | `Invalid internal token` | an internal route with a wrong token | CFG-VER-14, CFG-EXEC-6, CFG-VAL-1 |
| 404 | `Device not found` | an unknown device, or a hidden one for a non-admin read; a version create or restore, or a schedule, whose device another request deleted before its commit or before its read-back | CFG-AUTH-5, CFG-AUTH-8, CFG-VER-5, CFG-VER-14, CFG-JOB-7, CFG-JOB-8 |
| 404 | `Config version not found` | an unknown version, or one of another device | CFG-AUTH-8, CFG-VER-7, CFG-VER-8 |
| 404 | `No config versions for device` | the internal latest read of a device with no versions | CFG-VER-14 |
| 404 | `Apply job not found` | an unknown job, or a job of a hidden device on the read; a confirm whose device (and so its source job) another request deleted before its commit or before its read-back | CFG-AUTH-5, CFG-JOB-9, CFG-JOB-10, CFG-JOB-11, CFG-JOB-12 |
| 404 | `Driver package not found` | the schema proxy for an unknown driver | CFG-SCHEMA-9 |
| 404 | `Device <id> not found`, `Template <id> not found` | execution cannot find the device or its template | CFG-EXEC-4 |
| 404 | `Execution run not found` | an unknown run, or, on a non-admin transcript read, a run on a device the caller may not see | CFG-RUN-4, CFG-RUN-5, CFG-TX-5 |
| 400 | `Only failed or timed-out runs can be retried` | a retry of a run that is not `FAILED` or `TIMEOUT` | CFG-RUN-5 |
| 409 | `{"error": "driver_cannot_configure", "connection_type", "driver", "message"}` | a push to a device whose driver cannot configure | CFG-GATE-2, CFG-GATE-4 |
| 409 | `{"error": "device_has_no_driver", "message"}` | any execution action on a device with no driver | CFG-GATE-4 |
| 409 | `{"error": "port_protected", "message"}` | a port action through `POST /execute` or a run retry that names a protected port | CFG-EXEC-19 |
| 409 | `{"message": "Device has active reservations; restore blocked", "reservations": [...]}` | a restore while another user's reservation holds the device | CFG-VER-12 |
| 409 | `Stored configuration is nested deeper than 63 levels and cannot be read or restored; create a new version to replace it` | a detail read, a diff, an internal latest read, or a restore of a version whose stored config nests past the bound | CFG-VER-3 |
| 409 | `{"error": "device_field_data_withheld", "message"}` | any execution action on a device inventory answered with `field_data_withheld` true, and the device check | CFG-EXEC-17 |
| 409 | `{"error": "device_configure_in_progress", "message"}` | a real `configure` of a device another one is configuring | CFG-EXEC-22 |
| 409 | `{"error": "configure_sent_too_late", "message"}` | a `POST /execute/internal` past its `start_by` | CFG-EXEC-23 |
| 409 | `Job is '<status>', not cancellable` | a cancel of a job that is not `pending`, or one the scheduler claimed first | CFG-JOB-10, CFG-STATE-4 |
| 409 | `Could not allocate a config version number under concurrent writes; retry the request` | a create or restore that collided five times | CFG-VER-5 |
| 409 | `Source job is not a dry-run; nothing to promote`, `Source dry-run is '<status>'; only successful dry-runs can be promoted` | a confirm of the wrong kind of job | CFG-JOB-11 |
| 409 | `This run does not record whether it was a dry run, so it cannot be retried; start a new run instead` | a retry of a run written before runs recorded `dry_run` | CFG-RUN-6 |
| 409 | `A port's VLAN join made by a reservation's wiring cannot be retried as a run; use Retry failed on the reservation's Wiring tab instead` | a retry of a wiring `add_to_vlan` run | CFG-RUN-13 |
| 409 | `This run stores its configuration masked and names no config version to read it back from, so it cannot be retried; start a new run instead` | a retry of a masked run with no `config_version_id` | CFG-RUN-7 |
| 409 | `The configuration this run pushed could not be read back from its config version, so it cannot be retried; start a new run instead` | a retry whose config version is unknown, refused by inventory (CFG-VER-3), or no longer matches | CFG-RUN-7 |
| 422 | `Device has no driver-defined connection_type; cannot validate config` | a version for a device without a driver connection type | CFG-VER-2 |
| 422 | `device '<name>': config failed schema validation at <path>: <rule>` and the other validator messages | a config the schema refuses | CFG-VER-3, CFG-SCHEMA-3, CFG-SCHEMA-4, CFG-SCHEMA-13, CFG-EXEC-10 |
| 422 | `scheduled_for must be in the future`, `scheduled_for must be within <N> days from now` | a bad schedule time | CFG-JOB-1, CFG-JOB-2 |
| 422 | `reservation_id must reference an active reservation you own that includes this device`, `reservation_id must reference an active reservation that includes this device` (an admin) | a schedule naming a reservation that fails CFG-JOB-4 or CFG-JOB-5 | CFG-JOB-4, CFG-JOB-5 |
| 422 | `reservation_id must reference a reservation you own that includes this device`, `reservation_id must reference a reservation that includes this device` (an admin) | a `POST /execute` naming a reservation that fails CFG-EXEC-3 | CFG-EXEC-3 |
| 422 | `this driver does not advertise dry-run support; refuse to fire a dry-run that would hit the wire` | a dry-run schedule for a driver without dry-run support | CFG-JOB-6 |
| 422 | `device '<name>': config holds more than one schema check covers; send one with fewer or shorter values` | a config the registry's schema cannot judge within a judgment's bounds | CFG-SCHEMA-17, CFG-VER-3, CFG-EXEC-10 |
| 422 | `internal execute is restricted to action='configure'` | `POST /execute/internal` of another action | CFG-EXEC-6 |
| 422 | `This device has a protected port, so a port action on it must name its ports only as port, port_a, or port_b, each a string, beside vlan_id and tag; these arguments cannot be checked for protected ports, so nothing was run` | a port action whose arguments the protected-port check cannot read, on a device with at least one protected port | CFG-EXEC-20 |
| 422 | validation list, one item of type `string_too_long` | a `POST /execute` or `POST /execute/internal` whose `action` is past 50 characters or whose `port_a` or `port_b` is past 255 | CFG-EXEC-16 |
| 422 | validation list, one item of type `json_too_deep` | a `POST /execute` or `POST /execute/internal` whose `method_kwargs` nests deeper than 63 levels | CFG-EXEC-18 |
| 422 | `Only the Hypervisor connection type is supported for package validation`; `package_b64 is not valid base64`; `package exceeds the <N> byte validation limit`; `package is empty` | a validation request the route refuses | CFG-VAL-1, CFG-VAL-2 |
| 500 | `Internal API token not configured` | an execution internal route when execution has no token | CFG-EXEC-6, CFG-VAL-1 |
| 503 | `Could not verify the reservation; nothing was scheduled. Retry the request.` | a schedule whose reservation cannot be checked | CFG-JOB-4 |
| 503 | `reservations service unreachable while checking active reservations` and the two sibling details | a restore whose guard cannot be answered | CFG-VER-13 |
| 503 | `Failed to fetch device: <reason>`, `Failed to fetch template: <reason>` (an upstream status, a class name, or a malformed-body note; never upstream text) | execution cannot read the device or template | CFG-EXEC-4 |
| 503 | the visibility lookup's own detail (`inventory.md`) | a non-admin read whose visibility lookup fails | CFG-AUTH-5 |
| 503 | `Could not verify the reservation; nothing was run. Retry the request.` | a `POST /execute` whose reservation cannot be checked | CFG-EXEC-3 |
| 503 | `Could not read the device's protected ports from cabling; nothing was run. Retry the request.` | a port action through `POST /execute` or a run retry whose protected-port read gets no usable answer | CFG-EXEC-21 |
| 503 | `Could not read the run's config version; nothing was retried. Retry the request.` | a retry whose config version cannot be read | CFG-RUN-7 |
| 503 | `Could not verify device visibility; nothing was returned. Retry the request.` | a non-admin run list or transcript read whose visibility lookup cannot be answered | CFG-RUN-3, CFG-TX-5 |

## 10. Interactions with other services

| Direction | Peer | Call | Purpose | On failure |
|---|---|---|---|---|
| inventory to acl | acl | `POST /check` with the caller's token, 5 s | explicit `manage` for a write | fail closed: counts as no grant, the reservation check still runs (CFG-AUTH-4) |
| inventory to auth | auth | `GET /internal/users/{user_id}/groups` (`X-Internal-Token`, 5 s) | whether a scheduled job's creator has an active account, at fire time | not known: no fire; the job is kept and tried again (CFG-AUTH-7, CFG-SCHED-11) |
| inventory to acl | acl | `POST /internal/check` (`X-Internal-Token`, 5 s) | fire-time `manage` | not known: no fire without a yes from reservations; the job is kept and tried again (CFG-AUTH-7, CFG-SCHED-11) |
| inventory to reservations | reservations | `GET /internal/active?user_id&device_id` (`X-Internal-Token`, 5 s) | active-reservation ownership, at request and fire time | request: fail closed, counts as not owner (CFG-AUTH-4); fire: not known, the job is kept and tried again (CFG-AUTH-7, CFG-SCHED-11) |
| inventory to reservations | reservations | `GET /internal/{id}` (`X-Internal-Token`, 5 s) | a schedule's and a fire's reservation status | schedule: 503 (CFG-JOB-4); fire: the job is kept and tried again (CFG-SCHED-5, CFG-SCHED-11) |
| inventory to reservations | reservations | `GET /internal/by-device/{id}` (`X-Internal-Token`, 5 s) | the restore guard; a schedule's `reservation_id` | fail closed: 503 (CFG-VER-13, CFG-JOB-4) |
| inventory to reservations | reservations | `POST /internal/names` (`X-Internal-Token`, 2 s in all) | the purpose and owner of the reservations that block a restore | fail open: the refusal stands and names none (CFG-VER-12) |
| inventory to execution | execution | `GET /drivers/{id}/config-schema` (`X-Internal-Token`, 10 s) | the published schema | fail open: the registry applies (CFG-SCHEMA-7) |
| inventory to execution | execution | `POST /execute` with the caller's token, `EXECUTION_TIMEOUT_SECONDS` plus 90 s | immediate apply | 200 with `status` `failed` or `unknown` and the error (CFG-APPLY-2, CFG-APPLY-7) |
| inventory to execution | execution | `POST /execute/internal` (`X-Internal-Token`, `EXECUTION_TIMEOUT_SECONDS` plus 90 s) | a scheduled job | never sent: the job is `failed` (CFG-SCHED-9); no answer: it stays `running` and its run is asked for (CFG-STATE-10) |
| inventory to execution | execution | `GET /runs/{id}/internal` (`X-Internal-Token`, 5 s) | how the run of a `running` job ended | not known: the job stays as it is (CFG-STATE-10) |
| execution to acl | acl | `POST /check` with the caller's token, 5 s | a non-admin `configure` | fail closed: 403 (CFG-EXEC-1) |
| execution to reservations | reservations | `GET /{id}` with the caller's token, 5 s | run list and transcript ownership | fail closed: 403 (CFG-RUN-1, CFG-TX-5) |
| execution to reservations | reservations | `GET /internal/by-device/{id}` (`X-Internal-Token`, 5 s) | a `POST /execute` that names a reservation | fail closed: 503 (CFG-EXEC-3) |
| execution to cabling | cabling | `GET /internal/protected-ports?device_id` (`X-Internal-Token`, 10 s per phase, 20 s total) | the protected ports of a port action's device | fail closed: 503 (CFG-EXEC-21) |
| execution to inventory | inventory | `GET /devices/{id}/config-versions/{vid}` with the admin's token, 10 s | a retry of a masked run | 404 is 409, anything else unreadable is 503 (CFG-RUN-7) |
| execution to inventory | inventory | `GET /device-groups/visible-devices?user_id` with the caller's token, 10 s | a non-admin's run list and transcript read | fail closed: 503 (CFG-RUN-3, CFG-TX-5) |
| execution to inventory | inventory | `GET /devices/{id}/internal`, `GET /templates/{id}/internal` (`X-Internal-Token`, 10 s) | the device and template of an action | 404 is relayed; anything else, a body that is not a JSON object included, 503 (CFG-EXEC-4) |
| execution to inventory | inventory | `GET /drivers/{id}/internal-download` (`X-Internal-Token`, 30 s per phase, 120 s total) | the driver archive on a cache miss | the run is `FAILED` with `driver load failed: <ClassName>` (CFG-LOAD-2, CFG-EXEC-9) |
| execution to a driver | the driver package | a sandboxed subprocess | every driver method | the run records the failure (CFG-SBX-5, CFG-SBX-7, CFG-RUNSTATE-4) |

The calls other services make to this area are section 7 and, for ai-orchestrator's
`POST /execute`, `ai-features.md` (AI-COMMIT-15).

## 11. Configuration

| Setting | Default | Effect |
|---|---|---|
| `APPLY_SCHEDULER_ENABLED` (inventory) | `true` | Runs the apply scheduler in this process (CFG-SCHED-1) |
| `APPLY_SCHEDULER_INTERVAL_SECONDS` (inventory) | `30` | Tick interval and the base of the failure backoff (CFG-SCHED-1, CFG-SCHED-3) |
| `APPLY_JOB_MAX_HORIZON_DAYS` (inventory) | `30` | How far ahead a job may be scheduled (CFG-JOB-2) |
| `APPLY_JOB_CHECK_RETRY_SECONDS` (inventory) | `600` | How long, from its first unanswered fire-time check, a due job is kept and tried again; the first unanswered try past that ends it (CFG-SCHED-11) |
| `EXECUTION_SERVICE_URL`, `ACL_SERVICE_URL`, `RESERVATIONS_SERVICE_URL` (inventory) | the compose service names | Upstreams of section 10 |
| `INTERNAL_API_TOKEN` (both) | empty | Inventory: empty makes no internal-token call: a request fails closed (CFG-AUTH-4, CFG-JOB-4), and a due job is kept, then skipped (CFG-SCHED-5, CFG-SCHED-11). Execution: empty answers 500 on its internal routes (CFG-EXEC-6) |
| `EXECUTION_TIMEOUT_SECONDS` (execution, inventory) | `30` | Timeout of every non-`status` driver call (CFG-SBX-5) and the base of a configure lease (CFG-EXEC-22); inventory's wait for a configure and its stale threshold follow it (CFG-APPLY-7, CFG-STATE-5) |
| `STATUS_CHECK_TIMEOUT_SECONDS` (execution) | `10` | Timeout of `status` and of schema extraction (CFG-SBX-5, CFG-SCHEMA-11) |
| `DRIVER_RLIMIT_AS_BYTES`, `DRIVER_RLIMIT_CPU_SECONDS`, `DRIVER_RLIMIT_NOFILE`, `DRIVER_RLIMIT_NPROC` (execution) | `268435456`, `60`, `256`, `0` | The child's resource limits; 0 turns one off; `RLIMIT_NPROC` counts the uid's tasks across the whole host (CFG-SBX-4) |
| `EXECUTION_PIDS_LIMIT` (compose, `execution`) | `1024` | The execution container's process limit, compose `pids_limit`, counted for that container alone; 0 or -1 removes it (CFG-SBX-4); the same value reaches the service as `execution_pids_limit`, read only by the startup line (CFG-SBX-11) |
| `ALLOW_DRIVER_PIP_INSTALL` (execution) | `false` | Installs a package's `requirements.txt` at run time (CFG-SBX-8) |
| `DRIVER_CACHE_PATH` (execution) | `/data/driver-cache` | Where packages are extracted (CFG-LOAD-3) |
| `VALIDATE_PACKAGE_MAX_BYTES` (execution) | `10485760` | Largest package the validator decodes (CFG-VAL-2) |
| `VALIDATE_DRY_RUN_TIMEOUT_SECONDS` (execution) | `10` | Timeout of each validator lifecycle step (CFG-VAL-6) |

See [ENV_VARS.md](../ENV_VARS.md) for the rest.

## 12. Test coverage map

| Level | Where | Notes |
|---|---|---|
| Unit | `services/common/tests/test_device_config.py`, `services/common/tests/test_acl.py`, `services/common/tests/test_bounded_tar.py`, `services/common/tests/test_bounded_tar_walk.py`; `services/inventory/tests/test_published_schema.py`, `test_apply_scheduler.py`; `services/execution/tests/test_driver_loader*.py`, `test_driver_archive_ceilings.py`, `test_driver_sandbox*.py`, `test_driver_structure.py`, `test_driver_load_sanitize_run.py`, `test_driver_load_off_loop.py`, `test_upstream_total_deadlines.py`, `test_runner.py`, `test_sandbox_isolation.py`, `test_dry_run.py`, `test_driver_transcript.py`, `test_config_schema_extraction.py`, `test_configure_capability_parity.py`, `test_package_validator.py`; `tests/unit/test_checked_in_drivers_structure.py`; frontend `frontend/src/test/components/DeviceConfigSection.test.tsx`, `ApplyJobsPanel.test.tsx`, `AIApplyConfirmModal.test.tsx`, `frontend/src/test/lib/errors.test.ts`, `frontend/src/test/api/deviceConfig.test.tsx`, `deviceConfigJobs.test.tsx` | SQLite in memory; the sandbox suites start real child processes |
| Functional (through the service API) | `services/inventory/tests/test_device_configs.py`, `test_device_configs_rbac.py`, `test_apply_jobs_reservation_owner.py`, `test_apply_jobs_reservation_scope.py`, `test_device_config_write_rules.py`, `test_dry_run_gate.py`, `test_confirm_dry_run.py`, `test_configure_capability_gate.py`, `test_device_config_restore_reservation_guard.py`, `test_device_read_visibility_gate.py`, `test_apply_jobs_internal_summary.py`, `test_router_edge_cases.py`; `services/execution/tests/test_router_endpoints.py`, `test_router_direct.py`, `test_api_endpoints.py`, `test_command_log*.py`, `test_config_schema_endpoint.py`, `test_config_schema_depth.py`, `test_configure_capability_gate.py`, `test_execution_service_edges.py`, `test_manual_execute_reservation_scope.py`, `test_method_kwargs_depth.py` | acl, reservations, and execution are patched |
| Integration (running stack) | `tests/integration/test_config_apply_flow.py` (a config version validated through the schema proxy, a scheduled dry run fired by the scheduler on `drivers/frr_mgmt`, its transcript, the confirm, and the schedule's reservation check; immediate applies to a driver that takes ten seconds, one beside a second apply and one beside a delete of its device), `test_execution_configure_gate.py`, `test_execution_result_gating.py`, `test_execution_device_scope.py`, `test_package_validation.py`, `test_deep_values.py` (the execute depth refusal through the gateway, and a driver publishing a schema past the bound answered the registry by inventory's proxy); the NOS lab tiers under `tests/nos_lab/` (`test_frr_mgmt_driver_live.py` drives the Management driver's `configure`) | A real (not dry-run) scheduled push is not driven by this suite; the browser tests below drive one and an immediate apply, to a device with no host; the dev and gate stacks run the scheduler every 2 seconds (`docker-compose.override.yml`) |
| Stress and load | `tests/load/locustfile.py` (`DeviceConfigUser`: version list, create, detail, and diff, the driver config-schema proxy, and the apply-job list, on one device of its own) | No load task of the default mix applies, schedules, cancels, or confirms: a push would reach execution and a driver. `make test-load-slow-drivers` runs `SlowDriverCaller` alone: 30 `status` calls at once to a slow driver, with the run list beside them (CFG-EXEC-24); no gate runs it |
| Browser end-to-end | `tests/e2e/test_flows_effects_playwright.py` (`test_device_config_version_cycle`: create, view, diff, restore), `tests/e2e/test_device_config_apply.py` (the section and panel render), `tests/e2e/test_device_config_apply_playwright.py` (Apply now, Schedule watched until the scheduler fires it, Cancel from the panel, and the dry-run review's Confirm, each read back through the API) | Both pushes from the device page are real applies to a device with no `HERD_ip`, refused by netmiko before any socket opens; the dry-run review is reached through the reservation assistant with its two calls answered in the page; nightly and the gates only |

Run while writing this document: the inventory suite (985 passed), the common suite
(462 passed, 7 skipped), the execution suite (1284 passed, 5 skipped), the four cited
frontend test files (18 passed), and `tests/unit/` (415 passed). Not run: the
integration, load, NOS lab, and end-to-end suites (no stack; a gate run held the host's
ports). Every rule was checked by reading the code at `cd3eaeed`; unpinned rules were
confirmed by reading only.

## 13. Known limits and gaps

### Open defects

None at present. (#1279 is resolved by CFG-LOAD-3.)

### Limits by decision

- One configure at a time and outcomes that are not guessed (CFG-EXEC-22, CFG-EXEC-23,
  CFG-STATE-10, issues #2296 and #2301) do not cover: an execution process that stops
  between its last lease check and the start of the driver child, and goes on after the
  lease ended; what a device still does after its driver call was killed at its timeout;
  clocks of the inventory host and an execution host, or of two execution hosts, more than
  30 seconds apart; the current config pointer when two applies of a device start closer
  together than the clocks that timed them differ, which are those of two execution hosts,
  or one host's before and after it was set back; an immediate apply that
  answered `unknown`, or whose inventory process stopped before it stored the outcome,
  which nothing settles, so the pointer stays on the version before it even when the run
  succeeded; a manual execute, an AI commit, or a run retry that configures a device, which
  never moves the pointer; a run whose driver call ended and whose result could not be
  stored for 60 seconds, which stays `RUNNING` although its caller was answered with the
  result (CFG-EXEC-25); and
  a scheduled apply that is out while inventory or execution is upgraded to the release with
  these rules, which can be sent a second time (CFG-STATE-5).
- The credential mask is a heuristic (the `config_redaction.py` module docstring,
  "Limits") (CFG-EXEC-8). Not masked: a secret under a key none of whose parts is a keyword and that the log
  pattern does not match (`pw`, `pass`, `otp`, `pin`, `privkey`, `keystring`, `hash`); a
  secret with no keyword before it in its line or JSON-escaped line, including one on the
  next line or in the next list item after a keyword (`password` then `S3cret`: masking
  the next item would also cut the command after every `no password`), and a value after
  a separator the rule does not know (`password|S3cret`, `-p S3cret`); a keyword glued to
  its value (`passwordS3cret`, a mistyped device echo), split (`pass word`), abbreviated
  (`pw=`), joined (`apikey=`), or written with zero-width or fullwidth characters; encoded
  text (base64); a URL password over 1024 characters, or behind a user name over 256 or
  a scheme over 32; the part of a secret after a literal two-character `\n` inside it;
  the text of an XML element after its first child element, of an element with a
  namespace prefix (`<ns:password>`), or inside CDATA; a tuple repr (`('password', 'x')`);
  and a secret written as a
  key name itself. `ao` (a TCP-AO option, which names a key chain), `priv` (SNMPv3's
  privacy password, always after `auth`), and `pass` and `pw` (plain words in firewall
  and pseudowire configuration) are not keywords on purpose. No in-repo driver's configuration schema has a
  credential-bearing field the key rule misses (the registry's fields and `frr_mgmt`'s
  `commands` and `command`, checked for issue #1464); a new driver whose schema has one
  extends the pattern in `herd_common`, never a copy.
- Masking cost is linear in the text's length
  (`services/common/tests/test_config_redaction_cost.py` pins it with relative timings,
  issue #1464). It runs synchronously on the event loop: execution masks a `POST /execute`
  call's `method_kwargs`, whose request body has no size cap, and the assistant masks run
  outputs (up to 100 rows, each unbounded) before the 8000-character cap. Pinned to one
  core on the development host, 16 MB costs 0.1 s to 4.8 s depending on its shape (a run of `a-` after a `://` is the slowest measured). It is
  not offloaded to a thread: execution's default pool is shared with driver runs, so
  masking would queue behind them; a request body cap is the bound to add (CFG-EXEC-8,
  AI-TOOL-12).
- A driver's dry-run declaration is trusted ([DRIVERS.md](../DRIVERS.md), "Dry-run
  support") (CFG-DRY-4).
- Driver packages are trusted code and the sandbox limits resources only
  ([DRIVERS.md](../DRIVERS.md), "Execution sandbox") (CFG-SBX-9).
- The load-time structural check cannot read a base class imported from another
  module, a class decorator, a metaclass, or `setattr(Driver, ...)`, so a method that
  could come from one of them is not refused at load; a missing method fails the
  sandboxed call instead (CFG-LOAD-4). A `setattr(Driver, ...)` call anywhere, even in
  dead code, or any class decorator or class keyword turns the whole method check off,
  in the package validator too, whose dry run still calls the five Hypervisor methods
  (CFG-VAL-4).
- A binding inside a conditional block, a `for` or `with` target, and a
  `Driver.<name>` assignment inside a function count as provided whether or not that
  code runs, and a `del` or literal assignment there removes nothing; a class with
  more than one followed base gets a method when any base provides it, with no method
  resolution order computed (the `driver_structure.py` module docstring) (CFG-LOAD-4).
- The parse-based check refuses a method assigned onto a base class or added by
  rebinding the class, which the import-based check it replaced accepted, and accepts
  a method bound only in code that never runs, a decorated or `setattr` class whose
  methods are missing, and a `driver.py` that parses but does not compile, which that
  check refused ([DRIVERS.md](../DRIVERS.md), "Package structure") (CFG-LOAD-4).
- The extraction ceilings and the tar read bound are constants, not settings
  (CFG-LOAD-3), and so is the download's total deadline (CFG-LOAD-2).
- A tar package is decompressed twice on a cache miss, once by the ceiling scan and
  again by extraction, synchronously inside the async `load_driver`, so up to about
  twice the 100 MiB ceiling of gunzip work blocks the event loop (the
  `extract_driver_package` docstring) (CFG-LOAD-3).
- A cache-miss load's config-schema extraction waits for a worker in the default
  thread pool, which it shares with every other driver call (the wiring consumer's,
  health polls, manual runs), package validation, and asyncio's `getaddrinfo`, and no
  timer counts that wait (issue #1498, item 4, open) (CFG-SCHEMA-11).
- The validator reports a raised step's message, which a driver run never stores (the
  `_validation_error_text` docstring) (CFG-VAL-8).
- The published-schema lookup fails open to the registry (ADR 0002 and the
  `published_schema.py` module docstring) (CFG-SCHEMA-7), while the restore guard fails
  closed (the `reservation_guard.py` module docstring) (CFG-VER-13).
- Only `Management` drivers can be pushed a configuration; versions on other types
  store intent ([DRIVERS.md](../DRIVERS.md), "Apply versus config versions") (CFG-GATE-1,
  CFG-GATE-3).
- A retry accepts a config version whose masked copy equals the run's stored copy, so
  two configurations that differ only inside masked text compare equal; config versions
  are never edited in place, so a version id names one configuration (the
  `_recover_masked_kwargs` docstring) (CFG-RUN-7). A run that a direct `POST /execute`
  started with masked arguments and no `config_version_id` cannot be retried; a new run
  is the way (CFG-RUN-7). A run masked before issue #1464 widened the mask, whose
  configuration also holds something the wider mask now matches (an `authentication`,
  `auth`, `phash`, `psk`, `token`, or `bearer` line, a keyword with `:` or `=` attached,
  a URL password, JSON in a string, or a key such as `pre_shared_key`), no longer equals
  its re-masked version and its retry is refused the same way; a run whose
  configuration holds none of those retries as before (CFG-RUN-7, CFG-EXEC-8).
- A run refused before issue #1457 keeps the old refusal text in its row, which can
  quote the refused configuration, credentials included. Every run read withholds it
  (CFG-RUN-8), but a direct database read, a log line written before the upgrade, and
  an assistant tool result already stored in `assistant_messages.content_blocks` still
  hold it; [OPERATIONS.md](../OPERATIONS.md), "Upgrade path", has the query that finds
  the rows and an optional rewrite (CFG-EXEC-10).
- A refusal shows a field name of the config as it was sent, masked only after a
  credential keyword, so a credential typed as a field name is shown; a field name is
  not a place for one (CFG-SCHEMA-13).
- Execution's driver-package extractor (`_extract_tar_gz` in
  `services/execution/app/services/driver_loader.py`) bounds the extracted size by a sum of
  `member.size`, which a pax-header flood passes; left as is at the #1195 triage because
  driver packages are admin-uploaded trusted code and the loop-blocking limit is documented.
- The execution container's process limit binds the service too: while a runaway driver
  holds the container at `EXECUTION_PIDS_LIMIT`, the service starts no thread or process
  until that call ends (up to `RECIPE_TIMEOUT_SECONDS`, 300, for a recipe step), other
  sandbox calls are refused with `SERVICE_LIMIT_REFUSED_ERROR`, the container's health
  check fails, and after about 75 seconds the gateway stops routing to execution until a
  probe passes again; a process the driver put in a session of its own keeps its share
  until `docker compose restart execution`. A Docker daemon without the cgroup `pids`
  controller (rootless Docker on cgroup v1, or without systemd) drops the limit with a
  warning, which leaves no process bound unless `DRIVER_RLIMIT_NPROC` is set; the
  service logs a WARNING at startup then (CFG-SBX-4, CFG-SBX-11).
- A limit's refusal is recognized only when the driver lets the error, or one chained
  to it, end the call, and only while the limit still refuses the runner's probe
  (CFG-SBX-10).

### Rules with no test

- CFG-DRY-4: the dry-run declaration is not verified.
- CFG-SBX-9: no isolation beyond resource limits.
