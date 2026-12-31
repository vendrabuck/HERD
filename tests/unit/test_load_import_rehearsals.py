"""The load test's import rehearsal run judges itself (issue #2610).

`tests/load/locustfile.py`'s `ImportRehearser` is in no other run: it is abstract unless its
selector is set, which `make test-load-import-rehearsals` does. That run has no p95 budgets,
so `import_rehearsals_problem` judges the rehearsal of 50 devices and the device lists
beside it. Importing locust patches the standard library with gevent, so the locustfile is
loaded in a child interpreter, as `test_load_p95_budgets.py` does. Limits: nothing is sent,
and what a stack answers is not checked here.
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
SELECTOR = "HERD_LOAD_IMPORT_REHEARSALS"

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

    limits = locustfile.IMPORT_REHEARSAL_LIMITS_MS

    def judged(changed=None, times=()):
        stats = RequestStats()
        for (method, row), limit in limits.items():
            for ms in times if row == changed else [limit] * 20:
                stats.log_request(method, row, ms, 1)
        return locustfile.import_rehearsals_problem(stats)

    print(json.dumps({
        "abstract": locustfile.ImportRehearser.abstract,
        "at_the_limits": judged(),
        "rows": [row for _, row in limits],
        "slow": [judged(row, [9000] * 20) for _, row in limits],
        "missing": [judged(row) for _, row in limits],
    }))
    """
)


def _child(selected: bool) -> dict:
    env = {k: v for k, v in os.environ.items() if k != SELECTOR}
    if selected:
        env[SELECTOR] = "1"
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
def test_the_import_rehearser_runs_only_when_it_is_selected(selected):
    assert _child(selected)["abstract"] is not selected


def test_the_run_is_judged_by_both_of_its_rows():
    answers = _child(True)
    assert answers["at_the_limits"] is None
    assert len(answers["rows"]) == 2
    for row, slow, missing in zip(
        answers["rows"], answers["slow"], answers["missing"], strict=True
    ):
        assert slow.startswith(f"{row}: p95 9000 ms over 20 requests")
        assert missing == f"{row}: no request, none judged"


def test_the_make_target_selects_the_user_and_names_no_other():
    recipe = (REPO / "Makefile").read_text().split("\ntest-load-import-rehearsals:", 1)[1]
    recipe = recipe.split("\n\n", 1)[0]
    assert f"{SELECTOR}=1 uv run locust -f locustfile.py ImportRehearser " in recipe
    assert "--p95-budgets" not in recipe
