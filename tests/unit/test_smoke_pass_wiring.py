"""Static pins for the per-PR Playwright smoke pass (issue #1303).

No stack, no Docker, no network: this reads pyproject.toml, the Makefile, and
the two workflow files only. What it pins:

- the `smoke` marker is registered (the root pytest config turns the
  unknown-marker warning into an error) and the smoke module carries it in its
  module-level `pytestmark`;
- `make test-smoke` runs `uv run pytest tests/e2e/ -m smoke` with
  `HERD_E2E_REQUIRE_NO_SKIP=1` assigned on that command, and a failure of the
  command fails the recipe (the recipe scanner of
  tests/unit/test_pg_live_gate_wiring.py);
- ci.yml's integration job runs, after its integration tests, the same
  Playwright install command as nightly.yml's e2e install step and then
  `make test-smoke`, both gated on the stack's healthy-wait step having
  succeeded and on the docs-only fast path's full-run condition
  (tests/unit/test_change_scope_wiring.py); neither step, nor the job, sets
  `continue-on-error` (one such line would turn a red smoke pass green); it
  points HERD_E2E_ARTIFACT_DIR into the workspace, its "Collect stack
  diagnostics" step and its failure upload both run on exactly
  `if: failure()`, and the upload carries `e2e-artifacts/**`;
- the smoke step has `timeout-minutes: 10`, below the job's own timeout (a
  step that times out fails, and the failure() steps still run; a job that
  times out is cancelled, and they do not).

Limits: the gate condition is matched as the exact expression the workflow
uses, so an equivalent spelling is refused; what the smoke tests assert is
not judged here; that the steps run on a real runner is proven only by CI.
"""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

import yaml

from .test_change_scope_wiring import FULL_RUN
from .test_pg_live_gate_wiring import recipe_commands

REPO_ROOT = Path(__file__).resolve().parents[2]
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"
NIGHTLY = REPO_ROOT / ".github" / "workflows" / "nightly.yml"
MAKEFILE = REPO_ROOT / "Makefile"
PYPROJECT = REPO_ROOT / "pyproject.toml"
SMOKE_MODULE = REPO_ROOT / "tests" / "e2e" / "test_smoke_playwright.py"

HEALTHY_STEP_ID = "stack-healthy"
GATE = f"${{{{ !cancelled() && {FULL_RUN} && steps.{HEALTHY_STEP_ID}.outcome == 'success' }}}}"


def _ci_steps() -> list[dict]:
    return yaml.safe_load(CI.read_text())["jobs"]["integration"]["steps"]


def _index(steps: list[dict], run: str) -> int:
    matches = [i for i, step in enumerate(steps) if str(step.get("run", "")).strip() == run]
    assert len(matches) == 1, f"expected one integration step running {run!r}, found {matches}"
    return matches[0]


def _nightly_install() -> str:
    """The run line of nightly.yml's one Playwright install step."""
    runs = [
        step["run"].strip()
        for step in yaml.safe_load(NIGHTLY.read_text())["jobs"]["full-stack"]["steps"]
        if "playwright install" in str(step.get("run", ""))
    ]
    assert len(runs) == 1, runs
    return runs[0]


def test_the_smoke_marker_is_registered():
    markers = tomllib.loads(PYPROJECT.read_text())["tool"]["pytest"]["ini_options"]["markers"]
    names = [entry.split(":", 1)[0].split("(", 1)[0].strip() for entry in markers]
    assert "smoke" in names, markers


def test_the_smoke_module_carries_the_marker():
    tree = ast.parse(SMOKE_MODULE.read_text())
    values = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets)
    ]
    assert len(values) == 1, "the smoke module needs exactly one module-level pytestmark"
    marks = values[0].elts if isinstance(values[0], ast.List | ast.Tuple) else [values[0]]
    assert "pytest.mark.smoke" in [ast.unparse(mark) for mark in marks]


def test_make_test_smoke_runs_the_marked_e2e_tests_with_no_skip_allowed():
    commands = [
        c for c in recipe_commands(MAKEFILE.read_text(), "test-smoke") if "pytest" in c.words
    ]
    assert len(commands) == 1, commands
    command = commands[0]
    assert command.words[:4] == ("uv", "run", "pytest", "tests/e2e/"), command.words
    assert "-m" in command.words, command.words
    assert command.words[command.words.index("-m") + 1] == "smoke", command.words
    assert ("HERD_E2E_REQUIRE_NO_SKIP", "1") in command.env, command.env
    assert command.failure_fails_the_recipe and not command.after_an_exit, command


def test_ci_runs_the_smoke_pass_after_the_integration_tests():
    steps = _ci_steps()
    integration = _index(steps, "make test-integration")
    install = _index(steps, _nightly_install())
    smoke = _index(steps, "make test-smoke")
    assert integration < install < smoke, (integration, install, smoke)
    healthy = [i for i, step in enumerate(steps) if step.get("id") == HEALTHY_STEP_ID]
    assert len(healthy) == 1, healthy
    assert steps[healthy[0]]["run"].strip() == "make _master-wait-healthy"
    assert healthy[0] < integration
    assert steps[install].get("if") == GATE, steps[install]
    assert steps[smoke].get("if") == GATE, steps[smoke]


def test_no_smoke_step_and_not_the_job_may_continue_on_error():
    job = yaml.safe_load(CI.read_text())["jobs"]["integration"]
    steps = job["steps"]
    assert "continue-on-error" not in job, job.get("continue-on-error")
    for run in (_nightly_install(), "make test-smoke"):
        step = steps[_index(steps, run)]
        assert "continue-on-error" not in step, step


SMOKE_STEP_TIMEOUT_MINUTES = 10


def test_the_smoke_step_times_out_before_the_job_does():
    job = yaml.safe_load(CI.read_text())["jobs"]["integration"]
    step = job["steps"][_index(job["steps"], "make test-smoke")]
    assert step.get("timeout-minutes") == SMOKE_STEP_TIMEOUT_MINUTES, step
    assert job["timeout-minutes"] > SMOKE_STEP_TIMEOUT_MINUTES, job["timeout-minutes"]


def test_ci_keeps_the_smoke_failure_artifacts():
    job = yaml.safe_load(CI.read_text())["jobs"]["integration"]
    value = (job.get("env") or {}).get("HERD_E2E_ARTIFACT_DIR", "")
    assert "github.workspace" in value and value.endswith("/e2e-artifacts"), value
    uploads = [
        step
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact")
        and step.get("if") == "failure()"
    ]
    assert len(uploads) == 1, uploads
    assert "e2e-artifacts/**" in uploads[0]["with"]["path"].split()
    smoke = _index(job["steps"], "make test-smoke")
    assert job["steps"].index(uploads[0]) > smoke
    diagnostics = _index(job["steps"], "make _collect-stack-diagnostics")
    assert job["steps"][diagnostics].get("if") == "failure()", job["steps"][diagnostics]
    assert smoke < diagnostics < job["steps"].index(uploads[0])
