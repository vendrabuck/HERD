"""The steps one tick of `expiration_loop` runs (RES-SWEEP-10), each with the line logged
when it fails: the one list the tests that run the real loop fake its steps from.

`test_coverage_gaps.py` holds this list to the loop's source, so a step added to the loop
fails there until it is added here, and then every one of those tests fakes it. A test
with a list of its own would run the new step for real, against the database, in the
middle of a check that depends on what the loop is doing (issue #2150: a cancel meant
for the loop's sleep landed in the new step's query, on some runs).
"""

EXPIRATION_STEPS = {
    "_run_owed_release_reconcile": "Owed release cycle failed",
    "_run_expiration_cycle": "Expiration cycle failed",
    "_run_reminder_cycle": "Expiry reminder cycle failed",
    "_run_fork_archive_reconcile": "Fork archive reconcile cycle failed",
    "_run_pending_prune_reconcile": "Pending fork-prune reconcile cycle failed",
    "name_live_instance_devices": "Instance device name cycle failed",
}
