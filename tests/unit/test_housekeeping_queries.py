"""The housekeeping queries of the operations runbook are the ones a suite runs.

`services/reservations/tests/test_fork_device_set_live_pg.py` runs
`housekeeping_queries.sql`, beside it, on PostgreSQL, and
`tests/integration/test_owed_release_live.py` runs `devices_left_reserved.sql`, beside it, on
a stack. A change that touches documents only runs the tests of this directory and neither of
those, so this holds the runbook's queries to those files, letter for letter: a query is
changed in both. A step ends at the next heading and prints no other code block.
"""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
STEPS = {
    "Wires of devices a reservation no longer holds": (
        3,
        "services/reservations/tests/housekeeping_queries.sql",
    ),
    "Devices left RESERVED with no reservation": (
        1,
        "tests/integration/devices_left_reserved.sql",
    ),
}


@pytest.mark.parametrize("heading", STEPS)
def test_the_runbook_prints_the_queries_the_suites_run(heading):
    count, file = STEPS[heading]
    runbook = (REPO_ROOT / "docs/OPERATIONS.md").read_text()
    _before, section = runbook.split(f"### {heading}\n")
    step = re.split(r"^#{2,3} ", section, flags=re.M)[0]
    blocks = re.findall(r"^ *(?:```|~~~)(.*?)\n(.*?)^ *(?:```|~~~) *$", step, re.M | re.S)
    assert [language for language, _query in blocks] == ["sql"] * count
    printed = "\n".join(query for _language, query in blocks)
    assert printed == (REPO_ROOT / file).read_text(), f"change it in the runbook and in {file}"
