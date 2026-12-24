"""The load test's slow-driver run judges itself (issue #2386).

`tests/load/locustfile.py`'s `SlowDriverCaller` is in no other run: it is abstract unless
its selector is set, which `make test-load-slow-drivers` does. That run has no p95 budgets,
so `slow_drivers_problem` decides whether the run list waited beside the slow calls.
Importing locust patches the standard library with gevent, so the locustfile is loaded in a
child interpreter, as `test_load_p95_budgets.py` does. Limits: nothing is sent, and what a
stack answers is not checked here.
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

    limit = locustfile.BESIDE_SLOW_CALLS_P95_MS
    enough = locustfile.SLOW_CALLS_AT_ONCE

    def judged(calls, lists):
        stats = RequestStats()
        for _ in range(calls):
            stats.log_request("POST", locustfile.SLOW_CALL_ROW, 2000, 1)
        for ms in lists:
            stats.log_request("GET", locustfile.BESIDE_SLOW_CALLS_ROW, ms, 1)
        return locustfile.slow_drivers_problem(stats)

    print(json.dumps({
        "abstract": locustfile.SlowDriverCaller.abstract,
        "more_than_the_pool": enough > 15,
        "limit_under_a_call": limit < 1000 * locustfile.SLOW_CALL_SECONDS,
        "fast": judged(enough, [20] * 100),
        "one_slow_in_a_hundred": judged(enough, [20] * 99 + [limit * 3]),
        "at_the_limit": judged(enough, [limit] * 100),
        "slow": judged(enough, [20] * 90 + [limit * 3] * 10),
        "too_few_calls": judged(enough - 1, [20] * 100),
        "no_list": judged(enough, []),
    }))
    """
)


def _child(selected: bool) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "HERD_LOAD_SLOW_DRIVERS"}
    if selected:
        env["HERD_LOAD_SLOW_DRIVERS"] = "1"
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
def test_the_slow_driver_user_runs_only_when_it_is_selected(selected):
    assert _child(selected)["abstract"] is not selected


def test_the_slow_driver_run_is_judged_by_the_run_list_beside_the_calls():
    answers = _child(True)
    assert answers["more_than_the_pool"] and answers["limit_under_a_call"]
    for fine in ("fast", "one_slow_in_a_hundred", "at_the_limit"):
        assert answers[fine] is None, fine
    assert "p95 3000 ms over 100 requests, limit 1000 ms" in answers["slow"]
    for unjudged in ("too_few_calls", "no_list"):
        assert answers[unjudged].endswith("none judged"), unjudged


def test_the_make_target_selects_the_user_and_names_no_other():
    recipe = (REPO / "Makefile").read_text().split("\ntest-load-slow-drivers:", 1)[1]
    recipe = recipe.split("\n\n", 1)[0]
    assert "HERD_LOAD_SLOW_DRIVERS=1 uv run locust -f locustfile.py SlowDriverCaller " in recipe
    assert "--p95-budgets" not in recipe
