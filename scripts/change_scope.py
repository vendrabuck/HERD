"""Classify a change as `docs-only` or `full` from the paths it touches.

CI's fast path (`.github/workflows/ci.yml`, through the composite action
`.github/actions/change-scope`) and `make change-scope` both ask this one script.
A change is docs-only when EVERY path it touches is an allowlisted document: a
file that no product build, image, or skipped test suite reads (the proof for
each entry is in docs/specs/DEVELOPMENT.md, "CI, nightly, and CodeQL", and
tests/unit/test_change_scope_wiring.py keeps it true of the tree). Anything else,
and any doubt, is `full`.

Input is the output of `git diff --raw -z -M <base> <head>`: one record per
change, `:<old mode> <new mode> <old blob> <new blob> <status>` then the path
(two paths for a rename or a copy), every field ended by a NUL byte. It is read
from standard input, or produced here with `--base <ref>` (and `--head`, default
`HEAD`), the form `make change-scope BASE=<ref>` uses.

Output is exactly one line on standard output, `docs-only: <why>` or
`full: <why>`, naming the first path that forced a full run or how many paths
matched; paths are printed JSON-quoted, so a newline or a control character in a
path cannot start a second line. The exit status is 0 for either answer and 2 for
a usage error. Standard library only: CI runs it with the runner's own `python3 -I`
before any dependency is installed.

The rules, each failing closed (`full`):

- no record at all (an empty diff, or an unreadable one);
- input that is not UTF-8, a record that does not parse, or input that does not
  end where a record ends;
- more than MAX_RECORDS records;
- a status other than A (added), M (modified), D (deleted), R (renamed), or
  C (copied): T (type change), U, X, and B are full;
- a mode other than a regular non-executable file (100644) on a side that exists
  (000000 is the missing side of an add or a delete), so a symlink (120000), a
  submodule (160000), an executable file (100755), or a mode-only change is full;
- a path, old or new, that is not an allowlisted document.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

DOCS_ONLY = "docs-only"
FULL = "full"

# The directories whose markdown files are documents ("" is the repository root).
# A file is a document when it sits DIRECTLY in one of these (no subdirectory),
# its name matches DOC_NAME, and it is not in NOT_DOCUMENTS. docs/manual/ is not
# here: its pages are copied into the ai-orchestrator image, and it is published as
# the manual and read by frontend, ai-orchestrator, and e2e tests. changelog.d/ holds the
# changelog fragments, which only scripts/changelog_fragments.py reads, and CI runs
# that script only from tests/unit/, which docs-only mode runs too.
DOC_DIRECTORIES = ("", "docs", "docs/design", "docs/specs", "process", "changelog.d")

# A conservative file name: an ASCII letter or digit first, then letters, digits,
# `.`, `_`, or `-`, ending in lower-case `.md`. A space, a newline, a leading dash
# or dot, a non-ASCII letter, or `.MD` / `.Md` is not a document name.
DOC_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.md")

# Markdown files in DOC_DIRECTORIES that a skipped suite reads, so a change to one
# is a full run. docs/ENV_VARS.md: services/auth/tests/test_oidc_settings.py
# requires a row for each OIDC setting.
NOT_DOCUMENTS = frozenset({"docs/ENV_VARS.md"})

REGULAR_FILE = "100644"
MISSING = "000000"
MAX_RECORDS = 1000

_HEADER = re.compile(
    r":([0-7]{6}) ([0-7]{6}) ([0-9a-f]{4,64}) ([0-9a-f]{4,64}) ([AMDRCTUXB])(\d{0,3})"
)


def is_document(path: str) -> bool:
    """Whether `path` (repository-relative, `/`-separated) is an allowlisted document."""
    if path in NOT_DOCUMENTS or path.startswith("/"):
        return False
    directory, _, name = path.rpartition("/")
    return directory in DOC_DIRECTORIES and DOC_NAME.fullmatch(name) is not None


def _quoted(path: str) -> str:
    return json.dumps(path)


def classify_raw(data: bytes) -> tuple[str, str]:
    """(DOCS_ONLY or FULL, reason) for the bytes of `git diff --raw -z -M`."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return FULL, "the diff is not UTF-8"
    if not text:
        return FULL, "no changed paths"
    if not text.endswith("\0"):
        return FULL, "the diff does not end with a NUL byte (truncated or not -z)"
    fields = text[:-1].split("\0")
    records = 0
    index = 0
    while index < len(fields):
        header = _HEADER.fullmatch(fields[index])
        if header is None:
            return FULL, f"unparsable diff record {_quoted(fields[index][:80])}"
        old_mode, new_mode, _, _, status, _ = header.groups()
        path_count = 2 if status in ("R", "C") else 1
        paths = fields[index + 1 : index + 1 + path_count]
        if len(paths) != path_count or any(not p for p in paths):
            return FULL, "a diff record is missing its path"
        index += 1 + path_count
        records += 1
        if records > MAX_RECORDS:
            return FULL, f"more than {MAX_RECORDS} changed paths"
        shown = " to ".join(_quoted(p) for p in paths)
        if status not in ("A", "M", "D", "R", "C"):
            return FULL, f"status {status} on {shown}"
        expected_old = MISSING if status == "A" else REGULAR_FILE
        expected_new = MISSING if status == "D" else REGULAR_FILE
        if old_mode != expected_old or new_mode != expected_new:
            return FULL, f"mode {old_mode} to {new_mode} on {shown}"
        for path in paths:
            if not is_document(path):
                return FULL, f"{_quoted(path)} is not an allowlisted document"
    return DOCS_ONLY, f"all {records} changed paths are allowlisted documents"


def diff_raw(base: str, head: str) -> bytes | None:
    """`git diff --raw -z -M base head` from the current directory, or None on error."""
    try:
        result = subprocess.run(
            ["git", "diff", "--no-color", "--no-relative", "--raw", "-z", "-M", base, head, "--"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    return result.stdout if result.returncode == 0 else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", help="diff from this ref (default: read the diff from stdin)")
    parser.add_argument("--head", default="HEAD", help="to this ref (with --base; default HEAD)")
    args = parser.parse_args(argv)
    if args.base is None:
        mode, reason = classify_raw(sys.stdin.buffer.read())
    elif args.base.startswith("-") or args.head.startswith("-"):
        mode, reason = FULL, "a ref may not start with '-'"
    else:
        data = diff_raw(args.base, args.head)
        if data is None:
            mode, reason = FULL, f"could not diff {_quoted(args.base)} to {_quoted(args.head)}"
        else:
            mode, reason = classify_raw(data)
    print(f"{mode}: {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
