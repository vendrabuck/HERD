"""The bug priority label check: scripts/check_bug_priority_labels.py.

The rule (docs/specs/DEVELOPMENT.md, "Issue triage and bug priority"): every open
issue labelled `bug` carries exactly one of `P0` to `P4`, and an open issue without
`bug` carries none. `.github/workflows/issue-triage.yml` runs the script over the
list gh prints; tests/unit/test_issue_triage_wiring.py pins that workflow. The script
lives under scripts/, not inside a package, so it is loaded by path.

What this pins:

- The pure check (`violations`) over the enumerated space: `bug` present or absent,
  times 0, 1, 2 (every pair), or all 5 priority labels (every single one for 1),
  times other labels present or absent, times the label order (as given, reversed);
  the expected rule for each cell comes from the EXPECTED table, written out from
  the rule above. Every cell in one list as well, so every violation is reported in
  input order, not only the first.
- The closed world: near-miss names (case, white space, digits past 4, a leading
  zero, a prefix, a full-width digit) are neither `bug` nor a priority.
- The input shape: a label is an object with a string `name`, other keys ignored; a
  bare string label, and every other malformed shape `read_issues` lists, is
  refused with InputError, and `main` exits 2 on it with nothing on standard output,
  even when an earlier entry breaks a rule. So does input nested too deeply for the
  parser or holding a 5000-digit number, each with its reason, and any other
  exception (exit 2, never the 1 that means violations). A list that reaches
  `--limit` exits 2.
- `main`: the exact output lines and wording of each rule, exit 0 and 1, the step
  summary table, a title in it shown as literal text (every ASCII punctuation
  character escaped, control characters including C1 replaced), the unreadable
  summary, a step summary that cannot be written (exit 2), a file argument, and a
  missing file (exit 2).
- Functional: the script run as the workflow runs it (`python3 -I`, a file argument,
  `--limit`) in a child process, standard input and `-`, a missing file, a cut list.
- Wiring: the script is in the Makefile's ROOT_PY and in both ruff steps of ci.yml.

Limits: gh's real output shape is not fetched here (the sample is the shape
`gh issue list --json number,title,labels` printed on 2026-12-07); the workflow's own
run is not exercised; that GitHub renders a backslash-escaped character literally is
the GitHub flavored Markdown spec's rule, not checked against GitHub's renderer.
"""

from __future__ import annotations

import importlib.util
import io
import itertools
import json
import re
import string
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_bug_priority_labels.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_bug_priority_labels", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cbl = _load()

PRIORITIES = ("P0", "P1", "P2", "P3", "P4")
OTHERS = ("enhancement", "area:inventory", "documentation")

MISSING = "missing-priority"
SEVERAL = "several-priorities"
WITHOUT_BUG = "priority-without-bug"

# (bug present, number of priority labels): the rule broken, or None. Written out
# from the rule, not computed.
EXPECTED = {
    (True, 0): MISSING,
    (True, 1): None,
    (True, 2): SEVERAL,
    (True, 5): SEVERAL,
    (False, 0): None,
    (False, 1): WITHOUT_BUG,
    (False, 2): WITHOUT_BUG,
    (False, 5): WITHOUT_BUG,
}

PRIORITY_SETS = (
    [()] + [(p,) for p in PRIORITIES] + list(itertools.combinations(PRIORITIES, 2)) + [PRIORITIES]
)


def _label(name: str) -> dict:
    # The shape gh prints for each label.
    return {"id": "LA_kwDOexample", "name": name, "description": "", "color": "ededed"}


def _issue(number: int, labels, title: str | None = None) -> dict:
    return {
        "labels": [_label(n) for n in labels],
        "number": number,
        "title": title if title is not None else f"issue {number}",
    }


def _cases():
    """(id, bug, priorities, others, reversed, label names) for every cell of the space."""
    for bug, priorities, others, backwards in itertools.product(
        (True, False), PRIORITY_SETS, (True, False), (False, True)
    ):
        names = list(OTHERS if others else ()) + list(priorities) + (["bug"] if bug else [])
        if backwards:
            names.reverse()
        case_id = (
            f"{'bug' if bug else 'nobug'}-{'+'.join(priorities) or 'none'}"
            f"-{'others' if others else 'alone'}-{'rev' if backwards else 'fwd'}"
        )
        yield case_id, bug, priorities, names


CASES = list(_cases())


# --- The pure check over the space --------------------------------------------------


@pytest.mark.parametrize(
    ("bug", "priorities", "names"), [c[1:] for c in CASES], ids=[c[0] for c in CASES]
)
def test_each_cell_of_the_space_breaks_the_expected_rule(bug, priorities, names):
    found = cbl.violations([_issue(7, names)])
    expected = EXPECTED[(bug, len(priorities))]
    if expected is None:
        assert found == []
    else:
        assert len(found) == 1
        assert (found[0].number, found[0].title, found[0].rule) == (7, "issue 7", expected)
        assert sorted(found[0].priorities) == sorted(priorities)


def test_every_violation_is_reported_in_input_order():
    data = [_issue(1000 + i, names) for i, (_id, _bug, _p, names) in enumerate(CASES)]
    found = cbl.violations(data)
    expected = [
        (1000 + i, EXPECTED[(bug, len(priorities))])
        for i, (_id, bug, priorities, _names) in enumerate(CASES)
        if EXPECTED[(bug, len(priorities))] is not None
    ]
    assert [(v.number, v.rule) for v in found] == expected
    assert len(expected) > len(CASES) // 2


def test_an_empty_list_has_no_violations():
    assert cbl.violations([]) == []


def test_the_label_names_are_the_closed_set():
    assert cbl.BUG == "bug"
    assert cbl.PRIORITY_LABELS == PRIORITIES


NEAR_PRIORITIES = [
    "p0",
    "p1",
    "p4",
    "P5",
    "P10",
    "P01",
    "P1 ",
    " P1",
    "P 1",
    "P-1",
    "priority:P1",
    "P1-high",
    "PP1",
    "Priority 1",
    "P\uff11",
]
NEAR_BUGS = ["Bug", "BUG", "bugs", "bug ", " bug", "type:bug", "bug-report", "b\u0443g"]


@pytest.mark.parametrize("name", NEAR_PRIORITIES)
def test_a_near_miss_priority_is_not_a_priority(name):
    found = cbl.violations([_issue(1, ["bug", name]), _issue(2, [name])])
    assert [(v.number, v.rule) for v in found] == [(1, MISSING)]
    found = cbl.violations([_issue(3, ["bug", "P2", name])])
    assert found == []


@pytest.mark.parametrize("name", NEAR_BUGS)
def test_a_near_miss_bug_is_not_bug(name):
    found = cbl.violations([_issue(1, [name, "P1"]), _issue(2, [name])])
    assert [(v.number, v.rule) for v in found] == [(1, WITHOUT_BUG)]


def test_a_label_object_is_read_by_name_and_its_other_keys_are_ignored():
    data = [
        {"number": 1, "title": "t", "labels": [{"name": "bug"}, {"name": "P3"}]},
        {"number": 2, "title": "t", "labels": [{"name": "bug", "description": "P1"}]},
    ]
    assert [(v.number, v.rule) for v in cbl.violations(data)] == [(2, MISSING)]


# --- Malformed input ----------------------------------------------------------------


MALFORMED = {
    "top-level object": {},
    "top-level null": None,
    "top-level string": "issues",
    "entry not an object": [1],
    "entry a list": [["bug"]],
    "no number": [{"title": "t", "labels": []}],
    "number true": [{"number": True, "title": "t", "labels": []}],
    "number a string": [{"number": "5", "title": "t", "labels": []}],
    "number zero": [{"number": 0, "title": "t", "labels": []}],
    "number negative": [{"number": -3, "title": "t", "labels": []}],
    "number a float": [{"number": 1.0, "title": "t", "labels": []}],
    "no title": [{"number": 1, "labels": []}],
    "title null": [{"number": 1, "title": None, "labels": []}],
    "no labels": [{"number": 1, "title": "t"}],
    "labels null": [{"number": 1, "title": "t", "labels": None}],
    "labels an object": [{"number": 1, "title": "t", "labels": {"name": "bug"}}],
    "label a bare string": [{"number": 1, "title": "t", "labels": ["bug"]}],
    "label without name": [{"number": 1, "title": "t", "labels": [{"id": "x"}]}],
    "label name not a string": [{"number": 1, "title": "t", "labels": [{"name": 1}]}],
    "label name null": [{"number": 1, "title": "t", "labels": [{"name": None}]}],
    "label repeated": [_issue(1, ["bug", "P1", "P1"])],
    "issue listed twice": [_issue(1, ["bug", "P1"]), _issue(1, ["bug", "P1"])],
    "bad entry after a violation": [_issue(1, ["bug"]), {"number": 2, "title": "t"}],
}


@pytest.mark.parametrize("data", list(MALFORMED.values()), ids=list(MALFORMED))
def test_malformed_input_is_refused(data):
    with pytest.raises(cbl.InputError):
        cbl.violations(data)


def _main(stdin: bytes, argv=(), monkeypatch=None, summary: Path | None = None):
    """Run main in process; (exit status, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    if summary is None:
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    else:
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    status = cbl.main(list(argv))
    return status, out.getvalue(), err.getvalue()


MALFORMED_BYTES = {name: json.dumps(data).encode() for name, data in MALFORMED.items()}
MALFORMED_BYTES.update(
    {
        "empty input": b"",
        "not JSON": b"not json",
        "truncated JSON": b'[{"number": 1, "title": "t", "labels": [',
        "not UTF-8": b'[{"number": 1, "title": "\xff", "labels": []}]',
        "nested too deeply": b"[" * 100_000 + b"]" * 100_000,
        "a 5000-digit number": b'[{"number": ' + b"9" * 5000 + b', "title": "t", "labels": []}]',
    }
)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"[" * 100_000 + b"]" * 100_000, "error: the input is nested too deeply to read\n"),
        (
            b'[{"number": ' + b"9" * 5000 + b', "title": "t", "labels": []}]',
            "error: the input holds a number too long to read\n",
        ),
    ],
    ids=["nested too deeply", "a 5000-digit number"],
)
def test_input_the_parser_cannot_take_exits_2_with_its_reason(raw, message, monkeypatch):
    assert _main(raw, monkeypatch=monkeypatch) == (2, "", message)


def test_any_other_exception_exits_2_not_1(monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cbl, "violations", broken)
    assert _main(b"[]", monkeypatch=monkeypatch) == (
        2,
        "",
        "error: the check failed: RuntimeError\n",
    )


@pytest.mark.parametrize("raw", list(MALFORMED_BYTES.values()), ids=list(MALFORMED_BYTES))
def test_main_exits_2_on_malformed_input_and_prints_no_verdict(raw, monkeypatch, tmp_path):
    summary = tmp_path / "summary.md"
    status, out, err = _main(raw, monkeypatch=monkeypatch, summary=summary)
    assert status == 2
    assert out == ""
    assert err.startswith("error: ") and err.endswith("\n") and err.count("\n") == 1
    assert summary.read_text().startswith(
        "### Bug priority labels\n\nThe issue list could not be read: "
    )


@pytest.mark.parametrize("count", [3, 4])
def test_a_list_that_reaches_the_limit_exits_2(count, monkeypatch):
    raw = json.dumps([_issue(n, ["bug", "P2"]) for n in range(1, count + 1)]).encode()
    status, out, err = _main(raw, ["--limit", "3"], monkeypatch=monkeypatch)
    assert (status, out) == (2, "")
    assert err == (
        f"error: the list holds {count} issues, at or over the listing's limit of 3, "
        "so it may be cut short; raise the limit\n"
    )


def test_a_list_under_the_limit_is_judged(monkeypatch):
    raw = json.dumps([_issue(1, ["bug", "P2"]), _issue(2, ["bug"])]).encode()
    status, out, _err = _main(raw, ["--limit", "3"], monkeypatch=monkeypatch)
    assert status == 1
    assert out.splitlines()[-1] == "1 violation among 2 open issues"


@pytest.mark.parametrize("value", ["0", "-1", "abc", "2.5"])
def test_a_limit_that_is_not_a_positive_integer_is_a_usage_error(value, monkeypatch):
    with pytest.raises(SystemExit) as stop:
        _main(b"[]", ["--limit", value], monkeypatch=monkeypatch)
    assert stop.value.code == 2


# --- main's output -------------------------------------------------------------------


SAMPLE = [
    _issue(11, ["bug", "area:inventory"], title="first"),
    _issue(12, ["bug", "P2"], title="clean bug"),
    _issue(13, ["P3", "bug", "P1"], title="two"),
    _issue(14, ["enhancement", "P4"], title="not a defect"),
    _issue(15, ["enhancement"], title="clean enhancement"),
]
SAMPLE_LINES = [
    '#11 "first": labelled bug with no priority label; it needs exactly one of P0, P1, P2, P3, P4',
    '#13 "two": labelled bug with 2 priority labels (P3, P1); it needs exactly one',
    '#14 "not a defect": carries P4 but not bug; an issue that is not a defect carries '
    "no priority label",
    "3 violations among 5 open issues",
]


def test_main_prints_one_line_per_violation_and_exits_1(monkeypatch, tmp_path):
    summary = tmp_path / "summary.md"
    summary.write_text("earlier step\n")
    status, out, err = _main(json.dumps(SAMPLE).encode(), monkeypatch=monkeypatch, summary=summary)
    assert (status, err) == (1, "")
    assert out.splitlines() == SAMPLE_LINES
    assert summary.read_text() == (
        "earlier step\n"
        "### Bug priority labels\n\n"
        "3 violations among 5 open issues.\n\n"
        "| Issue | Title | Rule broken |\n"
        "|---|---|---|\n"
        "| #11 | first | labelled bug with no priority label; it needs exactly one of "
        "P0, P1, P2, P3, P4 |\n"
        "| #13 | two | labelled bug with 2 priority labels (P3, P1); it needs exactly one |\n"
        "| #14 | not a defect | carries P4 but not bug; an issue that is not a defect carries "
        "no priority label |\n"
    )


def test_main_exits_0_when_every_issue_follows_the_rule(monkeypatch, tmp_path):
    summary = tmp_path / "summary.md"
    clean = [SAMPLE[1], SAMPLE[4]]
    status, out, err = _main(json.dumps(clean).encode(), monkeypatch=monkeypatch, summary=summary)
    assert (status, out, err) == (0, "no violations among 2 open issues\n", "")
    assert summary.read_text() == "### Bug priority labels\n\nNo violations among 2 open issues.\n"


def test_main_on_an_empty_list_exits_0(monkeypatch):
    assert _main(b"[]", monkeypatch=monkeypatch) == (0, "no violations among 0 open issues\n", "")


def test_main_without_a_step_summary_writes_none(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    status, out, _err = _main(json.dumps(SAMPLE).encode(), monkeypatch=monkeypatch)
    assert status == 1 and out.splitlines() == SAMPLE_LINES
    assert list(tmp_path.iterdir()) == []


def test_a_step_summary_that_cannot_be_written_exits_2(monkeypatch, tmp_path):
    status, out, err = _main(b"[]", monkeypatch=monkeypatch, summary=tmp_path)
    assert status == 2
    assert out == "no violations among 0 open issues\n"
    assert err.startswith("error: cannot write the step summary: ")


def test_a_title_cannot_start_a_line_or_break_the_table(monkeypatch, tmp_path):
    title = "a | b \\ c\n::error::forged\r\x1b[31m\u2028end"
    summary = tmp_path / "summary.md"
    status, out, _err = _main(
        json.dumps([_issue(5, ["bug"], title=title)]).encode(),
        monkeypatch=monkeypatch,
        summary=summary,
    )
    assert status == 1
    lines = out.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("#5 " + json.dumps(title) + ": ")
    row = summary.read_text().splitlines()[-1]
    assert row.startswith(r"| #5 | a \| b \\ c \:\:error\:\:forged  \[31m end | ")
    # Four unescaped pipes: the row's three cells and nothing from the title.
    assert len(re.findall(r"(?<!\\)\|", row)) == 4


MARKUP_TITLE = "<details>[x](https://e.invalid) ![i](u) `c` &amp; @me #1 \x85end"


def test_a_title_is_literal_text_in_the_step_summary(monkeypatch, tmp_path):
    # Raw HTML, a link, an image, a code span, an entity, a mention, and a C1 control
    # (NEL, which a C1 check of `< 128` would let through).
    summary = tmp_path / "summary.md"
    status, _out, _err = _main(
        json.dumps([_issue(6, ["bug"], title=MARKUP_TITLE)]).encode(),
        monkeypatch=monkeypatch,
        summary=summary,
    )
    assert status == 1
    cell = summary.read_text().splitlines()[-1].split(" | ")[1]
    assert cell == (
        r"\<details\>\[x\]\(https\:\/\/e\.invalid\) \!\[i\]\(u\) \`c\` \&amp\; \@me \#1  end"
    )
    # No ASCII punctuation is left unescaped once every escaped pair is removed.
    assert not set(re.sub(r"\\.", "", cell)) & set(string.punctuation)


# --- Functional: the script as the workflow runs it --------------------------------------


def _run(args, stdin: bytes = b"", env_summary: Path | None = None):
    env = {"PATH": "/usr/bin:/bin"}
    if env_summary is not None:
        env["GITHUB_STEP_SUMMARY"] = str(env_summary)
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *args],
        input=stdin,
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )


def test_the_script_run_as_the_workflow_runs_it(tmp_path):
    listing = tmp_path / "open-issues.json"
    listing.write_text(json.dumps(SAMPLE))
    summary = tmp_path / "summary.md"
    result = _run(["--limit", "1000", str(listing)], env_summary=summary)
    assert result.returncode == 1, result.stderr
    assert result.stdout.decode().splitlines() == SAMPLE_LINES
    assert result.stderr == b""
    assert "| #13 | two |" in summary.read_text()


def test_the_script_reads_standard_input_and_dash(tmp_path):
    clean = json.dumps([SAMPLE[1]]).encode()
    for args in ([], ["-"]):
        result = _run(args, stdin=clean)
        assert (result.returncode, result.stdout) == (0, b"no violations among 1 open issues\n")


def test_the_script_exits_2_on_a_missing_file_and_a_cut_list(tmp_path):
    result = _run([str(tmp_path / "absent.json")])
    assert result.returncode == 2 and result.stdout == b""
    assert result.stderr.startswith(b"error: cannot read the input: ")
    listing = tmp_path / "open-issues.json"
    listing.write_text(json.dumps([SAMPLE[1], SAMPLE[4]]))
    result = _run(["--limit", "2", str(listing)])
    assert result.returncode == 2 and result.stdout == b""


# --- Wiring: linted locally and in CI ----------------------------------------------


def test_the_script_is_linted_locally_and_in_ci():
    root_py = next(
        line
        for line in (REPO_ROOT / "Makefile").read_text().splitlines()
        if line.startswith("ROOT_PY :=")
    )
    assert "scripts/check_bug_priority_labels.py" in root_py.split()
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text()
    ruff_steps = [line for line in ci.splitlines() if "uv run ruff" in line]
    assert len(ruff_steps) == 2
    assert all("scripts/check_bug_priority_labels.py" in line.split() for line in ruff_steps)
