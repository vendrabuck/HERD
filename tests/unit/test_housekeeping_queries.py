"""The housekeeping queries of the operations runbook are the ones a suite runs.

`services/reservations/tests/test_fork_device_set_live_pg.py` runs
`housekeeping_queries.sql`, beside it, on PostgreSQL. A change that touches documents only
runs the tests of this directory and not that suite, so this holds the runbook's three
queries to that file, letter for letter: a query is changed in both. The step ends at the next
heading and prints no other code block.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
QUERIES = REPO_ROOT / "services/reservations/tests/housekeeping_queries.sql"
HEADING = "### Wires of devices a reservation no longer holds\n"


def test_the_runbook_prints_the_queries_the_live_suite_runs():
    _before, section = (REPO_ROOT / "docs/OPERATIONS.md").read_text().split(HEADING)
    step = re.split(r"^#{2,3} ", section, flags=re.M)[0]
    blocks = re.findall(r"^ *(?:```|~~~)(.*?)\n(.*?)^ *(?:```|~~~) *$", step, re.M | re.S)
    assert [language for language, _query in blocks] == ["sql"] * 3, "the step prints three queries"
    printed = "\n".join(query for _language, query in blocks)
    assert printed == QUERIES.read_text(), f"change a query in the runbook and in {QUERIES.name}"
