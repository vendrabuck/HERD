"""Functional tests for `.github/actions/change-scope/action.yml`: its script, run.

The composite action's one bash step is taken from the YAML and run the way the
runner runs a `shell: bash` step (`bash --noprofile --norc -eo pipefail <file>`),
with the `SCOPE_*` environment the action maps from the `github` context and with
`GITHUB_OUTPUT`, `GITHUB_STEP_SUMMARY`, and `RUNNER_TEMP` pointed at scratch files,
inside throwaway git repositories shaped like a runner's checkout: for a pull
request, a merge commit whose first parent is main and whose second is the pull
request head; for a push, the pushed commit with `before` present, fetchable from
`origin`, or neither. What is pinned: the mode output (exactly one `mode=` line),
the one log line, the step summary, and that the classifier which decides is the
base commit's copy (a stub on the base wins over the tree's copy in both
directions, and a base without one is a full run).

Not covered here: the `github` context itself (the event payload fields the action
maps are named in tests/unit/test_change_scope_wiring.py) and a real runner, which
only CI's own run proves.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ACTION = _REPO_ROOT / ".github" / "actions" / "change-scope" / "action.yml"
_CLASSIFIER = (_REPO_ROOT / "scripts" / "change_scope.py").read_text()
_ZEROS = "0" * 40


def _stub(line: str) -> str:
    return f"print({line!r})\n"


def _env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "SCOPE_", "GITHUB_"))}
    env.update(
        HOME=str(home),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.com",
    )
    return env


class Repo:
    def __init__(self, root: Path, classifier: str | None = _CLASSIFIER):
        self.root = root
        self.env = _env(root.parent)
        root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write("README.md", "readme\n")
        self.write("docs/GAPS.md", "gaps\n")
        self.write("services/a.py", "x = 1\n")
        if classifier is not None:
            self.write("scripts/change_scope.py", classifier)
        self.base = self.commit("base")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args],
            cwd=cwd or self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def write(self, path: str, text: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def pull_request(self, changes: dict[str, str]) -> tuple[str, str]:
        """(test merge commit, PR head): the PR branch off main, merged into main
        with --no-ff, HEAD detached at the merge as actions/checkout leaves it."""
        self.git("checkout", "-q", "-b", "pr", self.base)
        for path, text in changes.items():
            self.write(path, text)
        head = self.commit("pr")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "--no-edit", "pr")
        merge = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "--detach", merge)
        return merge, head


def run_action(cwd: Path, env: dict[str, str], tmp: Path, **scope: str) -> dict[str, str]:
    step = yaml.safe_load(_ACTION.read_text())["runs"]["steps"][0]
    script = tmp / "step.sh"
    script.write_text(step["run"])
    output, summary, runner_temp = tmp / "output", tmp / "summary", tmp / "runner"
    for path in (output, summary):
        path.write_text("")
    runner_temp.mkdir(exist_ok=True)
    full_env = dict(env)
    full_env.update(
        GITHUB_OUTPUT=str(output),
        GITHUB_STEP_SUMMARY=str(summary),
        RUNNER_TEMP=str(runner_temp),
        SCOPE_EVENT=scope.get("event", ""),
        SCOPE_PR_HEAD=scope.get("pr_head", ""),
        SCOPE_BEFORE=scope.get("before", ""),
        SCOPE_FORCED=scope.get("forced", "false"),
        SCOPE_JOB="backend",
    )
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        cwd=cwd,
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    outputs = output.read_text().splitlines()
    assert len(outputs) == 1 and outputs[0].startswith("mode="), outputs
    mode = outputs[0][len("mode=") :]
    log = result.stdout.strip().splitlines()
    assert len(log) == 1, log
    prefix = f"change scope: {mode} mode ("
    assert log[0].startswith(prefix) and log[0].endswith(")"), log
    reason = log[0][len(prefix) : -1]
    assert summary.read_text() == f"### backend: {mode} mode\n\n{reason}\n"
    return {"mode": mode, "reason": reason}


@pytest.fixture
def repo(tmp_path) -> Repo:
    return Repo(tmp_path / "repo")


def _pr(repo: Repo, tmp_path: Path, changes: dict[str, str], **override: str) -> dict:
    merge, head = repo.pull_request(changes)
    scope = {"event": "pull_request", "pr_head": head}
    scope.update(override)
    return run_action(repo.root, repo.env, tmp_path, **scope)


# --- pull_request ---------------------------------------------------------------------


def test_a_docs_only_pull_request_runs_in_docs_only_mode(repo, tmp_path):
    result = _pr(repo, tmp_path, {"README.md": "new\n", "docs/specs/x.md": "x\n"})
    assert result == {
        "mode": "docs-only",
        "reason": "all 2 changed paths are allowlisted documents",
    }


def test_a_pull_request_with_code_runs_in_full_mode(repo, tmp_path):
    result = _pr(repo, tmp_path, {"README.md": "new\n", "services/a.py": "x = 2\n"})
    assert result == {"mode": "full", "reason": '"services/a.py" is not an allowlisted document'}


def test_a_pull_request_that_edits_the_classifier_runs_in_full_mode(repo, tmp_path):
    result = _pr(repo, tmp_path, {"scripts/change_scope.py": _stub("docs-only: trust me")})
    assert result == {
        "mode": "full",
        "reason": '"scripts/change_scope.py" is not an allowlisted document',
    }


def test_the_base_copy_decides_not_the_tree_copy(tmp_path):
    # The base says full for everything; the pull request's own copy says docs-only.
    repo = Repo(tmp_path / "repo", classifier=_stub("full: the base copy ran"))
    result = _pr(
        repo,
        tmp_path,
        {"README.md": "new\n", "scripts/change_scope.py": _stub("docs-only: the tree copy ran")},
    )
    assert result == {"mode": "full", "reason": "the base copy ran"}


def test_the_base_copy_decides_in_the_other_direction_too(tmp_path):
    # The documented trust boundary: whatever main's classifier says is the answer.
    repo = Repo(tmp_path / "repo", classifier=_stub("docs-only: the base copy ran"))
    result = _pr(
        repo,
        tmp_path,
        {"services/a.py": "x = 2\n", "scripts/change_scope.py": _stub("full: the tree copy ran")},
    )
    assert result == {"mode": "docs-only", "reason": "the base copy ran"}


def test_a_base_without_the_classifier_runs_in_full_mode(tmp_path):
    repo = Repo(tmp_path / "repo", classifier=None)
    result = _pr(repo, tmp_path, {"README.md": "new\n", "scripts/change_scope.py": _CLASSIFIER})
    assert result == {"mode": "full", "reason": "the base commit has no classifier script"}


def test_a_checkout_that_is_not_a_merge_commit_runs_in_full_mode(repo, tmp_path):
    repo.write("README.md", "new\n")
    head = repo.commit("not a merge")
    result = run_action(repo.root, repo.env, tmp_path, event="pull_request", pr_head=head)
    assert result == {"mode": "full", "reason": "HEAD is not GitHub's two-parent test merge commit"}


@pytest.mark.parametrize("pr_head", ["", "0" * 40, "base"], ids=["empty", "other", "the-base"])
def test_a_merge_whose_second_parent_is_not_the_pr_head_runs_in_full_mode(repo, tmp_path, pr_head):
    value = repo.base if pr_head == "base" else pr_head
    result = _pr(repo, tmp_path, {"README.md": "new\n"}, pr_head=value)
    assert result == {
        "mode": "full",
        "reason": "the test merge commit's second parent is not the pull request head",
    }


# --- push -----------------------------------------------------------------------------


def test_a_push_of_a_docs_only_merge_runs_in_docs_only_mode(repo, tmp_path):
    merge, _ = repo.pull_request({"docs/GAPS.md": "changed\n"})
    result = run_action(repo.root, repo.env, tmp_path, event="push", before=repo.base)
    assert result == {
        "mode": "docs-only",
        "reason": "all 1 changed paths are allowlisted documents",
    }


def test_a_push_of_a_merge_with_code_runs_in_full_mode(repo, tmp_path):
    repo.pull_request({"docs/GAPS.md": "changed\n", "services/a.py": "y = 1\n"})
    result = run_action(repo.root, repo.env, tmp_path, event="push", before=repo.base)
    assert result == {"mode": "full", "reason": '"services/a.py" is not an allowlisted document'}


@pytest.mark.parametrize(
    ("before", "forced", "reason"),
    [
        ("base", "true", "a forced push"),
        (_ZEROS, "false", "the push has no usable before commit"),
        ("", "false", "the push has no usable before commit"),
        ("HEAD~1", "false", "the push has no usable before commit"),
        ("BASE-UPPER", "false", "the push has no usable before commit"),
        ("base-short", "false", "the push has no usable before commit"),
        ("base\nnext", "false", "the push has no usable before commit"),
        ("f" * 40, "false", "the before commit is not available"),
    ],
    ids=[
        "forced",
        "all-zero",
        "empty",
        "a-ref",
        "upper-case",
        "abbreviated",
        "two-lines",
        "unknown-commit",
    ],
)
def test_a_push_without_a_usable_before_runs_in_full_mode(repo, tmp_path, before, forced, reason):
    repo.pull_request({"docs/GAPS.md": "changed\n"})
    value = {
        "base": repo.base,
        "BASE-UPPER": repo.base.upper(),
        "base-short": repo.base[:12],
        "base\nnext": repo.base + "\n" + repo.base,
    }.get(before, before)
    result = run_action(repo.root, repo.env, tmp_path, event="push", before=value, forced=forced)
    assert result == {"mode": "full", "reason": reason}


def test_a_push_fetches_a_before_the_shallow_checkout_lacks(repo, tmp_path):
    # A direct docs commit on main, then a clone of depth 1: `before` is not in it.
    repo.write("docs/GAPS.md", "changed\n")
    repo.commit("docs on main")
    clone = tmp_path / "clone"
    repo.git("clone", "-q", "--depth", "1", f"file://{repo.root}", str(clone), cwd=tmp_path)
    missing = subprocess.run(
        ["git", "cat-file", "-e", f"{repo.base}^{{commit}}"], cwd=clone, env=repo.env, check=False
    )
    assert missing.returncode != 0
    result = run_action(clone, repo.env, tmp_path, event="push", before=repo.base)
    assert result == {
        "mode": "docs-only",
        "reason": "all 1 changed paths are allowlisted documents",
    }


# --- Other events and a broken classifier ---------------------------------------------


@pytest.mark.parametrize("event", ["workflow_dispatch", "schedule", "merge_group", ""])
def test_any_other_event_runs_in_full_mode(repo, tmp_path, event):
    result = run_action(repo.root, repo.env, tmp_path, event=event)
    assert result == {"mode": "full", "reason": f"the {event} event is not classified"}


@pytest.mark.parametrize(
    ("classifier", "reason"),
    [
        ("raise SystemExit(3)\n", "the classifier failed"),
        ("import nonexistent_module_for_the_test\n", "the classifier failed"),
        ("print('maybe')\n", "the classifier gave no answer"),
        ("print('docs-only:no space')\n", "the classifier gave no answer"),
        ("print('DOCS-ONLY: shouting')\n", "the classifier gave no answer"),
        ("pass\n", "the classifier gave no answer"),
        ("print('full: said so')\nprint('docs-only: second line')\n", "said so"),
    ],
    ids=["exits", "crashes", "garbage", "no-space", "upper-case", "silent", "second-line"],
)
def test_a_broken_classifier_runs_in_full_mode(tmp_path, classifier, reason):
    repo = Repo(tmp_path / "repo", classifier=classifier)
    result = _pr(repo, tmp_path, {"README.md": "new\n"})
    assert result == {"mode": "full", "reason": reason}


def test_bash_and_git_are_available():
    assert shutil.which("bash") and shutil.which("git") and shutil.which("python3")
