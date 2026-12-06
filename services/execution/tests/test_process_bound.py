"""The startup line that says which process bound is in force (issue #1747, CFG-SBX-11).

`process_bound.log_process_bound` reads the container's cgroup task limit from the
first of its files that reads as one, logs it at INFO, and logs one WARNING when no
bound is in force. The files are written to `tmp_path` and passed in, so every branch
runs on any host.
"""

import logging

import pytest
from app.services import process_bound
from app.services.process_bound import (
    NO_LIMIT,
    TASK_LIMIT_FILES,
    log_process_bound,
    process_bound_gap,
    read_task_limit,
)


def _files(tmp_path, *contents: str | None) -> tuple[str, ...]:
    """One path per entry; None leaves the file missing."""
    paths = []
    for i, text in enumerate(contents):
        path = tmp_path / f"pids-{i}.max"
        if text is not None:
            path.write_text(text)
        paths.append(str(path))
    return tuple(paths)


def test_the_files_read_are_cgroup_v2_then_v1():
    assert TASK_LIMIT_FILES == ("/sys/fs/cgroup/pids.max", "/sys/fs/cgroup/pids/pids.max")


@pytest.mark.parametrize(
    ("contents", "expected_index", "expected_value"),
    [
        (("1024\n", "77\n"), 0, 1024),
        (("max\n", "77\n"), 0, NO_LIMIT),
        ((None, "77\n"), 1, 77),
        (("not a number\n", "max\n"), 1, NO_LIMIT),
        (("", "12"), 1, 12),
        (("-1\n", "12"), 1, 12),
    ],
    ids=["v2-number", "v2-max", "v2-missing", "v2-unreadable-text", "v2-empty", "v2-negative"],
)
def test_the_first_file_that_reads_as_a_limit_wins(
    tmp_path, contents, expected_index, expected_value
):
    paths = _files(tmp_path, *contents)
    assert read_task_limit(paths) == (paths[expected_index], expected_value)


def test_no_file_that_reads_as_a_limit_answers_none(tmp_path):
    assert read_task_limit(_files(tmp_path, None, "garbage", b"\xff".decode("latin-1"))) is None


# (task limit read, EXECUTION_PIDS_LIMIT, DRIVER_RLIMIT_NPROC) to the gap's reason.
GAPS = [
    (None, 1024, 0, "unreadable"),
    (NO_LIMIT, 1024, 0, "no_limit"),
    (309003, 1024, 0, "above_setting"),
    (1025, 1024, 0, "above_setting"),
    (1024, 1024, 0, None),
    (500, 1024, 0, None),
    (1024, 0, 0, "limit_removed"),
    (1024, -1, 0, "limit_removed"),
    (NO_LIMIT, 0, 0, "no_limit"),
    (None, 1024, 64, None),
    (NO_LIMIT, 1024, 64, None),
    (309003, 0, 64, None),
]


@pytest.mark.parametrize(("value", "pids_limit", "nproc", "reason"), GAPS)
def test_a_bound_is_in_force_only_at_or_below_the_setting_or_with_nproc_set(
    value, pids_limit, nproc, reason
):
    task_limit = None if value is None else ("/x/pids.max", value)
    assert process_bound_gap(task_limit, pids_limit=pids_limit, nproc=nproc) == reason


def _records(caplog, level):
    return [r for r in caplog.records if r.name == process_bound.logger.name and r.levelno == level]


@pytest.mark.parametrize(("value", "pids_limit", "nproc", "reason"), GAPS)
def test_the_startup_line_logs_the_limit_and_warns_once_without_a_bound(
    tmp_path, caplog, value, pids_limit, nproc, reason
):
    paths = _files(tmp_path, None if value is None else f"{value}\n")
    with caplog.at_level(logging.INFO, logger=process_bound.logger.name):
        answered = log_process_bound(pids_limit=pids_limit, nproc=nproc, paths=paths)

    assert answered == reason
    infos = _records(caplog, logging.INFO)
    shown = "unreadable" if value is None else f"{value} ({paths[0]})"
    assert [r.getMessage() for r in infos] == [
        f"Process bound: container task limit {shown}, EXECUTION_PIDS_LIMIT {pids_limit}, "
        f"DRIVER_RLIMIT_NPROC {nproc}"
    ]
    warnings = _records(caplog, logging.WARNING)
    if reason is None:
        assert warnings == []
    else:
        assert [r.getMessage() for r in warnings] == [
            f"No process bound is in force ({reason}): container task limit {shown}, "
            f"EXECUTION_PIDS_LIMIT {pids_limit}, DRIVER_RLIMIT_NPROC 0; a driver that "
            "starts processes or threads without stopping is not stopped by a limit"
        ]
        assert warnings[0].reason == reason
