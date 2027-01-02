"""The load test's device plan run judges itself (issues #2592, #2608, and #2622).

`tests/load/locustfile.py`'s `DevicePlanner` is in no other run: it is abstract unless its
selector is set, which `make test-load-device-plans` does. That run has no p95 budgets, so
`device_plans_problem` judges the quota reads beside slow drafts, the confirm of 50 devices,
the draft and the confirm of a table of 500, the device lists beside each, the list of 100
such plans, the plan and the confirm of a new template, and the confirm of one with 50 and with
500 devices on it. Importing locust patches the
standard library with gevent, so the locustfile is loaded in a child interpreter, as
`test_load_p95_budgets.py` does.
Limits: nothing is sent, and what a stack answers is not checked here.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
LOAD_DIR = REPO / "tests" / "load"

_CHILD = textwrap.dedent(
    """
    import importlib.util, json, sys

    sys.path.insert(0, sys.argv[1])
    import locust  # patches the standard library before the locustfile imports ssl
    from locust.stats import RequestStats
    module_spec = importlib.util.spec_from_file_location("locustfile", sys.argv[2])
    locustfile = importlib.util.module_from_spec(module_spec)
    sys.modules["locustfile"] = locustfile
    module_spec.loader.exec_module(locustfile)

    limits = locustfile.DEVICE_PLAN_LIMITS_MS

    def judged(drafts=locustfile.SLOW_DRAFTS_AT_ONCE, **times):
        stats = RequestStats()
        for _ in range(drafts):
            stats.log_request("POST", locustfile.SLOW_DRAFT_ROW, 3000, 1)
        for (method, row), limit in limits.items():
            for ms in times.get("slow" if row == times.get("row") else "fine", [limit] * 20):
                stats.log_request(method, row, ms, 1)
        return locustfile.device_plans_problem(stats)

    print(json.dumps({
        "abstract": locustfile.DevicePlanner.abstract,
        "more_than_the_pool": locustfile.SLOW_DRAFTS_AT_ONCE > 15,
        "limit_under_a_draft":
            limits["GET", locustfile.BESIDE_DRAFTS_ROW] < 1000 * locustfile.SLOW_DRAFT_SECONDS,
        "at_the_limits": judged(),
        "too_few_drafts": judged(drafts=locustfile.SLOW_DRAFTS_AT_ONCE - 1),
        "rows": [row for _, row in limits],
        "slow": [judged(row=row, slow=[90000] * 20) for _, row in limits],
        "missing": [judged(row=row, slow=[]) for _, row in limits],
    }))
    """
)


def _child(selected: bool) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "HERD_LOAD_DEVICE_PLANS"}
    if selected:
        env["HERD_LOAD_DEVICE_PLANS"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", _CHILD, str(LOAD_DIR), str(LOAD_DIR / "locustfile.py")],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


@pytest.mark.parametrize("selected", [True, False])
def test_the_device_planner_runs_only_when_it_is_selected(selected):
    assert _child(selected)["abstract"] is not selected


def test_the_run_is_judged_by_each_of_its_rows():
    answers = _child(True)
    assert answers["more_than_the_pool"] and answers["limit_under_a_draft"]
    assert answers["at_the_limits"] is None
    assert answers["too_few_drafts"].endswith("none judged")
    assert len(answers["rows"]) == 14
    for row, slow, missing in zip(
        answers["rows"], answers["slow"], answers["missing"], strict=True
    ):
        assert slow.startswith(f"{row}: p95 90000 ms over 20 requests")
        assert missing == f"{row}: no request, none judged"


def test_the_make_target_selects_the_user_and_names_no_other():
    recipe = (REPO / "Makefile").read_text().split("\ntest-load-device-plans:", 1)[1]
    recipe = recipe.split("\n\n", 1)[0]
    assert "HERD_LOAD_DEVICE_PLANS=1 uv run locust -f locustfile.py DevicePlanner " in recipe
    assert "--p95-budgets" not in recipe
