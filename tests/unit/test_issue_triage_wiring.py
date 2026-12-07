"""Static pin: .github/workflows/issue-triage.yml, the daily bug priority label check.

No network, no GitHub: this parses the workflow with PyYAML (the bare key `on` reads
as the boolean True there, as tests/unit/test_change_scope_wiring.py notes) and reads
its text, `.github/workflows/nightly.yml`'s cron, and `.github/workflows/ci.yml`'s
`uses:` lines. `workflow_problems` returns every problem it finds; the real file must
give none, and each broken variant below must give the problem named.

What it requires:

- Triggers: exactly `schedule`, `issues`, and `workflow_dispatch`, so the workflow
  never runs on a pull request or a push and can never report a pull request check.
  `issues` takes exactly the types `labeled`, `unlabeled`, and `reopened` (not
  `opened`: see the workflow's header). `schedule` is one daily cron entry (`M H * *
  *`, both plain numbers) whose minute is not a multiple of 5 and whose time is at
  least 60 minutes, around the clock, from every cron time in nightly.yml.
- Permissions: the top-level `permissions` is `{}`, and every job's is exactly
  `contents: read` and `issues: read`; the text holds no `secrets.`, so no token
  other than the job's read-only one can be handed to a step.
- Every `run:` holds no `${{` (so no `github.event` field, or any other expression,
  is pasted into a shell line) and, named separately, no `github.event`.
- Every `gh` command word in a `run:` is followed by `issue list`, so the job can
  only list issues. Exactly one step runs it, with `--state open`,
  `--json number,title,labels`, `--limit "$ISSUE_LIMIT"`, and `>` to a file; exactly
  one step runs `python3 -I scripts/check_bug_priority_labels.py` with
  `--limit "$ISSUE_LIMIT"` and that same file; the script exists; and the job's
  `env` sets `ISSUE_LIMIT` to a whole number of at least 500.
- Every job has `runs-on: ubuntu-latest` and an integer `timeout-minutes`; the
  workflow has a `concurrency` group.
- Every `uses:` line pins its action by a 40-character commit SHA with a `# v...`
  comment, the same reference ci.yml uses for that action.

Limits:

- Text and YAML only: GitHub's evaluation is not modelled. Whether the cron is daily
  is judged by its last three fields being `*`; the shell lines are split with
  `shlex` and a word is matched exactly, so a `gh` reached through a variable, an
  alias, or a script file, and a `${{` hidden in a composite action, are not seen.
- The repository's ruleset is not read: that no required check names this job is a
  setting outside the tree (the triggers make it never report on a pull request).
- The wait before reading on an issue event and the `cancel-in-progress` choice are
  not pinned; the script's behavior is tests/unit/test_check_bug_priority_labels.py's.
"""

from __future__ import annotations

import copy
import re
import shlex
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
TRIAGE = WORKFLOWS / "issue-triage.yml"
NIGHTLY = WORKFLOWS / "nightly.yml"
CI = WORKFLOWS / "ci.yml"
SCRIPT = "scripts/check_bug_priority_labels.py"

TRIGGERS = {"schedule", "issues", "workflow_dispatch"}
ISSUE_TYPES = {"labeled", "unlabeled", "reopened"}
JOB_PERMISSIONS = {"contents": "read", "issues": "read"}
LIMIT_VARIABLE = "$ISSUE_LIMIT"
MIN_LIMIT = 500
MIN_GAP_MINUTES = 60

_USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+?)@(\S+)(?:\s+#\s*(\S.*))?$")
_SHA = re.compile(r"[0-9a-f]{40}")


def _triggers(workflow: dict):
    return workflow.get("on", workflow.get(True))


def _cron_minutes(cron: str) -> int | None:
    """Minutes past midnight of a daily `M H * * *` cron, or None."""
    fields = str(cron).split()
    if len(fields) != 5 or fields[2:] != ["*", "*", "*"]:
        return None
    minute, hour = fields[0], fields[1]
    if not (minute.isdigit() and hour.isdigit()):
        return None
    if int(minute) > 59 or int(hour) > 23:
        return None
    return int(hour) * 60 + int(minute)


def _crons(workflow: dict) -> list[str]:
    triggers = _triggers(workflow)
    schedule = (triggers.get("schedule") if isinstance(triggers, dict) else None) or []
    return [str(entry.get("cron")) for entry in schedule if isinstance(entry, dict)]


def _uses_lines(text: str) -> dict[str, list[tuple[str, str | None]]]:
    """action to [(ref, comment)] for every `uses:` line of a workflow's text."""
    found: dict[str, list[tuple[str, str | None]]] = {}
    for line in text.splitlines():
        match = _USES.match(line)
        if match:
            found.setdefault(match.group(1), []).append((match.group(2), match.group(3)))
    return found


def _runs(workflow: dict) -> list[tuple[str, str]]:
    """(job/step label, run text) for every step that has a `run:`."""
    found = []
    for job_name, job in (workflow.get("jobs") or {}).items():
        for index, step in enumerate(job.get("steps") or []):
            if "run" in step:
                found.append(
                    (f"{job_name} step {index} ({step.get('name', '')})", str(step["run"]))
                )
    return found


def _commands(run: str) -> list[list[str]]:
    """The words of each simple command in `run`, split at `;`, `&&`, `||`, `|`, newlines."""
    commands = []
    for line in run.splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        lexer.commenters = "#"
        words: list[str] = []
        for token in lexer:
            if token and set(token) <= set(";&|"):
                if words:
                    commands.append(words)
                words = []
            else:
                words.append(token)
        if words:
            commands.append(words)
    return commands


def _option(words: list[str], name: str) -> str | None:
    for index, word in enumerate(words[:-1]):
        if word == name:
            return words[index + 1]
    return None


def _redirect_target(words: list[str]) -> str | None:
    for index, word in enumerate(words[:-1]):
        if word == ">":
            return words[index + 1]
    return None


def workflow_problems(workflow: dict, text: str, nightly: dict, ci_text: str) -> list[str]:
    problems: list[str] = []

    triggers = _triggers(workflow)
    if not isinstance(triggers, dict) or set(triggers) != TRIGGERS:
        problems.append(
            f"triggers are {sorted(triggers) if isinstance(triggers, dict) else triggers!r}, "
            f"expected exactly {sorted(TRIGGERS)}"
        )
        triggers = triggers if isinstance(triggers, dict) else {}
    types = (triggers.get("issues") or {}).get("types") if "issues" in triggers else None
    if not isinstance(types, list) or set(types) != ISSUE_TYPES or len(types) != len(ISSUE_TYPES):
        problems.append(f"issues types are {types!r}, expected exactly {sorted(ISSUE_TYPES)}")

    crons = _crons(workflow)
    nightly_times = [m for m in (_cron_minutes(c) for c in _crons(nightly)) if m is not None]
    if not nightly_times:
        problems.append("nightly.yml has no daily cron to keep away from")
    if len(crons) != 1:
        problems.append(f"schedule has {len(crons)} cron entries, expected 1")
    for cron in crons:
        at = _cron_minutes(cron)
        if at is None:
            problems.append(f"cron {cron!r} is not a daily `M H * * *` with plain numbers")
            continue
        if at % 5 == 0:
            problems.append(f"cron {cron!r} runs on a multiple of 5 minutes")
        for other in nightly_times:
            gap = min(abs(at - other), 24 * 60 - abs(at - other))
            if gap < MIN_GAP_MINUTES:
                problems.append(f"cron {cron!r} runs {gap} minutes from the nightly's")

    if workflow.get("permissions") != {}:
        problems.append(f"top-level permissions are {workflow.get('permissions')!r}, expected {{}}")
    jobs = workflow.get("jobs") or {}
    if not jobs:
        problems.append("the workflow has no job")
    for job_name, job in jobs.items():
        if job.get("permissions") != JOB_PERMISSIONS:
            problems.append(
                f"job {job_name} permissions are {job.get('permissions')!r}, "
                f"expected {JOB_PERMISSIONS}"
            )
        if job.get("runs-on") != "ubuntu-latest":
            problems.append(f"job {job_name} runs on {job.get('runs-on')!r}")
        timeout = job.get("timeout-minutes")
        if isinstance(timeout, bool) or not isinstance(timeout, int):
            problems.append(f"job {job_name} has no integer timeout-minutes")
    if "secrets." in text:
        problems.append("the workflow names a secret")
    if not (workflow.get("concurrency") or {}).get("group"):
        problems.append("the workflow has no concurrency group")

    runs = _runs(workflow)
    for label, run in runs:
        if "${{" in run:
            problems.append(f"{label}: run holds a ${{{{ }}}} expression")
        if "github.event" in run:
            problems.append(f"{label}: run holds github.event")
        for words in _commands(run):
            for index, word in enumerate(words):
                if word == "gh" and words[index + 1 : index + 3] != ["issue", "list"]:
                    problems.append(f"{label}: runs gh other than `gh issue list`: {words}")

    listings = [
        (label, words)
        for label, run in runs
        for words in _commands(run)
        if words[:3] == ["gh", "issue", "list"]
    ]
    checks = [
        (label, words)
        for label, run in runs
        for words in _commands(run)
        if words[:3] == ["python3", "-I", SCRIPT]
    ]
    if len(listings) != 1:
        problems.append(f"{len(listings)} steps run `gh issue list`, expected 1")
    if len(checks) != 1:
        problems.append(f"{len(checks)} steps run `python3 -I {SCRIPT}`, expected 1")
    if not (REPO_ROOT / SCRIPT).is_file():
        problems.append(f"{SCRIPT} does not exist")
    listing_file = None
    for label, words in listings:
        for option, wanted in (
            ("--state", "open"),
            ("--json", "number,title,labels"),
            ("--limit", LIMIT_VARIABLE),
        ):
            if _option(words, option) != wanted:
                problems.append(f"{label}: {option} is {_option(words, option)!r}, not {wanted!r}")
        listing_file = _redirect_target(words)
        if listing_file is None:
            problems.append(f"{label}: the listing is not written to a file with `>`")
    for label, words in checks:
        if _option(words, "--limit") != LIMIT_VARIABLE:
            problems.append(f"{label}: the script's --limit is not {LIMIT_VARIABLE!r}")
        if listing_file is not None and words[-1] != listing_file:
            problems.append(f"{label}: the script reads {words[-1]!r}, not {listing_file!r}")
    for job_name, job in jobs.items():
        limit = str((job.get("env") or {}).get(LIMIT_VARIABLE[1:], ""))
        if not limit.isdigit() or int(limit) < MIN_LIMIT:
            problems.append(
                f"job {job_name} sets {LIMIT_VARIABLE[1:]} to {limit!r}, "
                f"expected a whole number of at least {MIN_LIMIT}"
            )

    ci_uses = _uses_lines(ci_text)
    for action, refs in _uses_lines(text).items():
        for ref, comment in refs:
            if not _SHA.fullmatch(ref) or not (comment or "").startswith("v"):
                problems.append(f"{action}@{ref} is not pinned by SHA with a `# v...` comment")
            if (ref, comment) not in ci_uses.get(action, []):
                problems.append(f"{action}@{ref} # {comment} is not ci.yml's pin for {action}")
    return problems


def _real():
    text = TRIAGE.read_text()
    return (
        yaml.safe_load(text),
        text,
        yaml.safe_load(NIGHTLY.read_text()),
        CI.read_text(),
    )


def test_the_issue_triage_workflow_is_wired_as_pinned():
    assert workflow_problems(*_real()) == []


# --- Each broken variant is refused ------------------------------------------------


def _broken(edit):
    workflow, text, nightly, ci_text = _real()
    workflow = copy.deepcopy(workflow)
    result = edit(workflow, text)
    if isinstance(result, str):
        text = result
    return workflow_problems(workflow, text, nightly, ci_text)


def _job(workflow: dict) -> dict:
    return next(iter(workflow["jobs"].values()))


def _step(workflow: dict, needle: str) -> dict:
    return next(s for s in _job(workflow)["steps"] if needle in str(s.get("run", "")))


def _set_triggers(workflow, value):
    workflow.pop(True, None)
    workflow.pop("on", None)
    workflow[True] = value


BROKEN = {
    "pull_request trigger": (
        lambda w, t: _triggers(w).__setitem__("pull_request", {"branches": ["main"]}),
        "triggers are",
    ),
    "pull_request_target trigger": (
        lambda w, t: _triggers(w).__setitem__("pull_request_target", None),
        "triggers are",
    ),
    "push trigger": (lambda w, t: _triggers(w).__setitem__("push", None), "triggers are"),
    "no schedule": (lambda w, t: _triggers(w).pop("schedule"), "triggers are"),
    "no workflow_dispatch": (lambda w, t: _triggers(w).pop("workflow_dispatch"), "triggers are"),
    "triggers a list": (lambda w, t: _set_triggers(w, ["issues"]), "triggers are"),
    "opened type": (
        lambda w, t: _triggers(w)["issues"]["types"].append("opened"),
        "issues types are",
    ),
    "no unlabeled type": (
        lambda w, t: _triggers(w)["issues"]["types"].remove("unlabeled"),
        "issues types are",
    ),
    "every issue event": (lambda w, t: _triggers(w).__setitem__("issues", None), "issues types"),
    "cron on the hour": (
        lambda w, t: _triggers(w)["schedule"][0].__setitem__("cron", "0 15 * * *"),
        "multiple of 5",
    ),
    "cron near the nightly": (
        lambda w, t: _triggers(w)["schedule"][0].__setitem__("cron", "37 7 * * *"),
        "minutes from the nightly's",
    ),
    "cron weekly": (
        lambda w, t: _triggers(w)["schedule"][0].__setitem__("cron", "37 15 * * 1"),
        "not a daily",
    ),
    "two crons": (
        lambda w, t: _triggers(w)["schedule"].append({"cron": "41 3 * * *"}),
        "2 cron entries",
    ),
    "top-level read-all": (
        lambda w, t: w.__setitem__("permissions", "read-all"),
        "top-level permissions",
    ),
    "top-level contents read": (
        lambda w, t: w.__setitem__("permissions", {"contents": "read"}),
        "top-level permissions",
    ),
    "issues write": (
        lambda w, t: _job(w)["permissions"].__setitem__("issues", "write"),
        "permissions are",
    ),
    "extra job scope": (
        lambda w, t: _job(w)["permissions"].__setitem__("pull-requests", "read"),
        "permissions are",
    ),
    "no job permissions": (lambda w, t: _job(w).pop("permissions"), "permissions are"),
    "a secret": (
        lambda w, t: t.replace("${{ github.token }}", "${{ secrets.HERD_PAT }}"),
        "names a secret",
    ),
    "event title in run": (
        lambda w, t: _step(w, "gh issue list").__setitem__(
            "run", _step(w, "gh issue list")["run"] + ' # "${{ github.event.issue.title }}"'
        ),
        "github.event",
    ),
    "expression in run": (
        lambda w, t: _step(w, "gh issue list").__setitem__(
            "run",
            _step(w, "gh issue list")["run"].replace(
                "$GITHUB_REPOSITORY", "${{ github.repository }}"
            ),
        ),
        "expression",
    ),
    "gh writes a label": (
        lambda w, t: _step(w, SCRIPT).__setitem__(
            "run", _step(w, SCRIPT)["run"] + " || gh issue edit 1 --add-label bug"
        ),
        "runs gh other than",
    ),
    "no state filter": (
        lambda w, t: _step(w, "gh issue list").__setitem__(
            "run", _step(w, "gh issue list")["run"].replace("--state open", "--state all")
        ),
        "--state is",
    ),
    "fixed limit": (
        lambda w, t: _step(w, "gh issue list").__setitem__(
            "run", _step(w, "gh issue list")["run"].replace('"$ISSUE_LIMIT"', "100")
        ),
        "--limit is",
    ),
    "script without limit": (
        lambda w, t: _step(w, SCRIPT).__setitem__(
            "run", _step(w, SCRIPT)["run"].replace('--limit "$ISSUE_LIMIT" ', "")
        ),
        "the script's --limit",
    ),
    "script reads another file": (
        lambda w, t: _step(w, SCRIPT).__setitem__(
            "run", _step(w, SCRIPT)["run"].replace("open-issues.json", "other.json")
        ),
        "the script reads",
    ),
    "script path renamed": (
        lambda w, t: _step(w, SCRIPT).__setitem__(
            "run", _step(w, SCRIPT)["run"].replace(SCRIPT, "scripts/check_labels.py")
        ),
        f"0 steps run `python3 -I {SCRIPT}`",
    ),
    "script without -I": (
        lambda w, t: _step(w, SCRIPT).__setitem__(
            "run", _step(w, SCRIPT)["run"].replace("python3 -I ", "python3 ")
        ),
        f"0 steps run `python3 -I {SCRIPT}`",
    ),
    "small limit": (lambda w, t: _job(w)["env"].__setitem__("ISSUE_LIMIT", "100"), "ISSUE_LIMIT"),
    "no limit": (lambda w, t: _job(w).pop("env"), "ISSUE_LIMIT"),
    "no timeout": (lambda w, t: _job(w).pop("timeout-minutes"), "timeout-minutes"),
    "other runner": (lambda w, t: _job(w).__setitem__("runs-on", "self-hosted"), "runs on"),
    "no concurrency": (lambda w, t: w.pop("concurrency"), "concurrency group"),
    "checkout by tag": (
        lambda w, t: re.sub(r"actions/checkout@[0-9a-f]{40} # v\S+", "actions/checkout@v7", t),
        "not pinned by SHA",
    ),
    "checkout older than ci.yml's": (
        lambda w, t: re.sub(r"(actions/checkout@)[0-9a-f]{40}", r"\g<1>" + "a" * 40, t),
        "not ci.yml's pin",
    ),
}


@pytest.mark.parametrize("case", list(BROKEN), ids=list(BROKEN))
def test_a_broken_workflow_is_refused(case):
    edit, needle = BROKEN[case]
    problems = _broken(edit)
    assert any(needle in problem for problem in problems), problems


def test_the_cron_parser_reads_only_plain_daily_times():
    assert _cron_minutes("37 15 * * *") == 15 * 60 + 37
    assert _cron_minutes("0 8 * * *") == 8 * 60
    for cron in ("*/5 * * * *", "37 15 * * 1", "37 15 1 * *", "61 1 * * *", "1 24 * * *", "1 2 *"):
        assert _cron_minutes(cron) is None, cron


def test_the_gap_to_the_nightly_wraps_around_midnight():
    workflow, text, _nightly, ci_text = _real()
    workflow = copy.deepcopy(workflow)
    _triggers(workflow)["schedule"][0]["cron"] = "37 23 * * *"
    late_nightly = {True: {"schedule": [{"cron": "17 0 * * *"}]}}
    problems = workflow_problems(workflow, text, late_nightly, ci_text)
    assert any("40 minutes from the nightly's" in p for p in problems), problems
