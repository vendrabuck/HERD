"""What execution and the callers of a `configure` run agree on (issues #2296, #2301).

Execution holds a device for one configure at a time (CFG-EXEC-22) and lets no driver
call outlast that hold. Inventory's apply scheduler must know the same bound: past it, a
run that is not finished will never be (CFG-STATE-10). Both derive it here from
`EXECUTION_TIMEOUT_SECONDS`, so a raised timeout moves both.
"""

# What execution may spend on a run beside its driver call: the download of the driver
# package (120 seconds), the read of its published schema (10), an install of its
# dependencies before that read and one before the call (60 each), and the start and the
# kill of the driver child (5). Execution's
# `test_the_preparation_allowance_covers_its_parts` holds this to those constants.
CONFIGURE_PREPARATION_SECONDS = 260

# The `error` of the two 409 answers that say a configure was not started, and that the
# same configure may be sent again: no run was written and no driver was loaded.
CONFIGURE_IN_PROGRESS_ERROR = "device_configure_in_progress"
CONFIGURE_SENT_TOO_LATE_ERROR = "configure_sent_too_late"
CONFIGURE_NOT_STARTED_ERRORS = (CONFIGURE_IN_PROGRESS_ERROR, CONFIGURE_SENT_TOO_LATE_ERROR)


def configure_run_bound_seconds(execution_timeout_seconds: int) -> int:
    """The most seconds between a configure run's start and the end of its driver call."""
    return CONFIGURE_PREPARATION_SECONDS + max(1, execution_timeout_seconds)
