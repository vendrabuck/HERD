"""Static pins for where the NOS lab suites run (issue #785). No lab, no
stack, no Docker: this only parses the Makefile and the two workflow files,
in the same style as tests/unit/test_nos_lab_compose.py.

The tiering decision these pins protect: the four DIALECT suites (one driver
against one lab node, no HERD stack) run on every PR from ci.yml's
nos-dialect job, and the two VIA-STACK FEATURE suites run in nightly.yml
after the stack is seeded. The failure mode worth catching automatically is
a new file appearing under tests/nos_lab/ and belonging to neither list, in
which case it would be written, reviewed, merged, and then never run by
anything.

The nightly ordering is load-bearing in both directions and is pinned here
as well: the L2 feature suite reuses the nos-lab-* devices `make seed-nos`
creates, so it must come after the seeded e2e pass, and it holds real
reservations over real devices, so it must come before the locust load test
rather than racing it for the same ports.

The LDAP and OIDC test labs are pinned here too, in ci.yml's `integration` job
(a required check), so a change that breaks a lab start, such as the
osixia/openldap 2.6.15 bump of PR #1605, fails its own PR instead of only the
nightly. For each lab the job has exactly one step whose `run` is exactly
`make ldap-up` (`make oidc-up`) and exactly one later step whose `run` is
exactly `make ldap-down` (`make oidc-down`); the start has no
`continue-on-error` and its condition is the two conjuncts `!cancelled()` and
the full-run condition, so it runs in every full run after a red earlier step
too; the stop's condition is `always()` and the full-run condition. Limits: the
conjuncts are compared as text after `${{ }}` is cut, so an equivalent
condition written another way is refused, and a condition with `||` counts as
no conjunct; what the targets do is pinned by
tests/unit/test_makefile_stack_lifecycle.py, not here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
MAKEFILE_PATH = REPO_ROOT / "Makefile"
NOS_LAB_TESTS_DIR = REPO_ROOT / "tests" / "nos_lab"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
NIGHTLY_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "nightly.yml"


def _makefile_list_variable(name: str) -> list[str]:
    """Return the whitespace-separated values of a `NAME := ...` Makefile
    variable, following backslash continuations."""
    assignment = re.compile(rf"^{re.escape(name)}\s*:?=\s*(.*)$")
    lines = MAKEFILE_PATH.read_text().splitlines()
    for index, line in enumerate(lines):
        match = assignment.match(line)
        if not match:
            continue
        collected = [match.group(1)]
        while collected[-1].rstrip().endswith("\\"):
            collected[-1] = collected[-1].rstrip().removesuffix("\\")
            index += 1
            collected.append(lines[index])
        return " ".join(collected).split()
    raise AssertionError(f"{name} is not defined in the Makefile")


def _workflow_steps(path: Path) -> list[dict]:
    data = yaml.safe_load(path.read_text())
    jobs = data["jobs"]
    return [step for job in jobs.values() for step in job["steps"]]


def _step_names(steps: list[dict]) -> list[str]:
    return [step.get("name", "") for step in steps]


def _step_index(steps: list[dict], needle: str) -> int:
    for index, step in enumerate(steps):
        if needle in str(step.get("run", "")):
            return index
    raise AssertionError(f"no step runs {needle!r}; steps: {_step_names(steps)}")


def _target_recipe(name: str) -> str:
    """Return the recipe body of a Makefile target as one string: every
    tab-indented line following the first `name:` (or `name: deps  ## help`)
    header, up to the next non-indented line."""
    header = re.compile(rf"^{re.escape(name)}\s*:")
    lines = MAKEFILE_PATH.read_text().splitlines()
    for index, line in enumerate(lines):
        if not header.match(line):
            continue
        recipe = []
        for follower in lines[index + 1 :]:
            if not follower.startswith("\t"):
                break
            recipe.append(follower)
        return "\n".join(recipe)
    raise AssertionError(f"target {name!r} not found in the Makefile")


def test_every_nos_lab_test_file_is_classified_exactly_once():
    dialect = set(_makefile_list_variable("NOS_DIALECT_TESTS"))
    feature = set(_makefile_list_variable("NOS_FEATURE_TESTS"))

    overlap = dialect & feature
    assert not overlap, f"file(s) in both NOS_DIALECT_TESTS and NOS_FEATURE_TESTS: {overlap}"

    on_disk = {f"tests/nos_lab/{path.name}" for path in sorted(NOS_LAB_TESTS_DIR.glob("test_*.py"))}
    assert on_disk, "no test files found under tests/nos_lab/"

    unclassified = on_disk - dialect - feature
    assert not unclassified, (
        f"{sorted(unclassified)} appear in neither NOS_DIALECT_TESTS nor "
        "NOS_FEATURE_TESTS in the Makefile, so nothing runs them: a dialect "
        "suite (one driver against one lab node, no stack) belongs in the "
        "first list and runs on every PR, a via-stack suite belongs in the "
        "second and runs in nightly. See issue #785 and docs/NOS_LAB.md."
    )

    missing = (dialect | feature) - on_disk
    assert not missing, f"the Makefile lists {sorted(missing)}, which do not exist on disk"


def test_ci_runs_the_dialect_target():
    steps = _workflow_steps(CI_WORKFLOW_PATH)
    _step_index(steps, "make nos-test-dialect")


def test_ci_dialect_job_is_independent_and_uploads_lab_logs_on_failure():
    data = yaml.safe_load(CI_WORKFLOW_PATH.read_text())
    job = data["jobs"]["nos-dialect"]
    assert "needs" not in job, (
        "the nos-dialect job must not depend on another job, so it runs in "
        "parallel instead of adding its runtime to backend or frontend"
    )
    uploads = [
        step
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact")
    ]
    assert [step["with"]["name"] for step in uploads] == ["nos-dialect-logs"]
    assert all(step.get("if") == "failure()" for step in uploads)


def test_nightly_runs_the_feature_target_with_the_right_project_name():
    """The feature target must see COMPOSE_PROJECT_NAME=herd, the nightly stack's
    project, or nos-attach looks for a CURDIR-derived network that does not exist.
    Since issue #1313 the job sets it once in its env block; neither the step's env
    nor its command line may set another value."""
    data = yaml.safe_load(NIGHTLY_WORKFLOW_PATH.read_text())
    job = data["jobs"]["full-stack"]
    assert job.get("env", {}).get("COMPOSE_PROJECT_NAME") == "herd", (
        "nightly's full-stack job must set COMPOSE_PROJECT_NAME: herd in its env block"
    )
    steps = _workflow_steps(NIGHTLY_WORKFLOW_PATH)
    index = _step_index(steps, "make nos-test-feature")
    step = steps[index]
    run = step["run"]
    assert "COMPOSE_PROJECT_NAME" not in (step.get("env") or {}), (
        "the step must not override the job's COMPOSE_PROJECT_NAME"
    )
    for match in re.finditer(r"COMPOSE_PROJECT_NAME=(\S+)", run):
        assert match.group(1) == "herd", f"the step passes COMPOSE_PROJECT_NAME={match.group(1)}"
    assert "make nos-up" in run, "the feature target does not boot the lab itself"


def test_nightly_runs_the_feature_tests_between_the_seeded_e2e_and_the_load_test():
    steps = _workflow_steps(NIGHTLY_WORKFLOW_PATH)
    seeded_e2e = _step_index(steps, "make test-e2e-seeded")
    feature = _step_index(steps, "make nos-test-feature")
    load = _step_index(steps, "make test-load")

    assert seeded_e2e < feature, (
        "the L2 feature suite reuses the nos-lab-* devices `make seed-nos` "
        "creates, so it must run after the stack is seeded"
    )
    assert feature < load, (
        "the feature suites hold real reservations over real devices; locust "
        "reserves across the whole seeded inventory, so running the two "
        "concurrently would race for the same ports"
    )


def test_nightly_always_stops_the_lab():
    steps = _workflow_steps(NIGHTLY_WORKFLOW_PATH)
    index = _step_index(steps, "make nos-down")
    assert steps[index].get("if") == "always()", (
        "the lab teardown must run even when a phase failed, the same way "
        "`Stop LDAP test server` does"
    )


def test_everything_runs_the_dialect_tier_but_master_does_not():
    """Lane's 2026-09-12 decision: `make everything` gains the NOS lab
    dialect tier (real SR Linux and FRR, no stack); `make master` does not."""
    everything_recipe = _target_recipe("everything")
    assert "$(MAKE) nos-test-dialect" in everything_recipe, (
        "make everything must invoke nos-test-dialect, after the live LDAP "
        "phase and before frontend coverage"
    )

    master_recipe = _target_recipe("master")
    assert "nos-test-dialect" not in master_recipe, (
        "make master must NOT run the NOS lab dialect tier; only make "
        "everything does (decided 2026-09-12)"
    )


def test_nightly_collects_stack_diagnostics_after_the_feature_tests():
    """The issue #648 ordering invariant, extended to the new step: an
    `if: failure()` step is evaluated at its own position, so a phase that
    runs after it gets no diagnostics at all."""
    steps = _workflow_steps(NIGHTLY_WORKFLOW_PATH)
    feature = _step_index(steps, "make nos-test-feature")
    diagnostics = _step_index(steps, "make _collect-stack-diagnostics")
    assert feature < diagnostics
    assert steps[diagnostics].get("if") == "failure()"


# --- the LDAP and OIDC labs boot on every PR ---

PR_LABS = {
    "ldap": ("make ldap-up", "make ldap-down"),
    "oidc": ("make oidc-up", "make oidc-down"),
}
FULL_RUN = "steps.scope.outputs.mode != 'docs-only'"


def _conjuncts(step: dict) -> set[str]:
    condition = str(step.get("if", "")).strip()
    if condition.startswith("${{") and condition.endswith("}}"):
        condition = condition[3:-2].strip()
    if not condition or "||" in condition:
        return set()
    return {part.strip() for part in condition.split("&&")}


def pr_lab_problems(steps: list[dict]) -> list[str]:
    """Why the integration job's `steps` would not boot and stop each lab on every PR."""
    problems = []
    for lab, (start_run, stop_run) in PR_LABS.items():
        starts = [
            i for i, step in enumerate(steps) if str(step.get("run", "")).strip() == start_run
        ]
        stops = [i for i, step in enumerate(steps) if str(step.get("run", "")).strip() == stop_run]
        if len(starts) != 1 or len(stops) != 1:
            problems.append(
                f"{lab}: {len(starts)} steps run exactly `{start_run}` and "
                f"{len(stops)} run exactly `{stop_run}`; one of each is required"
            )
            continue
        start, stop = steps[starts[0]], steps[stops[0]]
        if start.get("continue-on-error"):
            problems.append(f"{lab}: `{start_run}` may fail without failing the job")
        if _conjuncts(start) != {"!cancelled()", FULL_RUN}:
            problems.append(f"{lab}: `{start_run}` does not run as `!cancelled() && {FULL_RUN}`")
        if stops[0] < starts[0]:
            problems.append(f"{lab}: `{stop_run}` runs before `{start_run}`")
        if _conjuncts(stop) != {"always()", FULL_RUN}:
            problems.append(f"{lab}: `{stop_run}` does not run as `always() && {FULL_RUN}`")
    return problems


def _integration_steps() -> list[dict]:
    return yaml.safe_load(CI_WORKFLOW_PATH.read_text())["jobs"]["integration"]["steps"]


def test_ci_integration_job_boots_and_stops_the_ldap_and_oidc_labs():
    assert pr_lab_problems(_integration_steps()) == []


def _named(steps: list[dict], run: str) -> dict:
    return next(step for step in steps if str(step.get("run", "")).strip() == run)


def _drop_start(steps):
    steps.remove(_named(steps, "make oidc-up"))


def _swallow_start(steps):
    _named(steps, "make ldap-up")["run"] = "make ldap-up || true"


def _optional_start(steps):
    _named(steps, "make oidc-up")["continue-on-error"] = True


def _start_only_on_success(steps):
    _named(steps, "make ldap-up")["if"] = f"${{{{ {FULL_RUN} }}}}"


def _start_in_docs_only_mode(steps):
    _named(steps, "make oidc-up")["if"] = "${{ !cancelled() }}"


def _stop_only_on_success(steps):
    _named(steps, "make ldap-down")["if"] = f"${{{{ {FULL_RUN} }}}}"


def _stop_before_start(steps):
    stop = _named(steps, "make oidc-down")
    steps.remove(stop)
    steps.insert(steps.index(_named(steps, "make oidc-up")), stop)


def _second_start(steps):
    steps.append(dict(_named(steps, "make ldap-up")))


@pytest.mark.parametrize(
    "mutate",
    [
        _drop_start,
        _swallow_start,
        _optional_start,
        _start_only_on_success,
        _start_in_docs_only_mode,
        _stop_only_on_success,
        _stop_before_start,
        _second_start,
    ],
)
def test_pr_lab_scan_refuses_a_broken_job(mutate):
    steps = _integration_steps()
    mutate(steps)
    assert pr_lab_problems(steps), mutate.__name__


def test_pr_lab_scan_accepts_an_honest_rewrite():
    steps = _integration_steps()
    _named(steps, "make ldap-up")["if"] = "!cancelled() && steps.scope.outputs.mode != 'docs-only'"
    _named(steps, "make oidc-down")["name"] = "Tear down the OIDC lab"
    assert pr_lab_problems(steps) == []
