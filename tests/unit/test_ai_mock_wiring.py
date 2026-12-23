"""Static pin: every stack that decides a result runs on the AI mock (issue #1408).

No stack, no Docker: this parses the Makefile with the recipe scanner of
tests/unit/test_pg_live_gate_wiring.py (`recipe_lines`, `recipe_commands`), the
workflows and compose files with `yaml`, and infra/ai-mock/ai_mock.py with `ast`.

Why: on 2026-11-29 `make everything` went red twice on one model-dependent test each
time and green the third time with no code change. The gates, ci.yml's integration
job, and nightly.yml's full-stack job now layer docker-compose.ai-mock.yml over the
two default compose files, which points the ai-orchestrator at the scripted mock and
fixes the AI settings a test depends on as literals, so no `.env` and no model can
change a result. The real-model tests are the opt-in `make test-integration-ai`
(tests/unit/test_ai_model_marker_wiring.py keeps it out of the gates).

What it pins:

- The Makefile's `TEST_STACK_COMPOSE_FILE` is exactly
  `docker-compose.yml:docker-compose.override.yml:docker-compose.ai-mock.yml`, and
  every file it names exists.
- `master` and `everything` each have ONE logical recipe line (one shell) holding
  their stack sub-makes (`_master-stack-up`, `test-integration`, `test-e2e`), and in
  it the command `export COMPOSE_FILE=$(TEST_STACK_COMPOSE_FILE)` comes before the
  `_master-stack-up` call, with no command after it in that line that assigns,
  exports, or unsets COMPOSE_FILE (on the command itself or as a word of it).
- `everything` calls `_gate-ai-mock-off` in that line after `test-e2e-seeded` and
  before `ok=1`, passing its failure on. The purpose steps (issue #2076) are in that
  line too, in this order: `_gate-purpose-drain`, `_gate-purpose-check`,
  `_gate-ai-mock-off`, `_gate-purpose-report`, then `ok=1`, so the backlog is drained
  and checked while the ai-orchestrator still answers from the mock. After the drain
  the line runs no sub-make but the three later steps and `test-e2e-stop`
  (AFTER_THE_DRAIN), so the drain follows every suite phase, the load run included.
  The drain, the check, and the off step each pass their failure on (the scanner's
  rule: not the right side of `||` or `|`, only `&&` after them in every enclosing
  list, no `-` prefix, no `exit` or `exec` ahead of them) and are called as a bare
  `$(MAKE) <target>`: no option such as `-i` or `-n`, no assignment on the call. Each
  of the three purpose targets has exactly one rule line, and its recipe runs exactly
  `uv run python scripts/purpose_drain.py` with its mode (`drain`, `check`, or
  `report`), no assignment on it, nothing else; the drain's and the check's failure
  fails their recipe, and the report's recipe line starts with `-`, so its failure
  never does (the script also exits 0 in that mode). `_gate-ai-mock-off` runs exactly
  `$(GATE_COMPOSE) -f <each file of TEST_STACK_COMPOSE_FILE but the mock's> up -d
  --no-deps --remove-orphans --wait --wait-timeout 120` followed by every service
  docker-compose.ai-mock.yml overrides other than ai-mock itself, so the stack left
  up returns to `.env`'s settings for each of them, and the recipe fails unless each
  is healthy within 120 seconds.
- `dev`, `prod`, and `up` mention neither COMPOSE_FILE nor the mock file.
- ci.yml's `integration` job and nightly.yml's `full-stack` job set `COMPOSE_FILE` to
  the same value in their job `env`; no other job, no step, and no workflow-level
  `env` sets it.
- Every stack job is one of those two. A job is a stack job when a line of a step's
  `run:` (read as below, each line cut into commands at every word made only of `&`,
  `|`, `;`, and parentheses, leading `NAME=value` words dropped) runs `docker compose ... up`
  with no `-f`/`--file` naming a file under `infra/` (the lab stacks), `make` with
  one of the targets `test-integration`, `test-e2e`, `test-e2e-seeded`,
  `test-smoke`, or `_ci-stack-up` (the CI stack start, issue #2039), or `pytest`
  with an argument under `tests/integration` or `tests/e2e`. No existing job runs a
  stack without the mock, so the exemption list STACK_JOBS_WITHOUT_THE_MOCK is
  empty.
- Every workflow step that runs pytest over `tests/integration/` passes exactly one
  `-m`, `not ai_model` (a `run:` is read line by line after its backslash
  continuations are joined, each line split as a shell would, or on whitespace when
  it does not split).
- docker-compose.ai-mock.yml: neither default compose file defines `ai-mock`; it
  builds from `./infra/ai-mock` and publishes no port; every service's `environment`
  there is a mapping of literals (no value holds a `$`); the ai-orchestrator's names
  a known provider, a base URL of `http://ai-mock:<LISTEN_PORT>` (with `/v1` for
  openai_compat), and AI_MODEL equal to the mock's MODEL, and it depends on ai-mock
  being healthy. The settings the mock stack tests depend on (PINNED_SETTINGS: the
  assistant's tool loop cap and write and docs tools, purpose classification, the
  reservations reconciler interval, and the purpose categories) hold exactly the
  listed values; the categories are the reservations service's default list.
- The stack tests' helpers (tests/integration/_ai_helpers.py) take a stack to be on the
  mock exactly when COMPOSE_FILE, split on COMPOSE_PATH_SEPARATOR or `:`, names a file
  called docker-compose.ai-mock.yml, and there expect the mock file's literal settings
  over the environment's, as the container gets them.

Limits: the files are read as text, not run. COMPOSE_FILE set in `.env` (which
compose and the tests also read), a `-f` on a command inside a sub-make, and an
environment variable of the caller are not seen; a step `env:` is read only as a
mapping. A stack job is recognised only by the commands listed above, spelled out in
the workflow: a script file, a `uses:` action, or a make target other than those four
that starts a stack is not seen, and a `docker compose -f docker-compose.yml up` in a
job with the mock (an explicit `-f` outranks COMPOSE_FILE) counts as on the mock. The
scanner's own Limits in test_pg_live_gate_wiring.py apply; for the purpose steps that
means `.IGNORE`, `MAKEFLAGS` set in the Makefile, a global `SHELL` or `.SHELLFLAGS`,
and a command behind `false &&` are not seen. Read conservatively: an honest option on
a purpose step's call (`$(MAKE) -s _gate-purpose-drain`), an assignment on it, and a
recipe spelled another way (`uv run --frozen python ...`) are refused. The order and
AFTER_THE_DRAIN rules read sub-make commands in source order, so a phase run by a
script or a sub-make's own recipe after the drain is not seen. The detector tests
below run the scans on a synthetic recipe and on mutants of the real Makefile, one
change each, in both directions.
"""

from __future__ import annotations

import ast
import re
import shlex

import pytest
import yaml

from .test_pg_live_gate_wiring import (
    _TARGET_SPECIFIC,
    MAKEFILE_PATH,
    REPO_ROOT,
    ShellCommand,
    recipe_commands,
    recipe_lines,
)

MOCK_FILE = "docker-compose.ai-mock.yml"
EXPECTED_FILES = ["docker-compose.yml", "docker-compose.override.yml", MOCK_FILE]
VARIABLE = "TEST_STACK_COMPOSE_FILE"
EXPORT_WORDS = ("export", f"COMPOSE_FILE=${{{VARIABLE}}}")
GATES = ("master", "everything")
STACK_CALLS = ("_master-stack-up", "test-integration", "test-e2e")
OFF_TARGET = "_gate-ai-mock-off"
DRAIN_TARGET = "_gate-purpose-drain"
CHECK_TARGET = "_gate-purpose-check"
REPORT_TARGET = "_gate-purpose-report"
# Each purpose step's script mode, and whether its failure must fail its recipe.
PURPOSE_STEPS = {
    DRAIN_TARGET: ("drain", True),
    CHECK_TARGET: ("check", True),
    REPORT_TARGET: ("report", False),
}
# The only sub-make targets everything's stack line may run after the drain: the
# steps that follow it, and test-e2e-stop, which stops the Selenium container and
# books no reservation.
AFTER_THE_DRAIN = {CHECK_TARGET, OFF_TARGET, REPORT_TARGET, "test-e2e-stop"}
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
JOBS_WITH_THE_MOCK = {("ci.yml", "integration"), ("nightly.yml", "full-stack")}
# Jobs that run a stack without the mock on purpose, each with its reason. None does
# today: ci.yml's nos-dialect job starts only the NOS lab (`make nos-up`, compose
# files under infra/), and backend, frontend, and codeql start no stack.
STACK_JOBS_WITHOUT_THE_MOCK: dict[tuple[str, str], str] = {}
STACK_MAKE_TARGETS = {
    "test-integration",
    "test-e2e",
    "test-e2e-seeded",
    "test-smoke",
    "_ci-stack-up",
}
STACK_TEST_DIRS = ("tests/integration", "tests/e2e")
# A shell word made only of these characters ends one command and starts the next
# (`&&`, `||`, `;`, `|`, `&`, parentheses, and their runs such as `;;` or `&&(`).
_SEPARATOR_CHARACTERS = set("&|;()")
_MAKE_WORDS = {"${MAKE}", "${SUBMAKE}", "make"}


# --- The Makefile -------------------------------------------------------------------


def stack_file_value(makefile_text: str) -> str | None:
    found = re.search(rf"^{VARIABLE}\s*:=\s*(\S+)\s*$", makefile_text, re.MULTILINE)
    return found.group(1) if found else None


def _commands_of_line(line: str) -> list[ShellCommand]:
    return recipe_commands(f"line:\n\t{line}\n", "line")


def _sub_make_index(commands: list[ShellCommand], target: str) -> int | None:
    for index, command in enumerate(commands):
        if command.words and command.words[0] in _MAKE_WORDS and target in command.words[1:]:
            return index
    return None


def _touches_compose_file(command: ShellCommand) -> bool:
    if any(name == "COMPOSE_FILE" for name, _ in command.env):
        return True
    return any(word == "COMPOSE_FILE" or word.startswith("COMPOSE_FILE=") for word in command.words)


def gate_problems(makefile_text: str) -> list[str]:
    problems = []
    for gate in GATES:
        lines = [
            line
            for line in recipe_lines(makefile_text, gate)
            if _sub_make_index(_commands_of_line(line), "_master-stack-up") is not None
        ]
        if len(lines) != 1:
            problems.append(f"{gate} has {len(lines)} recipe lines calling _master-stack-up")
            continue
        commands = _commands_of_line(lines[0])
        missing = [t for t in STACK_CALLS if _sub_make_index(commands, t) is None]
        if missing:
            problems.append(f"{gate}'s stack line does not call {missing}")
        exports = [i for i, c in enumerate(commands) if c.words == EXPORT_WORDS]
        up = _sub_make_index(commands, "_master-stack-up")
        if not exports or exports[0] > up:
            problems.append(f"{gate} does not export COMPOSE_FILE=$({VARIABLE}) before its stack")
            continue
        later = [c.words for c in commands[exports[0] + 1 :] if _touches_compose_file(c)]
        if later:
            problems.append(f"{gate} changes COMPOSE_FILE after exporting it: {later}")
        if gate == "everything":
            problems.extend(_off_problems(commands))
    return problems


def _sub_make_targets(command: ShellCommand) -> list[str]:
    """The targets a sub-make command names (its words after the make word that are
    neither an option nor a `NAME=value` assignment); empty for any other command."""
    if not command.words or command.words[0] not in _MAKE_WORDS:
        return []
    return [w for w in command.words[1:] if not w.startswith("-") and "=" not in w]


def _off_problems(commands: list[ShellCommand]) -> list[str]:
    off = _sub_make_index(commands, OFF_TARGET)
    seeded = _sub_make_index(commands, "test-e2e-seeded")
    ok = next((i for i, c in enumerate(commands) if ("ok", "1") in c.env), None)
    if off is None:
        return [f"everything does not call {OFF_TARGET}"]
    problems = []
    if seeded is None or off < seeded:
        problems.append(f"everything calls {OFF_TARGET} before its seeded e2e pass")
    if ok is None or ok < off:
        problems.append(f"everything sets ok=1 before {OFF_TARGET}")
    steps = {t: _sub_make_index(commands, t) for t in (DRAIN_TARGET, CHECK_TARGET, REPORT_TARGET)}
    for target, index in steps.items():
        if index is None:
            problems.append(f"everything does not call {target}")
    drain, check, report = steps[DRAIN_TARGET], steps[CHECK_TARGET], steps[REPORT_TARGET]
    order = [drain, check, off, report, ok]
    if None not in order and order != sorted(order):
        problems.append(
            f"everything does not run {DRAIN_TARGET}, {CHECK_TARGET}, {OFF_TARGET}, "
            f"{REPORT_TARGET}, and ok=1 in that order"
        )
    if drain is not None:
        late = [
            target
            for command in commands[drain + 1 :]
            for target in _sub_make_targets(command)
            if target not in AFTER_THE_DRAIN
        ]
        if late:
            problems.append(f"everything runs {late} after {DRAIN_TARGET}")
    for target in (OFF_TARGET, DRAIN_TARGET, CHECK_TARGET):
        index = off if target == OFF_TARGET else steps[target]
        if index is None:
            continue
        command = commands[index]
        if not command.failure_fails_the_recipe or command.after_an_exit:
            problems.append(f"everything drops the failure of {target}")
        if command.env or command.words[1:] != (target,):
            problems.append(
                f"everything calls {target} as {command.words} with {command.env}, "
                f"not as a bare sub-make"
            )
    return problems


def _rule_lines(makefile_text: str, target: str) -> int:
    rule = re.compile(rf"^{re.escape(target)}\s*:(?!=)")
    return sum(
        1
        for line in makefile_text.splitlines()
        if rule.match(line) and not _TARGET_SPECIFIC.match(line)
    )


def purpose_step_problems(makefile_text: str) -> list[str]:
    """Each purpose step has one rule and runs the script in its own mode and nothing
    else; the drain's and the check's failure fails their recipe, the report's never
    does."""
    problems = []
    for target, (mode, must_fail) in PURPOSE_STEPS.items():
        rules = _rule_lines(makefile_text, target)
        if rules != 1:
            problems.append(f"{target} has {rules} rule lines, expected 1")
            if rules == 0:
                continue
        commands = recipe_commands(makefile_text, target)
        real = [c for c in commands if c.words or c.env]
        expected = ("uv", "run", "python", "scripts/purpose_drain.py", mode)
        if [(c.words, c.env) for c in real] != [(expected, ())]:
            problems.append(
                f"{target} runs {[(c.words, c.env) for c in real]}, expected {expected}"
            )
            continue
        command = real[0]
        if command.after_an_exit or command.failure_fails_the_recipe is not must_fail:
            problems.append(
                f"{target}'s failure {'does not fail' if must_fail else 'can fail'} its recipe"
            )
    return problems


def off_target_problems(
    makefile_text: str, mock_services: list[str], files: list[str]
) -> list[str]:
    try:
        commands = recipe_commands(makefile_text, OFF_TARGET)
    except StopIteration:
        return [f"there is no {OFF_TARGET} target"]
    flags = [w for f in files if f != MOCK_FILE for w in ("-f", f)]
    services = sorted(s for s in mock_services if s != "ai-mock")
    expected = (
        "${GATE_COMPOSE}",
        *flags,
        "up",
        "-d",
        "--no-deps",
        "--remove-orphans",
        "--wait",
        "--wait-timeout",
        "120",
    )
    real = [c.words for c in commands if c.words]
    if len(real) != 1 or real[0][: len(expected)] != expected:
        return [f"{OFF_TARGET} runs {real}, expected {expected} and the services"]
    if sorted(real[0][len(expected) :]) != services:
        return [
            f"{OFF_TARGET} recreates {sorted(real[0][len(expected) :])}, but {MOCK_FILE} "
            f"overrides {services}"
        ]
    return []


def dev_problems(makefile_text: str) -> list[str]:
    problems = []
    for target in ("dev", "prod", "up"):
        text = "\n".join(recipe_lines(makefile_text, target))
        if "COMPOSE_FILE" in text or MOCK_FILE in text or VARIABLE in text:
            problems.append(f"{target} names the AI mock stack")
    return problems


# --- The workflows ------------------------------------------------------------------


def _run_lines(step: dict) -> list[str]:
    return str(step.get("run") or "").replace("\\\n", " ").splitlines()


def _line_commands(line: str) -> list[list[str]]:
    """The commands of one shell line: its words cut at the shell's separators, each
    command without its leading `NAME=value` words. A line shlex cannot split is cut
    on whitespace."""
    try:
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = "#"
        words = list(lexer)
    except ValueError:
        words = line.split()
    commands: list[list[str]] = [[]]
    for word in words:
        if set(word) <= _SEPARATOR_CHARACTERS:
            commands.append([])
        else:
            commands[-1].append(word)
    result = []
    for command in commands:
        while command and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", command[0]):
            command = command[1:]
        if command:
            result.append(command)
    return result


def _compose_files(words: list[str]) -> list[str]:
    files = []
    for index, word in enumerate(words):
        if word in ("-f", "--file") and index + 1 < len(words):
            files.append(words[index + 1])
        elif word.startswith("--file="):
            files.append(word[len("--file=") :])
        elif word.startswith("-f") and len(word) > 2 and not word.startswith("--"):
            files.append(word[2:])
    return files


def _starts_a_stack(words: list[str]) -> bool:
    """Whether one command starts or tests a HERD stack (see the module docstring)."""
    if words[:2] == ["docker", "compose"] and "up" in words[2:]:
        return not any(f.startswith(("infra/", "./infra/")) for f in _compose_files(words))
    if words[0] == "make":
        return any(word in STACK_MAKE_TARGETS for word in words[1:])
    if "pytest" in words:
        return any(
            word.rstrip("/") == directory or word.startswith(directory + "/")
            for word in words
            for directory in STACK_TEST_DIRS
        )
    return False


def stack_steps(job: dict) -> list[str]:
    """The names of a job's steps that start or test a HERD stack."""
    return [
        str(step.get("name"))
        for step in job.get("steps") or []
        if any(_starts_a_stack(c) for line in _run_lines(step) for c in _line_commands(line))
    ]


def workflow_problems(workflows: dict[str, dict], value: str) -> list[str]:
    problems = []
    for name, data in sorted(workflows.items()):
        if "COMPOSE_FILE" in (data.get("env") or {}):
            problems.append(f"{name} sets COMPOSE_FILE for every job")
        for job_name, job in (data.get("jobs") or {}).items():
            job_value = (job.get("env") or {}).get("COMPOSE_FILE")
            wanted = (name, job_name) in JOBS_WITH_THE_MOCK
            if wanted and job_value != value:
                problems.append(f"{name} job {job_name} sets COMPOSE_FILE to {job_value!r}")
            if not wanted and job_value is not None:
                problems.append(f"{name} job {job_name} sets COMPOSE_FILE")
            stack = stack_steps(job)
            if stack and not wanted and (name, job_name) not in STACK_JOBS_WITHOUT_THE_MOCK:
                problems.append(f"{name} job {job_name} runs a stack ({stack}) without the AI mock")
            for step in job.get("steps") or []:
                if "COMPOSE_FILE" in (step.get("env") or {}) or "COMPOSE_FILE" in str(
                    step.get("run") or ""
                ):
                    problems.append(
                        f"{name} job {job_name} step {step.get('name')} sets COMPOSE_FILE"
                    )
                problems.extend(_integration_mark_problems(name, step))
    for name, job_name in sorted(JOBS_WITH_THE_MOCK):
        if job_name not in (workflows.get(name, {}).get("jobs") or {}):
            problems.append(f"{name} has no job {job_name}")
    return problems


def _integration_mark_problems(workflow: str, step: dict) -> list[str]:
    problems = []
    for line in _run_lines(step):
        if "pytest" not in line:
            continue
        try:
            words = shlex.split(line, comments=True)
        except ValueError:
            words = line.split()
        if "pytest" not in words or not any(w.rstrip("/") == "tests/integration" for w in words):
            continue
        marks = [
            words[i + 1] for i, w in enumerate(words[:-1]) if w == "-m" and words[i + 1] != "pytest"
        ]
        marks += [w[2:] for w in words if w.startswith("-m") and len(w) > 2]
        if marks != ["not ai_model"]:
            problems.append(
                f"{workflow} step {step.get('name')} runs the integration suite with marks "
                f"{marks}, expected exactly ['not ai_model']"
            )
    return problems


def _workflows() -> dict[str, dict]:
    return {path.name: yaml.safe_load(path.read_text()) for path in sorted(WORKFLOWS.glob("*.yml"))}


# --- The compose files --------------------------------------------------------------


def _module_constant(name: str):
    tree = ast.parse((REPO_ROOT / "infra" / "ai-mock" / "ai_mock.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"ai_mock.py assigns no {name}")


def compose_problems(mock: dict, defaults: list[dict], model: str, port: int) -> list[str]:
    problems = []
    for data in defaults:
        if "ai-mock" in (data.get("services") or {}):
            problems.append("a default compose file defines ai-mock")
    services = mock.get("services") or {}
    service = services.get("ai-mock") or {}
    if (service.get("build") or {}).get("context") != "./infra/ai-mock":
        problems.append("ai-mock does not build from ./infra/ai-mock")
    if service.get("ports"):
        problems.append("ai-mock publishes a port")
    for name, definition in services.items():
        values = (definition or {}).get("environment") or {}
        if not isinstance(values, dict):
            problems.append(f"the {name} environment is not a mapping")
            continue
        for key, value in values.items():
            if "$" in str(value):
                problems.append(f"{name} {key} is interpolated, not a literal")
    orchestrator = services.get("ai-orchestrator") or {}
    environment = orchestrator.get("environment") or {}
    if not isinstance(environment, dict):
        return problems
    provider = environment.get("AI_PROVIDER")
    suffix = {"anthropic": "", "openai_compat": "/v1"}.get(provider)
    if suffix is None:
        problems.append(f"AI_PROVIDER {provider!r} is not a provider")
    elif environment.get("AI_BASE_URL") != f"http://ai-mock:{port}{suffix}":
        problems.append(f"AI_BASE_URL {environment.get('AI_BASE_URL')!r} is not the mock")
    if environment.get("AI_MODEL") != model:
        problems.append(f"AI_MODEL {environment.get('AI_MODEL')!r} is not the mock's {model!r}")
    depends = (orchestrator.get("depends_on") or {}).get("ai-mock") or {}
    if depends.get("condition") != "service_healthy":
        problems.append("ai-orchestrator does not wait for a healthy ai-mock")
    return problems


# The settings the mock stack tests depend on, by service, and the literal each must
# hold in docker-compose.ai-mock.yml. The scripted write flow takes four tool loop
# rounds (ASSISTANT_MAX_TOOL_ITERATIONS); the purpose tests expect the mock to pick
# `qa_regression` or `other` from the category list (PURPOSE_CATEGORIES, equal to
# services/reservations/app/config.py's default, test below).
PINNED_SETTINGS = {
    ("ai-orchestrator", "AI_PURPOSE_CLASSIFICATION_ENABLED"): "true",
    ("ai-orchestrator", "AI_WRITE_TOOLS_ENABLED"): "true",
    ("ai-orchestrator", "AI_DOCS_MANUAL_ENABLED"): "true",
    ("ai-orchestrator", "ASSISTANT_MAX_TOOL_ITERATIONS"): "8",
    ("reservations", "PURPOSE_CLASSIFY_INTERVAL_SECONDS"): "86400",
    ("reservations", "PURPOSE_CATEGORIES"): (
        "qa_regression,support_case_replication,feature_development,customer_demo_poc,"
        "training,performance_benchmark,other"
    ),
}


def pinned_setting_problems(mock: dict) -> list[str]:
    services = mock.get("services") or {}
    problems = []
    for (service, key), value in sorted(PINNED_SETTINGS.items()):
        environment = (services.get(service) or {}).get("environment") or {}
        found = environment.get(key) if isinstance(environment, dict) else None
        if found != value:
            problems.append(f"{service} {key} is {found!r}, expected {value!r}")
    return problems


def _reservations_default_categories() -> list[str]:
    """services/reservations/app/config.py's purpose_categories default, read with ast
    (the service's package cannot be imported beside the others)."""
    path = REPO_ROOT / "services" / "reservations" / "app" / "config.py"
    for node in ast.walk(ast.parse(path.read_text())):
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "purpose_categories"
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("reservations config.py has no purpose_categories default")


def _compose(name: str) -> dict:
    return yaml.safe_load((REPO_ROOT / name).read_text())


# --- The real tree --------------------------------------------------------------------


def test_the_stack_compose_files_are_the_two_defaults_and_the_mock():
    value = stack_file_value(MAKEFILE_PATH.read_text())
    assert value is not None and value.split(":") == EXPECTED_FILES, value
    assert all((REPO_ROOT / name).is_file() for name in EXPECTED_FILES)


def test_both_gates_run_their_stack_on_the_mock_and_everything_leaves_it():
    assert gate_problems(MAKEFILE_PATH.read_text()) == []


def test_the_off_target_recreates_every_service_the_mock_file_overrides():
    problems = off_target_problems(
        MAKEFILE_PATH.read_text(), list(_compose(MOCK_FILE)["services"]), EXPECTED_FILES
    )
    assert problems == []


def test_the_dev_and_prod_stacks_never_name_the_mock():
    assert dev_problems(MAKEFILE_PATH.read_text()) == []


def test_the_purpose_steps_run_the_drain_script():
    assert purpose_step_problems(MAKEFILE_PATH.read_text()) == []


def test_the_ci_integration_and_nightly_jobs_run_on_the_mock():
    value = stack_file_value(MAKEFILE_PATH.read_text())
    assert workflow_problems(_workflows(), value) == []


def test_the_mock_compose_file_points_the_orchestrator_at_the_mock():
    problems = compose_problems(
        _compose(MOCK_FILE),
        [_compose("docker-compose.yml"), _compose("docker-compose.override.yml")],
        _module_constant("MODEL"),
        _module_constant("LISTEN_PORT"),
    )
    assert problems == []


# --- Detector tests: the scans on synthetic input ------------------------------------

_SOUND = """\
master: gate-clean
\t@trap '$(MAKE) _master-stack-down' EXIT INT TERM; \\
\t\texport COMPOSE_FILE=$(TEST_STACK_COMPOSE_FILE); \\
\t\t$(MAKE) _master-stack-up && \\
\t\t$(MAKE) test-integration COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \\
\t\t$(MAKE) test-e2e COMPOSE_PROJECT_NAME=$(GATE_PROJECT)

everything: gate-clean
\t@ok=0; trap 'true' EXIT INT TERM; \\
\t\texport COMPOSE_FILE=$(TEST_STACK_COMPOSE_FILE); \\
\t\t$(MAKE) _master-stack-up && \\
\t\t$(MAKE) test-integration COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \\
\t\t$(MAKE) test-e2e COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \\
\t\t$(MAKE) test-e2e-seeded COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \\
\t\t$(MAKE) _gate-purpose-drain && \\
\t\t$(MAKE) _gate-purpose-check && \\
\t\t$(MAKE) _gate-ai-mock-off && \\
\t\t$(MAKE) _gate-purpose-report && \\
\t\tok=1

_gate-ai-mock-off:
\t$(GATE_COMPOSE) -f docker-compose.yml -f docker-compose.override.yml up -d --no-deps \\
\t\t--remove-orphans --wait --wait-timeout 120 ai-orchestrator reservations

_gate-purpose-drain:
\tuv run python scripts/purpose_drain.py drain

_gate-purpose-check:
\tuv run python scripts/purpose_drain.py check

_gate-purpose-report:
\t-uv run python scripts/purpose_drain.py report

dev: certs
\tdocker compose up --build -d

prod: certs
\tdocker compose -f docker-compose.yml up --build -d

up: dev
"""


def test_scans_accept_the_sound_makefile():
    assert gate_problems(_SOUND) == []
    assert (
        off_target_problems(_SOUND, ["ai-mock", "ai-orchestrator", "reservations"], EXPECTED_FILES)
        == []
    )
    assert dev_problems(_SOUND) == []
    assert purpose_step_problems(_SOUND) == []


_EXPORT = "\t\texport COMPOSE_FILE=$(TEST_STACK_COMPOSE_FILE); \\\n"
_UP = "\t\t$(MAKE) _master-stack-up && \\\n"
_INTEGRATION = "\t\t$(MAKE) test-integration COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \\\n"
_TRAP = "\t@trap '$(MAKE) _master-stack-down' EXIT INT TERM; \\\n"
_OFF = "\t\t$(MAKE) _gate-ai-mock-off && \\\n"
_DRAIN = "\t\t$(MAKE) _gate-purpose-drain && \\\n"
_CHECK = "\t\t$(MAKE) _gate-purpose-check && \\\n"
_REPORT = "\t\t$(MAKE) _gate-purpose-report && \\\n"
_SEEDED = "\t\t$(MAKE) test-e2e-seeded COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \\\n"


# Each replacement hits the first occurrence, which is in master unless it names
# what only everything has.
@pytest.mark.parametrize(
    ("old", "new"),
    [
        # The export dropped, moved after the stack is up, or into its own line.
        (_EXPORT, ""),
        (_EXPORT + _UP, _UP + _EXPORT),
        (_TRAP + _EXPORT, "\t@export COMPOSE_FILE=$(TEST_STACK_COMPOSE_FILE)\n" + _TRAP),
        # The export spelled with another value, or undone later in the line.
        (_EXPORT, "\t\texport COMPOSE_FILE=docker-compose.yml; \\\n"),
        (_UP, _UP + "\t\tunset COMPOSE_FILE; \\\n"),
        (_INTEGRATION, _INTEGRATION.replace("$(MAKE)", "COMPOSE_FILE=docker-compose.yml $(MAKE)")),
        # everything leaves the stack on the mock, or says ok first.
        (_OFF, ""),
        (_OFF + _REPORT + "\t\tok=1", "\t\tok=1; \\\n" + _OFF + _REPORT.replace(" && \\", "")),
        (_OFF, "\t\t{ $(MAKE) _gate-ai-mock-off || true; } && \\\n"),
        # The purpose drain dropped, moved after the switch, before the seeded pass, or
        # before any other phase, or its failure dropped (issue #2076).
        (_DRAIN, ""),
        (_DRAIN + _CHECK + _OFF, _CHECK + _OFF + _DRAIN),
        (_SEEDED + _DRAIN, _DRAIN + _SEEDED),
        (_DRAIN, _DRAIN + "\t\t$(MAKE) test-load && \\\n"),
        (_DRAIN, "\t\t$(MAKE) _gate-purpose-drain || true; \\\n"),
        (_DRAIN, "\t\t$(MAKE) -i _gate-purpose-drain && \\\n"),
        (_DRAIN, "\t\tSEED_BASE_URL=https://elsewhere $(MAKE) _gate-purpose-drain && \\\n"),
        # The check dropped, moved after the switch or before the drain, or its
        # failure dropped.
        (_CHECK, ""),
        (_CHECK + _OFF, _OFF + _CHECK),
        (_DRAIN + _CHECK, _CHECK + _DRAIN),
        (_CHECK, "\t\t$(MAKE) _gate-purpose-check; \\\n"),
        (_CHECK, "\t\t$(MAKE) -n _gate-purpose-check && \\\n"),
        # The report dropped, run before the switch, or after ok=1.
        (_REPORT, ""),
        (_OFF + _REPORT, _REPORT + _OFF),
        (_REPORT + "\t\tok=1", "\t\tok=1; \\\n" + _REPORT.replace(" && \\", "")),
    ],
    ids=[
        "no-export",
        "export-after-up",
        "export-in-another-shell",
        "export-other-value",
        "unset-later",
        "assigned-on-a-command",
        "never-off",
        "ok-before-off",
        "off-failure-dropped",
        "no-drain",
        "drain-after-off",
        "drain-before-seeded",
        "a-phase-after-the-drain",
        "drain-failure-dropped",
        "drain-with-a-make-option",
        "drain-with-an-assignment",
        "no-check",
        "check-after-off",
        "check-before-drain",
        "check-failure-dropped",
        "check-with-a-make-option",
        "no-report",
        "report-before-off",
        "report-after-ok",
    ],
)
def test_gate_scan_refuses_a_broken_gate(old: str, new: str):
    assert old in _SOUND, old
    assert gate_problems(_SOUND.replace(old, new, 1)), new


_RESTORE_SERVICES = ["ai-mock", "ai-orchestrator", "reservations"]


@pytest.mark.parametrize(
    ("services", "old", "new"),
    [
        (_RESTORE_SERVICES + ["config"], None, None),
        (_RESTORE_SERVICES, "-f docker-compose.override.yml ", ""),
        (_RESTORE_SERVICES, "--remove-orphans ", ""),
        (_RESTORE_SERVICES, " reservations\n", "\n"),
        (_RESTORE_SERVICES, "--wait --wait-timeout 120 ", ""),
        (_RESTORE_SERVICES, "--wait-timeout 120 ", ""),
        (_RESTORE_SERVICES, "--wait-timeout 120", "--wait-timeout 9000"),
    ],
    ids=[
        "a-service-left-on-the-mock",
        "a-default-file-missing",
        "orphans-left",
        "one-not-redone",
        "no-wait",
        "wait-without-its-timeout",
        "another-timeout",
    ],
)
def test_off_scan_refuses_a_partial_restore(services, old, new):
    text = _SOUND
    if old is not None:
        assert old in text
        text = text.replace(old, new, 1)
    assert off_target_problems(text, services, EXPECTED_FILES)


@pytest.mark.parametrize(
    ("target", "line"),
    [
        ("dev", "\tdocker compose up --build -d"),
        ("prod", "\tdocker compose -f docker-compose.yml up --build -d"),
    ],
)
def test_dev_scan_refuses_a_dev_stack_on_the_mock(target, line):
    text = _SOUND.replace(line, f"\tCOMPOSE_FILE=$(TEST_STACK_COMPOSE_FILE) {line.strip()}", 1)
    assert dev_problems(text) == [f"{target} names the AI mock stack"]


_VALUE = ":".join(EXPECTED_FILES)


def _workflow(job_env=None, step=None, job="integration", name="ci.yml") -> dict[str, dict]:
    sound = {
        "ci.yml": {"jobs": {"integration": {"env": {"COMPOSE_FILE": _VALUE}, "steps": []}}},
        "nightly.yml": {
            "jobs": {
                "full-stack": {
                    "env": {"COMPOSE_FILE": _VALUE},
                    "steps": [
                        {
                            "name": "Integration",
                            "run": (
                                'uv run pytest tests/integration/ -m "not ai_model" -p no:randomly'
                            ),
                        }
                    ],
                }
            }
        },
    }
    if job_env is not None:
        sound[name]["jobs"].setdefault(job, {"steps": []})["env"] = job_env
    if step is not None:
        sound[name]["jobs"].setdefault(job, {"steps": []})["steps"].append(step)
    return sound


def test_workflow_scan_accepts_the_sound_workflows():
    assert workflow_problems(_workflow(), _VALUE) == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"job_env": {}},
        {"job_env": {"COMPOSE_FILE": "docker-compose.yml"}},
        {"job_env": {"COMPOSE_FILE": _VALUE}, "job": "backend"},
        {"step": {"name": "s", "env": {"COMPOSE_FILE": "x"}}},
        {"step": {"name": "s", "run": "export COMPOSE_FILE=docker-compose.yml"}},
        {"step": {"name": "s", "run": "uv run pytest tests/integration/ -v"}},
        {"step": {"name": "s", "run": "uv run pytest tests/integration -m ai_model"}},
        {"step": {"name": "s", "run": 'pytest tests/integration/ -m "not ai_model" -m slow'}},
    ],
    ids=[
        "job-without-it",
        "job-with-another-value",
        "another-job-with-it",
        "step-env",
        "step-run",
        "integration-without-marks",
        "integration-with-ai_model",
        "integration-with-two-marks",
    ],
)
def test_workflow_scan_refuses_a_broken_workflow(kwargs):
    assert workflow_problems(_workflow(**kwargs), _VALUE)


def test_workflow_scan_refuses_compose_file_for_the_whole_workflow():
    workflows = _workflow()
    workflows["ci.yml"]["env"] = {"COMPOSE_FILE": _VALUE}
    assert workflow_problems(workflows, _VALUE) == ["ci.yml sets COMPOSE_FILE for every job"]


@pytest.mark.parametrize(
    "run",
    [
        "docker compose up -d",
        "docker compose -p herd up -d --build",
        "docker compose -f docker-compose.yml up -d",
        "make test-integration",
        "make test-e2e",
        "make test-e2e-seeded COMPOSE_PROJECT_NAME=x",
        "make test-smoke",
        "make _ci-stack-up",
        "HERD_BASE_URL=https://localhost make test-e2e",
        "cd frontend && make test-smoke",
        "(cd frontend&&(make test-smoke))",
        'uv run pytest tests/integration/ -v -m "not ai_model"',
        "uv run pytest tests/e2e/test_config_playwright.py::test_x -v",
        "set -e\nuv run pytest tests/e2e",
        "docker compose \\\n  up -d",
    ],
    ids=[
        "bare-compose-up",
        "compose-up-with-a-project",
        "compose-up-on-a-root-file",
        "make-test-integration",
        "make-test-e2e",
        "make-test-e2e-seeded",
        "make-test-smoke",
        "make-ci-stack-up",
        "after-an-assignment",
        "after-another-command",
        "in-a-subshell",
        "pytest-integration",
        "pytest-one-e2e-test",
        "on-a-later-line",
        "continued-line",
    ],
)
def test_workflow_scan_refuses_a_stack_job_without_the_mock(run):
    problems = workflow_problems(_workflow(step={"name": "s", "run": run}, job="other"), _VALUE)
    assert problems == ["ci.yml job other runs a stack (['s']) without the AI mock"], problems


@pytest.mark.parametrize(
    "run",
    [
        "docker compose -p herd-nos-test -f infra/nos-test/docker-compose.yml up -d",
        "docker compose --file=./infra/ldap-test/docker-compose.yml up -d",
        "docker compose build",
        "docker compose ps",
        "make nos-up",
        "make test-e2e-stop",
        "make test-contract",
        "make -j4 -Otarget coverage-shard-rest COV_XML=1",
        "uv run pytest services/auth/tests -q",
        "echo docker compose up -d",
    ],
    ids=[
        "lab-compose-up",
        "lab-compose-up-long-flag",
        "compose-build",
        "compose-ps",
        "make-nos-up",
        "make-test-e2e-stop",
        "make-test-contract",
        "make-coverage",
        "pytest-a-service-suite",
        "echo",
    ],
)
def test_workflow_scan_accepts_a_job_that_runs_no_stack(run):
    workflows = _workflow(step={"name": "s", "run": run}, job="other")
    assert workflow_problems(workflows, _VALUE) == []


def test_workflow_scan_reads_the_stack_steps_of_a_job_with_the_mock():
    job = _workflow()["nightly.yml"]["jobs"]["full-stack"]
    assert stack_steps(job) == ["Integration"]


def test_workflow_scan_lets_a_named_exemption_run_a_stack(monkeypatch):
    workflows = _workflow(step={"name": "s", "run": "docker compose up -d"}, job="other")
    monkeypatch.setitem(STACK_JOBS_WITHOUT_THE_MOCK, ("ci.yml", "other"), "a reason")
    assert workflow_problems(workflows, _VALUE) == []


_MOCK_FILE = {
    "services": {
        "ai-mock": {"build": {"context": "./infra/ai-mock"}},
        "ai-orchestrator": {
            "environment": {
                "AI_PROVIDER": "anthropic",
                "AI_BASE_URL": "http://ai-mock:8000",
                "AI_MODEL": "herd-ai-mock",
            },
            "depends_on": {"ai-mock": {"condition": "service_healthy"}},
        },
        "reservations": {"environment": {"PURPOSE_CLASSIFY_INTERVAL_SECONDS": "86400"}},
    }
}


def test_compose_scan_accepts_the_sound_mock_file():
    assert compose_problems(_MOCK_FILE, [{"services": {}}], "herd-ai-mock", 8000) == []


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("ai-mock", "ports"), ["127.0.0.1:8000:8000"]),
        (("ai-mock", "build"), {"context": "./elsewhere"}),
        (("ai-orchestrator", "environment", "AI_MODEL"), "${AI_MODEL:-herd-ai-mock}"),
        (("ai-orchestrator", "environment", "AI_MODEL"), "qwen"),
        (("ai-orchestrator", "environment", "AI_BASE_URL"), "http://bridge:8000"),
        (("ai-orchestrator", "environment", "AI_PROVIDER"), "openai_compat"),
        (("ai-orchestrator", "environment", "AI_PROVIDER"), "stub"),
        (("ai-orchestrator", "depends_on"), {}),
        (("reservations", "environment", "PURPOSE_CATEGORIES"), "${PURPOSE_CATEGORIES}"),
        (("reservations", "environment"), ["PURPOSE_CLASSIFY_INTERVAL_SECONDS=86400"]),
        (("ai-mock", "environment"), {"LOG_LEVEL": "${LOG_LEVEL:-INFO}"}),
        (("ai-orchestrator", "environment"), ["AI_MODEL=herd-ai-mock"]),
    ],
    ids=[
        "published-port",
        "other-context",
        "interpolated",
        "other-model",
        "other-url",
        "openai-without-v1",
        "unknown-provider",
        "no-health-wait",
        "interpolated-in-another-service",
        "another-service-environment-a-list",
        "interpolated-in-the-mock",
        "orchestrator-environment-a-list",
    ],
)
def test_compose_scan_refuses_a_broken_mock_file(path, value):
    import copy

    data = copy.deepcopy(_MOCK_FILE)
    node = data["services"]
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    assert compose_problems(data, [{"services": {}}], "herd-ai-mock", 8000)


def test_the_mock_file_pins_the_settings_the_mock_tests_depend_on():
    assert pinned_setting_problems(_compose(MOCK_FILE)) == []


def test_the_pinned_categories_are_the_reservations_default():
    pinned = PINNED_SETTINGS[("reservations", "PURPOSE_CATEGORIES")]
    assert pinned.split(",") == _reservations_default_categories()


@pytest.mark.parametrize(
    ("service", "key", "value"),
    [
        ("ai-orchestrator", "ASSISTANT_MAX_TOOL_ITERATIONS", "3"),
        ("ai-orchestrator", "ASSISTANT_MAX_TOOL_ITERATIONS", None),
        ("reservations", "PURPOSE_CATEGORIES", "qa_regression,other"),
        ("reservations", "PURPOSE_CATEGORIES", None),
        ("ai-orchestrator", "AI_WRITE_TOOLS_ENABLED", "false"),
    ],
    ids=["cap-lowered", "cap-missing", "categories-cut", "categories-missing", "write-tools-off"],
)
def test_the_pin_scan_refuses_a_changed_setting(service, key, value):
    import copy

    data = copy.deepcopy(_compose(MOCK_FILE))
    environment = data["services"][service]["environment"]
    if value is None:
        del environment[key]
    else:
        environment[key] = value
    assert pinned_setting_problems(data) == [
        f"{service} {key} is {value!r}, expected {PINNED_SETTINGS[(service, key)]!r}"
    ]


def test_compose_scan_refuses_the_mock_in_a_default_file():
    defaults = [{"services": {"ai-mock": {"image": "x"}}}]
    assert compose_problems(_MOCK_FILE, defaults, "herd-ai-mock", 8000) == [
        "a default compose file defines ai-mock"
    ]


# --- How the stack tests learn they are on the mock (tests/integration/_ai_helpers.py) ---


@pytest.mark.parametrize(
    ("compose_file", "separator", "active"),
    [
        (_VALUE, None, True),
        ("docker-compose.yml:/abs/path/docker-compose.ai-mock.yml", None, True),
        ("docker-compose.yml;docker-compose.ai-mock.yml", ";", True),
        ("docker-compose.yml:docker-compose.override.yml", None, False),
        ("docker-compose.ai-mock.yml.bak", None, False),
        ("", None, False),
        (None, None, False),
    ],
    ids=[
        "the-gate-value",
        "a-path",
        "another-separator",
        "defaults",
        "a-lookalike",
        "empty",
        "unset",
    ],
)
def test_the_helpers_read_the_mock_from_compose_file(monkeypatch, compose_file, separator, active):
    from tests.integration import _ai_helpers

    if compose_file is None:
        monkeypatch.delenv("COMPOSE_FILE", raising=False)
    else:
        monkeypatch.setenv("COMPOSE_FILE", compose_file)
    if separator is None:
        monkeypatch.delenv("COMPOSE_PATH_SEPARATOR", raising=False)
    else:
        monkeypatch.setenv("COMPOSE_PATH_SEPARATOR", separator)
    assert _ai_helpers.ai_mock_active() is active


def test_on_the_mock_the_helpers_expect_the_mock_files_values_over_the_environment(monkeypatch):
    from tests.integration import _ai_helpers

    monkeypatch.setenv("AI_PROVIDER", "openai_compat")
    monkeypatch.setenv("AI_MODEL", "qwen-from-env")
    monkeypatch.setenv("AI_BASE_URL", "")
    monkeypatch.setenv("UPLOAD_MAX_FILES", "7")
    monkeypatch.setenv("COMPOSE_FILE", _VALUE)
    environment = _compose(MOCK_FILE)["services"]["ai-orchestrator"]["environment"]
    assert _ai_helpers.stack_ai_setting("AI_MODEL") == environment["AI_MODEL"]
    assert _ai_helpers.stack_ai_setting("AI_PROVIDER") == environment["AI_PROVIDER"]
    assert _ai_helpers.ai_provider_configured() is True
    # A setting the mock file does not fix comes from the environment.
    assert _ai_helpers.stack_ai_setting("UPLOAD_MAX_FILES") == "7"

    monkeypatch.delenv("COMPOSE_FILE")
    assert _ai_helpers.stack_ai_setting("AI_MODEL") == "qwen-from-env"
    assert _ai_helpers.ai_provider_configured() is False


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("\tuv run python scripts/purpose_drain.py drain\n", ""),
        ("purpose_drain.py drain\n", "purpose_drain.py check\n"),
        ("purpose_drain.py check\n", "purpose_drain.py drain\n"),
        ("purpose_drain.py drain\n", "purpose_drain.py drain || true\n"),
        ("purpose_drain.py drain\n", "purpose_drain.py drain --seconds 99999\n"),
        ("_gate-purpose-check:\n", "_gate-purpose-chek:\n"),
        ("_gate-purpose-report:\n", "_gate-purpose-reprt:\n"),
        (
            "\tuv run python scripts/purpose_drain.py drain\n",
            "\t-uv run python scripts/purpose_drain.py drain\n",
        ),
        (
            "\tuv run python scripts/purpose_drain.py check\n",
            "\t-uv run python scripts/purpose_drain.py check\n",
        ),
        (
            "\t-uv run python scripts/purpose_drain.py report\n",
            "\tuv run python scripts/purpose_drain.py report\n",
        ),
        (
            "\tuv run python scripts/purpose_drain.py drain\n",
            "\tSEED_BASE_URL=https://elsewhere uv run python scripts/purpose_drain.py drain\n",
        ),
        (
            "\tuv run python scripts/purpose_drain.py drain\n",
            "\texit 0\n\tuv run python scripts/purpose_drain.py drain\n",
        ),
        ("up: dev\n", "up: dev\n\n_gate-purpose-drain:\n\t@true\n"),
    ],
    ids=[
        "drain-runs-nothing",
        "drain-checks",
        "check-drains",
        "drain-or-true",
        "drain-other-bound",
        "no-check-target",
        "no-report-target",
        "drain-failure-ignored",
        "check-failure-ignored",
        "report-can-fail",
        "drain-with-an-assignment",
        "drain-after-an-exit",
        "drain-defined-twice",
    ],
)
def test_purpose_step_scan_refuses_another_command(old: str, new: str):
    assert old in _SOUND, old
    assert purpose_step_problems(_SOUND.replace(old, new, 1)), new


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "\tuv run python scripts/purpose_drain.py drain\n",
            "\t@uv run python scripts/purpose_drain.py drain\n",
        ),
        (
            "\tuv run python scripts/purpose_drain.py check\n",
            "\tuv  run  python scripts/purpose_drain.py   check\n",
        ),
        ("_gate-purpose-drain:\n", "# The drain.\n_gate-purpose-drain:\n"),
    ],
    ids=["an-at-prefix", "extra-spaces", "a-comment-above"],
)
def test_purpose_step_scan_accepts_an_honest_spelling(old: str, new: str):
    assert old in _SOUND, old
    assert purpose_step_problems(_SOUND.replace(old, new, 1)) == []


# --- Mutants of the real Makefile ----------------------------------------------------
#
# The scans above run on a small synthetic recipe; these run them on the real Makefile
# with one change each, so a scan that reads the synthetic recipe right but the real
# one wrong (the real line holds every phase, the load `if`, and test-e2e-stop) fails
# here. Each change asserts its text is in the Makefile, so a Makefile edit that moves
# one of these lines fails loudly instead of leaving a mutant that changes nothing.

_REAL_DRAIN = "\t\t$(MAKE) _gate-purpose-drain && \\\n"
_REAL_CHECK = "\t\t$(MAKE) _gate-purpose-check && \\\n"
_REAL_OFF = "\t\t$(MAKE) _gate-ai-mock-off && \\\n"
_REAL_REPORT = "\t\t$(MAKE) _gate-purpose-report && \\\n"
_REAL_SEEDED = "\t\t$(MAKE) test-e2e-seeded COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \\\n"
_REAL_LOAD_IF = '\t\t[ "$$sig" = 0 ] && if [ "$(EVERYTHING_LOAD)" != "0" ]; then \\\n'
_REAL_INTEGRATION = "\t\t$(MAKE) test-integration COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \\\n"
_REAL_STOP = (
    '\t\t[ "$$sig" = 0 ] && $(MAKE) test-e2e-stop COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \\\n'
)
_REAL_NOLOAD = "\t$(MAKE) everything EVERYTHING_LOAD=0\n"
_REAL_DRAIN_RECIPE = "\tuv run python scripts/purpose_drain.py drain\n"
_REAL_CHECK_RECIPE = "\tuv run python scripts/purpose_drain.py check\n"
_REAL_REPORT_RECIPE = "\t-uv run python scripts/purpose_drain.py report\n"


def _once(text: str, old: str) -> None:
    assert text.count(old) == 1, old


def _replace(old: str, new: str):
    def mutate(text: str) -> str:
        _once(text, old)
        return text.replace(old, new)

    return mutate


def _move(line: str, *, before: str | None = None, after: str | None = None):
    """Take `line` out and put it back just before `before` or just after `after`."""

    def mutate(text: str) -> str:
        _once(text, line)
        text = text.replace(line, "")
        anchor = before or after
        _once(text, anchor)
        return text.replace(anchor, line + anchor if before else anchor + line)

    return mutate


def _swap(first: str, second: str):
    def mutate(text: str) -> str:
        _once(text, first)
        _once(text, second)
        marker = "\0swap\0"
        return text.replace(first, marker).replace(second, first).replace(marker, second)

    return mutate


def _in_everything(mutate):
    """Apply `mutate` to the `everything` recipe only (from its rule line to the next
    rule, `everything-noload`), since master's recipe holds some of the same lines."""

    def within(text: str) -> str:
        start = text.index("\neverything: ")
        end = text.index("\neverything-noload:", start)
        return text[:start] + mutate(text[start:end]) + text[end:]

    return within


def _into_noload(line: str):
    """Take `line` out of everything and call its step from everything-noload instead."""

    def mutate(text: str) -> str:
        _once(text, line)
        _once(text, _REAL_NOLOAD)
        call = "\t" + line.strip().removesuffix("\\").removesuffix("&&").strip() + "\n"
        return text.replace(line, "").replace(_REAL_NOLOAD, call + _REAL_NOLOAD)

    return mutate


def _append(rule: str):
    def mutate(text: str) -> str:
        return text + rule

    return mutate


_REAL_MUTANTS = {
    # Must fail: the drain before the load phase, the seeded pass, or a suite phase.
    "drain-before-load": (_move(_REAL_DRAIN, before=_REAL_LOAD_IF), True),
    "drain-before-seeded": (_move(_REAL_DRAIN, before=_REAL_SEEDED), True),
    "drain-before-integration": (
        _in_everything(_move(_REAL_DRAIN, before=_REAL_INTEGRATION)),
        True,
    ),
    # Must fail: the drain or the check after the switch.
    "drain-after-off": (_move(_REAL_DRAIN, after=_REAL_OFF), True),
    "check-after-off": (_move(_REAL_CHECK, after=_REAL_OFF), True),
    # Must fail: either made unable to fail the gate.
    "drain-recipe-dash": (_replace(_REAL_DRAIN_RECIPE, "\t-" + _REAL_DRAIN_RECIPE[1:]), True),
    "check-recipe-dash": (_replace(_REAL_CHECK_RECIPE, "\t-" + _REAL_CHECK_RECIPE[1:]), True),
    "drain-or-true": (
        _replace(_REAL_DRAIN, "\t\t{ $(MAKE) _gate-purpose-drain || true; } && \\\n"),
        True,
    ),
    "check-or-true": (
        _replace(_REAL_CHECK, "\t\t{ $(MAKE) _gate-purpose-check || true; } && \\\n"),
        True,
    ),
    "drain-recipe-or-true": (
        _replace(_REAL_DRAIN_RECIPE, _REAL_DRAIN_RECIPE.replace("drain\n", "drain || true\n")),
        True,
    ),
    "drain-make-ignore-errors": (
        _replace(_REAL_DRAIN, "\t\t$(MAKE) -i _gate-purpose-drain && \\\n"),
        True,
    ),
    "check-make-dry-run": (
        _replace(_REAL_CHECK, "\t\t$(MAKE) -n _gate-purpose-check && \\\n"),
        True,
    ),
    "drain-defined-again-as-true": (_append("\n_gate-purpose-drain:\n\t@true\n"), True),
    "check-defined-again-as-true": (_append("\n_gate-purpose-check:\n\t@true\n"), True),
    # Must fail: either removed or commented out.
    "drain-removed": (_replace(_REAL_DRAIN, ""), True),
    "check-removed": (_replace(_REAL_CHECK, ""), True),
    "drain-commented-out": (_replace(_REAL_DRAIN, "\t\t# " + _REAL_DRAIN[2:]), True),
    "check-commented-out": (_replace(_REAL_CHECK, "\t\t# " + _REAL_CHECK[2:]), True),
    # Must fail: either present only in a different target.
    "drain-only-in-noload": (_into_noload(_REAL_DRAIN), True),
    "check-only-in-noload": (_into_noload(_REAL_CHECK), True),
    # Must fail: the report run before the switch, made able to fail, or removed.
    "report-before-off": (_move(_REAL_REPORT, before=_REAL_OFF), True),
    "report-recipe-can-fail": (_replace(_REAL_REPORT_RECIPE, "\t" + _REAL_REPORT_RECIPE[2:]), True),
    "report-removed": (_replace(_REAL_REPORT, ""), True),
    # Must pass: a comment, whitespace, and unrelated or harmless reorders.
    "a-comment-above-the-drain": (
        _replace("_gate-purpose-drain:\n", "# A comment.\n_gate-purpose-drain:\n"),
        False,
    ),
    "spaces-in-the-recipes": (
        _replace(_REAL_DRAIN_RECIPE, "\tuv  run python  scripts/purpose_drain.py  drain\n"),
        False,
    ),
    "test-e2e-stop-after-the-drain": (_move(_REAL_STOP, after=_REAL_DRAIN), False),
    "ldap-and-oidc-tests-swapped": (
        _in_everything(
            _swap(
                '\t@echo "=== Live LDAP auth tests ==="\n\t$(MAKE) _gate-ldap-tests\n',
                '\t@echo "=== Live OIDC auth tests ==="\n\t$(MAKE) _gate-oidc-tests\n',
            )
        ),
        False,
    ),
}


def purpose_problems(makefile_text: str) -> list[str]:
    return gate_problems(makefile_text) + purpose_step_problems(makefile_text)


@pytest.mark.parametrize("name", list(_REAL_MUTANTS))
def test_the_scans_judge_each_mutant_of_the_real_makefile(name: str):
    mutate, broken = _REAL_MUTANTS[name]
    text = MAKEFILE_PATH.read_text()
    mutated = mutate(text)
    assert mutated != text
    problems = purpose_problems(mutated)
    assert bool(problems) is broken, problems
