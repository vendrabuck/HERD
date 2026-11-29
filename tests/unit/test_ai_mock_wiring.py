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
  before `ok=1`, passing its failure on; `_gate-ai-mock-off` runs exactly
  `$(GATE_COMPOSE) -f <each file of TEST_STACK_COMPOSE_FILE but the mock's> up -d
  --no-deps --remove-orphans` followed by every service docker-compose.ai-mock.yml
  overrides other than ai-mock itself, so the stack left up returns to `.env`'s
  settings for each of them.
- `dev`, `prod`, and `up` mention neither COMPOSE_FILE nor the mock file.
- ci.yml's `integration` job and nightly.yml's `full-stack` job set `COMPOSE_FILE` to
  the same value in their job `env`; no other job, and no step, sets it.
- Every workflow step that runs pytest over `tests/integration/` passes exactly one
  `-m`, `not ai_model` (a `run:` is read line by line after its backslash
  continuations are joined, each line split as a shell would, or on whitespace when
  it does not split).
- docker-compose.ai-mock.yml: neither default compose file defines `ai-mock`; it
  builds from `./infra/ai-mock` and publishes no port; the ai-orchestrator's
  environment there is all literals (no `$`), names a known provider, a base URL of
  `http://ai-mock:<LISTEN_PORT>` (with `/v1` for openai_compat), and AI_MODEL equal to
  the mock's MODEL, and depends on ai-mock being healthy.
- The stack tests' helpers (tests/integration/_ai_helpers.py) take a stack to be on the
  mock exactly when COMPOSE_FILE, split on COMPOSE_PATH_SEPARATOR or `:`, names a file
  called docker-compose.ai-mock.yml, and there expect the mock file's literal settings
  over the environment's, as the container gets them.

Limits: the files are read as text, not run. COMPOSE_FILE set in `.env` (which
compose and the tests also read), a `-f` on a command inside a sub-make, and an
environment variable of the caller are not seen; a step `env:` is read only as a
mapping. The scanner's own Limits in test_pg_live_gate_wiring.py apply.
"""

from __future__ import annotations

import ast
import re
import shlex

import pytest
import yaml

from .test_pg_live_gate_wiring import (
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
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
JOBS_WITH_THE_MOCK = {("ci.yml", "integration"), ("nightly.yml", "full-stack")}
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
    if not commands[off].failure_fails_the_recipe or commands[off].after_an_exit:
        problems.append(f"everything drops the failure of {OFF_TARGET}")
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
    expected = ("${GATE_COMPOSE}", *flags, "up", "-d", "--no-deps", "--remove-orphans")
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


def workflow_problems(workflows: dict[str, dict], value: str) -> list[str]:
    problems = []
    for name, data in sorted(workflows.items()):
        for job_name, job in (data.get("jobs") or {}).items():
            job_value = (job.get("env") or {}).get("COMPOSE_FILE")
            wanted = (name, job_name) in JOBS_WITH_THE_MOCK
            if wanted and job_value != value:
                problems.append(f"{name} job {job_name} sets COMPOSE_FILE to {job_value!r}")
            if not wanted and job_value is not None:
                problems.append(f"{name} job {job_name} sets COMPOSE_FILE")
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
    for line in str(step.get("run") or "").replace("\\\n", " ").splitlines():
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
    orchestrator = services.get("ai-orchestrator") or {}
    environment = orchestrator.get("environment") or {}
    if not isinstance(environment, dict):
        return problems + ["the ai-orchestrator environment is not a mapping"]
    for key, value in environment.items():
        if "$" in str(value):
            problems.append(f"{key} is interpolated, not a literal")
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
\t\t$(MAKE) _gate-ai-mock-off && \\
\t\tok=1

_gate-ai-mock-off:
\t$(GATE_COMPOSE) -f docker-compose.yml -f docker-compose.override.yml up -d --no-deps \\
\t\t--remove-orphans ai-orchestrator reservations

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


_EXPORT = "\t\texport COMPOSE_FILE=$(TEST_STACK_COMPOSE_FILE); \\\n"
_UP = "\t\t$(MAKE) _master-stack-up && \\\n"
_INTEGRATION = "\t\t$(MAKE) test-integration COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \\\n"
_TRAP = "\t@trap '$(MAKE) _master-stack-down' EXIT INT TERM; \\\n"
_OFF = "\t\t$(MAKE) _gate-ai-mock-off && \\\n"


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
        (_OFF + "\t\tok=1", "\t\tok=1; \\\n\t\t$(MAKE) _gate-ai-mock-off"),
        (_OFF, "\t\t{ $(MAKE) _gate-ai-mock-off || true; } && \\\n"),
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
    ],
    ids=["a-service-left-on-the-mock", "a-default-file-missing", "orphans-left", "one-not-redone"],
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
        sound[name]["jobs"][job]["steps"].append(step)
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
