"""Check that every open bug carries exactly one priority label, and nothing else does.

The rule (docs/specs/DEVELOPMENT.md, "Issue triage and bug priority"): an open issue
labelled `bug` carries exactly one of the labels `P0`, `P1`, `P2`, `P3`, `P4`, and an
open issue without `bug` carries none of them. `.github/workflows/issue-triage.yml`
runs this script once a day and on label changes, over the list
`gh issue list --state open --json number,title,labels` prints; that listing holds
open issues only, never pull requests, so this script judges every entry it is given.

`violations` is the pure check: it takes the parsed list and returns one Violation
per issue that breaks a rule, in input order. The rules, by name:

- MISSING_PRIORITY: `bug` with no priority label;
- SEVERAL_PRIORITIES: `bug` with two or more priority labels;
- PRIORITY_WITHOUT_BUG: no `bug`, and one or more priority labels.

Labels match by NAME, exactly and case-sensitively: `Bug`, `bugs`, `p1`, `P1 ` (with a
space), `P01`, `P10`, `P5`, and `priority:P1` are other labels, neither `bug` nor a
priority. A label is an object with a string `name` (the other keys gh prints, `id`,
`description`, `color`, are ignored); a bare string is malformed input, since gh never
prints one and accepting it would widen what the check trusts.

Malformed input never reads as "no violations". `main` refuses input that is not
UTF-8, not JSON, nested too deeply for the parser, or holding a number too long to
convert; `read_issues` refuses, with `InputError`: a top-level value that is not a
list; an entry that is not an object; an entry whose `number` is not a positive
integer (a boolean is not one), whose `title` is not a string, or whose `labels` is
missing or not a list; a label that is not an object with a string `name`; a label
name repeated on one issue; and an issue number listed twice. With `--limit N` (the
`--limit` the listing was made with) a list of N or more entries is refused too: gh
stops at the limit, so a list that reached it may be cut short, and the issues past
the cut would go unchecked.

`main` reads the JSON from the file named on the command line, or from standard input
when there is none (or it is `-`), and prints one line per violation,
`#<number> "<title>": <the rule broken, in words>`, with the title JSON-quoted (ASCII
escapes) so nothing in it can start a line of its own (a line that starts with `::` is
a workflow command on a GitHub runner); then one closing count line. When
`GITHUB_STEP_SUMMARY` names a file it appends the same result there as a markdown
table. A title is text there, never markup: its control characters (C0, DEL, C1) and
line and paragraph separators (U+2028, U+2029) become spaces, and then every ASCII
punctuation character is backslash-escaped, which GitHub flavored Markdown reads as
that character literally (so no `<` opens HTML, no `&` starts an entity, no `[` or
`!` starts a link or an image, no backtick starts a code span, and no `|` ends the
cell). Exit status: 0 for no violation, 1 for one or more, 2 when it cannot give a
verdict (anything refused above, a file that cannot be opened, a usage error, a step
summary that cannot be written, which wins over a 1, or any other exception), with
the reason on standard error.
Standard library only: the workflow runs it with the runner's own `python3 -I`, with
nothing installed.
"""

from __future__ import annotations

import argparse
import json
import os
import string
import sys
from typing import NamedTuple

BUG = "bug"
PRIORITY_LABELS = ("P0", "P1", "P2", "P3", "P4")

MISSING_PRIORITY = "missing-priority"
SEVERAL_PRIORITIES = "several-priorities"
PRIORITY_WITHOUT_BUG = "priority-without-bug"

RULE_TEXT = {
    MISSING_PRIORITY: "labelled bug with no priority label; it needs exactly one of {}",
    SEVERAL_PRIORITIES: "labelled bug with {} priority labels ({}); it needs exactly one",
    PRIORITY_WITHOUT_BUG: "carries {} but not bug; an issue that is not a defect carries no "
    "priority label",
}

EXIT_CLEAN = 0
EXIT_VIOLATIONS = 1
EXIT_UNREADABLE = 2


class InputError(ValueError):
    """The issue list cannot be read as gh's `--json number,title,labels` output."""


class Issue(NamedTuple):
    number: int
    title: str
    labels: tuple[str, ...]


class Violation(NamedTuple):
    number: int
    title: str
    rule: str
    priorities: tuple[str, ...]

    def text(self) -> str:
        """The rule this issue breaks, in words."""
        if self.rule == MISSING_PRIORITY:
            return RULE_TEXT[MISSING_PRIORITY].format(", ".join(PRIORITY_LABELS))
        listed = ", ".join(self.priorities)
        if self.rule == SEVERAL_PRIORITIES:
            return RULE_TEXT[SEVERAL_PRIORITIES].format(len(self.priorities), listed)
        return RULE_TEXT[PRIORITY_WITHOUT_BUG].format(listed)


def _label_name(label: object, number: int) -> str:
    if not isinstance(label, dict):
        raise InputError(f"issue #{number}: a label is {type(label).__name__}, not an object")
    name = label.get("name")
    if not isinstance(name, str):
        raise InputError(f"issue #{number}: a label has no string name")
    return name


def read_issues(data: object, limit: int | None = None) -> list[Issue]:
    """The issues in `data` (parsed JSON), or InputError when it is not gh's shape."""
    if not isinstance(data, list):
        raise InputError(f"the issue list is {type(data).__name__}, not a list")
    if limit is not None and len(data) >= limit:
        raise InputError(
            f"the list holds {len(data)} issues, at or over the listing's limit of {limit}, "
            "so it may be cut short; raise the limit"
        )
    issues = []
    seen = set()
    for index, entry in enumerate(data):
        if not isinstance(entry, dict):
            raise InputError(f"entry {index} is {type(entry).__name__}, not an object")
        number = entry.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise InputError(f"entry {index} has no positive integer number")
        if number in seen:
            raise InputError(f"issue #{number} is listed twice")
        seen.add(number)
        title = entry.get("title")
        if not isinstance(title, str):
            raise InputError(f"issue #{number} has no string title")
        labels = entry.get("labels")
        if not isinstance(labels, list):
            raise InputError(f"issue #{number} has no labels list")
        names = tuple(_label_name(label, number) for label in labels)
        if len(set(names)) != len(names):
            raise InputError(f"issue #{number} lists a label twice")
        issues.append(Issue(number, title, names))
    return issues


def violations(data: object, limit: int | None = None) -> list[Violation]:
    """Every issue in `data` that breaks a rule, in input order (InputError on bad input)."""
    found = []
    for issue in read_issues(data, limit):
        priorities = tuple(name for name in issue.labels if name in PRIORITY_LABELS)
        if BUG in issue.labels:
            if not priorities:
                rule = MISSING_PRIORITY
            elif len(priorities) > 1:
                rule = SEVERAL_PRIORITIES
            else:
                continue
        elif priorities:
            rule = PRIORITY_WITHOUT_BUG
        else:
            continue
        found.append(Violation(issue.number, issue.title, rule, priorities))
    return found


def _counted(n: int) -> str:
    return f"{n} violation" if n == 1 else f"{n} violations"


def _cell(text: str) -> str:
    """`text` as literal text in one markdown table cell: control characters and line
    and paragraph separators become spaces, then every ASCII punctuation character is
    backslash-escaped."""
    out = []
    for c in text:
        if ord(c) < 32 or 127 <= ord(c) < 160 or c in "\u2028\u2029":
            out.append(" ")
        elif c in string.punctuation:
            out.append("\\" + c)
        else:
            out.append(c)
    return "".join(out)


def summary_markdown(found: list[Violation] | None, count: int, error: str = "") -> str:
    """The step summary: the violations as a table, or the reason the list was unreadable."""
    heading = "### Bug priority labels\n\n"
    if found is None:
        return heading + f"The issue list could not be read: {_cell(error)}\n"
    if not found:
        return heading + f"No violations among {count} open issues.\n"
    rows = [
        f"{_counted(len(found))} among {count} open issues.",
        "",
        "| Issue | Title | Rule broken |",
        "|---|---|---|",
    ]
    rows += [f"| #{v.number} | {_cell(v.title)} | {v.text()} |" for v in found]
    return heading + "\n".join(rows) + "\n"


def _read_input(path: str | None) -> bytes:
    if path is None or path == "-":
        return sys.stdin.buffer.read()
    with open(path, "rb") as handle:
        return handle.read()


def _write_summary(text: str) -> str | None:
    """Append `text` to the step summary when one is named; the error text, if any."""
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return None
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text)
    except OSError as exc:
        return f"cannot write the step summary: {exc.strerror or exc}"
    return None


def _positive(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"{value!r} is not a positive integer")
    return number


def main(argv: list[str] | None = None) -> int:
    """`run`, with any exception that is not a verdict turned into exit 2: an uncaught
    exception would exit 1, the status that means violations were found."""
    try:
        return run(argv)
    except Exception as exc:
        print(f"error: the check failed: {type(exc).__name__}", file=sys.stderr)
        return EXIT_UNREADABLE


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("path", nargs="?", help="the JSON file (default: standard input)")
    parser.add_argument(
        "--limit",
        type=_positive,
        default=None,
        help="the --limit the listing used; a list that reaches it is refused",
    )
    args = parser.parse_args(argv)
    try:
        raw = _read_input(args.path)
        try:
            data = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError:
            raise InputError("the input is not UTF-8") from None
        except json.JSONDecodeError as exc:
            raise InputError(f"the input is not JSON ({exc.msg})") from None
        except RecursionError:
            raise InputError("the input is nested too deeply to read") from None
        except ValueError:
            raise InputError("the input holds a number too long to read") from None
        found = violations(data, args.limit)
    except (InputError, OSError) as exc:
        reason = str(exc) if isinstance(exc, InputError) else f"cannot read the input: {exc}"
        print(f"error: {reason}", file=sys.stderr)
        _write_summary(summary_markdown(None, 0, reason))
        return EXIT_UNREADABLE
    for violation in found:
        print(f"#{violation.number} {json.dumps(violation.title)}: {violation.text()}")
    if found:
        print(f"{_counted(len(found))} among {len(data)} open issues")
    else:
        print(f"no violations among {len(data)} open issues")
    problem = _write_summary(summary_markdown(found, len(data)))
    if problem is not None:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNREADABLE
    return EXIT_VIOLATIONS if found else EXIT_CLEAN


if __name__ == "__main__":
    sys.exit(main())
