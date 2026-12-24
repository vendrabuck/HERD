"""Static pin: the browser's CSV quote rule is the backend's (issues #910, #2377).

The Reporting page builds one CSV in the browser, so `frontend/src/lib/csvSafety.ts`
holds a copy of the rule of `herd_common.csv_safety.csv_safe_cell`. This reads the
copy's one regular expression out of the source as text and applies it with `re`, whose
reading of this expression is the browser's (an anchor, two repeated characters, and a
character class), to every text of up to five characters over an apostrophe, a space,
every trigger, a line feed, a no-break space, and a plain character. It does not run the
TypeScript: that the copy prefixes one apostrophe when the expression matches is pinned
by `frontend/src/test/lib/csvSafety.test.ts`.
"""

import itertools
import re
from pathlib import Path

from herd_common.csv_safety import csv_safe_cell

SOURCE = Path(__file__).resolve().parents[2] / "frontend/src/lib/csvSafety.ts"


def test_the_browser_quotes_exactly_the_texts_the_backend_quotes():
    found = re.findall(r"^const CSV_FORMULA_TRIGGER = /(.+)/;$", SOURCE.read_text(), re.M)
    assert len(found) == 1, f"{SOURCE} does not hold the one expression this test reads"
    quotes = re.compile(found[0])
    texts = (
        "".join(t) for n in range(6) for t in itertools.product("' =+-@\t\r\n\u00a0x", repeat=n)
    )
    differ = [t for t in texts if bool(quotes.search(t)) != (csv_safe_cell(t) != t)]
    assert differ[:5] == []
