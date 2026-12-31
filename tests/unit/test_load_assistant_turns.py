"""The load test's assistant turn run judges itself (issue #2557).

`tests/load/locustfile.py`'s `AssistantCrowd` is in no other run: it is abstract unless its
selector is set, which `make test-load-assistant-turns` does. That run has no p95 budgets,
so `assistant_turns_problem` judges the quota reads beside slow turns. Importing locust
patches the standard library with gevent, so the locustfile is loaded in a child
interpreter, as `test_load_p95_budgets.py` does. Limits: nothing is sent, and what a stack
answers is not checked here.
"""

import json
import os
import re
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

    def judged(turns=locustfile.SLOW_TURNS_AT_ONCE, reads=20, slowest=None):
        stats = RequestStats()
        for _ in range(turns):
            stats.log_request("POST", locustfile.SLOW_TURN_ROW, 5000, 1)
        for n in range(reads):
            ms = 4 if n else slowest or locustfile.BESIDE_TURNS_MAX_MS
            stats.log_request("GET", locustfile.BESIDE_TURNS_ROW, ms, 1)
        return locustfile.assistant_turns_problem(stats)

    print(json.dumps({
        "abstract": locustfile.AssistantCrowd.abstract,
        "at_once": locustfile.SLOW_TURNS_AT_ONCE,
        "per_person": locustfile.TURNS_PER_PERSON,
        "limit_under_a_turn":
            locustfile.BESIDE_TURNS_MAX_MS < 1000 * locustfile.SLOW_TURN_SECONDS,
        "at_the_limit": judged(),
        "one_waited": judged(slowest=5000, reads=200),
        "too_few_turns": judged(turns=locustfile.SLOW_TURNS_AT_ONCE - 1),
        "no_reads": judged(reads=0),
    }))
    """
)


def _child(selected: bool) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "HERD_LOAD_ASSISTANT_TURNS"}
    if selected:
        env["HERD_LOAD_ASSISTANT_TURNS"] = "1"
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
def test_the_crowd_runs_only_when_it_is_selected(selected):
    assert _child(selected)["abstract"] is not selected


def test_the_run_is_judged_by_the_reads_beside_its_turns():
    answers = _child(True)
    assert answers["at_once"] > 15 and answers["limit_under_a_turn"]
    assert answers["at_the_limit"] is None
    assert "slowest 5000 ms of 200 requests" in answers["one_waited"]
    assert answers["too_few_turns"].endswith("none judged")
    assert answers["no_reads"].endswith("none judged")


def test_no_person_asks_more_at_once_than_the_service_lets_one_ask():
    """A question over the service's bound is refused, and would fail the run (AI-STREAM-9)."""
    route = REPO / "services/ai-orchestrator/app/routes/reservation_assistant.py"
    (bound,) = re.findall(r"^TURNS_PER_PERSON = (\d+)$", route.read_text(), re.MULTILINE)
    assert _child(True)["per_person"] == int(bound)


def test_the_make_target_selects_the_user_and_names_no_other():
    recipe = (REPO / "Makefile").read_text().split("\ntest-load-assistant-turns:", 1)[1]
    recipe = recipe.split("\n\n", 1)[0]
    assert "HERD_LOAD_ASSISTANT_TURNS=1 uv run locust -f locustfile.py AssistantCrowd " in recipe
    assert "--p95-budgets" not in recipe
