"""The housekeeping queries of the operations runbook are the ones a suite runs.

Three steps of the runbook print queries that a suite runs from a file:
`services/reservations/tests/test_fork_device_set_live_pg.py` runs `housekeeping_queries.sql`
and `services/execution/tests/test_allocation_held_while_removal_owed_live_pg.py` runs
`left_definitions.sql`, each beside it, on PostgreSQL, and
`tests/integration/test_owed_release_live.py` runs `devices_left_reserved.sql`, beside it, on a
stack. A change that touches documents only runs the tests of this directory and not those
suites, so this holds each step's queries to its file, letter for letter: a query is changed in
both. A step ends at the next heading and prints no other code block.
"""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
STEPS = {
    "Wires of devices a reservation no longer holds": (
        "services/reservations/tests/housekeeping_queries.sql",
        3,
    ),
    "VLANs that stay defined on a switch": ("services/execution/tests/left_definitions.sql", 1),
    "Devices left RESERVED with no reservation": (
        "tests/integration/devices_left_reserved.sql",
        1,
    ),
}


@pytest.mark.parametrize("heading", STEPS)
def test_the_runbook_prints_the_queries_the_suites_run(heading):
    name, count = STEPS[heading]
    queries = REPO_ROOT / name
    _before, section = (REPO_ROOT / "docs/OPERATIONS.md").read_text().split(f"### {heading}\n")
    step = re.split(r"^#{2,3} ", section, flags=re.M)[0]
    blocks = re.findall(r"^ *(?:```|~~~)(.*?)\n(.*?)^ *(?:```|~~~) *$", step, re.M | re.S)
    assert [language for language, _query in blocks] == ["sql"] * count, f"{count} queries"
    printed = "\n".join(query for _language, query in blocks)
    assert printed == queries.read_text(), f"change a query in the runbook and in {queries.name}"
