"""Static pin: the local gates run the ci.yml checks they are meant to mirror.

No stack, no Docker, no network: this parses the Makefile and
`.github/workflows/*.yml`, runs `make -n` for the backend suite targets (make prints
their recipes and runs none), and runs the script of ci.yml's `backend` job under
bash with made-up shard results. It reuses the recipe scanner of
tests/unit/test_pg_live_gate_wiring.py (`recipe_commands`), so a name in a
comment or an `echo`, a command whose failure is dropped, and a command behind an
`exit` word are read the same way here as there.

The backend shards (issue #1773). ci.yml's `backend` job, a required check, runs no
suite: it `needs:` the shard jobs and passes when all of them passed. Pinned:

- `backend` has no `name`, `strategy`, or `continue-on-error`, so its check keeps the
  name `backend` and its own failure stands, and no other job of any workflow has the id
  or the name `backend`. Its `if:` is exactly `always()`: GitHub skips a job whose needed
  job failed, was cancelled, or was skipped unless its condition says otherwise, and a
  skipped required check counts as passed. `needs:` names every job whose id starts with
  `backend-`, and at least one.
- Neither ci.yml's top level, nor `backend`, nor a shard sets `env:` or `defaults:`, and
  no step of a shard that calls make has an `env:`. None of them has one today. A
  variable there can keep a suite from running while its step passes (`MAKEFLAGS: n`
  makes make print the commands and run none), and `defaults:` can swap the shell of
  every step (`shell: 'true {0}'` runs nothing). An `env:` that is ever needed there is
  first allowed here by its exact name, with the reason.
- A shard's `actions/checkout` steps take no input but `fetch-depth`, `fetch-tags`,
  `persist-credentials`, and `show-progress`, which change no checked-out file. Any
  other (`ref`, `repository`, `path`, `sparse-checkout`) is refused: the shard could
  test another commit, or part of this one.
- `backend` has one step: a `run:` script with only `name`, `env`, and `run`, no
  expression in the script, and an environment of plain words and
  `${{ needs.<job>.result }}`. The script, run here with every combination of `success`,
  `failure`, `cancelled`, `skipped`, and an empty result over the needed jobs, exits 0
  for all `success` and non-zero for each other one.
- A shard has no job-level `if:`, `strategy` (a matrix may make no job, or run a suite
  twice), or `continue-on-error` on the job or any step (each would report a failed
  shard as `success`), and sets its own whole-number `timeout-minutes`, as `backend`
  does.
- The suite steps, the steps outside docs-only mode that call make with a target named
  `test`, `coverage`, `test-...` or `coverage-...`: each shard has exactly one, whose
  condition is exactly the full-run condition, with only `name`, `if`, and `run`, and
  whose script is one make call with one target, `COV_XML=1`, and no other option than
  `-jN` and `-Otarget`.
- What `make -n TARGET COV_XML=1` prints for the shards' targets, put together, is what
  it prints for the target the release gate's `_gate-backend-coverage` runs
  (`coverage-parallel`), command for command and each once: no suite is dropped, none
  runs twice, and none runs with other arguments. Each command carries
  `--durations=25`.
- A shard one of whose commands writes an XML coverage report uploads `coverage-*.xml`
  in one step after the suite step, under the condition `always() &&` the full-run
  condition, with an artifact name no other step of ci.yml uses (a second upload under
  one name fails).

What it pins of the gates, each check read from ci.yml rather than restated (the
backend ones from the shard jobs):

- `master-quick` and `everything` run ci.yml's `uv lock --check` BEFORE any
  `uv sync`. Without `--locked`, `uv sync` rewrites a stale uv.lock in place, so
  a gate that synced first would repair the drift CI fails on and go green.
- `everything` runs the image-versus-lock check after its `docker compose build`
  and before the gate stack starts: ci.yml's `uv export` command word for word
  (up to its redirect); a `docker run --rm <image>` of EVERY command ci.yml's
  step runs inside the image (`pip list --format=freeze` and `pip inspect`),
  word for word up to the redirect, all naming the same image word; and
  `scripts/check_image_matches_lock.py` with ci.yml's `--allow` set and an
  `--image-inspect` naming the file the gate's run of ci.yml's inspect command
  redirects its output to (ci.yml's own pairing is read the same way: the in-image
  command whose redirect target is its script's `--image-inspect`). The export
  runs first, every in-image run comes before the script, and the in-image runs
  may come in any order.
- `everything` runs ci.yml's package-lock sync pair (`npm install`, then
  `git diff --exit-code -- package-lock.json`) in `frontend/`, after its
  `npm run build`.
- `everything` runs ci.yml's second vitest command (the frontend step that sets
  `TZ` in its `env:`) in the same directory with the same `TZ` assigned on the
  command.

A check counts when its command is in the target's recipe or in the recipe of a
target the recipe calls through `$(MAKE)`, `$(SUBMAKE)`, or `make` (followed two
levels down), in recipe order, and when every link counts: the command and each
sub-make call fail the recipe on failure (no `;`, `||`, `|`, `&` after them, no
`-` line prefix), no `exit` or `exec` word stands ahead of them in their recipe,
a sub-make call assigns no variable and carries only targets and options that
cannot stop it running or hide its failure (`-n`, `-q`, `-t`, `-i`, `-o`, `-C`
are refused), and no target on the path has a target-specific `SHELL`.

Limits (the scanner's own Limits in test_pg_live_gate_wiring.py apply too):

- GitHub's evaluation is not modelled: what `always()`, a skipped job, and
  `continue-on-error` do is taken from GitHub's documentation, and only the results a
  `needs` entry can hold are tried. An `if:` that means the same in other words is
  refused. The `backend` script runs here with this host's PATH and its step's own
  `env:`, not with a runner's whole environment.
- What a shard's other steps do before its suite step is not seen: a variable written to
  `$GITHUB_ENV` (`MAKEFLAGS` too), a directory added through `$GITHUB_PATH`, a file
  changed, another commit checked out by a git command or by another action. A `shell:`
  on a step other than the suite step, an `env:` on a step that does not call make, and a
  job key not named above (`runs-on`, `container`) are not read either.
- The steps of `backend-guards` that run no suite (the lock check, lint, format,
  herd-common's closure, the image check) can be skipped or have their failure dropped
  (`|| true`) unseen (issue #2218).
- A suite started in a shard other than through a make target of those names (a direct
  `uv run pytest`, a script) is not seen, and neither is one in a job `backend` does
  not need; a suite that runs only there is reported as dropped. Whether a shard's time
  fits its `timeout-minutes` is not judged: docs/specs/DEVELOPMENT.md has the measured
  times.
- The image the check runs is not judged beyond being one word shared by the
  in-image runs: any word after `docker run --rm` is accepted as the image, so a
  check against the wrong image passes.
- A redirect is read only as `> file` or `>file`; `>>`, `tee`, and a file
  descriptor prefix such as `1>` are not seen (refused). The files are compared
  as words: two spellings of one path are refused, and the lock export and the
  `pip list` file are not matched to the script's positional arguments.
- The `TZ` value must be assigned on the vitest command itself; an `export TZ`
  earlier in the line, a target-specific `export TZ := ...`, or a `TZ` from the
  caller's environment is not seen (refused).
- Commands are matched by their words, so a spelling that does the same thing
  differently (`npm run test` for `npm test`) is refused, and options are compared
  in ci.yml's order. The one exception is the lock script's runner: `python3`,
  `python`, `uv run python`, and `uv run --frozen python` are all accepted.
- Whether the uv.lock check precedes `uv sync` is judged only inside the gate's
  own recipe and the targets it calls; a `uv sync` in a prerequisite (gate-clean,
  for example) is not seen.
- The UTC half of ci.yml's pair is not pinned: `everything` runs vitest a first
  time under the host's own zone through `coverage-frontend`.
"""

from __future__ import annotations

import itertools
import os
import re
import subprocess
from collections import Counter

import pytest
import yaml

from .test_change_scope_wiring import DOCS_ONLY_RUN, FULL_RUN, has_conjunct
from .test_pg_live_gate_wiring import (
    _ASSIGNMENT,
    _HARMLESS_MAKE_OPTION,
    _MAKE_TARGET_WORD,
    MAKEFILE_PATH,
    REPO_ROOT,
    ShellCommand,
    recipe_commands,
    target_specific_shell_lines,
)
from .test_suite_bound_wiring import make_dry_run, printed_commands

WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CI_PATH = WORKFLOWS / "ci.yml"
LOCK_SCRIPT = "scripts/check_image_matches_lock.py"
_MAKE_WORDS = (("${MAKE}",), ("${SUBMAKE}",), ("make",))
_MAX_DEPTH = 2


# ci.yml, read once per call so a detector test and the real tree see the same values.


def _ci_steps(job: str) -> list[dict]:
    """The steps of a job; of every shard `backend` needs, in order, for "backend"."""
    jobs = yaml.safe_load(CI_PATH.read_text())["jobs"]
    names = needed_jobs(jobs["backend"]) if job == "backend" else [job]
    return [step for name in names for step in jobs[name]["steps"]]


def shell_commands(run: str) -> list[ShellCommand]:
    """The simple commands of a workflow `run:` block, read by the Makefile scanner:
    each physical line becomes a recipe line, so a backslash continuation joins as
    it does in a recipe."""
    body = "\n".join(f"\t{line}" for line in run.strip().splitlines())
    return recipe_commands(f"_ci_step:\n{body}\n", "_ci_step")


def _step_commands(job: str, predicate) -> tuple[dict, list[ShellCommand]]:
    for step in _ci_steps(job):
        commands = shell_commands(str(step.get("run", "")))
        if any(predicate(c) for c in commands):
            return step, commands
    raise AssertionError(f"ci.yml's {job} job has no step the guard expects")


def _until_redirect(words: tuple[str, ...]) -> tuple[str, ...]:
    for index, word in enumerate(words):
        if word.startswith((">", "<")):
            return words[:index]
    return words


def ci_lock_check() -> tuple[str, ...]:
    _, commands = _step_commands("backend", lambda c: c.words[:2] == ("uv", "lock"))
    return next(c.words for c in commands if c.words[:2] == ("uv", "lock"))


def _redirect_target(words: tuple[str, ...]) -> str | None:
    """The file a command's stdout goes to, written `> file` or `>file`; else None."""
    for index, word in enumerate(words):
        if word == ">" and index + 1 < len(words):
            return words[index + 1]
        if word.startswith(">") and not word.startswith(">>") and len(word) > 1:
            return word[1:]
    return None


def _option_value(words: tuple[str, ...], option: str) -> str | None:
    return words[words.index(option) + 1] if option in words[:-1] else None


def _in_image(words: tuple[str, ...]) -> tuple[str, ...] | None:
    """What a `docker run --rm <image> ...` runs inside the image, up to its
    redirect; None for any other command."""
    if words[:2] != ("docker", "run") or "--rm" not in words[:-1]:
        return None
    return _until_redirect(words[words.index("--rm") + 2 :])


def ci_image_check() -> tuple[
    tuple[str, ...], tuple[tuple[str, ...], ...], tuple[str, ...], frozenset[str]
]:
    """(the uv export words, every command run inside the image in step order, the
    one of them whose output the script reads as --image-inspect, the --allow set)."""
    # The lint steps name the script too; the check is the step that runs uv export.
    _, commands = _step_commands("backend", lambda c: c.words[:2] == ("uv", "export"))
    export = next(_until_redirect(c.words) for c in commands if c.words[:2] == ("uv", "export"))
    runs = [c.words for c in commands if _in_image(c.words) is not None]
    script = next(c.words for c in commands if LOCK_SCRIPT in c.words)
    inspect_file = _option_value(script, "--image-inspect")
    inspect = next((_in_image(r) for r in runs if _redirect_target(r) == inspect_file), None)
    assert inspect is not None, "ci.yml's script reads no --image-inspect file a docker run writes"
    return export, tuple(_in_image(r) for r in runs), inspect, _allowed(script)


def ci_package_lock_check() -> tuple[ShellCommand, ShellCommand]:
    _, commands = _step_commands("frontend", lambda c: c.words[:2] == ("git", "diff"))
    install = next(c for c in commands if c.words[:2] == ("npm", "install"))
    diff = next(c for c in commands if c.words[:2] == ("git", "diff"))
    return install, diff


def ci_tz_run() -> tuple[str, ShellCommand]:
    """(the zone, the vitest command) of ci.yml's frontend step that sets TZ."""
    for step in _ci_steps("frontend"):
        zone = (step.get("env") or {}).get("TZ")
        if zone:
            commands = shell_commands(str(step["run"]))
            return str(zone), next(c for c in commands if c.words[:1] == ("npm",))
    raise AssertionError("ci.yml's frontend job has no step that sets TZ")


def _allowed(words: tuple[str, ...]) -> frozenset[str]:
    return frozenset(words[i + 1] for i, w in enumerate(words[:-1]) if w == "--allow")


# The backend shards (issue #1773).

RESULTS = ("success", "failure", "cancelled", "skipped", "")
_SUITE_TARGET = re.compile(r"(test|coverage)(-[A-Za-z0-9_-]+)?")
_SHARD_MAKE_OPTION = re.compile(r"-j\d+|-Otarget")
_RESULT_EXPRESSION = re.compile(r"\$\{\{\s*needs\.([A-Za-z0-9_-]+)\.result\s*\}\}")
_XML_REPORT = "--cov-report=xml:"
# Keys that reach every step below them: a variable make or bash obeys, another shell.
_REACHES_EVERY_STEP = ("env", "defaults")
# actions/checkout's inputs that change no checked-out file.
_CHECKOUT_INPUTS = {"fetch-depth", "fetch-tags", "persist-credentials", "show-progress"}


def needed_jobs(job: dict) -> list[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else list(needs)


def _condition(value: object) -> str:
    """An `if:` with its `${{ }}` wrapper and its spacing taken out."""
    text = str(value).strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    return " ".join(text.split())


def _has_timeout(job: dict) -> bool:
    minutes = job.get("timeout-minutes")
    return isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0


def verdict(step: dict, results: dict[str, str]) -> int:
    """The exit status of the `backend` job's script for these shard results, run the way
    a runner runs a `run:` with no `shell:` (`bash -e`). A job that is not needed has an
    empty result, as in GitHub's `needs` context."""
    env = {
        name: _RESULT_EXPRESSION.sub(lambda m: results.get(m[1], ""), str(value))
        for name, value in (step.get("env") or {}).items()
    }
    env["PATH"] = os.environ["PATH"]
    return subprocess.run(
        ["bash", "-e", "-c", step["run"]], env=env, capture_output=True, timeout=30
    ).returncode


def _reaching_keys(where: str, holder: dict) -> list[str]:
    return [
        f"{where} sets {key}, which reaches every step below it: allow it in this guard by "
        "exact name, with the reason, if it is needed"
        for key in _REACHES_EVERY_STEP
        if key in holder
    ]


def aggregate_problems(workflow: dict) -> list[str]:
    """What is wrong with the `backend` job itself, and with ci.yml's top level."""
    jobs = workflow["jobs"]
    job = jobs.get("backend")
    if job is None:
        return ["ci.yml has no job backend"]
    problems = _reaching_keys("ci.yml's top level", workflow) + _reaching_keys("backend", job)
    problems += [
        f"backend sets {key}" for key in ("name", "strategy", "continue-on-error") if key in job
    ]
    if _condition(job.get("if")) != "always()":
        problems.append(f"backend's if: is {job.get('if')!r}, not always()")
    if not _has_timeout(job):
        problems.append("backend sets no timeout-minutes")
    needs = needed_jobs(job)
    if not needs:
        return [*problems, "backend needs no shard"]
    problems += [f"backend needs {n}, which is no job" for n in needs if n not in jobs]
    problems += [
        f"backend does not need {n}" for n in jobs if n.startswith("backend-") and n not in needs
    ]
    steps = job.get("steps") or []
    if len(steps) != 1 or not {"run"} <= set(steps[0]) <= {"name", "env", "run"}:
        return [*problems, "backend's one step is not a plain run: script"]
    values = [str(v) for v in (steps[0].get("env") or {}).values()]
    if "${{" in steps[0]["run"] or any("${{" in _RESULT_EXPRESSION.sub("", v) for v in values):
        return [*problems, "backend reads an expression other than a needed job's result"]
    for results in itertools.product(RESULTS, repeat=len(needs)):
        passed = verdict(steps[0], dict(zip(needs, results))) == 0
        if passed != all(r == "success" for r in results):
            said = "passes" if passed else "fails"
            problems.append(f"backend {said} for {dict(zip(needs, results))}")
    return problems


def _calls_make(step: dict) -> bool:
    commands = shell_commands(str(step.get("run") or ""))
    return any(c.words[:1] == ("make",) for c in commands)


def _step_problems(name: str, step: dict) -> list[str]:
    """What is wrong with any one step of a shard, in either mode."""
    problems = []
    if "continue-on-error" in step:
        problems.append(f"{name} has a step with continue-on-error")
    if "env" in step and _calls_make(step):
        problems.append(
            f"{name} has a step that calls make with an env: allow the variable in this "
            "guard by exact name, with the reason, if it is needed"
        )
    if str(step.get("uses", "")).lower().startswith("actions/checkout@"):
        problems += [
            f"{name}'s checkout sets {key}, which may change what is checked out"
            for key in step.get("with") or {}
            if key not in _CHECKOUT_INPUTS
        ]
    return problems


def suite_target(step: dict) -> tuple[str | None, list[str]]:
    """(the make target of a suite step, what is wrong with the step); (None, []) for a
    step that calls make with no suite target."""
    commands = shell_commands(str(step.get("run") or ""))
    calls = [c for c in commands if c.words[:1] == ("make",)]
    targets = [w for c in calls for w in c.words[1:] if _SUITE_TARGET.fullmatch(w)]
    if not targets:
        return None, []
    problems = []
    if set(step) - {"name", "if", "run"} or _condition(step.get("if")) != FULL_RUN:
        problems.append("is not a plain step under exactly the full-run condition")
    words = [w for w in commands[0].words[1:] if not _SHARD_MAKE_OPTION.fullmatch(w)]
    if (
        len(commands) != 1
        or commands[0].env
        or not _counts(commands[0])
        or sorted(words) != sorted([targets[0], "COV_XML=1"])
    ):
        problems.append("is not one make call of one target with COV_XML=1")
    return targets[0], problems


def suite_commands(target: str) -> list[str]:
    """The suite commands `make -n TARGET COV_XML=1` prints from the real Makefile."""
    return printed_commands(make_dry_run(target, "COV_XML=1", extra={}))


def gate_suite_target(text: str) -> str:
    """The one target the release gate's parallel backend phase gives its make."""
    words = recipe_commands(text, "_gate-backend-coverage")[-1].words
    after = words[words.index("${MAKE}") + 1 :]
    (target,) = [w for w in after if not w.startswith("-") and not _ASSIGNMENT.match(w)]
    return target


def _upload_problems(name: str, steps: list[dict], suite_index: int) -> list[str]:
    uploads = [
        (i, s)
        for i, s in enumerate(steps)
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
        and (s.get("with") or {}).get("path") == "coverage-*.xml"
    ]
    if len(uploads) != 1:
        return [f"{name} writes coverage reports and has {len(uploads)} steps uploading them"]
    index, step = uploads[0]
    if index < suite_index or _condition(step.get("if")) != f"always() && {FULL_RUN}":
        return [f"{name}'s coverage upload does not always follow its suites"]
    return []


def shard_problems(workflow: dict, commands_of=suite_commands, gate: str | None = None):
    """What is wrong with the shard jobs, against the suites of the gate's target."""
    jobs = workflow["jobs"]
    problems, ran = [], Counter()
    for name in needed_jobs(jobs.get("backend") or {}):
        job = jobs.get(name) or {}
        steps = job.get("steps") or []
        problems += [
            f"{name} sets {key}" for key in ("if", "strategy", "continue-on-error") if key in job
        ]
        problems += _reaching_keys(name, job)
        problems += [problem for s in steps for problem in _step_problems(name, s)]
        if not _has_timeout(job):
            problems.append(f"{name} sets no timeout-minutes")
        suites = []
        for index, step in enumerate(steps):
            if has_conjunct(step.get("if"), DOCS_ONLY_RUN):
                continue
            target, wrong = suite_target(step)
            problems += [f"{name}'s suite step {w}" for w in wrong]
            if target is not None:
                suites.append((index, target))
        if len(suites) != 1:
            problems.append(f"{name} has {len(suites)} suite steps, not 1")
        for index, target in suites:
            commands = commands_of(target)
            ran.update(commands)
            if any(_XML_REPORT in c for c in commands):
                problems += _upload_problems(name, steps, index)
    wanted = Counter(commands_of(gate or gate_suite_target(MAKEFILE_PATH.read_text())))
    problems += [f"no shard runs: {c}" for c in (wanted - ran)]
    problems += [f"a shard runs beyond the gate's suites: {c}" for c in (ran - wanted)]
    artifacts = Counter(
        (s.get("with") or {}).get("name", "artifact")
        for j in jobs.values()
        for s in j.get("steps") or []
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    )
    problems += [f"{n} steps upload the artifact {a}" for a, n in artifacts.items() if n > 1]
    return problems


def jobs_called_backend(workflows: dict[str, dict]) -> list[str]:
    """Every job, of any workflow, whose check is named `backend`."""
    return [
        f"{file}: {job_id}"
        for file, workflow in sorted(workflows.items())
        for job_id, job in workflow["jobs"].items()
        if job.get("name", job_id) == "backend"
    ]


# The Makefile.


def _called_target(command: ShellCommand) -> str | None:
    """The single target a sub-make call runs, when the call really runs it and
    passes its failure on; None for anything else."""
    words = command.words
    if not any(words[: len(m)] == m for m in _MAKE_WORDS) or command.env:
        return None
    targets = []
    for word in words[1:]:
        if _ASSIGNMENT.match(word):
            return None
        if _HARMLESS_MAKE_OPTION.fullmatch(word):
            continue
        if not _MAKE_TARGET_WORD.fullmatch(word) or word.startswith("-"):
            return None
        targets.append(word)
    return targets[0] if len(targets) == 1 else None


def _counts(command: ShellCommand) -> bool:
    return command.failure_fails_the_recipe and not command.after_an_exit


def reachable_commands(text: str, target: str, depth: int = 0) -> list[ShellCommand]:
    """Every command that counts, in the order the target runs it, each counting
    sub-make call followed by what its target runs (two levels down). A target with a
    target-specific SHELL, or with no explicit rule, contributes nothing."""
    if target_specific_shell_lines(text, target):
        return []
    try:
        commands = recipe_commands(text, target)
    except StopIteration:
        return []
    found: list[ShellCommand] = []
    for command in commands:
        if not _counts(command):
            continue
        found.append(command)
        called = _called_target(command)
        if called is not None and depth < _MAX_DEPTH:
            found.extend(reachable_commands(text, called, depth + 1))
    return found


def _first(commands: list[ShellCommand], predicate) -> int | None:
    return next((i for i, c in enumerate(commands) if predicate(c)), None)


def lock_check_problems(text: str, target: str) -> list[str]:
    commands = reachable_commands(text, target)
    lock = _first(commands, lambda c: c.words == ci_lock_check() and not c.env)
    sync = _first(commands, lambda c: c.words[:2] == ("uv", "sync"))
    if lock is None:
        return [f"{target} does not run `{' '.join(ci_lock_check())}`"]
    if sync is not None and sync < lock:
        return [f"{target} runs `uv sync` before `{' '.join(ci_lock_check())}`"]
    return []


_SCRIPT_RUNNERS = (
    ("python3",),
    ("python",),
    ("uv", "run", "python"),
    ("uv", "run", "--frozen", "python"),
)


def image_check_problems(text: str) -> list[str]:
    export, inside, inspect, allowed = ci_image_check()
    commands = reachable_commands(text, "everything")
    build = _first(commands, lambda c: c.words[:3] == ("docker", "compose", "build"))
    stack = _first(commands, lambda c: _called_target(c) == "_master-stack-up")

    def runs_script(c: ShellCommand) -> bool:
        runner = c.words[: c.words.index(LOCK_SCRIPT)] if LOCK_SCRIPT in c.words else None
        return runner in _SCRIPT_RUNNERS and _allowed(c.words) == allowed

    runs = {
        command: _first(commands, lambda c, command=command: _in_image(c.words) == command)
        for command in inside
    }
    steps = {
        "uv export": _first(commands, lambda c: _until_redirect(c.words) == export),
        **{f"docker run --rm <image> {' '.join(cmd)}": i for cmd, i in runs.items()},
        LOCK_SCRIPT: _first(commands, runs_script),
    }
    problems = [
        f"everything does not run ci.yml's {name} step" for name, i in steps.items() if i is None
    ]
    if problems:
        return problems
    if build is None:
        return ["everything runs no `docker compose build`"]
    if min(steps.values()) < build:
        problems.append("the image check runs before everything's `docker compose build`")
    if stack is not None and max(steps.values()) > stack:
        problems.append("the image check runs after the gate stack starts")
    if not all(steps["uv export"] < i < steps[LOCK_SCRIPT] for i in runs.values()):
        problems.append("the image check's commands are out of order")
    run_words = [commands[i].words for i in runs.values()]
    if len({w[w.index("--rm") + 1] for w in run_words}) > 1:
        problems.append("the image check's in-image commands do not run one image")
    inspect_file = _redirect_target(commands[runs[inspect]].words)
    if inspect_file is None or (
        _option_value(commands[steps[LOCK_SCRIPT]].words, "--image-inspect") != inspect_file
    ):
        problems.append(
            "the image check's script is not passed, as --image-inspect, the file "
            f"`{' '.join(inspect)}` writes inside the image"
        )
    return problems


def package_lock_problems(text: str) -> list[str]:
    install, diff = ci_package_lock_check()
    commands = reachable_commands(text, "everything")
    build = _first(commands, lambda c: c.words == ("npm", "run", "build") and c.cwd == install.cwd)
    found_install = _first(commands, lambda c: c.words == install.words and c.cwd == install.cwd)
    found_diff = _first(commands, lambda c: c.words == diff.words and c.cwd == diff.cwd)
    if found_install is None or found_diff is None:
        return [
            f"everything does not run `{' '.join(install.words)}` then "
            f"`{' '.join(diff.words)}` in {install.cwd}/"
        ]
    if build is None:
        return ["everything runs no `npm run build`"]
    if not build < found_install < found_diff:
        return ["the package-lock check does not run after the frontend build, install first"]
    return []


def tz_problems(text: str) -> list[str]:
    zone, vitest = ci_tz_run()
    commands = reachable_commands(text, "everything")
    if (
        _first(
            commands,
            lambda c: (
                c.words == vitest.words and c.cwd == vitest.cwd and dict(c.env).get("TZ") == zone
            ),
        )
        is None
    ):
        return [f"everything does not run `{' '.join(vitest.words)}` with TZ={zone} on it"]
    return []


def all_problems(text: str) -> list[str]:
    return [
        *lock_check_problems(text, "master-quick"),
        *lock_check_problems(text, "everything"),
        *image_check_problems(text),
        *package_lock_problems(text),
        *tz_problems(text),
    ]


# The real tree.


def _ci() -> dict:
    return yaml.safe_load(CI_PATH.read_text())


def test_the_backend_check_passes_only_when_every_shard_passed():
    assert needed_jobs(_ci()["jobs"]["backend"]) == [
        "backend-guards",
        "backend-execution",
        "backend-rest",
    ]
    assert aggregate_problems(_ci()) == []


def test_only_one_job_of_any_workflow_is_the_backend_check():
    workflows = {p.name: yaml.safe_load(p.read_text()) for p in sorted(WORKFLOWS.glob("*.y*ml"))}
    assert {"ci.yml", "nightly.yml"} <= set(workflows)
    assert jobs_called_backend(workflows) == ["ci.yml: backend"]


def test_the_shards_run_the_gate_s_suites_each_once_with_the_same_commands():
    assert gate_suite_target(MAKEFILE_PATH.read_text()) == "coverage-parallel"
    assert shard_problems(_ci()) == []
    commands = suite_commands("coverage-parallel")
    assert len(commands) == 16
    assert all(" --durations=25 " in f"{c} " for c in commands), commands


def test_ci_still_has_every_check_this_guard_mirrors():
    assert ci_lock_check() == ("uv", "lock", "--check")
    export, inside, inspect, allowed = ci_image_check()
    assert export[:4] == ("uv", "export", "--frozen", "--package")
    assert inside == (("pip", "list", "--format=freeze"), ("pip", "inspect"))
    assert inspect == ("pip", "inspect")
    assert allowed == {"herd-ai-orchestrator", "herd-common", "pip"}
    install, diff = ci_package_lock_check()
    assert (install.cwd, diff.words[-1]) == ("frontend", "package-lock.json")
    assert ci_tz_run()[0] == "America/Los_Angeles"


def test_master_quick_checks_the_lock_before_syncing():
    assert lock_check_problems(MAKEFILE_PATH.read_text(), "master-quick") == []


def test_everything_checks_the_lock_before_syncing():
    assert lock_check_problems(MAKEFILE_PATH.read_text(), "everything") == []


def test_everything_checks_the_built_image_against_the_lock():
    assert image_check_problems(MAKEFILE_PATH.read_text()) == []


def test_everything_checks_package_lock_after_the_frontend_build():
    assert package_lock_problems(MAKEFILE_PATH.read_text()) == []


def test_everything_runs_vitest_in_ci_non_utc_zone():
    assert tz_problems(MAKEFILE_PATH.read_text()) == []


# The scan on synthetic Makefiles: a sound one, then one way per case of naming a
# check without running it.

_LOCK = "\tuv lock --check\n"
_SYNC = "\tuv sync --all-extras\n"
_REST = (
    "\tcd frontend && npm run build\n"
    "\tcd frontend && npm install && git diff --exit-code -- package-lock.json\n"
    "\t$(MAKE) test-frontend-tz\n"
    "\tdocker compose build\n"
    "\t$(MAKE) check-image-lock\n"
    "\t@ok=0; $(MAKE) _master-stack-up && ok=1\n"
)
_HELPERS = (
    "test-frontend-tz:\n"
    "\tcd frontend && TZ=America/Los_Angeles npm test\n"
    "\n"
    "check-image-lock:\n"
    "\t@img=$$(docker compose config --images ai-orchestrator); \\\n"
    "\t\ttmp=$$(mktemp -d); \\\n"
    "\t\tuv export --frozen --package herd-ai-orchestrator --no-hashes \\\n"
    "\t\t\t--no-emit-workspace --no-default-groups --no-header --no-annotate \\\n"
    '\t\t\t> "$$tmp/a.txt" && \\\n'
    '\t\tdocker run --rm "$$img" pip list --format=freeze > "$$tmp/b.txt" && \\\n'
    '\t\tdocker run --rm "$$img" pip inspect > "$$tmp/c.json" && \\\n'
    f'\t\tuv run --frozen python {LOCK_SCRIPT} "$$tmp/a.txt" "$$tmp/b.txt" \\\n'
    '\t\t\t--image-inspect "$$tmp/c.json" \\\n'
    "\t\t\t--allow herd-ai-orchestrator --allow herd-common --allow pip\n"
    "\n"
    "_master-stack-up:\n"
    "\tdocker compose -p gate up -d --build\n"
)


def _synthetic(everything: str = _LOCK + _SYNC + _REST, quick: str = _LOCK + _SYNC) -> str:
    return (
        f"master-quick:  ## fast\n{quick}\n"
        f"everything: gate-clean  ## full\n{everything}\n"
        f"{_HELPERS}\n"
        "gate-clean:\n\t@true\n"
    )


def test_scan_accepts_the_sound_synthetic_makefile():
    assert all_problems(_synthetic()) == []


_LIST_RUN = '\t\tdocker run --rm "$$img" pip list --format=freeze > "$$tmp/b.txt" && \\\n'
_INSPECT_RUN = '\t\tdocker run --rm "$$img" pip inspect > "$$tmp/c.json" && \\\n'

HONEST_IMAGE_CHECKS = {
    "inspect run before list run": _synthetic().replace(
        _LIST_RUN + _INSPECT_RUN, _INSPECT_RUN + _LIST_RUN
    ),
    "inspect file renamed": _synthetic().replace("$$tmp/c.json", "$$tmp/marker-env.json"),
    "inspect redirect written without a space": _synthetic().replace(
        'pip inspect > "$$tmp/c.json"', 'pip inspect >"$$tmp/c.json"'
    ),
    "script run by python3": _synthetic().replace("uv run --frozen python ", "python3 "),
    "script run by bare uv run": _synthetic().replace("uv run --frozen python ", "uv run python "),
}


@pytest.mark.parametrize("case", sorted(HONEST_IMAGE_CHECKS))
def test_scan_accepts_an_honest_image_check_variant(case: str):
    assert image_check_problems(HONEST_IMAGE_CHECKS[case]) == []


def test_scan_accepts_the_tz_run_inline():
    rest = _REST.replace(
        "\t$(MAKE) test-frontend-tz\n", "\tcd frontend && TZ=America/Los_Angeles npm test\n"
    )
    assert tz_problems(_synthetic(everything=_LOCK + _SYNC + rest)) == []


FALSE_PASSES = {
    "master-quick: no lock check": _synthetic(quick=_SYNC),
    "master-quick: lock check after sync": _synthetic(quick=_SYNC + _LOCK),
    "master-quick: lock check commented out": _synthetic(quick="\t# uv lock --check\n" + _SYNC),
    "master-quick: lock check in an echo": _synthetic(quick='\techo "uv lock --check"\n' + _SYNC),
    "everything: no lock check": _synthetic(everything=_SYNC + _REST),
    "everything: lock check after sync": _synthetic(everything=_SYNC + _LOCK + _REST),
    "everything: lock check failure dropped": _synthetic(
        everything="\tuv lock --check || true\n" + _SYNC + _REST
    ),
    "everything: lock check errors ignored": _synthetic(
        everything="\t-uv lock --check\n" + _SYNC + _REST
    ),
    "everything: lock check behind an exit": _synthetic(
        everything="\ttrue || exit 0; uv lock --check\n" + _SYNC + _REST
    ),
    "image check not called": _synthetic(
        everything=_LOCK + _SYNC + _REST.replace("\t$(MAKE) check-image-lock\n", "")
    ),
    "image check called as a dry run": _synthetic(
        everything=_LOCK + _SYNC + _REST.replace("check-image-lock", "-n check-image-lock")
    ),
    "image check call assigns SHELL": _synthetic(
        everything=_LOCK + _SYNC + _REST.replace("check-image-lock", "check-image-lock SHELL=true")
    ),
    "image check before the build": _synthetic(
        everything=_LOCK
        + _SYNC
        + _REST.replace("\tdocker compose build\n\t$(MAKE) check-image-lock\n", "").replace(
            "\t@ok=0", "\t$(MAKE) check-image-lock\n\tdocker compose build\n\t@ok=0"
        )
    ),
    "image check after the stack starts": _synthetic(
        everything=_LOCK
        + _SYNC
        + _REST.replace("\t$(MAKE) check-image-lock\n", "")
        + "\t$(MAKE) check-image-lock\n"
    ),
    "image check drops an --allow": _synthetic().replace(" --allow pip", ""),
    "image check inspects the host": _synthetic().replace(
        'docker run --rm "$$img" pip inspect', "python3 -m pip inspect"
    ),
    "image check drops the list run": _synthetic().replace(_LIST_RUN, ""),
    "image check without --image-inspect": _synthetic().replace(
        '\t\t\t--image-inspect "$$tmp/c.json" \\\n', ""
    ),
    "image check reads another file as --image-inspect": _synthetic().replace(
        '--image-inspect "$$tmp/c.json"', '--image-inspect "$$tmp/b.txt"'
    ),
    "image check inspect run writes elsewhere": _synthetic().replace(
        'pip inspect > "$$tmp/c.json"', 'pip inspect > "$$tmp/d.json"'
    ),
    "image check inspects another image": _synthetic().replace(
        'docker run --rm "$$img" pip inspect', "docker run --rm python:3.15 pip inspect"
    ),
    "image check inspect run after the script": _synthetic()
    .replace(_INSPECT_RUN, "")
    .replace(
        "--allow pip\n",
        '--allow pip && \\\n\t\tdocker run --rm "$$img" pip inspect > "$$tmp/c.json"\n',
        1,
    ),
    "image check with a target-specific SHELL": _synthetic()
    + "check-image-lock: SHELL := /bin/true\n",
    "image check script status dropped": _synthetic().replace(
        "--allow pip\n", "--allow pip || true\n"
    ),
    "no package-lock diff": _synthetic().replace(
        " && git diff --exit-code -- package-lock.json", ""
    ),
    "package-lock diff without --exit-code": _synthetic().replace(
        "git diff --exit-code --", "git diff --"
    ),
    "package-lock check outside frontend/": _synthetic().replace(
        "\tcd frontend && npm install", "\tnpm install"
    ),
    "package-lock check before the build": _synthetic(
        everything=_LOCK
        + _SYNC
        + _REST.replace("\tcd frontend && npm run build\n", "").replace(
            "\t$(MAKE) test-frontend-tz\n",
            "\t$(MAKE) test-frontend-tz\n\tcd frontend && npm run build\n",
        )
    ),
    "tz run not called": _synthetic(
        everything=_LOCK + _SYNC + _REST.replace("\t$(MAKE) test-frontend-tz\n", "")
    ),
    "tz run under UTC": _synthetic().replace("TZ=America/Los_Angeles", "TZ=UTC"),
    "tz exported, not on the command": _synthetic().replace(
        "\tcd frontend && TZ=America/Los_Angeles npm test",
        "\texport TZ=America/Los_Angeles; cd frontend && npm test",
    ),
    "tz run is watch mode": _synthetic().replace(
        "TZ=America/Los_Angeles npm test", "TZ=America/Los_Angeles npm run test:watch"
    ),
}


# The words each case's refusal must carry, so a case cannot pass on an unrelated
# problem the synthetic edit happened to cause.
_EXPECTED = {
    "master-quick": "master-quick",
    "everything": "uv lock --check",
    "image check": "image check|uv export|docker run|" + LOCK_SCRIPT,
    "package-lock": "package-lock",
    "no package-lock": "package-lock",
    "tz": "TZ=America/Los_Angeles",
}


@pytest.mark.parametrize("case", sorted(FALSE_PASSES))
def test_scan_refuses_a_check_that_does_not_run(case: str):
    problems = all_problems(FALSE_PASSES[case])
    needles = next(v for k, v in _EXPECTED.items() if case.startswith(k)).split("|")
    assert any(needle in problem for problem in problems for needle in needles), (case, problems)


# The in-image cases each name their own refusal, not just any image-check problem.
_IMAGE_CASE_PROBLEM = {
    "image check inspects the host": "does not run ci.yml's docker run --rm <image> pip inspect",
    "image check drops the list run": "does not run ci.yml's docker run --rm <image> pip list",
    "image check without --image-inspect": "is not passed, as --image-inspect",
    "image check reads another file as --image-inspect": "is not passed, as --image-inspect",
    "image check inspect run writes elsewhere": "is not passed, as --image-inspect",
    "image check inspects another image": "do not run one image",
    "image check inspect run after the script": "commands are out of order",
}


@pytest.mark.parametrize("case", sorted(_IMAGE_CASE_PROBLEM))
def test_scan_names_the_in_image_refusal(case: str):
    problems = image_check_problems(FALSE_PASSES[case])
    assert any(_IMAGE_CASE_PROBLEM[case] in problem for problem in problems), (case, problems)


# The shard scans on synthetic workflows: honest variants, then broken ones.

_SUITES_OF = {
    "coverage-parallel": ["root", f"exec {_XML_REPORT}e", f"rest {_XML_REPORT}r"],
    "coverage-shard-guards": ["root"],
    "test-root": ["root"],
    "coverage-shard-execution": [f"exec {_XML_REPORT}e"],
    "coverage-shard-rest": [f"rest {_XML_REPORT}r"],
}


def _upload(name: str) -> dict:
    return {
        "if": f"always() && {FULL_RUN}",
        "uses": "actions/upload-artifact@abc",
        "with": {"name": f"coverage-report-{name}", "path": "coverage-*.xml"},
    }


def _shard(name: str, *steps: dict) -> dict:
    run = f"make -j4 coverage-shard-{name} COV_XML=1"
    return {"timeout-minutes": 30, "steps": [{"name": "s", "if": FULL_RUN, "run": run}, *steps]}


def _shards(edit=lambda jobs: None, **top) -> dict:
    """A sound workflow with the real `backend` job, after `edit` changed its jobs, with
    the keys `top` at its top level."""
    jobs = {
        "backend-guards": _shard("guards", {"if": DOCS_ONLY_RUN, "run": "make test-root"}),
        "backend-execution": _shard("execution", _upload("execution")),
        "backend-rest": _shard("rest", _upload("rest")),
        "backend": _ci()["jobs"]["backend"],
        "frontend": {"steps": [{"run": "make test-frontend"}]},
    }
    edit(jobs)
    return {**top, "jobs": jobs}


def _scan(workflow: dict) -> list[str]:
    return [
        *aggregate_problems(workflow),
        *shard_problems(workflow, lambda t: _SUITES_OF.get(t, [t]), "coverage-parallel"),
    ]


_ALL_NEEDS = "${{ needs.backend-guards.result }} ${{ needs.backend-execution.result }} "
_ALL_NEEDS += "${{needs.backend-rest.result}}"


def _verdict(jobs: dict, run: str, **env: str) -> None:
    jobs["backend"]["steps"] = [{"run": run, "env": env}]


def _one_shard(jobs: dict) -> None:
    del jobs["backend-guards"], jobs["backend-execution"]
    jobs["backend"]["needs"] = "backend-rest"
    jobs["backend-rest"]["steps"][0]["run"] = "make -Otarget -j2 coverage-parallel COV_XML=1"
    _verdict(jobs, '[ "$R" = success ]', R="${{ needs.backend-rest.result }}")


def _checkout(job: str, **inputs):
    step = {"uses": "actions/checkout@abc", "with": inputs}
    return lambda jobs: jobs[job]["steps"].insert(0, step)


def _reorder(jobs: dict) -> None:
    for name, job in jobs.items():
        jobs[name] = dict(reversed(job.items()))


HONEST_SHARDS = {
    "as it is": lambda j: None,
    "always() in an expression": lambda j: j["backend"].update({"if": "${{ always() }}"}),
    "needs in another order": lambda j: j["backend"]["needs"].reverse(),
    "another way to compare": lambda j: _verdict(
        j, '[ "$ALL" = "success success success" ]', ALL=_ALL_NEEDS
    ),
    "one shard for everything": _one_shard,
    "another timeout": lambda j: j["backend-rest"].update({"timeout-minutes": 50}),
    "a step that runs no suite": lambda j: j["backend-guards"]["steps"].insert(
        0, {"if": FULL_RUN, "run": "make check-herd-common-closure"}
    ),
    "keys in another order": _reorder,
    "a checkout with inputs that change no file": _checkout(
        "backend-rest", **{"persist-credentials": False, "fetch-depth": 2, "show-progress": False}
    ),
    "an env on a step that calls no make": lambda j: j["backend-rest"]["steps"].insert(
        0, {"if": FULL_RUN, "run": "uv sync --all-extras", "env": {"UV_LINK_MODE": "copy"}}
    ),
    "an env and defaults on a job that is no shard": lambda j: j["frontend"].update(
        env={"TZ": "UTC"}, defaults={"run": {"working-directory": "frontend"}}
    ),
}


@pytest.mark.parametrize("case", sorted(HONEST_SHARDS))
def test_the_shard_scan_accepts_an_honest_layout(case: str):
    assert _scan(_shards(HONEST_SHARDS[case])) == []


def _set(job: str, **values):
    return lambda jobs: jobs[job].update({k.replace("_", "-"): v for k, v in values.items()})


def _suite_step(job: str, **values):
    return lambda jobs: jobs[job]["steps"][0].update(
        {k.replace("_", "-"): v for k, v in values.items()}
    )


_NOT_FAILURE = 'case "$ALL" in *failure*) exit 1;; esac'
_NOT_PLAIN = "is not a plain step under exactly the full-run condition"
_NOT_ONE_CALL = "is not one make call of one target with COV_XML=1"
_DRY_RUN = {"MAKEFLAGS": "n"}
_NO_SHELL = {"run": {"shell": "true {0}"}}

BROKEN_SHARDS = {
    "no backend job": (lambda j: j.pop("backend"), "ci.yml has no job backend"),
    "backend without if": (lambda j: j["backend"].pop("if"), "if: is None, not always()"),
    "backend if not cancelled": (_set("backend", **{"if": "!cancelled()"}), "not always()"),
    "backend if with a conjunct": (
        _set("backend", **{"if": "always() && github.event_name == 'push'"}),
        "not always()",
    ),
    "backend renamed": (_set("backend", name="Backend"), "backend sets name"),
    "backend in a matrix": (_set("backend", strategy={"matrix": {}}), "backend sets strategy"),
    "backend failure ignored": (
        _set("backend", continue_on_error=True),
        "backend sets continue-on-error",
    ),
    "backend needs nothing": (_set("backend", needs=[]), "backend needs no shard"),
    "backend needs no such job": (
        lambda j: j["backend"]["needs"].append("backend-more"),
        "backend needs backend-more, which is no job",
    ),
    "a shard not needed": (
        lambda j: j["backend"]["needs"].remove("backend-rest"),
        "backend does not need backend-rest",
    ),
    "a shard not needed, its suites": (
        lambda j: j["backend"]["needs"].remove("backend-rest"),
        "no shard runs: rest",
    ),
    "a new shard not needed": (
        lambda j: j.update({"backend-more": _shard("more")}),
        "backend does not need backend-more",
    ),
    "a needed shard the script does not read": (
        lambda j: j["backend"]["steps"][0]["env"].pop("REST"),
        "backend fails for",
    ),
    "a shard's result read twice": (
        lambda j: j["backend"]["steps"][0]["env"].update(
            REST=j["backend"]["steps"][0]["env"]["GUARDS"]
        ),
        "'backend-rest': 'failure'}",
    ),
    "only failure fails, skipped": (
        lambda j: _verdict(j, _NOT_FAILURE, ALL=_ALL_NEEDS),
        "'backend-rest': 'skipped'}",
    ),
    "only failure fails, cancelled": (
        lambda j: _verdict(j, _NOT_FAILURE, ALL=_ALL_NEEDS),
        "'backend-rest': 'cancelled'}",
    ),
    "the script always passes": (lambda j: _verdict(j, "true"), "backend passes for"),
    "the script always fails": (lambda j: _verdict(j, "false"), "backend fails for"),
    "the script holds an expression": (
        lambda j: _verdict(j, "${{ contains(needs.*.result, 'failure') && 'false' || 'true' }}"),
        "an expression other than",
    ),
    "the environment holds another expression": (
        lambda j: _verdict(j, "exit $BAD", BAD="${{ contains(needs.*.result, 'failure') }}"),
        "an expression other than",
    ),
    "the verdict step may fail": (
        lambda j: j["backend"]["steps"][0].update({"continue-on-error": True}),
        "not a plain run: script",
    ),
    "the verdict step has a condition": (
        lambda j: j["backend"]["steps"][0].update({"if": "failure()"}),
        "not a plain run: script",
    ),
    "a shard with a condition": (_set("backend-rest", **{"if": "x"}), "backend-rest sets if"),
    "a shard in a matrix": (
        _set("backend-rest", strategy={"matrix": {"x": []}}),
        "backend-rest sets strategy",
    ),
    "a shard whose failure is ignored": (
        _set("backend-rest", continue_on_error=True),
        "backend-rest sets continue-on-error",
    ),
    "a step whose failure is ignored": (
        lambda j: j["backend-guards"]["steps"].append({"run": "x", "continue-on-error": True}),
        "backend-guards has a step with continue-on-error",
    ),
    "a shard without a timeout": (
        lambda j: j["backend-rest"].pop("timeout-minutes"),
        "backend-rest sets no timeout-minutes",
    ),
    "a shard without its suites": (
        lambda j: j["backend-rest"]["steps"].pop(0),
        "backend-rest has 0 suite steps, not 1",
    ),
    "a suite in two shards": (
        _suite_step("backend-rest", run="make coverage-shard-execution COV_XML=1"),
        "a shard runs beyond the gate's suites: exec",
    ),
    "a suite twice in one shard": (
        lambda j: j["backend-guards"]["steps"].append({"if": FULL_RUN, "run": "make test-root"}),
        "backend-guards has 2 suite steps, not 1",
    ),
    "a suite step that never runs": (
        _suite_step("backend-rest", **{"if": f"{FULL_RUN} && false"}),
        _NOT_PLAIN,
    ),
    "a suite step with an environment": (
        _suite_step("backend-rest", env={"PYTEST_ADDOPTS": "-x"}),
        _NOT_PLAIN,
    ),
    "a suite failure dropped": (
        _suite_step("backend-rest", run="make coverage-shard-rest COV_XML=1 || true"),
        _NOT_ONE_CALL,
    ),
    "a dry run": (
        _suite_step("backend-rest", run="make -n coverage-shard-rest COV_XML=1"),
        _NOT_ONE_CALL,
    ),
    "a suite failure kept going": (
        _suite_step("backend-rest", run="make -i coverage-shard-rest COV_XML=1"),
        _NOT_ONE_CALL,
    ),
    "no XML report": (_suite_step("backend-rest", run="make coverage-shard-rest"), _NOT_ONE_CALL),
    "another variable": (
        _suite_step("backend-rest", run="make coverage-shard-rest COV_XML=1 SERVICES=acl"),
        _NOT_ONE_CALL,
    ),
    "no upload": (
        lambda j: j["backend-rest"]["steps"].pop(1),
        "backend-rest writes coverage reports and has 0 steps uploading them",
    ),
    "an upload before the suites": (
        lambda j: j["backend-rest"]["steps"].reverse(),
        "backend-rest's coverage upload does not always follow its suites",
    ),
    "an upload only when green": (
        lambda j: j["backend-rest"]["steps"][1].update({"if": FULL_RUN}),
        "backend-rest's coverage upload does not always follow its suites",
    ),
    "two uploads under one name": (
        lambda j: j["backend-rest"]["steps"][1]["with"].update(name="coverage-report-execution"),
        "2 steps upload the artifact coverage-report-execution",
    ),
    "an env on backend": (_set("backend", env={"BASH_ENV": "x"}), "backend sets env,"),
    "defaults on backend": (_set("backend", defaults=_NO_SHELL), "backend sets defaults,"),
    "an env on a shard": (_set("backend-rest", env=_DRY_RUN), "backend-rest sets env,"),
    "defaults on a shard": (
        _set("backend-rest", defaults=_NO_SHELL),
        "backend-rest sets defaults,",
    ),
    "an env on the docs-only make step": (
        lambda j: j["backend-guards"]["steps"][1].update(env=_DRY_RUN),
        "backend-guards has a step that calls make with an env",
    ),
    "an env on a make step that runs no suite": (
        lambda j: j["backend-guards"]["steps"].append(
            {"if": FULL_RUN, "run": "make check-herd-common-closure", "env": _DRY_RUN}
        ),
        "backend-guards has a step that calls make with an env",
    ),
    "a checkout of another commit": (
        _checkout("backend-rest", ref="main"),
        "backend-rest's checkout sets ref,",
    ),
    "a checkout of another repository": (
        _checkout("backend-guards", repository="someone/fork"),
        "backend-guards's checkout sets repository,",
    ),
    "a checkout of some files": (
        _checkout("backend-execution", **{"sparse-checkout": "services"}),
        "backend-execution's checkout sets sparse-checkout,",
    ),
    "a checkout to another directory": (
        _checkout("backend-rest", path="elsewhere"),
        "backend-rest's checkout sets path,",
    ),
}

# Broken keys at the workflow's top level, beside sound jobs.
BROKEN_TOPS = {
    "an env at the top": ({"env": _DRY_RUN}, "ci.yml's top level sets env,"),
    "defaults at the top": ({"defaults": _NO_SHELL}, "ci.yml's top level sets defaults,"),
}


@pytest.mark.parametrize("case", sorted(BROKEN_SHARDS))
def test_the_shard_scan_refuses_a_broken_layout(case: str):
    edit, expected = BROKEN_SHARDS[case]
    problems = _scan(_shards(edit))
    assert any(expected in p for p in problems), (case, problems)


@pytest.mark.parametrize("case", sorted(BROKEN_TOPS))
def test_the_shard_scan_refuses_a_broken_top_level(case: str):
    top, expected = BROKEN_TOPS[case]
    problems = _scan(_shards(**top))
    assert any(expected in p for p in problems), (case, problems)


def test_the_job_name_scan_sees_an_id_and_a_name_in_any_workflow():
    workflows = {
        "a.yml": {"jobs": {"backend": {}, "x": {"name": "backend"}, "y": {}}},
        "b.yml": {"jobs": {"backend": {"name": "other"}, "z": {"name": "backend"}}},
    }
    assert jobs_called_backend(workflows) == ["a.yml: backend", "a.yml: x", "b.yml: z"]
