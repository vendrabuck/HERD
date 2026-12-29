"""The housekeeping queries of the operations runbook are the ones a suite runs.

`services/reservations/tests/test_fork_device_set_live_pg.py` runs
`housekeeping_queries.sql`, beside it, on PostgreSQL. A change that touches documents only
runs the tests of this directory and not that suite, so this holds the runbook's three
queries to that file, letter for letter: a query is changed in both.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
QUERIES = REPO_ROOT / "services/reservations/tests/housekeeping_queries.sql"
HEADING = "### Wires of devices a reservation no longer holds\n"


def test_the_runbook_prints_the_queries_the_live_suite_runs():
    _before, section = (REPO_ROOT / "docs/OPERATIONS.md").read_text().split(HEADING)
    printed = re.findall(r"^```sql\n(.*?)^```$", section.split("\n## ")[0], re.M | re.S)
    assert len(printed) == 3
    assert "\n".join(printed) == QUERIES.read_text()
