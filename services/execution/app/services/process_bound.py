"""What bounds the execution container's processes and threads, said once at startup.

The bound on a driver that starts processes or threads without stopping is the
container's cgroup task limit, compose `pids_limit: ${EXECUTION_PIDS_LIMIT:-1024}`
(CFG-SBX-4), with `DRIVER_RLIMIT_NPROC` (off by default) as the only other one.
Nothing bounds them when `EXECUTION_PIDS_LIMIT` is 0 or -1 (compose then sets no
limit), when the Docker daemon has no cgroup `pids` controller (it drops the limit),
or when the service runs as a bare process. `log_process_bound` reads the task limit
the kernel applies to this container and logs it, and logs a WARNING when no bound is
in force (CFG-SBX-11). It never refuses to start: a bare process run, the unit suite
among them, has no container limit by design.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# Where the container's task limit is read, in order: cgroup v2 (Docker mounts the
# container's own cgroup at /sys/fs/cgroup), then cgroup v1's `pids` hierarchy.
TASK_LIMIT_FILES = ("/sys/fs/cgroup/pids.max", "/sys/fs/cgroup/pids/pids.max")

# What `read_task_limit` answers for a file that reads `max` (no limit).
NO_LIMIT = "max"


def read_task_limit(paths: tuple[str, ...] = TASK_LIMIT_FILES) -> tuple[str, int | str] | None:
    """(the file read, its value) for the first of `paths` that reads as a task limit,
    the value a whole number or `NO_LIMIT`; None when none of them does (missing,
    unreadable, or holding anything else)."""
    for path in paths:
        try:
            with open(path, encoding="ascii") as f:
                text = f.read().strip()
        except (OSError, UnicodeDecodeError):
            continue
        if text == NO_LIMIT:
            return path, NO_LIMIT
        if text.isdigit():
            return path, int(text)
    return None


def process_bound_gap(
    task_limit: tuple[str, int | str] | None, *, pids_limit: int, nproc: int
) -> str | None:
    """Why no process bound is in force, or None when one is.

    A bound is in force when `DRIVER_RLIMIT_NPROC` (`nproc`) is set, or when the task
    limit read is a number at or below a positive `EXECUTION_PIDS_LIMIT`
    (`pids_limit`). A number above it is not the compose limit: under the systemd
    cgroup driver a container that compose gave no limit reads systemd's own default
    for a unit, which can be hundreds of thousands. Answers a short reason:
    `unreadable`, `no_limit`, `limit_removed` (`EXECUTION_PIDS_LIMIT` is 0 or below),
    or `above_setting`.
    """
    if nproc > 0:
        return None
    if task_limit is None:
        return "unreadable"
    _path, value = task_limit
    if value == NO_LIMIT:
        return "no_limit"
    if pids_limit <= 0:
        return "limit_removed"
    if value > pids_limit:
        return "above_setting"
    return None


def log_process_bound(
    *, pids_limit: int, nproc: int, paths: tuple[str, ...] = TASK_LIMIT_FILES
) -> str | None:
    """Log the container's task limit at INFO and, when no process bound is in force
    (`process_bound_gap`), one WARNING; return the gap's reason, or None. Called once,
    at startup."""
    task_limit = read_task_limit(paths)
    shown = "unreadable" if task_limit is None else f"{task_limit[1]} ({task_limit[0]})"
    logger.info(
        "Process bound: container task limit %s, EXECUTION_PIDS_LIMIT %d, DRIVER_RLIMIT_NPROC %d",
        shown,
        pids_limit,
        nproc,
        extra={"action": "process_bound"},
    )
    gap = process_bound_gap(task_limit, pids_limit=pids_limit, nproc=nproc)
    if gap is not None:
        logger.warning(
            "No process bound is in force (%s): container task limit %s, "
            "EXECUTION_PIDS_LIMIT %d, DRIVER_RLIMIT_NPROC 0; a driver that starts "
            "processes or threads without stopping is not stopped by a limit",
            gap,
            shown,
            pids_limit,
            extra={"action": "process_bound_missing", "reason": gap},
        )
    return gap
