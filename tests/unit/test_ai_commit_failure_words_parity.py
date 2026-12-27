"""Static pin: the commit dialog knows a refusal that left the topology by the words
ai-orchestrator writes (issue #2322, AI-COMMIT-13, AI-UI-7).

ai-orchestrator adds `TOPOLOGY_LEFT_TEXT` (services/ai-orchestrator/app/services/committer.py)
to a refusal whose rollback did not delete the new topology. A plain refusal is one string,
so the dialog looks for `TOPOLOGY_LEFT_WORDS` (frontend/src/lib/aiCommitFailure.ts) in it to
keep the toast until it is dismissed. Words that differ would let the toast end after four
seconds with the topology's name in it. The statement comes last, so the whole text must also
fit in what the frontend shows of a string: ai-orchestrator cuts the reason to
`SENTENCE_MAX_LENGTH` less the statement, and the frontend cuts a string at
`STRING_DETAIL_MAX_LENGTH` (frontend/src/lib/errors.ts).

Limit: this compares constants. That each is applied is for the tests AI-COMMIT-13 and
AI-UI-7 name. No service package is imported; the Python constants are read with `ast` and
the TypeScript ones with a regular expression.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICES = REPO_ROOT / "services/ai-orchestrator/app/services"
FRONTEND = REPO_ROOT / "frontend/src/lib"


def _python(path: Path, name: str):
    for stmt in ast.parse(path.read_text()).body:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in stmt.targets
        ):
            return ast.literal_eval(stmt.value)
    raise AssertionError(f"{name} not found in {path}")


def _typescript(path: Path, name: str):
    match = re.search(rf"^export const {name} = (.+);$", path.read_text(), re.M)
    assert match, f"{name} not found in {path}"
    return ast.literal_eval(match.group(1))


def test_the_dialog_looks_for_words_the_statement_holds():
    words = _typescript(FRONTEND / "aiCommitFailure.ts", "TOPOLOGY_LEFT_WORDS")
    statement = _python(SERVICES / "committer.py", "TOPOLOGY_LEFT_TEXT")
    assert len(words.split()) > 5, "too few words to tell the statement from another sentence"
    assert statement.count(words) == 1
    assert "{name}" in statement and "{" not in words


def test_a_refusal_with_its_statement_fits_in_what_the_dialog_shows():
    assert _python(SERVICES / "refusal_text.py", "SENTENCE_MAX_LENGTH") <= _typescript(
        FRONTEND / "errors.ts", "STRING_DETAIL_MAX_LENGTH"
    )
